from pathlib import Path
from typing import get_args

import pytest

from downstream.web import jobs

BATCH = "20261021-121217-33d6d0"
ITEM = jobs.episode_item(21)
REQUEST = jobs.NormalizedJobRequest(None, None, (ITEM,), {})
FAILURE = jobs.FailureClassification("child", "download")


def worker_traces():
    yield ()
    yield ("complete",)
    for path in (("clear",), ("fail", "retry"), ("stop", "retry"), ("cancel", "requeue")):
        for length in range(1, len(path) + 1):
            yield path[:length]
        for state in ("queued", "downloading"):
            yield (*path, state)


def schedules():
    for start in ("queued", "downloading"):
        for prefix in ((), ("progress",)) if start == "queued" else ((),):
            for trace in worker_traces():
                steps = prefix + trace
                yield pytest.param(start, steps, id="-".join((start, *steps)) if steps else f"{start}-idle")


def advance(store, step):
    key = BATCH, ITEM.id
    match step:
        case "progress":
            store.mark_child_downloading(*key)
        case "complete":
            store.complete_child(*key, expected_attempt_id="A")
        case "clear":
            store.clear_child_attempt(*key, "A")
        case "fail":
            store.fail_child(*key, FAILURE, expected_attempt_id="A")
        case "stop":
            store.stop_child(*key, expected_attempt_id="A")
        case "cancel":
            store.cancel_child(*key, expected_attempt_id="A")
        case "retry":
            store.retry_item(*key)
        case "requeue":
            store.requeue_cancelled(*key)
        case "queued" | "downloading":
            store.start_child_attempt(*key, "B", state=step, backend="worker-b")
        case _:
            pytest.fail(f"Unknown worker step {step}")


@pytest.mark.parametrize(("start", "steps"), tuple(schedules()))
@pytest.mark.parametrize("reply", get_args(jobs.AttemptStatus))
def test_startup_preserves_newer_download_state(tmp_path: Path, start, steps, reply):
    path = tmp_path / "jobs.json"
    recovery = jobs.JobStore(path)
    worker = jobs.JobStore(path)
    assert recovery.admit(REQUEST, job_id=BATCH) == jobs.Added(BATCH)
    original = recovery.start_child_attempt(BATCH, ITEM.id, "A", state=start, backend="worker-a")
    before_merge = None

    def probe(job, child):
        nonlocal before_merge
        assert before_merge is None
        assert job == original
        assert child.attempt_job_id == "A"
        for step in steps:
            advance(worker, step)
        (before_merge,) = jobs.JobStore(path).load()
        if reply in ("missing", "unreachable"):
            return jobs.AttemptObservation(reply)
        return jobs.AttemptObservation(reply, failure=FAILURE if reply == "failed" else None, attempt_id="A")

    records = recovery.reconcile_startup(probe)
    assert before_merge is not None
    (saved,) = jobs.JobStore(path).load()
    if steps:
        assert before_merge.children[0] != original.children[0]
        assert saved == before_merge
    else:
        expected = {
            "queued": ("queued", "A"),
            "downloading": ("downloading", "A"),
            "completed": ("downloading", "A"),
            "failed": ("failed", None),
            "cancelled": ("stopped", None),
            "missing": ("waiting", None),
            "unreachable": (start, "A"),
        }
        (child,) = saved.children
        assert (child.state, child.attempt_job_id) == expected[reply]
    assert records == (saved,)
