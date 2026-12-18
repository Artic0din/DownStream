"""Score one matched interaction at a time. Failed attempts stay in the denominator."""

from __future__ import annotations

import math
from statistics import median

MINIMUM_SAMPLES = 30
GAPS = (
    "pending_requests",
    "transport_failures",
    "untimed_requests",
    "boundary_requests",
    "unknown_transfer_entries",
    "worker_requests",
    "failed_worker_requests",
)
COVERAGE = ("resource_entries", "matched_entries", "completed_requests", "open_streams", "known_transfer_bytes", *GAPS)
NETWORK = (*COVERAGE, "cached_entries", "transfer_bytes")
OPTIONAL = {"long_tasks", "dropped_frames", "input_blocks", "output_blocks", *NETWORK}


def _count(value):
    return type(value) is int and value >= 0


def transfer_total(row):
    """Return bytes only when page timing covers all completed transfers."""
    if not all(_count(row.get(key)) for key in (*COVERAGE, "requests", "failed_requests", "duplicate_requests")):
        return None
    if any(row[key] for key in GAPS):
        return None
    entries = row["resource_entries"]
    if not (entries == row["matched_entries"] == row["completed_requests"]):
        return None
    if row["requests"] != entries + row["open_streams"]:
        return None
    cached = row.get("cached_entries")
    if cached is not None and (not _count(cached) or cached > entries):
        return None
    total = row["known_transfer_bytes"]
    if entries == 0:
        return 0 if total == 0 else None
    if total == 0 and cached != entries:
        return None
    return total


def _value(row, metric):
    if metric == "transfer_bytes":
        total = row.get(metric)
        return total if _count(total) and total == transfer_total(row) else None
    if metric == "known_transfer_bytes":
        return row.get(metric, row.get("transfer_bytes"))
    return row.get(metric)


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
    values = [_value(row, metric) for row in valid]
    times = sorted(value for value in values if _duration(value))
    unavailable = values.count(None) if metric in OPTIONAL else 0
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
            for key in ("requests", "duplicate_requests", *NETWORK):
                values = [_value(row, key) for row in valid]
                summary[key] = sum(values) if values and all(map(_count, values)) else None
                if key == "transfer_bytes":
                    summary["incomplete_network_attempts"] = values.count(None)
            counts = [r["failed_requests"] for r in excluded if _duration(r.get("failed_requests"))]
            summary["excluded_failed_requests"] = sum(counts)
            summary["excluded_request_counts_missing"] = len(excluded) - len(counts)
            failures = [r["failed_worker_requests"] for r in excluded if _count(r.get("failed_worker_requests"))]
            summary["excluded_failed_worker_requests"] = sum(failures) if failures or not excluded else None
            summary["excluded_worker_request_counts_missing"] = len(excluded) - len(failures)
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
    if check_layout and any(
        row.get("incomplete_network_attempts") != 0 or row["failed_requests"] for row in [*baselines, after]
    ):
        verdicts.add("inconclusive")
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
            *NETWORK,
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
            if (not api and key in NETWORK) or any(key in sample for cell in cells for sample in cell["samples"])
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
            if any(
                details[key][-1]["worst"]
                for key in ("failed_requests", "failed_worker_requests", "external_calls")
                if key in details
            ):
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
