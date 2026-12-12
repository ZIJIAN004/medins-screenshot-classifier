"""App home page (医保码 card): which value row shows a bare dash "—".

The card's white lower part has two rows, 医保钱包额度 (upper) and 职工医保个人账户余额 (lower), each with its value at
the right. A value shown as a lone dash is never output by MinerU (5 of 5 eval home pages), so the pipeline looks for
it in the pixels: a short flat stroke in the right part of a row.

    dash_rows(rgb)   # -> {"upper": bool, "lower": bool} for the first white card band holding a dash, else both False;
                     #    None when no white card band is found

Measured on the 6 eval home pages (width 1179-1316): the dash is 5-7 px tall and 58-60 px wide (~0.046 W); digits are
~45 x 32, the decimal point ~8 x 9, "*" ~18 x 16, the eye icon is round. The white card band is 190-258 px tall.
"""
from __future__ import annotations

import numpy as np
from scipy import ndimage


def white_bands(rgb: np.ndarray) -> list[tuple[int, int]]:
    """Row runs whose central 80% is mostly white, at least 0.08 W tall, starting in the top 60% of the page."""
    h, w = rgb.shape[:2]
    frac = (rgb[:, int(w * .1):int(w * .9)].min(2) >= 240).mean(1) >= 0.6
    runs, start = [], None
    for y, v in enumerate(np.append(frac, False)):
        if v and start is None:
            start = y
        elif not v and start is not None:
            if y - start >= 0.08 * w and start < 0.6 * h:
                runs.append((start, y))
            start = None
    return runs


def find_eye(rgb: np.ndarray, bands: list[tuple[int, int]]) -> dict:
    width = rgb.shape[1]
    candidates = []
    for top, bottom in bands:
        if bottom - top > .30 * width:
            continue
        area = rgb[top:(top + bottom) // 2, int(width * .72):]
        gray = (np.ptp(area, axis=2) < 22) & (area.min(2) > 145) & (area.max(2) < 234)
        labels, _ = ndimage.label(gray, np.ones((3, 3)))
        for number, box in enumerate(ndimage.find_objects(labels), 1):
            icon = labels[box] == number
            height, size = icon.shape
            if not .022 * width < size < .06 * width:
                continue
            holes = (ndimage.binary_fill_holes(icon) ^ icon).mean()
            if holes > .03 and .55 < height / size < .95:
                state = "open"
            elif holes == 0 and .28 < height / size < .57 and .2 < icon.mean() < .58:
                state = "closed"
            else:
                continue
            candidates.append({"eye": state, "bounds": (top, bottom)})
    return candidates[0] if len(candidates) == 1 else {}


def dash_rows(rgb: np.ndarray) -> dict | None:
    h, w = rgb.shape[:2]
    bands = white_bands(rgb)
    if not bands:
        return None
    eye = find_eye(rgb, bands)
    if eye:
        bands = [eye["bounds"]]
    x0 = int(w * 0.6)
    for top, bottom in bands:
        ink = rgb[top:bottom, x0:].min(2) < 200
        lab, _ = ndimage.label(ink)
        found = {"upper": False, "lower": False, **eye}
        for sl in ndimage.find_objects(lab):
            sh, sw = sl[0].stop - sl[0].start, sl[1].stop - sl[1].start
            if sh <= 0.012 * w and 0.025 * w <= sw <= 0.09 * w and sw >= 5 * sh:
                centre = top + (sl[0].start + sl[0].stop) / 2
                found["upper" if centre < (top + bottom) / 2 else "lower"] = True
        if found["upper"] or found["lower"]:
            return found
    return {"upper": False, "lower": False, **eye}


def value_dashes(rgb: np.ndarray) -> dict | None:
    """参保查询 card: which of its two value cells (left 职工医保个人账户余额, right 月缴费基数) shows a bare dash, and which
    dash: {"left": "—" | "--" | "", "right": ...}; None when no white card band is found. MinerU outputs the two labels
    but never a lone dash above them (1 of 1 eval page).

    A dash is a run of 1-2 flat strokes on one line, nothing else around it. Measured (width 1280): "—" one stroke
    62 x 8; "--" two strokes 16 x 8, 2 px apart. Strokes of label characters are flat too but touch other strokes of the
    same character within a few px, so the isolation test drops them."""
    h, w = rgb.shape[:2]
    bands = white_bands(rgb)
    if not bands:
        return None
    ink = rgb.min(2) < 200
    lab, _ = ndimage.label(ink)
    out = {"left": "", "right": ""}
    for top, bottom in bands:
        objs = []
        for k, sl in enumerate(ndimage.find_objects(lab[top:bottom]), 1):
            if sl is None:
                continue
            y0, y1, x0, x1 = sl[0].start + top, sl[0].stop + top, sl[1].start, sl[1].stop
            if y1 - y0 <= 0.008 * w and x1 - x0 >= 0.008 * w and x1 - x0 >= 1.5 * (y1 - y0):
                objs.append((y0, y1, x0, x1))
        objs.sort(key=lambda o: o[2])
        groups = []
        for o in objs:
            g = groups[-1] if groups else None
            if g and abs((o[0] + o[1]) - (g[-1][0] + g[-1][1])) <= 4 and o[2] - g[-1][3] <= 0.008 * w:
                g.append(o)
            else:
                groups.append([o])
        for g in groups:
            y0, y1 = min(o[0] for o in g), max(o[1] for o in g)
            x0, x1 = g[0][2], g[-1][3]
            m = int(0.012 * w)
            around = ink[max(y0 - m, 0):y1 + m, max(x0 - m, 0):x1 + m].sum()
            if around != ink[y0:y1, x0:x1].sum():  # anything else nearby: part of text, not a dash
                continue
            if len(g) == 1 and 0.03 * w <= x1 - x0 <= 0.09 * w:
                kind = "—"
            elif len(g) == 2 and all(o[3] - o[2] <= 0.02 * w for o in g):
                kind = "--"
            else:
                continue
            side = "left" if (x0 + x1) / 2 < w / 2 else "right"
            out[side] = out[side] or kind
        if out["left"] or out["right"]:
            return out
    return out
