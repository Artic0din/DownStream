"""Production guard failures stop the run before any more work can be sent."""

import json
from types import SimpleNamespace

import pytest

from tools.ci.benchmark_live import ReadOnly, Stop

IDLE = dict(running=0, queued=0, approvals=[], authentication=[], authentication_setups=[], audio_questions=0)


class LocalOnly:
    def __init__(self, busy):
        self.busy = iter(busy)
        self.calls = []

    def get(self, url, **opts):
        assert opts["allow_redirects"] is False and opts["timeout"] > 0
        self.calls.append(url)
        payload = next(self.busy) if url.endswith("/api/busy") else {"unread": 4, "running": 0, "queued": 0}
        return SimpleNamespace(status_code=200, content=json.dumps(payload).encode())


@pytest.mark.parametrize(
    "path",
    [
        "/api/networks",
        "/api/missing",
        "/api/state",
        "/api/movies",
        "/api/counts?extra",
        "//other/api/counts",
        "/api/sync",
    ],
)
def test_live_refuses_unaudited_paths_before_traffic(path):
    client = LocalOnly([])
    guard = ReadOnly("https://example.invalid", client)
    with pytest.raises(Stop):
        guard.read(path)
    assert not client.calls


@pytest.mark.parametrize(
    "busy",
    [
        {},
        None,
        {"running": 0},
        {**IDLE, "running": 1},
        {**IDLE, "queued": 1},
        {**IDLE, "queued": False},
        {**IDLE, "authentication_setups": [{}]},
    ],
)
def test_live_stops_permanently_when_activity_or_format_changes(busy):
    client = LocalOnly([IDLE, busy, IDLE])
    guard = ReadOnly("https://example.invalid", client)
    with pytest.raises(Stop):
        guard.read("/api/counts")
    with pytest.raises(Stop):
        guard.read("/api/counts")
    assert [url.rsplit("/", 1)[1] for url in client.calls] == ["busy", "counts", "busy"]


def test_live_checks_before_as_well_as_after():
    client = LocalOnly([{**IDLE, "running": 1}])
    with pytest.raises(Stop):
        ReadOnly("https://example.invalid", client).read("/api/counts")
    assert len(client.calls) == 1
