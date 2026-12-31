import base64
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer

from airplay_subs.hls import ProxyConfig, SessionStore, b64u_encode
from airplay_subs.server import ReusableThreadingHTTPServer, make_handler


class TestProxyEndToEnd(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.mkdtemp(prefix="airplay_subs_e2e_")
        cls.has_ffmpeg = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))
        cls.required_ref = "https://strict-cdn.example/embed/99"
        cls.expected_pts = 0

        if cls.has_ffmpeg:
            subprocess.run(
                [
                    shutil.which("ffmpeg"),
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "color=c=black:s=320x180:d=3",
                    "-f",
                    "lavfi",
                    "-i",
                    "anullsrc=r=48000:cl=stereo:d=3",
                    "-c:v",
                    "libx264",
                    "-t",
                    "3",
                    "-c:a",
                    "aac",
                    "-f",
                    "hls",
                    "-hls_time",
                    "3",
                    "-hls_playlist_type",
                    "vod",
                    "-hls_segment_filename",
                    os.path.join(cls.tmp, "seg%03d.ts"),
                    os.path.join(cls.tmp, "variant.m3u8"),
                ],
                check=True,
            )
            ff_pts = subprocess.check_output(
                [
                    shutil.which("ffprobe"),
                    "-v",
                    "error",
                    "-show_entries",
                    "packet=pts",
                    "-of",
                    "default=noprint_wrappers=1:nokey=1",
                    os.path.join(cls.tmp, "seg000.ts"),
                ],
                text=True,
            ).splitlines()
            cls.expected_pts = min(int(x) for x in ff_pts if x.strip().isdigit())
        else:
            with open(os.path.join(cls.tmp, "seg000.ts"), "wb") as f:
                f.write(b"\x47" + b"\x00" * 187)
            with open(os.path.join(cls.tmp, "variant.m3u8"), "w") as f:
                f.write("#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:4\n#EXTINF:3.0,\nseg000.ts\n#EXT-X-ENDLIST\n")

        with open(os.path.join(cls.tmp, "master.m3u8"), "w") as f:
            f.write(
                "#EXTM3U\n"
                "#EXT-X-VERSION:3\n"
                '#EXT-X-STREAM-INF:BANDWIDTH=800000,RESOLUTION=320x180,SUBTITLES="old"\n'
                "variant.m3u8\n"
            )
        with open(os.path.join(cls.tmp, "en.srt"), "w") as f:
            f.write("1\n00:00:01,000 --> 00:00:02,500\n{\\an8}Hello AirPlay!\n\n")

        tmp_dir = cls.tmp
        req_ref = cls.required_ref

        class MockCDN(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                if self.headers.get("Referer", "") != req_ref:
                    self.send_response(403)
                    self.end_headers()
                    return
                fpath = os.path.join(tmp_dir, self.path.lstrip("/"))
                if not os.path.isfile(fpath):
                    self.send_response(404)
                    self.end_headers()
                    return
                with open(fpath, "rb") as fp:
                    data = fp.read()
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        cls.cdn = HTTPServer(("127.0.0.1", 0), MockCDN)
        cls.cdn_port = cls.cdn.server_address[1]
        threading.Thread(target=cls.cdn.serve_forever, daemon=True).start()

        # Proxy 1: allow_private_upstream=True so local MockCDN works
        cls.store_allow = SessionStore(ProxyConfig(allow_private_upstream=True))
        cls.proxy_allow = ReusableThreadingHTTPServer(("127.0.0.1", 0), lambda *a, **kw: None)
        cls.allow_port = cls.proxy_allow.server_address[1]
        cls.proxy_allow.RequestHandlerClass = make_handler(
            cls.store_allow, cls.allow_port, lan_ip_override="127.0.0.1"
        )
        threading.Thread(target=cls.proxy_allow.serve_forever, daemon=True).start()

        # Proxy 2: default hardened config (allow_private_upstream=False)
        cls.store_strict = SessionStore(ProxyConfig(allow_private_upstream=False))
        cls.proxy_strict = ReusableThreadingHTTPServer(("127.0.0.1", 0), lambda *a, **kw: None)
        cls.strict_port = cls.proxy_strict.server_address[1]
        cls.proxy_strict.RequestHandlerClass = make_handler(
            cls.store_strict, cls.strict_port, lan_ip_override="127.0.0.1"
        )
        threading.Thread(target=cls.proxy_strict.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.proxy_allow.shutdown()
        cls.proxy_allow.server_close()
        cls.proxy_strict.shutdown()
        cls.proxy_strict.server_close()
        cls.cdn.shutdown()
        cls.cdn.server_close()
        cls.store_allow.cleanup_all()
        cls.store_strict.cleanup_all()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_strict_proxy_blocks_ssrf_loopback(self) -> None:
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.strict_port}/api/sessions",
            data=json.dumps({"streamUrl": f"http://127.0.0.1:{self.cdn_port}/master.m3u8"}).encode(),
            headers={"Content-Type": "application/json"},
        )
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req)
        self.assertEqual(ctx.exception.code, 403)
        ctx.exception.close()

    def test_full_hls_rewrite_signing_csrf_and_ffprobe(self) -> None:
        base = f"http://127.0.0.1:{self.allow_port}"
        req = urllib.request.Request(
            f"{base}/api/sessions",
            data=json.dumps({
                "streamUrl": f"http://127.0.0.1:{self.cdn_port}/master.m3u8",
                "subtitles": [{"label": "English", "lang": "en", "url": f"http://127.0.0.1:{self.cdn_port}/en.srt"}],
                "referer": self.required_ref,
                "title": "E2E Test",
            }).encode(),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req) as r:
            res = json.loads(r.read().decode())
        self.assertTrue(res["ok"])
        sid = res["sid"]

        # Master playlist rewrites variant & injects SUBTITLES without leaking ACA-Origin
        with urllib.request.urlopen(res["masterUrl"]) as r:
            self.assertIsNone(r.headers.get("Access-Control-Allow-Origin"))
            master = r.read().decode()
        self.assertIn('#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="airplay_subs"', master)
        self.assertIn('SUBTITLES="airplay_subs"', master)
        self.assertNotIn('SUBTITLES="old"', master)
        self.assertIn("/variant.m3u8?u=", master)
        self.assertIn("&s=", master)

        # Unsigned / tampered segment proxy request must be rejected with 403
        tampered = f"{base}/p/{sid}/seg.ts?u={b64u_encode(f'http://127.0.0.1:{self.cdn_port}/seg000.ts')}&s=deadbeef"
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(tampered)
        self.assertEqual(ctx.exception.code, 403)
        ctx.exception.close()

        # Valid VTT contains exact probed PTS and cleaned SRT cue
        with urllib.request.urlopen(f"{base}/p/{sid}/subs/0.vtt") as r:
            vtt = r.read().decode()
        self.assertIn(f"X-TIMESTAMP-MAP=LOCAL:00:00:00.000,MPEGTS:{self.expected_pts}", vtt)
        self.assertIn("00:00:01.000 --> 00:00:02.500\nHello AirPlay!", vtt)

        # Offset mutation without X-Session-Token must fail with 403
        req_no_tok = urllib.request.Request(
            f"{base}/api/sessions/{sid}/offset",
            data=json.dumps({"offsetSec": 1.0}).encode(),
            headers={"Content-Type": "application/json"},
        )
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req_no_tok)
        self.assertEqual(ctx.exception.code, 403)
        ctx.exception.close()

        # Extract token from player HTML and shift offset +1.0s
        with urllib.request.urlopen(res["playUrl"]) as r:
            player_html = r.read().decode()
        m = re.search(r'const ctlToken = "([^"]+)"', player_html)
        self.assertIsNotNone(m)
        ctl_token = m.group(1)

        req_ok = urllib.request.Request(
            f"{base}/api/sessions/{sid}/offset",
            data=json.dumps({"offsetSec": 1.0}).encode(),
            headers={"Content-Type": "application/json", "X-Session-Token": ctl_token},
        )
        with urllib.request.urlopen(req_ok) as r:
            self.assertEqual(json.loads(r.read().decode())["offsetSec"], 1.0)

        with urllib.request.urlopen(f"{base}/p/{sid}/subs/0.vtt") as r:
            vtt_shifted = r.read().decode()
        self.assertIn("00:00:02.000 --> 00:00:03.500", vtt_shifted)

        if self.has_ffmpeg:
            probe = subprocess.check_output(
                [
                    shutil.which("ffprobe"),
                    "-v",
                    "error",
                    "-show_entries",
                    "stream=codec_type,codec_name",
                    "-of",
                    "compact",
                    res["masterUrl"],
                ],
                text=True,
            )
            self.assertIn("codec_name=h264|codec_type=video", probe)
            self.assertIn("codec_name=aac|codec_type=audio", probe)
            self.assertIn("codec_name=webvtt|codec_type=subtitle", probe)

    def test_get_cast_csp_fallback_redirect(self) -> None:
        base = f"http://127.0.0.1:{self.allow_port}"
        tok = base64.urlsafe_b64encode(
            json.dumps({
                "streamUrl": f"http://127.0.0.1:{self.cdn_port}/master.m3u8",
                "referer": self.required_ref,
            }).encode()
        ).decode().rstrip("=")

        class NoRedir(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, headers, newurl):
                return None

        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.build_opener(NoRedir).open(f"{base}/cast?p={tok}")
        self.assertEqual(ctx.exception.code, 302)
        self.assertIn("/play/", ctx.exception.headers.get("Location", ""))
        ctx.exception.close()


if __name__ == "__main__":
    unittest.main()
