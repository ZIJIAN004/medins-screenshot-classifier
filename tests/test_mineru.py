"""MinerU client retry behaviour with a fake HTTP session (no network)."""
import pytest

from medins import mineru


class Resp:
    def __init__(self, status=200, body=None, text=""):
        self.status_code, self.body, self.text = status, body, text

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
