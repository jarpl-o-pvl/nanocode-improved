#!/usr/bin/env python3
"""Build the NanoCode pixel cat sprite sheet (``nanocode/web/cat-sprite.png``).

The cat is drawn pixel by pixel with the standard library only.  Every frame
has the same size (32x28); frames are placed in one horizontal strip.  The web
UI shows one frame at a time with ``image-rendering: pixelated``.

Frame order (34 frames):
    idle 0-7, thinking 8-11, coding 12-15, creating 16-19,
    searching 20-23, downloading 24-27, error 28-29, success 30-33
"""

from __future__ import annotations

import struct
import sys
import zlib
from pathlib import Path

W, H = 32, 28

PALETTE = {
    ".": (0, 0, 0, 0),
    "O": (255, 122, 26, 255),   # bright orange fur
    "D": (217, 91, 10, 255),    # darker orange shading
    "K": (10, 7, 5, 255),       # black details
}

# state -> list of frame specs
FRAMES: list[tuple[str, list[dict]]] = [
    ("idle", [
        {},
        {"head_dy": 1},
        {},
        {"paw": 1},
        {"paw": 2, "head_dy": -1},
        {"paw": 2, "tail": 0},
        {"paw": 1},
        {"tail": 1},
    ]),
    ("thinking", [
        {"head_dy": 1, "tail": 1},
        {"head_dy": 2, "head_dx": 1, "tail": 0},
        {"head_dy": 1, "head_dx": 1, "tail": -1},
        {"head_dy": 1, "tail": 0},
    ]),
    ("coding", [
        {"paw": 1, "paw_left": 0, "head_dy": 1},
        {"paw": 0, "paw_left": 1, "head_dy": 1},
        {"paw": 1, "paw_left": 0, "head_dy": 0},
        {"paw": 0, "paw_left": 1, "head_dy": 1},
    ]),
    ("creating", [
        {"paw": 1},
        {"paw": 2},
        {"paw": 2, "tail": 1},
        {"paw": 1},
    ]),
    ("searching", [
        {"head_dx": -1, "head_dy": 1},
        {"head_dx": 0, "head_dy": 2, "ear_twitch": 1},
        {"head_dx": 1, "head_dy": 1},
        {"head_dx": 0, "head_dy": 1, "ear_twitch": 1},
    ]),
    ("downloading", [
        {"paw": 2, "tail": 1},
        {"paw": 2, "tail": -1},
        {"paw": 3, "tail": 1},
        {"paw": 2, "tail": -1},
    ]),
    ("error", [
        {"head_dy": 2, "ear_twitch": 1},
        {"head_dy": 2, "tail": -1, "ear_twitch": 1},
    ]),
    ("success", [
        {"paw": 3, "head_dy": -1, "eyes": "happy", "tail": 1},
        {"paw": 3, "head_dy": -1, "eyes": "happy", "tail": -1},
        {"paw": 2, "head_dy": 0, "eyes": "happy", "tail": 0},
        {"paw": 3, "head_dy": -1, "eyes": "happy", "tail": -1},
    ]),
]

STATE_ORDER = ["idle", "thinking", "coding", "creating", "searching", "downloading", "error", "success"]


def frame_ranges() -> dict[str, tuple[int, int]]:
    ranges: dict[str, tuple[int, int]] = {}
    idx = 0
    for state, frames in FRAMES:
        ranges[state] = (idx, len(frames))
        idx += len(frames)
    return ranges


class Canvas:
    def __init__(self) -> None:
        self.px = [["." for _ in range(W)] for _ in range(H)]

    def set(self, x: int, y: int, ch: str) -> None:
        if 0 <= x < W and 0 <= y < H:
            self.px[y][x] = ch

    def ellipse(self, cx: float, cy: float, rx: float, ry: float, ch: str = "O") -> None:
        for y in range(H):
            dy = (y - cy) / ry
            if abs(dy) > 1:
                continue
            dx = rx * (1 - dy * dy) ** 0.5
            for x in range(int(cx - dx + 0.5), int(cx + dx + 0.5) + 1):
                self.set(x, y, ch)

    def triangle(self, a: tuple[float, float], b: tuple[float, float], c: tuple[float, float], ch: str) -> None:
        xs = [a[0], b[0], c[0]]
        ys = [a[1], b[1], c[1]]
        x0, x1 = int(min(xs)), int(max(xs)) + 1
        y0, y1 = int(min(ys)), int(max(ys)) + 1

        def sign(p1, p2, p3) -> float:
            return (p1[0] - p3[0]) * (p2[1] - p3[1]) - (p2[0] - p3[0]) * (p1[1] - p3[1])

        for y in range(y0, y1 + 1):
            for x in range(x0, x1 + 1):
                pt = (x + 0.5, y + 0.5)
                d1 = sign(pt, a, b)
                d2 = sign(pt, b, c)
                d3 = sign(pt, c, a)
                neg = d1 < 0 or d2 < 0 or d3 < 0
                pos = d1 > 0 or d2 > 0 or d3 > 0
                if not (neg and pos):
                    self.set(x, y, ch)

    def line(self, x0: int, y0: int, x1: int, y1: int, ch: str = "O") -> None:
        steps = max(abs(x1 - x0), abs(y1 - y0), 1)
        for i in range(steps + 1):
            x = round(x0 + (x1 - x0) * i / steps)
            y = round(y0 + (y1 - y0) * i / steps)
            self.set(x, y, ch)

    def rows(self) -> list[str]:
        return ["".join(row) for row in self.px]


def draw_tail(c: Canvas, phase: int, dropped: bool = False) -> None:
    if dropped:
        path = [(26, 25), (29, 23), (29, 20)]
    else:
        path = [(24, 25), (27, 23), (28.6, 19), (29, 15), (28, 11), (26, 8)]
    for i, (tx, ty) in enumerate(path):
        dx = phase if (not dropped and i >= 2) else 0
        c.ellipse(tx + dx, ty, 1.7, 2.2, "O")
    if not dropped:
        tipx, tipy = path[-1]
        c.ellipse(tipx + phase + 0.4, tipy - 1.4, 1.5, 1.3, "O")
        # darker inner stripe on the upper tail
        c.ellipse(path[-2][0] + phase, path[-2][1] + 0.4, 0.8, 1.5, "D")


def _paw(c: Canvas, cx: float, cy: float, rx: float, ry: float) -> None:
    """Draw a paw with a thin dark top contour so it reads on the body."""
    c.ellipse(cx, cy, rx, ry, "O")
    top = int(round(cy - ry))
    for x in range(int(cx - rx) + 1, int(cx + rx)):
        if c.px[top][x] == "O":
            c.set(x, top, "K")
    # small toe notches
    c.set(int(cx) - 1, int(round(cy)), "D")
    c.set(int(cx) + 1, int(round(cy)), "D")


def draw_paws(c: Canvas, paw: int, paw_left: int) -> None:
    # hind paw
    _paw(c, 22, 25.4, 3.2, 1.9)
    # left front paw
    if paw_left:
        top = 25 - paw_left * 2
        c.ellipse(7.5, top - 0.5, 2.0, 3.0, "O")
        _paw(c, 7.5, top - 2.2, 2.4, 1.8)
    else:
        _paw(c, 7.5, 25.4, 2.5, 1.9)
    # right front paw (the one that waves)
    if paw <= 0:
        _paw(c, 14, 25.4, 2.5, 1.9)
        return
    top = 24 - paw * 2.6
    # forearm
    c.ellipse(14, (top + 24) / 2, 1.5, (24 - top) / 2 + 0.8, "O")
    _paw(c, 14, top, 2.3, 1.9)


def draw_head(c: Canvas, dx: int, dy: int, eyes: str, ear_twitch: bool) -> None:
    hx, hy = 10.5 + dx, 14.5 + dy
    # ears (drawn before the head so the bases merge)
    right_apex = (14 + dx, 4 + dy + (1 if ear_twitch else 0))
    c.triangle((4 + dx, 4 + dy), (1 + dx, 13 + dy), (8.5 + dx, 12 + dy), "O")
    c.triangle(right_apex, (10 + dx, 12 + dy), (18 + dx, 12 + dy), "O")
    c.triangle((4.2 + dx, 7 + dy), (2.8 + dx, 12 + dy), (6.6 + dx, 11.4 + dy), "K")
    c.triangle((14.2 + dx, 7 + dy + (1 if ear_twitch else 0)), (12 + dx, 11.6 + dy), (16 + dx, 11.6 + dy), "K")
    # head shape
    c.ellipse(hx, hy, 6.9, 5.5, "O")
    # forehead stripes
    for sx in (9, 12):
        c.set(sx + dx, 11 + dy, "D")
    # closed eyes (calm) or happy arcs
    if eyes == "happy":
        for ex in (8, 13):
            c.set(ex - 1 + dx, 15 + dy, "K")
            c.set(ex + dx, 14 + dy, "K")
            c.set(ex + 1 + dx, 15 + dy, "K")
    else:
        for ex in (8, 14):
            c.set(ex - 1 + dx, 15 + dy, "K")
            c.set(ex + dx, 16 + dy, "K")
            c.set(ex + 1 + dx, 15 + dy, "K")
            c.set(ex + dx, 15 + dy, "K")
    # nose and mouth (small dark "w")
    c.set(10 + dx, 17 + dy, "K")
    c.set(11 + dx, 17 + dy, "K")
    c.set(10 + dx, 18 + dy, "K")
    c.set(9 + dx, 19 + dy, "K")
    c.set(11 + dx, 19 + dy, "K")
    # whiskers: a 1px air gap keeps them separate from the head
    c.line(0 + dx, 14 + dy, 2 + dx, 14 + dy, "O")
    c.line(0 + dx, 16 + dy, 1 + dx, 16 + dy, "O")
    c.line(0 + dx, 18 + dy, 2 + dx, 18 + dy, "O")
    c.line(19 + dx, 15 + dy, 21 + dx, 15 + dy, "O")
    c.line(19 + dx, 17 + dy, 20 + dx, 17 + dy, "O")


def render_frame(spec: dict) -> list[str]:
    c = Canvas()
    head_dy = int(spec.get("head_dy", 0))
    head_dx = int(spec.get("head_dx", 0))
    paw = int(spec.get("paw", 0))
    paw_left = int(spec.get("paw_left", 0))
    tail_phase = int(spec.get("tail", 0))
    eyes = str(spec.get("eyes", "closed"))
    ear_twitch = bool(spec.get("ear_twitch", 0))

    draw_tail(c, tail_phase, dropped=eyes == "droop")
    # body (lying, slightly to the right behind the head)
    c.ellipse(19.5, 20.8, 8.6, 4.9, "O")
    draw_paws(c, paw, paw_left)
    draw_head(c, head_dx, head_dy, eyes, ear_twitch)
    return c.rows()


def write_png(path: Path, width: int, height: int, pixels: list[list[tuple[int, int, int, int]]]) -> None:
    raw = bytearray()
    for row in pixels:
        raw.append(0)
        for r, g, b, a in row:
            raw.extend((r, g, b, a))

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    png = b"\x89PNG\r\n\x1a\n"
    png += chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0))
    png += chunk(b"IDAT", zlib.compress(bytes(raw), 9))
    png += chunk(b"IEND", b"")
    path.write_bytes(png)


def build_sprite(out: Path) -> None:
    all_frames: list[list[str]] = []
    for _state, specs in FRAMES:
        for spec in specs:
            all_frames.append(render_frame(spec))
    sheet_w = W * len(all_frames)
    pixels = [[(0, 0, 0, 0) for _ in range(sheet_w)] for _ in range(H)]
    for i, rows in enumerate(all_frames):
        assert len(rows) == H, f"frame {i}: {len(rows)} rows"
        for y, row in enumerate(rows):
            assert len(row) == W, f"frame {i} row {y}: {len(row)} cols"
            for x, ch in enumerate(row):
                pixels[y][i * W + x] = PALETTE[ch]
    out.parent.mkdir(parents=True, exist_ok=True)
    write_png(out, sheet_w, H, pixels)
    print(f"cat sprite: {out} ({len(all_frames)} frames, {sheet_w}x{H})")


def build_preview(out: Path) -> None:
    """Black preview with the idle frames in a row (for docs and checks)."""
    frames = [render_frame(spec) for spec in FRAMES[0][1]]
    cols = 4
    rows_n = (len(frames) + cols - 1) // cols
    gap = 1
    scale = 4
    pw = (cols * W + (cols - 1) * gap) * scale
    ph = (rows_n * H + (rows_n - 1) * gap) * scale
    pixels = [[(4, 4, 4, 255) for _ in range(pw)] for _ in range(ph)]
    for i, rows in enumerate(frames):
        ox = (i % cols) * (W + gap)
        oy = (i // cols) * (H + gap)
        for y, row in enumerate(rows):
            for x, ch in enumerate(row):
                r, g, b, a = PALETTE[ch]
                color = (r, g, b, 255) if a else (4, 4, 4, 255)
                for sy in range(scale):
                    for sx in range(scale):
                        pixels[(oy + y) * scale + sy][(ox + x) * scale + sx] = color
    out.parent.mkdir(parents=True, exist_ok=True)
    write_png(out, pw, ph, pixels)
    print(f"cat preview: {out}")


def half_block_frame(rows: list[str]) -> tuple[str, ...]:
    """Downsample 32x28 to 16x7 terminal rows of half-block characters."""
    orange = "OD"
    grid = []
    for cy in range(0, H, 4):
        line = []
        for cx in range(0, W, 2):
            top = any(rows[y][x] in orange for y in range(cy, min(cy + 2, H)) for x in range(cx, min(cx + 2, W)))
            bot = any(rows[y][x] in orange for y in range(cy + 2, min(cy + 4, H)) for x in range(cx, min(cx + 2, W)))
            line.append("█" if top and bot else "▀" if top else "▄" if bot else " ")
        grid.append("".join(line))
    return tuple(grid)


def build_mascot_module(out: Path) -> None:
    frames: list[tuple[str, ...]] = []
    for _state, specs in FRAMES:
        for spec in specs:
            frames.append(half_block_frame(render_frame(spec)))
    states = {}
    for state, specs in FRAMES:
        states[state] = {"start": len(frames) - sum(len(f) for _, f in FRAMES if _ and False) - 0}  # placeholder
    states = {}
    idx = 0
    for state, specs in FRAMES:
        states[state] = {"start": idx, "count": len(specs)}
        idx += len(specs)
    lines = [
        '"""Pixel cat mascot for the terminal UI (generated by scripts/build_cat_sprite.py)."""',
        "",
        "CAT_STATES: dict[str, dict[str, int]] = {",
    ]
    for state, spec in states.items():
        lines.append(f'    "{state}": {{"start": {spec["start"]}, "count": {spec["count"]}}},')
    lines.append("}")
    lines.append("CAT_FRAME_COUNT = " + str(len(frames)))
    lines.append("")
    lines.append("CAT_FRAMES: tuple[tuple[str, ...], ...] = (")
    for frame in frames:
        lines.append("    (")
        for row in frame:
            lines.append("        " + repr(row) + ",")
        lines.append("    ),")
    lines.append(")")
    lines.append("")
    out.write_text("\n".join(lines), encoding="utf-8")
    print(f"mascot module: {out}")


def main() -> int:
    root = Path(__file__).resolve().parent.parent
    sprite = root / "nanocode" / "web" / "cat-sprite.png"
    build_sprite(sprite)
    build_mascot_module(root / "nanocode" / "mascot.py")
    if len(sys.argv) > 1 and sys.argv[1] == "--preview":
        shots = root.parent / "screenshots"
        build_preview(shots / "19-mascot-cat.png")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
