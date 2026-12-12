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
