import unittest
from pathlib import Path

from yt_dlp.globals import plugin_dirs


# Keep the test bound to this checkout even when another plugin wheel is installed.
plugin_dirs.value = [str(Path(__file__).resolve().parents[2])]
from yt_dlp_plugins.extractor import instagram_hdr as PLUGIN_MODULE


def video_manifest(codec, tag='video', properties='', adaptation_url=''):
    return f'''<MPD><Period><AdaptationSet contentType="video">
      {adaptation_url}
      {properties}
      <Representation id="video" codecs="{codec}" FBEncodingTag="{tag}">
        <BaseURL>https://cdn.example/video.mp4</BaseURL>
      </Representation>
    </AdaptationSet></Period></MPD>'''


def cicp_properties(transfer):
    return f'''
      <EssentialProperty schemeIdUri="urn:mpeg:mpegB:cicp:ColourPrimaries" value="9"/>
      <EssentialProperty schemeIdUri="urn:mpeg:mpegB:cicp:TransferCharacteristics" value="{transfer}"/>
    '''


class HDRMetadataReviewTests(unittest.TestCase):
    def assert_hdr_kind(self, manifest, expected):
        tracks = PLUGIN_MODULE._parse_manifest(manifest)
        self.assertEqual(len(tracks), 1)
        self.assertEqual(tracks[0]['hdr_kind'], expected)

    def test_explicit_sdr_transfer_is_not_overridden_by_hdr_name(self):
        for codec, properties in (
            ('vp09.02.40.10.01.09.01.09.00', ''),
            ('vp09.02.40.10', cicp_properties(1)),
            ('av01.0.08M.10.0.110.09.01.09.0', ''),
        ):
            with self.subTest(codec=codec, properties=bool(properties)):
                self.assert_hdr_kind(video_manifest(codec, 'dash-hdr', properties), None)

    def test_explicit_pq_transfer_is_not_overridden_by_hlg_name(self):
        for codec, properties in (
            ('vp09.02.40.10.01.09.16.09.00', ''),
            ('vp09.02.40.10', cicp_properties(16)),
            ('av01.0.08M.10.0.110.09.16.09.0', ''),
        ):
            with self.subTest(codec=codec, properties=bool(properties)):
                self.assert_hdr_kind(video_manifest(codec, 'dash-hlg', properties), 'HDR10')

    def test_hdr_metadata_without_name_heuristics_is_detected(self):
        for codec, properties, expected in (
            ('vp09.02.40.10.01.09.18.09.00', '', 'HLG'),
            ('vp09.02.40.10.01.09.16.09.00', '', 'HDR10'),
            ('av01.0.08M.10.0.110.09.18.09.0', '', 'HLG'),
            ('av01.0.08M.10.0.110.09.16.09.0', '', 'HDR10'),
            ('vp09.02.40.10', cicp_properties(18), 'HLG'),
            ('vp09.02.40.10', cicp_properties(16), 'HDR10'),
        ):
            with self.subTest(codec=codec, expected=expected, properties=bool(properties)):
                self.assert_hdr_kind(video_manifest(codec, properties=properties), expected)

    def test_transfer_alone_is_enough_without_a_primaries_property(self):
        # The manifest states the transfer characteristic outright; requiring an
        # hdr/hlg/pq name on top of it rejected only genuine HDR
        transfer_only = (
            '<SupplementalProperty schemeIdUri="urn:mpeg:mpegB:cicp:'
            'TransferCharacteristics" value="%s"/>')
        for codec, transfer, expected in (
            ('vp09.02.10.10', 18, 'HLG'),
            ('vp09.02.10.10', 16, 'HDR10'),
            ('av01.0.08M.10', 18, 'HLG'),
            ('av01.0.08M.10', 16, 'HDR10'),
            # 1 is BT.709: an explicit SDR transfer still wins
            ('vp09.02.10.10', 1, None),
        ):
            with self.subTest(codec=codec, transfer=transfer):
                self.assert_hdr_kind(video_manifest(
                    codec, tag='video', properties=transfer_only % transfer), expected)

    def test_transfer_names_without_cicp_are_recognised(self):
        for tag, expected in (
            ('arib-std-b67', 'HLG'),
            ('smpte2084', 'HDR10'),
            ('dash_r2evevp9-hdr_q90', 'HDR'),
            ('dash_r2evevp9_q90', None),
        ):
            with self.subTest(tag=tag):
                self.assert_hdr_kind(video_manifest('vp09.02.40.10', tag=tag), expected)

    def test_unparsable_cicp_value_behaves_like_an_absent_property(self):
        # A single malformed value= used to read as CICP 0 and drop the ladder
        for primaries in ('', 'value=""', 'value="nine"'):
            with self.subTest(primaries=primaries):
                self.assert_hdr_kind(video_manifest('vp09.02.40.10', properties=(
                    f'<EssentialProperty schemeIdUri="urn:mpeg:mpegB:cicp:ColourPrimaries" {primaries}/>'
                    '<EssentialProperty schemeIdUri="urn:mpeg:mpegB:cicp:'
                    'TransferCharacteristics" value="18"/>')), 'HLG')

    def test_an_empty_representation_does_not_swallow_the_next_one(self):
        tracks = PLUGIN_MODULE._parse_manifest('''<MPD><Period>
          <AdaptationSet contentType="video">
            <Representation id="ghost" codecs="vp09.02.10.10" width="426" height="240"
              bandwidth="100000" mimeType="video/mp4" FBEncodingTag="dash_vp9_hlg_hdr_240" />
            <Representation id="real" codecs="vp09.02.40.10.01.09.18.09.00" width="1080"
              height="1920" bandwidth="8000000" mimeType="video/mp4">
              <BaseURL>https://cdn.example/real.mp4</BaseURL>
            </Representation>
          </AdaptationSet></Period></MPD>''')
        self.assertEqual(len(tracks), 1)
        self.assertEqual(
            (tracks[0]['id'], tracks[0]['width_int'], tracks[0]['height_int'],
             tracks[0]['bandwidth_int'], tracks[0]['url'], tracks[0]['hdr_kind']),
            ('real', 1080, 1920, 8000000, 'https://cdn.example/real.mp4', 'HLG'))

    def test_an_empty_representations_tag_does_not_promote_its_siblings(self):
        self.assert_hdr_kind('''<MPD><Period><AdaptationSet contentType="video">
          <Representation id="ghost" codecs="vp09.02.10.10" FBEncodingTag="dash_vp9_hlg_hdr_240" />
          <Representation id="plain" codecs="vp09.02.40.10" mimeType="video/mp4">
            <BaseURL>https://cdn.example/plain.mp4</BaseURL>
          </Representation>
        </AdaptationSet></Period></MPD>''', None)

    def test_commented_out_representations_are_not_formats(self):
        tracks = PLUGIN_MODULE._parse_manifest('''<MPD><Period>
          <AdaptationSet contentType="video">
            <!-- <Representation id="dead" mimeType="video/mp4"
                codecs="vp09.02.10.10.01.09.18.09.00" width="1080" height="1920"
                bandwidth="1000000"><BaseURL>https://stale.example/x.mp4</BaseURL></Representation> -->
            <Representation id="live" mimeType="video/mp4" bandwidth="2000000"
                codecs="vp09.02.40.10.01.09.18.09.00" width="1080" height="1920">
              <BaseURL>https://cdn.example/live.mp4</BaseURL>
            </Representation>
          </AdaptationSet></Period></MPD>''')
        self.assertEqual([track['url'] for track in tracks], ['https://cdn.example/live.mp4'])

    def test_comment_text_does_not_drive_the_hdr_heuristic(self):
        self.assert_hdr_kind('''<MPD><Period><AdaptationSet contentType="video">
          <!-- hdr grading notes: hlg pass -->
          <Representation id="plain" codecs="vp09.02.40.10" mimeType="video/mp4">
            <BaseURL>https://cdn.example/plain.mp4</BaseURL>
          </Representation>
        </AdaptationSet></Period></MPD>''', None)

    def test_a_generic_hdr_name_keeps_a_non_sdr_dynamic_range(self):
        # yt-dlp only knows SDR/HDR10/HDR10+/HDR12/HLG/DV, so it renders no HDR column
        # for the bare value and -S hdr ranks it below HLG. The value must still stay
        # non-SDR, or the verify and HEVC post-processors stop running on it.
        track = PLUGIN_MODULE._parse_manifest(
            video_manifest('vp09.02.40.10', tag='dash_r2evevp9-hdr_q90'))[0]
        fmt = PLUGIN_MODULE._video_format(track, 0)
        self.assertEqual(fmt['dynamic_range'], 'HDR')
        self.assertEqual(fmt['format_note'], 'DASH video, HDR')
        self.assertTrue(fmt['format_id'].startswith('hdr-'))

    def test_hdr_text_in_adaptation_base_url_is_not_metadata(self):
        for url in (
            '<BaseURL>https://cdn.example/hdr/</BaseURL>',
            '<BaseURL>https://cdn.example/hlg-pq/</BaseURL>',
        ):
            with self.subTest(url=url):
                self.assert_hdr_kind(video_manifest(
                    'vp09.02.40.10', adaptation_url=url), None)


if __name__ == '__main__':
    unittest.main()
