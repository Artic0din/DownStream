---
name: verify-startup-recovery
description: Check that late startup probes cannot overwrite newer DownStream downloads. Use when changing JobStore.reconcile_startup, worker results, retries, or the saved attempt fields in downstream/web/jobs.py.
---

# Verify startup recovery

A probe for attempt A must preserve the saved job if another writer changed its child during the probe.
Otherwise a delayed answer can undo a cancellation or send a replacement download back to the queue.

Run from the repository root with uv and the locked test dependencies.

```sh
uv run --locked --python 3.13.18 --group test pytest -q tests/web/test_startup_recovery.py
```

Expect 357 passes with no skips. The checker uses two real SQLite-backed `JobStore` instances sharing one temporary `state.db`.
It substitutes only the probe response. A fresh store reads the job before and after the merge.

## Read a failure

1. Read the pytest case ID as the reply, starting state of A, then worker actions during the probe.
   For example, `missing-queued-fail-retry-downloading` means A failed, the user retried, and B started downloading before A's missing reply arrived.
2. Compare `before_merge` with `saved` in the traceback. Rerun with `-vv -x` and the failing node ID in place of the test path.
   If the newer job changed, report the sequence and the overwritten fields. Check the snapshot comparison in `reconcile_startup` first.
3. For an idle failure, compare the expected state and attempt ID with the worker contract.
   A completed worker still needs local processing, so its child stays downloading.
   A setup failure or missing probe means the trace did not establish the property.

## Bound and coverage

[The checker](../../../tests/web/test_startup_recovery.py) enumerates 51 schedules against all seven `AttemptStatus` replies.
One unpaused episode starts queued or downloading. A queued attempt may progress first.
For each of those three starting paths, the 17 continuations cover idle, completion, clearing, failure, stopping, cancellation,
the applicable retry or requeue, and each prefix through starting B queued or downloading.
The 14 idle cases check that fresh replies still take effect.

Worker calls finish inside the probe callback. This assumes serialized store updates and a successful disk write.
The check excludes events inside a write, multiple children, additional retries, pending submissions, crashes, and the live engine.
For every trace, the checker also compares the records returned by `reconcile_startup` with a fresh load.

## Keep the check current

Last compared with `e04aab645896772a0b05aa869eaf162b7d20cedd`. Inspect changes including local edits.

```sh
git diff e04aab645896772a0b05aa869eaf162b7d20cedd -- downstream/web/{jobs,sync}.py
```

- In [jobs.py](../../../downstream/web/jobs.py), check `JobStore.reconcile_startup`, `_reconcile_child`, `JobChild` equality, and the `BEGIN IMMEDIATE` locked read and merge in `JobStore._update` / `JobStore._update_locked` (backed by `StateDB.write()` in [state_db.py](../../../downstream/web/state_db.py)).
  Compare the calls in `advance` with the current completion, cancellation, clearing, retry and attempt-start methods.
- In [sync.py](../../../downstream/web/sync.py), check `probe_attempt` and `observe_attempt` for changes to reply shapes.

If an intended change alters these paths, update the traces, idle expectations and count.
In a disposable copy, remove `or pair[0] != child` from the merge guard and confirm a stale reply fails.
Restore the guard and rerun. Advance both commit references only after confirming the check matches that revision.
