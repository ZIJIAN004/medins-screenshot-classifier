"""MinerU lightweight Agent API client (no token, pipeline backend). MinerU returns Markdown (tables inside it as
HTML <table>); turning that into our JSON is medins.extract's job, not MinerU's.

    md = MinerUAgent().parse(png_bytes, "card1.png")

Flow per file: POST /file (JSON reply: upload URL + task id) -> PUT the bytes -> poll GET /{task_id} (JSON reply:
state) until done -> download the Markdown.

Rate limiting: under high concurrency the API answers some requests with HTTP 429 / 5xx or a body that is not JSON
(an error page). That is a "slow down", not a failure of the file:
  - every thread shares one cooldown: when any request is throttled, all threads wait it out before their next
    request (instead of 32 threads retrying into the limit at once);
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


class MinerUError(RuntimeError):
    pass


class Throttled(MinerUError):
    pass


class _Cooldown:
    """Process-wide pause shared by all threads."""
    lock = threading.Lock()
    until = 0.0

    @classmethod
    def wait(cls):
        delay = cls.until - time.time()
        if delay > 0:
            time.sleep(delay + random.random())

    @classmethod
    def push(cls, seconds: float):
        with cls.lock:
            cls.until = max(cls.until, time.time() + seconds)


class MinerUAgent:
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

    def _request(self, method: str, url: str, want_json: bool = True, **kw):
        """One HTTP request, retried while MinerU throttles it."""
        for attempt in range(THROTTLE_RETRIES):
            _Cooldown.wait()
            try:
                r = self.session.request(method, url, **kw)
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
                _Cooldown.push(backoff)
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
        while True:
            time.sleep(self.poll)
            state = self._request("GET", f"{self.base}/{task['task_id']}", timeout=60).get("data") or {}
            if state.get("state") == "done":
                return self._request("GET", state["markdown_url"], want_json=False, timeout=60).text
            if state.get("state") == "failed":
                raise MinerUError(f"task failed: {state.get('err_msg', '')}")
            if time.time() - t0 > self.task_timeout:
                raise MinerUError("task timeout")
