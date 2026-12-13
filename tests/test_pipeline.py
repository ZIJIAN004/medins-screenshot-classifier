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


def test_single_image_skips_process_pool(monkeypatch):
    def fail_pool(*args, **kwargs):
        raise AssertionError("ProcessPoolExecutor should not be created for 1 image")

    runner = Runner(prep_workers=4, api_workers=2, std_model=None)
    monkeypatch.setattr(pipeline.cf, "ProcessPoolExecutor", fail_pool)
    monkeypatch.setattr(pipeline, "prepare_one", lambda data: dict(
        device="skip", form="skip", watermark=False, parts=[]))
    res = runner.run([PersonInput("p", images=[pipeline.ImageInput("a.png", b"x")])])
    assert res["persons"][0]["per_image"][0]["status"]["process"] == "skipped"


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
