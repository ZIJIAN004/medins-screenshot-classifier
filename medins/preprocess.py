"""Turn one screenshot into the pieces that get sent to OCR.

    prep = prepare(image)   # -> Prepared(device, form, watermark, pc_page, parts=[Part(name, image, cut)], ...)

  phone (short / card / long / other):
    short / long     -> cut into cards at the gray separator bands (on the original pixels, before any cleanup);
                        a card list (>= 2 complete cards, or any complete card on a long page) -> every complete
                        card on its own; a card cut by the screenshot edge is not sent, only flagged (card_cut);
                        otherwise (detail / home / ... pages have no 2 complete cards) -> the whole page
    card             -> the whole page
    watermark found  -> every part gets its watermark strokes painted white (watermark text otherwise leaks into
                        values or makes MinerU drop whole blocks); watermark_image() renders the watermark alone
  pc:
    info page        -> one part per section (title + table); "_cut" when the table runs off the bottom
    home page        -> the "获取信息失败" toast and the "点击重新获取" button
    unknown          -> the whole page
  skip (< 300 px)    -> no parts
"""
from __future__ import annotations

import io
from dataclasses import dataclass, field

import numpy as np
from PIL import Image
from scipy import ndimage

from .classify_screens import classify, has_watermark, watermark_mask
from .home_card import dash_rows
from .split_cards import edge_cuts, find_cards
from .split_pc import PAD, plan


@dataclass
class Part:
    name: str
    image: Image.Image
    cut: bool = False

    def png(self) -> bytes:
        buf = io.BytesIO()
        self.image.save(buf, "PNG")
        return buf.getvalue()


@dataclass
class Prepared:
    device: str            # phone / pc / skip
    form: str              # short / long / card / pc / other / skip
    watermark: bool = False
    pc_page: str = ""      # home / info / unknown (pc only)
    parts: list[Part] = field(default_factory=list)
    # cards cut off by the screenshot edge (phone short / long; used when the page turns out to be a record list):
    # top / bottom = a cut card is there; *_sent = that piece went to OCR; pieces = card pieces that went to OCR
    card_cut: dict = field(default_factory=dict)
    # short page cut into cards: the whole page (watermark cleaned), OCR'd instead if the cards are not a record list
    whole: Image.Image | None = None
    # phone short page: rows of the 医保码 card showing a bare dash (medins.home_card; used on the App home page)
    dash_rows: dict | None = None


WM_REACH = 13  # px around detected watermark strokes taken as watermark when faint gray
WM_BG_WINDOW = 11      # local background = brightest value in an 11 x 11 window (strokes are 2-4 px thin)
WM_DARKER = (7, 32)    # on a non-white background a watermark stroke core is 7-32 levels darker than it (measured
                       # 4-25 on the light-gray 查询失败原因 box; below 7 is JPEG noise that merges into blobs, the faint
                       # edge is covered by the 1 px rim)
WM_TEXT_GAP = 60       # pixels within 2 px of anything 60+ levels darker than the background (real text) are kept
WHITE_BG = 250         # local background at or above this: the page itself, handled by the original white-page rule


def watermark_strokes(image: Image.Image, rgb: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """(stroke mask, local background color).
    White page: classify_screens.watermark_mask (validated rule, strokes next to pure white).
    Light-gray boxes and card backgrounds (that rule needs pure white next to a stroke, so it found nothing there):
    strokes are measured against the local background instead."""
    lum = rgb.mean(2)
    bg_lum = ndimage.maximum_filter(lum, WM_BG_WINDOW)
    darker = bg_lum - lum
    gray = (rgb.max(2) - rgb.min(2)) < 25
    cand = gray & (darker >= WM_DARKER[0]) & (darker <= WM_DARKER[1]) & (bg_lum >= 225) & (bg_lum < WHITE_BG)
    flat = ndimage.binary_opening(cand, np.ones((7, 7)))       # shading, shadows, filled shapes
    hline = ndimage.binary_opening(cand, np.ones((1, 25)))     # separators, borders
    vline = ndimage.binary_opening(cand, np.ones((25, 1)))
    near_text = ndimage.minimum_filter(lum, 5) < bg_lum - WM_TEXT_GAP
    tinted = cand & ~flat & ~hline & ~vline & ~near_text
    bg = np.stack([ndimage.maximum_filter(rgb[..., c], WM_BG_WINDOW) for c in range(3)], -1)
    return watermark_mask(image) | tinted, bg


def remove_watermark(image: Image.Image) -> Image.Image:
    """Paint the watermark strokes (and a 1 px rim of their anti-aliasing) with the local background color: white on
    the page, the box's gray inside a gray box (painting white there drew white outlines around the strokes)."""
    rgb = np.asarray(image.convert("RGB")).astype(np.int16)
    mask, bg = watermark_strokes(image, rgb)
    lum = rgb.mean(2)
    rim = ndimage.binary_dilation(mask, np.ones((3, 3)))
    rim &= (lum >= 215) & ((rgb.max(2) - rgb.min(2)) < 25)  # never touch real text or colored UI
    out = rgb.copy()
    out[rim] = bg[rim]
    return Image.fromarray(out.astype(np.uint8))


def watermark_image(image: Image.Image, scale: float = 0.5) -> Image.Image:
    """The watermark alone, dark on white, darkness graded by the original gray level (reads far better in OCR
    than a hard black/white stroke mask), downscaled to half size."""
    rgb = np.asarray(image.convert("RGB")).astype(float)
    lum, spread = rgb.mean(2), rgb.max(2) - rgb.min(2)
    # the stroke mask drops the thick joints and crossings of a glyph (they fail its 7x7 "flat" test); a 5x5 reach left
    # them white and broke the glyph (P2: "6" read as "3" in 7 of 9 copies); WM_REACH covers the widest joint
    near = ndimage.binary_dilation(watermark_mask(image), np.ones((WM_REACH, WM_REACH)))
    band = near & (spread < 25) & (lum >= 215) & (lum < 250)
    out = np.where(band, 255 - np.clip((250 - lum) / 35, 0, 1) * 255, 255).astype(np.uint8)
    out = Image.fromarray(out)
    return out.resize((max(1, int(out.width * scale)), max(1, int(out.height * scale))), Image.LANCZOS)


def prepare(image: Image.Image) -> Prepared:
    image = image.convert("RGB")
    form = classify(*image.size)
    if form == "skip":
        return Prepared("skip", "skip")
    if form == "pc":
        rgb = np.asarray(image).astype(np.int16)
        page, regions = plan(rgb)
        prep = Prepared("pc", "pc", pc_page=page)
        for name, (top, bottom, left, right) in regions:
            box = (max(left - PAD, 0), max(top - PAD, 0), min(right + PAD, image.width), min(bottom + PAD, image.height))
            prep.parts.append(Part(name, image.crop(box), cut=name.endswith("_cut")))
        if not prep.parts:
            prep.parts.append(Part("page", image))
        return prep
    prep = Prepared("phone", form, watermark=has_watermark(image))
    if form in ("short", "long"):
        rgb = np.asarray(image).astype(np.int16)
        cards, bands = find_cards(rgb)
        cut = edge_cuts(rgb, bands)
        edge = {tuple(p) for p in (cut["top"], cut["bottom"]) if p is not None}
        complete = [c for c in cards if tuple(c) not in edge]
        if len(complete) >= 2 or (form == "long" and complete):
            # a card list (whole screen or stitched): every complete card goes to OCR on its own; a card cut by the
            # screenshot edge is not sent, only flagged (the next screenshot shows it whole)
            prep.parts = [Part(f"card{k}", image.crop((0, top, image.width, bottom))) for k, (top, bottom) in enumerate(complete, 1)]
            sent, pieces = (lambda piece: False), len(complete)
            if form == "short":  # if the cards turn out not to be a record list, the pipeline OCRs the whole page
                prep.whole = image
        else:  # detail / home / other pages: the whole page, every piece included
            sent, pieces = (lambda piece: piece is not None), cut["segments"]
        if form == "short":
            prep.dash_rows = dash_rows(rgb)
        prep.card_cut = {"top": cut["top"] is not None, "bottom": cut["bottom"] is not None,
                         "top_sent": sent(cut["top"]), "bottom_sent": sent(cut["bottom"]), "pieces": pieces}
    if not prep.parts:
        prep.parts = [Part("page", image)]
    if prep.watermark:
        for part in prep.parts:
            part.image = remove_watermark(part.image)
        if prep.whole is not None:
            prep.whole = remove_watermark(prep.whole)
    return prep
