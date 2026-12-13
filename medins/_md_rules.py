"""MinerU Markdown -> label/value events and personal_info / payment_info rows (rule based).

Handles MinerU's table quirks on the two-column label/value cards: merged label cells ("参保地 单位名称"), a value's
wrapped tail landing in the label cell, empty label/value cells shifted by one row, several "label value" pairs
run together in one cell, watermark names and digits glued to values. Scored against hand labels on 218 screenshots.
"""
import html
import re

PERSONAL = ["参保地", "参保人员姓名", "证件类型", "身份证号", "参保时间", "参保险种", "参保身份", "参保状态", "工作状态",
            "参保单位名称", "医保账户余额", "缴费基数", "缴费总数", "个人缴纳", "单位缴纳"]
PAYMENT = ["参保地", "缴费日期", "参保险种类型", "缴费基数", "合计缴纳金额", "个人缴费金额", "单位缴费金额", "参保单位"]

# label on the page -> schema column (None = known label we deliberately drop)
P_LABELS = {
    "参保地": "参保地", "参保地区": "参保地",
    "姓名": "参保人员姓名", "参保人员姓名": "参保人员姓名", "参保人姓名": "参保人员姓名",
    "证件类型": "证件类型", "身份证号": "身份证号", "证件号码": "身份证号", "身份证号码": "身份证号",
    "本次参保日期": "参保时间", "参保时间": "参保时间", "参保日期": "参保时间",
    "首次参保日期": None, "暂停参保日期": None, "数据更新日期": None, "终止参保日期": None,
    "参保险种": "参保险种", "险种类型": "参保险种", "险种": "参保险种",
    "人员类别": "参保身份", "参保身份": "参保身份",
    "参保状态": "参保状态", "工作状态": "工作状态",
    "单位名称": "参保单位名称", "参保单位": "参保单位名称", "参保单位名称": "参保单位名称",
    "职工医保个人账户余额": "医保账户余额", "医保账户余额": "医保账户余额", "个人账户余额": "医保账户余额",
    "医保钱包额度": None,
    "缴费基数": "缴费基数", "缴费总数": "缴费总数", "缴费总额": "缴费总数",
    "个人缴纳": "个人缴纳", "单位缴纳": "单位缴纳",
    "月缴费基数": "缴费基数", "个人缴费": "个人缴纳", "单位缴费": "单位缴纳",
}
PAY_LABELS = {
    "缴费日期": "缴费日期", "缴费时间": "缴费日期", "费款所属期": "缴费日期", "缴费年月": "缴费日期",
    "险种类型": "参保险种类型", "参保险种": "参保险种类型", "险种": "参保险种类型",
    "缴费基数": "缴费基数", "合计缴纳金额": "合计缴纳金额", "缴费金额": "合计缴纳金额", "合计": "合计缴纳金额",
    "个人缴费金额": "个人缴费金额", "个人缴纳": "个人缴费金额", "个人缴费": "个人缴费金额",
    "单位缴费金额": "单位缴费金额", "单位缴纳": "单位缴费金额", "单位缴费": "单位缴费金额",
    "参保单位": "参保单位", "单位名称": "参保单位", "参保地": "参保地",
}
TITLE_PREFIX = r"[I|丨l■▪—–ー-]?\s*"
REGION = re.compile(r"^" + TITLE_PREFIX + r"((?:[一-龥]{2,8}?(?:省|自治区|市))[一-龥]*?(?:市本级|区|县|市|旗|新区|园区))$")
NAME = re.compile(r"^[一-龥]\*{1,3}[一-龥]{0,2}$|^[一-龥]{1,2}\*{1,3}[一-龥]$")
IDNO = re.compile(r"^\d{3,6}[\*xX\d\s.]*\*[\*\s.]*\d{3}[\dXx]$")


AMOUNT = re.compile(r"^(?:[-—–]+|\*{2,}|-?\d[\d,]*(?:\.\d+)?(?:元)?)$")
MONEY_LABELS = {"职工医保个人账户余额", "医保账户余额", "个人账户余额", "医保钱包额度", "缴费基数", "缴费总数", "缴费总额",
                "个人缴纳", "单位缴纳", "合计缴纳金额", "缴费金额", "合计", "个人缴费金额", "个人缴费", "单位缴费金额", "单位缴费",
                "月缴费基数"}

# kind of a bare value, used to pair a column of labels with the column of values that follows it
VALUE_KINDS = [
    ("date", re.compile(r"^\d{4}[-./年]\d{1,2}|^\d{8}$")),
    ("insurance", re.compile(r"(保险|医保|护理|医疗)$")),
    ("status", re.compile(r"(暂停|正常|终止|中断|停止)(参保|缴费)|^参保缴费$|^停保$")),
    ("money", AMOUNT),
]
LABEL_KINDS = {"date": {"本次参保日期", "参保时间", "参保日期", "首次参保日期", "暂停参保日期", "数据更新日期", "终止参保日期"},
               "insurance": {"参保险种", "险种类型", "险种"},
               "status": {"参保状态"},
               "money": MONEY_LABELS}
UNIT_LABELS = ("单位名称", "参保单位", "参保单位名称")


def value_kind(v):
    v = re.sub(r"\s", "", v)
    return next((k for k, pat in VALUE_KINDS if pat.search(v)), "other")


def label_kind(lab):
    return next((k for k, labs in LABEL_KINDS.items() if lab in labs), "other")


def norm_label(s):
    s = re.sub(r"[\s:：]", "", s)
    s = re.sub(r"[（(].*?[)）]$", "", s)  # 职工医保个人账户余额（元）
    return s


def tokens(md):
    md = md.replace("\\*", "*").replace("\\_", "_")
    out = []
    for block in re.split(r"(<table>.*?</table>)", md, flags=re.S):
        if block.startswith("<table>"):
            for tr in re.findall(r"<tr>(.*?)</tr>", block, flags=re.S):
                cells = [html.unescape(re.sub(r"<[^>]+>", "", c)).strip()
                         for c in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", tr, flags=re.S)]
                out.append(("row", cells))
        else:
            for line in block.splitlines():
                line = line.strip()
                if not line or line.startswith("<!--"):
                    continue
                head = line.startswith("#")
                line = line.lstrip("#").strip()
                out.append(("head" if head else "text", line))
    return out


def split_label(text, labels):
    """'参保状态 正常参保' -> ('参保状态', '正常参保'); a bare label -> (label, None)."""
    for lab in sorted(labels, key=len, reverse=True):
        t = re.sub(r"\s", "", text)
        if t.startswith(lab):
            rest = text[text.find(lab[-1]) + 1:] if lab in text else t[len(lab):]
            rest = re.sub(r"^[（(]元[)）]", "", rest.strip()).strip(" :：")
            return lab, (rest or None)
    return None, None


def split_runon(lab, val, labels):
    """'江苏师范大学参保险种 城乡居民基本医疗保险参保状态 暂停参保' -> several (label, value)."""
    keys = sorted((k for k in labels if len(k) >= 3), key=len, reverse=True)
    pat = re.compile("(" + "|".join(map(re.escape, keys)) + ")")
    parts = pat.split(val)
    out = [(lab, parts[0].strip())]
    for i in range(1, len(parts), 2):
        out.append((parts[i], parts[i + 1].strip(" :：")))
    return [(l, v) for l, v in out if v]


def pairs(toks, labels):
    """Flatten into (kind, label, value) events in reading order."""
    ev = []
    pending = []  # labels still waiting for a value (label column read before value column)
    orphan = []   # table values whose label cell came out empty
    empty_lab = []  # table labels whose value cell came out empty
    for kind, x in toks:
        if kind == "row":
            cells = x
            # MinerU table quirks on two-column label/value cards:
            #  ["", v1] then ["参保地 单位名称", v2]  -> 参保地=v1, 单位名称=v2  (label cells merged, value row split)
            #  ["儿）", "单位名称苏州湾...（学生少"] -> 单位名称=苏州湾...（学生少儿）  (wrapped value tail in label cell)
            if (len(cells) == 2 and cells[0] == "" and cells[1]) or (len(cells) == 1 and not split_label(cells[0], labels)[0]):
                v = cells[-1]
                if empty_lab:
                    ev.append(("kv", empty_lab.pop(0), v))
                else:
                    orphan.append(v)
                continue
            if len(cells) == 2 and cells[1] == "" and split_label(cells[0], labels)[0] and split_label(cells[0], labels)[1] is None:
                lab = split_label(cells[0], labels)[0]
                if orphan:
                    ev.append(("kv", lab, orphan.pop(0)))
                else:
                    empty_lab.append(lab)
                continue
            if len(cells) == 2:
                labs = [l for l in re.split(r"\s+", cells[0]) if l in labels]
                if len(labs) == 2 and orphan:
                    ev.append(("kv", labs[0], orphan.pop(0))); ev.append(("kv", labs[1], cells[1])); continue
                lab0, _ = split_label(cells[0], labels)
                lab1, val1 = split_label(cells[1], labels)
                if not lab0 and lab1 and val1:
                    ev.append(("kv", lab1, val1 + cells[0])); continue
            cells = [c for c in cells if c != ""]
            i = 0
            while i < len(cells):
                lab, val = split_label(cells[i], labels)
                if lab and val is None and i + 1 < len(cells) and not split_label(cells[i + 1], labels)[0]:
                    ev.append(("kv", lab, cells[i + 1])); i += 2; continue
                if lab:
                    ev.append(("kv", lab, val) if val is not None else ("label", lab, None))
                else:
                    ev.append(("text", None, cells[i]))
                i += 1
            continue
        if kind == "head":
            m = REGION.match(re.sub(r"\s", "", x))
            ev.append(("region", None, m.group(1)) if m else ("head", None, x))
            continue
        lab, val = split_label(x, labels)
        if lab:
            ev.append(("kv", lab, val) if val is not None else ("label", lab, None))
        else:
            m = REGION.match(re.sub(r"\s", "", x))
            ev.append(("region", None, m.group(1)) if m else ("text", None, x))
    # bare labels followed by bare values (label column, then value column): pair them in order
    expanded = []
    for e in ev:
        if e[0] == "kv" and e[2]:
            expanded += [("kv", l, v) for l, v in split_runon(e[1], e[2], labels)]
        else:
            expanded.append(e)
    ev = expanded
    # A value goes to the first waiting label of the same kind (date / insurance / status / money / other), so a
    # stray line between the columns or a label MinerU dropped does not shift every later value by one. A plain-text
    # value with no "other" label waiting is the unit name whose label was dropped (seen on list cards).
    out = []
    seen = set()  # labels already filled in the current card
    for e in ev:
        if e[0] == "label":
            pending.append(e[1]); continue
        if e[0] == "text" and pending:
            kind = value_kind(e[2])
            lab = next((l for l in pending if label_kind(l) == kind), None)
            if lab is None and kind == "other" and not seen.intersection(UNIT_LABELS) \
                    and any(l in labels for l in UNIT_LABELS) and set(pending) <= set().union(*LABEL_KINDS.values()):
                lab = next(l for l in UNIT_LABELS if l in labels)
                pending.insert(0, lab)
            if lab is not None:
                pending.remove(lab); seen.add(lab)
                out.append(("kv", lab, e[2])); continue
        if e[0] in ("region", "head"):
            pending, seen = [], set()
        if e[0] == "kv":
            seen.add(e[1])
        out.append(e)
    return out


DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
HAN_COLS = {"参保地", "参保险种", "参保身份", "参保状态", "工作状态", "参保单位名称", "证件类型"}


def strip_watermark(col, v, wm, flags=None, has_watermark=None):
    if not v:
        return v
    if col in ("参保时间",):
        m = DATE.search(v); return m.group(0) if m else v
    active_wm = bool(wm and any(wm.values()))
    if has_watermark is None:
        has_watermark = active_wm
    if has_watermark and col in HAN_COLS:
        before_digits = v
        if active_wm:
            wm_name = wm.get("name", "")
            if len(wm_name) >= 2:
                # Only strip watermark name when separated by whitespace/digits/boundaries, never inside words like 平安科技有限公司
                v = re.sub(rf"(?:^|(?<=[\s\d])){re.escape(wm_name)}(?=$|[\s\d])", "", v)
            wm_nums = [s.upper() for s in (wm.get("phone", ""), wm.get("id_last4", "")) if s]
            if wm_nums:
                before_digits = v
                def _drop_wm_digits(match):
                    tok = match.group(0).strip().upper()
                    return "" if len(tok) >= 3 and any(tok in src for src in wm_nums) else match.group(0)
                v = re.sub(r"(?<![一-龥（(])\d[\dXx]{2,10}(?![一-龥）)])", _drop_wm_digits, v)
                v = re.sub(r"^[\dXx\s]+|[\dXx\s]+$", _drop_wm_digits, v.strip())
        if flags is not None and (
            v.strip() != before_digits.strip()
            or (col == "参保单位名称" and re.search(r"\d", before_digits))
        ):
            flags.add("watermark_digits_stripped")
        v = v.strip()
    return v.strip()


def convert(md, wm=None, has_watermark=None):
    toks = tokens(md)
    rows, cur = [], None
    identity_name = identity_id = ""
    balance = None

    def new_row():
        r = {k: "" for k in PERSONAL}; rows.append(r); return r

    for kind, lab, val in pairs(toks, P_LABELS):
        if kind == "region":
            cur = new_row(); cur["参保地"] = val; continue
        if kind == "text":
            v = re.sub(r"\s", "", val)
            if NAME.match(v) and not identity_name: identity_name = v
            elif IDNO.match(v) and not identity_id: identity_id = v
            continue
        if kind != "kv":
            continue
        col = P_LABELS[lab]
        if col is None:
            continue
        if col == "医保账户余额":
            balance = val.strip(); continue
        if cur is None or cur[col]:
            cur = new_row()
        cur[col] = val.strip()
    if balance is not None or identity_name or identity_id:
        target = rows[0] if len(rows) == 1 else new_row()
        if balance is not None: target["医保账户余额"] = balance
        if identity_name and not target["参保人员姓名"]: target["参保人员姓名"] = identity_name
        if identity_id and not target["身份证号"]: target["身份证号"] = identity_id
    flags = set()
    rows = [{k: strip_watermark(k, v, wm, flags, has_watermark=has_watermark) for k, v in r.items()} for r in rows]
    rows = [r for r in rows if any(r.values())]
    pay = []
    if re.search(r"缴费(日期|时间|年月|金额|记录)", md):
        cur = None
        for kind, lab, val in pairs(toks, PAY_LABELS):
            if kind != "kv": continue
            col = PAY_LABELS[lab]
            if cur is None or cur.get(col):
                cur = {k: "" for k in PAYMENT}; pay.append(cur)
            cur[col] = val.strip()
        pay = [r for r in pay if r["缴费日期"] or r["合计缴纳金额"] or r["个人缴费金额"]]
        if pay:  # a payment page: drop personal rows built from the same labels
            rows = [r for r in rows if r["参保时间"] or r["参保状态"] or r["医保账户余额"] or r["身份证号"]]
    return {"personal_info": rows, "payment_info": pay, "flags": sorted(flags)}


