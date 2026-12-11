"""MinerU lightweight Agent API client (no token, pipeline backend, returns Markdown).

    md = MinerUAgent().parse(png_bytes, "card1.png")

Flow per file: POST /file (get an upload URL + task id) -> PUT the bytes -> poll GET /{task_id} until done -> fetch the
Markdown. Submission errors, rate limits and network errors are retried with exponential backoff and jitter.
"""
from __future__ import annotations

import random
import time

import requests

BASE = "https://mineru.net/api/v1/agent/parse"


class MinerUError(RuntimeError):
    pass


class MinerUAgent:
    def __init__(self, base: str = BASE, retries: int = 5, task_timeout: float = 300, poll: float = 1.5):
        self.base, self.retries, self.task_timeout, self.poll = base, retries, task_timeout, poll
        self.session = requests.Session()

    def parse(self, data: bytes, name: str) -> str:
        err = None
        for attempt in range(self.retries + 1):
            try:
                return self._parse_once(data, name)
            except Exception as e:  # rate limit / network / task failure: back off, then retry
                err = e
                if attempt < self.retries:
                    time.sleep(min(30, 2 ** attempt) + random.random())
        raise MinerUError(f"{name}: {err!r}"[:300])

    def _parse_once(self, data: bytes, name: str) -> str:
        r = self.session.post(f"{self.base}/file", json={"file_name": name, "language": "ch", "enable_table": True},
                              timeout=60).json()
        if r.get("code") != 0:
            raise MinerUError(f"submit {r.get('code')} {r.get('msg')}")
        task = r["data"]
        self.session.put(task["file_url"], data=data, timeout=120).raise_for_status()
        t0 = time.time()
        while True:
            time.sleep(self.poll)
            state = self.session.get(f"{self.base}/{task['task_id']}", timeout=60).json()["data"]
            if state.get("state") == "done":
                return self.session.get(state["markdown_url"], timeout=60).text
            if state.get("state") == "failed":
                raise MinerUError(f"task failed: {state.get('err_msg', '')}")
            if time.time() - t0 > self.task_timeout:
                raise MinerUError("task timeout")
