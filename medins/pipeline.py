"""Screenshots grouped by person -> README-schema JSON grouped by person, fast.

    python -m medins.pipeline <folder or .zip> -o result.json [--prep-workers 6] [--api-workers 32]
    python -m medins.pipeline <image dir> -o result.json --manifest eval_manifest.json   # flat dir + person mapping

Scheduling: preprocessing (classify / cut cards / PC sections / watermark cleanup) runs in a process pool; every part
is handed to the MinerU thread pool the moment its image is prepared, so OCR of all images and persons overlaps with
preprocessing. Watermarked images (up to WM_SAMPLES per person) also send their watermark rendered alone.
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
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace

from .extract import HEADERS, MAPPING, clean_md, detect_page, extract, is_record_card, region_after_title, vote_watermark
from .identity import apply_vote, person_vote
from .mineru import MinerUAgent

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
        buf = io.BytesIO(); watermark_image(im).save(buf, "PNG"); wm_png = buf.getvalue()
    whole_png = b""
    if prep.whole is not None:  # short page cut into cards: kept in case the cards are not a record list
        buf = io.BytesIO(); prep.whole.save(buf, "PNG"); whole_png = buf.getvalue()
    title_png = b""
    if prep.title_bar is not None:
        buf = io.BytesIO(); prep.title_bar.save(buf, "PNG"); title_png = buf.getvalue()
    return {"device": prep.device, "form": prep.form, "watermark": prep.watermark, "pc_page": prep.pc_page,
            "card_cut": prep.card_cut, "parts": [(p.name, p.png(), p.cut) for p in prep.parts], "wm_png": wm_png,
            "whole_png": whole_png, "dash_rows": prep.dash_rows, "value_dashes": prep.value_dashes,
            "title_png": title_png}


class Runner:
    def __init__(self, prep_workers: int = 6, api_workers: int = 32, keep_markdown: bool = False):
        self.prep_workers, self.api_workers, self.keep_markdown = prep_workers, api_workers, keep_markdown
        self.local = threading.local()

    def _parse(self, data: bytes, name: str) -> str:
        if not hasattr(self.local, "api"):
            self.local.api = MinerUAgent()  # one HTTP session per thread
        return self.local.api.parse(data, name)

    def run(self, persons: list[PersonInput], progress=None) -> dict:
        t0 = time.time()
        jobs = [(pi, k) for pi, p in enumerate(persons) for k in range(len(p.images))]
        preps, parts, wms = {}, {}, {pi: [] for pi in range(len(persons))}
        with cf.ProcessPoolExecutor(self.prep_workers) as prep_pool, cf.ThreadPoolExecutor(self.api_workers) as api:
            futs = {prep_pool.submit(prepare_one, persons[pi].images[k].data): (pi, k) for pi, k in jobs}
            for f in cf.as_completed(futs):
                pi, k = futs[f]
                try:
                    prep = preps[pi, k] = f.result()
                except Exception as e:  # worker crashed (e.g. out of memory on a huge image): only this image fails
                    prep = preps[pi, k] = {"error": f"预处理失败：{e!r}"[:200]}
                parts[pi, k] = [(name, cut, api.submit(self._parse, png, f"{pi}_{k}_{name}.png"))
                                for name, png, cut in prep.get("parts", [])]
                if prep.get("wm_png") and len(wms[pi]) < WM_SAMPLES:
                    wms[pi].append(api.submit(self._parse, prep["wm_png"], f"{pi}_{k}_wm.png"))
            prep_s = time.time() - t0
            out, done = [], 0
            for pi, person in enumerate(persons):  # person by person, in submission order
                wm_mds = [f.result() for f in wms[pi] if not f.exception()]
                wm = vote_watermark(wm_mds) if wm_mds else dict(EMPTY_ID)
                per_image = []
                for k, img in enumerate(person.images):
                    per_image.append(self._one(k + 1, img, preps[pi, k], parts[pi, k], wm))
                    done += 1
                    if progress:
                        progress(done, len(jobs))
                out.append(self._person(person, wm, wm_mds, per_image))
        timing = {"images": len(jobs), "prep_all_done_s": round(prep_s, 1), "total_s": round(time.time() - t0, 1),
                  "img_per_min": round(len(jobs) / max(time.time() - t0, 1e-9) * 60, 1)}
        return {"persons": out, "summary": summarize([e for p in out for e in p["per_image"]]), "timing": timing}

    def _one(self, index, img, prep, parts, wm) -> dict:
        entry = {"image_index": index, "image": img.file}
        if "error" in prep:
            entry.update(source={"device": "", "form": "", "page_type": "", "watermark": False, "parts": 0},
                         status={"page": "", "message": "", "detail": prep["error"], "process": "unreadable", "flags": []},
                         identity=dict(EMPTY_ID), tables=[], raw=[])
            return entry
        source = {"device": prep["device"], "form": prep["form"], "page_type": "", "watermark": prep["watermark"],
                  "parts": len(parts)}
        if prep["form"] == "skip":
            entry.update(source=source, status={"page": "", "message": "", "detail": "", "process": "skipped", "flags": []},
                         identity=dict(EMPTY_ID), tables=[], raw=[])
            return entry
        mds, failed, errors = [], 0, []
        for _, _, fut in parts:
            try:
                md = fut.result(); failed += not md.strip(); mds.append(md)
            except Exception as e:
                failed += 1; errors.append(repr(e)[:200])
        n_parts, as_cards = len(parts), False
        if prep.get("whole_png"):  # a short page sent as separate cards
            seen = detect_page("\n\n".join(mds), SimpleNamespace(**prep)) if failed < n_parts else "failed"
            # a list only if some card looks like a record card; white cards of another page (医保码: barcode card +
            # menu, its blue 医保码 card was never cut out) go back to whole-page OCR
            as_cards = seen in ("app_record_list", "") and any(is_record_card(md) for md in mds)
        if prep.get("whole_png") and not as_cards:
            # the cards are another page (query failed, 医保码 ...) or none came back: OCR the whole page
            try:
                mds, failed, errors = [self._parse(prep["whole_png"], f"{img.file}_page.png")], 0, []
                failed = int(not mds[0].strip())
            except Exception as e:
                mds, failed, errors = [], 1, [repr(e)[:200]]
            n_parts, prep = 1, {**prep, "card_cut": {}}
            source["parts"] = 1
        if prep.get("title_png") and failed < n_parts:
            # 参保查询 / 查询失败 page whose area picker (white on the blue title bar) the whole page lost: OCR the bar
            joined = "\n\n".join(mds)
            if (detect_page(joined, SimpleNamespace(**prep)) in ("app_insurance_query", "app_query_failed")
                    and not region_after_title(clean_md(joined), "参保查询")):
                try:
                    mds = [self._parse(prep["title_png"], f"{img.file}_title.png")] + mds
                except Exception as e:
                    errors.append(repr(e)[:200])
        if self.keep_markdown:
            entry["markdown"] = mds
        if failed == n_parts:  # nothing came back: say so instead of calling the page "not a data page"
            entry.update(source=source, status={"page": "", "message": "", "detail": "; ".join(errors[:2]),
                                                "process": "ocr_failed", "flags": []},
                         identity=dict(EMPTY_ID), tables=[], raw=[])
            return entry
        try:
            view = SimpleNamespace(**{k: prep.get(k) for k in ("device", "form", "pc_page", "card_cut", "dash_rows", "value_dashes")})
            if as_cards:
                view.form = "card"  # record-list cards, read like the cards of a long screenshot
            info = extract("\n\n".join(mds), view, wm)
        except Exception as e:  # a parser bug on one page must not stop the whole job
            entry.update(source=source, status={"page": "", "message": "", "detail": f"解析出错：{e!r}"[:200],
                                                "process": "error", "flags": []},
                         identity=dict(EMPTY_ID), tables=[], raw=[])
            return entry
        source["page_type"] = info["page_type"]
        st = info["status"]
        process = "ok" if not failed else "partial"
        if not info["page_type"] and process == "ok":
            process = "unclassified"
        flags = set(st["flags"]) | ({"section_cut"} if any(cut for _, cut, _ in parts) else set())
        entry.update(source=source,
                     status={"page": st["page"], "message": st["message"], "detail": st["detail"], "process": process,
                             "flags": sorted(flags)},
                     identity={"name": info["identity"]["name"], "phone": "", "id_last4": info["identity"]["id_last4"]},
                     tables=info["tables"], raw=info["raw"])
        entry["_id_shown"] = info["identity"].get("id", "")  # the ID as shown (tables mask it); voting only, removed later
        return entry

    def _person(self, person, wm, wm_mds, per_image) -> dict:
        """One identity per person (medins.identity), written back to every page: identity, flags, name / ID cells."""
        pages = [e for e in per_image if "_id_shown" in e]  # pages that went through extract
        views, ballots = [], []
        for e in pages:
            rows = [dict(zip(t["headers"], r)) for t in e["tables"] for r in t["rows"]]
            views.append({"personal_info": rows, "flags": e["status"]["flags"]})
            # tables show IDs masked (前3***后4); an ID the page shows in full must still vote as unmasked
            shown = e.pop("_id_shown")
            ballots.append({"personal_info": [{**r, "身份证号": shown} if shown and r.get("身份证号") else r for r in rows]})
        voted, votes = person_vote(wm, ballots)
        for e, v in zip(pages, views):
            apply_vote(v, voted)
            it = iter(v["personal_info"])
            for t in e["tables"]:
                t["rows"] = [[row[h] for h in t["headers"]] for row in (next(it) for _ in t["rows"])]
            e["identity"], e["status"]["flags"] = dict(voted), v["flags"]
        out = {"person": {"person_id": person.person_id, "folder": person.folder},
               "identity": voted, "identity_votes": votes, "watermark_identity": wm, "per_image": per_image,
               "page_summary": page_summary(per_image), "summary": summarize(per_image)}
        if self.keep_markdown:
            out["watermark_markdown"] = wm_mds
        return out


def summarize(entries) -> dict:
    return {"total": len(entries),
            "page": dict(Counter(e["status"]["page"] for e in entries if e["status"]["page"])),
            "process": dict(Counter(e["status"]["process"] for e in entries))}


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
    ap.add_argument("--keep-markdown", action="store_true")
    a = ap.parse_args()
    persons = load_manifest(a.source, a.manifest) if a.manifest else load_folder(a.source)
    res = Runner(a.prep_workers, a.api_workers, a.keep_markdown).run(
        persons, progress=lambda d, n: print(f"\r{d}/{n}", end="", flush=True))
    a.out.write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
    print("\n" + json.dumps(res["timing"], ensure_ascii=False), "->", a.out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
