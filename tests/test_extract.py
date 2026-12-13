"""Parser regressions on MinerU output shapes seen in real screenshots (values here are made up)."""
from types import SimpleNamespace

from medins.extract import extract

PHONE = SimpleNamespace(device="phone", form="short", pc_page="")
PC_INFO = SimpleNamespace(device="pc", form="pc", pc_page="info")
PC_HOME = SimpleNamespace(device="pc", form="pc", pc_page="home")


def row(info):
    t = info["tables"][0]
    return [{h: v for h, v in zip(t["headers"], r) if v} for r in t["rows"]]


def test_pc_unit_suffix_and_merged_label_cell():
    md = ('<table><tr><td rowspan=1 colspan=1>医保账户余额 (单位：元)</td><td>0.00</td><td>缴费基数 (单位：元)</td><td>0.00</td></tr>'
          '<tr><td rowspan=2 colspan=1>缴费总数 (单位：元)单位缴纳 (单位：元)</td><td>480.00</td><td>个人缴纳 (单位：元)</td><td>60.00</td></tr>'
          '<tr><td>0.00</td><td>参保时间</td><td>20091201</td></tr></table>')
    r = row(extract(md, PC_INFO))[0]
    assert r == {"医保账户余额": "0.00", "缴费基数": "0.00", "缴费总数": "480.00", "个人缴纳": "60.00", "单位缴纳": "0.00",
                 "参保时间": "2009-12-01"}


def test_list_label_column_then_value_column_with_stray_line_and_dropped_label():
    md = ("# 参保记录查询\n\n## I示例省示例市本级\n\n单位名称\n\n参保险种\n\n参保状态\n\n本次参保日期\n\n查看详情\n\n示例大学\n\n"
          "城乡居民基本医疗保险\n\n暂停参保\n\n2019-10-23\n\n## I示例省示例市本级\n\n参保险种\n\n参保状态\n\n本次参保日期\n\n"
          "示例大学\n\n城乡居民基本医疗保险\n\n正常参保\n\n2021-10-27\n")
    rows = row(extract(md, PHONE))
    assert rows[0] == {"参保地": "示例省示例市本级", "参保单位名称": "示例大学", "参保险种": "城乡居民基本医疗保险",
                       "参保状态": "暂停参保", "参保时间": "2019-10-23"}
    assert rows[1]["参保单位名称"] == "示例大学" and rows[1]["参保状态"] == "正常参保" and rows[1]["参保时间"] == "2021-10-27"


def test_insurance_query_aliases_and_value_before_label():
    md = ("## 参保查询\n\n# 城乡居民基本医疗保险\n\n0.00职工医保个人账户余额(元)\n\n## I参保信息\n\n参保单位 示例大学  \n"
          "参保时间 20211027  \n参保状态 正常参保  \n缴费总数 320.00元  \n个人缴费 270.00000000元\n")
    info = extract(md, PHONE)
    assert info["page_type"] == "app_insurance_query"
    r = row(info)[0]
    assert r["个人缴纳"] == "270.00" and r["缴费总数"] == "320.00" and r["医保账户余额"] == "0.00"
    assert r["参保时间"] == "2021-10-27" and r["参保险种"] == "城乡居民基本医疗保险"


def test_home_page_is_not_a_list_page():
    md = ("CHS·国家医保服务平台\n\n医保码 （医保电子凭证）\n\n示例区\n\n医保钱包额度 (元)\n\n职工医保个人账户余额 (元)\n\n"
          "****\n\n参保记录查询\n\n首页\n")
    info = extract(md, PHONE)
    assert info["page_type"] == "app_home"
    assert row(info)[0] == {"参保地": "示例区"}


def test_query_failed_detail_drops_watermark_digits():
    md = "<!-- image-->  \n查询失败\n\n## 查询失败原因\n\n请求获取示例医保数据返回失败：未查询到相关信息 2319\n"
    info = extract(md, PHONE)
    assert info["status"]["page"] == "query_failed"
    assert info["status"]["detail"] == "请求获取示例医保数据返回失败: 未查询到相关信息"
    assert info["tables"] == []


def test_pc_home_refresh_icon_not_in_button_text():
    info = extract("## 获取信息失败\n## Q点击重新获取\n", PC_HOME)
    assert info["status"]["page"] == "fetch_failed"
    assert info["raw"] == [{"获取信息失败": "获取信息失败", "点击重新获取": "点击重新获取"}]


def test_short_list_page_detected_by_view_details():
    md = "## I示例省示例市\n\n单位名称 示例社区\n\n参保险种 城乡居民基本医疗保险\n\n## 查看详情\n"
    assert extract(md, PHONE)["page_type"] == "app_record_list"


def test_truncated_region_ellipsis_written_one_way():
    from medins.extract import normalize_row
    for read in ("示例..", "示例。。", "示例⋯", "示例…"):
        assert normalize_row({"参保地": read})["参保地"] == "示例…"
    assert normalize_row({"参保单位名称": "示例.."})["参保单位名称"] == "示例.."  # only the region column


def _home(md, dashes):
    prep = SimpleNamespace(device="phone", form="short", pc_page="", card_cut={}, dash_rows=dashes)
    info = extract(md, prep)
    row = dict(zip(info["tables"][0]["headers"], info["tables"][0]["rows"][0]))
    return row["医保账户余额"], info["status"]["flags"]


HOME_HEAD = "国家医疗保障局监制\n\n医保码（医保电子凭证）\n\n示例市\n\n张\\*例 110\\*\\*\\*\\*1234\n\n"


def test_home_balance_dash_from_pixels_wallet_value_not_shifted():
    # MinerU: both labels, then the wallet's 0.00; the balance dash is not output at all
    md = HOME_HEAD + "医保钱包额度 (元)\n\n职工医保个人账户余额 (元)\n\n0.00\n\n<!-- image-->\n\n扫一扫\n"
    assert _home(md, {"upper": False, "lower": True}) == ("—", [])
    md = HOME_HEAD + "医保钱包额度 (元)\n\n0.00\n\n职工医保个人账户余额 (元)\n\n<!-- image-->\n\n扫一扫\n"
    assert _home(md, {"upper": False, "lower": True}) == ("—", [])


def test_home_balance_second_value_and_unread():
    md = HOME_HEAD + "医保钱包额度 (元)\n\n\\*\\*\\*\\*\n\n职工医保个人账户余额 (元)\n\n\\*\\*\\*\\*\n\n扫一扫\n"
    assert _home(md, {"upper": False, "lower": False})[0] == "****"
    md = HOME_HEAD + "医保钱包额度 (元)\n\n职工医保个人账户余额 (元)\n\n12.50\n\n扫一扫\n"
    assert _home(md, {"upper": True, "lower": False}) == ("12.50", [])  # the wallet shows the dash
    assert _home(md, {"upper": False, "lower": False}) == ("", ["value_unread"])  # one value, owner unknown


QUERY_MD = ("## 参保查询\n\n<!-- image-->\n\n# 城乡居民基本医疗保险\n\n职工医保个人账户余额(元)\n\n月缴费基数(元)\n\n"
            "## I参保信息\n\n参保身份 大学生  \n参保单位 示例大学  \n参保时间 2025-09-01  \n参保状态 正常参保  \n"
            "缴费总数 1010.00000000元  \n个人缴费 270.00000000元\n\n## 分享给好友")


def row_of(info):
    t = info["tables"][0]
    return dict(zip(t["headers"], t["rows"][0]))


def test_insurance_query_dashes_from_pixels_and_area_from_title_bar():
    prep = SimpleNamespace(device="phone", form="short", pc_page="", card_cut={}, value_dashes={"left": "—", "right": "--"})
    info = extract("## 参保查询\n\n## 示例区\n\n" + QUERY_MD, prep)  # title bar OCR'd alone, put first
    r = row_of(info)
    assert info["page_type"] == "app_insurance_query"
    assert (r["参保地"], r["医保账户余额"], r["缴费基数"], r["缴费总数"]) == ("示例区", "—", "--", "1010.00")
    assert info["raw"][0]["职工医保个人账户余额"] == "—" and info["raw"][0]["月缴费基数"] == "--"


def test_insurance_query_without_dashes_leaves_cells_empty():
    prep = SimpleNamespace(device="phone", form="short", pc_page="", card_cut={}, value_dashes={"left": "", "right": ""})
    r = row_of(extract(QUERY_MD, prep))
    assert r["医保账户余额"] == "" and r["缴费基数"] == "" and r["参保地"] == ""


def test_truncated_area_kept_whole():
    from medins.extract import region_after_title
    assert region_after_title("## 参保查询苏州市市..", "参保查询") == "苏州市市.."
    assert region_after_title("## 参保查询示例工业.", "参保查询") == "示例工业."


def test_record_card_vs_other_white_cards():
    from medins.extract import is_record_card
    assert is_record_card("## I江苏省示例市市本级")  # MinerU kept only the card title
    assert is_record_card("<table><tr><td>参保险种</td><td>城乡居民基本医疗保险</td></tr></table>")
    assert is_record_card("查看详情")
    assert not is_record_card("# □ □正 CS中国医疗保障\n\n每隔1分钟自动刷新(9s)\n\n参保地\n\n示例工业园区")  # 医保码 barcode card
    assert not is_record_card("<!-- image-->\n\n修改密码\n\n<!-- image-->\n\n授权管理")  # 医保码 menu card


def test_card_title_bar_read_as_dash():
    md = ("# 参保记录查询\n\n## -示例省示例市本级\n\n<table><tr><td>单位名称</td><td>示例大学</td></tr>"
          "<tr><td>参保险种</td><td>城乡居民基本医疗保险</td></tr><tr><td>参保状态</td><td>暂停参保</td></tr>"
          "<tr><td>本次参保日期</td><td>2015-11-01</td></tr></table>\n")
    assert row(extract(md, PHONE))[0]["参保地"] == "示例省示例市本级"


def test_strip_watermark_keeps_real_company_digits():
    from medins._md_rules import strip_watermark
    from medins.pipeline import annotate_review
    empty = {"name": "", "phone": "", "id_last4": ""}
    f_empty = set()
    assert strip_watermark("参保单位名称", "360科技有限公司", empty, f_empty) == "360科技有限公司"
    assert not f_empty

    wm = {"name": "张示例", "phone": "13812345678", "id_last4": "2319"}
    # Company with digits on a watermarked image: digits not matching >=3 watermark digits stay intact, but flagged suspicious
    f1 = set()
    assert strip_watermark("参保单位名称", "360科技有限公司", wm, f1) == "360科技有限公司"
    assert "watermark_digits_stripped" in f1
    f2 = set()
    assert strip_watermark("参保单位名称", "示例科技有限公司 3", wm, f2) == "示例科技有限公司 3"
    assert "watermark_digits_stripped" in f2
    # Clean company without digits on watermarked image: not flagged
    f3 = set()
    assert strip_watermark("参保单位名称", "示例科技有限公司", wm, f3) == "示例科技有限公司"
    assert not f3
    # Trailing watermark tail matched (>=3 digits): stripped AND flagged
    f4 = set()
    assert strip_watermark("参保单位名称", "示例科技有限公司 2319", wm, f4) == "示例科技有限公司"
    assert "watermark_digits_stripped" in f4

    md = ("# 参保记录查询\n\n## 江苏省示例市\n\n单位名称 示例科技有限公司 3\n\n"
          "参保险种 职工基本医疗保险\n\n参保状态 正常参保\n\n本次参保日期 2024-01-01\n")
    info = extract(md, PHONE, wm)
    assert info["tables"][0]["rows"][0][9] == "示例科技有限公司 3"
    assert "watermark_digits_stripped" in info["status"]["flags"]
    entry = {"source": {"page_type": info["page_type"]}, "status": {**info["status"], "process": "ok"},
             "tables": info["tables"], "raw": info["raw"]}
    annotate_review(entry)
    assert entry["status"]["needs_review"] is True
    assert any(a["code"] == "watermark_digits_stripped" for a in entry["status"]["anomalies"])

    # P0-3: watermark name inside a real company name is NOT deleted; standalone watermark name IS deleted
    wm_pingan = {"name": "平安", "phone": "13812345678", "id_last4": "2319"}
    assert strip_watermark("参保单位名称", "平安科技有限公司", wm_pingan) == "平安科技有限公司"
    assert strip_watermark("参保单位名称", "示例科技有限公司 平安", wm_pingan) == "示例科技有限公司"

    # P1: screenshot without watermark (watermark=False) must not trigger watermark stripping or review
    no_wm_prep = SimpleNamespace(device="phone", form="short", pc_page="", watermark=False)
    info_no_wm = extract(md, no_wm_prep, wm)
    assert "watermark_digits_stripped" not in info_no_wm["status"]["flags"]

    # P1-1: screenshot with watermark=True still flags company digits even if watermark OCR missed digits
    wm_name_only = {"name": "张示例", "phone": "", "id_last4": ""}
    wm_prep = SimpleNamespace(device="phone", form="short", pc_page="", watermark=True)
    info_wm_only = extract(md, wm_prep, wm_name_only)
    assert "watermark_digits_stripped" in info_wm_only["status"]["flags"]


def test_home_balance_ignores_html_attributes():
    md = HOME_HEAD + '医保钱包额度 10.00\n职工医保个人账户余额\n<table><tr><td colspan="2">20.00</td></tr></table>\n'
    assert _home(md, {"upper": False, "lower": False}) == ("20.00", [])


def test_insurance_query_empty_conv_keeps_pixel_dashes():
    md = "## 参保查询\n\n示例区\n\n职工基本医疗保险\n\n职工医保个人账户余额(元)\n\n月缴费基数(元)\n"
    prep = SimpleNamespace(device="phone", form="short", pc_page="", card_cut={}, value_dashes={"left": "—", "right": "--"})
    r = row_of(extract(md, prep))
    assert (r["参保地"], r["医保账户余额"], r["缴费基数"]) == ("示例区", "—", "--")


def test_no_record_with_region_picker_is_not_fake_row():
    md = "## 参保查询 太仓市\n\n暂无数据\n"
    info = extract(md, PHONE)
    assert info["status"]["page"] == "no_record"
    assert info["tables"] == []


def test_local_payment_no_record_keeps_insured_row():
    md = "## 参保信息\n\n参保地 南京市\n\n参保险种 职工基本医疗保险\n\n缴费记录 暂无数据\n"
    info = extract(md, PHONE)
    assert info["status"]["page"] == "ok"
    assert row_of(info)["参保地"] == "南京市" and row_of(info)["参保险种"] == "职工基本医疗保险"


def test_detail_page_with_query_failed_footer_stays_detail():
    md = ("## 参保记录详情\n\n参保地 苏州市\n\n单位名称 甲公司\n\n险种类型 职工基本医疗保险\n\n"
          "参保状态 正常参保\n\n本次参保日期 2024-01-01\n\n如遇查询失败请稍后重试\n")
    info = extract(md, PHONE)
    assert info["page_type"] == "app_record_detail"
    assert info["status"]["page"] == "ok"
    assert row_of(info)["参保单位名称"] == "甲公司"


def test_watermark_vote_ignores_business_noise():
    from medins.extract import vote_watermark
    assert vote_watermark(["医保服务 医保服务 参保查询 参保查询"])["name"] == ""


def test_long_or_card_pure_query_failed_keeps_failure():
    md = "查询失败\n\n查询失败原因：未查询到参保信息\n"
    for form in ("long", "card"):
        prep = SimpleNamespace(device="phone", form=form, pc_page="", card_cut={})
        info = extract(md, prep)
        assert info["page_type"] == "app_query_failed"
        assert info["status"]["page"] == "query_failed"
        assert "未查询到参保信息" in info["status"]["detail"]


def test_home_identity_extract_and_retry_fallback():
    from medins.extract import home_identity
    assert home_identity("国家医疗保障局监制\n\n彭\\*\\*非 320\\*\\*\\*\\*\\*\\*\\*\\*201X\n\n## 苏州...") == {
        "name": "彭**非", "id": "320********201X", "id_last4": "201X"
    }
    assert home_identity("王\\* 320\\*\\*\\*\\*\\*\\*\\*\\*0492")["name"] == "王*"
    assert home_identity("张三丰 11010119900101123X") == {"name": "张三丰", "id": "11010119900101123X", "id_last4": "123X"}
    # Never treat cross-line label like "医保码\n320********201X" as a person's name, still extract id_last4
    assert home_identity("医保码\n320********201X") == {"name": "", "id": "320********201X", "id_last4": "201X"}
    assert home_identity("证件号码 320********201X") == {"name": "", "id": "320********201X", "id_last4": "201X"}
    md = "国家医保服务平台\n\n医保电子凭证\n\n栖霞区\n\n医保钱包额度\n\n0.00\n\n职工医保个人账户余额\n\n0.00"
    prep = SimpleNamespace(device="phone", form="short", pc_page="", card_cut={},
                           home_id_retry={"name": "张三丰", "id": "11010119900101123X", "id_last4": "123X"})
    info = extract(md, prep)
    assert info["page_type"] == "app_home"
    assert info["identity"]["name"] == "张三丰" and info["identity"]["id_last4"] == "123X"
    assert "id_unmasked" in info["status"]["flags"]
