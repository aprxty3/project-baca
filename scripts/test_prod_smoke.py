import unittest

from prod_smoke import server_banner_ok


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
