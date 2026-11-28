from __future__ import annotations

import html
import re
import time
import traceback
from fractions import Fraction
from typing import Any
from urllib.parse import urlparse

import yt_dlp.version

__version__ = '0.7.0'
# The oldest yt-dlp whose private API this was tested against. A manually
# installed wheel bypasses install_requires, so this is the only check there is.
_MIN_YTDLP = (2026, 8, 19)

# Reaching into yt-dlp's private API is what makes HDR possible here, so say so
# plainly when a rename breaks it: yt-dlp prints only the last traceback frame,
# and the user would otherwise just see "HDR stopped working".
try:
    from yt_dlp.extractor.instagram import (
        InstagramBaseIE,
        InstagramIE,
        InstagramStoryIE,
        _id_to_pk,
        _pk_to_id,
    )
    from yt_dlp.utils import (
        ExtractorError,
        float_or_none,
        int_or_none,
        parse_codecs,
        parse_qs,
        traverse_obj,
        url_or_none,
    )
except ImportError as error:
    raise ImportError(
        f'yt-dlp-instagram-hdr {__version__} could not load yt-dlp internals ({error}). '
        f'It needs yt-dlp {".".join(map(str, _MIN_YTDLP))} or newer; update the plugin '
        'or pin yt-dlp to a version it supports.') from error

try:
    from yt_dlp_plugins.postprocessor.instagram_hdr import (
        InstagramHDRHEVCPP,
        InstagramHDRSelectionPP,
        InstagramHDRVerifyPP,
    )
except ImportError as error:
    raise ImportError(
        f'yt-dlp-instagram-hdr {__version__} could not load its own post-processors '
        f'({error}). Check for a second, mismatched copy of this plugin in your '
        'yt-dlp plugin directories.') from error

_TRUE_VALUES = {'', '1', 'true', 'yes', 'on'}
_FALSE_VALUES = {'0', 'false', 'no', 'off'}
_KNOWN_ARGS = {
    'api', 'verify', 'hevc', 'hevc_encoder', 'disable', 'include_xhe_aac', 'images',
}
_PLUGIN_NAMESPACES = {'instagramhdr', 'instagramhdrstory'}
# yt-dlp's documented instagram:app_id accepts 'web'/'ios' or the id itself
_APP_ID_MODES = {
    'web': 'web', 'ios': 'ios',
    **{app_id: mode for mode, app_id in InstagramBaseIE._APP_IDS.items()},
}


_IOS_USER_AGENT = (
    'Instagram 361.0.0.35.82 (iPhone16,1; iOS 18_0; en_US; en-US; '
    'scale=2.00; 2048x2732; 674117118) AppleWebKit/420+'
)

# `[^>]*(?<!/)` makes an empty `<Representation .../>` fail to match instead of
# running on to the next sibling's `</Representation>`, which paired one
# rendition's attributes with another one's BaseURL.
_REPRESENTATION_RE = re.compile(
    r'<Representation\b(?P<attrs>[^>]*(?<!/))>(?P<body>.*?)</Representation\s*>',
    re.IGNORECASE | re.DOTALL,
)
_ADAPTATION_RE = re.compile(
    r'<AdaptationSet\b(?P<attrs>[^>]*(?<!/))>(?P<body>.*?)</AdaptationSet\s*>',
    re.IGNORECASE | re.DOTALL,
)
_SELF_CLOSING_ELEMENT_RE = re.compile(
    r'<(?:Representation|AdaptationSet)\b[^>]*/>',
    re.IGNORECASE | re.DOTALL,
)
_COMMENT_RE = re.compile(r'<!--.*?-->', re.DOTALL)
_BASE_URL_RE = re.compile(
    r'<BaseURL\b[^>]*>(?P<url>.*?)</BaseURL\s*>',
    re.IGNORECASE | re.DOTALL,
)
_ATTRIBUTE_RE = re.compile(
    r'([A-Za-z_][\w:.-]*)\s*=\s*(["\'])(.*?)\2',
    re.DOTALL,
)
_PROPERTY_RE = re.compile(
    r'<(?:SupplementalProperty|EssentialProperty)\b(?P<attrs>[^>]*)/?>',
    re.IGNORECASE | re.DOTALL,
)


def _parse_attributes(text: str) -> dict[str, str]:
    return {
        key: html.unescape(value)
        for key, _quote, value in _ATTRIBUTE_RE.findall(text)
    }


def _int_value(value: str | None) -> int:
    try:
        return int(value or 0)
    except ValueError:
        return 0


def _frame_rate(value: str | None) -> float:
    try:
        return float(Fraction(value or '0'))
    except (ValueError, ZeroDivisionError):
        return 0.0


def _codec_details(codec: str) -> dict[str, Any]:
    parts = codec.lower().split('.')
    details = {
        'family': None,
        'profile': None,
        'bit_depth': None,
        'primaries': None,
        'transfer': None,
    }
    try:
        if parts[0] == 'vp09':
            details.update(
                family='vp9',
                profile=int(parts[1]),
                bit_depth=int(parts[3]),
                primaries=int(parts[5]) if len(parts) > 5 else None,
                transfer=int(parts[6]) if len(parts) > 6 else None,
            )
        elif parts[0] == 'av01':
            details.update(
                family='av1',
                profile=int(parts[1]),
                bit_depth=int(parts[3]),
                primaries=int(parts[6]) if len(parts) > 6 else None,
                transfer=int(parts[7]) if len(parts) > 7 else None,
            )
    except (IndexError, ValueError):
        pass
    return details


def _cicp_details(text: str) -> dict[str, int]:
    details = {}
    for match in _PROPERTY_RE.finditer(text):
        attrs = _parse_attributes(match.group('attrs'))
        scheme = attrs.get('schemeIdUri', '').lower()
        # A missing or non-numeric value must behave like an absent property.
        # _int_value's 0 would read as CICP 0 (reserved) and reject the track.
        value = int_or_none(attrs.get('value'))
        if value is None:
            continue
        if 'colourprimaries' in scheme or 'colorprimaries' in scheme:
            details['primaries'] = value
        elif 'transfercharacteristics' in scheme:
            details['transfer'] = value
    return details


def _hdr_kind(attrs: dict[str, str], context: str) -> str | None:
    codec = _codec_details(attrs.get('codecs', ''))
    if codec['family'] not in {'vp9', 'av1'} or codec['bit_depth'] != 10:
        return None
    if codec['family'] == 'vp9' and codec['profile'] != 2:
        return None

    cicp = _cicp_details(context)
    # `or` would treat a signalled 0 as absent and fall through to the CICP
    # properties; 0 is reserved, so it must be kept and rejected below.
    primaries = codec['primaries'] if codec['primaries'] is not None else cicp.get('primaries')
    transfer = codec['transfer'] if codec['transfer'] is not None else cicp.get('transfer')
    tag = ' '.join((attrs.get('FBEncodingTag', ''), attrs.get('id', ''), context)).lower()

    # Explicit colour metadata takes precedence over stale encoding names.
    if transfer == 18:
        transfer_kind = 'HLG'
    elif transfer == 16:
        transfer_kind = 'HDR10'
    elif transfer is not None:
        return None
    elif 'hlg' in tag or 'arib-std-b67' in tag:
        transfer_kind = 'HLG'
    elif 'pq' in tag or 'smpte2084' in tag:
        transfer_kind = 'HDR10'
    elif 'hdr' in tag:
        transfer_kind = 'HDR'
    else:
        return None

    if primaries not in {None, 9}:
        return None
    # No further tag requirement: every branch above either read an explicit
    # transfer characteristic or already matched an hdr/hlg/pq name, so an extra
    # name check could only reject HDR the manifest states outright (and made
    # the arib-std-b67 and smpte2084 branches unreachable).
    return transfer_kind


def _format_identity(fmt: dict[str, Any]) -> tuple[Any, ...]:
    # Instagram signs the same CDN object differently in every API response and
    # serves it from several edge hosts, and it lists one rendition under
    # multiple `video_versions` entries. Comparing whole URLs therefore keeps
    # the same file two or three times, which shows up as duplicated format IDs
    # and lets -f pick a redundant progressive copy. The CDN path identifies the
    # object; the resolution still separates renditions if a path is ever reused.
    parsed = urlparse(fmt.get('url') or '')
    return (parsed.path or fmt.get('url'), fmt.get('width'), fmt.get('height'))


def _decode_base_url(value: str) -> str:
    # Decode only XML ampersands. Parsing remains tolerant of an already
    # unescaped '&', which ElementTree would reject as malformed XML.
    return (
        value.strip()
        .replace('&amp;', '&')
        .replace('&#38;', '&')
        .replace('&#x26;', '&')
        .replace('&#X26;', '&')
    )


def _parse_manifest(manifest: str) -> list[dict[str, Any]]:
    # A commented-out <Representation> would otherwise become a selectable
    # format, and comment text would feed the name-based HDR heuristic in
    # _hdr_kind. yt-dlp's own ElementTree-based parser discards comments.
    manifest = _COMMENT_RE.sub('', manifest)
    tracks = []
    adaptations = list(_ADAPTATION_RE.finditer(manifest))
    blocks = [
        (_parse_attributes(match.group('attrs')), match.group('body'))
        for match in adaptations
    ] or [({}, manifest)]

    for adaptation_attrs, body in blocks:
        # Also drop empty elements, which _REPRESENTATION_RE no longer matches:
        # a ghost rendition's FBEncodingTag must not drive its siblings' HDR
        # detection.
        adaptation_context = _BASE_URL_RE.sub(
            '', _SELF_CLOSING_ELEMENT_RE.sub('', _REPRESENTATION_RE.sub('', body)))
        for match in _REPRESENTATION_RE.finditer(body):
            attrs = {**adaptation_attrs, **_parse_attributes(match.group('attrs'))}
            base_url = _BASE_URL_RE.search(match.group('body'))
            url = base_url and _decode_base_url(base_url.group('url'))
            # Instagram's CDN serves absolute https URLs; anything else (rtmp://, ftp://,
            # //host) must not pick the protocol or the downloader
            if not url or not url.lower().startswith('https://'):
                continue

            mime_type = attrs.get('mimeType', '').lower()
            content_type = attrs.get('contentType', '').lower()
            if mime_type.startswith('video/') or content_type == 'video':
                kind = 'video'
            elif mime_type.startswith('audio/') or content_type == 'audio':
                kind = 'audio'
            else:
                continue

            rep_context = (
                f'{adaptation_context} {match.group("attrs")} '
                f'{_BASE_URL_RE.sub("", match.group("body"))}')
            tracks.append({
                **attrs,
                'kind': kind,
                'url': url,
                'hdr_kind': _hdr_kind(attrs, rep_context) if kind == 'video' else None,
                'width_int': _int_value(attrs.get('width')),
                'height_int': _int_value(attrs.get('height')),
                'bandwidth_int': _int_value(attrs.get('bandwidth')),
                'frame_rate_float': _frame_rate(attrs.get('frameRate')),
            })
    return tracks


def _format_id(prefix: str, track: dict[str, Any]) -> str:
    identifier = track.get('FBEncodingTag') or track.get('id') or str(track['bandwidth_int'])
    return f'{prefix}-{identifier}'


def _video_format(track: dict[str, Any], quality: int) -> dict[str, Any]:
    codec_info = parse_codecs(track.get('codecs', ''))
    codec_info['dynamic_range'] = track['hdr_kind'] or 'SDR'
    return {
        'url': track['url'],
        'protocol': 'https',
        'format_id': _format_id('hdr' if track['hdr_kind'] else 'dash', track),
        'format_note': f'DASH video, {codec_info["dynamic_range"]}',
        'ext': 'mp4',
        'width': track['width_int'] or None,
        'height': track['height_int'] or None,
        'fps': track['frame_rate_float'] or None,
        'vbr': float_or_none(track['bandwidth_int'], 1000),
        'tbr': float_or_none(track['bandwidth_int'], 1000),
        'filesize': int_or_none(track.get('FBContentLength')),
        'quality': quality if track['hdr_kind'] else -1,
        'http_headers': {
            'Referer': 'https://www.instagram.com/',
        },
        **codec_info,
    }


def _audio_format(track: dict[str, Any]) -> dict[str, Any]:
    bitrate = _int_value(track.get('FBAvgBitrate')) or track['bandwidth_int']
    return {
        'url': track['url'],
        'protocol': 'https',
        'format_id': _format_id('audio', track),
        'format_note': 'DASH audio, xHE-AAC' if track.get('codecs') == 'mp4a.40.42' else 'DASH audio',
        'ext': 'mp4',
        'abr': float_or_none(bitrate, 1000),
        'tbr': float_or_none(track['bandwidth_int'], 1000),
        'asr': int_or_none(track.get('audioSamplingRate')),
        'filesize': int_or_none(track.get('FBContentLength')),
        'http_headers': {
            'Referer': 'https://www.instagram.com/',
        },
        **parse_codecs(track.get('codecs', '')),
    }


def _has_video(product_media: dict[str, Any]) -> bool:
    return bool(
        product_media.get('media_type') == 2
        or product_media.get('video_versions')
        or product_media.get('video_dash_manifest')
    )


def _media_entries(info: dict[str, Any]) -> list[dict[str, Any]]:
    if info.get('_type') == 'playlist':
        return [entry for entry in info.get('entries') or [] if isinstance(entry, dict)]
    return [info]


def _is_xhe_aac(fmt: dict[str, Any]) -> bool:
    return str(fmt.get('acodec') or '').lower() == 'mp4a.40.42'


def _is_audio_only(fmt: dict[str, Any]) -> bool:
    return fmt.get('vcodec') == 'none' and fmt.get('acodec') not in {None, 'none'}


def _disambiguate_format_ids(formats: list[dict[str, Any]]) -> None:
    counts = {}
    for fmt in formats:
        format_id = fmt.get('format_id')
        counts[format_id] = counts.get(format_id, 0) + 1

    indexes = {}
    reserved = set(counts)
    for fmt in formats:
        format_id = fmt.get('format_id')
        if format_id is None or counts[format_id] < 2:
            continue
        index = indexes.get(format_id, 0)
        while f'{format_id}-{index}' in reserved:
            index += 1
        fmt['format_id'] = f'{format_id}-{index}'
        reserved.add(fmt['format_id'])
        indexes[format_id] = index + 1


def _merge_native_formats(
        info: dict[str, Any], native_info: dict[str, Any],
        include_xhe_aac: bool = False) -> list[str]:
    # Merge locally parsed formats, including complementary API responses.
    # A progressive file cannot replace an audio-only track for bv+ba.
    info_entries = _media_entries(info)
    native_entries = _media_entries(native_info)
    native_by_id = {
        str(entry['id']): entry
        for entry in native_entries if entry.get('id') is not None
    }
    # An undecodable pk leaves id=None on both sides, and an id lookup would then
    # miss and drop the item's SDR, audio and progressive formats entirely. Pair
    # by position only when the two responses line up one to one, so a carousel
    # or Story entry still cannot borrow another item's audio.
    positional = len(info_entries) == len(native_entries)
    missing = []

    for index, entry in enumerate(info_entries):
        # Pair by id so carousel or Story entries cannot borrow another item's audio.
        if entry.get('id') is not None:
            native_entry = native_by_id.get(str(entry['id']))
        elif positional and native_entries[index].get('id') is None:
            native_entry = native_entries[index]
        else:
            native_entry = None
        native_formats = [dict(fmt) for fmt in traverse_obj(
            native_entry, ('formats', ..., {dict}))]
        if native_formats:
            formats = list(entry.get('formats') or [])
            seen = {_format_identity(fmt) for fmt in formats if fmt.get('url')}
            for fmt in native_formats:
                identity = _format_identity(fmt)
                if fmt.get('url') and identity in seen:
                    continue
                formats.append(fmt)
                if fmt.get('url'):
                    seen.add(identity)
            entry['formats'] = formats
            if native_entry.get('_instagram_hdr') and not entry.get('_instagram_hdr'):
                entry.update({key: native_entry[key] for key in (
                    '_instagram_hdr', '_instagram_hdr_verify', '_instagram_hdr_hevc',
                    '_instagram_hdr_hevc_encoder', '_format_sort_fields')
                    if key in native_entry})
        elif native_entry is None:
            missing.append(str(entry.get('id')))
        formats = entry.get('formats') or []
        # Quality ranks must cover the combined HDR ladder, not each response's
        # ladder independently (a lower resolution may have a higher local rank).
        hdr_formats = sorted(
            (fmt for fmt in formats if fmt.get('dynamic_range') not in {None, 'SDR'}),
            key=lambda fmt: (
                (fmt.get('width') or 0) * (fmt.get('height') or 0),
                fmt.get('vbr') or fmt.get('tbr') or 0,
                fmt.get('fps') or 0))
        for quality, fmt in enumerate(hdr_formats):
            fmt['quality'] = quality
        if not include_xhe_aac and any(
                _is_audio_only(fmt) and not _is_xhe_aac(fmt) for fmt in formats):
            entry['formats'] = [fmt for fmt in formats if not _is_xhe_aac(fmt)]
        _disambiguate_format_ids(entry.get('formats') or [])
    return missing


def _add_post_processor(downloader, pp, when, before=()):
    # Insert ahead of the first PP whose key is in `before`, so e.g. --embed-metadata,
    # --xattrs and --exec act on the converted file rather than on the original
    processors = getattr(downloader, '_pps', {}).get(when)
    if not isinstance(processors, list):
        return downloader.add_post_processor(pp, when=when)
    if any(other.pp_key() == pp.pp_key() for other in processors):
        return None  # already added, e.g. with --use-postprocessor
    index = next((i for i, other in enumerate(processors) if other.pp_key() in before), len(processors))
    processors.insert(index, pp)
    return None


class _InstagramSessionError(ExtractorError):
    """Stop authenticated requests, including non-fatal Story/comment lookups."""


class _InstagramHDRMixin:
    @property
    def _app_id(self):
        mode = self._api_mode()
        return self._APP_IDS['web' if mode == 'auto' else mode]

    def _api_mode(self):
        values = self._plugin_configuration_arg('api')
        if values:
            mode = values[-1]
        else:
            # These extractors run ahead of the native ones, so yt-dlp's documented
            # instagram:app_id would otherwise be a no-op. Route it through the
            # plugin's own mode so the app id, host, User-Agent and impersonation
            # gate stay consistent; instagramhdr:api still wins when both are given.
            native = (self._configuration_arg('app_id', [None], ie_key='Instagram')[0]
                      if self._downloader is not None else None)
            mode = _APP_ID_MODES.get(native)
            if mode is None:
                if native is not None:
                    self.report_warning(
                        f'instagram:app_id={native} is not supported by the HDR plugin; '
                        'use instagramhdr:api=web or instagramhdr:api=ios '
                        '(continuing with the web API)', only_once=True)
                mode = 'auto'
        if mode not in {'auto', 'web', 'ios'}:
            raise ExtractorError('instagramhdr:api must be auto, web or ios', expected=True)
        return mode

    @property
    def _api_headers(self):
        mode = self._api_mode()
        return self._api_headers_for('web' if mode == 'auto' else mode)

    def _api_headers_for(self, mode):
        headers = {**super()._api_headers, 'X-IG-App-ID': self._APP_IDS[mode]}
        if mode == 'ios':
            # Never fabricate device IDs, bandwidth, telemetry or a fresh session.
            headers['User-Agent'] = _IOS_USER_AGENT
            headers['X-IG-Capabilities'] = '36r/F/8='
        if csrf := self._get_cookies(self._BASE_URL).get('csrftoken'):
            headers['X-CSRFToken'] = csrf.value
        return headers

    def _download_media_info(self, media_id, display_id, *, mode=None, fatal=True,
                             note='Downloading video info'):
        mode = mode or self._api_mode()
        mode = 'web' if mode == 'auto' else mode
        host = 'www.instagram.com' if mode == 'web' else 'i.instagram.com'
        return traverse_obj(self._download_json(
            f'https://{host}/api/v1/media/{media_id}/info/', display_id,
            note, 'Video info extraction failed', fatal=fatal,
            impersonate=self._can_impersonate and mode == 'web',
            headers=self._api_headers_for(mode)), ('items', 0, {dict}))

    def _enrich_formats(self, result, media_id, display_id):
        entries = [entry for entry in _media_entries(result) if any(
            fmt.get('vcodec') != 'none' for fmt in entry.get('formats') or [])]
        mode = self._api_mode()
        include_xhe_aac = self._plugin_flag('include_xhe_aac')
        if mode == 'auto' and any(
                not entry.get('_instagram_hdr') or not any(
                    _is_audio_only(fmt) for fmt in entry.get('formats') or [])
                for entry in entries):
            alternate = 'ios'
            note = 'Checking iOS media info for HDR and audio formats'
        elif mode == 'ios' and any(not any(
                _is_audio_only(fmt) and (include_xhe_aac or not _is_xhe_aac(fmt))
                for fmt in entry.get('formats') or []) for entry in entries):
            alternate = 'web'
            note = 'Checking web media info for compatible audio'
        else:
            return result

        # Only supplement successful responses. Access rejections still stop the
        # run; no other client is tried after a rejected request.
        item = self._download_media_info(
            media_id, display_id, mode=alternate, fatal=False, note=note)
        if not item:
            return result
        ids = {entry.get('id') for entry in entries}
        media_items = traverse_obj(item, ('carousel_media', ..., {dict})) or [item]
        supplemental = {'_type': 'playlist', 'entries': [
            _InstagramHDRMixin._extract_product_media(self, media)
            for media in media_items if traverse_obj(media, ('pk', {_pk_to_id})) in ids
        ]}
        if unpaired := _merge_native_formats(result, supplemental, include_xhe_aac):
            self._debug(
                f'No supplemental formats paired for media id(s): {", ".join(unpaired)}')
        return result

    @property
    def _access_state(self):
        # Reels, Stories and comments in the same run share the stop flag and pacing.
        return self._downloader if self._downloader is not None else self

    def _check_access(self):
        if message := getattr(self._access_state, '_instagram_hdr_access_blocked', None):
            raise _InstagramSessionError(message, expected=True)

    def _stop_access(self, reason):
        message = (
            f'Instagram {reason}. Further Instagram requests through this plugin are stopped for this run. '
            'Check the account in Instagram and resolve any verification or restriction '
            'before trying again; do not repeatedly refresh cookies or retry')
        self._access_state._instagram_hdr_access_blocked = message
        raise _InstagramSessionError(message, expected=True)

    @staticmethod
    def _restricted_url(url):
        path = urlparse(url or '').path
        # Instagram bounces a throttled or de-authenticated session to the site root;
        # yt-dlp's own InstagramBaseIE._is_login_redirect treats that exactly like
        # /accounts/login. Only '/' -- an empty path means there was no response URL.
        return path == '/' or bool(re.match(
            r'^/(?:accounts/(?:login|suspended|disabled)|challenge|checkpoint|consent)(?:/|$)',
            path))

    def _request_webpage(self, url_or_request, video_id, note=None, errnote=None, fatal=True, **kwargs):
        self._check_access()
        # yt-dlp implements an explicit --sleep-requests value itself. Supply a
        # conservative default when it was not set, without mutating global options.
        if self.get_param('sleep_interval_requests') is None:
            last = getattr(self._access_state, '_instagram_hdr_last_request', None)
            if last is not None:
                delay = 2.0 - (time.monotonic() - last)
                if delay > 0:
                    time.sleep(delay)
        self._access_state._instagram_hdr_last_request = time.monotonic()
        try:
            # Inspect errors even when the caller requested fatal=False.
            response = super()._request_webpage(
                url_or_request, video_id, note, None if errnote is False else errnote,
                fatal=True, **kwargs)
        except ExtractorError as error:
            status = getattr(error.cause, 'status', None)
            response_url = getattr(getattr(error.cause, 'response', None), 'url', None)
            if status in {401, 403, 404, 429} or self._restricted_url(response_url):
                self._stop_access(f'rejected access (HTTP {status})' if status else 'requested account verification')
            if fatal:
                raise
            if errnote is not False:
                self.report_warning(error.orig_msg)
            return False
        if response and getattr(response, 'status', None) in {401, 403, 404, 429}:
            self._stop_access(f'rejected access (HTTP {response.status})')
        if response and self._restricted_url(getattr(response, 'url', None)):
            self._stop_access('redirected to login or account verification')
        return response

    def _download_json(self, *args, **kwargs):
        self._check_access()
        result = super()._download_json(*args, **kwargs)
        if isinstance(result, dict):
            signals = ' '.join(str(result.get(key) or '') for key in (
                'message', 'error_type', 'feedback_title', 'feedback_message')).lower()
            if (result.get('status') == 'fail'
                    or any(result.get(key) for key in (
                        'challenge', 'challenge_required', 'checkpoint_url',
                        'feedback_required', 'feedback_url', 'spam'))
                    or re.search(r'challenge|checkpoint|login_required|login required|feedback_required|'
                                 r'consent_required|rate.?limit|please wait|wait a few minutes|'
                                 r'sentry_block|suspend|disabled|try again later|'
                                 r'we restrict certain activity', signals)):
                self._stop_access('requested verification or restricted this session')
        return result

    @classmethod
    def suitable(cls, url):
        # The built-in extractor runs on the same URL too, so never claim one it rejects
        return super().suitable(url) and cls._NATIVE_IE.suitable(url)

    @staticmethod
    def _is_auth_rejection(error: ExtractorError) -> bool:
        return getattr(error.cause, 'status', None) in {401, 403}

    def _plugin_configuration_arg(self, key):
        if not self._downloader:
            return []
        values = self._configuration_arg(key, ie_key=self.ie_key())
        if values or self.ie_key() == 'InstagramHDR':
            return values
        return self._configuration_arg(key, ie_key='InstagramHDR')

    def _plugin_flag(self, key, default=False):
        values = self._plugin_configuration_arg(key)
        if not values:
            return default
        value = values[-1]
        if value in _TRUE_VALUES:
            return True
        if value in _FALSE_VALUES:
            return False
        # Silently reading 'flase' as true re-encoded files the user asked to keep
        raise ExtractorError(
            f'instagramhdr:{key} must be one of {", ".join(sorted(_TRUE_VALUES | _FALSE_VALUES) [1:])}'
            ' (or given with no value)', expected=True)

    def _validate_plugin_args(self):
        all_args = self.get_param('extractor_args') or {}
        namespaces = {'instagramhdr', self.ie_key().lower()}
        unknown = {
            key for namespace in namespaces
            for key in traverse_obj(all_args, (namespace, {dict})) or {}
        } - _KNOWN_ARGS
        if unknown:
            self.report_warning(
                f'Ignoring unknown instagramhdr option(s): {", ".join(sorted(unknown))}; '
                'see the README for the supported options', only_once=True)
        mistyped = {
            namespace for namespace in all_args
            if namespace.startswith('instagramhdr') and namespace not in _PLUGIN_NAMESPACES
        }
        if mistyped:
            self.report_warning(
                f'Ignoring unknown extractor-args key(s): {", ".join(sorted(mistyped))}; '
                f'this plugin reads {" and ".join(sorted(_PLUGIN_NAMESPACES))}', only_once=True)
        # Fail fast on a bad value, before any network request
        self._api_mode()
        self._hevc_encoder()
        for key in _KNOWN_ARGS - {'api', 'hevc_encoder'}:
            self._plugin_flag(key)

    def _debug(self, message):
        # Diagnostics must never crash an extractor whose downloader is absent or a stub
        if callable(getattr(self._downloader, 'write_debug', None)):
            self.write_debug(message)

    def _warn_outdated_ytdlp(self):
        # Parsed defensively: a nightly is 2026.11.23.232805 and a fork may use
        # anything at all, and a version string must never stop the plugin working
        try:
            running = tuple(int(part) for part in yt_dlp.version.__version__.split('.')[:3])
        except (AttributeError, ValueError):
            return
        if running < _MIN_YTDLP:
            self.report_warning(
                f'yt-dlp {yt_dlp.version.__version__} is older than the '
                f'{".".join(map(str, _MIN_YTDLP))} this plugin needs; HDR extraction may '
                'fail in confusing ways. Update yt-dlp.', only_once=True)

    def _plugin_value(self, key, default=None):
        values = self._plugin_configuration_arg(key)
        return values[-1] if values else default

    def _hevc_encoder(self):
        encoder = self._plugin_value('hevc_encoder', 'auto')
        if encoder not in {'auto', 'videotoolbox', 'x265'}:
            raise ExtractorError(
                'instagramhdr:hevc_encoder must be auto, videotoolbox or x265', expected=True)
        return encoder

    def _image_fallback(self, result):
        # A photo reaches yt-dlp with no formats at all, which it reports as
        # "No video formats found!" plus a bug-report notice and a non-zero exit
        # (so one photo in a carousel fails the whole post), and Story photos were
        # dropped without a trace. Offer the largest still image instead;
        # instagramhdr:images=false restores the previous behaviour.
        if result.get('formats') or not self._plugin_flag('images', default=True):
            return result
        thumbnail = max(
            (thumb for thumb in result.get('thumbnails') or ()
             if url_or_none(thumb.get('url'))),
            key=lambda thumb: ((int_or_none(thumb.get('width')) or 0)
                               * (int_or_none(thumb.get('height')) or 0)),
            default=None)
        if not thumbnail:
            return result
        # The download now *is* the largest still, so the smaller candidates carry
        # nothing new, and leaving them would make --embed-thumbnail fail the item
        # with "Supported filetypes for thumbnail embedding are: mp3, mkv/mka, ..."
        result['thumbnails'] = []
        result['formats'] = [{
            'url': thumbnail['url'],
            'protocol': 'https',
            'format_id': 'image',
            'format_note': 'Photo',
            'ext': 'jpg',
            'width': int_or_none(thumbnail.get('width')),
            'height': int_or_none(thumbnail.get('height')),
            'http_headers': {
                'Referer': 'https://www.instagram.com/',
            },
        }]
        return result

    def _extract_product(self, product_info, *args, **kwargs):
        result = super()._extract_product(product_info, *args, **kwargs)
        # Reels and Stories report plays rather than views, so yt-dlp's view_count
        # stays empty for most of what this plugin is used for.
        item = product_info[0] if isinstance(product_info, list) else product_info
        plays = traverse_obj(item, (
            ('play_count', 'ig_play_count'), {int_or_none}, any))
        if plays is not None and isinstance(result, dict) and result.get('view_count') is None:
            result['view_count'] = plays
            for entry in result.get('entries') or ():
                if isinstance(entry, dict):
                    entry.setdefault('view_count', plays)
        return result

    def _verification_enabled(self):
        return self._plugin_flag('verify', default=True)

    def _real_initialize(self):
        # Printed even on the disable and no-cookie paths, so the README's "include
        # the yt-dlp/plugin versions" instruction is satisfiable from --verbose
        self._debug(f'instagram_hdr plugin {__version__}')
        self._warn_outdated_ytdlp()
        self._check_access()
        if self._plugin_flag('disable'):
            self._fallback_to_native = True
            self.to_screen(
                'Instagram HDR plugin disabled; using yt-dlp\'s built-in extractor')
            return

        # Report a mistyped value once, up front, rather than only on the first
        # item that happens to carry an HDR ladder
        self._hevc_encoder()

        self._validate_plugin_args()

        # _is_logged_in is the base class's own definition, keyed on
        # _AUTH_COOKIE_NAME, so a renamed session cookie cannot silently disable HDR
        if not self._is_logged_in:
            self._fallback_to_native = True
            self.report_warning(
                'Authenticated Instagram cookies were not supplied; HDR formats are '
                'unavailable. Falling back to yt-dlp\'s built-in Instagram extractor. '
                'Pass --cookies-from-browser BROWSER or --cookies FILE to enable HDR.',
            )
            return
        if self._api_mode() == 'ios':
            self.report_warning(
                'The iOS API uses a mobile client with browser cookies and can '
                'put the account at risk. Use instagramhdr:api=web to use only the web API',
                only_once=True)
        # Added once per YoutubeDL (later calls are no-ops); each item carries its own options.
        # The HEVC conversion runs after -x but before the steps that act on the final file,
        # including --remux-video, so the user's container choice applies last
        downloader = self._downloader
        _add_post_processor(downloader, InstagramHDRSelectionPP(downloader), 'video')
        _add_post_processor(downloader, InstagramHDRHEVCPP(downloader), 'post_process', before={
            'VideoRemuxer', 'VideoConvertor', 'EmbedSubtitle', 'ModifyChapters', 'Metadata',
            'EmbedThumbnail', 'SplitChapters', 'XAttrMetadata', 'Exec'})
        _add_post_processor(downloader, InstagramHDRVerifyPP(downloader), 'after_move', before={'Exec'})
        return super()._real_initialize()

    def _native_url_result(self, url):
        match = self._match_valid_url(url)
        video_id = match.groupdict().get('id') or match.groupdict().get('user')
        return self.url_result(url, ie=self._NATIVE_IE, video_id=video_id)

    def _extract_api(self, url):
        return super()._real_extract(url)

    def _real_extract(self, url):
        self._check_access()
        if getattr(self, '_fallback_to_native', False):
            return self._native_url_result(url)
        try:
            return self._extract_api(url)
        except _InstagramSessionError:
            raise
        except (ExtractorError, AttributeError, KeyError, IndexError, TypeError, ValueError) as error:
            if isinstance(error, ExtractorError):
                status = getattr(error.cause, 'status', None)
                if status in {401, 403, 404, 429}:
                    self._stop_access(f'rejected access (HTTP {status})')
                # Do not repeat authenticated extraction with another client, including
                # 404 (which Instagram also uses for session restrictions).
                raise
            else:
                self.write_debug(''.join(traceback.format_exception(error)))
                raise ExtractorError(
                    'Instagram returned unexpected media data; stopped without another '
                    'authenticated extraction', cause=error) from error

    def _extract_product_media(self, product_media):
        # Only the item's own manifest: other strings are user-written (caption) or belong
        # to other media (original sound, reshared post) and must never become formats
        tracks = _parse_manifest(traverse_obj(product_media, ('video_dash_manifest', {str})) or '')

        unique_tracks = list({
            (track['kind'], track['url']): track
            for track in tracks
        }.values())
        videos = sorted(
            (track for track in unique_tracks
             if track['kind'] == 'video' and track['hdr_kind']),
            key=lambda track: (
                track['width_int'] * track['height_int'],
                track['bandwidth_int'],
                track['frame_rate_float'],
            ),
        )
        audios = sorted(
            (track for track in unique_tracks
             if track['kind'] == 'audio'),
            key=lambda track: track['bandwidth_int'],
        )
        # Read progressive formats and metadata with yt-dlp's parser, then add all
        # DASH tracks locally. Our manifest parser also tolerates Instagram's
        # unescaped ampersands.
        native = InstagramBaseIE._extract_product_media(
            self, {**product_media, 'video_dash_manifest': ''})
        native['formats'] = [
            *(_video_format(track, -1) for track in unique_tracks
              if track['kind'] == 'video' and not track['hdr_kind']),
            *map(_audio_format, audios),
            *native['formats'],
        ]
        result = {**native, 'formats': [
            _video_format(track, quality) for quality, track in enumerate(videos)]}
        include_xhe_aac = self._plugin_flag('include_xhe_aac')
        if unpaired := _merge_native_formats(result, native, include_xhe_aac):
            self._debug(f'No native formats paired for media id(s): {", ".join(unpaired)}')
        _disambiguate_format_ids(result['formats'])
        if not videos:
            if _has_video(product_media):
                self.to_screen(
                    'No VP9/AV1 10-bit HDR representation in this media response; '
                    'keeping available SDR formats')
            return self._image_fallback(result)

        best_video = videos[-1]
        message = (
            f'HDR formats available: {len(videos)} rendition(s), up to '
            f'{best_video["width_int"]}x{best_video["height_int"]}, '
            f'{best_video["frame_rate_float"]:g} fps, {best_video["hdr_kind"]}')
        if include_xhe_aac:
            xhe_audios = [track for track in audios if track.get('codecs') == 'mp4a.40.42']
            message += f'; {len(xhe_audios)} xHE-AAC audio format(s) enabled'
        self.to_screen(message)

        return {
            **result,
            '_format_sort_fields': ('quality', 'res', 'br', 'fps'),
            '_instagram_hdr': True,
            # Resolved per extractor, so instagramhdrstory:* options only affect Stories
            '_instagram_hdr_verify': self._verification_enabled(),
            '_instagram_hdr_hevc': self._plugin_flag('hevc'),
            '_instagram_hdr_hevc_encoder': self._hevc_encoder(),
        }


class InstagramHDRIE(_InstagramHDRMixin, InstagramIE):
    IE_NAME = 'instagram:hdr'
    IE_DESC = 'Instagram videos and Reels with HDR formats'
    _NATIVE_IE = InstagramIE
    # Follow the built-in pattern instead of repeating it: `suitable` only claims
    # URLs the native extractor also accepts, so any URL form this misses (such
    # as /tv/, which InstagramIOSIE redirects to) would silently lose HDR.
    _VALID_URL = InstagramIE._VALID_URL
    _TESTS = [{
        'url': 'https://www.instagram.com/reel/Dcq5912OAjj/?igsh=example&foo=bar',
        'only_matching': True,
    }, {
        'url': 'https://www.instagram.com/p/Dcq9fquOcko',
        'only_matching': True,
    }, {
        'url': 'https://www.instagram.com/tv/Dcq9fquOcko/',
        'only_matching': True,
    }]

    def _extract_api(self, url):
        # Keep the session intact if a request is rejected. The native extractor
        # clears sessionid on login redirects and continues with more requests.
        video_id = self._match_id(url)
        try:
            # _VALID_URL's id group admits characters outside the base-64 table,
            # e.g. a trailing '.' from a link pasted out of a sentence
            media_id = _id_to_pk(video_id)
        except (KeyError, TypeError, ValueError) as error:
            raise ExtractorError(
                f'{video_id!r} is not a valid Instagram shortcode', expected=True) from error
        item = self._download_media_info(media_id, video_id)
        if not item:
            # Deleted or not visible to this account is ordinary, not a bug to report
            raise ExtractorError(
                'Instagram returned no media item; it may have been deleted or is not '
                'visible to this account', expected=True)
        result = self._select_carousel_item(self._extract_product(item), url, video_id)
        return self._enrich_formats(result, media_id, video_id)

    def _select_carousel_item(self, result, url, video_id):
        # Share links to a single carousel slide carry ?img_index=N (1-based, and it
        # counts photo slides too). Honour it only with --no-playlist, so pasting a
        # browser URL still downloads the whole post and --playlist-items keeps working.
        if result.get('_type') != 'playlist':
            return result
        entries = traverse_obj(result, ('entries', ..., {dict}))
        index = int_or_none(traverse_obj(parse_qs(url), ('img_index', -1)))
        if not index or not 1 <= index <= len(entries):
            if index:
                # Never silently download a different slide than the link named
                self.report_warning(
                    f'This post has {len(entries)} item(s); ignoring img_index={index} '
                    'from the URL')
            return result
        if self._yes_playlist(video_id, f'{video_id}#{index}',
                              playlist_label='carousel', video_label='carousel item'):
            return result
        return entries[index - 1]


class InstagramHDRStoryIE(_InstagramHDRMixin, InstagramStoryIE):
    IE_NAME = 'instagram:story:hdr'
    IE_DESC = 'Instagram Stories with HDR formats'
    _NATIVE_IE = InstagramStoryIE
    _TESTS = [{
        'url': 'https://www.instagram.com/stories/pablo_quero_leite/',
        'only_matching': True,
    }, {
        'url': 'https://www.instagram.com/stories/pablo_quero_leite/1234567890/',
        'only_matching': True,
    }]

    def _extract_api(self, url):
        username, story_id = self._match_valid_url(url).group('user', 'id')
        if username == 'highlights' and not story_id:
            raise ExtractorError('Input URL is missing a highlight ID', expected=True)
        display_id = story_id or username
        webpage = self._download_webpage(
            url, display_id, impersonate=self._can_impersonate and self._is_web_app)
        user_info = self._search_json(r'"user":', webpage, 'user info', display_id, fatal=False)
        if not user_info:
            raise ExtractorError('Instagram Story user information is unavailable', expected=True)
        user_id = str(user_info.get('pk') or user_info.get('id') or '')
        if username != 'highlights' and not user_id:
            raise ExtractorError('Unable to extract user id', expected=True)
        reel_id = f'highlight:{story_id}' if username == 'highlights' else user_id
        reels = traverse_obj(self._download_json(
            f'{self._API_BASE_URL}/feed/reels_media/', display_id,
            query={'reel_ids': reel_id}, headers=self._api_headers,
            impersonate=self._can_impersonate and self._is_web_app), ('reels', {dict})) or {}
        reel = reels.get(reel_id) or {}
        highlights = traverse_obj(reel, ('items', ..., {dict}))
        if not highlights:
            raise ExtractorError('No accessible Stories were returned by Instagram', expected=True)
        only_story = username != 'highlights' and story_id and not self._yes_playlist(username, story_id)
        if only_story:
            # Select before detail lookups: a single Story must not query the rest.
            highlights = [item for item in highlights
                          if str(item.get('pk', '')).split('_')[0] == story_id]
        owner = reel.get('user') or user_info
        entries = []
        for item in highlights:
            product = {**item, 'user': {**(item.get('user') or {}), **owner}}
            entry = self._extract_product(product)
            if entry.get('formats'):
                entries.append(entry)
        if only_story:
            return next(iter(entries), None)
        return self.playlist_result(
            entries, playlist_id=story_id, playlist_title=reel.get('title') or f'Story by {username}')

    def _extract_product_media(self, product_media):
        if not _has_video(product_media):
            return self._image_fallback(
                InstagramBaseIE._extract_product_media(self, product_media))

        media_id = str(product_media.get('pk') or '')
        tray_manifest = traverse_obj(product_media, ('video_dash_manifest', {str})) or ''
        result = super()._extract_product_media(product_media)
        if not media_id or any(track['hdr_kind'] for track in _parse_manifest(tray_manifest)):
            return self._enrich_formats(result, media_id, media_id) if media_id else result
        # The tray may omit HDR even when it includes SDR DASH. Enrich only items
        # without an HDR manifest, using the same client and access protections.
        detailed_media = self._download_media_info(
            media_id, media_id, note='Downloading HDR story info', fatal=False)
        if detailed_media:
            detailed_result = super()._extract_product_media({**product_media, **detailed_media})
            if unpaired := _merge_native_formats(
                    result, detailed_result, self._plugin_flag('include_xhe_aac')):
                self._debug(
                    f'No detail formats paired for media id(s): {", ".join(unpaired)}')
        return self._enrich_formats(result, media_id, media_id)
