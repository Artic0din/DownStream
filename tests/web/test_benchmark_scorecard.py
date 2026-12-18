"""Each interaction must pass on its own, with no hidden failed or mismatched attempts."""

import pytest

from tools.ci.benchmark_scorecard import compare, summarize


def sample(ms, **fields):
    return dict(outcome="ok", visible_ms=ms, overflow_px=0, **fields)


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
            "conditions": {"dataset": dataset, "engine": "webkit"},
            "build": build,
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
        "conditions": {"engine": "chromium"},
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
            "conditions": {"engine": "webkit"},
            "build": build,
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
            "conditions": {"mode": "isolated-profiled-http"},
            "build": build,
            "cells": {"warm/api/movies": {"budget_ms": 30, "samples": [row] * 30}},
        }

    baseline = [report("old", 100, 5)]
    assert scorecard(baseline, report("new", 18, 0))["warm/api/movies"]["verdict"] == "pass"
    assert scorecard(baseline, report("new", 18, 1))["warm/api/movies"]["verdict"] == "fail"
