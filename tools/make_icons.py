#!/usr/bin/env python3
"""Regenerate the app icons in public/ (white diamond on #1a1a19). Stdlib only.

    python3 tools/make_icons.py

Icons are opaque and full-bleed square; the OS rounds the corners. The maskable
icon keeps the glyph well inside the central 80% safe zone.
"""
import os
import struct
import zlib

BG = (0x1A, 0x1A, 0x19)
FG = (0xFF, 0xFF, 0xFF)
SS = 4  # supersampling per axis, for smooth diamond edges

# name -> (pixels, diamond half-diagonal as a fraction of the size)
ICONS = {
    "icon-192.png": (192, 0.30),
    "icon-512.png": (512, 0.30),
    "icon-maskable-512.png": (512, 0.24),   # corners of the safe zone are at 0.40
    "apple-touch-icon.png": (180, 0.30),
}


def chunk(tag, body):
    crc = zlib.crc32(tag + body) & 0xFFFFFFFF
    return struct.pack(">I", len(body)) + tag + body + struct.pack(">I", crc)


def render(size, half):
    c = size / 2.0
    r = half * size
    rows = []
    for y in range(size):
        row = bytearray([0])  # filter type 0
        for x in range(size):
            hit = 0
            for sy in range(SS):
                dy = abs(y + (sy + 0.5) / SS - c)
                for sx in range(SS):
                    dx = abs(x + (sx + 0.5) / SS - c)
                    if dx + dy <= r:
                        hit += 1
            a = hit / float(SS * SS)
            row += bytes(int(round(BG[i] + (FG[i] - BG[i]) * a)) for i in range(3))
        rows.append(bytes(row))
    return rows


def write_png(path, size, half):
    ihdr = struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0)  # 8-bit RGB, opaque
    data = zlib.compress(b"".join(render(size, half)), 9)
    with open(path, "wb") as f:
        f.write(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) +
                chunk(b"IDAT", data) + chunk(b"IEND", b""))


def main():
    out = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "public")
    for name, (size, half) in ICONS.items():
        write_png(os.path.join(out, name), size, half)
        print("wrote", name)


if __name__ == "__main__":
    main()
