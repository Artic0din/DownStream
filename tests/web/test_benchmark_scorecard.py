"""Each interaction must pass on its own, with no hidden failed or mismatched attempts."""

import json
import subprocess
import sys

import pytest

from tools.ci.benchmark_scorecard import compare, summarize


def sample(ms, **fields):
    return {
        "outcome": "ok",
        "online_start": True,
        "online_end": True,
        "offline_events": 0,
        "online_events": 0,
        "visible_ms": ms,
        "overflow_px": 0,
        "visible_upper_ms": ms,
        "dom_ms": ms,
        "settled_ms": ms,
        "requests": 1,
        "worker_requests": 0,
        "failed_worker_requests": 0,
        "resource_entries": 1,
        "matched_entries": 1,
        "untimed_requests": 0,
        "boundary_requests": 0,
        "completed_requests": 1,
        "pending_requests": 0,
        "open_streams": 0,
        "transport_failures": 0,
        "cached_entries": 0,
        "unknown_transfer_entries": 0,
        "known_transfer_bytes": 800,
        "transfer_bytes": 800,
        "duplicate_requests": 0,
        "failed_requests": 0,
        "stalls": 0,
        "max_frame_gap_ms": 16,
        **fields,
    }


def batch(value, size=30):
    return summarize([sample(value)] * size)


def test_tail_and_max_are_not_averaged_away():
    before = summarize([sample(n) for n in range(1, 31)])
    assert (before["median"], before["p95"], before["worst"]) == (15.5, 29, 30)
    after = summarize([sample(5)] * 28 + [sample(10), sample(70)])
    result = compare([before] * 5, after, budget=16)
    assert result["median"]["verdict"] == "pass"
    assert result["p95"]["verdict"] == "fail"
    assert result["p95"]["improvement_pct"] == pytest.approx(100 * 19 / 29)
    assert result["worst_over_budget"]


def test_reduction_and_absolute_threshold_are_both_required():
    assert compare([batch(100)] * 5, batch(30), budget=50)["median"]["verdict"] == "pass"
    assert compare([batch(100)] * 5, batch(31), budget=50)["median"]["verdict"] == "fail"
    assert compare([batch(200)] * 5, batch(50), budget=50)["median"]["verdict"] == "fail"


def test_fast_baseline_preserves_noise_instead_of_passing_regressions():
    baseline = [batch(n) for n in (6, 6, 6, 6, 6)]
    assert compare(baseline, batch(7), 16)["median"]["verdict"] == "inconclusive"
    assert compare(baseline, batch(12), 16)["median"]["verdict"] == "fail"
    assert compare(baseline, batch(6), 16)["median"]["verdict"] == "pass"
    assert compare(baseline[:1], batch(5), 16)["median"]["verdict"] == "inconclusive"


@pytest.mark.parametrize("bad", [{"outcome": "timeout"}, sample(-1), sample(float("nan")), sample(None)])
def test_invalid_measurements_cannot_pass_even_with_thirty_good_samples(bad):
    after = summarize([sample(1)] * 30 + [bad])
    assert after["failed"] == 1
    assert compare([batch(200)], after, 50)["verdict"] == "invalid"


def test_missing_samples_or_overflow_block_success():
    assert compare([batch(200)], batch(1, 29), 50)["verdict"] == "invalid"
    after = summarize([dict(sample(1), overflow_px=2)] * 30)
    assert compare([batch(200)], after, 50)["verdict"] == "fail"


def test_scorecard_rejects_silent_omissions_and_dataset_or_engine_changes():
    from tools.ci.benchmark_scorecard import scorecard

    def run(build, dataset, times):
        return {
            "conditions": {"schema": 1, "instrumentation": "same", "dataset": dataset, "engine": "webkit"},
            "bundle": build,
            "dirty": False,
            "build": build,
            "run_id": build,
            "cells": {name: {"budget_ms": 50, "samples": [sample(ms)] * 30} for name, ms in times.items()},
        }

    old = run("a", "a", {"movies": 150, "home": 200})
    changed = run("b", "b", {"movies": 10})
    with pytest.raises(ValueError, match="conditions"):
        scorecard([old], changed)
    new = run("b", "a", {"movies": 10})
    results = scorecard([old], new)
    assert results["home"]["verdict"] == "missing"
    assert results["movies"]["verdict"] == "pass"
    new["cells"]["movies"]["budget_ms"] = 250
    with pytest.raises(ValueError, match="budget"):
        scorecard([old], new)


def test_mismatched_samples_or_missing_overflow_disqualify_a_run():
    assert compare([batch(100, 30)], batch(10, 31), 50)["verdict"] == "invalid"
    missing = summarize([sample(1)] * 29 + [{"outcome": "ok", "visible_ms": 1}])
    assert compare([batch(100)], missing, 50)["verdict"] != "pass"


def test_repeated_samples_must_be_independent_and_unchanged():
    from tools.ci.benchmark_scorecard import scorecard

    run = {
        "conditions": {"schema": 1, "instrumentation": "same", "engine": "chromium"},
        "bundle": "same",
        "dirty": False,
        "build": "old",
        "run_id": "one",
        "cells": {"test": {"budget_ms": 16, "samples": [sample(6)] * 30}},
    }
    after = {**run, "build": "new", "run_id": "two"}
    with pytest.raises(ValueError, match="independent"):
        scorecard([run] * 5, after)
    with pytest.raises(ValueError, match="unchanged"):
        scorecard([run, {**run, "build": "different", "run_id": "different"}], after)


def test_unproven_presentation_and_unexplained_duplicates_block_a_pass():
    from tools.ci.benchmark_scorecard import scorecard

    def report(build, ms, upper, duplicates):
        return {
            "conditions": {"schema": 1, "instrumentation": "same", "engine": "webkit"},
            "bundle": build,
            "dirty": False,
            "build": build,
            "run_id": build,
            "cells": {
                "first": {
                    "budget_ms": 50,
                    "samples": [sample(ms, visible_upper_ms=upper, duplicate_requests=duplicates)] * 30,
                }
            },
        }

    baseline = [report("old", 200, 215, 0)]
    assert scorecard(baseline, report("new", 45, 58, 0))["first"]["verdict"] == "inconclusive"
    assert scorecard(baseline, report("new", 30, 46, 1))["first"]["verdict"] == "inconclusive"
    assert scorecard(baseline, report("new", 30, 46, 0))["first"]["verdict"] == "pass"


def test_backend_needs_server_and_upstream_evidence_without_browser_layout():
    from tools.ci.benchmark_scorecard import scorecard

    def report(build, ms, calls):
        row = dict(outcome="ok", http_ms=ms, server_ms=ms - 1, statements=2, slowest_execute_ms=2, external_calls=calls)
        return {
            "conditions": {"schema": 1, "instrumentation": "same", "mode": "isolated-profiled-http"},
            "dirty": False,
            "build": build,
            "run_id": build,
            "cells": {"warm/api/movies": {"budget_ms": 30, "samples": [row] * 30}},
        }

    baseline = [report("old", 100, 5)]
    assert scorecard(baseline, report("new", 18, 0))["warm/api/movies"]["verdict"] == "pass"
    assert scorecard(baseline, report("new", 18, 1))["warm/api/movies"]["verdict"] == "fail"


def browser_run(build, value, **fields):
    row = sample(
        value,
        **{
            "visible_upper_ms": value + 1,
            "dom_ms": value,
            "settled_ms": value,
            "requests": 1,
            "duplicate_requests": 0,
            "failed_requests": 0,
            "stalls": 0,
            "max_frame_gap_ms": 16,
            **fields,
        },
    )
    return {
        "conditions": {"schema": 1, "engine": "webkit", "mode": "cold", "instrumentation": "same"},
        "dirty": False,
        "bundle": build,
        "build": build,
        "run_id": build,
        "runs": 30,
        "cells": {"cold/home": {"budget_ms": 300, "samples": [row.copy() for _ in range(30)]}},
    }


def test_excluded_request_failures_remain_visible_on_both_sides_without_polluting_timings():
    from tools.ci.benchmark_scorecard import scorecard

    before = browser_run("old", 500)
    after = browser_run("new", 100)
    before["cells"]["cold/home"]["samples"][0].update(offline_events=1, failed_requests=2, visible_ms=999)
    after["cells"]["cold/home"]["samples"][:2] = [
        {"outcome": "TimeoutError", "failed_requests": 3},
        {"outcome": "driver-exit"},
    ]
    row = scorecard([before], after)["cold/home"]
    assert row["verdict"] == "invalid"
    for summary, errors, missing, worst in [(row["baseline"][0], 2, 0, 500), (row["current"], 3, 1, 100)]:
        assert summary["excluded_failed_requests"] == errors
        assert summary["excluded_request_counts_missing"] == missing
        assert summary["worst"] == worst
    assert [s["worst"] for s in row["metrics"]["failed_requests"]] == [0, 0]


@pytest.mark.parametrize("side", ["baseline", "current"])
@pytest.mark.parametrize(
    "link",
    [
        {"online_start": False},
        {"online_end": False},
        {"offline_events": 1, "online_events": 1},
        {"online_events": 1},
        {"offline_events": 1},
    ],
)
def test_connectivity_faults_in_ok_samples_invalidate_comparison_and_stay_out_of_stats(side, link):
    from tools.ci.benchmark_scorecard import scorecard

    before = browser_run("old", 500)
    after = browser_run("new", 100)
    target = before if side == "baseline" else after
    target["cells"]["cold/home"]["samples"][0].update(link, visible_ms=900, visible_upper_ms=901, settled_ms=900)
    row = scorecard([before], after)["cold/home"]
    assert row["verdict"] == "invalid"
    summary = row["baseline"][0] if side == "baseline" else row["current"]
    assert summary["failed"] == 1 and summary["attempts"] == 30
    assert summary["worst"] == (500 if side == "baseline" else 100)
    assert row["metrics"]["settled_ms"][0 if side == "baseline" else 1]["worst"] == summary["worst"]
    assert row["settlement_overruns"] == 0


@pytest.mark.parametrize(
    "field",
    [
        "online_start",
        "online_end",
        "offline_events",
        "online_events",
        "dom_ms",
        "visible_ms",
        "visible_upper_ms",
        "settled_ms",
        "requests",
        "duplicate_requests",
        "failed_requests",
        "stalls",
        "max_frame_gap_ms",
    ],
)
def test_missing_or_invalid_browser_fields_cannot_pass(field):
    from tools.ci.benchmark_scorecard import scorecard

    after = browser_run("new", 100)
    del after["cells"]["cold/home"]["samples"][0][field]
    results = scorecard([browser_run("old", 500)], after)
    assert results["cold/home"]["verdict"] == "invalid"


@pytest.mark.parametrize("side", ["old", "new"])
def test_aborted_run_with_all_samples_cannot_pass(side):
    from tools.ci.benchmark_scorecard import scorecard

    before = browser_run("old", 500)
    after = browser_run("new", 100)
    assert scorecard([before], after)["cold/home"]["verdict"] == "pass"
    runs = {"old": before, "new": after}
    runs[side]["aborted"] = "checkout-changed"
    with pytest.raises(ValueError, match="aborted"):
        scorecard([before], after)


def test_single_replayed_run_and_reversed_bounds_are_invalid():
    from tools.ci.benchmark_scorecard import scorecard

    before = browser_run("old", 500)
    after = browser_run("new", 100, visible_upper_ms=99)
    assert scorecard([before], after)["cold/home"]["verdict"] == "invalid"
    with pytest.raises(ValueError, match="independent"):
        scorecard([before], before)


def test_browser_regression_noise_uses_measured_frame_and_never_relaxes_the_budget():
    from tools.ci.benchmark_scorecard import scorecard

    baselines = [dict(browser_run("old", 100), run_id=str(i), frame_ms=16.6) for i in range(5)]
    row = scorecard(baselines, browser_run("new", 110))["cold/home"]
    assert row["median"]["noise_ms"] == 16.6
    assert row["verdict"] == "inconclusive"
    assert scorecard(baselines, browser_run("new", 300))["cold/home"]["verdict"] == "fail"


def test_failed_network_is_never_masked_by_an_uncertain_interval():
    from tools.ci.benchmark_scorecard import scorecard

    before = browser_run("old", 1200)
    after = browser_run("new", 299, failed_requests=1)
    assert scorecard([before], after)["cold/home"]["verdict"] == "fail"


def test_one_failed_baseline_request_blocks_a_win_even_with_complete_transfer_counts():
    from tools.ci.benchmark_scorecard import scorecard

    before = browser_run("old", 500)
    before["cells"]["cold/home"]["samples"][0]["failed_requests"] = 1
    row = scorecard([before], browser_run("new", 100))["cold/home"]
    assert row["baseline"][0]["incomplete_network_attempts"] == 0
    assert row["baseline"][0]["failed_requests"] == 1
    assert row["verdict"] == "inconclusive"


@pytest.mark.parametrize("dirty", [True, None, 0])
def test_an_unverified_checkout_cannot_support_a_comparison(dirty):
    from tools.ci.benchmark_scorecard import scorecard

    before = browser_run("old", 500)
    after = browser_run("new", 100)
    before["dirty"] = dirty
    with pytest.raises(ValueError, match="clean"):
        scorecard([before], after)


def test_the_same_runner_must_measure_both_sides():
    from tools.ci.benchmark_scorecard import scorecard

    before = browser_run("old", 500)
    after = browser_run("new", 100)
    before["conditions"]["instrumentation"] = "earlier"
    with pytest.raises(ValueError, match="conditions"):
        scorecard([before], after)
    for run in (before, after):
        run["conditions"].pop("instrumentation", None)
    with pytest.raises(ValueError, match="instrumentation"):
        scorecard([before], after)


def test_reports_need_a_version_and_browser_bundle():
    from tools.ci.benchmark_scorecard import scorecard

    before = browser_run("old", 500)
    after = browser_run("new", 100)
    del before["bundle"]
    with pytest.raises(ValueError, match="bundle"):
        scorecard([before], after)
    for run in (before, after):
        del run["conditions"]["schema"]
    with pytest.raises(ValueError, match="schema"):
        scorecard([before], after)


def test_same_application_build_cannot_prove_an_improvement():
    from tools.ci.benchmark_scorecard import scorecard

    before = browser_run("current", 600)
    after = dict(browser_run("current", 100), run_id="second")
    with pytest.raises(ValueError, match="different application"):
        scorecard([before], after)


def test_unknown_optional_diagnostics_are_distinct_from_failures():
    from tools.ci.benchmark_scorecard import scorecard

    before = browser_run("old", 500, long_tasks=None, dropped_frames=None)
    after = browser_run("new", 100, long_tasks=None, dropped_frames=None)
    row = scorecard([before], after)["cold/home"]
    for metric in ("long_tasks", "dropped_frames"):
        measurements = row["metrics"][metric][-1]
        assert measurements["failed"] == 0
        assert measurements["unavailable"] == 30
        assert measurements["median"] is None
    assert row["verdict"] == "pass"
    assert summarize([sample(None)])["failed"] == 1


def test_noise_calibration_is_required_per_fast_statistic():
    before = summarize([sample(10)] * 27 + [sample(300)] * 3)
    row = compare([before], batch(5), 50)
    assert row["median"]["verdict"] == "inconclusive"
    assert row["p95"]["verdict"] == "pass"
    assert row["verdict"] == "inconclusive"


def test_scorecard_cli_rejects_legacy_network_totals_without_losing_latency(tmp_path):
    before = browser_run("old", 500)
    after = browser_run("new", 100)
    for run, count in [(before, 1), (after, 2)]:
        row = run["cells"]["cold/home"]["samples"][0]
        del row["completed_requests"]
        row.update(resource_entries=count, untimed_requests=1, boundary_requests=0, transfer_bytes=999)
        (tmp_path / run["build"]).write_text(json.dumps(run))
    result = subprocess.run(
        [sys.executable, "tools/ci/benchmark_scorecard.py", "--before", tmp_path / "old", "--after", tmp_path / "new"],
        capture_output=True,
        text=True,
    )
    cell = json.loads(result.stdout)["cold/home"]
    assert result.returncode == 1 and cell["verdict"] == "inconclusive"
    assert cell["median"]["improvement_pct"] == 80
    for metric, worst in [("resource_entries", [1, 2]), ("untimed_requests", [1, 1]), ("boundary_requests", [0, 0])]:
        assert [s["worst"] for s in cell["metrics"][metric]] == worst
    for summary in cell["metrics"]["transfer_bytes"]:
        assert summary["unavailable"] == 1 and summary["worst"] == 800


@pytest.mark.parametrize("side", ["baseline", "current"])
@pytest.mark.parametrize(
    "change",
    [
        {"worker_requests": 1},
        {"worker_requests": True},
        {"failed_worker_requests": None},
        {"untimed_requests": 1},
        {"boundary_requests": 1},
        {"resource_entries": 2},
        {"matched_entries": 0},
        {"completed_requests": None},
        {"completed_requests": True},
        {"requests": 2},
        {"requests": 2, "pending_requests": 1},
        {"requests": 2, "transport_failures": 1, "failed_requests": 1},
        {"cached_entries": None, "known_transfer_bytes": 0, "transfer_bytes": 0},
        {"unknown_transfer_entries": 1},
        {"transfer_bytes": None},
        {"known_transfer_bytes": None},
    ],
)
def test_one_uncertain_visit_on_either_side_prevents_a_win(side, change):
    from tools.ci.benchmark_scorecard import scorecard

    before = browser_run("old", 500)
    after = browser_run("new", 100)
    run = before if side == "baseline" else after
    run["cells"]["cold/home"]["samples"][0].update(change)
    row = scorecard([before], after)["cold/home"]
    assert row["verdict"] == ("fail" if side == "current" and change.get("failed_requests") else "inconclusive")
    summary = row["baseline"][0] if side == "baseline" else row["current"]
    assert summary["incomplete_network_attempts"] == 1
    assert summary["failed"] == 0
    assert row["median"]["before"] == 500 and row["median"]["after"] == 100


def test_confirmed_stream_and_reported_cache_hit_explain_request_and_byte_differences():
    from tools.ci.benchmark_scorecard import scorecard

    before = browser_run("old", 500, requests=2, open_streams=1)
    after = browser_run("new", 100, known_transfer_bytes=0, transfer_bytes=0, cached_entries=1)
    row = scorecard([before], after)["cold/home"]
    assert row["verdict"] == "pass"
    assert [s["median"] for s in row["metrics"]["open_streams"]] == [1, 0]
    assert [s["median"] for s in row["metrics"]["cached_entries"]] == [0, 1]
    assert [s["median"] for s in row["metrics"]["transfer_bytes"]] == [800, 0]


@pytest.mark.parametrize("side", ["baseline", "current"])
def test_worker_http_error_blocks_a_win_without_changing_page_counts(side):
    from tools.ci.benchmark_scorecard import scorecard

    before = browser_run("old", 500)
    after = browser_run("new", 100)
    run = before if side == "baseline" else after
    run["cells"]["cold/home"]["samples"][17].update(worker_requests=1, failed_worker_requests=1)
    row = scorecard([before], after)["cold/home"]
    assert row["verdict"] == ("fail" if side == "current" else "inconclusive")
    summary = row["baseline"][0] if side == "baseline" else row["current"]
    assert summary["worker_requests"] == summary["failed_worker_requests"] == 1
    assert summary["requests"] == 30 and summary["failed_requests"] == 0
    assert summary["incomplete_network_attempts"] == 1 and summary["transfer_bytes"] is None
    assert summary["known_transfer_bytes"] == 24000
    assert row["metrics"]["failed_worker_requests"][int(side == "current")]["worst"] == 1


@pytest.mark.parametrize("field", ["worker_requests", "failed_worker_requests"])
def test_missing_worker_evidence_is_not_a_zero_count(field):
    from tools.ci.benchmark_scorecard import scorecard

    before = browser_run("old", 500)
    del before["cells"]["cold/home"]["samples"][0][field]
    row = scorecard([before], browser_run("new", 100))["cold/home"]
    assert row["verdict"] == "inconclusive"
    assert row["baseline"][0][field] is None
    assert row["metrics"][field][0]["unavailable"] == 1
    assert row["baseline"][0]["transfer_bytes"] is None
