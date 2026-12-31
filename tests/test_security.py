import unittest

from airplay_subs.security import SecurityError, UrlSigner, is_local_client, validate_upstream_url


class TestSecurity(unittest.TestCase):
    def test_blocks_private_and_special_urls_by_default(self) -> None:
        for bad in (
            "http://127.0.0.1:8080/secret",
            "http://[::1]/secret",
            "http://10.0.0.1/admin",
            "http://192.168.1.1/status",
            "http://169.254.169.254/latest/meta-data/",
            "file:///etc/passwd",
            "ftp://example.com/video.mp4",
            "https://user:pass@1.1.1.1/video.m3u8",
        ):
            with self.subTest(url=bad):
                with self.assertRaises(SecurityError):
                    validate_upstream_url(bad, allow_private=False)

    def test_allows_private_when_explicitly_enabled(self) -> None:
        self.assertEqual(
            validate_upstream_url("http://127.0.0.1:9999/master.m3u8", allow_private=True),
            "http://127.0.0.1:9999/master.m3u8",
        )
        # Still blocks non-http schemes even with allow_private=True
        with self.assertRaises(SecurityError):
            validate_upstream_url("file:///etc/passwd", allow_private=True)

    def test_allows_public_ip_literal(self) -> None:
        self.assertEqual(
            validate_upstream_url("https://1.1.1.1/stream.m3u8", allow_private=False),
            "https://1.1.1.1/stream.m3u8",
        )

    def test_url_signer_binds_session_and_url(self) -> None:
        signer = UrlSigner(key=b"test-secret-key-0123456789abcdef")
        sig = signer.sign("sidA", "https://cdn.example/seg0.ts")
        self.assertTrue(signer.verify("sidA", "https://cdn.example/seg0.ts", sig))
        self.assertFalse(signer.verify("sidB", "https://cdn.example/seg0.ts", sig))
        self.assertFalse(signer.verify("sidA", "https://cdn.example/seg1.ts", sig))
        self.assertFalse(signer.verify("sidA", "https://cdn.example/seg0.ts", "bad"))

    def test_is_local_client(self) -> None:
        self.assertTrue(is_local_client("127.0.0.1"))
        self.assertTrue(is_local_client("::1"))
        self.assertFalse(is_local_client("8.8.8.8"))


if __name__ == "__main__":
    unittest.main()
