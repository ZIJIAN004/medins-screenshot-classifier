#!/usr/bin/env python3
"""Find the regions to OCR in a PC screenshot of the national medical-insurance web hall (国家医疗保障个人网厅).

Screenshots come as native PNG, JPEG, rescaled, with browser chrome or a side panel, with the toast fading out or
under a dark overlay, so colors drift; regions are found by structure, not exact colors or coordinates:
  blue    B - R >= 80 and B > G (top bar; any rendering of the site's (27, 101, 185))
  LABEL   (236, 242, 249) label column of the info tables      BORDER (235, 238, 245) table border lines

Page types (checked in this order):
  info   : >= 40 rows with one solid LABEL run >= 8% of the width, starting at the same column and followed within
           4 px by a white value cell -> crop every section (title bar + table). Checked first because the info
           page's blue "个人参保信息" tab would pass as a home-page button.
  home   : a toast or a button found -> crop them
  unknown: neither -> look at it by hand

Rules:
  header : first run of >= 30 rows that are >= 30% blue (gaps <= 5 rows closed).
  toast  : solid non-blue block inside the header rows, >= 10% of the width, >= 40% of the header height, centered
           in the middle 20-80% of the width (orange, gray-blue while fading, gray under an overlay).
  button : below the header, centered in the left 35%, bluish (B - R >= 70, B - G >= 30) block with holes filled,
           >= 75% filled, 2.5-8x as wide as tall, 12 px to one header height tall.
  section: rows whose LABEL share >= 3% form tables (gaps < 20 px merged, >= 40 px tall); each table is paired with
           the nearest blue title bar above it (2-3x taller than wide, within 200 px); left/right come from the
           table's horizontal border lines (longest BORDER run per row). A table touching the bottom gets "_cut".

Usage: python -m medins.split_pc <out_dir> pc1.png [pc2.png ...]     (writes <stem>_<region>.png, prints the boxes)
"""
from __future__ import annotations

import argparse
from collections import Counter
from pathlib import Path

import numpy as np
from PIL import Image
from scipy import ndimage

BRAND = (27, 101, 185)
LABEL = (236, 242, 249)
BORDER = (235, 238, 245)
PAD = 8


def color_mask(rgb: np.ndarray, color, tol: int) -> np.ndarray:
    return (np.abs(rgb - np.array(color)) <= tol).all(2)


def components(mask: np.ndarray):
    """(top, bottom, left, right, filled pixels) of every connected component, bottom/right exclusive."""
    labels, _ = ndimage.label(mask)
    out = []
    for index, box in enumerate(ndimage.find_objects(labels), 1):
        if box is None:
            continue
        rows, cols = box
        out.append((rows.start, rows.stop, cols.start, cols.stop, int((labels[box] == index).sum())))
    return out


def blue_mask(rgb: np.ndarray, over_red: int, over_green: int) -> np.ndarray:
    """Pixels of the site's blue in any rendering (JPEG, scaled, faded, under a dark overlay): B well above R and G."""
    r, g, b = rgb[..., 0], rgb[..., 1], rgb[..., 2]
    return (b - r >= over_red) & (b - g >= over_green)


def find_header(rgb):
    """(top, bottom) of the blue top bar: the first run of >= 30 rows that are at least 30% blue, gaps of <= 5 rows
    closed (the toast, the title text and a side panel can take most of a row)."""
    rows = blue_mask(rgb, 80, 1).mean(1) >= 0.3
    rows = ndimage.binary_closing(rows, np.ones(6)) | rows
    edges = np.flatnonzero(np.diff(np.concatenate(([0], rows.astype(np.int8), [0]))))
    for top, bottom in zip(edges[::2], edges[1::2]):
        if bottom - top >= 30:
            return int(top), int(bottom)
    return None


def find_toast(rgb, header):
    """The message box sitting on the top bar: a solid non-blue block within the bar's rows, >= 10% of the page
    wide, >= 40% of the bar tall, centered in the middle of the page. Its color does not matter (orange normally,
    gray-blue while fading out, gray under the dark overlay)."""
    if header is None:
        return None
    top, bottom = header
    width = rgb.shape[1]
    plain = ~blue_mask(rgb[top:bottom], 80, 1)
    plain = ndimage.binary_opening(plain, np.ones((3, 3)))
    found = []
    for t, b, l, r, _ in components(ndimage.binary_fill_holes(plain)):
        if r - l >= 0.1 * width and b - t >= 0.4 * (bottom - top) and 0.2 * width <= (l + r) / 2 <= 0.8 * width:
            found.append((t + top, b + top, l, r))
    return max(found, key=lambda c: (c[3] - c[2]) * (c[1] - c[0])) if found else None


def find_buttons(rgb, header):
    """Solid blue buttons below the top bar in the left third of the page ("点击重新获取"): holes filled so the
    white text counts, 2.5-8x as wide as tall, at least 12 px and at most a bar height tall, >= 75% filled."""
    width = rgb.shape[1]
    below = header[1] if header else 0
    bar = (header[1] - header[0]) if header else 120
    mask = blue_mask(rgb, 70, 30)
    mask[:below] = False
    found = []
    for top, bottom, left, right, pixels in components(ndimage.binary_fill_holes(mask)):
        h, w = bottom - top, right - left
        if (left + right) / 2 > 0.35 * width or not 12 <= h <= bar or not 2.5 <= w / h <= 8 or pixels < 0.75 * h * w:
            continue
        found.append((top, bottom, left, right))
    return found


def longest_run(mask_row: np.ndarray):
    """(start, end) of the longest True run in a 1-D mask, or None."""
    edges = np.flatnonzero(np.diff(np.concatenate(([0], mask_row.astype(np.int8), [0]))))
    if edges.size == 0:
        return None
    starts, ends = edges[::2], edges[1::2]
    k = int(np.argmax(ends - starts))
    return int(starts[k]), int(ends[k])


def table_span(rgb, top, bottom, label):
    """Left/right of a table from its horizontal border lines (BORDER, the longest run on a row); falls back to the
    label cells. The longest run is used because other BORDER pixels (the sidebar's vertical edge) sit on the row."""
    border = color_mask(rgb, BORDER, 3)
    runs = [longest_run(border[y]) for y in range(max(top - 4, 0), min(bottom + 4, rgb.shape[0]))]
    runs = [r for r in runs if r and r[1] - r[0] >= 200]
    if runs:
        return min(r[0] for r in runs), max(r[1] for r in runs)
    cols = np.flatnonzero(label[top:bottom].any(0))
    return int(cols.min()), int(cols.max()) + 1


def find_sections(rgb):
    height = rgb.shape[0]
    label = color_mask(rgb, LABEL, 3)
    rows = np.flatnonzero(label.mean(1) >= 0.03)
    if rows.size == 0:
        return []
    tables, start, prev = [], rows[0], rows[0]
    for r in rows[1:]:
        if r - prev >= 20:
            tables.append((start, prev + 1)); start = r
        prev = r
    tables.append((start, prev + 1))
    tables = [t for t in tables if t[1] - t[0] >= 40]
    bars = [c for c in components(color_mask(rgb, BRAND, 12))
            if 2 <= (c[1] - c[0]) / max(c[3] - c[2], 1) <= 3 and c[1] - c[0] >= 12]
    sections = []
    for top, bottom in tables:
        left, right = table_span(rgb, top, bottom, label)
        above = [b for b in bars if 0 < top - b[1] <= 200]
        title = max(above, key=lambda b: b[1]) if above else None
        box_top = title[0] if title else top
        box_left = min(left, title[2]) if title else left
        sections.append(((int(box_top), int(bottom), int(box_left), int(right)), bottom >= height - 2))
    return sections


def is_info_page(rgb) -> bool:
    """Info tables: the label column is one solid LABEL run >= 8% of the page wide, followed within 4 px by a white
    value cell, that starts at the same column on >= 40 rows (a gradient side panel only gives short, scattered runs;
    a light taskbar runs into the image edge)."""
    width = rgb.shape[1]
    label = color_mask(rgb, LABEL, 3)
    starts = Counter()
    for y in np.flatnonzero(label.mean(1) >= 0.03):
        run = longest_run(label[y])
        # the label cell is followed by its white value cell (rules out e.g. a light taskbar at the image edge)
        if run and run[1] - run[0] >= 0.08 * width and (rgb[y, run[1]:run[1] + 4].min(1) >= 250).any():
            starts[run[0]] += 1
    return bool(starts) and starts.most_common(1)[0][1] >= 40


def plan(rgb):
    # info first: its strict table test never fires on a home page, while the home test (a blue button) would fire
    # on the info page's blue "个人参保信息" tab
    if is_info_page(rgb):
        return "info", [(f"section{k}" + ("_cut" if cut else ""), box)
                        for k, (box, cut) in enumerate(find_sections(rgb), 1)]
    header = find_header(rgb)
    toast = find_toast(rgb, header)
    buttons = find_buttons(rgb, header)
    if toast is not None or buttons:
        regions = ([("toast", toast)] if toast is not None else []) + [(f"button{k}", b) for k, b in enumerate(buttons, 1)]
        return "home", regions
    return "unknown", []


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("out", type=Path)
    parser.add_argument("images", nargs="+", type=Path)
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    for path in args.images:
        image = Image.open(path).convert("RGB")
        kind, regions = plan(np.asarray(image).astype(np.int16))
        print(f"{path.name} {image.width}x{image.height}: {kind}")
        for name, (top, bottom, left, right) in regions:
            box = (max(left - PAD, 0), max(top - PAD, 0), min(right + PAD, image.width), min(bottom + PAD, image.height))
            print(f"  {name}: x {box[0]}-{box[2]}, y {box[1]}-{box[3]}")
            image.crop(box).save(args.out / f"{path.stem[:8]}_{name}.png")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
