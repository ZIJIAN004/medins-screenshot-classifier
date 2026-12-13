"""One identity (name / phone / id_last4) per person, voted over all of the person's pages; the name / ID shown on
each page then follows the vote.

    voted, votes = person_vote(watermark_vote, results)
    apply_vote(result, voted)   # per page result {"personal_info": [rows]} -> rows corrected, result["flags"]

Only the screenshots vote: the watermark vote x1, every page showing the value unmasked x1. Folder / archive names
are never used (whoever sends the screenshots names them freely). Phone comes from the watermark only. Masked values
("王*航", "320***********2119") are easily misread, so they do not vote while any unmasked source exists (only then do
their visible characters vote); they follow the result: the * positions are kept and every other character is
rewritten from the vote. Ties go to the watermark value.
No package-relative imports: the MinerU pipeline imports this file directly from the medins/ directory.
"""
from __future__ import annotations

import re
from collections import Counter

KEYS = ("name", "phone", "id_last4")


def _is_dropped_star(shown: str, voted: str) -> bool:
    """True when `shown` is just `voted` with one or more middle characters omitted (OCR dropped `*`)."""
    s = shown.replace("*", "")
    v = voted.replace("*", "")
    if not s or len(s) >= len(voted):
        return False
    # Exact match of visible chars (e.g. "罗斐" vs "罗*斐") or matching first+last char (e.g. "罗斐" vs "罗宇斐")
    if "*" in voted and s == v:
        return True
    return len(s) >= 2 and s[0] == voted[0] and s[-1] == voted[-1]


def fill_masked(shown: str, voted: str) -> str | None:
    """Keep the * positions of a shown value, take every other character from the voted one. IDs align at the tail
    (voted = last 4); names need the same length. None = cannot be aligned or conflicts with voted identity."""
    if not shown or not voted:
        return shown
    if len(voted) == 4 and len(shown) >= 4 and re.fullmatch(r"[\dXx*]+", shown):
        tail = shown[-4:]
        visible = [(a, b) for a, b in zip(tail, voted) if a != "*"]
        if visible and sum(a.upper() == b.upper() for a, b in visible) < max(1, len(visible) - 1):
            return None
        return shown[:-4] + "".join(a if a == "*" else b for a, b in zip(tail, voted))
    shown_norm = shown.replace("＊", "*")
    if "*" in voted:
        # Voted name itself is masked: never overwrite shown; only flag conflict if visible chars disagree
        s_clean = re.sub(r"\*+", "*", shown_norm)
        if s_clean == voted or _is_dropped_star(shown_norm, voted):
            return shown
        if len(s_clean) == len(voted):
            visible = [(a, b) for a, b in zip(s_clean, voted) if a != "*" and b != "*"]
            if visible and sum(a != b for a, b in visible) <= (1 if len(visible) >= 3 else 0):
                return shown
        return None
    if len(shown_norm) != len(voted):
        if _is_dropped_star(shown_norm, voted):
            return shown
        return None
    visible = [(a, b) for a, b in zip(shown_norm, voted) if a != "*"]
    if visible:
        mismatches = sum(a != b for a, b in visible)
        max_err = 1 if len(shown_norm) >= 3 and len(visible) >= 2 else 0
        if mismatches > max_err:
            return None
    return "".join(a if a in ("*", "＊") else b for a, b in zip(shown, voted))


def person_vote(wm: dict, results) -> tuple[dict, dict]:
    """results: the person's page results, each {"personal_info": [{"参保人员姓名", "身份证号", ...}]}.
    Returns (identity, votes per field)."""
    main = {k: Counter() for k in KEYS}
    masked = {k: Counter() for k in KEYS}
    for k in KEYS:
        if wm.get(k):
            main[k][wm[k]] += 1
    for res in results:
        for r in res["personal_info"]:
            n, i = re.sub(r"\s", "", r.get("参保人员姓名", "")), re.sub(r"\s", "", r.get("身份证号", ""))
            n_norm = re.sub(r"[*＊]+", "*", n)
            if re.fullmatch(r"[一-龥*]{2,5}", n_norm) and re.search(r"[一-龥]", n_norm):
                (masked if "*" in n_norm else main)["name"][n_norm] += 1
            if re.search(r"\d{3}[\dXx]$", i):
                (masked if "*" in i else main)["id_last4"][i[-4:].upper()] += 1
    if masked["name"]:
        # A candidate like "罗斐" that equals a masked name ("罗*斐") with `*` dropped is an OCR artifact, not unmasked
        dropped_forms = {m.replace("*", "") for m in masked["name"]}
        for v in list(main["name"]):
            if v in dropped_forms and v != wm.get("name"):
                del main["name"][v]
    out, votes = {}, {}
    for k in KEYS:
        pool = main[k] or masked[k]
        c = Counter(pool if k == "name" else {v: n for v, n in pool.items() if "*" not in v})
        votes[k] = dict(c)
        if not c:
            out[k] = ""
            continue
        best = max(c.values())
        tied = [v for v in c if c[v] == best]
        out[k] = wm[k] if wm.get(k) in tied else tied[0]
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
