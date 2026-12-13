#!/usr/bin/env python3
"""Normalize OCR'd field values into the standard output (schema/output_example.json).

  label  : page label -> standard field via schema/page_types.json (spaces, "（单位：元）", "(元)" and a trailing
           colon are ignored when matching)
  date   : 20091201 / 2009.12.01 / 2009/12/1 / 2009年12月1日 / 2009-12-01 -> "2009-12-01";
           year-month only -> "2009-12" (no day invented); anything else is returned unchanged
  amount : "1010.00000000 元" / "1,010.5" / "￥60" -> "1010.00"; placeholders (—, -, --, ****, ***) and text
           are returned unchanged. 医保账户余额 is never normalized (rule: return exactly what the page shows,
           including ****, -, --, 0, 0.00).
  id     : any masked or full ID number -> "<first 3>***<last 4>" ("320***7515"); id_last4 -> last 4 (X kept)
"""
from __future__ import annotations

import json
import re
from pathlib import Path

DATE_FIELDS = {"参保时间", "缴费日期"}
AMOUNT_FIELDS = {"缴费基数", "缴费总数", "个人缴纳", "单位缴纳", "合计缴纳金额", "个人缴费金额", "单位缴费金额"}
RAW_FIELDS = {"医保账户余额"}
ID_FIELDS = {"身份证号"}

_UNIT = re.compile(r"[（(]\s*(单位[:：]\s*)?元\s*[)）]")
_PLACEHOLDER = re.compile(r"^[\s\-—–*＊]+$")


def clean_label(label: str) -> str:
    return _UNIT.sub("", re.sub(r"\s+", "", label)).rstrip(":：")


def load_mapping(path: Path | None = None) -> dict:
    path = path or Path(__file__).resolve().parent.parent / "schema" / "page_types.json"
    return json.loads(path.read_text(encoding="utf-8"))


def map_label(mapping: dict, page_type: str, label: str):
    """(targets, norm) for a page label. targets: JSON locations such as "personal_info.参保地" or "identity.name";
    [] = kept in raw only. norm: date / amount / id / keep / "" (strip). KeyError = label unknown on this page type."""
    key = clean_label(label)
    for field in mapping["page_types"][page_type]["fields"]:
        if clean_label(field["label"]) == key:
            return field["to"], field.get("norm", "")
    raise KeyError(f"{page_type}: unmapped label {label!r}")


def apply_norm(norm: str, value: str) -> str:
    return {"date": norm_date, "amount": norm_amount, "id": norm_id, "keep": lambda v: v}.get(norm, str.strip)(value)


def norm_date(value: str) -> str:
    v = value.strip()
    m = re.fullmatch(r"(\d{4})(\d{2})(\d{2})", v)
    if m:
        y, mo, d = m.groups()
    else:
        m = re.fullmatch(r"(\d{4})\s*[-./年]\s*(\d{1,2})\s*(?:[-./月]\s*(\d{1,2})\s*日?)?\s*月?", v)
        if not m:
            return value
        y, mo, d = m.groups()
    if not 1 <= int(mo) <= 12 or (d and not 1 <= int(d) <= 31):
        return value
    return f"{y}-{int(mo):02d}" + (f"-{int(d):02d}" if d else "")


def norm_amount(value: str) -> str:
    v = value.strip()
    if not v or _PLACEHOLDER.fullmatch(v):
        return value
    num = re.sub(r"[,，\s元￥¥]", "", v)
    if not re.fullmatch(r"-?\d+(\.\d+)?", num):
        return value
    return f"{float(num):.2f}"


def norm_id(value: str) -> str:
    v = re.sub(r"\s", "", value)
    if re.fullmatch(r"\d{15}|\d{17}[\dXx]", v):
        return v.upper()
    m = re.fullmatch(r"(\d{3})[\d*＊.]*?(\d{3}[\dXx])", v)
    return f"{m.group(1)}***{m.group(2).upper()}" if m else value


def id_last4(value: str) -> str:
    m = re.search(r"(\d{3}[\dXx])\s*$", value.strip())
    return m.group(1).upper() if m else ""


PUNCT = str.maketrans({"(": "（", ")": "）"})


CATEGORY_COLS = {"参保身份", "参保险种", "参保状态", "证件类型", "工作状态"}  # fixed option lists, not free names


def norm_text(value: str, col: str = "") -> str:
    """Punctuation written one way (as in the annotation), since OCR mixes both widths for the same page:
    option-list columns (CATEGORY_COLS) get full-width brackets "居民（未成年）"; names (单位名称, 参保地) keep the
    brackets as read. A colon is written half width followed by one space: "返回失败: 未查询到"."""
    v = value.strip()
    if col in CATEGORY_COLS:
        v = v.translate(PUNCT)
    if col == "参保地":  # a truncated region ("苏州…") is read as "苏州.." / "苏州。。" / "苏州⋯" / "苏州.": one ellipsis "…"
        v = re.sub(r"(?:\.{2,}|。{2,}|…+|⋯+|\.$)", "…", v)
    return re.sub(r"\s*[:：]\s*", ": ", v)


def norm_value(field: str, value: str) -> str:
    if field in RAW_FIELDS:
        return value
    if field in DATE_FIELDS:
        return norm_date(value)
    if field in AMOUNT_FIELDS:
        return norm_amount(value)
    if field in ID_FIELDS:
        return norm_id(value)
    return norm_text(value, field)


if __name__ == "__main__":
    cases = [("参保时间", "20091201"), ("参保时间", "2025.7.15"), ("参保时间", "2025年7月15日"), ("参保时间", "2025-07"),
             ("缴费总数", "1010.00000000 元"), ("个人缴纳", "60.00"), ("缴费基数", "--"), ("缴费总数", "1,010.5"),
             ("医保账户余额", "0.00"), ("医保账户余额", "****"), ("医保账户余额", "—"),
             ("身份证号", "140***********0218"), ("身份证号", "320501200407157515"), ("身份证号", "320 ***** ****101x")]
    for field, value in cases:
        print(f"{field:8s} {value!r:24} -> {norm_value(field, value)!r}")
    print("id_last4", [id_last4(v) for v in ("320***********7515", "201X", "320501200407157515", "无")])
    mapping = load_mapping()
    for page, label in [("app_insurance_query", "职工医保个人账户余额(元)"), ("pc_insured_info", "缴费总数（单位：元）"),
                        ("app_record_detail", "首次参保日期"), ("app_record_detail", "人员类别"), ("pc_insured_info", "证件号码：")]:
        print(page, label, "->", map_label(mapping, page, label))
    print(apply_norm("amount", "1010.00000000 元"), apply_norm("keep", "****"), apply_norm("date", "20091201"))
