import unittest

from prod_smoke import WASM, server_banner_ok


class WasmNameTest(unittest.TestCase):
    """Trunk writes the bundle hash as unpadded hex, so it can be 1 to 16 characters."""

    def found(self, name: str) -> str | None:
        match = WASM.search(f'<link rel="preload" href="/{name}" as="fetch">')
        return match and match.group(1)

    def test_hashed_names_are_found(self):
        for name in ("web-40001c0ffcae3f29_bg.wasm", "web-f363c7838a9b70b_bg.wasm", "web-1a2b_bg.wasm"):
            with self.subTest(name=name):
                self.assertEqual(self.found(name), name)

    def test_other_names_are_not(self):
        for name in ("web-_bg.wasm", "web-0123456789abcdef0_bg.wasm", "web-F363C7838A9B70B_bg.wasm",
                     "web-f363c7838a9b70g_bg.wasm", "web-f363c7838a9b70b.wasm", "web_bg.wasm"):
            with self.subTest(name=name):
                self.assertIsNone(self.found(name))


class ServerBannerTest(unittest.TestCase):
    def test_absent_header_passes(self):
        self.assertTrue(server_banner_ok({}))

    def test_cloudflare_passes(self):
        self.assertTrue(server_banner_ok({"server": "cloudflare"}))

    def test_origin_banners_fail(self):
        for banner in ("Caddy", "nginx/1.27", "Cloudflare", "cloudflare-nginx", ""):
            with self.subTest(banner=banner):
                self.assertFalse(server_banner_ok({"server": banner}))


if __name__ == "__main__":
    unittest.main()
