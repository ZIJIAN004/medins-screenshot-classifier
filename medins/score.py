"""Score a pipeline result against hand annotation written in the same output schema.

    python -m medins.score <annotation dir: one <person>.json per person> <result.json> [-o errors.json]

Images are matched by `image` (file name), persons by person_id. Reported:

  page level   page_type, status.page, failure reason (status.detail on failed pages), whole image fully correct
  rows         annotated rows paired one-to-one with predicted rows (greedy, most equal cells first);
               missed rows (annotated, no prediction) and extra rows (predicted, not annotated)
  fields       per column of the standard table, over all images:
                 correct   annotated value, predicted the same
                 wrong     annotated value, predicted a different value
                 missed    annotated value, predicted empty (or the whole row was missed)
                 extra     not annotated (empty or no such row), predicted a value
               accuracy = correct / (correct + wrong + missed + extra)   every cell where either side has a value
               recall   = correct / annotated values;  precision = correct / predicted values
               the same per page type
  identity     per person: name / phone / id_last4
-o writes every wrong / missed / extra cell and every wrong page-level item, for review.
Values are compared after removing whitespace, with full- and half-width punctuation counted as the same.
"""
from __future__ import annotations

import argparse
import json
import re
from collections import Counter, defaultdict
from pathlib import Path

from medins.identity import fill_masked

KEYS = ("name", "phone", "id_last4")
FAILED = {"query_failed", "fetch_failed"}


WIDTH = str.maketrans("（）：；，！？［］", "():;,!?[]")


def norm(v) -> str:
    """Whitespace removed; full- and half-width punctuation compared as the same ("居民（成年）" == "居民(成年)")."""
    return re.sub(r"\s", "", str(v or "")).translate(WIDTH)


def rows_of(entry) -> list[dict]:
    return [{h: norm(c) for h, c in zip(t["headers"], r)} for t in entry.get("tables", []) for r in t["rows"]]


def match(gt_rows, pr_rows):
    """Greedy one-to-one pairing, best-matching pair first. Returns ([(gt, pred or None)], [unpaired pred])."""
    cand = sorted(((sum(1 for h, v in g.items() if v and p.get(h) == v), gi, pi)
                   for gi, g in enumerate(gt_rows) for pi, p in enumerate(pr_rows)), reverse=True)
    used_g, used_p, pair = set(), set(), {}
    for s, gi, pi in cand:
        if s > 0 and gi not in used_g and pi not in used_p:
            used_g.add(gi); used_p.add(pi); pair[gi] = pi
    return ([(g, pr_rows[pair[gi]] if gi in pair else None) for gi, g in enumerate(gt_rows)],
            [p for pi, p in enumerate(pr_rows) if pi not in used_p])


class Fields:
    def __init__(self):
        self.c = defaultdict(Counter)  # column -> correct / wrong / missed / extra

    def add(self, col, gt, pr):
        if gt and pr == gt:
            self.c[col]["correct"] += 1
        elif gt and pr:
            self.c[col]["wrong"] += 1
        elif gt:
            self.c[col]["missed"] += 1
        elif pr:
            self.c[col]["extra"] += 1
        else:
            return None
        return None if gt and pr == gt else ("wrong" if gt and pr else "missed" if gt else "extra")

    @staticmethod
    def rates(c):
        n = c["correct"] + c["wrong"] + c["missed"] + c["extra"]
        gt, pr = c["correct"] + c["wrong"] + c["missed"], c["correct"] + c["wrong"] + c["extra"]
        f = lambda a, b: a / b if b else None
        return {"accuracy": f(c["correct"], n), "recall": f(c["correct"], gt), "precision": f(c["correct"], pr), "cells": n}

    def total(self):
        t = Counter()
        for c in self.c.values():
            t.update(c)
        return t


def pct(x):
    return "   -  " if x is None else f"{x:6.1%}"


def score(gt_dir: Path, result: Path) -> tuple[dict, list]:
    gt_img, gt_ident = {}, {}
    for f in sorted(gt_dir.glob("*.json")):
        if f.name.startswith("_"):
            continue
        d = json.loads(f.read_text(encoding="utf-8"))
        person = d["person"] if isinstance(d["person"], str) else d["person"].get("person_id", f.stem)
        for e in d["per_image"]:
            gt_img[e["image"]] = (person, e)
        ids = Counter(json.dumps(e["identity"], ensure_ascii=False, sort_keys=True) for e in d["per_image"]
                      if any(e.get("identity", {}).values()))
        gt_ident[person] = json.loads(ids.most_common(1)[0][0]) if ids else dict.fromkeys(KEYS, "")
    res = json.loads(result.read_text(encoding="utf-8"))
    pred = {e["image"]: e for p in res["persons"] for e in p["per_image"]}

    page = Counter()
    by_type = defaultdict(lambda: {"n": 0, "exact": 0, "fields": Fields()})
    fields = Fields()
    confusion = Counter()
    errors = []
    for img, (person, g) in sorted(gt_img.items()):
        p = pred.get(img)
        if p is None:
            page["no_prediction"] += 1
            errors.append({"image": img, "item": "no_prediction"})
            continue
        pt = g["source"]["page_type"]
        T = by_type[pt]
        T["n"] += 1; page["n"] += 1
        pt_ok = p["source"]["page_type"] == pt
        st_ok = p["status"]["page"] == g["status"]["page"]
        page["page_type"] += pt_ok; page["status"] += st_ok
        if not pt_ok:
            confusion[(pt, p["source"]["page_type"])] += 1
            errors.append({"image": img, "item": "page_type", "gt": pt, "pred": p["source"]["page_type"]})
        if not st_ok:
            errors.append({"image": img, "item": "status.page", "gt": g["status"]["page"], "pred": p["status"]["page"]})
        detail_ok = True
        if g["status"]["page"] in FAILED:
            page["failed_pages"] += 1
            detail_ok = norm(p["status"]["detail"]) == norm(g["status"]["detail"])
            page["detail"] += detail_ok
            if not detail_ok:
                errors.append({"image": img, "item": "status.detail", "gt": g["status"]["detail"], "pred": p["status"]["detail"]})
        gr, pr = rows_of(g), rows_of(p)
        pairs, extra = match(gr, pr)
        page["gt_rows"] += len(gr); page["pr_rows"] += len(pr)
        page["missed_rows"] += sum(q is None for _, q in pairs); page["extra_rows"] += len(extra)
        cells_ok = True
        for k, (r, q) in enumerate(pairs):
            for h, v in r.items():
                got = q.get(h, "") if q is not None else ""
                kind = fields.add(h, v, got)
                T["fields"].add(h, v, got)
                if kind:
                    cells_ok = False
                    errors.append({"image": img, "item": "cell", "row": k, "column": h, "kind": kind, "gt": v, "pred": got})
        for q in extra:
            for h, v in q.items():
                if v:
                    fields.add(h, "", v); T["fields"].add(h, "", v); cells_ok = False
                    errors.append({"image": img, "item": "cell", "row": None, "column": h, "kind": "extra", "gt": "", "pred": v})
        exact = pt_ok and st_ok and detail_ok and cells_ok
        g_ident = g.get("identity") or {}
        p_ident = p.get("identity") or {}
        p_flags = set(p.get("status", {}).get("flags") or [])
        g_flags = set(g.get("status", {}).get("flags") or [])
        if "identity_conflict" in g_flags and "identity_conflict" not in p_flags:
            exact = False
            errors.append({"image": img, "item": "identity_conflict", "gt": True, "pred": False})
        if "identity_conflict" in p_flags and "identity_conflict" not in g_flags:
            exact = False
            errors.append({"image": img, "item": "identity_conflict", "gt": False, "pred": True})
        for k in KEYS:
            gv = norm(g_ident.get(k, ""))
            pv = norm(p_ident.get(k, ""))
            col = f"identity.{k}"
            if not gv:
                continue
            if not pv:
                if pt in ("app_home", "app_medical_code", "pc_insured_info") and k in ("name", "id_last4"):
                    fields.add(col, gv, "")
                    T["fields"].add(col, gv, "")
                    exact = False
                    errors.append({"image": img, "item": col, "gt": gv, "pred": pv})
                continue
            matched = pv == gv or (
                k == "name" and "*" in pv.replace("＊", "*") and "*" not in gv.replace("＊", "*")
                and fill_masked(pv, gv) is not None
            )
            fields.add(col, gv, gv if matched else pv)
            T["fields"].add(col, gv, gv if matched else pv)
            if not matched:
                exact = False
                errors.append({"image": img, "item": col, "gt": gv, "pred": pv})
        page["exact"] += exact; T["exact"] += exact

    review_anomalies = Counter()
    conflict_images = []
    needs_review_count = 0
    for p in res["persons"]:
        for e in p["per_image"]:
            st = e.get("status") or {}
            if st.get("needs_review"):
                needs_review_count += 1
            if "identity_conflict" in (st.get("flags") or []):
                conflict_images.append(e["image"])
            for a in st.get("anomalies") or []:
                if isinstance(a, dict) and a.get("code"):
                    review_anomalies[a["code"]] += 1

    ident = {}
    for p in res["persons"]:
        pid = p["person"]["person_id"]
        if pid in gt_ident:
            ident[pid] = {k: {"gt": gt_ident[pid].get(k, ""), "pred": p.get("identity", {}).get(k, ""),
                              "ok": norm(p.get("identity", {}).get(k, "")) == norm(gt_ident[pid].get(k, ""))} for k in KEYS}
    report = {"page": dict(page), "confusion": {f"{a} -> {b or '(none)'}": n for (a, b), n in confusion.most_common()},
              "fields": {h: {**c, **Fields.rates(c)} for h, c in fields.c.items()},
              "fields_total": {**fields.total(), **Fields.rates(fields.total())},
              "by_page_type": {pt: {"n": T["n"], "exact": T["exact"], **Fields.rates(T["fields"].total()),
                                    "fields": {h: Fields.rates(c)["accuracy"] for h, c in T["fields"].c.items()}}
                               for pt, T in by_type.items()},
              "identity": ident,
              "review": {"needs_review": needs_review_count, "identity_conflicts": conflict_images,
                         "anomalies": dict(review_anomalies)}}
    return report, errors


def show(r: dict) -> None:
    P = r["page"]
    f = lambda a, b: f"{a}/{b} = {a / b:.1%}" if b else "-"
    print(f"images {P.get('n', 0)}  (no prediction {P.get('no_prediction', 0)})")
    print("  fully correct        ", f(P.get("exact", 0), P.get("n", 0)))
    print("  page_type            ", f(P.get("page_type", 0), P.get("n", 0)))
    print("  status.page          ", f(P.get("status", 0), P.get("n", 0)))
    print("  failure reason       ", f(P.get("detail", 0), P.get("failed_pages", 0)))
    print(f"  rows annotated / predicted / missed / extra: {P.get('gt_rows', 0)} / {P.get('pr_rows', 0)} / "
          f"{P.get('missed_rows', 0)} / {P.get('extra_rows', 0)}")
    if r["confusion"]:
        print("  page_type mistakes:", r["confusion"])
    print("\nfields          accuracy  recall  precision | correct wrong missed extra")
    for h, c in list(r["fields"].items()) + [("ALL", r["fields_total"])]:
        print(f"  {h:12s}  {pct(c['accuracy'])}  {pct(c['recall'])}  {pct(c['precision'])}   | "
              f"{c.get('correct', 0):7d} {c.get('wrong', 0):5d} {c.get('missed', 0):6d} {c.get('extra', 0):5d}")
    print("\nper page type    images  fully correct  field accuracy  recall  precision")
    for pt, T in sorted(r["by_page_type"].items(), key=lambda x: -x[1]["n"]):
        print(f"  {pt:20s} {T['n']:4d}   {f(T['exact'], T['n']):16s}  {pct(T['accuracy'])}   {pct(T['recall'])}  {pct(T['precision'])}")
    print("\nidentity per person (name / phone / id_last4)")
    tot = Counter()
    for pid, d in r["identity"].items():
        tot.update(k for k in KEYS if d[k]["ok"]); tot["n"] += 1
        print(f"  {pid:10s} " + "  ".join(f"{k}:{'ok' if d[k]['ok'] else 'WRONG'}" for k in KEYS))
    print("  total     " + "  ".join(f"{k} {tot[k]}/{tot['n']}" for k in KEYS))
    rev = r.get("review") or {}
    print(f"\nreview: needs_review={rev.get('needs_review', 0)}  anomalies={rev.get('anomalies', {})}")
    if rev.get("identity_conflicts"):
        print("  identity_conflicts:", rev["identity_conflicts"])


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("gt_dir", type=Path)
    ap.add_argument("result", type=Path)
    ap.add_argument("-o", "--errors", type=Path, help="write the report and every error item as JSON")
    a = ap.parse_args()
    report, errors = score(a.gt_dir, a.result)
    show(report)
    if a.errors:
        a.errors.write_text(json.dumps({"report": report, "errors": errors}, ensure_ascii=False, indent=1), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
