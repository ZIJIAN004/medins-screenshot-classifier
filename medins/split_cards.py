#!/usr/bin/env python3
"""Cut a phone scrolling screenshot of insurance records into one image per card.

Cards are white (luminance ~255) and separated by flat light-gray bands (~247, 20-28 px tall on the 2026-12 set);
the page starts with a blue title bar. A row is a separator when at least --band-share (0.5) of its pixels are gray
(channel spread < 25) with luminance in [243, 251]. The faint watermark (235-245) only removes a few pixels per row,
so the share test survives it. Runs of >= --min-band (10) separator rows split the page (2026-12 set: real bands 22-28 rows with row share >= 0.655, in-card divider lines 1 row, card rows share <= 0.38); the segments between them that
are at least --min-card tall and mostly white are kept as cards (title bar and trailing gray area are dropped).

Usage: python -m medins.split_cards <out_dir> img1.jpg [img2.jpg ...]     (writes <stem>_card<k>.png, prints the cuts)
"""
from __future__ import annotations

import argparse
from pathlib import Path

import numpy as np
from PIL import Image

BAND_LO, BAND_HI = 243, 251


def separator_rows(rgb: np.ndarray, share: float) -> np.ndarray:
    lum = rgb.mean(2)
    gray = (rgb.max(2) - rgb.min(2)) < 25
    band = gray & (lum >= BAND_LO) & (lum <= BAND_HI)
    return band.mean(1) >= share


def runs(mask: np.ndarray):
    """[start, end) of every True run."""
    edges = np.flatnonzero(np.diff(np.concatenate(([0], mask.astype(np.int8), [0]))))
    return list(zip(edges[::2], edges[1::2]))


def find_cards(rgb: np.ndarray, share: float = 0.5, min_band: int = 10, min_card: int = 300):
    height = rgb.shape[0]
    bands = [(s, e) for s, e in runs(separator_rows(rgb, share)) if e - s >= min_band]
    cuts = [0] + [v for s, e in bands for v in (s, e)] + [height]
    white = rgb.mean(2) >= 250
    cards = []
    for top, bottom in zip(cuts[::2], cuts[1::2]):
        if bottom - top < min_card:
            continue
        if white[top:bottom].mean() < 0.5:  # blue title bar or a gray tail, not a card
            continue
        cards.append((int(top), int(bottom)))
    return cards, bands


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("out", type=Path)
    parser.add_argument("images", nargs="+", type=Path)
    parser.add_argument("--band-share", type=float, default=0.5)
    parser.add_argument("--min-band", type=int, default=10)
    parser.add_argument("--min-card", type=int, default=300)
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    for path in args.images:
        image = Image.open(path).convert("RGB")
        rgb = np.asarray(image).astype(np.int16)
        cards, bands = find_cards(rgb, args.band_share, args.min_band, args.min_card)
        print(f"{path.name} {image.width}x{image.height}: {len(cards)} cards {cards}  bands {bands}")
        for k, (top, bottom) in enumerate(cards, 1):
            image.crop((0, top, image.width, bottom)).save(args.out / f"{path.stem[:8]}_card{k}.png")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
