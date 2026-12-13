"""Per-person identity voting in the pipeline (fictional data, no MinerU calls)."""
import io
import threading
from concurrent.futures import Future
from types import SimpleNamespace

import pytest
from PIL import Image

from medins import pipeline
from medins.extract import HEADERS
from medins.pipeline import EMPTY_ID, PersonInput, Runner, card_title, prepare_one
from medins.preprocess import without_title_bar


@pytest.mark.parametrize('workers', [1, 2])
def test_whole_and_title_fallback_budget(monkeypatch, workers):
    runner = Runner(api_workers=workers, std_model=None, keep_markdown=True)
    calls = []

    def parse(data, name):
        calls.append((data, threading.get_ident()))
        return {b'card': '', b'whole': '参保查询', b'title': '示例市'}[data]

    monkeypatch.setattr(pipeline.cf, 'ProcessPoolExecutor', pipeline.cf.ThreadPoolExecutor)
    monkeypatch.setattr(pipeline, 'prepare_one', lambda data: dict(
        device='phone', form='short', watermark=False, whole_png=b'whole', title_png=b'title',
        parts=[('card', b'card', False, b'raw')]))
    monkeypatch.setattr(pipeline, 'detect_page', lambda *args: 'app_insurance_query')
    monkeypatch.setattr(runner, '_parse', parse)
    person = PersonInput('test', images=[pipeline.ImageInput('screen', b'input')])
    result = runner.run([person])
    assert [data for data, thread in calls] == [b'card', b'whole', b'title']
    assert len({thread for data, thread in calls}) == workers
    assert calls[1][1] == calls[2][1]
    assert result['persons'][0]['per_image'][0]['markdown'] == ['示例市', '参保查询']


def card_png(bars):
    image = Image.new("RGB", (1000, 650), "white")
    for left in bars:
        image.paste("#1565c0", (left, 70, left + 8, 104))
    image.paste("black", (75, 85, 110, 90))
    buffer = io.BytesIO()
    image.save(buffer, "PNG")
    return buffer.getvalue()


@pytest.mark.parametrize("header,reply,expected", [
    ("## 示例市", None, "示例市"),
    ("个人账户信息 示例县", None, "示例县"),
    ("", "## 示例市", "示例市"),
    ("", "示例市\n另一县", ""),
    ("", None, ""),
])
def test_pc_account_picker(header, reply, expected):
    runner = Runner(std_model=None)
    runner.std_model = "vlm"
    calls = []

    def standard(jobs):
        calls.extend(jobs)
        return [reply]

    runner._std_many = standard
    png = card_png([])
    first = Future()
    first.set_result(header + "\n<table><tr><td>医保账户余额</td><td>0.00</td></tr></table>")
    prep = dict(device="pc", form="pc", pc_page="info", watermark=False, card_cut={})
    entry, state = runner._read(1, SimpleNamespace(file="test"), prep, [("section2", False, first, png, png)])
    assert len(calls) == int(not header)
    if calls:
        assert Image.open(io.BytesIO(calls[0][0])).size == (400, 80)
    table, = runner._finish(entry, state, dict(EMPTY_ID))["tables"]
    row = dict(zip(table["headers"], table["rows"][0]))
    assert row["参保地"] == expected
    assert row["医保账户余额"] == "0.00"


def test_title_bar_removal_is_local_and_unambiguous():
    image = Image.open(io.BytesIO(without_title_bar(card_png([40, 600]))))
    assert image.getpixel((42, 80)) == (255, 255, 255)
    assert image.getpixel((602, 80)) == (21, 101, 192)
    assert image.getpixel((80, 86)) == (0, 0, 0)
    for bars in ([], [35, 55]):
        original = card_png(bars)
        assert without_title_bar(original) == original


@pytest.mark.parametrize("form", ["card", "long", "short"])
@pytest.mark.parametrize("prefix,retry,expected", [
    ("■", None, ""), ("—", None, ""), ("", None, ""),
    ("一", "陕西省渭南市富平县", ""), ("一", "一陕西省渭南市富平县", "一"),
    ("一", "无标题", "一"), ("一", None, "一"), (None, "陕西省渭南市富平县", ""),
])
def test_card_title_retry(form, prefix, retry, expected):
    title = "陕西省渭南市富平县"
    body = "单位名称：示例学校\n\n参保险种：城乡居民基本医疗保险\n\n参保状态：暂停参保\n\n本次参保日期：2009-12-01"
    first = Future()
    first.set_result(("## " + prefix + title + "\n\n" if prefix is not None else "") + body)
    png = card_png([40])
    runner = Runner(std_model=None)
    runner.std_model = "vlm"
    calls = []

    def standard(jobs):
        calls.extend(jobs)
        return [retry + "\n\n单位名称：错误单位" if retry else None]

    runner._std_many = standard
    prep = dict(device="phone", form=form, watermark=False, whole_png=png if form == "short" else b"",
                std_parts=form != "long", card_cut={})
    entry, state = runner._read(1, SimpleNamespace(file="test"), prep, [("card1", False, first, png, png)])
    assert len(calls) == int(prefix in (None, "一"))
    if calls:
        assert calls[0][0] == without_title_bar(png)
    assert card_title(state["mds"][0]) == expected + title
    result = runner._finish(entry, state, dict(EMPTY_ID))
    table, = result["tables"]
    values, = table["rows"]
    row = dict(zip(table["headers"], values))
    assert row["参保地"] == expected + title
    assert row["参保单位名称"] == "示例学校"
    assert body in state["mds"][0]


@pytest.fixture(scope="module")
def single_screen():
    screen = Image.new("RGB", (1000, 2100), (247, 247, 247))
    screen.paste("#1565c0", (0, 0, 1000, 250))
    screen.paste(Image.open(io.BytesIO(card_png([40]))), (0, 275))
    buffer = io.BytesIO()
    screen.save(buffer, "PNG")
    prep = prepare_one(buffer.getvalue())
    assert prep["single_bounds"] == (275, 925)
    assert not prep["whole_png"]
    return prep


@pytest.mark.parametrize("case", ["normal", "missing", "prefix", "body", "date", "edge", "detail", "home", "empty"])
def test_single_screen_routing(single_screen, case):
    title = "陕西省渭南市富平县"
    body = "单位名称：示例学校\n\n参保险种：城乡居民基本医疗保险\n\n参保状态：暂停参保\n\n本次参保日期：2009-12-01"
    complete = title + "\n\n" + body
    card = {"missing": body, "prefix": "一" + complete, "body": title,
            "date": complete.replace("2009-12-01", "错误日期")}.get(case, complete)
    text = {"detail": "参保记录详情", "home": "国家医保服务平台\n参保记录查询",
            "empty": "参保记录查询\n暂无记录"}.get(case, "参保记录查询\n\n" + card)
    prep = dict(single_screen)
    if case == "edge":
        prep["card_cut"] = dict(prep["card_cut"], bottom=True, bottom_sent=True)
    runner = Runner(std_model=None)
    runner.std_model = "vlm"
    calls = []

    def submit(read, png, name):
        assert read == runner._parse_std
        calls.append(name)
        image = Image.open(io.BytesIO(png))
        assert image.size == ((1000, 2100) if case == "detail" else (1000, 650))
        if case in ("prefix", "missing"):
            assert image.getpixel((42, 80)) == (255, 255, 255)
        response = Future()
        response.set_result(title if case in ("prefix", "missing") else complete)
        return response

    runner._submit = submit
    first = Future()
    first.set_result(text)
    name, cleaned, cut, raw = prep["parts"][0]
    entry, state = runner._read(1, SimpleNamespace(file="test"), prep, [(name, cut, first, raw, cleaned)])
    assert len(calls) == int(case not in ("normal", "home", "empty"))
    if case in ("detail", "home", "empty"):
        assert not state["as_cards"]
        return
    assert state["as_cards"]
    result = runner._finish(entry, state, dict(EMPTY_ID))
    assert result["source"]["page_type"] == "app_record_list"
    table, = result["tables"]
    values, = table["rows"]
    row = dict(zip(table["headers"], values))
    assert (row["参保地"], row["参保单位名称"], row["参保时间"]) == (title, "示例学校", "2009-12-01")


@pytest.mark.parametrize("eye,reply,expected,calls", [
    ("closed", None, "****", 0),
    ("open", "医保钱包额度 1.00\n职工医保个人账户余额 2.00", "2.00", 1),
    ("open", None, "", 1),
    ("unknown", None, "****", 0),
])
def test_home_amount_retry(eye, reply, expected, calls):
    runner = Runner(std_model=None)
    runner.std_model = "vlm"
    requests = []

    def standard(jobs):
        requests.extend(jobs)
        assert Image.open(io.BytesIO(jobs[0][0])).size == (1000, 200)
        return [reply]

    runner._std_many = standard
    prep = dict(device="phone", form="short", watermark=False, card_cut={},
                dash_rows=dict(eye=eye, bounds=(100, 300)))
    first = Future()
    first.set_result("国家医保服务平台\n医保码（医保电子凭证）\n示例市\n医保钱包额度 ****\n职工医保个人账户余额 ****\n扫一扫")
    entry, state = runner._read(1, SimpleNamespace(file="home"), prep, [("page", False, first, card_png([]), b"")])
    result = runner._finish(entry, state, dict(EMPTY_ID))
    assert len(requests) == calls
    assert result["tables"][0]["rows"][0][HEADERS.index("医保账户余额")] == expected
    assert ("value_unread" in result["status"]["flags"]) == (not expected)


def test_query_retry_keeps_existing_value():
    runner = Runner(std_model=None)
    runner._std_many = lambda jobs: ["0.00\n\n职工医保个人账户 余额(元)\n月缴费基数 123.00"]
    prep = dict(device="phone", form="short", value_dashes={"right": "--"})
    md = "参保查询\n示例市\n职工医保个人账户余额(元)\n月缴费基数(元)\n参保状态 正常参保"
    assert runner._retry_amounts("app_insurance_query", md, prep, b"", "query") == {"医保账户余额": "0.00"}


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
    assert pages[0]["identity"]["name"] == ""  # per_image keeps page-own raw identity, not overwritten by batch vote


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


def test_single_image_skips_process_pool(monkeypatch):
    def fail_pool(*args, **kwargs):
        raise AssertionError("ProcessPoolExecutor should not be created for 1 image")

    runner = Runner(prep_workers=4, api_workers=2, std_model=None)
    monkeypatch.setattr(pipeline.cf, "ProcessPoolExecutor", fail_pool)
    monkeypatch.setattr(pipeline, "prepare_one", lambda data: dict(
        device="skip", form="skip", watermark=False, parts=[]))
    res = runner.run([PersonInput("p", images=[pipeline.ImageInput("a.png", b"x")])])
    assert res["persons"][0]["per_image"][0]["status"]["process"] == "skipped"


def test_conflicting_identity_is_flagged_not_overwritten():
    pages = [page("罗*斐", "320***8888")]
    out, rows = run_person("batch", {"name": "马力博", "phone": "", "id_last4": "1234"}, pages)
    assert rows[0]["参保人员姓名"] == "罗*斐"
    assert rows[0]["身份证号"] == "320***8888"
    assert "identity_conflict" in pages[0]["status"]["flags"]
    assert "identity_corrected" not in pages[0]["status"]["flags"]
    assert pages[0]["status"]["needs_review"] is True


def test_single_char_ocr_typo_still_corrects():
    pages = [page("王沛王", "320***1284"), page("王沛壬", "320***1234")]
    out, rows = run_person("batch", {"name": "王沛壬", "phone": "", "id_last4": "1234"}, pages)
    assert rows[0]["参保人员姓名"] == "王沛壬"
    assert rows[0]["身份证号"] == "320***1234"
    assert "identity_corrected" in pages[0]["status"]["flags"]
    assert "identity_conflict" not in pages[0]["status"]["flags"]


def test_full_unmasked_id_is_preserved():
    from medins.normalize import norm_id
    full = "110101199001011234"
    assert norm_id(full) == full
    assert norm_id("11010119900101123x") == "11010119900101123X"
    assert norm_id("110***********1234") == "110***1234"
    pages = [page("张示例", full, full), page("张*例", "110***1234", "110***********1234")]
    out, rows = run_person("张示例", {"name": "", "phone": "", "id_last4": "1234"}, pages)
    assert out["identity"]["id_last4"] == "1234"
    assert rows[0]["身份证号"] == full
    assert rows[1]["身份证号"] == "110***1234"


def test_masked_only_name_votes_and_dropped_star_does_not_conflict():
    # No unmasked name anywhere: masked names ("罗*斐" and "罗**斐") merge and win even if one page dropped `*` ("罗斐")
    pages = [page("罗*斐"), page("罗**斐"), page("罗斐")]
    out, rows = run_person("batch", dict(EMPTY_ID), pages)
    assert out["identity"]["name"] == "罗*斐"
    assert out["identity_votes"]["name"] == {"罗*斐": 2}
    assert all("identity_conflict" not in p["status"]["flags"] for p in pages)

    # OCR dropped `*` ("罗斐" vs voted "罗宇斐") must not false-alarm identity_conflict
    dropped = [page("罗斐"), page("罗宇斐")]
    out2, rows2 = run_person("batch", {"name": "罗宇斐", "phone": "", "id_last4": ""}, dropped)
    assert out2["identity"]["name"] == "罗宇斐"
    assert rows2[0]["参保人员姓名"] == "罗斐"
    assert "identity_conflict" not in dropped[0]["status"]["flags"]


def test_fullwidth_star_and_same_surname_conflict():
    # Full-width star is preserved instead of overwritten
    fw = [page("张＊三"), page("张小三")]
    _, rows_fw = run_person("batch", {"name": "张小三", "phone": "", "id_last4": ""}, fw)
    assert rows_fw[0]["参保人员姓名"] == "张＊三"
    assert "identity_conflict" not in fw[0]["status"]["flags"]

    # Two-char name mismatch ("张三" vs "张四") or multi-char >=2 mismatches ("欧阳小明" vs "欧某大华") -> conflict, not overwrite
    p2 = [page("张三")]
    _, r2 = run_person("batch", {"name": "张四", "phone": "", "id_last4": ""}, p2)
    assert r2[0]["参保人员姓名"] == "张三" and "identity_conflict" in p2[0]["status"]["flags"]

    p4 = [page("欧阳小明")]
    _, r4 = run_person("batch", {"name": "欧某大华", "phone": "", "id_last4": ""}, p4)
    assert r4[0]["参保人员姓名"] == "欧阳小明" and "identity_conflict" in p4[0]["status"]["flags"]


def test_split_cards_never_merge_across_card_boundaries():
    runner = Runner(std_model=None)
    entry = {"image_index": 1, "image": "cards.png"}
    prep = dict(device="phone", form="long", pc_page="", card_cut={}, dash_rows=None, value_dashes=None)
    state = {
        "mds": [
            "## 江苏省苏州市\n\n单位名称 甲公司\n\n参保险种 职工基本医疗保险",
            "参保状态 正常参保\n\n本次参保日期 2024-03-01",
        ],
        "prep": prep, "parts": [], "source": {"device": "phone", "form": "long", "page_type": "", "watermark": False, "parts": 2},
        "as_cards": True, "failed": 0, "used_std": False,
    }
    res = runner._finish(entry, state, dict(EMPTY_ID))
    assert len(res["tables"][0]["rows"]) == 2
    assert res["status"]["needs_review"] is True
    assert any(a["code"] == "missing_required_fields" for a in res["status"]["anomalies"])


def test_single_card_retry_failure_preserves_first_read(single_screen):
    title = "陕西省渭南市富平县"
    body = "单位名称：示例学校\n\n参保险种：城乡居民基本医疗保险\n\n参保状态：暂停参保\n\n本次参保日期：2009-12-01"
    prep = dict(single_screen)
    prep["card_cut"] = dict(prep["card_cut"], bottom=True, bottom_sent=True)
    runner = Runner(std_model=None)
    runner.std_model = "vlm"
    runner._std_many = lambda jobs: [None for _ in jobs]
    first = Future()
    first.set_result("参保记录查询\n\n" + title + "\n\n" + body)
    name, cleaned, cut, raw = prep["parts"][0]
    entry, state = runner._read(1, SimpleNamespace(file="test"), prep, [(name, cut, first, raw, cleaned)])
    assert state is not None
    res = runner._finish(entry, state, dict(EMPTY_ID))
    assert res["status"]["process"] == "ok"
    assert res["tables"][0]["rows"][0][9] == "示例学校"


def test_split_card_with_query_failed_text_is_not_dropped():
    runner = Runner(std_model=None)
    entry = {"image_index": 1, "image": "cards.png"}
    prep = dict(device="phone", form="card", pc_page="", watermark=False, card_cut={}, dash_rows=None, value_dashes=None)
    state = {
        "mds": [
            "## 江苏省苏州市\n\n单位名称 甲公司\n\n参保险种 职工基本医疗保险\n\n参保状态 正常参保\n\n本次参保日期 2024-01-01",
            "## 江苏省苏州市\n\n单位名称 乙公司\n\n参保险种 职工基本医疗保险\n\n参保状态 正常参保\n\n本次参保日期 2024-03-01\n\n查询失败，请重试",
        ],
        "prep": prep, "parts": [], "source": {"device": "phone", "form": "card", "page_type": "", "watermark": False, "parts": 2},
        "as_cards": True, "failed": 0, "used_std": False,
    }
    res = runner._finish(entry, state, dict(EMPTY_ID))
    assert len(res["tables"][0]["rows"]) == 2
    assert res["tables"][0]["rows"][1][9] == "乙公司"


def test_app_home_page_identity_conflict_detected_without_voting(tmp_path):
    from medins.score import score

    # App home page has 罗*斐 / 9026 in entry["identity"], NOT in tables; batch watermark voted 马力博 / 1516
    home_row = dict.fromkeys(HEADERS, "")
    home_row.update({"参保地": "栖霞区", "医保账户余额": "****"})
    home_entry = {
        "image": "luo_home.jpg",
        "source": {"page_type": "app_home"},
        "status": {"page": "ok", "message": "", "detail": "", "process": "ok", "flags": ["value_masked"]},
        "identity": {"name": "罗*斐", "phone": "", "id_last4": "9026"},
        "tables": [{"name": "personal_info", "headers": HEADERS, "rows": [[home_row[h] for h in HEADERS]]}],
        "raw": [],
        "_id_shown": "410***********9026",
    }
    out = Runner()._person(PersonInput("default"), {"name": "马力博", "phone": "18200000000", "id_last4": "1516"}, [], [home_entry])
    assert out["identity"]["name"] == "马力博"
    assert home_entry["identity"] == {"name": "罗*斐", "phone": "", "id_last4": "9026"}
    assert "identity_conflict" in home_entry["status"]["flags"]
    assert home_entry["status"]["needs_review"] is True

    # score.py surfaces review.identity_conflicts and catches missing conflict flag when GT expects identity
    gt_dir = tmp_path / "gt"
    gt_dir.mkdir()
    gt_doc = {
        "person": "default",
        "per_image": [{
            "image": "luo_home.jpg",
            "source": {"page_type": "app_home"},
            "status": {"page": "ok", "detail": "", "flags": ["identity_conflict"]},
            "identity": {"name": "罗*斐", "phone": "", "id_last4": "9026"},
            "tables": home_entry["tables"],
        }],
    }
    (gt_dir / "default.json").write_text(__import__("json").dumps(gt_doc, ensure_ascii=False), encoding="utf-8")
    pred_path = tmp_path / "pred.json"
    pred_path.write_text(__import__("json").dumps({"persons": [out]}, ensure_ascii=False), encoding="utf-8")
    report, errors = score(gt_dir, pred_path)
    assert report["review"]["needs_review"] == 1
    assert report["review"]["identity_conflicts"] == ["luo_home.jpg"]
    assert errors == []

    # Even on an expected conflict page, misreading the page's own raw identity (e.g. 罗*斐 -> 罗*飞) MUST count as error
    gt_typo = {
        "person": "default",
        "per_image": [{
            "image": "luo_home.jpg",
            "source": {"page_type": "app_home"},
            "status": {"page": "ok", "detail": "", "flags": ["identity_conflict"]},
            "identity": {"name": "罗*飞", "phone": "", "id_last4": "9026"},
            "tables": home_entry["tables"],
        }],
    }
    (gt_dir / "default.json").write_text(__import__("json").dumps(gt_typo, ensure_ascii=False), encoding="utf-8")
    report_typo, errors_typo = score(gt_dir, pred_path)
    assert report_typo["page"]["exact"] == 0
    assert any(e["item"] == "identity.name" for e in errors_typo)

    # Missing raw identity on an identity-bearing page (app_home) MUST also count as error
    miss_out = __import__("copy").deepcopy(out)
    miss_out["per_image"][0]["identity"] = {"name": "", "phone": "", "id_last4": ""}
    miss_pred = tmp_path / "miss_pred.json"
    miss_pred.write_text(__import__("json").dumps({"persons": [miss_out]}, ensure_ascii=False), encoding="utf-8")
    report_miss, errors_miss = score(gt_dir, miss_pred)
    assert report_miss["page"]["exact"] == 0
    assert any(e["item"] == "identity.name" and e["pred"] == "" for e in errors_miss)
    assert any(e["item"] == "identity.id_last4" and e["pred"] == "" for e in errors_miss)

    # Unexpected identity_conflict on a non-conflict GT page with wrong identity MUST count as error (not exact=1)
    gt_no_conflict = {
        "person": "default",
        "per_image": [{
            "image": "luo_home.jpg",
            "source": {"page_type": "app_home"},
            "status": {"page": "ok", "detail": "", "flags": []},
            "identity": {"name": "张三", "phone": "", "id_last4": "9026"},
            "tables": home_entry["tables"],
        }],
    }
    (gt_dir / "default.json").write_text(__import__("json").dumps(gt_no_conflict, ensure_ascii=False), encoding="utf-8")
    report_bad, errors_bad = score(gt_dir, pred_path)
    assert report_bad["page"]["exact"] == 0
    assert any(e["item"] == "identity_conflict" and e["gt"] is False and e["pred"] is True for e in errors_bad)
    assert any(e["item"] == "identity.name" for e in errors_bad)

    # Same-person app_home (dropped star "罗斐" vs voted "罗宇斐") must NOT false-alarm conflict
    same_entry = {
        **home_entry,
        "status": {"page": "ok", "message": "", "detail": "", "process": "ok", "flags": []},
        "identity": {"name": "罗斐", "phone": "", "id_last4": "9026"},
        "_id_shown": "410***********9026",
    }
    Runner()._person(PersonInput("p"), {"name": "罗宇斐", "phone": "", "id_last4": "9026"}, [], [same_entry])
    assert "identity_conflict" not in same_entry["status"]["flags"]
    assert same_entry["status"]["needs_review"] is False

    # Fallback: when batch has no watermark and no PC page, app_home identity fills empty voted identity
    fb_entry = {
        **home_entry,
        "status": {"page": "ok", "message": "", "detail": "", "process": "ok", "flags": []},
        "identity": {"name": "罗*斐", "phone": "", "id_last4": "9026"},
        "_id_shown": "410***********9026",
    }
    out_fb = Runner()._person(PersonInput("p"), dict(EMPTY_ID), [], [fb_entry])
    assert out_fb["identity"]["name"] == "罗*斐" and out_fb["identity"]["id_last4"] == "9026"
    assert fb_entry["identity"]["name"] == "罗*斐"
    assert "identity_conflict" not in fb_entry["status"]["flags"]


def test_multi_part_to_std_uses_batch(monkeypatch):
    runner = Runner(prep_workers=1, api_workers=2, std_model=None)
    runner.std_model = "vlm"
    batches = []

    def fake_batch(jobs):
        batches.append([name for _, name in jobs])
        return ["## 陕西省渭南市富平县\n\n单位名称：甲公司\n\n参保险种：职工基本医疗保险\n\n参保状态：正常参保\n\n本次参保日期：2024-01-01"
                for _ in jobs]

    monkeypatch.setattr(pipeline, "prepare_one", lambda data: dict(
        device="phone", form="short", watermark=False, whole_png=b"whole", card_cut={},
        parts=[("card1", b"c1", False, b"r1"), ("card2", b"c2", False, b"r2")]))
    monkeypatch.setattr(runner, "_parse_std_batch", fake_batch)
    res = runner.run([PersonInput("p", images=[pipeline.ImageInput("a.png", b"x")])])
    assert batches == [["0_0_card1.png", "0_0_card2.png"]]
    assert res["persons"][0]["per_image"][0]["status"]["process"] == "ok"
    assert res["persons"][0]["per_image"][0]["status"]["needs_review"] is False
    assert res["persons"][0]["per_image"][0]["status"]["anomalies"] == []
    assert res["summary"]["needs_review"] == 0


def test_review_anomalies_and_boundaries(monkeypatch):
    runner = Runner(prep_workers=1, api_workers=2, std_model=None)

    def make_fut(val=None, exc=None):
        f = Future()
        if exc is not None:
            f.set_exception(exc)
        else:
            f.set_result(val)
        return f

    # 1. skipped -> needs_review
    e_skip, st = runner._read(1, SimpleNamespace(file="skip.png"),
                              dict(device="skip", form="skip", watermark=False), [])
    assert st is None
    assert e_skip["status"]["needs_review"] is True
    assert [a["code"] for a in e_skip["status"]["anomalies"]] == ["skipped"]

    # 2. unreadable -> needs_review
    e_unr, st = runner._read(2, SimpleNamespace(file="bad.png"), {"error": "无法读取图片：OSError()"}, [])
    assert st is None
    assert e_unr["status"]["needs_review"] is True
    assert [a["code"] for a in e_unr["status"]["anomalies"]] == ["unreadable"]
    assert "无法读取图片" in e_unr["status"]["anomalies"][0]["message"]

    # 3. ocr_failed -> needs_review
    e_ocr, st = runner._read(3, SimpleNamespace(file="fail.png"),
                             dict(device="phone", form="short", watermark=False, card_cut={}),
                             [("page", False, make_fut(exc=RuntimeError("timeout")), b"", b"")])
    assert st is None
    assert e_ocr["status"]["needs_review"] is True
    assert [a["code"] for a in e_ocr["status"]["anomalies"]] == ["ocr_failed"]
    assert "timeout" in e_ocr["status"]["anomalies"][0]["message"]

    # 4. partial_ocr -> needs_review with part count preserved after _person
    good_card = "## 陕西省渭南市富平县\n\n单位名称：示例学校\n\n参保险种：城乡居民基本医疗保险\n\n参保状态：暂停参保\n\n本次参保日期：2009-12-01"
    e_part, st_part = runner._read(4, SimpleNamespace(file="part.png"),
                                   dict(device="phone", form="long", watermark=False, card_cut={}),
                                   [("card1", False, make_fut(good_card), b"", b""),
                                    ("card2", False, make_fut(exc=RuntimeError("err")), b"", b"")])
    e_part = runner._finish(e_part, st_part, dict(EMPTY_ID))
    assert e_part["status"]["process"] == "partial"
    assert e_part["status"]["needs_review"] is True
    assert [a["code"] for a in e_part["status"]["anomalies"]] == ["partial_ocr"]
    assert "1/2" in e_part["status"]["anomalies"][0]["message"]

    # 5. unclassified -> needs_review
    e_unc, st_unc = runner._read(5, SimpleNamespace(file="other.png"),
                                 dict(device="phone", form="other", watermark=False, card_cut={}),
                                 [("page", False, make_fut("随便什么无关截图内容"), b"", b"")])
    e_unc = runner._finish(e_unc, st_unc, dict(EMPTY_ID))
    assert e_unc["status"]["process"] == "unclassified"
    assert e_unc["status"]["needs_review"] is True
    assert [a["code"] for a in e_unc["status"]["anomalies"]] == ["unclassified"]

    # 6. missing_required_fields on app_record_list (non-truncated)
    incomplete_card = "## 陕西省渭南市富平县\n\n参保险种：城乡居民基本医疗保险\n\n参保状态：暂停参保"
    e_miss, st_miss = runner._read(6, SimpleNamespace(file="miss.png"),
                                   dict(device="phone", form="card", watermark=False, card_cut={}),
                                   [("card1", False, make_fut(incomplete_card), b"", b"")])
    e_miss = runner._finish(e_miss, st_miss, dict(EMPTY_ID))
    assert e_miss["status"]["process"] == "ok"
    assert e_miss["status"]["needs_review"] is True
    assert [a["code"] for a in e_miss["status"]["anomalies"]] == ["missing_required_fields"]
    assert "参保单位名称" in e_miss["status"]["anomalies"][0]["message"]
    assert "参保时间" in e_miss["status"]["anomalies"][0]["message"]

    # 7. query_failed / fetch_failed / no_record -> NOT needs_review
    e_qf, st_qf = runner._read(7, SimpleNamespace(file="qf.png"),
                               dict(device="phone", form="short", watermark=False, card_cut={}),
                               [("page", False, make_fut("参保查询 示例市\n查询失败\n查询失败原因：未查询到"), b"", b"")])
    e_qf = runner._finish(e_qf, st_qf, dict(EMPTY_ID))
    assert e_qf["status"]["page"] == "query_failed"
    assert e_qf["status"]["needs_review"] is False
    assert e_qf["status"]["anomalies"] == []

    e_nr, st_nr = runner._read(8, SimpleNamespace(file="nr.png"),
                               dict(device="phone", form="short", watermark=False, card_cut={}),
                               [("page", False, make_fut("参保记录查询\n暂无数据"), b"", b"")])
    e_nr = runner._finish(e_nr, st_nr, dict(EMPTY_ID))
    assert e_nr["status"]["page"] == "no_record"
    assert e_nr["status"]["needs_review"] is False
    assert e_nr["status"]["anomalies"] == []

    e_ff, st_ff = runner._read(8, SimpleNamespace(file="ff.png"),
                               dict(device="pc", form="pc", pc_page="home", watermark=False, card_cut={}),
                               [("page", False, make_fut("获取信息失败\n点击重新获取"), b"", b"")])
    e_ff = runner._finish(e_ff, st_ff, dict(EMPTY_ID))
    assert e_ff["status"]["page"] == "fetch_failed"
    assert e_ff["status"]["needs_review"] is False
    assert e_ff["status"]["anomalies"] == []

    # 8. card_cut / section_cut with complete fields -> NOT needs_review (flag only)
    e_cut, st_cut = runner._read(9, SimpleNamespace(file="cut.png"),
                                 dict(device="phone", form="long", watermark=False,
                                      card_cut={"top": True, "bottom": False, "top_sent": False, "bottom_sent": False, "pieces": 1}),
                                 [("card1", False, make_fut(good_card), b"", b"")])
    e_cut = runner._finish(e_cut, st_cut, dict(EMPTY_ID))
    assert "card_cut" in e_cut["status"]["flags"]
    assert e_cut["status"]["needs_review"] is False
    assert e_cut["status"]["anomalies"] == []

    e_scut, st_scut = runner._read(9, SimpleNamespace(file="scut.png"),
                                   dict(device="pc", form="pc", pc_page="info", watermark=False, card_cut={}),
                                   [("section1_cut", True, make_fut("<table><tr><td>参保状态</td><td>正常参保</td></tr></table>"), b"", b"")])
    e_scut = runner._finish(e_scut, st_scut, dict(EMPTY_ID))
    assert "section_cut" in e_scut["status"]["flags"]
    assert e_scut["status"]["needs_review"] is False
    assert e_scut["status"]["anomalies"] == []

    # 8b. app_record_detail missing fields & app_record_list empty tables -> missing_required_fields
    e_det, st_det = runner._read(9, SimpleNamespace(file="det.png"),
                                 dict(device="phone", form="short", watermark=False, card_cut={}),
                                 [("page", False, make_fut("参保记录详情\n参保地：示例市\n单位名称：示例公司"), b"", b"")])
    e_det = runner._finish(e_det, st_det, dict(EMPTY_ID))
    assert e_det["status"]["needs_review"] is True
    assert [a["code"] for a in e_det["status"]["anomalies"]] == ["missing_required_fields"]
    assert "参保身份" in e_det["status"]["anomalies"][0]["message"]

    e_empty_list = {
        "source": {"page_type": "app_record_list"},
        "status": {"page": "ok", "message": "", "detail": "", "process": "ok", "flags": []},
        "tables": [],
        "raw": [],
    }
    pipeline.annotate_review(e_empty_list)
    assert e_empty_list["status"]["needs_review"] is True
    assert [a["code"] for a in e_empty_list["status"]["anomalies"]] == ["missing_required_fields"]

    # 9. parse_error -> needs_review
    monkeypatch.setattr(pipeline, "extract", lambda *a, **kw: (_ for _ in ()).throw(ValueError("boom")))
    e_err = runner._finish({"image_index": 10, "image": "err.png"}, st_cut, dict(EMPTY_ID))
    assert e_err["status"]["process"] == "error"
    assert e_err["status"]["needs_review"] is True
    assert [a["code"] for a in e_err["status"]["anomalies"]] == ["parse_error"]

    # 10. identity_conflict after _person voting -> needs_review & summary count
    p1 = page("张示例", "110***1234", "110101199001011234")
    p2 = page("张示例", "110***1234", "110101199001011234")
    p3 = page("李二", "110***9999", "110101199001019999")
    out = runner._person(PersonInput("p"), dict(EMPTY_ID), [], [e_skip, e_part, e_qf, p1, p2, p3])
    assert "identity_conflict" in p3["status"]["flags"]
    assert p3["status"]["needs_review"] is True
    assert [a["code"] for a in p3["status"]["anomalies"]] == ["identity_conflict"]
    assert "1/2" in e_part["status"]["anomalies"][0]["message"]  # preserved across _person
    assert p1["status"]["needs_review"] is False
    assert out["summary"]["needs_review"] == 3  # e_skip, e_part, p3

    # 11. value_unread -> needs_review; truncated edge row (_截断) does NOT trigger missing_required_fields
    e_trunc = {
        "source": {"page_type": "app_record_list"},
        "status": {"page": "ok", "message": "", "detail": "", "process": "ok", "flags": ["card_cut"]},
        "tables": [{"headers": HEADERS, "rows": [["" for _ in HEADERS]]}],
        "raw": [{"_截断": True}],
    }
    pipeline.annotate_review(e_trunc)
    assert e_trunc["status"]["needs_review"] is False
    assert e_trunc["status"]["anomalies"] == []

    e_unread = {
        "source": {"page_type": "app_home"},
        "status": {"page": "ok", "message": "", "detail": "", "process": "ok", "flags": ["value_unread"]},
        "tables": [],
        "raw": [],
    }
    pipeline.annotate_review(e_unread)
    assert e_unread["status"]["needs_review"] is True
    assert [a["code"] for a in e_unread["status"]["anomalies"]] == ["value_unread"]
