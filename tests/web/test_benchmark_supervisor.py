"""Validate browser runs before startup and preserve failures through the command exit."""

import json
import os
import signal
import subprocess
import sys
from time import monotonic, sleep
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


def mock_checkout(monkeypatch, read):
    monkeypatch.setattr(runner, "provenance", read)
    monkeypatch.setattr(runner, "final_provenance", read)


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
    mock_checkout(monkeypatch, lambda: {"instrumentation": "test"})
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
    mock_checkout(monkeypatch, lambda: {"instrumentation": "test"})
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
    mock_checkout(monkeypatch, lambda: {"instrumentation": "test"})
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
    mock_checkout(monkeypatch, checkout.copy)
    monkeypatch.setattr(runner, "benchmark", collect)
    assert runner.main() == 1
    report = json.loads(browser_cli.read_text())
    assert report["aborted"] == "checkout-changed"
    assert report["cells"]["cold/movies"]["samples"] == [sample]


def test_final_git_failure_keeps_the_observation_and_rejects_the_run(browser_cli, monkeypatch, capfd):
    sys.argv.extend(["--state", "cold", "--only", "movies"])
    sample = {"outcome": "ok", "visible_ms": 20, "overflow_px": 0}

    def collect(args, folder, report):
        report["conditions"] = {"schema": 1}
        report["cells"]["cold/movies"] = {"samples": [sample.copy()]}
        monkeypatch.setenv("GIT_DIR", str(folder / "private-git-path"))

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


@pytest.fixture
def checkout_env(tmp_path, fault):
    sample = {"outcome": "ok", "visible_ms": 31, "overflow_px": 0, **CONNECTED}
    root = tmp_path / "checkout"
    for name in ("tools/ci/benchmark_observer.js", "tests/web/beta/beta_harness.py", "downstream/web/dist/index.html"):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    git = tmp_path / "git"
    git.write_text("""#!/bin/sh
if [ "${FAULT#single-}" = git ] && [ -f "$CASE/collected" ] && [ "$1" = log ]; then
    echo "$PPID $$" > "$CASE/pids"
    echo private-command-output >&2
    exec sleep 8
fi
""")
    git.chmod(0o700)
    (tmp_path / "sitecustomize.py").write_text("""
import json
import os
import sys
import time
from pathlib import Path
from tools.ci import benchmark_frontend as runner

case = Path(os.environ["CASE"])
runner.ROOT = case / "checkout"

index = runner.ROOT / "downstream/web/dist/index.html"
fault = os.environ["FAULT"]
if fault == "single-git":
    os.killpg = os.kill
    if (case / "collected").exists():
        # Make the verifier lose the race if the runner kills it at the same deadline.
        sys.addaudithook(lambda event, args: time.sleep(0.2) if event == "os.kill" else None)

def collect(args, folder, report):
    report["cells"]["cold/movies"] = {"samples": [json.loads(os.environ["SAMPLE"])]}
    if fault == "changed":
        index.write_text("new bundle")
    (case / "collected").touch()

def on_open(event, args):
    if event != "open" or args[0] != str(index) or not (case / "collected").exists():
        return
    (case / "pids").write_text(str(os.getpid()))
    if fault == "crash":
        os._exit(23)
    if fault == "bundle":
        time.sleep(8)

runner.benchmark = collect
sys.addaudithook(on_open)
""")
    return {
        **os.environ,
        "FAULT": fault,
        "SAMPLE": json.dumps(sample),
        "CASE": str(tmp_path),
        "PATH": str(tmp_path) + os.pathsep + os.environ["PATH"],
        "PYTHONPATH": str(tmp_path) + os.pathsep + str(runner.ROOT),
    }


@pytest.mark.skipif(os.name != "posix", reason="Uses a shell Git stub and POSIX process IDs")
@pytest.mark.parametrize(
    "fault, expected",
    [
        ("normal", None),
        ("changed", "checkout-changed"),
        ("git", "checkout-unverified"),
        ("single-git", "checkout-unverified"),
        ("bundle", "checkout-unverified"),
        ("crash", "checkout-unverified"),
    ],
)
def test_final_checkout_saves_samples_and_stops_children(browser_cli, tmp_path, checkout_env, expected):
    sample = json.loads(checkout_env["SAMPLE"])
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "from tools.ci.benchmark_frontend import main; raise SystemExit(main())",
            *sys.argv[1:],
            "--state",
            "cold",
            "--timeout",
            "60000",
        ],
        env=checkout_env,
        capture_output=True,
        text=True,
        timeout=10,
    )
    for pid in (tmp_path / "pids").read_text().split():
        with pytest.raises(ProcessLookupError):
            os.kill(int(pid), 0)
    raw = browser_cli.read_text()
    assert str(tmp_path) not in raw
    assert "private-command-output" not in raw + result.stdout + result.stderr
    report = json.loads(raw)
    assert report.get("aborted") == expected
    assert result.returncode == int(expected is not None)
    assert report["cells"]["cold/movies"]["samples"] == [sample]
    if expected:
        for before, after in [([report], {}), ([{}], report)]:
            with pytest.raises(ValueError, match="aborted"):
                scorecard(before, after)


@pytest.mark.skipif(os.name != "posix", reason="Uses POSIX process groups")
@pytest.mark.parametrize("fault", ["git", "bundle"])
def test_blocked_verifier_stops_after_runner_dies(tmp_path, checkout_env):
    (tmp_path / "collected").touch()
    marker = tmp_path / "pids"
    command = "from tools.ci import benchmark_frontend as b; b.FINAL_CHECK_SECONDS = 1; b.final_provenance()"
    with subprocess.Popen([sys.executable, "-c", command], env=checkout_env) as parent:
        try:
            limit = monotonic() + 5
            while not marker.exists() or not marker.read_text().strip():
                assert parent.poll() is None and monotonic() < limit
                sleep(0.02)
            pids = [int(pid) for pid in marker.read_text().split()]
            assert os.getpgid(pids[0]) == pids[0] != parent.pid
        finally:
            parent.kill()
    assert parent.returncode == -signal.SIGKILL

    limit = monotonic() + 2
    for pid in pids:
        while monotonic() < limit:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            sleep(0.02)
        else:
            os.killpg(pids[0], signal.SIGKILL)
            pytest.fail(f"Checkout process {pid} outlived its deadline")


def test_interrupt_during_final_verification_saves_the_report_before_propagating(browser_cli, monkeypatch):
    sys.argv.extend(["--state", "cold", "--only", "movies"])
    sample = {"outcome": "ok", "visible_ms": 20, "overflow_px": 0}
    interrupt = KeyboardInterrupt()

    def collect(args, folder, report):
        report["cells"]["cold/movies"] = {"samples": [sample.copy()]}

    monkeypatch.setenv("TZ", "Australia/Melbourne")
    mock_checkout(monkeypatch, Mock(side_effect=[{"instrumentation": "before"}, interrupt]))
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
        (json.JSONDecodeError("private-json", "{", 1), "checkout-unverified"),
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
    mock_checkout(monkeypatch, Mock(side_effect=[initial, final_check]))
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
