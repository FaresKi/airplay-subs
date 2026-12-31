import unittest

from airplay_subs.subtitles import (
    decode_subtitle_bytes,
    format_vtt_timestamp,
    normalize_to_vtt,
    parse_timestamp_sec,
)


class TestSubtitles(unittest.TestCase):
    def test_srt_to_vtt_with_bom_ass_and_pts(self) -> None:
        srt = (
            "\ufeff1\r\n"
            "00:00:01,250 --> 00:00:04,500\r\n"
            "{\\an8}Bonjour le monde!\r\n\r\n"
            "2\r\n"
            "00:00:05,000 --> 00:00:07,100\r\n"
            "Line 1\r\nLine 2\r\n"
        )
        vtt, max_end = normalize_to_vtt(srt, mpegts_pts=126000, offset_sec=0.0)
        self.assertTrue(vtt.startswith("WEBVTT\nX-TIMESTAMP-MAP=LOCAL:00:00:00.000,MPEGTS:126000\n"))
        self.assertIn("00:00:01.250 --> 00:00:04.500\nBonjour le monde!", vtt)
        self.assertNotIn("\\an8", vtt)
        self.assertIn("00:00:05.000 --> 00:00:07.100\nLine 1\nLine 2", vtt)
        self.assertAlmostEqual(max_end, 7.1, places=3)

    def test_vtt_offset_shift_and_negative_clamp(self) -> None:
        src = (
            "WEBVTT\n\n"
            "NOTE comment block\n\n"
            "00:00:01.000 --> 00:00:02.000\nToo early\n\n"
            "00:00:10.000 --> 00:00:12.500 align:center\nKept cue\n"
        )
        vtt, max_end = normalize_to_vtt(src, mpegts_pts=0, offset_sec=-2.5)
        self.assertNotIn("Too early", vtt)
        self.assertNotIn("NOTE", vtt)
        self.assertIn("00:00:07.500 --> 00:00:10.000 align:center\nKept cue", vtt)
        self.assertAlmostEqual(max_end, 10.0, places=3)

    def test_timestamp_roundtrip(self) -> None:
        self.assertAlmostEqual(parse_timestamp_sec("01:02:03,45"), 3723.45, places=3)
        self.assertEqual(format_vtt_timestamp(3723.45), "01:02:03.450")

    def test_decode_latin1_fallback(self) -> None:
        raw = "café".encode("latin-1")
        self.assertEqual(decode_subtitle_bytes(raw), "café")


if __name__ == "__main__":
    unittest.main()
