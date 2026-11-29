import re
import unittest
from pathlib import Path

from prod_smoke import WASM, server_banner_ok

CADDYFILE = Path(__file__).resolve().parent.parent / "Caddyfile.prod"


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


class EdgeCacheMatcherTest(unittest.TestCase):
    """The edge's @immutable and @revalidate path regexes (RE2, a subset Python reads the same)."""

    @classmethod
    def setUpClass(cls):
        text = CADDYFILE.read_text(encoding="utf-8")
        cls.immutable = re.search(r"^\s*@immutable path_regexp (\S+)$", text, re.M).group(1)
        cls.revalidate = re.search(r"^\s*@revalidate not path_regexp (\S+)$", text, re.M).group(1)

    def test_matchers_are_complements(self):
        self.assertEqual(self.immutable, self.revalidate)

    def test_hashed_files_are_immutable(self):
        for path in ("/web-40001c0ffcae3f29_bg.wasm", "/web-f363c7838a9b70b_bg.wasm", "/web-b31cb4d671b429b.js",
                     "/web-1a2b_bg.wasm", "/main-e822a604a68d1679.css", "/boot-89cc7da764fd3d90.js",
                     "/fonts/newsreader-normal-latin.woff2"):
            with self.subTest(path=path):
                self.assertTrue(re.search(self.immutable, path))

    def test_other_files_revalidate(self):
        for path in ("/", "/index.html", "/sw.js", "/boot.js", "/manifest.webmanifest", "/robots.txt",
                     "/assets/rotaria-mark.svg", "/icons/icon-192.png", "/web-0123456789abcdef0_bg.wasm",
                     "/web-_bg.wasm", "/x/web-1a2b_bg.wasm"):
            with self.subTest(path=path):
                self.assertFalse(re.search(self.immutable, path))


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
