"""Per-person identity voting in the pipeline (fictional data, no MinerU calls)."""
from medins.extract import HEADERS
from medins.pipeline import EMPTY_ID, PersonInput, Runner


def page(name="", id_masked="", id_shown="", process="ok"):
    row = dict.fromkeys(HEADERS, "")
    row.update({"参保地": "示例市", "参保人员姓名": name, "身份证号": id_masked})
    return {"image": "x.png", "source": {"page_type": "pc_insured_info"},
            "status": {"page": "ok", "message": "", "detail": "", "process": process, "flags": []},
            "identity": dict(EMPTY_ID), "tables": [{"headers": HEADERS, "rows": [[row[h] for h in HEADERS]]}],
            "raw": [], "_id_shown": id_shown}


def run_person(folder, wm, pages):
    out = Runner()._person(PersonInput("p", folder), wm, [], pages)
    return out, [dict(zip(HEADERS, e["tables"][0]["rows"][0])) for e in pages]


def test_unmasked_id_on_page_votes_and_tables_stay_masked():
    # watermark misread the last 4 (1284); two PC pages show the full ID ending 1234, one app page a masked one
    full = "110101199001011234"
    pages = [page("张示例", "110***1234", full), page("张示例", "110***1234", full),
             page("张*例", "110***1234", "110***********1234")]
    out, rows = run_person("张示例-13800000000", {"name": "", "phone": "13800000000", "id_last4": "1284"}, pages)
    assert out["identity_votes"]["id_last4"] == {"1284": 1, "1234": 2}
    assert out["identity"]["id_last4"] == "1234"
    assert all("_id_shown" not in e for e in pages)
    assert all(r["身份证号"] == "110***1234" for r in rows)  # the full ID never reaches the tables


def test_masked_name_follows_vote():
    pages = [page("张*例"), page("张示例")]
    out, rows = run_person("文件夹随便起的名字", dict(EMPTY_ID), pages)
    assert out["identity"]["name"] == "张示例"
    assert rows[0]["参保人员姓名"] == "张*例"  # masked positions kept
    assert pages[0]["identity"]["name"] == "张示例"


def test_failed_pages_do_not_vote():
    failed = {"image": "y.png", "source": {"page_type": ""}, "identity": dict(EMPTY_ID), "tables": [], "raw": [],
              "status": {"page": "", "message": "", "detail": "", "process": "ocr_failed", "flags": []}}
    out = Runner()._person(PersonInput("p", "张示例"), dict(EMPTY_ID), [], [failed])
    assert out["identity"] == EMPTY_ID and failed["identity"] == EMPTY_ID


def test_folder_name_never_votes():
    # the folder is named after someone else entirely; only the screenshots decide
    pages = [page("张示例")]
    out, _ = run_person("李别人-某银行-13900000000", {"name": "张示例", "phone": "13800000000", "id_last4": ""}, pages)
    assert out["identity"]["name"] == "张示例" and out["identity"]["phone"] == "13800000000"
    assert "李别人" not in str(out["identity_votes"]) and "13900000000" not in str(out["identity_votes"])


def test_card_from_page_matches_title_occurrence():
    from medins.pipeline import card_from_page
    page = ("# 参保记录查询\n\n## I示例省甲市乙县\n\n单位名称\n\n甲公司\n\n"
            "## 示例省甲市乙县\n\n单位名称\n\n乙公司\n\n## 查看详情\n\n## 示例省丙市\n\n单位名称\n\n丙公司")
    cards = ["## 示例省甲市乙县\n\n单位名称\n\n甲公司", "## 示例省甲市乙县\n\n## 查看详情", "## 示例省丙市"]
    assert "乙公司" in card_from_page(cards, 1, page) and "甲公司" not in card_from_page(cards, 1, page)
    assert "丙公司" in card_from_page(cards, 2, page)
    assert card_from_page(["## 示例省丁市"], 0, page) == ""
    assert "甲公司" in card_from_page(["查看详情", "x", "y"], 0, page)  # no title: by position, same card count
