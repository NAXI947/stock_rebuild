"""Draw the Hermes console icon (no third-party packages) -> qmt_bridge/assets/hermes_console.ico.

Green rounded tile, white rising line chart with a gold dot, sizes 16-256 (PNG-in-ICO).
"""
import math
import struct
import sys
import zlib
from pathlib import Path

OUT = Path(__file__).resolve().parent.parent / "qmt_bridge" / "assets" / "hermes_console.ico"
GREEN_TOP, GREEN_BOTTOM = (22, 128, 96), (12, 84, 64)
WHITE = (255, 255, 255)
GOLD = (255, 196, 61)
POINTS = [(0.20, 0.70), (0.38, 0.52), (0.52, 0.62), (0.80, 0.30)]


def seg_dist(px, py, ax, ay, bx, by):
    dx, dy = bx - ax, by - ay
    t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / (dx * dx + dy * dy)))
    return math.hypot(px - (ax + t * dx), py - (ay + t * dy))


def render(n):
    ss, radius = 4, 0.22
    rows = []
    for y in range(n):
        row = bytearray()
        for x in range(n):
            r = g = b = a = 0.0
            for sy in range(ss):
                for sx in range(ss):
                    u, v = (x + (sx + 0.5) / ss) / n, (y + (sy + 0.5) / ss) / n
                    qx, qy = max(abs(u - 0.5) - (0.5 - radius), 0), max(abs(v - 0.5) - (0.5 - radius), 0)
                    if math.hypot(qx, qy) > radius:
                        continue
                    col = tuple(GREEN_TOP[i] + (GREEN_BOTTOM[i] - GREEN_TOP[i]) * v for i in range(3))
                    d = min(seg_dist(u, v, *POINTS[i], *POINTS[i + 1]) for i in range(len(POINTS) - 1))
                    if d < max(0.055, 1.6 / n):
                        col = WHITE
                    if math.hypot(u - POINTS[-1][0], v - POINTS[-1][1]) < max(0.09, 2.2 / n):
                        col = GOLD
                    r, g, b, a = r + col[0], g + col[1], b + col[2], a + 1
            if a:
                row += bytes([int(r / a), int(g / a), int(b / a), int(255 * a / (ss * ss))])
            else:
                row += b"\x00\x00\x00\x00"
        rows.append(bytes(row))
    return rows


def png(n, rows):
    raw = b"".join(b"\x00" + r for r in rows)

    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", n, n, 8, 6, 0, 0, 0)) +
            chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))


def main():
    sizes = [16, 24, 32, 48, 64, 128, 256]
    images = [png(n, render(n)) for n in sizes]
    offset = 6 + 16 * len(images)
    entries = b""
    for n, data in zip(sizes, images):
        entries += struct.pack("<BBBBHHII", n % 256, n % 256, 0, 0, 1, 32, len(data), offset)
        offset += len(data)
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_bytes(struct.pack("<HHH", 0, 1, len(images)) + entries + b"".join(images))
    print(OUT, OUT.stat().st_size)


if __name__ == "__main__":
    sys.exit(main())
