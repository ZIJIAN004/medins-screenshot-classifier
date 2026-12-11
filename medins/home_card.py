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


def dash_rows(rgb: np.ndarray) -> dict | None:
    h, w = rgb.shape[:2]
    bands = white_bands(rgb)
    if not bands:
        return None
    x0 = int(w * 0.6)
    for top, bottom in bands:
        ink = rgb[top:bottom, x0:].min(2) < 200
        lab, _ = ndimage.label(ink)
        found = {"upper": False, "lower": False}
        for sl in ndimage.find_objects(lab):
            sh, sw = sl[0].stop - sl[0].start, sl[1].stop - sl[1].start
            if sh <= 0.012 * w and 0.025 * w <= sw <= 0.09 * w and sw >= 5 * sh:
                centre = top + (sl[0].start + sl[0].stop) / 2
                found["upper" if centre < (top + bottom) / 2 else "lower"] = True
        if found["upper"] or found["lower"]:
            return found
    return {"upper": False, "lower": False}
