"""Validate browser runs before startup and preserve failures through the command exit."""

import json
import sys
from time import monotonic
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from playwright.sync_api import Error as BrowserError

from tools.ci import benchmark_frontend as runner
from tools.ci import benchmark_observer as observer
from tools.ci.benchmark_scorecard import scorecard, transfer_total

CONNECTED = {"online_start": True, "online_end": True, "offline_events": 0, "online_events": 0}


@pytest.mark.parametrize("stamp, uncertain", [(98, False), (99.6, True), (120.4, True), (122, False)])
@pytest.mark.parametrize("pending", [True, False])
def test_clock_edge_cannot_hide_a_pending_or_repeated_request(stamp, uncertain, pending):
    visit = observer._Sample()
    url = "https://example.invalid/art"
    edge = Mock(timing={"startTime": stamp}, url=url, method="GET", failure=None)
    visit.request(edge)
    entries = []
    if not pending:
        second = Mock(timing={"startTime": 110}, url=url, method="GET", failure=None)
        visit.request(second)
        visit.request_finished(edge)
        visit.request_finished(second)
        entries.append(url)

    counts = visit.network(100, 120, entries)
    known = 812 * len(entries)
    row = dict(counts, resource_entries=len(entries), unknown_transfer_entries=0, known_transfer_bytes=known)
    assert counts["boundary_requests"] == int(uncertain)
    assert counts["requests"] == len(entries) + int(uncertain)
    assert counts["pending_requests"] == int(uncertain and pending)
    assert counts["duplicate_requests"] == int(uncertain and not pending)
    assert transfer_total(row) == (None if uncertain else known)


@pytest.mark.parametrize("stamp, untimed, total", [(0, 1, None), (-1, 1, None), (110, 0, 812)])
def test_completed_request_needs_a_usable_start_time_for_verified_bytes(stamp, untimed, total):
    visit = observer._Sample()
    request = Mock(timing={"startTime": stamp}, url="https://example.invalid/art", method="GET", failure=None)
    visit.request(request)
    visit.request_finished(request)

    counts = visit.network(100, 120, [request.url])
    assert counts["requests"] == counts["completed_requests"] == counts["matched_entries"] == 1
    assert counts["untimed_requests"] == untimed
    assert counts["boundary_requests"] == 0
    row = dict(counts, resource_entries=1, unknown_transfer_entries=0, known_transfer_bytes=812)
    assert transfer_total(row) == total


@pytest.fixture
def browser_cli(monkeypatch, tmp_path):
    output = tmp_path / "result.json"
    args = ["benchmark", "--browser", "chromium", "--profile", "desktop", "--runs", "1", "--output", str(output)]
    monkeypatch.setattr(sys, "argv", args)
    return output


@pytest.mark.parametrize("state", ["cold", "routes"])
@pytest.mark.parametrize("choice", ["unknown", "movies"])
def test_bad_selection_stops_before_browser_setup(browser_cli, state, choice, monkeypatch, capsys):
    sys.argv.extend(["--state", state, "--only", "movies", choice])
    monkeypatch.setattr(runner, "benchmark", lambda *args: pytest.fail("Started an invalid benchmark"))
    with pytest.raises(SystemExit) as exc:
        runner.main()
    assert exc.value.code == 2
    assert "Choose unique journeys" in capsys.readouterr().err
    assert not browser_cli.exists()


@pytest.mark.parametrize(
    "first, expected",
    [
        ({"outcome": "ok", "visible_ms": 20, "overflow_px": 0}, 0),
        ({"outcome": "TimeoutError"}, 1),
        ({"outcome": "ok", "visible_ms": 20, "overflow_px": 0, "worker_requests": 1, "failed_worker_requests": 1}, 1),
        ({"outcome": "ok", "visible_ms": 20, "overflow_px": 0, "offline_events": 1, "online_events": 1}, 1),
        ({"outcome": "ok", "visible_ms": 20, "overflow_px": 0, "online_end": False}, 1),
        ({"outcome": "ok", "visible_ms": 20, "overflow_px": 1}, 1),
        ({"outcome": "ok", "visible_ms": 20, "overflow_px": 0, "failed_requests": 1}, 1),
    ],
)
def test_exit_code_keeps_an_earlier_failure_even_when_the_last_cell_passes(browser_cli, monkeypatch, first, expected):
    sys.argv.extend(["--state", "cold", "--only", "tv", "movies"])
    good = {"outcome": "ok", "visible_ms": 20, "overflow_px": 0, **CONNECTED}
    if first["outcome"] == "ok":
        first = CONNECTED | first

    def collect(args, folder, report):
        report["cells"]["cold/tv"] = {"samples": [first]}
        report["cells"]["cold/movies"] = {"samples": [good]}

    monkeypatch.setenv("TZ", "Australia/Melbourne")
    monkeypatch.setattr(runner, "provenance", lambda: {"instrumentation": "test"})
    monkeypatch.setattr(runner, "benchmark", collect)
    assert runner.main() == expected
    cells = json.loads(browser_cli.read_text())["cells"]
    assert cells["cold/tv"]["samples"] == [first]
    assert cells["cold/movies"]["samples"] == [good]


def test_missing_worker_count_cannot_hide_a_known_failure_in_the_same_cell(browser_cli, monkeypatch, capsys):
    sys.argv.extend(["--state", "cold", "--only", "movies", "--runs", "2"])
    good = {"outcome": "ok", "visible_ms": 20, "overflow_px": 0, **CONNECTED}

    def collect(args, folder, report):
        report["cells"]["cold/movies"] = {
            "samples": [
                dict(good, worker_requests=1, failed_worker_requests=1),
                dict(good, worker_requests=None, failed_worker_requests=None),
            ]
        }

    monkeypatch.setenv("TZ", "Australia/Melbourne")
    monkeypatch.setattr(runner, "provenance", lambda: {"instrumentation": "test"})
    monkeypatch.setattr(runner, "benchmark", collect)
    assert runner.main() == 1
    assert json.loads(capsys.readouterr().out.split(" ", 1)[1])["failed_worker_requests"] is None


def test_cli_separates_excluded_request_errors_from_valid_visits(browser_cli, monkeypatch, capsys):
    sys.argv.extend(["--state", "cold", "--only", "movies", "--runs", "5"])

    def collect(args, folder, report):
        good = {"outcome": "ok", "visible_ms": 20, "overflow_px": 0, "failed_requests": 1, **CONNECTED}
        good.update(worker_requests=2, failed_worker_requests=1)
        good.update(resource_entries=4, untimed_requests=3, boundary_requests=2, known_transfer_bytes=500)
        report["cells"]["cold/movies"] = {
            "samples": [
                good,
                dict(good, offline_events=1, visible_ms=999, failed_requests=2),
                {"outcome": "TimeoutError", "failed_requests": 3, "worker_requests": 3, "failed_worker_requests": 2},
                {"outcome": "TimeoutError", "failed_requests": 4, **CONNECTED},
                {"outcome": "driver-timeout"},
            ]
        }

    monkeypatch.setenv("TZ", "Australia/Melbourne")
    monkeypatch.setattr(runner, "provenance", lambda: {"instrumentation": "test"})
    monkeypatch.setattr(runner, "benchmark", collect)
    assert runner.main() == 1
    summary = json.loads(capsys.readouterr().out.split(" ", 1)[1])
    assert summary["resource_entries"] == 4
    assert summary["untimed_requests"] == 3
    assert summary["boundary_requests"] == 2
    assert summary["known_transfer_bytes"] == 500
    assert summary["transfer_bytes"] is None
    assert summary["incomplete_network_attempts"] == 1
    assert summary["failed_requests"] == 1
    assert summary["worker_requests"] == 2 and summary["failed_worker_requests"] == 1
    assert summary["excluded_failed_worker_requests"] == 3
    assert summary["excluded_worker_request_counts_missing"] == 2
    assert summary["excluded_failed_requests"] == 9
    assert summary["excluded_request_counts_missing"] == 1
    assert summary["failed"] == 4 and summary["worst"] == 20


def test_checkout_change_fails_the_command_even_when_every_sample_passes(browser_cli, monkeypatch):
    sys.argv.extend(["--state", "cold", "--only", "movies"])
    checkout = {"build": "before", "instrumentation": "test"}
    sample = {"outcome": "ok", "visible_ms": 20, "overflow_px": 0}

    def collect(args, folder, report):
        report["cells"]["cold/movies"] = {"samples": [sample]}
        checkout["build"] = "after"

    monkeypatch.setenv("TZ", "Australia/Melbourne")
    monkeypatch.setattr(runner, "provenance", checkout.copy)
    monkeypatch.setattr(runner, "benchmark", collect)
    assert runner.main() == 1
    report = json.loads(browser_cli.read_text())
    assert report["aborted"] == "checkout-changed"
    assert report["cells"]["cold/movies"]["samples"] == [sample]


def test_final_git_failure_keeps_the_observation_and_rejects_the_run(browser_cli, monkeypatch, capfd):
    sys.argv.extend(["--state", "cold", "--only", "movies"])
    sample = {"outcome": "ok", "visible_ms": 20, "overflow_px": 0}
    verify = runner.provenance

    def collect(args, folder, report):
        report["conditions"] = {"schema": 1}
        report["cells"]["cold/movies"] = {"samples": [sample.copy()]}
        monkeypatch.setenv("GIT_DIR", str(folder / "private-git-path"))
        monkeypatch.setattr(runner, "provenance", verify)

    monkeypatch.setenv("TZ", "Australia/Melbourne")
    monkeypatch.setattr(runner, "provenance", lambda: {"instrumentation": "before"})
    monkeypatch.setattr(runner, "benchmark", collect)
    assert runner.main() == 1
    raw = browser_cli.read_text()
    out, err = capfd.readouterr()
    assert "private-git-path" not in raw + out + err
    report = json.loads(raw)
    assert report["aborted"] == "checkout-unverified"
    assert report["conditions"]["instrumentation"] == "before"
    assert report["cells"]["cold/movies"]["samples"] == [sample]
    with pytest.raises(ValueError, match="aborted"):
        scorecard([report], report)


def test_interrupt_during_final_verification_saves_the_report_before_propagating(browser_cli, monkeypatch):
    sys.argv.extend(["--state", "cold", "--only", "movies"])
    sample = {"outcome": "ok", "visible_ms": 20, "overflow_px": 0}
    interrupt = KeyboardInterrupt()

    def collect(args, folder, report):
        report["cells"]["cold/movies"] = {"samples": [sample.copy()]}

    monkeypatch.setenv("TZ", "Australia/Melbourne")
    monkeypatch.setattr(runner, "provenance", Mock(side_effect=[{"instrumentation": "before"}, interrupt]))
    monkeypatch.setattr(runner, "benchmark", collect)
    with pytest.raises(KeyboardInterrupt) as exc:
        runner.main()
    assert exc.value is interrupt
    report = json.loads(browser_cli.read_text())
    assert report["aborted"] == "checkout-unverified"
    assert report["cells"]["cold/movies"]["samples"] == [sample]


@pytest.mark.parametrize(
    "final_check, checkout_error",
    [
        (FileNotFoundError("private-checkout"), "checkout-unverified"),
        (PermissionError("private-bundle"), "checkout-unverified"),
        (UnicodeDecodeError("utf-8", b"\xff", 0, 1, "private-input"), "checkout-unverified"),
        ({"instrumentation": "before", "bundle": None}, "checkout-changed"),
    ],
)
def test_final_checkout_error_does_not_mask_driver_failure(
    browser_cli, monkeypatch, capfd, final_check, checkout_error
):
    sys.argv.extend(["--state", "cold", "--only", "tv", "movies"])
    driver_error = RuntimeError("Browser driver exited")

    def collect(args, folder, report):
        report["cells"]["cold/tv"] = {"samples": [{"outcome": "ok", "visible_ms": 20, "overflow_px": 0}]}
        report["cells"]["cold/movies"] = {"samples": [{"outcome": "driver-exit"}]}
        report["aborted"] = "driver-exit"
        raise driver_error

    monkeypatch.setenv("TZ", "Australia/Melbourne")
    initial = {"instrumentation": "before", "bundle": "present"}
    monkeypatch.setattr(runner, "provenance", Mock(side_effect=[initial, final_check]))
    monkeypatch.setattr(runner, "benchmark", collect)
    with pytest.raises(RuntimeError) as exc:
        runner.main()
    assert exc.value is driver_error
    raw = browser_cli.read_text()
    out, err = capfd.readouterr()
    assert "private-" not in raw + out + err
    report = json.loads(raw)
    assert report["aborted"] == "driver-exit"
    assert report["checkout_error"] == checkout_error
    assert report["cells"]["cold/tv"]["samples"] == [{"outcome": "ok", "visible_ms": 20, "overflow_px": 0}]
    assert report["cells"]["cold/movies"]["samples"] == [{"outcome": "driver-exit"}]


def interrupted_worker(sender, args, server):
    sender.send(("conditions", {"engine": "test"}, 16.7))
    sender.send(("start", "cold/one", 300))
    sender.send(("sample", "cold/one", {"outcome": "ok", "visible_ms": 1}))
    sender.send(("start", "cold/two", 300))
    if args.hang:
        sender.recv()


def test_attempt_boundary_clock_keeps_the_entire_interval(monkeypatch):
    clock = Mock(side_effect=[10.0, 10.125, 10.5, 10.625, 11.0])
    monkeypatch.setattr(runner, "time", SimpleNamespace(monotonic=clock))
    report = {"cells": {}}
    with pytest.raises(RuntimeError, match="Browser driver exited"):
        runner.supervise(interrupted_worker, SimpleNamespace(hang=False), None, report, deadline=2)
    for name, start, end in [("cold/one", 125, 500), ("cold/two", 625, 1000)]:
        (sample,) = report["cells"][name]["samples"]
        assert (sample["attempt_start_ms"], sample["attempt_end_ms"]) == (start, end)


@pytest.mark.parametrize("failure, error", [("driver-timeout", TimeoutError), ("driver-exit", RuntimeError)])
def test_driver_interruption_keeps_attempt_boundaries_and_only_started_actions(failure, error):
    report = {"cells": {}}
    args = SimpleNamespace(hang=failure == "driver-timeout")
    started = monotonic()
    with pytest.raises(error):
        runner.supervise(interrupted_worker, args, None, report, deadline=2)
    assert report["frame_ms"] == 16.7
    assert report["aborted"] == failure
    assert list(report["cells"]) == ["cold/one", "cold/two"]
    (first,) = report["cells"]["cold/one"]["samples"]
    (last,) = report["cells"]["cold/two"]["samples"]
    assert first["visible_ms"] == 1
    assert last["outcome"] == failure and "visible_ms" not in last
    assert (
        0 <= first["attempt_start_ms"] <= first["attempt_end_ms"] <= last["attempt_start_ms"] <= last["attempt_end_ms"]
    )
    assert last["attempt_end_ms"] <= (monotonic() - started) * 1000


@pytest.mark.parametrize("failure", [TimeoutError, AssertionError, BrowserError])
def test_record_keeps_the_failed_attempt_and_stops(failure):
    sent = []

    def fail():
        raise failure("private diagnostic text")

    assert not runner.record(SimpleNamespace(send=sent.append), "cold/movies", 50, fail)
    assert sent == [
        ("start", "cold/movies", 50),
        ("sample", "cold/movies", {"outcome": failure.__name__}),
    ]


def test_record_forwards_a_completed_sample_and_continues():
    sent = []
    sample = {"outcome": "ok", "visible_ms": 31, **CONNECTED}
    assert runner.record(SimpleNamespace(send=sent.append), "cold/movies", 50, lambda: sample)
    assert sent == [("start", "cold/movies", 50), ("sample", "cold/movies", sample)]
