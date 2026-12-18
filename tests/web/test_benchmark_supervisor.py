"""Results survive a browser driver that never resolves a call."""

from types import SimpleNamespace

import pytest
from playwright.sync_api import Error as BrowserError

from tools.ci.benchmark_frontend import record, supervise


def hang(sender, args, server):
    sender.send(("conditions", {"engine": "test"}, 16.7))
    sender.send(("start", "cold/one", 300))
    sender.send(("sample", "cold/one", {"outcome": "ok", "visible_ms": 1}))
    sender.send(("start", "cold/two", 300))
    sender.recv()


def test_driver_stall_retains_completed_and_failed_attempts():
    report = {"cells": {}}
    with pytest.raises(TimeoutError):
        supervise(hang, SimpleNamespace(), None, report, deadline=2)
    assert report["frame_ms"] == 16.7
    assert report["aborted"] == "driver-timeout"
    assert report["cells"]["cold/one"]["samples"][0]["visible_ms"] == 1
    assert report["cells"]["cold/two"]["samples"] == [{"outcome": "driver-timeout"}]


@pytest.mark.parametrize("failure", [TimeoutError, AssertionError, BrowserError])
def test_record_keeps_the_failed_attempt_and_stops(failure):
    sent = []

    def fail():
        raise failure("private diagnostic text")

    assert not record(SimpleNamespace(send=sent.append), "cold/movies", 50, fail)
    assert sent == [
        ("start", "cold/movies", 50),
        ("sample", "cold/movies", {"outcome": failure.__name__}),
    ]


def test_record_forwards_a_completed_sample_and_continues():
    sent = []
    sample = {"outcome": "ok", "visible_ms": 31}
    assert record(SimpleNamespace(send=sent.append), "cold/movies", 50, lambda: sample)
    assert sent == [("start", "cold/movies", 50), ("sample", "cold/movies", sample)]
