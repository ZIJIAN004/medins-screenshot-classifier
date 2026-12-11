#!/usr/bin/env python3
"""Classify medical-insurance screenshots by size alone.

  short : phone full-screen screenshot (portrait, height/width in [2.0, 2.4))
  long  : phone scrolling screenshot   (height/width >= 2.4)
  card  : one card cropped from a phone screenshot (landscape, phone width < 1400)
  pc    : desktop screenshot           (landscape, width >= 1400)
  skip  : icons / tiny images          (shorter side < 300)
  other : anything else (portrait with height/width < 2.0) -> look at it by hand

Thresholds come from the 2026-12 test set: phone full screens sit at 2.16-2.27, scrolling ones at 2.55-5.36,
phone-cropped cards are 1280 wide at 0.72-0.85, PC screenshots 1484x1014 and 2524x1356.

Watermark: the apps tile a faint gray "name / ID tail / phone" text over the page. watermark_score() is the share
of pixels that are such strokes: gray (channel spread < 25), luminance in [225, 246), next to pure white, not
near dark text (antialiased glyph edges), not part of a 7x7 flat gray block (backgrounds, shadows) and not on a
25-px horizontal/vertical run (dividers, dashed lines). On the 2026-12 set (55 + 1 PC) watermarked images score
0.0134-0.0196, clean ones 0.0000-0.0071 (colorful home pages are the clean max); threshold 0.010.

Usage: python -m medins.classify_screens <dir> [--list]   (prints counts; --list also prints class, watermark, size, path)
"""
from __future__ import annotations

import argparse
from collections import Counter
from pathlib import Path

MIN_SIDE = 300
PC_MIN_WIDTH = 1400
SHORT_MIN, LONG_MIN = 2.0, 2.4
SUFFIXES = (".jpg", ".jpeg", ".png", ".webp", ".bmp")
WATERMARK_THRESHOLD = 0.010


def classify(width: int, height: int) -> str:
    if min(width, height) < MIN_SIDE:
        return "skip"
    if width > height:
        return "pc" if width >= PC_MIN_WIDTH else "card"
    ratio = height / width
    if ratio >= LONG_MIN:
        return "long"
    if ratio >= SHORT_MIN:
        return "short"
    return "other"


def watermark_score(image) -> float:
    import numpy as np
    from scipy import ndimage
    rgb = np.asarray(image.convert("RGB")).astype(np.int16)
    lum = rgb.mean(2)
    band = ((rgb.max(2) - rgb.min(2)) < 25) & (lum >= 225) & (lum < 246)
    flat = ndimage.binary_opening(band, np.ones((7, 7)))
    hline = ndimage.binary_opening(band, np.ones((1, 25)))
    vline = ndimage.binary_opening(band, np.ones((25, 1)))
    near_dark = ndimage.minimum_filter(lum, 5) < 200
    near_white = ndimage.maximum_filter(lum, 5) >= 246
    strokes = band & ~flat & ~hline & ~vline & ~near_dark & near_white
    return float(strokes.mean())


def has_watermark(image) -> bool:
    return watermark_score(image) >= WATERMARK_THRESHOLD


def main() -> int:
    from PIL import Image
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("source", type=Path)
    parser.add_argument("--list", action="store_true")
    args = parser.parse_args()
    counts, marked = Counter(), Counter()
    for path in sorted(p for p in args.source.rglob("*") if p.suffix.lower() in SUFFIXES):
        with Image.open(path) as image:
            width, height = image.size
            kind = classify(width, height)
            score = watermark_score(image) if kind != "skip" else 0.0
        counts[kind] += 1
        marked[kind] += score >= WATERMARK_THRESHOLD
        if args.list:
            flag = "wm" if score >= WATERMARK_THRESHOLD else "--"
            print(f"{kind:6s} {flag} {score:.4f} {width}x{height} h/w={height / width:.2f} {path}")
    print("classes", dict(counts), "total", sum(counts.values()))
    print("watermarked", dict(marked))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
