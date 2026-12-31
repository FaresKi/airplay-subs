import os
import shutil
import subprocess
import tempfile
import unittest

from airplay_subs.mpegts import TS_PACKET_SIZE, extract_first_ts_pts


def _make_ts_packet_with_pts(pts: int, stream_id: int = 0xE0) -> bytes:
    # Encode 33-bit PTS into 5 PES bytes
    b0 = 0x21 | (((pts >> 30) & 0x07) << 1)
    b1 = (pts >> 22) & 0xFF
    b2 = 0x01 | (((pts >> 15) & 0x7F) << 1)
    b3 = (pts >> 7) & 0xFF
    b4 = 0x01 | ((pts & 0x7F) << 1)
    pes = bytes([0x00, 0x00, 0x01, stream_id, 0x00, 0x08, 0x80, 0x80, 0x05, b0, b1, b2, b3, b4])
    ts_hdr = bytes([0x47, 0x41, 0x00, 0x10])
    pkt = ts_hdr + pes
    return pkt + b"\xFF" * (TS_PACKET_SIZE - len(pkt))


class TestMpegTs(unittest.TestCase):
    def test_synthetic_pts_extraction(self) -> None:
        p1 = _make_ts_packet_with_pts(270000, stream_id=0xE0)
        p2 = _make_ts_packet_with_pts(126000, stream_id=0xC0)
        self.assertEqual(extract_first_ts_pts(p1 + p2), 126000)

    def test_non_ts_returns_none(self) -> None:
        self.assertIsNone(extract_first_ts_pts(b"\x00\x00\x00\x18ftypisom" * 30))
        self.assertIsNone(extract_first_ts_pts(b"short"))

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg/ffprobe not installed")
    def test_matches_ffprobe_on_real_ts(self) -> None:
        tmp = tempfile.mkdtemp(prefix="ts_pts_test_")
        try:
            ts_path = os.path.join(tmp, "sample.ts")
            subprocess.run(
                [
                    shutil.which("ffmpeg"),
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "color=c=black:s=160x90:d=1",
                    "-f",
                    "lavfi",
                    "-i",
                    "anullsrc=r=48000:cl=stereo:d=1",
                    "-c:v",
                    "libx264",
                    "-c:a",
                    "aac",
                    "-t",
                    "1",
                    ts_path,
                ],
                check=True,
            )
            ff_lines = subprocess.check_output(
                [
                    shutil.which("ffprobe"),
                    "-v",
                    "error",
                    "-show_entries",
                    "packet=pts",
                    "-of",
                    "default=noprint_wrappers=1:nokey=1",
                    ts_path,
                ],
                text=True,
            ).splitlines()
            expected = min(int(x) for x in ff_lines if x.strip().isdigit())
            with open(ts_path, "rb") as f:
                head = f.read(65536)
            self.assertEqual(extract_first_ts_pts(head), expected)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
