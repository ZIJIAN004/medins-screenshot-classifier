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
A page under a semi-transparent modal mask (dropdown open) has its white background at ~102 and the strokes at
95-101, so the absolute bands miss them: when the page background is in [60, 200) the image is first scaled by
255/background. Two such real pages score 0.0121 / 0.0165; pages dimmed x0.4 synthetically score 0.0149-0.0187
with a watermark and 0.0007-0.0078 without (the clean max is again a home page).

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
DIM_MIN, DIM_MAX = 60, 200  # page background in this range = dimmed by a modal mask (seen: 102)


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


def page_background(rgb) -> int:
    """Most common luminance among gray pixels (the page background); 255 if the page is not mostly gray."""
    import numpy as np
    gray = (rgb.max(2) - rgb.min(2)) < 25
    if gray.mean() < 0.3:
        return 255
    return int(np.argmax(np.bincount(rgb.mean(2)[gray].astype(int), minlength=256)))


def watermark_score(image) -> float:
    return float(watermark_mask(image).mean())


def watermark_mask(image):
    """Boolean mask of watermark stroke pixels (faint gray thin strokes on white)."""
    import numpy as np
    from scipy import ndimage
    rgb = np.asarray(image.convert("RGB")).astype(np.int16)
    bg = page_background(rgb)
    if DIM_MIN <= bg < DIM_MAX:  # page under a semi-transparent modal mask: scale the background back to white
        rgb = np.clip(rgb * (255.0 / bg), 0, 255).astype(np.int16)
    lum = rgb.mean(2)
    band = ((rgb.max(2) - rgb.min(2)) < 25) & (lum >= 225) & (lum < 246)
    flat = ndimage.binary_opening(band, np.ones((7, 7)))
    hline = ndimage.binary_opening(band, np.ones((1, 25)))
    vline = ndimage.binary_opening(band, np.ones((25, 1)))
    near_dark = ndimage.minimum_filter(lum, 5) < 200
    near_white = ndimage.maximum_filter(lum, 5) >= 246
    return band & ~flat & ~hline & ~vline & ~near_dark & near_white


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
