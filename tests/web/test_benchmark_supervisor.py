"""Results survive a browser driver that never resolves a call."""

from types import SimpleNamespace

import pytest

from tools.ci.benchmark_frontend import supervise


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
