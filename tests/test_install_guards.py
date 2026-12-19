"""Install-like-an-app guards (#12): full icon content, manifest scope, theme-color,
external links, published files and how the real handler serves them. These go
beyond the header-level checks in test_manifest.py.
"""
import functools
import http.client
import importlib.util
import json
import os
import re
import struct
import sys
import threading
import unittest
import zlib
from urllib.parse import urljoin, urlsplit

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PUBLIC = os.path.join(ROOT, "public")
sys.path.insert(0, ROOT)
import devfeed  # noqa: E402

ICONS = {"icon-192.png": 192, "icon-512.png": 512,
         "icon-maskable-512.png": 512, "apple-touch-icon.png": 180}
BG = (0x1A, 0x1A, 0x19)
FG = (0xFF, 0xFF, 0xFF)


def read(name):
    with open(os.path.join(PUBLIC, name), encoding="utf-8") as f:
        return f.read()


def chunks(path):
    """Every chunk of a PNG, CRC-checked: [(type, body)]."""
    with open(path, "rb") as f:
        data = f.read()
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    out, i = [], 8
    while i < len(data):
        (n,) = struct.unpack(">I", data[i:i + 4])
        tag, body = data[i + 4:i + 8], data[i + 8:i + 8 + n]
        (crc,) = struct.unpack(">I", data[i + 8 + n:i + 12 + n])
        if zlib.crc32(tag + body) & 0xFFFFFFFF != crc:
            raise ValueError("%s: bad CRC on %r" % (path, tag))
        out.append((tag, body))
        i += 12 + n
    return out


def decode(path):
    """8-bit RGB, non-interlaced PNG -> list of rows of (r, g, b)."""
    cs = chunks(path)
    w, h, depth, colour, _, _, interlace = struct.unpack(">IIBBBBB", cs[0][1])
    assert (depth, colour, interlace) == (8, 2, 0), path
    raw = zlib.decompress(b"".join(b for t, b in cs if t == b"IDAT"))
    stride = 3 * w
    assert len(raw) == h * (stride + 1), "%s: IDAT has the wrong length" % path
    rows, prev = [], bytearray(stride)
    for y in range(h):
        ft = raw[y * (stride + 1)]
        line = bytearray(raw[y * (stride + 1) + 1:(y + 1) * (stride + 1)])
        for x in range(stride):
            a = line[x - 3] if x >= 3 else 0
            b = prev[x]
            c = prev[x - 3] if x >= 3 else 0
            if ft == 1:
                line[x] = (line[x] + a) & 0xFF
            elif ft == 2:
                line[x] = (line[x] + b) & 0xFF
            elif ft == 3:
                line[x] = (line[x] + (a + b) // 2) & 0xFF
            elif ft == 4:
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                pr = a if pa <= pb and pa <= pc else (b if pb <= pc else c)
                line[x] = (line[x] + pr) & 0xFF
            elif ft != 0:
                raise ValueError("%s: bad filter %d" % (path, ft))
        rows.append([tuple(line[i:i + 3]) for i in range(0, stride, 3)])
        prev = line
    return rows


class IconContent(unittest.TestCase):
    """test_manifest.py only reads the first 33 bytes of each PNG."""

    @classmethod
    def setUpClass(cls):
        cls.px = {n: decode(os.path.join(PUBLIC, n)) for n in ICONS}

    def test_whole_file_is_a_valid_png(self):
        # A truncated or half-written PNG passes the IHDR-only check today.
        for name in ICONS:
            cs = chunks(os.path.join(PUBLIC, name))
            self.assertEqual(cs[0][0], b"IHDR", name)
            self.assertEqual(cs[-1][0], b"IEND", name)
            self.assertTrue(any(t == b"IDAT" for t, _ in cs), name)

    def test_no_transparency_or_metadata_chunks(self):
        # Colour type 2 + a tRNS chunk makes the background colour transparent while the
        # "opaque RGB" test still passes; text/exif/time chunks can carry personal data.
        bad = {b"tRNS", b"tEXt", b"zTXt", b"iTXt", b"eXIf", b"tIME"}
        for name in ICONS:
            tags = {t for t, _ in chunks(os.path.join(PUBLIC, name))}
            self.assertFalse(tags & bad, "%s has %s" % (name, tags & bad))

    def test_full_bleed_background_and_white_glyph(self):
        # Spec: white diamond on #1a1a19, full-bleed square. Nothing checks colours today.
        for name, size in ICONS.items():
            px = self.px[name]
            for x, y in ((0, 0), (size - 1, 0), (0, size - 1), (size - 1, size - 1)):
                self.assertEqual(px[y][x], BG, "%s corner %s" % (name, (x, y)))
            self.assertEqual(px[size // 2][size // 2], FG, name + " centre")

    def test_only_background_glyph_and_antialias_greys(self):
        for name in ICONS:
            for row in self.px[name]:
                for r, g, b in row:
                    t = (r - BG[0]) / float(FG[0] - BG[0])
                    self.assertAlmostEqual(g, BG[1] + t * (FG[1] - BG[1]), delta=1.01)
                    self.assertAlmostEqual(b, BG[2] + t * (FG[2] - BG[2]), delta=1.01)

    def test_maskable_glyph_inside_safe_zone(self):
        # Safe zone: circle of radius 40% of the icon, centred. Nothing measures it today.
        px, size = self.px["icon-maskable-512.png"], 512
        c, r = size / 2.0, 0.40 * size
        for y, row in enumerate(px):
            for x, p in enumerate(row):
                if p != BG:
                    for cx, cy in ((x, y), (x + 1, y), (x, y + 1), (x + 1, y + 1)):
                        self.assertLessEqual(((cx - c) ** 2 + (cy - c) ** 2) ** 0.5, r,
                                             "glyph pixel %s outside safe zone" % ((x, y),))

    def test_committed_icons_match_the_generator(self):
        # tools/make_icons.py is never run by any test; committed PNGs can drift from it.
        spec = importlib.util.spec_from_file_location(
            "make_icons", os.path.join(ROOT, "tools", "make_icons.py"))
        mk = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mk)
        for name in ("apple-touch-icon.png", "icon-192.png"):
            size, half = mk.ICONS[name]
            want = [[tuple(row[1 + 3 * x:4 + 3 * x]) for x in range(size)]
                    for row in mk.render(size, half)]
            self.assertEqual(self.px[name], want, name)


class ManifestPaths(unittest.TestCase):
    """test_manifest_paths_relative only rejects a leading '/' and '://'."""

    def test_paths_resolve_inside_scope_at_root_and_subpath(self):
        m = json.loads(read("manifest.json"))
        # `id` is left out: browsers resolve it against the start URL's *origin*, not the
        # manifest directory, so it never stays inside a subpath scope.
        paths = [m["start_url"], m["scope"]] + [i["src"] for i in m["icons"]]
        for base in ("http://127.0.0.1:8321/manifest.json",
                     "https://rubesworld.github.io/devfeed/manifest.json"):
            scope = urljoin(base, m["scope"])
            for p in paths:
                # '\\host\x', 'data:', 'javascript:', '../x' all pass the existing check.
                self.assertNotIn("\\", p)
                self.assertNotIn(":", p)
                u = urljoin(base, p)
                self.assertEqual(urlsplit(u).netloc, urlsplit(base).netloc, p)
                self.assertTrue(u.startswith(scope), "%s escapes scope at %s" % (p, base))


class ThemeColor(unittest.TestCase):
    def render_body(self):
        html = read("index.html")
        return html[html.index("function render() {"):html.index("function setView(")]

    def test_mapping_is_not_swapped(self):
        # The existing test passes if the two colours are swapped or the view test is wrong.
        body = self.render_body()
        self.assertRegex(
            body, r"""view\s*===\s*'shiplog'\s*\?\s*'#f7f4ee'\s*:\s*'#0d0d0d'""")

    def test_theme_color_update_cannot_kill_the_page(self):
        # If the meta is ever missing (template edit, an extension stripping it), an
        # unguarded querySelector(...).setAttribute throws in the first render(), so
        # refresh() and setInterval never run and the page sits on "loading…" forever.
        body = self.render_body()
        self.assertNotRegex(
            body, r"""querySelector\('meta\[name="theme-color"\]'\)\s*\.setAttribute""")


class ExternalLinks(unittest.TestCase):
    def test_every_anchor_opens_outside_the_app(self):
        # Spec: GitHub links leave the installed app. Not tested anywhere today; one new
        # anchor without target=_blank navigates the standalone window away from devfeed.
        lines = read("index.html").splitlines()
        for i, line in enumerate(lines):
            m = re.search(r"const (\w+) = el\('a'", line)
            if m:
                window = "\n".join(lines[i:i + 4])
                self.assertIn("%s.target = '_blank'" % m.group(1), window,
                              "anchor at index.html:%d" % (i + 1))


class PublishedFiles(unittest.TestCase):
    def test_only_known_pngs_in_public(self):
        # demo.yml now copies public/*.png to the public Pages site. Any PNG that lands in
        # public/ (a feed screenshot for the README, say) is published to the internet.
        pngs = {f for f in os.listdir(PUBLIC) if f.lower().endswith(".png")}
        self.assertEqual(pngs, set(ICONS))


class Served(unittest.TestCase):
    """The real handler on loopback: spec Verify step 2 is only in CI shell, not tests."""

    @classmethod
    def setUpClass(cls):
        cfg = {**devfeed.DEFAULTS, "bind": "127.0.0.1", "port": 0, "board": {},
               "hosts": ["mini.tailnet.ts.net"]}
        handler = functools.partial(type("H", (devfeed.Handler,), {"cfg": cfg}),
                                    directory=PUBLIC)
        cls.server = devfeed.Server(("127.0.0.1", 0), handler)
        cfg["port"] = cls.port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def get(self, path):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        c.request("GET", path)
        r = c.getresponse()
        out = (r.status, r.getheader("Content-Type", ""), r.getheader("Cache-Control", ""),
               r.read())
        c.close()
        return out

    def test_manifest_and_icons_served_with_right_types_and_no_cache(self):
        status, ctype, cache, body = self.get("/manifest.json")
        self.assertEqual(status, 200)
        self.assertTrue(ctype.startswith("application/json"), ctype)
        self.assertEqual(cache, "no-cache")
        self.assertEqual(json.loads(body)["display"], "standalone")
        for name in ICONS:
            status, ctype, cache, body = self.get("/" + name)
            self.assertEqual((status, ctype, cache), (200, "image/png", "no-cache"), name)
            self.assertEqual(body[:8], b"\x89PNG\r\n\x1a\n")


if __name__ == "__main__":
    unittest.main()
