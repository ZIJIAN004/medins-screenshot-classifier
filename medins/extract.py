"""MinerU Markdown of one screenshot -> page type, status, raw records, standard table rows, identity.

    info = extract(md, prep, wm_identity)   # md: Markdown of all parts of one screenshot, joined
    vote_watermark([md, ...])               # identity read from the watermark-only images of one person
    vote_identity(...) / fill_masked(...)   # one identity per person, voted over all sources; masked values follow it

Field filtering follows schema/page_types.json: a standard column is kept only if that page type maps a field to it.
Values are normalized with medins.normalize (dates, amounts, ID numbers; 医保账户余额 kept as shown).
"""
from __future__ import annotations

import re
from collections import Counter

from . import _md_rules as rules
from .normalize import id_last4, load_mapping, norm_amount, norm_date, norm_id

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


def clean_md(md: str) -> str:
    md = UNIT.sub("", md.replace("\\*", "*"))
    md = md.replace("①", "").replace("ⓘ", "")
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
    if "查询失败" in t:
        return "app_query_failed"
    if prep.form in ("long", "card"):
        return "app_record_list"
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


def lines(md: str) -> list[str]:
    out = []
    for line in re.sub(r"<[^>]+>", "\n", md.replace("\\*", "*")).splitlines():
        line = line.strip().lstrip("#").strip()
        if line and not line.startswith("<!--"):
            out.append(line)
    return out


TRUNCATED_REGION = re.compile(r"^[一-龥]{2,10}(?:\.{2,}|…+)$")  # "苏州.." / "苏州工业…" (picker text cut off)


def region_after_title(md: str, title: str, look: int = 1) -> str:
    """Area picker next to a title ("参保查询 ◎太仓市"): a region word on the title line or the next `look` lines.
    A truncated picker text is returned as shown."""
    ls = lines(md)
    for k, line in enumerate(ls):
        if title in line:
            for cand in (line.split(title, 1)[1], *ls[k + 1:k + 1 + look]):
                cand = cand.strip()
                m = REGION_WORD.search(cand)
                if m and len(cand) <= 14:
                    return m.group(0)
                if TRUNCATED_REGION.match(cand):
                    return cand
            return ""
    return ""


def failure_detail(md: str) -> str:
    ls = lines(md)
    for k, line in enumerate(ls):
        if "查询失败原因" in line:
            rest = line.split("查询失败原因", 1)[1].strip(" :：")
            tail = [rest] if rest else []
            tail += [l for l in ls[k + 1:] if not re.fullmatch(r"[\d\s:：.]+", l)]  # drop stray status-bar digits
            return re.sub(r"\s+\d{3,5}$", "", "".join(tail))  # leftover watermark digits ("…相关信息 2319")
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
        out[col] = v
    return out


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
        conv = rules.convert(md, wm)["personal_info"]
        for r in conv:  # identity shown on the page body (PC info table, 医保码 card)
            identity["name"] = identity["name"] or r.get("参保人员姓名", "")
            if r.get("身份证号"):
                identity["id"] = identity["id"] or re.sub(r"\s", "", r["身份证号"])
                identity["id_last4"] = identity["id_last4"] or id_last4(r["身份证号"])
                if re.fullmatch(r"\d{15}|\d{17}[\dXx]", re.sub(r"\s", "", r["身份证号"])):
                    status["flags"].append("id_unmasked")
        keep = allowed_columns(page_type)
        extra = {}
        if page_type == "app_insurance_query":
            extra["参保地"] = region_after_title(md, "参保查询")
            title = next((l for l in lines(md) if re.search(r"医疗保险$|医保$", l) and len(l) <= 20), "")
            extra["参保险种"] = title
            if raw:
                raw[0] = {"<地区选择器>": extra["参保地"], "<卡片标题>": title, **raw[0]}
        elif page_type == "app_home":
            extra["参保地"] = region_after_title(md, "电子凭证", look=3)
            if raw or extra["参保地"]:
                raw = [{"<地区选择器>": extra["参保地"], **(raw[0] if raw else {})}]
        for r in conv or ([{}] if extra else []):
            row = {c: "" for c in HEADERS}
            row.update({k: v for k, v in r.items() if k in keep})
            for k, v in extra.items():
                if v and not row.get(k):
                    row[k] = v
            row = normalize_row(row)
            if any(row.values()):
                rows.append(row)
        if NO_RECORD.search(t) and not rows:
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


def vote_watermark(mds: list[str]) -> dict:
    """Identity from watermark-only OCR ("张三丰 1234 13800000000" tiled many times): most frequent name / last-4 /
    phone across all copies on all of a person's sampled images. A value needs >= 2 votes."""
    names, last4, phones = Counter(), Counter(), Counter()
    for md in mds:
        text = " ".join(lines(md))
        phones.update(PHONE.findall(text))
        no_phone = PHONE.sub(" ", text)
        last4.update(x.upper() for x in LAST4.findall(no_phone))
        names.update(HANZI.findall(no_phone))
    top = lambda c: c.most_common(1)[0][0] if c and c.most_common(1)[0][1] >= 2 else ""
    return {"name": top(names), "phone": top(phones), "id_last4": top(last4)}


IDENTITY_KEYS = ("name", "phone", "id_last4")
INPUT_WEIGHT = 2  # the name / phone the person was submitted under


def vote_identity(given: dict, wm_mds: list[str], bodies: list[dict]) -> tuple[dict, dict]:
    """One name / phone / id_last4 per person. Votes: the submitted name / phone (INPUT_WEIGHT each), every watermark
    image's own reading (1 each), every page body that shows the value unmasked (1 each). Masked values ("王*航",
    "320***********2119") are easily misread, so they do not vote while any unmasked source exists; they are corrected
    to the result instead (fill_masked). Only when a field has no unmasked source do the masked readings vote among
    themselves (for id_last4 the 4 visible digits). Ties go to the submitted value, then to the first seen.
    Returns (identity, votes) where votes maps field -> {value: weight}."""
    main = {k: Counter() for k in IDENTITY_KEYS}
    masked = {k: Counter() for k in IDENTITY_KEYS}
    for k in ("name", "phone"):
        if given.get(k):
            main[k][given[k]] += INPUT_WEIGHT
    for md in wm_mds:
        one = vote_watermark([md])
        for k in IDENTITY_KEYS:
            if one[k]:
                main[k][one[k]] += 1
    for b in bodies:
        name, idno = b.get("name", ""), b.get("id", "")
        if name:
            (masked if "*" in name else main)["name"][name] += 1
        last4 = b.get("id_last4", "")
        if last4:
            (masked if "*" in idno else main)["id_last4"][last4] += 1
    out, votes = {}, {}
    for k in IDENTITY_KEYS:
        c = main[k] if main[k] else masked[k]
        if k == "name":
            c = Counter({v: n for v, n in c.items() if "*" not in v})  # a masked-only name cannot be the result
        votes[k] = dict(c)
        if not c:
            out[k] = ""
            continue
        best = max(c.values())
        tied = [v for v in c if c[v] == best]
        out[k] = given.get(k) if given.get(k) in tied else tied[0]
    return out, votes


def fill_masked(shown: str, voted: str) -> str | None:
    """Rewrite the visible (non-*) characters of a shown value from the voted one, keeping the * positions.
    Names align position by position (same length required); IDs align at the tail (voted is the last 4).
    Returns None when the two cannot be aligned."""
    if not shown or not voted:
        return shown
    if len(voted) == 4 and len(shown) >= 4 and re.fullmatch(r"[\dXx*]+", shown):  # ID vs id_last4
        tail = "".join(a if a == "*" else b for a, b in zip(shown[-4:], voted))
        return shown[:-4] + tail
    if len(shown) != len(voted):
        return None
    return "".join(a if a == "*" else b for a, b in zip(shown, voted))
