"""MinerU Markdown of one screenshot -> page type, status, raw records, standard table rows, identity.

    info = extract(md, prep, wm_identity)   # md: Markdown of all parts of one screenshot, joined
    vote_watermark([md, ...])               # identity read from the watermark-only images of one person

Field filtering follows schema/page_types.json: a standard column is kept only if that page type maps a field to it.
Values are normalized with medins.normalize (dates, amounts, ID numbers; 医保账户余额 kept as shown).
"""
from __future__ import annotations

import re
from collections import Counter

from . import _md_rules as rules
from .normalize import id_last4, load_mapping, norm_amount, norm_date, norm_id, norm_text

MAPPING = load_mapping()
HEADERS = MAPPING["canonical_headers"]["personal_info"]
DATE_COLS = {"参保时间"}
AMOUNT_COLS = {"缴费基数", "缴费总数", "个人缴纳", "单位缴纳"}
FAILED_PAGES = {"app_query_failed": "query_failed", "pc_home": "fetch_failed"}
NO_RECORD = re.compile(r"暂无(数据|记录|参保)|无参保记录|没有查询到")
REGION_WORD = re.compile(r"[一-龥]{2,12}?(?:市本级|自治区|新区|园区|开发区|省|市|区|县|旗)[.…]*")


UNIT = re.compile(r"\s*[（(]\s*(?:单位\s*[:：]\s*)?元\s*[)）]")
NOISE = re.compile(r"^(?:#+\s*)?(查看详情|已经到底啦|分享给好友|刷新.{0,2}|如有疑问.*)\s*$", re.M)
MONEY_FIRST = re.compile(r"^((?:-?\d[\d,]*(?:\.\d+)?)|[-—–]+|\*{2,})\s*(职工医保个人账户余额|医保账户余额|月缴费基数|缴费基数)\s*$", re.M)


def split_two_labels(text: str):
    """"缴费总数单位缴纳" -> ("缴费总数", "单位缴纳") when both halves are known labels."""
    for k in range(2, len(text) - 1):
        if text[:k] in rules.P_LABELS and text[k:] in rules.P_LABELS:
            return text[:k], text[k:]
    return None


def unmerge_label_cells(table: str) -> str:
    """MinerU merges two stacked label cells into one rowspan=2 cell ("缴费总数单位缴纳"); split it back so the
    second label sits in front of its value on the next row."""
    rows = [re.findall(r"<t[dh]([^>]*)>(.*?)</t[dh]>", tr, flags=re.S) for tr in re.findall(r"<tr>(.*?)</tr>", table, flags=re.S)]
    changed = False
    for i, row in enumerate(rows):
        for j, (attrs, text) in enumerate(row):
            m = re.search(r"rowspan=\"?(\d+)", attrs)
            two = split_two_labels(re.sub(r"\s", "", text)) if m and m.group(1) == "2" and i + 1 < len(rows) else None
            if two:
                row[j] = ("", two[0])
                rows[i + 1].insert(min(j, len(rows[i + 1])), ("", two[1]))
                changed = True
    if not changed:
        return table
    return "<table>" + "".join("<tr>" + "".join(f"<td>{t}</td>" for _, t in r) + "</tr>" for r in rows) + "</table>"


# OCR sometimes returns a traditional / Japanese form of a character (standard API: "人员类別"), so labels miss
VARIANTS = str.maketrans({"別": "别", "険": "险", "險": "险", "類": "类", "態": "态", "單": "单", "稱": "称"})


def clean_md(md: str) -> str:
    md = UNIT.sub("", md.replace("\\*", "*").translate(VARIANTS))
    md = md.replace("①", "").replace("ⓘ", "")
    md = re.sub(r"职工医保个人账户[ \t]+余额|月缴费[ \t]+基数", lambda match: re.sub(r"\s", "", match[0]), md)
    md = MONEY_FIRST.sub(r"\2 \1", md)  # "0.00职工医保个人账户余额" -> label first
    md = NOISE.sub("", md)
    return re.sub(r"<table>.*?</table>", lambda m: unmerge_label_cells(m.group(0)), md, flags=re.S)


def flat(md: str) -> str:
    return re.sub(r"\s+", "", re.sub(r"<[^>]+>", " ", md))


def detect_page(md: str, prep) -> str:
    t = flat(md)
    if prep.device == "pc":
        if prep.pc_page == "info":
            return "pc_insured_info"
        if prep.pc_page == "home" or "获取信息失败" in t:
            return "pc_home"
        if re.search(r"个人(基本|帐户|账户|参保)信息", t):
            return "pc_insured_info"
    is_qfail = "查询失败" in t and (
        "查询失败原因" in t or not any(k in t for k in ("参保记录详情", "医保钱包", "国家医保服务平台", "查看详情"))
    )
    if prep.form in ("long", "card"):
        if is_qfail and not is_record_card(md):
            return "app_query_failed"
        return "app_record_list"
    if is_qfail:
        return "app_query_failed"
    # home first: its menu also lists "参保记录查询"
    if "医保钱包" in t or "国家医保服务平台" in t:
        return "app_home"
    if "参保记录详情" in t:
        return "app_record_detail"
    if "参保记录查询" in t or "查看详情" in t:
        return "app_record_list"
    if "电子凭证" in t or "医保码" in t:
        return "app_medical_code"
    if "参保查询" in t or "参保信息" in t:
        return "app_insurance_query"
    return ""


RECORD_LABELS = {f["label"] for f in MAPPING["page_types"]["app_record_list"]["fields"] if not f["label"].startswith("<")}


def is_record_card(md: str) -> bool:
    """A card of 参保记录查询: shows 查看详情, a record label (单位名称 / 参保险种 ...), or an area as its title
    ("江苏省徐州市市本级": MinerU sometimes returns only the title). Eval: 26 of 26 whole-screen list pages have such a
    card; the white cards of the 医保码 page (barcode + 参保地, the menu) have none."""
    if "查看详情" in flat(md):
        return True
    return any(kind == "region" or (kind == "kv" and lab in RECORD_LABELS)
               for kind, lab, _ in rules.pairs(rules.tokens(clean_md(md)), rules.P_LABELS))


def lines(md: str) -> list[str]:
    out = []
    for line in re.sub(r"<[^>]+>", "\n", md.replace("\\*", "*")).splitlines():
        line = line.strip().lstrip("#").strip()
        if line and not line.startswith("<!--"):
            out.append(line)
    return out


TRUNCATED_REGION = re.compile(r"^[一-龥]{2,10}(?:\.+|…+)$")  # "苏州.." / "苏州工业…" / "苏州工业." (picker text cut off)


def pc_picker(md: str) -> str:
    header = re.split(r"<table\b|医保账户余额|缴费基数", md, maxsplit=1, flags=re.I)[0]
    candidates = set()
    for line in lines(header):
        value = re.sub(r"^(?:个人[账帐]户信息|参保地)[:：]?", "", flat(line)).strip("◎▼▽∨⌄ ")
        if REGION_WORD.fullmatch(value) or TRUNCATED_REGION.fullmatch(value):
            candidates.add(value)
    return candidates.pop() if len(candidates) == 1 else ""


def region_after_title(md: str, title: str, look: int = 1) -> str:
    """Area picker next to a title ("参保查询 ◎太仓市"): a region word on the title line or the next `look` lines.
    A truncated picker text is returned as shown."""
    ls = lines(md)
    for k, line in enumerate(ls):
        if title in line:
            for cand in (line.split(title, 1)[1], *ls[k + 1:k + 1 + look]):
                cand = cand.strip()
                if TRUNCATED_REGION.match(cand):  # before REGION_WORD: "苏州市市.." must not become "苏州市"
                    return cand
                m = REGION_WORD.search(cand)
                if m and len(cand) <= 14:
                    return m.group(0)
            return ""
    return ""


def failure_detail(md: str) -> str:
    ls = lines(md)
    for k, line in enumerate(ls):
        if "查询失败原因" in line:
            rest = line.split("查询失败原因", 1)[1].strip(" :：")
            tail = [rest] if rest else []
            tail += [l for l in ls[k + 1:] if not re.fullmatch(r"[\d\s:：.]+", l)]  # drop stray status-bar digits
            return norm_text(re.sub(r"\s+\d{3,5}$", "", "".join(tail)))  # leftover watermark digits ("…相关信息 2319")
    return ""


def raw_records(md: str, page_type: str) -> list[dict]:
    """Page labels -> OCR text, as read; a new record starts at a card title or when a label repeats."""
    recs, cur = [], None
    for kind, lab, val in rules.pairs(rules.tokens(md), rules.P_LABELS):
        if kind == "region":
            cur = {"<卡片标题>": val}; recs.append(cur); continue
        if kind != "kv":
            continue
        if cur is None or (lab in cur and page_type == "app_record_list"):
            cur = {}; recs.append(cur)
        key = lab
        while key in cur:  # same label twice on a single-record page: keep both
            key += "'"
        cur[key] = (val or "").strip()
    return [r for r in recs if r]


def allowed_columns(page_type: str) -> set[str]:
    cols = set()
    for f in MAPPING["page_types"].get(page_type, {}).get("fields", []):
        cols |= {t.split(".", 1)[1] for t in f["to"] if t.startswith("personal_info.")}
    return cols


def normalize_row(row: dict) -> dict:
    out = {}
    for col, v in row.items():
        v = (v or "").strip()
        if col in DATE_COLS:
            m = re.search(r"\d{4}[-./年]\d{1,2}(?:[-./月]\d{1,2}日?)?|\d{8}", v)
            v = norm_date(m.group(0)) if m else v
        elif col in AMOUNT_COLS:
            v = norm_amount(v)
        elif col == "身份证号":
            v = norm_id(v)
        elif col != "医保账户余额":  # balance is kept exactly as shown
            v = norm_text(v, col)
        out[col] = v
    return out


HOME_VALUE = re.compile(r"\*{2,}|-?\d[\d,]*(?:\.\d+)?|[—–-]+")
HOME_STOP = re.compile(r"扫一扫|大字版|关爱|医保钱包\s*医保|##")
HOME_ID_PAT = r"\d{3,6}[*＊]{4,}\d{3,4}[0-9Xx]?|\d{17}[0-9Xx]|\d{15}"
HOME_ID_LINE = re.compile(rf"([\u4e00-\u9fff*＊]{{2,8}})[ \t]+({HOME_ID_PAT})(?!\d)")
HOME_ID_ONLY = re.compile(rf"(?<!\d)({HOME_ID_PAT})(?!\d)")
HOME_ID_BAD_NAMES = {"医保码", "电子凭证", "医保电子", "证件号码", "身份证号", "个人信息", "医疗保障", "国家医保", "参保信息", "姓名"}


def home_identity(md: str) -> dict:
    """Extract name and/or ID from the blue 医保码 card on App home pages (e.g. '彭**非 320********201X')."""
    text = clean_md(md).replace("\\*", "*")
    for m in HOME_ID_LINE.finditer(text):
        name, raw_id = m.group(1), m.group(2)
        if not any("\u4e00" <= c <= "\u9fff" for c in name) or name in HOME_ID_BAD_NAMES:
            continue
        return {"name": name, "id": raw_id, "id_last4": id_last4(raw_id)}
    m = HOME_ID_ONLY.search(text)
    if m:
        raw_id = m.group(1)
        return {"name": "", "id": raw_id, "id_last4": id_last4(raw_id)}
    return {}


def home_balance(md: str, dashes: dict | None) -> tuple[str, str, bool] | None:
    """App home card: (wallet value, balance value, unread) or None when the two labels are not there.

    The card is two rows, 医保钱包额度 above 职工医保个人账户余额, values at the right. MinerU moves the values
    around the labels (wallet label, balance label, 0.00 / wallet label, 0.00, balance label) but keeps them in row
    order, so the 1st value is the wallet's and the 2nd the balance's. A row whose value is a bare dash comes out
    with no value at all; `dashes` (medins.home_card.dash_rows, from the pixels) says which row shows one."""
    if dashes and dashes.get("eye") == "closed":
        return "****", "****", False
    text = re.sub(r"<[^>]+>", " ", md.replace("\\*", "*"))
    i = text.find("医保钱包额度")
    j = text.find("职工医保个人账户余额", i + 1) if i >= 0 else -1
    if i < 0 or j < 0:
        if dashes and dashes.get("eye") == "open":
            return "", "", True
        return None
    stop = HOME_STOP.search(text, j)
    seg = text[i:stop.start() if stop else j + 120]
    seg = re.sub(r"医保钱包额度|职工医保个人账户余额|[（(]\s*元\s*[)）]", " ", seg)
    vals = HOME_VALUE.findall(seg)
    if dashes and dashes.get("eye") == "open":
        vals = ["" if "*" in value else value for value in vals]
    up, low = bool(dashes and dashes.get("upper")), bool(dashes and dashes.get("lower"))
    if len(vals) >= 2:
        return vals[0], vals[1], not vals[1]
    if len(vals) == 1:
        if low and not up:
            return vals[0], "—", False
        if up and not low:
            return "—", vals[0], False
        return vals[0], "", True  # one value, cannot tell whose: keep the balance empty, flag it
    return ("—" if up else ""), ("—" if low else ""), not low


def extract(md: str, prep, wm: dict | None = None) -> dict:
    page_type = detect_page(md, prep)  # on the original text: "查看详情" marks a list page, clean_md drops it
    md = clean_md(md)
    t = flat(md)
    status = {"page": "ok", "message": "", "detail": "", "flags": []}
    identity = {"name": "", "id_last4": "", "id": ""}
    raw = raw_records(md, page_type)
    rows: list[dict] = []

    if page_type == "app_query_failed":
        status.update(page="query_failed", message="查询失败", detail=failure_detail(md))
        raw = [{"<地区选择器>": region_after_title(md, "参保查询"), "查询失败": "查询失败", "查询失败原因": status["detail"]}]
    elif page_type == "pc_home":
        if "获取信息失败" in t:
            status.update(page="fetch_failed", message="获取信息失败")
        texts = [re.sub(r"^[QＱ@◎⊙]\s*(?=[一-龥])", "", l) for l in lines(md)]  # refresh icon read as "Q"
        raw = [{l: l for l in texts if re.search(r"获取信息失败|重新获取", l)}]
    else:
        has_wm = getattr(prep, "watermark", None)
        page_wm = wm if (has_wm is not False) else None
        converted = rules.convert(md, page_wm, has_watermark=has_wm)
        conv = converted["personal_info"]
        status["flags"].extend(converted.get("flags", []))
        for r in conv:  # identity shown on the page body (PC info table, 医保码 card)
            identity["name"] = identity["name"] or r.get("参保人员姓名", "")
            if r.get("身份证号"):
                identity["id"] = identity["id"] or re.sub(r"\s", "", r["身份证号"])
                identity["id_last4"] = identity["id_last4"] or id_last4(r["身份证号"])
                if re.fullmatch(r"\d{15}|\d{17}[\dXx]", re.sub(r"\s", "", r["身份证号"])):
                    status["flags"].append("id_unmasked")
        keep = allowed_columns(page_type)
        extra = {}
        if page_type == "pc_insured_info" and getattr(prep, "pc_region", "") and conv and not conv[0].get("参保地"):
            extra["参保地"] = prep.pc_region
            raw = [{"<地区选择器>": prep.pc_region, **(raw[0] if raw else {})}, *raw[1:]]
        if page_type == "app_insurance_query":
            extra["参保地"] = region_after_title(md, "参保查询")
            title = next((l for l in lines(md) if re.search(r"医疗保险$|医保$", l) and len(l) <= 20), "")
            extra["参保险种"] = title
            # the two value cells above 职工医保个人账户余额 / 月缴费基数: a bare dash never comes out of MinerU
            vd = getattr(prep, "value_dashes", None) or {}
            dash = {"医保账户余额": vd.get("left", ""), "缴费基数": vd.get("right", "")}
            dash.update(getattr(prep, "amount_retry", None) or {})
            if raw:
                raw[0] = {"<地区选择器>": extra["参保地"], "<卡片标题>": title, **raw[0]}
                for col, label in (("医保账户余额", "职工医保个人账户余额"), ("缴费基数", "月缴费基数")):
                    if dash[col] and not raw[0].get(label):
                        raw[0][label] = dash[col]
            conv = [{**r, **{c: v for c, v in dash.items() if v and not r.get(c)}} for r in (conv or [{}])]
        elif page_type == "app_home":
            if not identity["name"] or not identity["id_last4"]:
                for src in (home_identity(md), getattr(prep, "home_id_retry", None) or {}):
                    identity["name"] = identity["name"] or src.get("name", "")
                    identity["id"] = identity["id"] or src.get("id", "")
                    identity["id_last4"] = identity["id_last4"] or src.get("id_last4", "")
            if (identity["id"] and re.fullmatch(r"\d{15}|\d{17}[\dXx]", identity["id"])
                    and "id_unmasked" not in status["flags"]):
                status["flags"].append("id_unmasked")
            extra["参保地"] = region_after_title(md, "电子凭证", look=3)
            if raw or extra["参保地"]:
                raw = [{"<地区选择器>": extra["参保地"], **(raw[0] if raw else {})}]
            home = home_balance(md, getattr(prep, "dash_rows", None))
            if home is not None:  # replaces the generic label/value pairing for the two card rows
                wallet, balance, unread = home
                retry = getattr(prep, "amount_retry", None) or {}
                wallet = wallet or retry.get("医保钱包额度", "")
                balance = balance or retry.get("医保账户余额", "")
                if (getattr(prep, "dash_rows", None) or {}).get("eye") == "open":
                    unread = not wallet or not balance
                conv = [{**r, "医保账户余额": ""} for r in conv] or [{}]
                extra["医保账户余额"] = balance
                raw = [{**(raw[0] if raw else {}), "医保钱包额度": wallet, "职工医保个人账户余额": balance}]
                if unread:
                    status["flags"].append("value_unread")
        for r in conv or ([{}] if extra else []):
            row = {c: "" for c in HEADERS}
            row.update({k: v for k, v in r.items() if k in keep})
            for k, v in extra.items():
                if v and not row.get(k):
                    row[k] = v
            row = normalize_row(row)
            if any(row.values()):
                rows.append(row)
        substantive = any(v for r in rows for k, v in r.items() if k not in ("参保地", "参保险种"))
        pay_no_record = bool(re.search(r"缴费(?:记录|明细|信息)[^，。；\n]{0,6}(?:暂无|无)", t))
        if NO_RECORD.search(t) and not substantive and not (pay_no_record and any(r.get("参保地") and r.get("参保险种") for r in rows)):
            rows = []
            status["page"] = "no_record"
        if not page_type and not rows:
            status["page"] = "not_data_page"
        if any("*" in r.get("医保账户余额", "") for r in rows):
            status["flags"].append("value_masked")
        cut = getattr(prep, "card_cut", None) or {}
        if page_type == "app_record_list" and (cut.get("top") or cut.get("bottom")):
            status["flags"].append("card_cut")
            # mark the record only when OCR gave one record per card piece, so the first / last record is that piece
            if raw and len(raw) == cut.get("pieces"):
                if cut.get("top_sent"):
                    raw[0]["_截断"] = True
                if cut.get("bottom_sent"):
                    raw[-1]["_截断"] = True
    tables = []
    if rows:
        tables.append({"name": "personal_info",
                       "title": MAPPING["page_types"].get(page_type, {}).get("title", ""),
                       "headers": HEADERS, "rows": [[r[c] for c in HEADERS] for r in rows]})
    return {"page_type": page_type, "status": status, "identity": identity, "tables": tables, "raw": raw}


PHONE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
LAST4 = re.compile(r"(?<![\d*])(\d{3}[\dXx])(?![\dXx])")
HANZI = re.compile(r"[一-龥]{2,4}")
WM_NOISE = frozenset({
    "医保服务", "医疗保障", "国家医保", "参保查询", "参保记录", "参保信息", "电子凭证", "医保钱包",
    "查询失败", "正常参保", "暂停参保", "个人账户", "职工医保", "城乡居民", "单位名称", "参保险种",
    "参保状态", "参保时间", "查看详情", "服务平台", "基本信息", "账户余额", "缴费基数", "缴费记录",
})


def vote_watermark(mds: list[str]) -> dict:
    """Identity from watermark-only OCR ("张三丰 1234 13800000000" tiled many times): most frequent name / last-4 /
    phone across all copies on all of a person's sampled images. A value needs >= 2 votes."""
    names, last4, phones = Counter(), Counter(), Counter()
    for md in mds:
        text = " ".join(lines(md))
        phones.update(PHONE.findall(text))
        no_phone = PHONE.sub(" ", text)
        last4.update(x.upper() for x in LAST4.findall(no_phone))
        names.update(w for w in HANZI.findall(no_phone) if w not in WM_NOISE)
    top = lambda c: c.most_common(1)[0][0] if c and c.most_common(1)[0][1] >= 2 else ""
    return {"name": top(names), "phone": top(phones), "id_last4": top(last4)}

