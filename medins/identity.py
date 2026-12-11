"""One identity (name / phone / id_last4) per person, voted over all of the person's pages; the name / ID shown on
each page then follows the vote.

    voted, votes = person_vote(given_identity(folder), watermark_vote, results)
    apply_vote(result, voted)   # per page result {"personal_info": [rows]} -> rows corrected, result["flags"]

Votes: the name in the submitted folder name x2, the watermark vote x1, every page showing the value unmasked x1.
Phone: the one in the watermark (the person on the screenshot, as the annotation does); the folder-name phone (the
submitter's contact, differs for 2 of 7 eval persons) is used only when the watermark has none. Masked values ("王*航", "320***********2119") are easily misread, so they do not vote while any unmasked source
exists (only then do their visible characters vote); they follow the result: the * positions are kept and every
other character is rewritten from the vote. Name ties go to the submitted name.
No package-relative imports: the MinerU pipeline imports this file directly from the medins/ directory.
"""
from __future__ import annotations

import re
from collections import Counter

KEYS = ("name", "phone", "id_last4")
GIVEN_WEIGHT = 2
NAME_HEAD = re.compile(r"^[一-龥·]{2,6}")
PHONE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")


def given_identity(folder: str) -> dict:
    """"王某某-某银行-13800000000" / "张三13800000000" / "张三.zip" -> submitted name / phone."""
    stem = re.sub(r"\.(zip|rar|7z)$", "", folder or "")
    m, p = NAME_HEAD.match(stem), PHONE.search(stem)
    return {"name": m.group(0) if m else "", "phone": p.group(0) if p else ""}


def fill_masked(shown: str, voted: str) -> str | None:
    """Keep the * positions of a shown value, take every other character from the voted one. IDs align at the tail
    (voted = last 4); names need the same length. None = cannot be aligned."""
    if not shown or not voted:
        return shown
    if len(voted) == 4 and len(shown) >= 4 and re.fullmatch(r"[\dXx*]+", shown):
        return shown[:-4] + "".join(a if a == "*" else b for a, b in zip(shown[-4:], voted))
    if len(shown) != len(voted):
        return None
    return "".join(a if a == "*" else b for a, b in zip(shown, voted))


def person_vote(given: dict, wm: dict, results) -> tuple[dict, dict]:
    """results: the person's page results, each {"personal_info": [{"参保人员姓名", "身份证号", ...}]}.
    Returns (identity, votes per field)."""
    main = {k: Counter() for k in KEYS}
    masked = {k: Counter() for k in KEYS}
    if given.get("name"):
        main["name"][given["name"]] += GIVEN_WEIGHT
    if given.get("phone") and not wm.get("phone"):
        main["phone"][given["phone"]] += 1
    for k in KEYS:
        if wm.get(k):
            main[k][wm[k]] += 1
    for res in results:
        for r in res["personal_info"]:
            n, i = re.sub(r"\s", "", r.get("参保人员姓名", "")), re.sub(r"\s", "", r.get("身份证号", ""))
            if re.fullmatch(r"[一-龥*]{2,5}", n) and re.search(r"[一-龥]", n):
                (masked if "*" in n else main)["name"][n] += 1
            if re.search(r"\d{3}[\dXx]$", i):
                (masked if "*" in i else main)["id_last4"][i[-4:].upper()] += 1
    out, votes = {}, {}
    for k in KEYS:
        c = Counter({v: n for v, n in (main[k] or masked[k]).items() if "*" not in v})
        votes[k] = dict(c)
        if not c:
            out[k] = ""
            continue
        best = max(c.values())
        tied = [v for v in c if c[v] == best]
        out[k] = given["name"] if k == "name" and given.get("name") in tied else tied[0]
    return out, votes


def apply_vote(res: dict, voted: dict) -> None:
    """Rewrite the name / ID shown in the rows to follow the vote. Flags: identity_corrected (a shown value changed),
    identity_conflict (cannot be aligned, e.g. OCR dropped a *; left as shown)."""
    flags = set(res.get("flags", []))
    for r in res["personal_info"]:
        for col, key in (("参保人员姓名", "name"), ("身份证号", "id_last4")):
            shown = re.sub(r"\s", "", r.get(col, ""))
            if not shown or not voted[key]:
                continue
            if key == "id_last4" and not re.fullmatch(r"[\dXx*]{4,}", shown):  # not an ID (e.g. PC button text)
                continue
            fixed = fill_masked(shown, voted[key])
            if fixed is None:
                flags.add("identity_conflict")
            elif fixed != shown:
                r[col] = fixed
                flags.add("identity_corrected")
    res["identity"], res["flags"] = voted, sorted(flags)
