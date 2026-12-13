"""MinerU lightweight Agent API client (no token, pipeline backend). MinerU returns Markdown (tables inside it as
HTML <table>); turning that into our JSON is medins.extract's job, not MinerU's.

    md = MinerUAgent().parse(png_bytes, "card1.png")

Flow per file: POST /file (JSON reply: upload URL + task id) -> PUT the bytes -> poll GET /{task_id} (JSON reply:
state) until done -> download the Markdown.

Rate limiting: under high concurrency the API answers some requests with HTTP 429 / 5xx or a body that is not JSON
(an error page). That is a "slow down", not a failure of the file:
  - all threads of one API share one cooldown: when any request is throttled, all threads of that API wait it out
    before their next request (instead of 32 threads retrying into the limit at once); the Agent API and the
    standard API are separate services and keep separate cooldowns;
  - each throttled request is retried on its own (a failed poll re-polls the same task, it does not re-upload);
  - backoff grows 2, 4, 8 ... up to 60 s with jitter, for at most THROTTLE_RETRIES tries per request;
  - errors keep the HTTP status and the start of the body, so a failure says what MinerU answered.
"""
from __future__ import annotations

import random
import threading
import time

import requests

BASE = "https://mineru.net/api/v1/agent/parse"
THROTTLE_RETRIES = 10
MAX_BACKOFF = 60.0
MAX_BATCH = 50


def _poll_delay(base: float, step: int) -> float:
    """Progressive polling: shorter initial waits for fast cards, tapering up to base."""
    if base <= 0:
        return 0.0
    factor = 0.35 if step == 0 else (0.65 if step == 1 else 1.0)
    return base * factor


class MinerUError(RuntimeError):
    pass


class Throttled(MinerUError):
    pass


class _Cooldown:
    """A pause shared by all threads that call one API (the Agent API and the standard API each have their own:
    a 429 from one must not stall the other)."""

    def __init__(self):
        self.lock = threading.Lock()
        self.until = 0.0

    def wait(self):
        delay = self.until - time.time()
        if delay > 0:
            time.sleep(delay + random.random())

    def push(self, seconds: float):
        with self.lock:
            self.until = max(self.until, time.time() + seconds)


class MinerUAgent:
    cooldown = _Cooldown()  # shared by every Agent API thread

    def __init__(self, base: str = BASE, retries: int = 3, task_timeout: float = 300, poll: float = 1.5):
        """retries: whole-file retries (task failed / timed out / network); throttling is retried separately."""
        self.base, self.retries, self.task_timeout, self.poll = base, retries, task_timeout, poll
        self.session = requests.Session()

    def parse(self, data: bytes, name: str) -> str:
        err = None
        for attempt in range(self.retries + 1):
            try:
                return self._parse_once(data, name)
            except Exception as e:
                err = e
                if attempt < self.retries:
                    time.sleep(min(30, 2 ** attempt) + random.random())
        raise MinerUError(f"{name}: {err!r}"[:300])

    def _request(self, method: str, url: str, want_json: bool = True, session=None, **kw):
        """One HTTP request, retried while MinerU throttles it."""
        for attempt in range(THROTTLE_RETRIES):
            self.cooldown.wait()
            try:
                r = (session or self.session).request(method, url, **kw)
                if r.status_code == 429 or r.status_code >= 500:
                    raise Throttled(f"HTTP {r.status_code}: {r.text[:80]!r}")
                r.raise_for_status()
                if not want_json:
                    return r
                try:
                    return r.json()
                except ValueError:
                    raise Throttled(f"HTTP {r.status_code}, not JSON: {r.text[:80]!r}")
            except (Throttled, requests.ConnectionError, requests.Timeout) as e:
                backoff = min(MAX_BACKOFF, 2 ** (attempt + 1)) * (0.5 + random.random() / 2)
                self.cooldown.push(backoff)
                last = e
        raise Throttled(f"{method} gave up after {THROTTLE_RETRIES} tries: {last}")

    def _parse_once(self, data: bytes, name: str) -> str:
        r = self._request("POST", f"{self.base}/file", json={"file_name": name, "language": "ch", "enable_table": True},
                          timeout=60)
        if r.get("code") != 0:
            raise MinerUError(f"submit {r.get('code')} {r.get('msg')}")
        task = r["data"]
        self._request("PUT", task["file_url"], want_json=False, data=data, timeout=120)
        t0 = time.time()
        step = 0
        while True:
            time.sleep(_poll_delay(self.poll, step))
            step += 1
            state = self._request("GET", f"{self.base}/{task['task_id']}", timeout=60).get("data") or {}
            if state.get("state") == "done":
                return self._request("GET", state["markdown_url"], want_json=False, timeout=60).text
            if state.get("state") == "failed":
                raise MinerUError(f"task failed: {state.get('err_msg', '')}")
            if time.time() - t0 > self.task_timeout:
                raise MinerUError("task timeout")


STANDARD = "https://mineru.net/api/v4"


def load_token() -> str:
    """MINERU_TOKEN, else the file ~/.mineru_token (kept out of the repository)."""
    import os
    from pathlib import Path
    token = os.environ.get("MINERU_TOKEN", "").strip()
    path = Path.home() / ".mineru_token"
    if not token and path.exists():
        token = path.read_text(encoding="utf-8").strip()
    if not token:
        raise MinerUError("standard API needs a token: set MINERU_TOKEN or write it to ~/.mineru_token")
    return token


class MinerUStandard(MinerUAgent):
    """MinerU standard (precise) API, token required; same parse(data, name) -> Markdown as MinerUAgent.

    model: "pipeline" (MinerU default) or "vlm". Flow per file: POST /file-urls/batch (one file) -> PUT the bytes to the
    signed URL -> poll GET /extract-results/batch/{id} -> download the result zip and read its .md.
    """
    cooldown = _Cooldown()  # its own: standard API throttling does not pause the Agent API
    _transfer_sem = threading.BoundedSemaphore(8)  # cap concurrent unsigned uploads/downloads across all threads
    _retry_sem = threading.BoundedSemaphore(4)  # cap concurrent individual fallback retries across all batches

    def __init__(self, model: str = "pipeline", token: str | None = None, retries: int = 3, task_timeout: float = 600,
                 poll: float = 3.0):
        super().__init__(base=STANDARD, retries=retries, task_timeout=task_timeout, poll=poll)
        self.model = model
        self.session.headers["Authorization"] = f"Bearer {token or load_token()}"
        self.plain = requests.Session()  # signed upload / download URLs must not carry the token

    def _plain_request(self, method: str, url: str, **kw):
        """Thread-safe unsigned request bounded by the shared transfer semaphore."""
        with self._transfer_sem:
            if type(self.plain) is requests.Session:
                with requests.Session() as s:
                    return self._request(method, url, want_json=False, session=s, **kw)
            return self._request(method, url, want_json=False, session=self.plain, **kw)

    def _download_zip_md(self, url: str) -> str:
        import io
        import zipfile
        z = self._plain_request("GET", url, timeout=120)
        with zipfile.ZipFile(io.BytesIO(z.content)) as zf:
            md = next((n for n in zf.namelist() if n.endswith(".md")), None)
            return zf.read(md).decode("utf-8") if md else ""

    def _parse_once(self, data: bytes, name: str, session=None) -> str:
        req = session or self.session
        body = {"files": [{"name": name}], "model_version": self.model, "enable_table": True, "language": "ch",
                "enable_formula": False}
        r = self._request("POST", f"{self.base}/file-urls/batch", json=body, session=req, timeout=60)
        if r.get("code") != 0:
            raise MinerUError(f"submit {r.get('code')} {r.get('msg')}")
        batch, url = r["data"]["batch_id"], r["data"]["file_urls"][0]
        self._plain_request("PUT", url, data=data, timeout=120)
        t0 = time.monotonic()
        step = 0
        while True:
            time.sleep(_poll_delay(self.poll, step))
            step += 1
            g = self._request("GET", f"{self.base}/extract-results/batch/{batch}", session=req, timeout=60)
            if g.get("code") not in (None, 0):
                raise MinerUError(f"poll {g.get('code')} {g.get('msg')}")
            items = (g.get("data") or {}).get("extract_result") or []
            state = items[0] if items else {}
            if state.get("state") == "done":
                if not state.get("full_zip_url"):
                    raise MinerUError("task done without full_zip_url")
                return self._download_zip_md(state["full_zip_url"])
            if state.get("state") == "failed":
                raise MinerUError(f"task failed: {state.get('err_msg', '')}")
            if time.monotonic() - t0 > self.task_timeout:
                raise MinerUError("task timeout")

    def _parse_batch_once(self, items: list[tuple[bytes, str]]) -> list[str | None]:
        import concurrent.futures as cf
        n = len(items)
        body = {"files": [{"name": name, "data_id": str(i)} for i, (_, name) in enumerate(items)],
                "model_version": self.model, "enable_table": True, "language": "ch", "enable_formula": False}
        r = self._request("POST", f"{self.base}/file-urls/batch", json=body, timeout=60)
        if r.get("code") != 0:
            raise MinerUError(f"submit {r.get('code')} {r.get('msg')}")
        data_obj = r.get("data") or {}
        batch, urls = data_obj.get("batch_id"), data_obj.get("file_urls") or []
        if not batch or len(urls) != n:
            raise MinerUError(f"batch submit mismatch: expected {n} urls, got {len(urls)}")

        failed: set[int] = set()
        with cf.ThreadPoolExecutor(max_workers=min(4, n)) as pool:
            futs = {pool.submit(self._plain_request, "PUT", url, data=data, timeout=120): i
                    for i, ((data, _), url) in enumerate(zip(items, urls))}
            for f in cf.as_completed(futs):
                try:
                    f.result()
                except Exception:
                    failed.add(futs[f])
        if len(failed) == n:
            return [None] * n

        name_counts: dict[str, int] = {}
        for _, name in items:
            name_counts[name] = name_counts.get(name, 0) + 1
        unique_names = {name: i for i, (_, name) in enumerate(items) if name_counts[name] == 1}

        id_map = {str(i): i for i in range(n)}
        done_urls: dict[int, str] = {}
        t0 = time.monotonic()
        step = 0
        while len(done_urls) + len(failed) < n:
            time.sleep(_poll_delay(self.poll, step))
            step += 1
            try:
                g = self._request("GET", f"{self.base}/extract-results/batch/{batch}", timeout=60)
                if not isinstance(g, dict):
                    raise MinerUError("poll response not dict")
                if g.get("code") not in (None, 0):
                    raise MinerUError(f"poll {g.get('code')} {g.get('msg')}")
                data_field = g.get("data")
                if data_field is None:
                    results = []
                elif isinstance(data_field, dict):
                    raw_res = data_field.get("extract_result")
                    if raw_res is None:
                        results = []
                    elif isinstance(raw_res, list):
                        results = raw_res
                    else:
                        raise MinerUError("extract_result not list")
                else:
                    raise MinerUError("poll data not dict")
            except Exception:
                if done_urls:
                    break  # preserve already-completed items; unresolved ones will retry individually
                raise
            matched: list[tuple[int, dict]] = []
            # Pass 1: exact submitted data_id only (reject non-canonical aliases like "00")
            unmatched_no_id: list[dict] = []
            for state in results:
                if not isinstance(state, dict):
                    continue
                did = state.get("data_id")
                if did is not None and str(did) != "":
                    if isinstance(did, (str, int)) and not isinstance(did, bool):
                        key = str(did)
                        if key in id_map:
                            matched.append((id_map[key], state))
                else:
                    unmatched_no_id.append(state)
            # Pass 2: unique file_name for entries without data_id
            claimed = {idx for idx, _ in matched}
            for state in unmatched_no_id:
                fname = state.get("file_name")
                if isinstance(fname, str) and fname in unique_names and unique_names[fname] not in claimed:
                    idx = unique_names[fname]
                    matched.append((idx, state))
                    claimed.add(idx)
            for idx, state in matched:
                if idx in done_urls or idx in failed:
                    continue
                st = state.get("state")
                if st == "done":
                    zip_url = state.get("full_zip_url")
                    if isinstance(zip_url, str) and zip_url:
                        done_urls[idx] = zip_url
                    else:
                        failed.add(idx)
                elif st == "failed":
                    failed.add(idx)
            if time.monotonic() - t0 > self.task_timeout:
                break

        out: list[str | None] = [None] * n
        if done_urls:
            with cf.ThreadPoolExecutor(max_workers=min(4, len(done_urls))) as pool:
                futs = {pool.submit(self._download_zip_md, url): idx for idx, url in done_urls.items()}
                for f in cf.as_completed(futs):
                    try:
                        out[futs[f]] = f.result()
                    except Exception:
                        out[futs[f]] = None
        return out

    def parse_batch(self, items: list[tuple[bytes, str]]) -> list[str | None]:
        """Submit multiple images in one /file-urls/batch request, retrying only failed items within retry budget."""
        import concurrent.futures as cf
        if not items:
            return []
        if len(items) == 1:
            try:
                return [self.parse(*items[0])]
            except Exception:
                return [None]
        max_attempts = self.retries + 1
        out: list[str | None] = []
        for start in range(0, len(items), MAX_BATCH):
            chunk = items[start:start + MAX_BATCH]
            chunk_out: list[str | None] | None = None
            attempts_used = 0
            for attempt in range(max_attempts):
                attempts_used += 1
                try:
                    chunk_out = self._parse_batch_once(chunk)
                    break
                except Exception:
                    if attempt < self.retries:
                        time.sleep(min(30, 2 ** attempt) + random.random())
            if chunk_out is None:
                out.extend([None] * len(chunk))
                continue
            remaining = max_attempts - attempts_used
            missing = [i for i, md in enumerate(chunk_out) if md is None]
            if missing and remaining > 0:
                parallel = len(missing) > 1 and type(self.session) is requests.Session

                def retry_one(idx: int) -> tuple[int, str | None]:
                    data, name = chunk[idx]
                    for r in range(remaining):
                        try:
                            time.sleep(min(30, 2 ** (attempts_used - 1 + r)) + random.random())
                            with self._retry_sem:
                                if parallel:
                                    with requests.Session() as s:
                                        s.headers.update(self.session.headers)
                                        return idx, self._parse_once(data, name, session=s)
                                return idx, self._parse_once(data, name)
                        except Exception:
                            pass
                    return idx, None

                if len(missing) == 1:
                    idx, md = retry_one(missing[0])
                    chunk_out[idx] = md
                else:
                    with cf.ThreadPoolExecutor(max_workers=min(4, len(missing))) as pool:
                        for idx, md in pool.map(retry_one, missing):
                            chunk_out[idx] = md
            out.extend(chunk_out)
        return out
