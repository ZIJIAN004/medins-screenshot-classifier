"""Screenshots grouped by person -> README-schema JSON grouped by person, fast.

    python -m medins.pipeline <folder or .zip> -o result.json [--prep-workers 6] [--api-workers 32]
    python -m medins.pipeline <image dir> -o result.json --manifest eval_manifest.json   # flat dir + person mapping

Scheduling: preprocessing (classify / cut cards / PC sections / watermark cleanup) runs in a process pool; every part
is handed to the MinerU thread pool the moment its image is prepared, so OCR of all images and persons overlaps with
preprocessing. Watermarked images (up to WM_SAMPLES per person) also send their watermark rendered alone.
The Agent API and the standard API have separate thread pools (a standard read polls for a minute; it must not hold
a thread fast Agent reads wait for). Each image then waits for its reads and runs its follow-up reads (card re-reads,
whole-page fallback, title bar) on its own thread, all images at once; only the extraction, which needs the person's
voted watermark identity, waits for the person.
When a person's last result is back: extract every page (medins.extract), then vote one identity per person
(medins.identity) and write it back to every page. Folder layout: one top-level folder (or zip) per person named
"姓名-单位-手机号" / "姓名手机号" / "姓名"; images directly in the root form the person "default".
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import io
import json
import re
import threading
import time
from collections import Counter
from contextlib import nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace

from .extract import (HEADERS, MAPPING, NO_RECORD, clean_md, detect_page, extract, flat, home_balance,
                      home_identity, is_record_card, pc_picker, region_after_title, vote_watermark)
from ._md_rules import REGION, TITLE_PREFIX
from .identity import apply_vote, fill_masked, person_vote
from .mineru import MinerUAgent, MinerUError, MinerUStandard, load_token

WM_SAMPLES = 3
SUFFIXES = (".jpg", ".jpeg", ".png", ".webp", ".bmp")
EMPTY_ID = {"name": "", "phone": "", "id_last4": ""}


@dataclass
class ImageInput:
    file: str
    data: bytes


@dataclass
class PersonInput:
    person_id: str
    folder: str = ""
    images: list[ImageInput] = field(default_factory=list)


def prepare_one(data: bytes) -> dict:
    """Process-pool worker: bytes -> picklable preprocessing result (parts as PNG bytes)."""
    from PIL import Image
    from .preprocess import prepare, watermark_image
    try:
        with Image.open(io.BytesIO(data)) as im:
            im = im.convert("RGB")
        prep = prepare(im)
    except Exception as e:  # not an image / truncated file
        return {"error": f"无法读取图片：{e!r}"[:200]}
    wm_png = b""
    if prep.watermark:
        buf = io.BytesIO(); watermark_image(im).save(buf, "PNG", compress_level=1); wm_png = buf.getvalue()
    whole_png = b""
    if prep.whole is not None:  # short page cut into cards: kept in case the cards are not a record list
        buf = io.BytesIO(); prep.whole.save(buf, "PNG", compress_level=1); whole_png = buf.getvalue()
    title_png = b""
    if prep.title_bar is not None:
        buf = io.BytesIO(); prep.title_bar.save(buf, "PNG", compress_level=1); title_png = buf.getvalue()
    return {"device": prep.device, "form": prep.form, "watermark": prep.watermark, "pc_page": prep.pc_page,
            "card_cut": prep.card_cut, "parts": [(p.name, p.png(), p.cut, p.png(raw=True)) for p in prep.parts], "wm_png": wm_png,
            "whole_png": whole_png, "dash_rows": prep.dash_rows, "value_dashes": prep.value_dashes,
            "title_png": title_png, "single_bounds": prep.single_bounds}


CARD_FIELDS = ("参保单位名称", "参保险种", "参保状态", "参保时间")       # every record card shows these
DETAIL_FIELDS = ("参保地", "参保单位名称", "参保险种", "参保状态", "参保身份", "参保时间")
DATE = re.compile(r"^\d{4}-\d{2}(-\d{2})?$")
CARD_VIEW = dict(device="phone", form="card", pc_page="", card_cut={}, dash_rows=None, value_dashes=None)


CARD_TITLE = re.compile(r"^[#\s]*" + TITLE_PREFIX + r"([一-龥]{2,4}省[一-龥]{2,16}|[一-龥]{2,12}(?:市本级|园区|新区|市|区|县))\s*$")


def region_line(md: str) -> tuple[int, str]:
    for index, line in enumerate(md.splitlines()):
        match = REGION.fullmatch(re.sub(r"\s", "", clean_md(line)).lstrip("#"))
        if match:
            return index, match.group(1)
    return -1, ""


def card_title_first(md: str) -> str:
    """One card's Markdown with its area title moved to the top. The standard API sometimes prints the title after
    the fields; the parser starts a new record at a title, so the fields went to the previous card."""
    lines = md.splitlines()
    for j, line in enumerate(lines):
        m = CARD_TITLE.match(line)
        if m:
            return "\n".join(["## " + m.group(1), ""] + lines[:j] + lines[j + 1:]) if j else md
    return md


def card_chunks(md: str) -> list[tuple[str, str]]:
    """Whole-page Markdown cut into cards at the area titles -> [(area, card Markdown)]; text before the first title
    (the page title) is dropped."""
    out = []
    for line in md.splitlines():
        m = CARD_TITLE.match(line)
        if m:
            out.append((m.group(1), ["## " + m.group(1)]))
        elif out:
            out[-1][1].append(line)
    return [(t, "\n".join(lines)) for t, lines in out]


def card_title(md: str) -> str:
    return next((m.group(1) for m in map(CARD_TITLE.match, md.splitlines()) if m), "")


def card_from_page(mds: list[str], j: int, page_md: str) -> str:
    """Card j of a whole-screen list, taken from a read of the whole page: the card with the same area title (the k-th
    one if k cards share it); by position when card j has no title and the page shows as many cards as were cut."""
    chunks = card_chunks(page_md)
    title = card_title(mds[j])
    if title:
        k = sum(card_title(md) == title for md in mds[:j])
        same = [c for t, c in chunks if t == title]
        return same[k] if k < len(same) else ""
    return chunks[j][1] if len(chunks) == len(mds) else ""


def card_score(md: str) -> int:
    """How many of the card fields came out (for picking the best of several reads)."""
    try:
        rows = [dict(zip(t["headers"], r)) for t in extract(card_title_first(md), SimpleNamespace(**CARD_VIEW))["tables"]
                for r in t["rows"]]
    except Exception:
        return 0
    return max((sum(bool(row.get(field)) for field in CARD_FIELDS if field != "参保时间")
                + bool(DATE.match(row.get("参保时间", ""))) for row in rows), default=0)


def fields_ok(md: str, view: dict, needed) -> bool:
    """The page / card read as expected: every needed column has a value and 参保时间 is a date."""
    try:
        rows = [dict(zip(t["headers"], r)) for t in extract(md, SimpleNamespace(**view))["tables"] for r in t["rows"]]
    except Exception:
        return False
    return bool(rows) and all(all(r.get(c) for c in needed) and DATE.match(r.get("参保时间", "")) for r in rows)


REQUIRED_FIELDS = {
    "app_record_list": CARD_FIELDS,
    "app_record_detail": DETAIL_FIELDS,
}


def missing_required_fields(entry: dict) -> list[str]:
    """Missing or invalid required fields on a normal-status record list / detail page."""
    st = entry.get("status") or {}
    if st.get("page") != "ok":
        return []
    page_type = (entry.get("source") or {}).get("page_type", "")
    needed = REQUIRED_FIELDS.get(page_type)
    if not needed:
        return []
    rows = [dict(zip(t["headers"], r)) for t in entry.get("tables") or [] for r in t["rows"]]
    raw = entry.get("raw") or []
    if not rows:
        return list(needed)
    # Conservative: only skip edge-truncated rows when raw and table rows align 1:1;
    # otherwise missing fields still trigger review rather than risking silent omission.
    skip_idx = ({i for i, rec in enumerate(raw) if isinstance(rec, dict) and rec.get("_截断")}
                if len(raw) == len(rows) else set())
    missing: set[str] = set()
    for i, row in enumerate(rows):
        if i in skip_idx:
            continue
        for col in needed:
            val = row.get(col, "")
            if not val or (col == "参保时间" and not DATE.match(val)):
                missing.add(col)
    return [col for col in needed if col in missing]


def annotate_review(entry: dict, failed_parts: int | None = None, total_parts: int | None = None) -> dict:
    """Populate status.needs_review and status.anomalies uniformly for downstream human review."""
    st = entry["status"]
    process = st.get("process", "")
    detail = (st.get("detail") or "").strip()
    flags = set(st.get("flags") or [])
    page_type = (entry.get("source") or {}).get("page_type", "")
    prev_partial = next((a.get("message") for a in st.get("anomalies") or []
                         if isinstance(a, dict) and a.get("code") == "partial_ocr"), "")
    anomalies: list[dict[str, str]] = []

    if process == "skipped":
        anomalies.append({"code": "skipped", "message": "图片尺寸过小（短边小于 300px），已跳过识别"})
    elif process == "unreadable":
        msg = detail if detail else "图片无法读取或预处理失败"
        anomalies.append({"code": "unreadable", "message": msg})
    elif process == "ocr_failed":
        msg = f"OCR 多次重试后仍失败：{detail}" if detail else "OCR 多次重试后仍失败"
        anomalies.append({"code": "ocr_failed", "message": msg})
    elif process == "error":
        msg = detail if detail.startswith("解析出错") else (f"结构化解析出错：{detail}" if detail else "结构化解析出错")
        anomalies.append({"code": "parse_error", "message": msg})
    else:
        if process == "partial":
            if failed_parts is not None and total_parts:
                ok_parts = max(0, total_parts - failed_parts)
                msg = f"部分区域 OCR 失败（成功 {ok_parts}/{total_parts} 块），结果可能不完整"
            elif prev_partial:
                msg = prev_partial
            else:
                msg = "部分区域 OCR 失败，结果可能不完整"
            anomalies.append({"code": "partial_ocr", "message": msg})
        if process == "unclassified" or not page_type:
            anomalies.append({"code": "unclassified", "message": "无法识别页面类型或布局不符合已知医保页面规范"})
        missing = missing_required_fields(entry)
        if missing:
            anomalies.append({"code": "missing_required_fields",
                              "message": f"多次补读后仍缺少关键字段：{'、'.join(missing)}"})
        if "value_unread" in flags:
            anomalies.append({"code": "value_unread", "message": "首页金额区域无法确定账户余额"})
        if "identity_conflict" in flags:
            anomalies.append({"code": "identity_conflict", "message": "页面身份信息与同人其他截图不一致"})
        if "watermark_digits_stripped" in flags:
            anomalies.append({"code": "watermark_digits_stripped", "message": "带水印截图中单位名称含数字或触发了水印数字清理，请核对原文"})

    st["needs_review"] = bool(anomalies)
    st["anomalies"] = anomalies
    return entry


class Runner:
    """std_model: MinerU standard API model ("vlm" / "pipeline") used for whole-screen list cards and for any card /
    detail page the Agent API read incompletely; None (or no token) = Agent API only."""

    def __init__(self, prep_workers: int = 6, api_workers: int = 32, keep_markdown: bool = False,
                 std_model: str | None = "vlm", std_workers: int = 32):
        self.prep_workers, self.api_workers, self.keep_markdown = prep_workers, api_workers, keep_markdown
        self.std_workers = std_workers
        self.local = threading.local()
        self.std_model = std_model
        if std_model:
            try:
                load_token()
            except MinerUError:
                self.std_model = None
        self.pool = self.std_pool = None  # Agent API threads / standard API threads (a slow standard read polling
        # for a minute must not hold a thread the fast Agent API reads are queued for)

    def _parse(self, data: bytes, name: str) -> str:
        if not hasattr(self.local, "api"):
            self.local.api = MinerUAgent()  # one HTTP session per thread
        return self.local.api.parse(data, name)

    def _parse_std(self, data: bytes, name: str) -> str:
        if not hasattr(self.local, "std"):
            self.local.std = MinerUStandard(self.std_model)
        return self.local.std.parse(data, name)

    def _parse_std_batch(self, jobs: list[tuple[bytes, str]]) -> list[str | None]:
        if not hasattr(self.local, "std"):
            self.local.std = MinerUStandard(self.std_model)
        return self.local.std.parse_batch(jobs)

    def _submit(self, read, png, name):
        return (self.std_pool if read == self._parse_std else self.pool).submit(read, png, name)

    def _submit_std_batch(self, jobs: list[tuple[bytes, str]]) -> list[cf.Future]:
        if len(jobs) <= 1 or self.std_pool is None:
            return [self._submit(self._parse_std, png, name) for png, name in jobs]
        item_futs = [cf.Future() for _ in jobs]
        batch_fut = self.std_pool.submit(self._parse_std_batch, jobs)

        def resolve(done_fut):
            try:
                results = done_fut.result()
            except Exception as exc:
                for fut in item_futs:
                    try:
                        fut.set_exception(exc)
                    except cf.InvalidStateError:
                        pass
                return
            for i, fut in enumerate(item_futs):
                md = results[i] if i < len(results) else None
                try:
                    if md is None:
                        fut.set_exception(MinerUError(f"{jobs[i][1]}: batch item failed"))
                    else:
                        fut.set_result(md)
                except cf.InvalidStateError:
                    pass

        batch_fut.add_done_callback(resolve)
        return item_futs

    def _fallback(self, png, name):
        return self.fallback_pool.submit(self._parse, png, name).result()

    def _std_many(self, jobs):
        """[(png, name)] -> [markdown or None], batched through the standard API pool when multiple jobs."""
        futs = self._submit_std_batch(jobs)
        out = []
        for f in futs:
            try:
                out.append(f.result())
            except Exception:
                out.append(None)
        return out

    def _pc_region(self, parts, mds, filename):
        from PIL import Image
        accounts = [(part[3], md) for part, md in zip(parts, mds)
                    if re.search(r"个人[账帐]户信息|医保账户余额", flat(md))]
        if len(accounts) != 1:
            return "", False
        png, md = accounts[0]
        region = pc_picker(md)
        if region or not self.std_model:
            return region, False
        buffer = io.BytesIO()
        with Image.open(io.BytesIO(png)) as image:
            band = image.crop((int(image.width * .8), 0, image.width, min(image.height, max(1, int(image.width * .04)))))
            band.resize((band.width * 2, band.height * 2), Image.Resampling.LANCZOS).save(buffer, "PNG", compress_level=1)
        reply = self._std_many([(buffer.getvalue(), f"{filename}_picker.png")])[0]
        return pc_picker(reply or ""), True

    def _retry_amounts(self, page, md, prep, png, filename):
        if page == "app_home":
            hints = prep.get("dash_rows") or {}
            if hints.get("eye") != "open":
                return {}
            keys = ("医保钱包额度", "医保账户余额")
            values = home_balance(clean_md(md), hints)
            if values and all(values[:2]):
                return {}
            from PIL import Image
            top, bottom = hints["bounds"]
            buffer = io.BytesIO()
            with Image.open(io.BytesIO(png)) as image:
                image.crop((0, top, image.width, bottom)).save(buffer, "PNG", compress_level=1)
            png = buffer.getvalue()
            missing = {key for index, key in enumerate(keys) if not values or not values[index]}
        else:
            keys = ("医保账户余额", "缴费基数")
            tables = extract(md, SimpleNamespace(**prep))["tables"]
            if not tables or len(tables[0]["rows"]) != 1:
                return {}
            row = dict(zip(tables[0]["headers"], tables[0]["rows"][0]))
            missing = {key for key in keys if not row.get(key)}
            if not missing:
                return {}
        retry = self._std_many([(png, f"{filename}_amounts.png")])[0]
        if not retry:
            return {}
        text = clean_md(retry)
        if page == "app_home":
            values = home_balance(text, hints)
            candidates = dict(zip(keys, values[:2])) if values else {}
        else:
            candidates = {}
            for key, label in zip(keys, ("职工医保个人账户余额", "月缴费基数")):
                match = re.search(rf"(?m)^{label}[：: ]+(-?\d[\d,]*(?:\.\d+)?)\s*$", text)
                if match:
                    candidates[key] = match[1]
        return {key: value for key, value in candidates.items() if key in missing and value and "*" not in value}

    def _retry_home_identity(self, md, prep, png, filename):
        """App home page whose blue 医保码 card name/ID was missed by whole-page Agent OCR -> crop card & read via standard API."""
        hints = prep.get("dash_rows") or {}
        if not hints.get("bounds"):
            return {}
        cur = extract(md, SimpleNamespace(**prep))["identity"]
        if cur.get("name") and cur.get("id_last4"):
            return {}
        from PIL import Image
        buffer = io.BytesIO()
        with Image.open(io.BytesIO(png)) as image:
            w, h = image.size
            top = hints["bounds"][0]
            if top < int(w * 0.20):
                return {}
            y0 = max(0, top - int(w * 0.32))
            image.crop((0, y0, w, top)).save(buffer, "PNG", compress_level=1)
        reply = self._std_many([(buffer.getvalue(), f"{filename}_home_id.png")])[0]
        return home_identity(reply or "")

    def _retry_titles(self, mds, parts, filename):
        from .preprocess import without_title_bar

        pending = []
        for index, md in enumerate(mds):
            line, title = region_line(md)
            if (not title or title.startswith("一")) and is_record_card(md):
                pending.append((index, line))
        if not pending:
            return False
        jobs = [(without_title_bar(parts[index][4]), f"{filename}_{parts[index][0]}_title.png")
                for index, _ in pending]
        updated = False
        for (index, line), result in zip(pending, self._std_many(jobs)):
            _, title = region_line(result or "")
            if not title:
                continue
            lines = mds[index].splitlines()
            if line >= 0:
                lines.pop(line)
            mds[index] = "\n".join(["## " + title, "", *lines])
            updated = True
        return updated

    def run(self, persons: list[PersonInput], progress=None) -> dict:
        t0 = time.time()
        jobs = [(pi, k) for pi, p in enumerate(persons) for k in range(len(p.images))]
        reads, wms = {}, {pi: [] for pi in range(len(persons))}
        reserve = int(self.api_workers > 1)
        use_pool = len(jobs) > 1 and self.prep_workers > 1
        prep_ctx = cf.ProcessPoolExecutor(min(self.prep_workers, len(jobs))) if use_pool else nullcontext(None)
        with prep_ctx as prep_pool, cf.ThreadPoolExecutor(self.api_workers - reserve) as api, \
                (cf.ThreadPoolExecutor(1) if reserve else nullcontext(api)) as fallback, \
                cf.ThreadPoolExecutor(self.std_workers) as std, \
                cf.ThreadPoolExecutor(self.api_workers + self.std_workers) as pages:
            self.pool, self.std_pool, self.fallback_pool = api, std, fallback

            def dispatch(pi, k, prep):
                # cards cut from a whole-screen page and single-card screenshots: the Agent API drops the body of about
                # half of them -> standard API
                to_std = bool(self.std_model and (prep.get("whole_png") or prep.get("form") == "card"))
                read = self._parse_std if to_std else self._parse
                prep["std_parts"] = to_std
                # those cards are cleaned with remove_watermark_full (the stroke-only removal left half a watermark and
                # MinerU dropped the card body)
                prep_parts = prep.get("parts", [])
                if to_std and len(prep_parts) > 1:
                    part_futs = self._submit_std_batch([(png, f"{pi}_{k}_{name}.png") for name, png, _, _ in prep_parts])
                else:
                    part_futs = [self._submit(read, png, f"{pi}_{k}_{name}.png") for name, png, _, _ in prep_parts]
                parts = [(name, cut, fut, raw, png) for (name, png, cut, raw), fut in zip(prep_parts, part_futs)]
                if prep.get("wm_png") and len(wms[pi]) < WM_SAMPLES:
                    wms[pi].append(api.submit(self._parse, prep["wm_png"], f"{pi}_{k}_wm.png"))
                # every image waits for its reads and runs its follow-up reads on its own thread, all images at once
                reads[pi, k] = pages.submit(self._read, k + 1, persons[pi].images[k], prep, parts)

            if prep_pool is None:
                for pi, k in jobs:
                    try:
                        prep = prepare_one(persons[pi].images[k].data)
                    except Exception as e:
                        prep = {"error": f"预处理失败：{e!r}"[:200]}
                    dispatch(pi, k, prep)
            else:
                futs = {prep_pool.submit(prepare_one, persons[pi].images[k].data): (pi, k) for pi, k in jobs}
                for f in cf.as_completed(futs):
                    pi, k = futs[f]
                    try:
                        prep = f.result()
                    except Exception as e:  # worker crashed (e.g. out of memory on a huge image): only this image fails
                        prep = {"error": f"预处理失败：{e!r}"[:200]}
                    dispatch(pi, k, prep)
            prep_s = time.time() - t0
            out, done = [], 0
            for pi, person in enumerate(persons):  # person by person, in submission order
                wm_mds = [f.result() for f in wms[pi] if not f.exception()]
                wm = vote_watermark(wm_mds) if wm_mds else dict(EMPTY_ID)
                per_image = []
                for k, img in enumerate(person.images):
                    entry, state = reads[pi, k].result()
                    per_image.append(self._finish(entry, state, wm) if state else entry)
                    done += 1
                    if progress:
                        progress(done, len(jobs))
                out.append(self._person(person, wm, wm_mds, per_image))
        timing = {"images": len(jobs), "prep_all_done_s": round(prep_s, 1), "total_s": round(time.time() - t0, 1),
                  "img_per_min": round(len(jobs) / max(time.time() - t0, 1e-9) * 60, 1)}
        return {"persons": out, "summary": summarize([e for p in out for e in p["per_image"]]), "timing": timing}

    def _read(self, index, img, prep, parts):
        """All MinerU reads of one image (first reads, then follow-up reads) -> (entry, state). state is None when the
        entry is already final (unreadable, skipped, nothing came back); otherwise _finish extracts it once the
        person's watermark identity is known."""
        entry = {"image_index": index, "image": img.file}
        if "error" in prep:
            entry.update(source={"device": "", "form": "", "page_type": "", "watermark": False, "parts": 0},
                         status={"page": "", "message": "", "detail": prep["error"], "process": "unreadable", "flags": []},
                         identity=dict(EMPTY_ID), tables=[], raw=[])
            return annotate_review(entry), None
        source = {"device": prep["device"], "form": prep["form"], "page_type": "", "watermark": prep["watermark"],
                  "parts": len(parts)}
        if prep["form"] == "skip":
            entry.update(source=source, status={"page": "", "message": "", "detail": "", "process": "skipped", "flags": []},
                         identity=dict(EMPTY_ID), tables=[], raw=[])
            return annotate_review(entry), None
        mds, failed, errors = [], 0, []
        for _, _, fut, _, _ in parts:
            try:
                md = fut.result(); failed += not md.strip(); mds.append(md)
            except Exception as e:
                failed += 1; errors.append(repr(e)[:200]); mds.append("")
        used_std = bool(prep.get("std_parts"))
        if prep.get("pc_page") == "info" and failed < len(parts):
            region, used_std = self._pc_region(parts, mds, img.file)
            prep = {**prep, "pc_region": region}
        single_list = (bool(self.std_model) and prep.get("single_bounds") is not None and len(parts) == 1
                       and detect_page(mds[0], SimpleNamespace(**prep)) == "app_record_list"
                       and not NO_RECORD.search(flat(mds[0])))
        if single_list:
            from .preprocess import single_card_images

            raw, cleaned = single_card_images(parts[0][3], prep["single_bounds"], prep["watermark"])
            parts = [("card1", False, parts[0][2], raw, cleaned)]
            cut = prep["card_cut"]
            if cut.get("top") or cut.get("bottom"):
                retried = self._std_many([(cleaned, f"{img.file}_card1.png")])[0] or ""
                if retried.strip():
                    mds = [retried]
                    failed = 0
                    prep = {**prep, "std_parts": True, "card_cut": dict(cut, top_sent=False, bottom_sent=False, pieces=1)}
                used_std = True
        is_cards = prep["device"] == "phone" and (prep["form"] in ("long", "card") or bool(prep.get("whole_png")) or single_list)
        if is_cards:
            mds = [card_title_first(md) for md in mds]
        if self.std_model and is_cards:
            # a card that breaks the field pattern (a field missing, no date) is read again another way, until one
            # read fits: whole-screen / single-card shots (first read: standard API, fully cleaned) -> standard API raw
            # crop -> Agent API; long-screenshot cards (first read: Agent API, fully cleaned) -> standard API raw ->
            # standard API cleaned
            if prep.get("std_parts"):
                tries = [(self._parse_std, 3, "std_raw"), (self._parse, 4, "agent")]
            else:
                tries = [(self._parse_std, 3, "std_raw"), (self._parse_std, 4, "std_clean")]
            best = {j: (card_score(md), md) for j, md in enumerate(mds)}
            redo = [j for j, md in enumerate(mds) if not fields_ok(md, CARD_VIEW, CARD_FIELDS)]
            for read, slot, tag in tries:
                if not redo:
                    break
                if read == self._parse_std and len(redo) > 1:
                    futs = self._submit_std_batch([(parts[j][slot], f"{img.file}_{parts[j][0]}_{tag}.png") for j in redo])
                else:
                    futs = [self._submit(read, parts[j][slot],
                                         f"{img.file}_{parts[j][0]}_{tag}.png") for j in redo]
                still = []
                for j, f in zip(redo, futs):
                    try:
                        md = card_title_first(f.result())
                    except Exception:
                        still.append(j); continue
                    if card_score(md) > best[j][0]:
                        best[j] = (card_score(md), md)
                        used_std = used_std or read == self._parse_std
                    if not fields_ok(md, CARD_VIEW, CARD_FIELDS):
                        still.append(j)
                redo = still
            if redo and prep.get("whole_png"):
                # some cards of a whole-screen list came back without their body from every read of the cut card
                # (one eval card: vlm / pipeline / Agent, cleaned and raw, all title only) while a read of the
                # whole page shows them: take those cards from one standard API read of the whole page
                page_md = self._std_many([(prep["whole_png"], f"{img.file}_page_cards.png")])[0] or ""
                cur = [best[j][1] for j in range(len(mds))]
                for j in redo:
                    md = card_from_page(cur, j, page_md)
                    if card_score(md) > best[j][0]:
                        best[j] = (card_score(md), md)
                        used_std = True
            for j, (_, md) in best.items():
                if md and not mds[j].strip():
                    failed -= 1
                mds[j] = md
            used_std = self._retry_titles(mds, parts, img.file) or used_std
        mds = [m for m in mds if m] if failed < len(parts) else mds
        n_parts, as_cards = len(parts), single_list
        if prep.get("whole_png"):  # a short page sent as separate cards
            seen = detect_page("\n\n".join(mds), SimpleNamespace(**prep)) if failed < n_parts else "failed"
            # a list only if some card looks like a record card; white cards of another page (医保码: barcode card +
            # menu, its blue 医保码 card was never cut out) go back to whole-page OCR
            as_cards = seen in ("app_record_list", "") and any(is_record_card(md) for md in mds)
        if prep.get("whole_png") and not as_cards:
            # the cards are another page (query failed, 医保码 ...) or none came back: OCR the whole page
            try:
                mds, failed, errors = [self._fallback(prep["whole_png"], f"{img.file}_page.png")], 0, []
                failed = int(not mds[0].strip())
            except Exception as e:
                mds, failed, errors = [], 1, [repr(e)[:200]]
            n_parts, prep = 1, {**prep, "card_cut": {}}
            source["parts"] = 1
            used_std = False
        if (self.std_model and not as_cards and prep["device"] == "phone" and prep["form"] == "short"
                and failed < n_parts):
            view = {k: prep.get(k) for k in ("device", "form", "pc_page", "card_cut", "dash_rows", "value_dashes")}
            joined = "\n\n".join(mds)
            page = detect_page(joined, SimpleNamespace(**view))
            whole_raw = prep.get("whole_png") or (parts[0][3] if len(parts) == 1 else None)
            if page == "app_home" and whole_raw:
                home_id = self._retry_home_identity(joined, view, whole_raw, img.file)
                if home_id:
                    prep = {**prep, "home_id_retry": home_id}
                    used_std = True
            if not prep.get("whole_png") and len(parts) == 1:
                if page in ("app_home", "app_insurance_query"):
                    amounts = self._retry_amounts(page, joined, prep, parts[0][3], img.file)
                    if amounts:
                        prep = {**prep, "amount_retry": amounts}
                        used_std = True
                if page == "app_record_detail" and not fields_ok(joined, view, DETAIL_FIELDS):
                    md = self._std_many([(parts[0][3], f"{img.file}_page_std.png")])[0]
                    if md and fields_ok(md, view, DETAIL_FIELDS):
                        mds, used_std = [md], True
        if prep.get("title_png") and failed < n_parts:
            # 参保查询 / 查询失败 page whose area picker (white on the blue title bar) the whole page lost: OCR the bar
            joined = "\n\n".join(mds)
            if (detect_page(joined, SimpleNamespace(**prep)) in ("app_insurance_query", "app_query_failed")
                    and not region_after_title(clean_md(joined), "参保查询")):
                try:
                    mds = [self._fallback(prep["title_png"], f"{img.file}_title.png")] + mds
                except Exception as e:
                    errors.append(repr(e)[:200])
        if self.keep_markdown:
            entry["markdown"] = mds
        if failed == n_parts:  # nothing came back: say so instead of calling the page "not a data page"
            entry.update(source=source, status={"page": "", "message": "", "detail": "; ".join(errors[:2]),
                                                "process": "ocr_failed", "flags": []},
                         identity=dict(EMPTY_ID), tables=[], raw=[])
            return annotate_review(entry), None
        return entry, {"mds": mds, "prep": prep, "parts": parts, "source": source, "as_cards": as_cards,
                       "failed": failed, "used_std": used_std}

    def _finish(self, entry, state, wm) -> dict:
        """Extract one read image (medins.extract) with the person's watermark identity."""
        mds, prep, parts, source = state["mds"], state["prep"], state["parts"], state["source"]
        as_cards, failed, used_std = state["as_cards"], state["failed"], state["used_std"]
        try:
            view = SimpleNamespace(**{k: prep.get(k) for k in ("device", "form", "pc_page", "watermark", "card_cut", "dash_rows", "value_dashes", "amount_retry", "home_id_retry", "pc_region")})
            if as_cards:
                view.form = "card"  # record-list cards, read like the cards of a long screenshot
            if len(mds) > 1 and view.form in ("long", "card"):
                # Parse each cut card independently so missing fields on card A never merge with card B
                cut = view.card_cut or {}
                card_view = SimpleNamespace(**{**vars(view), "card_cut": {}})
                per_card = [extract(md, card_view, wm) for md in mds if md.strip()]
                rows = [r for ci in per_card for t in ci["tables"] for r in t["rows"]]
                raw = [r for ci in per_card for r in ci["raw"]]
                cflags = set()
                for ci in per_card:
                    cflags.update(ci["status"]["flags"])
                if cut.get("top") or cut.get("bottom"):
                    cflags.add("card_cut")
                    if raw and len(raw) == cut.get("pieces"):
                        if cut.get("top_sent"):
                            raw[0]["_截断"] = True
                        if cut.get("bottom_sent"):
                            raw[-1]["_截断"] = True
                tables = ([{"name": "personal_info",
                            "title": MAPPING["page_types"]["app_record_list"]["title"],
                            "headers": HEADERS, "rows": rows}] if rows else [])
                c_ident = {"name": "", "id_last4": "", "id": ""}
                for ci in per_card:
                    for k in c_ident:
                        c_ident[k] = c_ident[k] or ci["identity"].get(k, "")
                page_st = "ok" if rows else ("no_record" if any(ci["status"]["page"] == "no_record" for ci in per_card) else "ok")
                info = {"page_type": "app_record_list",
                        "status": {"page": page_st, "message": "", "detail": "", "flags": sorted(cflags)},
                        "identity": c_ident, "tables": tables, "raw": raw}
            else:
                info = extract("\n\n".join(mds), view, wm)
        except Exception as e:  # a parser bug on one page must not stop the whole job
            entry.update(source=source, status={"page": "", "message": "", "detail": f"解析出错：{e!r}"[:200],
                                                "process": "error", "flags": []},
                         identity=dict(EMPTY_ID), tables=[], raw=[])
            return annotate_review(entry)
        source["page_type"] = info["page_type"]
        st = info["status"]
        process = "ok" if not failed else "partial"
        if not info["page_type"] and process == "ok":
            process = "unclassified"
        flags = set(st["flags"]) | ({"section_cut"} if any(cut for _, cut, _, _, _ in parts) else set())
        if used_std:
            flags.add("std_api")  # some of this page was read by MinerU's standard API
        entry.update(source=source,
                     status={"page": st["page"], "message": st["message"], "detail": st["detail"], "process": process,
                             "flags": sorted(flags)},
                     identity={"name": info["identity"]["name"], "phone": "", "id_last4": info["identity"]["id_last4"]},
                     tables=info["tables"], raw=info["raw"])
        annotate_review(entry, failed_parts=failed, total_parts=source["parts"])
        entry["_id_shown"] = info["identity"].get("id", "")  # the ID as shown (tables mask it); voting only, removed later
        return entry

    def _person(self, person, wm, wm_mds, per_image) -> dict:
        """One voted identity per person; each page keeps its own raw identity while tables & flags reflect voting."""
        pages = [e for e in per_image if "_id_shown" in e]  # pages that went through extract
        views, ballots = [], []
        for e in pages:
            rows = [dict(zip(t["headers"], r)) for t in e["tables"] for r in t["rows"]]
            views.append({"personal_info": rows, "flags": e["status"]["flags"]})
            # tables show IDs masked (前3***后4); an ID the page shows in full must still vote as unmasked
            shown = e.pop("_id_shown")
            ballots.append({"personal_info": [{**r, "身份证号": shown} if shown and r.get("身份证号") else r for r in rows]})
        voted, votes = person_vote(wm, ballots)
        if not voted.get("name") or not voted.get("id_last4"):
            fb_ballots = [{"personal_info": [{
                "参保人员姓名": (e.get("identity") or {}).get("name", ""),
                "身份证号": (e.get("identity") or {}).get("id_last4", ""),
            }]} for e in pages if any((e.get("identity") or {}).values())]
            if fb_ballots:
                fb_voted, fb_votes = person_vote(dict(EMPTY_ID), fb_ballots)
                for k in ("name", "id_last4"):
                    if not voted.get(k) and fb_voted.get(k):
                        voted[k], votes[k] = fb_voted[k], fb_votes[k]
        for e, v in zip(pages, views):
            apply_vote(v, voted)
            page_ident = e.get("identity") or {}
            page_name = re.sub(r"\s", "", page_ident.get("name", ""))
            page_last4 = re.sub(r"\s", "", page_ident.get("id_last4", ""))
            if ((page_name and voted.get("name") and fill_masked(page_name, voted["name"]) is None)
                    or (page_last4 and voted.get("id_last4") and fill_masked(page_last4, voted["id_last4"]) is None)):
                v["flags"] = sorted(set(v["flags"]) | {"identity_conflict"})
            it = iter(v["personal_info"])
            for t in e["tables"]:
                t["rows"] = [[row[h] for h in t["headers"]] for row in (next(it) for _ in t["rows"])]
            e["status"]["flags"] = v["flags"]
            annotate_review(e)
        for e in per_image:
            if "needs_review" not in e["status"]:
                annotate_review(e)
        out = {"person": {"person_id": person.person_id, "folder": person.folder},
               "identity": voted, "identity_votes": votes, "watermark_identity": wm, "per_image": per_image,
               "page_summary": page_summary(per_image), "summary": summarize(per_image)}
        if self.keep_markdown:
            out["watermark_markdown"] = wm_mds
        return out


def summarize(entries) -> dict:
    return {"total": len(entries),
            "page": dict(Counter(e["status"]["page"] for e in entries if e["status"]["page"])),
            "process": dict(Counter(e["status"]["process"] for e in entries)),
            "needs_review": sum(1 for e in entries if e["status"].get("needs_review"))}


def page_summary(entries) -> str:
    titles = Counter(MAPPING["page_types"].get(e["source"]["page_type"], {}).get("title", "").split("（")[0] or
                     {"skipped": "小图（已跳过）", "unreadable": "无法读取"}.get(e["status"]["process"], "未识别页面")
                     for e in entries)
    regions = []
    for e in entries:
        for t in e["tables"]:
            for row in t["rows"]:
                if row[0] and row[0] not in regions:
                    regions.append(row[0])
    text = f"共 {len(entries)} 张：" + "，".join(f"{k} {v} 张" for k, v in titles.most_common())
    return text + (f"；参保地：{'、'.join(regions)}" if regions else "")


def load_folder(src: Path) -> list[PersonInput]:
    """One person per top-level folder (everything below it, sub-folders and zips included, belongs to that person);
    a zip at the top level is one person named after the zip, unless it holds several top-level folders, then each
    is a person. Images directly in the root form the person "default". The same screenshot delivered twice (a folder
    and its zip) is kept once."""
    import hashlib
    import zipfile
    groups: dict[str, list[ImageInput]] = {}

    def add(rel: str, data: bytes):
        parts = rel.replace("\\", "/").split("/")
        groups.setdefault(parts[0] if len(parts) > 1 else "", []).append(ImageInput(rel, data))

    def zip_names(zf: zipfile.ZipFile):
        for info in zf.infolist():
            name = info.filename
            if not info.flag_bits & 0x800:  # not flagged UTF-8: Windows zips store GBK names
                try:
                    name = name.encode("cp437").decode("gbk")
                except (UnicodeEncodeError, UnicodeDecodeError):
                    pass
            if info.is_dir() or "__MACOSX" in name or Path(name).name.startswith("."):
                continue
            if name.lower().endswith(SUFFIXES):
                yield name, info

    def add_zip(prefix: str, zf: zipfile.ZipFile):
        items = list(zip_names(zf))
        if prefix == "" and any("/" not in n for n, _ in items):  # images loose in the root: the zip is one person
            prefix = src.stem + "/"
        for name, info in items:
            add(prefix + name, zf.read(info))

    if src.suffix.lower() == ".zip":  # top-level folders in the zip = persons
        with zipfile.ZipFile(src) as zf:
            add_zip("", zf)
    else:
        for f in sorted(src.rglob("*")):
            rel = f.relative_to(src).as_posix()
            if f.suffix.lower() in SUFFIXES:
                add(rel, f.read_bytes())
            elif f.suffix.lower() == ".zip":
                with zipfile.ZipFile(f) as zf:
                    add_zip(rel[:-4] + "/", zf)
    persons = []
    for folder, images in groups.items():
        unique, seen = [], set()
        for img in images:
            digest = hashlib.md5(img.data).hexdigest()
            if digest not in seen:
                seen.add(digest); unique.append(img)
        persons.append(PersonInput(folder or "default", folder, unique))
    return persons


def load_manifest(img_dir: Path, manifest: Path) -> list[PersonInput]:
    """Flat image dir + manifest [{"image", "person", "person_folder"}] (the eval set)."""
    groups: dict[str, PersonInput] = {}
    for x in json.loads(manifest.read_text(encoding="utf-8")):
        # person_folder only groups images into one person; it never votes on identity
        p = groups.setdefault(x["person"], PersonInput(x["person"], x.get("person_folder") or x["person"]))
        p.images.append(ImageInput(x["image"], (img_dir / x["image"]).read_bytes()))
    return [groups[k] for k in sorted(groups)]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("source", type=Path)
    ap.add_argument("-o", "--out", type=Path, default=Path("result.json"))
    ap.add_argument("--manifest", type=Path)
    ap.add_argument("--prep-workers", type=int, default=6)
    ap.add_argument("--api-workers", type=int, default=32)
    ap.add_argument("--std-workers", type=int, default=32, help="threads for the MinerU standard API")
    ap.add_argument("--std-model", default="vlm", help="MinerU standard API model for list cards and incomplete reads (vlm / pipeline / none); needs MINERU_TOKEN or ~/.mineru_token")
    ap.add_argument("--keep-markdown", action="store_true")
    a = ap.parse_args()
    persons = load_manifest(a.source, a.manifest) if a.manifest else load_folder(a.source)
    res = Runner(a.prep_workers, a.api_workers, a.keep_markdown, None if a.std_model == "none" else a.std_model,
                 a.std_workers).run(
        persons, progress=lambda d, n: print(f"\r{d}/{n}", end="", flush=True))
    a.out.write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
    print("\n" + json.dumps(res["timing"], ensure_ascii=False), "->", a.out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
