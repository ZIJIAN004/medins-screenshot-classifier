"""One job: screenshots grouped by person -> output JSON grouped by person.

    result = run([PersonInput("p1", "张三", "13800000000", [ImageInput("a.jpg", data), ...]), ...])

Per image: decode -> prepare (classify / split / watermark cleanup) -> every part to MinerU (shared thread pool, so
parts of all images and persons run concurrently) -> join the parts' Markdown -> extract.
Per person: up to WM_SAMPLES watermarked images also get their watermark rendered alone and OCR'd; the votes give
identity.name / phone / id_last4 for images whose page body does not show them.

CLI (local batch, same output as the API):
    python -m medins.pipeline <folder or .zip> [-o result.json] [--workers 8]
    folder layout: one sub-folder per person, named "姓名" or "姓名-手机号"; images directly in the root form one person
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

from PIL import Image

from .extract import MAPPING, extract, vote_watermark
from .mineru import MinerUAgent
from .preprocess import prepare, watermark_image

WM_SAMPLES = 3
SUFFIXES = (".jpg", ".jpeg", ".png", ".webp", ".bmp")


@dataclass
class ImageInput:
    file: str
    data: bytes


@dataclass
class PersonInput:
    person_id: str
    name: str = ""
    phone: str = ""
    images: list[ImageInput] = field(default_factory=list)


def masked_match(shown: str, full: str) -> bool:
    """"张*丰" matches "张三丰"; empty never conflicts."""
    if not shown or not full or len(shown) != len(full):
        return not shown or not full or "*" not in shown and shown == full
    return all(a == "*" or a == b for a, b in zip(shown, full))


class Runner:
    def __init__(self, api: MinerUAgent | None = None, workers: int = 8, keep_markdown: bool = False):
        self.api = api or MinerUAgent()
        self.keep_markdown = keep_markdown
        self.pool = cf.ThreadPoolExecutor(workers, thread_name_prefix="mineru")

    def ocr(self, name: str, image: Image.Image) -> cf.Future:
        buf = io.BytesIO()
        image.save(buf, "PNG")
        return self.pool.submit(self.api.parse, buf.getvalue(), name)

    def run(self, persons: list[PersonInput], progress=None) -> dict:
        total = sum(len(p.images) for p in persons)
        done = [0]
        lock = threading.Lock()

        def tick():
            with lock:
                done[0] += 1
                if progress:
                    progress(done[0], total)

        staged = []  # (person, [(image_input, prep or error, [part futures])], [watermark futures])
        for person in persons:
            items, wm_futs = [], []
            for k, img in enumerate(person.images):
                try:
                    with Image.open(io.BytesIO(img.data)) as im:
                        im = im.convert("RGB")
                    prep = prepare(im)
                except Exception as e:  # not an image / truncated file
                    items.append((img, f"无法读取图片：{e!r}"[:200], [])); continue
                futs = [(part, self.ocr(f"{k}_{part.name}.png", part.image)) for part in prep.parts]
                if prep.watermark and len(wm_futs) < WM_SAMPLES:
                    wm_futs.append(self.ocr(f"{k}_wm.png", watermark_image(im)))
                items.append((img, prep, futs))
            staged.append((person, items, wm_futs))

        out_persons = []
        for person, items, wm_futs in staged:
            wm_mds = [f.result() for f in wm_futs if not f.exception()]
            wm = vote_watermark(wm_mds) if wm_mds else {"name": "", "phone": "", "id_last4": ""}
            per_image = [self._one(k, img, prep, futs, wm, person, tick) for k, (img, prep, futs) in enumerate(items, 1)]
            out_persons.append(self._person(person, wm, per_image))
        return {"persons": out_persons, "summary": summarize([e for p in out_persons for e in p["per_image"]])}

    def _one(self, index, img, prep, futs, wm, person, tick) -> dict:
        entry = {"image_index": index, "file": img.file}
        try:
            if isinstance(prep, str):
                entry.update(source={"device": "", "form": "", "page_type": "", "watermark": False, "parts": 0},
                             status={"page": "", "message": "", "detail": prep, "process": "unreadable", "flags": []},
                             identity={"name": "", "phone": "", "id_last4": ""}, tables=[], raw=[])
                return entry
            mds, failed = [], 0
            for part, fut in futs:
                try:
                    md = fut.result()
                    failed += not md.strip()
                    mds.append(md)
                except Exception:
                    failed += 1
            source = {"device": prep.device, "form": prep.form, "page_type": "", "watermark": prep.watermark,
                      "parts": len(futs)}
            if prep.form == "skip":
                entry.update(source=source, status={"page": "", "message": "", "detail": "", "process": "skipped", "flags": []},
                             identity={"name": "", "phone": "", "id_last4": ""}, tables=[], raw=[])
                return entry
            info = extract("\n\n".join(mds), prep, wm)
            source["page_type"] = info["page_type"]
            st = info["status"]
            process = "ok" if not failed else ("ocr_failed" if failed == len(futs) else "partial")
            if not info["page_type"] and process == "ok":
                process = "unclassified"
            flags = list(st["flags"])
            if any(p.cut for p, _ in futs):
                flags.append("section_cut")
            ident = {"name": info["identity"]["name"], "phone": "", "id_last4": info["identity"]["id_last4"]}
            from_wm = False
            for key in ("name", "phone", "id_last4"):
                if not ident[key] and wm.get(key):
                    ident[key], from_wm = wm[key], True
            if from_wm:
                flags.append("from_watermark")
            body, shown = info["identity"], ident
            if (body["id_last4"] and wm.get("id_last4") and body["id_last4"] != wm["id_last4"]) or \
               (body["name"] and wm.get("name") and not masked_match(body["name"], wm["name"])) or \
               (person.name and shown["name"] and not masked_match(shown["name"], person.name)) or \
               (person.phone and shown["phone"] and shown["phone"] != person.phone):
                flags.append("identity_conflict")
            entry.update(source=source,
                         status={"page": st["page"], "message": st["message"], "detail": st["detail"], "process": process,
                                 "flags": sorted(set(flags))},
                         identity=ident, tables=info["tables"], raw=info["raw"])
            if self.keep_markdown:
                entry["markdown"] = mds
            return entry
        finally:
            tick()

    def _person(self, person, wm, per_image) -> dict:
        return {"person": {"person_id": person.person_id, "name": person.name, "phone": person.phone},
                "watermark_identity": wm, "per_image": per_image, "page_summary": page_summary(per_image),
                "summary": summarize(per_image)}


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


PERSON_DIR = re.compile(r"^(?P<name>[^-_\s(（]+)(?:[-_\s](?P<phone>1[3-9]\d{9}))?")


def person_from_folder(folder: str) -> tuple[str, str]:
    m = PERSON_DIR.match(folder)
    return (m.group("name"), m.group("phone") or "") if m else (folder, "")


def load_folder(src: Path) -> list[PersonInput]:
    """Group images by the folder that directly contains them (zip files inside are opened too)."""
    import zipfile
    groups: dict[str, list[ImageInput]] = {}

    def add(rel: str, data: bytes):
        parts = rel.replace("\\", "/").split("/")
        groups.setdefault(parts[-2] if len(parts) > 1 else "", []).append(ImageInput(rel, data))

    def add_zip(prefix: str, zf: zipfile.ZipFile):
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
                add(prefix + name, zf.read(info))

    if src.suffix.lower() == ".zip":
        with zipfile.ZipFile(src) as zf:
            add_zip("", zf)
    else:
        for p in sorted(src.rglob("*")):
            rel = p.relative_to(src).as_posix()
            if p.suffix.lower() in SUFFIXES:
                add(rel, p.read_bytes())
            elif p.suffix.lower() == ".zip":
                with zipfile.ZipFile(p) as zf:
                    add_zip(rel[:-4] + "/", zf)
    persons = []
    for folder, images in groups.items():
        name, phone = person_from_folder(folder) if folder else ("", "")
        persons.append(PersonInput(folder or "default", name, phone, images))
    return persons


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("source", type=Path)
    ap.add_argument("-o", "--out", type=Path, default=Path("result.json"))
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--keep-markdown", action="store_true", help="also put MinerU's Markdown of every part in the output")
    a = ap.parse_args()
    persons = load_folder(a.source)
    t0 = time.time()
    res = Runner(workers=a.workers, keep_markdown=a.keep_markdown).run(persons, progress=lambda d, n: print(f"\r{d}/{n}", end="", flush=True))
    a.out.write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"\n{sum(len(p.images) for p in persons)} images, {len(persons)} persons, {time.time() - t0:.0f}s -> {a.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
