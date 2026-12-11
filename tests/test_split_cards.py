"""Card truncation detection on synthetic list pages: blue title bar, white cards, gray separator bands."""
from types import SimpleNamespace

import numpy as np

from medins.extract import extract
from medins.split_cards import edge_cuts, find_cards

W = 1000
BLUE, WHITE, GRAY = (40, 100, 230), (255, 255, 255), (247, 247, 247)


def page(*blocks):
    """blocks: (color, height) stacked top to bottom."""
    return np.concatenate([np.full((h, W, 3), c, np.int16) for c, h in blocks])


def cuts(rgb):
    return edge_cuts(rgb, find_cards(rgb)[1])


def test_complete_cards_not_cut():
    rgb = page((BLUE, 250), (GRAY, 25), (WHITE, 800), (GRAY, 25), (WHITE, 800), (GRAY, 300))
    r = cuts(rgb)
    assert r["top"] is None and r["bottom"] is None and r["segments"] == 2


def test_bottom_card_cut_by_image_edge():
    rgb = page((BLUE, 250), (GRAY, 25), (WHITE, 800), (GRAY, 25), (WHITE, 800), (GRAY, 25), (WHITE, 400))
    r = cuts(rgb)
    assert r["top"] is None and r["bottom"] == (1925, 2325) and r["segments"] == 3


def test_top_card_cut_under_title_bar():
    rgb = page((BLUE, 250), (WHITE, 200), (GRAY, 25), (WHITE, 800), (GRAY, 25), (WHITE, 800), (GRAY, 300))
    r = cuts(rgb)
    assert r["top"] == (250, 450) and r["bottom"] is None and r["segments"] == 3


def test_only_last_row_clipped_counts_as_complete():
    # 760 of 800 rows (95%) visible: only the "查看详情" row is clipped, the fields are all there
    rgb = page((BLUE, 250), (GRAY, 25), (WHITE, 800), (GRAY, 25), (WHITE, 800), (GRAY, 25), (WHITE, 760))
    assert cuts(rgb)["bottom"] is None


def test_fields_complete_only_details_row_clipped_counts_as_complete():
    # 570 of 800 rows (71%): every field visible, the "查看详情" row and padding clipped (as on a real page)
    rgb = page((BLUE, 250), (GRAY, 25), (WHITE, 800), (GRAY, 25), (WHITE, 800), (GRAY, 25), (WHITE, 570))
    assert cuts(rgb)["bottom"] is None


def test_fields_missing_counts_as_cut():
    rgb = page((BLUE, 250), (GRAY, 25), (WHITE, 800), (GRAY, 25), (WHITE, 800), (GRAY, 25), (WHITE, 440))  # 55%
    assert cuts(rgb)["bottom"] is not None


def test_cut_card_marked_in_raw_and_flags():
    md = ("## I示例省示例市\n\n单位名称 示例大学\n\n参保险种 城乡居民基本医疗保险\n\n参保状态 正常参保\n\n本次参保日期 2020-01-01\n\n"
          "## 查看详情\n\n## I示例省示例市\n\n单位名称 示例中学\n\n参保险种 城乡居民基本医疗保险\n")
    prep = SimpleNamespace(device="phone", form="short", pc_page="",
                           card_cut={"top": False, "bottom": True, "top_sent": False, "bottom_sent": True, "pieces": 2})
    info = extract(md, prep)
    assert "card_cut" in info["status"]["flags"]
    assert info["raw"][-1].get("_截断") is True and "_截断" not in info["raw"][0]
    # one record fewer than card pieces (MinerU dropped one): flag only, no guessing which record
    prep.card_cut["pieces"] = 3
    info = extract(md, prep)
    assert "card_cut" in info["status"]["flags"] and not any("_截断" in r for r in info["raw"])
