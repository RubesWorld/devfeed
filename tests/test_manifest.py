"""Web app manifest + icons: installable on a phone, nothing personal inside."""
import json
import os
import struct
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PUBLIC = os.path.join(ROOT, "public")
MANIFEST = os.path.join(PUBLIC, "manifest.json")

REQUIRED_KEYS = {"name", "short_name", "id", "start_url", "scope", "display",
                 "background_color", "theme_color", "icons"}


def load_manifest():
    with open(MANIFEST, encoding="utf-8") as f:
        return json.load(f)


def png_header(path):
    """Return (width, height, bit_depth, colour_type) from a PNG's IHDR."""
    with open(path, "rb") as f:
        data = f.read(33)
    assert data[:8] == b"\x89PNG\r\n\x1a\n", "%s: bad PNG signature" % path
    assert data[12:16] == b"IHDR", "%s: first chunk is not IHDR" % path
    return struct.unpack(">IIBB", data[16:26])


class ManifestTests(unittest.TestCase):
    def test_manifest_filename_is_json(self):
        # Python 3.9's http.server has no MIME type for .webmanifest.
        self.assertTrue(os.path.isfile(MANIFEST))
        self.assertFalse(os.path.exists(os.path.join(PUBLIC, "manifest.webmanifest")))

    def test_manifest_required_keys(self):
        m = load_manifest()
        self.assertEqual(set(m), REQUIRED_KEYS)  # exact set: no repo data, no orientation
        self.assertNotIn("orientation", m)
        self.assertEqual(m["name"], "Dev Feed")
        self.assertEqual(m["short_name"], "Dev Feed")
        self.assertEqual(m["id"], "./")
        self.assertEqual(m["start_url"], "./")
        self.assertEqual(m["scope"], "./")
        self.assertEqual(m["display"], "standalone")
        self.assertEqual(m["background_color"], "#0d0d0d")
        self.assertEqual(m["theme_color"], "#0d0d0d")

    def test_manifest_icons_declared(self):
        icons = load_manifest()["icons"]
        got = {(i["sizes"], i["type"], i["purpose"]) for i in icons}
        self.assertEqual(got, {
            ("192x192", "image/png", "any"),
            ("512x512", "image/png", "any"),
            ("512x512", "image/png", "maskable"),
        })

    def test_manifest_paths_relative(self):
        m = load_manifest()
        paths = [m["id"], m["start_url"], m["scope"]] + [i["src"] for i in m["icons"]]
        for p in paths:
            self.assertFalse(p.startswith("/"), p)
            self.assertNotIn("://", p)

    def test_icon_files_are_valid_pngs_of_declared_size(self):
        for icon in load_manifest()["icons"]:
            path = os.path.join(PUBLIC, icon["src"])
            self.assertTrue(os.path.isfile(path), icon["src"])
            w, h, depth, colour = png_header(path)
            self.assertEqual("%dx%d" % (w, h), icon["sizes"], icon["src"])
            self.assertEqual(colour, 2, "%s must be opaque RGB" % icon["src"])
            self.assertEqual(depth, 8)

    def test_apple_touch_icon_file(self):
        w, h, depth, colour = png_header(os.path.join(PUBLIC, "apple-touch-icon.png"))
        self.assertEqual((w, h), (180, 180))
        self.assertEqual(colour, 2)


INDEX = os.path.join(PUBLIC, "index.html")


def index_html():
    with open(INDEX, encoding="utf-8") as f:
        return f.read()


class IndexTests(unittest.TestCase):
    def test_index_links_relative(self):
        html = index_html()
        head = html[:html.index("</head>")]
        self.assertIn('<link rel="manifest" href="manifest.json">', head)
        self.assertIn('<link rel="apple-touch-icon" href="apple-touch-icon.png">', head)
        self.assertTrue(os.path.isfile(os.path.join(PUBLIC, "apple-touch-icon.png")))

    def test_head_meta_tags(self):
        head = index_html()
        head = head[:head.index("</head>")]
        for tag in (
            '<meta name="theme-color" content="#0d0d0d">',
            '<meta name="apple-mobile-web-app-capable" content="yes">',
            '<meta name="mobile-web-app-capable" content="yes">',
            '<meta name="apple-mobile-web-app-title" content="Dev Feed">',
            '<meta name="apple-mobile-web-app-status-bar-style" content="black">',
        ):
            self.assertIn(tag, head)

    def test_viewport_unchanged(self):
        html = index_html()
        self.assertIn('<meta name="viewport" content="width=device-width, initial-scale=1">', html)
        self.assertNotIn("viewport-fit", html)

    def test_no_service_worker(self):
        self.assertNotIn("serviceWorker", index_html())

    def test_render_sets_theme_color(self):
        html = index_html()
        start = html.index("function render() {")
        end = html.index("function setView(")
        body = html[start:end]
        early = body.index("if (!feed) return;")
        before = body[:early]
        self.assertIn("theme-color", before)
        self.assertIn("#0d0d0d", before)
        self.assertIn("#f7f4ee", before)


if __name__ == "__main__":
    unittest.main()
