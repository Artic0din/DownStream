"""Score one matched interaction at a time. Failed attempts stay in the denominator."""

from __future__ import annotations

import math
from statistics import median

MINIMUM_SAMPLES = 30
OPTIONAL = {"long_tasks", "dropped_frames", "transfer_bytes", "input_blocks", "output_blocks"}


def _duration(value):
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def connection_failure(row):
    if row.get("online_start") is False or row.get("online_end") is False:
        return "offline"
    events = (row.get("offline_events"), row.get("online_events"))
    if (
        row.get("online_start") is not True
        or row.get("online_end") is not True
        or any(type(n) is not int or n < 0 for n in events)
    ):
        return "connectivity-unverified"
    return "connectivity-changed" if any(events) else None


def summarize(samples, metric="visible_ms", *, api=False):
    valid, excluded = [], []
    for row in samples:
        if row.get("outcome") == "ok" and (api or not connection_failure(row)):
            valid.append(row)
        else:
            excluded.append(row)
    times = sorted(row[metric] for row in valid if _duration(row.get(metric)))
    unavailable = sum(metric in OPTIONAL and row.get(metric) is None for row in valid)
    overflows = [row["overflow_px"] for row in valid if _duration(row.get("overflow_px"))]
    summary = {
        "attempts": len(samples),
        "failed": len(samples) - len(times) - unavailable,
        "unavailable": unavailable,
        "median": median(times) if times else None,
        "p95": times[math.ceil(0.95 * len(times)) - 1] if times else None,
        "worst": max(times, default=None),
        "overflow_px": max(overflows, default=None) if len(overflows) == len(samples) else None,
    }
    if metric in ("visible_ms", "http_ms"):
        summary["failed_requests"] = sum(r["failed_requests"] for r in valid if _duration(r.get("failed_requests")))
        if not api:
            counts = [r["failed_requests"] for r in excluded if _duration(r.get("failed_requests"))]
            summary["excluded_failed_requests"] = sum(counts)
            summary["excluded_request_counts_missing"] = len(excluded) - len(counts)
    return summary


def _judge(values, after, budget, frame_ms):
    before = median(values)
    noise = max(1.0, frame_ms, max(values) - min(values))
    if after >= budget:
        verdict = "fail"
    elif before >= budget:
        verdict = "pass" if after * 10 <= before * 3 else "fail"
    elif len(values) < 5:
        verdict = "inconclusive"
    elif after <= before:
        verdict = "pass"
    else:
        verdict = "fail" if after - before > noise else "inconclusive"
    return {
        "before": before,
        "after": after,
        "improvement_pct": (before - after) * 100 / before if before else None,
        "noise_ms": noise if len(values) >= 5 else None,
        "verdict": verdict,
    }


def compare(baselines, after, budget, *, frame_ms=0, check_layout=True):
    """Each input is one summary of a complete run, not a pool of selected samples."""
    if not baselines or any(
        row["failed"] or row["attempts"] < MINIMUM_SAMPLES or row["attempts"] != after["attempts"]
        for row in [*baselines, after]
    ):
        return {"verdict": "invalid"}
    results = {key: _judge([row[key] for row in baselines], after[key], budget, frame_ms) for key in ("median", "p95")}
    verdicts = {v["verdict"] for v in results.values()}
    if check_layout and any(row["overflow_px"] is None for row in [*baselines, after]):
        verdicts.add("inconclusive")
    elif check_layout and after["overflow_px"] > 0:
        verdicts.add("fail")
    return {
        **results,
        "verdict": next(label for label in ("fail", "inconclusive", "pass") if label in verdicts),
        "worst_over_budget": after["worst"] >= budget,
    }


def scorecard(before, after):
    runs = [*before, after]
    if any(run.get("aborted") for run in runs):
        raise ValueError("A benchmark run was aborted")
    if not before or not after["conditions"] or any(r["conditions"] != after["conditions"] for r in before):
        raise ValueError("Unmatched benchmark conditions")
    if after["conditions"].get("schema") != 1:
        raise ValueError("Missing or unsupported measurement schema")
    if any(run.get("dirty") is not False for run in runs):
        raise ValueError("A verified clean checkout is required for every run")
    if not after["conditions"].get("instrumentation"):
        raise ValueError("Missing instrumentation fingerprint")
    if after["conditions"].get("engine") and (
        any(not run.get("bundle") for run in runs) or len({run["bundle"] for run in before}) != 1
    ):
        raise ValueError("Missing browser bundle or mismatched baseline bundles")
    if len({row.get("build") for row in before}) != 1:
        raise ValueError("Baseline builds must be unchanged")
    if not all(row.get("run_id") for row in runs) or len({r["run_id"] for r in runs}) != len(runs):
        raise ValueError("Expected independent runs")
    if not all(run.get("build") for run in runs) or before[0]["build"] == after["build"]:
        raise ValueError("The comparison requires different application builds")
    names = sorted(set().union(*(r["cells"] for r in runs)))
    if not names:
        raise ValueError("No benchmark observations")
    rows = {}
    for name in names:
        if any(name not in run["cells"] for run in runs):
            rows[name] = {"verdict": "missing"}
            continue
        cells = [run["cells"][name] for run in runs]
        budget = cells[0]["budget_ms"]
        if not _duration(budget) or not budget or any(cell["budget_ms"] != budget for cell in cells):
            raise ValueError(f"Changed or invalid budget for {name}")
        api = name.startswith("warm/api/")
        metric = "http_ms" if api else "visible_ms"
        *baseline, current = [summarize(cell["samples"], metric, api=api) for cell in cells]
        intervals = [run.get("frame_ms") for run in before]
        calibrated = all(_duration(ms) and ms > 0 for ms in intervals)
        frame_ms = median(intervals) if calibrated and not api else 0
        result = compare(baseline, current, budget, frame_ms=frame_ms, check_layout=not api)
        if any(
            len(cell["samples"]) != run.get("runs", len(cell["samples"])) for cell, run in zip(cells, runs, strict=True)
        ):
            result = {"verdict": "invalid"}
        metrics = (
            "visible_upper_ms",
            "dom_ms",
            "settled_ms",
            "requests",
            "duplicate_requests",
            "failed_requests",
            "transfer_bytes",
            "stalls",
            "max_frame_gap_ms",
            "long_tasks",
            "server_ms",
            "cpu_ms",
            "dropped_frames",
            "workers",
            "queue_ms",
            "json_response_ms",
            "input_blocks",
            "output_blocks",
            "statements",
            "execute_ms",
            "slowest_execute_ms",
            "external_calls",
            "engine_calls",
            "decoded_bytes",
        )
        details = {
            key: [summarize(cell["samples"], key, api=api) for cell in cells]
            for key in metrics
            if any(key in sample for cell in cells for sample in cell["samples"])
        }
        if api:
            required = ("server_ms", "external_calls", "statements", "slowest_execute_ms")
        else:
            required = (
                "dom_ms",
                "visible_upper_ms",
                "settled_ms",
                "requests",
                "duplicate_requests",
                "failed_requests",
                "stalls",
                "max_frame_gap_ms",
            )
        if any(key not in details or any(r["failed"] for r in details[key]) for key in required):
            result["verdict"] = "invalid"
        if (
            not api
            and result["verdict"] != "invalid"
            and any(
                not (row["dom_ms"] <= row["visible_ms"] <= row["visible_upper_ms"])
                or row["visible_ms"] > row["settled_ms"]
                for cell in cells
                for row in cell["samples"]
            )
        ):
            result["verdict"] = "invalid"
        if result["verdict"] != "invalid":
            if any(details[key][-1]["worst"] for key in ("failed_requests", "external_calls") if key in details):
                result["verdict"] = "fail"
            elif api and details["slowest_execute_ms"][-1]["worst"] >= 10:
                result["verdict"] = "fail"
            elif result["verdict"] == "pass" and any(
                details[key][-1]["worst"] for key in ("duplicate_requests", "stalls", "long_tasks") if key in details
            ):
                result["verdict"] = "inconclusive"
        if not api and result["verdict"] == "pass":
            upper = details["visible_upper_ms"]
            for key in ("median", "p95"):
                reference = result[key]["before"]
                if (
                    upper[-1][key] >= budget
                    or (reference >= budget and upper[-1][key] > reference * 0.3)
                    or (
                        reference < budget
                        and (
                            not calibrated
                            or median(row[key] for row in upper[:-1]) >= budget
                            or upper[-1][key] > reference
                        )
                    )
                ):
                    result[key]["verdict"] = result["verdict"] = "inconclusive"
        result["metrics"] = details
        if "settled_ms" in details:
            result["settlement_overruns"] = sum(
                1
                for row in cells[-1]["samples"]
                if row.get("outcome") == "ok"
                and not connection_failure(row)
                and _duration(row.get("settled_ms"))
                and row["settled_ms"] >= budget
            )
        rows[name] = {**result, "baseline": baseline, "current": current, "budget_ms": budget}
    return rows


if __name__ == "__main__":
    import argparse
    import json
    from pathlib import Path

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--before", nargs="+", type=Path, required=True)
    parser.add_argument("--after", type=Path, required=True)
    args = parser.parse_args()
    report = scorecard([json.loads(p.read_text()) for p in args.before], json.loads(args.after.read_text()))
    print(json.dumps(report, indent=2, allow_nan=False))
    raise SystemExit(int(any(row["verdict"] != "pass" for row in report.values())))
