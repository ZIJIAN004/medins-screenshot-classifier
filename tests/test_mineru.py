"""MinerU client retry behaviour with a fake HTTP session (no network)."""
import pytest

from medins import mineru


class Resp:
    def __init__(self, status=200, body=None, text="", content=b""):
        self.status_code, self.body, self.text, self.content = status, body, text, content

    def json(self):
        if self.body is None:
            raise ValueError("not json")
        return self.body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise mineru.requests.HTTPError(str(self.status_code))


class FakeSession:
    def __init__(self, script):
        self.script, self.calls = script, []

    def request(self, method, url, **kw):
        self.calls.append((method, url))
        return self.script[(method, url.split("/")[-1])].pop(0)


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr(mineru.time, "sleep", lambda s: None)
    mineru.MinerUAgent.cooldown.until = 0.0
    mineru.MinerUStandard.cooldown.until = 0.0


def agent(script):
    a = mineru.MinerUAgent(base="https://x/agent", poll=0)
    a.session = FakeSession(script)
    return a


def ok_submit():
    return Resp(body={"code": 0, "data": {"file_url": "https://oss/up", "task_id": "t1"}})


def test_throttled_requests_retry_without_reupload():
    a = agent({
        ("POST", "file"): [Resp(200, None, "<html>busy</html>"), Resp(429, None, "slow down"), ok_submit()],
        ("PUT", "up"): [Resp()],
        ("GET", "t1"): [Resp(502, None, "bad gateway"), Resp(body={"data": {"state": "running"}}),
                        Resp(body={"data": {"state": "done", "markdown_url": "https://oss/md"}})],
        ("GET", "md"): [Resp(text="## ok")],
    })
    assert a.parse(b"png", "a.png") == "## ok"
    assert [c[0] for c in a.session.calls].count("PUT") == 1  # throttled polls re-poll, never re-upload


def test_gives_up_with_what_mineru_said():
    a = agent({("POST", "file"): [Resp(200, None, "<html>busy</html>") for _ in range(100)]})
    a.retries = 0
    with pytest.raises(mineru.MinerUError, match="not JSON"):
        a.parse(b"png", "a.png")


def test_each_api_has_its_own_cooldown():
    mineru.MinerUAgent.cooldown.push(60)
    assert mineru.MinerUStandard.cooldown.until == 0.0


def _zip_md(text: str) -> bytes:
    import io
    import zipfile
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("full.md", text.encode("utf-8"))
    return buf.getvalue()


def test_standard_parse_batch_submits_once_and_maps_out_of_order():
    s = mineru.MinerUStandard(model="vlm", token="tok", poll=0, retries=0)
    s.session = FakeSession({
        ("POST", "batch"): [Resp(body={"code": 0, "data": {
            "batch_id": "b1", "file_urls": ["https://oss/u0", "https://oss/u1"]}})],
        ("GET", "b1"): [
            Resp(body={"data": {"extract_result": [
                {"data_id": "1", "state": "done", "full_zip_url": "https://oss/z1"},
                {"data_id": "0", "state": "running"},
            ]}}),
            Resp(body={"data": {"extract_result": [
                {"data_id": "1", "state": "done", "full_zip_url": "https://oss/z1"},
                {"data_id": "0", "state": "done", "full_zip_url": "https://oss/z0"},
            ]}}),
        ],
    })
    s.plain = FakeSession({
        ("PUT", "u0"): [Resp()],
        ("PUT", "u1"): [Resp()],
        ("GET", "z0"): [Resp(content=_zip_md("## card0"))],
        ("GET", "z1"): [Resp(content=_zip_md("## card1"))],
    })
    assert s.parse_batch([(b"p0", "c0.png"), (b"p1", "c1.png")]) == ["## card0", "## card1"]
    assert [c[0] for c in s.session.calls].count("POST") == 1


def test_standard_parse_batch_retries_only_failed_item():
    s = mineru.MinerUStandard(model="vlm", token="tok", poll=0, retries=1)
    s.session = FakeSession({
        ("POST", "batch"): [
            Resp(body={"code": 0, "data": {
                "batch_id": "b1", "file_urls": ["https://oss/u0", "https://oss/u1"]}}),
            Resp(body={"code": 0, "data": {
                "batch_id": "b2", "file_urls": ["https://oss/u1_retry"]}}),
        ],
        ("GET", "b1"): [Resp(body={"data": {"extract_result": [
            {"data_id": "0", "state": "done", "full_zip_url": "https://oss/z0"},
            {"data_id": "1", "state": "failed", "err_msg": "oops"},
        ]}})],
        ("GET", "b2"): [Resp(body={"data": {"extract_result": [
            {"state": "done", "full_zip_url": "https://oss/z1_retry"},
        ]}})],
    })
    s.plain = FakeSession({
        ("PUT", "u0"): [Resp()],
        ("PUT", "u1"): [Resp()],
        ("PUT", "u1_retry"): [Resp()],
        ("GET", "z0"): [Resp(content=_zip_md("## ok0"))],
        ("GET", "z1_retry"): [Resp(content=_zip_md("## ok1"))],
    })
    assert s.parse_batch([(b"p0", "c0.png"), (b"p1", "c1.png")]) == ["## ok0", "## ok1"]
    assert [c[1] for c in s.plain.calls if c[0] == "PUT"].count("https://oss/u0") == 1


def test_progressive_poll_delay():
    assert mineru._poll_delay(0, 0) == 0.0
    assert mineru._poll_delay(3.0, 0) < mineru._poll_delay(3.0, 1) < mineru._poll_delay(3.0, 2)
    assert mineru._poll_delay(3.0, 2) == 3.0
    assert mineru._poll_delay(3.0, 5) == 3.0


def test_batch_never_falls_back_to_position_on_missing_or_unknown_id():
    """P1-1 regression: missing, unknown, or non-canonical IDs like '00' must not steal slot 0."""
    s = mineru.MinerUStandard(model="vlm", token="tok", poll=0, retries=0, task_timeout=0)
    s.session = FakeSession({
        ("POST", "batch"): [Resp(body={"code": 0, "data": {
            "batch_id": "b1", "file_urls": ["https://oss/u0", "https://oss/u1"]}})],
        ("GET", "b1"): [Resp(body={"data": {"extract_result": [
            {"state": "done", "full_zip_url": "https://oss/z_mystery"},
            {"data_id": "00", "state": "done", "full_zip_url": "https://oss/z_alias"},
            {"data_id": "99", "state": "done", "full_zip_url": "https://oss/z_unknown"},
            {"data_id": "0", "state": "done", "full_zip_url": "https://oss/z0"},
        ]}})],
    })
    s.plain = FakeSession({
        ("PUT", "u0"): [Resp()],
        ("PUT", "u1"): [Resp()],
        ("GET", "z0"): [Resp(content=_zip_md("## cardA"))],
    })
    assert s.parse_batch([(b"p0", "dup.png"), (b"p1", "dup.png")]) == ["## cardA", None]


def test_batch_preserves_done_items_on_malformed_poll_response():
    """P2 regression: malformed poll payload after partial done preserves completed items."""
    s = mineru.MinerUStandard(model="vlm", token="tok", poll=0, retries=0)
    s.session = FakeSession({
        ("POST", "batch"): [Resp(body={"code": 0, "data": {
            "batch_id": "b1", "file_urls": ["https://oss/u0", "https://oss/u1"]}})],
        ("GET", "b1"): [
            Resp(body={"data": {"extract_result": [
                {"data_id": "0", "state": "done", "full_zip_url": "https://oss/z0"},
                {"file_name": [], "state": "done", "full_zip_url": "https://oss/z_bad"},
                {"data_id": "1", "state": "running"},
            ]}}),
            Resp(body={"code": 0, "data": [1]}),
        ],
    })
    s.plain = FakeSession({
        ("PUT", "u0"): [Resp()],
        ("PUT", "u1"): [Resp()],
        ("GET", "z0"): [Resp(content=_zip_md("## ok0"))],
    })
    assert s.parse_batch([(b"p0", "c0.png"), (b"p1", "c1.png")]) == ["## ok0", None]


def test_batch_retry_concurrency_is_globally_bounded(monkeypatch):
    """P2 regression: concurrent retries across multiple batches respect _retry_sem."""
    import concurrent.futures as cf
    import threading

    active = 0
    peak = 0
    lock = threading.Lock()
    monkeypatch.setattr(mineru.MinerUStandard, "_retry_sem", threading.BoundedSemaphore(2))

    def fake_batch_once(self, items):
        return [None] * len(items)

    def fake_parse_once(self, data, name, session=None):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        threading.Event().wait(0.02)
        with lock:
            active -= 1
        return f"## {name}"

    monkeypatch.setattr(mineru.MinerUStandard, "_parse_batch_once", fake_batch_once)
    monkeypatch.setattr(mineru.MinerUStandard, "_parse_once", fake_parse_once)

    def run_one(k):
        s = mineru.MinerUStandard(model="vlm", token="tok", poll=0, retries=1)
        return s.parse_batch([(b"a", f"{k}_0.png"), (b"b", f"{k}_1.png"), (b"c", f"{k}_2.png")])

    with cf.ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(run_one, range(4)))
    assert all(len(r) == 3 and all(r) for r in results)
    assert peak <= 2


def test_batch_retry_budget_not_exceeded():
    """P2-2 regression: batch failure + partial success must keep total attempts <= retries + 1."""
    s = mineru.MinerUStandard(model="vlm", token="tok", poll=0, retries=1)
    s.session = FakeSession({
        ("POST", "batch"): [
            Resp(body={"code": 1, "msg": "transient"}),  # attempt 1 (fails)
            Resp(body={"code": 0, "data": {
                "batch_id": "b1", "file_urls": ["https://oss/u0", "https://oss/u1"]}}),  # attempt 2 (exhausts budget)
        ],
        ("GET", "b1"): [Resp(body={"data": {"extract_result": [
            {"data_id": "0", "state": "done", "full_zip_url": "https://oss/z0"},
            {"data_id": "1", "state": "failed"},
        ]}})],
    })
    s.plain = FakeSession({
        ("PUT", "u0"): [Resp()],
        ("PUT", "u1"): [Resp()],
        ("GET", "z0"): [Resp(content=_zip_md("## ok0"))],
    })
    assert s.parse_batch([(b"p0", "c0.png"), (b"p1", "c1.png")]) == ["## ok0", None]
    assert [c[0] for c in s.session.calls].count("POST") == 2


def test_batch_preserves_done_items_on_poll_error():
    """P2-3 regression: poll error after partial done keeps completed items and retries only unresolved."""
    s = mineru.MinerUStandard(model="vlm", token="tok", poll=0, retries=1)
    s.session = FakeSession({
        ("POST", "batch"): [
            Resp(body={"code": 0, "data": {
                "batch_id": "b1", "file_urls": ["https://oss/u0", "https://oss/u1"]}}),
            Resp(body={"code": 0, "data": {
                "batch_id": "b2", "file_urls": ["https://oss/u1_retry"]}}),
        ],
        ("GET", "b1"): [
            Resp(body={"data": {"extract_result": [
                {"data_id": "0", "state": "done", "full_zip_url": "https://oss/z0"},
                {"data_id": "1", "state": "running"},
            ]}}),
            Resp(body={"code": 500, "msg": "poll err"}),
        ],
        ("GET", "b2"): [Resp(body={"data": {"extract_result": [
            {"state": "done", "full_zip_url": "https://oss/z1_retry"},
        ]}})],
    })
    s.plain = FakeSession({
        ("PUT", "u0"): [Resp()],
        ("PUT", "u1"): [Resp()],
        ("PUT", "u1_retry"): [Resp()],
        ("GET", "z0"): [Resp(content=_zip_md("## ok0"))],
        ("GET", "z1_retry"): [Resp(content=_zip_md("## ok1"))],
    })
    assert s.parse_batch([(b"p0", "c0.png"), (b"p1", "c1.png")]) == ["## ok0", "## ok1"]
    assert [c[1] for c in s.plain.calls if c[0] == "PUT"].count("https://oss/u0") == 1
