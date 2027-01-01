"""Generate original synthetic test footage for video_tester using the Python standard library.

    python generate_example.py [--out example] [--full]

Creates lossless PNG frame sequences with scene-level timing.json files so the example
works offline in any browser without installing codecs or third-party tools. All synthetic
degradations are labeled honestly.
"""

from __future__ import annotations

import argparse
import json
import math
import shutil
import struct
import zlib
from pathlib import Path

WIDTH = 480
HEIGHT = 270
FPS_NUM = 24
FPS_DEN = 1
FRAME_COUNT = 36

# Compact 5x7 uppercase/digit/punctuation bitmap font for crisp lettering and frame numbers.
FONT_5X7: dict[str, tuple[str, ...]] = {
    " ": ("00000", "00000", "00000", "00000", "00000", "00000", "00000"),
    ".": ("00000", "00000", "00000", "00000", "00000", "01100", "01100"),
    ":": ("00000", "01100", "01100", "00000", "01100", "01100", "00000"),
    "-": ("00000", "00000", "00000", "11111", "00000", "00000", "00000"),
    "/": ("00001", "00010", "00010", "00100", "01000", "01000", "10000"),
    "&": ("01100", "10010", "10100", "01000", "10101", "10010", "01101"),
    "0": ("01110", "10001", "10011", "10101", "11001", "10001", "01110"),
    "1": ("00100", "01100", "00100", "00100", "00100", "00100", "01110"),
    "2": ("01110", "10001", "00001", "00110", "01000", "10000", "11111"),
    "3": ("11110", "00001", "00001", "01110", "00001", "00001", "11110"),
    "4": ("00010", "00110", "01010", "10010", "11111", "00010", "00010"),
    "5": ("11111", "10000", "11110", "00001", "00001", "10001", "01110"),
    "6": ("00110", "01000", "10000", "11110", "10001", "10001", "01110"),
    "7": ("11111", "00001", "00010", "00100", "01000", "01000", "01000"),
    "8": ("01110", "10001", "10001", "01110", "10001", "10001", "01110"),
    "9": ("01110", "10001", "10001", "01111", "00001", "00010", "01100"),
    "A": ("01110", "10001", "10001", "11111", "10001", "10001", "10001"),
    "B": ("11110", "10001", "10001", "11110", "10001", "10001", "11110"),
    "C": ("01110", "10001", "10000", "10000", "10000", "10001", "01110"),
    "D": ("11100", "10010", "10001", "10001", "10001", "10010", "11100"),
    "E": ("11111", "10000", "10000", "11110", "10000", "10000", "11111"),
    "F": ("11111", "10000", "10000", "11110", "10000", "10000", "10000"),
    "G": ("01110", "10001", "10000", "10111", "10001", "10001", "01110"),
    "H": ("10001", "10001", "10001", "11111", "10001", "10001", "10001"),
    "I": ("01110", "00100", "00100", "00100", "00100", "00100", "01110"),
    "J": ("00111", "00010", "00010", "00010", "00010", "10010", "01100"),
    "K": ("10001", "10010", "10100", "11000", "10100", "10010", "10001"),
    "L": ("10000", "10000", "10000", "10000", "10000", "10000", "11111"),
    "M": ("10001", "11011", "10101", "10101", "10001", "10001", "10001"),
    "N": ("10001", "11001", "10101", "10011", "10001", "10001", "10001"),
    "O": ("01110", "10001", "10001", "10001", "10001", "10001", "01110"),
    "P": ("11110", "10001", "10001", "11110", "10000", "10000", "10000"),
    "Q": ("01110", "10001", "10001", "10001", "10101", "10010", "01101"),
    "R": ("11110", "10001", "10001", "11110", "10100", "10010", "10001"),
    "S": ("01111", "10000", "10000", "01110", "00001", "00001", "11110"),
    "T": ("11111", "00100", "00100", "00100", "00100", "00100", "00100"),
    "U": ("10001", "10001", "10001", "10001", "10001", "10001", "01110"),
    "V": ("10001", "10001", "10001", "10001", "10001", "01010", "00100"),
    "W": ("10001", "10001", "10001", "10101", "10101", "11011", "10001"),
    "X": ("10001", "10001", "01010", "00100", "01010", "10001", "10001"),
    "Y": ("10001", "10001", "01010", "00100", "00100", "00100", "00100"),
    "Z": ("11111", "00001", "00010", "00100", "01000", "10000", "11111"),
}


def encode_png_rgb(width: int, height: int, rgb: bytes | bytearray) -> bytes:
    """Encode a raw RGB24 buffer into a compact lossless PNG using Sub row filtering."""
    stride = width * 3
    raw = bytearray((stride + 1) * height)
    for y in range(height):
        src = y * stride
        dst = y * (stride + 1)
        raw[dst] = 1  # PNG Sub filter (compresses smooth gradients and flat fills tightly)
        row = rgb[src : src + stride]
        raw[dst + 1 : dst + 4] = row[0:3]
        for i in range(3, stride):
            raw[dst + 1 + i] = (row[i] - row[i - 3]) & 0xFF

    def chunk(tag: bytes, payload: bytes) -> bytes:
        crc = zlib.crc32(tag)
        crc = zlib.crc32(payload, crc) & 0xFFFFFFFF
        return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    idat = zlib.compress(bytes(raw), level=6)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", idat) + chunk(b"IEND", b"")


def fill_rect(buf: bytearray, width: int, height: int, x0: int, y0: int, w: int, h: int, color: tuple[int, int, int]) -> None:
    x1 = max(0, min(width, x0 + w))
    y1 = max(0, min(height, y0 + h))
    x0 = max(0, x0)
    y0 = max(0, y0)
    if x0 >= x1 or y0 >= y1:
        return
    span = bytes(color) * (x1 - x0)
    stride = width * 3
    for y in range(y0, y1):
        pos = y * stride + x0 * 3
        buf[pos : pos + len(span)] = span


def draw_text(
    buf: bytearray,
    width: int,
    height: int,
    x: int,
    y: int,
    text: str,
    color: tuple[int, int, int],
    scale: int = 2,
) -> None:
    cursor = x
    for ch in text.upper():
        glyph = FONT_5X7.get(ch, FONT_5X7[" "])
        for gy, row in enumerate(glyph):
            for gx, bit in enumerate(row):
                if bit == "1":
                    fill_rect(buf, width, height, cursor + gx * scale, y + gy * scale, scale, scale, color)
        cursor += 6 * scale


def make_pan_strip(strip_width: int, height: int) -> bytearray:
    """Pre-render a wide panorama with a dark gradient sky, fine picket fence, and diagonal test chart."""
    buf = bytearray(strip_width * height * 3)
    stride = strip_width * 3

    # Dark smooth sky gradient (sensitive to banding/posterization)
    sky_h = int(height * 0.48)
    for y in range(sky_h):
        ty = y / max(1, sky_h - 1)
        row = bytearray(stride)
        for x in range(strip_width):
            tx = x / max(1, strip_width - 1)
            r = int(10 + 26 * ty + 18 * math.sin(tx * math.pi))
            g = int(14 + 34 * ty + 20 * math.sin(tx * math.pi))
            b = int(22 + 48 * ty + 28 * math.sin(tx * math.pi))
            p = x * 3
            row[p] = r
            row[p + 1] = g
            row[p + 2] = b
        buf[y * stride : (y + 1) * stride] = row

    # Distant rolling ridge silhouette
    for x in range(strip_width):
        ridge = sky_h - int(18 + 14 * math.sin(x * 0.017) + 6 * math.cos(x * 0.043))
        for y in range(max(0, ridge), sky_h):
            p = y * stride + x * 3
            buf[p] = 20
            buf[p + 1] = 26
            buf[p + 2] = 35

    # Ground dark-to-mid gradient
    for y in range(sky_h, height):
        ty = (y - sky_h) / max(1, height - sky_h - 1)
        c = (int(28 + 20 * ty), int(34 + 22 * ty), int(30 + 18 * ty))
        fill_rect(buf, strip_width, height, 0, y, strip_width, 1, c)

    # Fine vertical picket fence (high spatial frequency moving across frame)
    fence_top = int(height * 0.34)
    fence_bottom = int(height * 0.80)
    fill_rect(buf, strip_width, height, 0, fence_top + 18, strip_width, 6, (150, 144, 134))
    fill_rect(buf, strip_width, height, 0, fence_bottom - 24, strip_width, 6, (132, 126, 118))
    for x in range(0, strip_width, 10):
        # 5px picket, 5px gap, with crisp highlight & shadow edges
        fill_rect(buf, strip_width, height, x, fence_top, 1, fence_bottom - fence_top, (238, 234, 224))
        fill_rect(buf, strip_width, height, x + 1, fence_top, 3, fence_bottom - fence_top, (206, 200, 190))
        fill_rect(buf, strip_width, height, x + 4, fence_top, 1, fence_bottom - fence_top, (112, 108, 102))

    # Fine diagonal line patch & checkerboard billboard mounted along the pan
    for board_x in (140, 560):
        bx, by, bw, bh = board_x, fence_top + 14, 140, 84
        fill_rect(buf, strip_width, height, bx - 2, by - 2, bw + 4, bh + 4, (240, 240, 240))
        fill_rect(buf, strip_width, height, bx, by, bw, bh, (18, 22, 28))
        # Fine diagonal lines (2px period)
        for y in range(by + 8, by + 44):
            for x in range(bx + 8, bx + 68):
                v = 235 if ((x + y) % 4) < 2 else 30
                p = y * stride + x * 3
                buf[p] = buf[p + 1] = buf[p + 2] = v
        # Fine 2x2 checkerboard
        for y in range(by + 8, by + 44):
            for x in range(bx + 76, bx + 132):
                v = 235 if (((x // 2) + (y // 2)) % 2) == 0 else 28
                p = y * stride + x * 3
                buf[p] = buf[p + 1] = buf[p + 2] = v
        draw_text(buf, strip_width, height, bx + 8, by + 54, "DETAIL 1:1", (245, 220, 110), scale=2)

    return buf


def make_cut_frame(frame_idx: int, width: int, height: int) -> bytearray:
    """Scene B after the hard cut: dark radial-like gradient, sharp typography, and moving fine bars."""
    buf = bytearray(width * height * 3)
    stride = width * 3
    cx = width * 0.5
    cy = height * 0.45
    max_d = math.hypot(cx, cy)

    # Smooth dark warm-to-obsidian radial gradient (exposes banding and block boundaries clearly)
    for y in range(height):
        dy2 = (y - cy) ** 2
        row = bytearray(stride)
        for x in range(width):
            d = math.hypot(x - cx, y - cy) / max_d
            t = max(0.0, 1.0 - d)
            r = int(10 + 62 * (t ** 1.4))
            g = int(11 + 42 * (t ** 1.6))
            b = int(16 + 34 * (t ** 1.5))
            p = x * 3
            row[p] = r
            row[p + 1] = g
            row[p + 2] = b
        buf[y * stride : (y + 1) * stride] = row

    # Moving high-frequency vertical resolution bars
    shift = (frame_idx * 5) % 40
    box_x, box_y, box_w, box_h = 32, 84, width - 64, 72
    fill_rect(buf, width, height, box_x - 2, box_y - 2, box_w + 4, box_h + 4, (220, 224, 232))
    fill_rect(buf, width, height, box_x, box_y, box_w, box_h, (18, 20, 24))
    for i in range(box_w):
        x = box_x + i
        period = 2 if i < box_w // 3 else (4 if i < 2 * box_w // 3 else 8)
        on = ((i + shift) // period) % 2 == 0
        c = (232, 236, 242) if on else (24, 28, 34)
        fill_rect(buf, width, height, x, box_y + 8, 1, box_h - 16, c)

    draw_text(buf, width, height, 32, 34, "SCENE CUT B - SHADOW GRADIENT", (236, 240, 246), scale=2)
    draw_text(buf, width, height, 32, 174, "SHARP EDGES & FINE DETAIL", (245, 202, 92), scale=2)
    return buf


def stamp_marker(buf: bytearray, width: int, height: int, frame_idx: int, total: int, label: str) -> None:
    """Stamp a numbered moving marker and crisp header badge for frame-exact alignment checks."""
    # Top-left scene label badge
    badge_w = len(label) * 12 + 14
    fill_rect(buf, width, height, 10, 8, badge_w, 20, (12, 14, 18))
    draw_text(buf, width, height, 16, 11, label, (230, 236, 244), scale=2)

    # Top-right bold frame number badge
    fill_rect(buf, width, height, width - 86, 8, 76, 22, (12, 14, 18))
    fill_rect(buf, width, height, width - 86, 8, 76, 2, (235, 130, 52))
    draw_text(buf, width, height, width - 78, 12, f"F{frame_idx:02d}", (255, 244, 214), scale=2)

    # Bottom moving alignment marker track
    track_x, track_y, track_w, track_h = 20, height - 34, width - 40, 22
    fill_rect(buf, width, height, track_x, track_y, track_w, track_h, (14, 16, 20))
    fill_rect(buf, width, height, track_x, track_y, track_w, 1, (82, 88, 98))
    # Tick marks
    for t in range(0, total, 6):
        tx = track_x + int((track_w - 28) * (t / max(1, total - 1))) + 14
        fill_rect(buf, width, height, tx, track_y + 1, 1, 5, (120, 128, 140))
    # Moving bright numbered block
    mx = track_x + int((track_w - 30) * (frame_idx / max(1, total - 1)))
    fill_rect(buf, width, height, mx, track_y + 2, 30, track_h - 4, (235, 130, 52))
    draw_text(buf, width, height, mx + 3, track_y + 5, f"{frame_idx:02d}", (16, 16, 18), scale=2)


def degrade_blur(rgb: bytearray, width: int, height: int, radius: int = 2) -> bytearray:
    """Synthetic horizontal + vertical box blur (loss of fine detail in motion)."""
    stride = width * 3
    tmp = bytearray(len(rgb))
    out = bytearray(len(rgb))
    span = 2 * radius + 1

    # Horizontal pass
    for y in range(height):
        row_off = y * stride
        for c in range(3):
            acc = 0
            for dx in range(-radius, radius + 1):
                sx = max(0, min(width - 1, dx))
                acc += rgb[row_off + sx * 3 + c]
            tmp[row_off + c] = acc // span
            for x in range(1, width):
                old_x = max(0, x - radius - 1)
                new_x = min(width - 1, x + radius)
                acc += rgb[row_off + new_x * 3 + c] - rgb[row_off + old_x * 3 + c]
                tmp[row_off + x * 3 + c] = acc // span

    # Vertical pass
    for x in range(width):
        col_off = x * 3
        for c in range(3):
            acc = 0
            for dy in range(-radius, radius + 1):
                sy = max(0, min(height - 1, dy))
                acc += tmp[sy * stride + col_off + c]
            out[col_off + c] = acc // span
            for y in range(1, height):
                old_y = max(0, y - radius - 1)
                new_y = min(height - 1, y + radius)
                acc += tmp[new_y * stride + col_off + c] - tmp[old_y * stride + col_off + c]
                out[y * stride + col_off + c] = acc // span
    return out


def degrade_blocks_and_banding(rgb: bytearray, width: int, height: int, block: int = 8, levels: int = 12) -> bytearray:
    """Synthetic macroblock edges and shadow banding (coarse block averaging + posterization)."""
    stride = width * 3
    out = bytearray(len(rgb))
    step = max(1, 255 // max(1, levels - 1))
    for by in range(0, height, block):
        bh = min(block, height - by)
        for bx in range(0, width, block):
            bw = min(block, width - bx)
            count = bw * bh
            sr = sg = sb = 0
            for y in range(by, by + bh):
                row_off = y * stride
                for x in range(bx, bx + bw):
                    p = row_off + x * 3
                    sr += rgb[p]
                    sg += rgb[p + 1]
                    sb += rgb[p + 2]
            mr = sr // count
            mg = sg // count
            mb = sb // count
            # Blend 75% toward quantized block average so block edges and banding clearly show
            qmr = min(255, round(mr / step) * step)
            qmg = min(255, round(mg / step) * step)
            qmb = min(255, round(mb / step) * step)
            for y in range(by, by + bh):
                row_off = y * stride
                for x in range(bx, bx + bw):
                    p = row_off + x * 3
                    r = (rgb[p] + 3 * qmr) >> 2
                    g = (rgb[p + 1] + 3 * qmg) >> 2
                    b = (rgb[p + 2] + 3 * qmb) >> 2
                    out[p] = min(255, round(r / step) * step)
                    out[p + 1] = min(255, round(g / step) * step)
                    out[p + 2] = min(255, round(b / step) * step)
    return out


def degrade_banding(rgb: bytearray, step: int = 24) -> bytearray:
    """Synthetic color banding / posterization while keeping sharp edges intact."""
    lut = bytes(min(255, (v // step) * step + step // 2) for v in range(256))
    return bytearray(lut[v] for v in rgb)


def render_pan_fence_frames(count: int = FRAME_COUNT) -> list[bytearray]:
    strip_w = WIDTH + count * 10 + 32
    strip = make_pan_strip(strip_w, HEIGHT)
    cut_at = count // 2
    frames: list[bytearray] = []
    stride_s = strip_w * 3
    stride_d = WIDTH * 3

    for idx in range(count):
        if idx < cut_at:
            pan_x = idx * 8
            frame = bytearray(WIDTH * HEIGHT * 3)
            for y in range(HEIGHT):
                src = y * stride_s + pan_x * 3
                dst = y * stride_d
                frame[dst : dst + stride_d] = strip[src : src + stride_d]
            stamp_marker(frame, WIDTH, HEIGHT, idx, count, "PAN FENCE - PART A")
        else:
            frame = make_cut_frame(idx - cut_at, WIDTH, HEIGHT)
            stamp_marker(frame, WIDTH, HEIGHT, idx, count, "SCENE CUT - PART B")
        frames.append(frame)
    return frames


def write_sequence(folder: Path, frames: list[bytearray], width: int, height: int) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    for idx, frame in enumerate(frames):
        (folder / f"{idx:06d}.png").write_bytes(encode_png_rgb(width, height, frame))


def build_example(out: Path, include_extra_scenes: bool = True) -> None:
    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True, exist_ok=True)

    # Scene 1: pan-fence (panning fine fence + dark gradient + sharp lettering + hard scene cut)
    pan_dir = out / "pan-fence"
    pan_dir.mkdir(parents=True, exist_ok=True)
    timing = {
        "fps_num": FPS_NUM,
        "fps_den": FPS_DEN,
        "description": "Original synthetic panning fence, dark gradient, sharp lettering, and hard scene cut.",
    }
    (pan_dir / "timing.json").write_text(json.dumps(timing, indent=2) + "\n", encoding="utf-8", newline="\n")

    originals = render_pan_fence_frames(FRAME_COUNT)
    write_sequence(pan_dir / "original", originals, WIDTH, HEIGHT)
    write_sequence(
        pan_dir / "synthetic-blur@low",
        [degrade_blur(f, WIDTH, HEIGHT, radius=2) for f in originals],
        WIDTH,
        HEIGHT,
    )
    write_sequence(
        pan_dir / "synthetic-blocks-band@low",
        [degrade_blocks_and_banding(f, WIDTH, HEIGHT, block=8, levels=10) for f in originals],
        WIDTH,
        HEIGHT,
    )

    if include_extra_scenes:
        write_sequence(
            pan_dir / "synthetic-band@low",
            [degrade_banding(f, step=24) for f in originals],
            WIDTH,
            HEIGHT,
        )
        write_sequence(
            pan_dir / "synthetic-blur@medium",
            [degrade_blur(f, WIDTH, HEIGHT, radius=1) for f in originals],
            WIDTH,
            HEIGHT,
        )
        write_sequence(
            pan_dir / "synthetic-blocks-band@medium",
            [degrade_blocks_and_banding(f, WIDTH, HEIGHT, block=4, levels=20) for f in originals],
            WIDTH,
            HEIGHT,
        )

        # Scene 2: identical-check (separate identical pair + numbered moving marker for alignment verification)
        ident_dir = out / "alignment-identical"
        ident_dir.mkdir(parents=True, exist_ok=True)
        ident_timing = {
            "fps_num": FPS_NUM,
            "fps_den": FPS_DEN,
            "description": "Identical pair with a numbered moving marker and scene cut for blind tie and alignment checks.",
        }
        (ident_dir / "timing.json").write_text(json.dumps(ident_timing, indent=2) + "\n", encoding="utf-8", newline="\n")
        short_frames = originals[:16]
        write_sequence(ident_dir / "original", short_frames, WIDTH, HEIGHT)
        write_sequence(ident_dir / "identical-copy@check", short_frames, WIDTH, HEIGHT)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--out", type=Path, default=Path("example"), help="output folder for generated scenes")
    parser.add_argument("--minimal", action="store_true", help="generate only the first scene with two candidates")
    args = parser.parse_args()
    build_example(args.out, include_extra_scenes=not args.minimal)
    print(f"Generated synthetic example in {args.out.resolve()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
