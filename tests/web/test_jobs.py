import asyncio
import errno
import importlib.util
import json
import os
import select
import socket
import stat
import subprocess
import sys
import tempfile
import threading
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from typing import NoReturn
from unittest.mock import AsyncMock

import pytest

from downstream.web import jobs, state_db

BATCH = "20261021-121217-33d6d0"
LATER_BATCH = "20261021-121218-44d6d0"
CREATED = datetime(2026, 10, 21, 12, 12, 17, tzinfo=timezone.utc)
CONVERTED = CREATED + timedelta(days=1)
LEGACY = {
    LATER_BATCH: {"episodes": [7], "paused": False, "kind": "manual", "numbering": {}},
    BATCH: {
        "episodes": [3, 4],
        "paused": True,
        "replace": True,
        "kind": "retry",
        "sonarr": "4K",
        "proxy": "nordvpn:fr",
        "options": {"options": {"--a-lang": ["fr"]}},
        "video": {"vcodec": "H.265", "quality": 2160},
        "numbering": {"season_map": {"2": 1}},
    },
}
OLD_QUEUE = json.dumps(LEGACY).encode()
ITEM = jobs.JobItemRequest(" item ", " Episode ", sonarr_episode_id=3)
REQUEST = jobs.NormalizedJobRequest(None, None, (ITEM,), {"numbering": {"season_map": {"2": 1}}})
CHILD = jobs.JobChild("child", ITEM)
JOB = jobs.DownstreamJob(1, "preexisting", REQUEST, (CHILD,), "waiting", CREATED, CONVERTED)
SHARED_FAILURE = jobs.FailureClassification("shared", "storage")

LOCK_CONTENTION_SCRIPT = """
import json
import sys
from pathlib import Path
from downstream.web import jobs

target = Path(sys.argv[1])
job = jobs.DownstreamJob.from_dict(json.loads(sys.argv[2]))
expected_ids = sys.argv[3:]
store = jobs.JobStore(target)
store._db().ensure_ready()
print("ready", flush=True)
input()
# Uncommitted rows from the parent transaction must stay invisible until commit.
assert store.load() == (), store.load()
print("blocked", flush=True)

def merge(existing):
    assert [j.id for j in existing.jobs] == expected_ids, [j.id for j in existing.jobs]
    return existing._replace(jobs=(job,), staged_job_ids=frozenset(), staged_baselines=jobs.MappingProxyType({}))

store._update(merge, force=True, prune=False)
print("saved", flush=True)
"""


@pytest.fixture
def store(tmp_path: Path) -> jobs.JobStore:
    return jobs.JobStore(tmp_path / "jobs.json")


@pytest.fixture
def source(tmp_path: Path) -> Path:
    path = tmp_path / "queue.json"
    path.write_bytes(OLD_QUEUE)
    return path


def test_records_normalize_and_round_trip() -> None:
    assert ITEM == jobs.JobItemRequest("item", "Episode", sonarr_episode_id=3)
    assert REQUEST.effective_options["numbering"] == {"season_map": {2: 1}}
    assert jobs.FailureClassification("child", "manifest").scope == "child"
    failed = replace(
        CHILD,
        state="failed",
        attempt_job_id="attempt",
        interruption_count=2,
        failure=SHARED_FAILURE,
    )
    assert failed.failure_scope == "shared"
    for record in (JOB, replace(JOB, state="failed", children=(failed,))):
        assert jobs.DownstreamJob.from_dict(record.to_dict()) == record


def test_request_options_are_copied_and_deeply_immutable() -> None:
    langs = ["fr"]
    request = replace(REQUEST, effective_options={"nested": {"langs": langs}})
    langs.append("en")
    nested = request.effective_options["nested"]
    assert isinstance(nested, MappingProxyType) and nested["langs"] == ("fr",)
    with pytest.raises(TypeError):
        nested["langs"] = ()  # type: ignore[index]


@pytest.mark.parametrize(
    "construct",
    [
        lambda: jobs.FailureClassification("child", "storage"),
        lambda: jobs.FailureClassification.from_dict({"scope": "child", "code": "raw upstream error"}),
        lambda: replace(ITEM, id=" "),
        lambda: replace(ITEM, sonarr_episode_id=True),
        lambda: replace(REQUEST, items=(ITEM, ITEM)),
        lambda: replace(REQUEST, effective_options={"quality": float("inf")}),
        lambda: replace(CHILD, interruption_count=True),
        lambda: replace(CHILD, state="completed", failure=SHARED_FAILURE),
        lambda: replace(JOB, children=()),
        lambda: replace(JOB, children=(jobs.JobChild("other", jobs.JobItemRequest("a", "A")),)),
        lambda: replace(JOB, created_at=CREATED.replace(tzinfo=None)),
        lambda: replace(JOB, created_at=CONVERTED, updated_at=CREATED),
        lambda: replace(JOB, schema_version=True),
    ],
)
def test_records_reject_invalid_fields(construct: Callable[[], object]) -> None:
    with pytest.raises(ValueError):
        construct()


def test_store_round_trip_replaces_public_mode_with_private_mode(
    store: jobs.JobStore,
) -> None:
    proxy = replace(REQUEST, effective_options={"proxy": "http://user:fixture@proxy.invalid"})
    first = replace(JOB, id="z-job", request=proxy, children=(replace(CHILD, id="z-child"),))
    assert store.load() == ()
    assert not store.exists()
    store.save([JOB])
    assert store.exists()
    db_path = store._db_path()
    if os.name != "nt":
        db_path.chmod(0o644)
        store._db().close()
    assert store.save([first, JOB]) == store.load() == (first, JOB)
    if os.name != "nt":
        assert stat.S_IMODE(db_path.stat().st_mode) == 0o600
    exported = store.export_jobs_json(store.path.with_name("exported-jobs.json"))
    if os.name != "nt":
        assert stat.S_IMODE(exported.stat().st_mode) == 0o600
    assert json.loads(exported.read_bytes()) == {
        "schema_version": 1,
        "jobs": [first.to_dict(), JOB.to_dict()],
    }


@pytest.mark.parametrize(
    "document",
    [
        b"\xff",
        b"{",
        b"[]",
        b'{"schema_version":true,"jobs":[]}',
        b'{"schema_version":2,"jobs":[]}',
        b'{"schema_version":1,"jobs":[{}]}',
        b'{"schema_version":2,"schema_version":1,"jobs":[]}',
        *(
            json.dumps({"schema_version": 1, "jobs": [JOB.to_dict()], "staged_job_ids": ids}).encode()
            for ids in (None, [True], ["missing"], [JOB.id, JOB.id])
        ),
        *(
            json.dumps(
                {
                    "schema_version": 1,
                    "jobs": [JOB.to_dict()],
                    "staged_job_ids": [JOB.id],
                    "staged_baselines": baselines,
                }
            ).encode()
            for baselines in (
                None,
                [],
                {"missing": {"request": REQUEST.to_dict(), "state": "waiting"}},
                {JOB.id: []},
                {JOB.id: {"request": {}, "state": "waiting"}},
                {JOB.id: {"request": REQUEST.to_dict(), "state": "unknown"}},
            )
        ),
    ],
)
def test_store_fails_closed_on_bad_documents(store: jobs.JobStore, document: bytes) -> None:
    store.path.write_bytes(document)
    with pytest.raises(jobs.JobStoreError):
        store.load()
    with pytest.raises(jobs.JobStoreError):
        store.save([JOB])
    assert store.path.read_bytes() == document


@pytest.mark.parametrize("duplicate", [JOB, replace(JOB, id="distinct-parent")])
def test_store_fails_closed_on_duplicate_ids(store: jobs.JobStore, duplicate: jobs.DownstreamJob) -> None:
    with pytest.raises(jobs.JobStoreError):
        store.save([JOB, duplicate])
    assert not store.path.exists()
    store.path.write_text(json.dumps({"schema_version": 1, "jobs": [JOB.to_dict(), duplicate.to_dict()]}))
    with pytest.raises(jobs.JobStoreError):
        store.load()


@pytest.mark.parametrize(
    "failure, error",
    [
        ("corrupt", jobs.LegacyQueueConversionError),
        ("naive timestamp", jobs.LegacyQueueConversionError),
        ("crash", KeyboardInterrupt),
        ("io", jobs.JobStoreError),
        ("mismatch", jobs.JobStoreError),
        ("corrupt target", jobs.JobStoreError),
    ],
)
def test_stage_failure_is_atomic(
    source: Path,
    store: jobs.JobStore,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
    error: type[BaseException],
) -> None:
    store.save([JOB])
    if failure == "corrupt":
        source.write_bytes(b'{"truncated":')
    elif failure == "corrupt target":
        with store._db().write() as conn:
            conn.execute("UPDATE jobs SET payload_json = 'corrupt' WHERE id = ?", (JOB.id,))
            conn.execute("UPDATE jobs_meta SET revision = revision + 1 WHERE id = 1")
    elif failure == "mismatch":
        encode = jobs.DownstreamJob.to_dict
        altered = replace(JOB, state="paused").to_dict()
        monkeypatch.setattr(
            jobs.DownstreamJob,
            "to_dict",
            lambda self: altered if self.id == JOB.id else encode(self),
        )
    original_source = source.read_bytes()

    orig_update_locked = jobs.JobStore._update_locked

    def interrupted_update(self, conn, db, *args, **kwargs):
        orig_update_locked(self, conn, db, *args, **kwargs)
        if failure == "crash":
            raise KeyboardInterrupt
        if failure == "io":
            raise state_db.StateDBError("interrupted before commit")
        pytest.fail("Save published an unverified payload")

    if failure in ("crash", "io", "corrupt", "naive timestamp", "mismatch", "corrupt target"):
        monkeypatch.setattr(jobs.JobStore, "_update_locked", interrupted_update)

    with pytest.raises(error):
        when = CONVERTED.replace(tzinfo=None) if failure == "naive timestamp" else None
        jobs.convert_legacy_queue_file(source, store, converted_at=when)
    assert source.read_bytes() == original_source
    if failure != "corrupt target":
        assert store.load() == (JOB,)
        assert jobs.JobStore(store.path).load() == (JOB,)


def test_store_keeps_a_concurrent_save_after_rename(store: jobs.JobStore) -> None:
    first, newer = replace(JOB, state="paused"), replace(JOB, state="running")
    other = jobs.JobStore(store.path)
    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(store.save, [first])
        f2 = pool.submit(other.save, [newer])
        f1.result(timeout=10)
        f2.result(timeout=10)
    final = store.load()
    assert final in ((first,), (newer,))
    assert jobs.JobStore(store.path).load() == final


def test_store_maps_storage_errors_to_job_store_error(store: jobs.JobStore, monkeypatch: pytest.MonkeyPatch) -> None:
    assert store.save([JOB]) == store.load() == (JOB,)
    db = store._db()

    def fail_write(*args: object, **kwargs: object) -> NoReturn:
        raise state_db.StateDBError("disk full")

    monkeypatch.setattr(db, "write", fail_write)
    with pytest.raises(jobs.JobStoreError):
        store.save([replace(JOB, state="paused")])
    assert store.load() == (JOB,)


def test_first_save_creates_nested_directories_privately(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "root"
    root.mkdir()
    nested = jobs.JobStore(root / "nested" / "sub" / "jobs.json")
    orig_mkdir = Path.mkdir
    fail_once = [True]

    def flaky_mkdir(self: Path, *args: object, **kwargs: object) -> None:
        if fail_once[0] and self == nested.path.parent:
            fail_once[0] = False
            raise OSError(errno.EIO, "transient dir creation failure")
        orig_mkdir(self, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", flaky_mkdir)
    with pytest.raises(jobs.JobStoreError):
        nested.save([JOB])
    assert not nested.exists()
    assert nested.save([JOB]) == nested.load() == (JOB,)
    if os.name != "nt":
        assert stat.S_IMODE(nested._db_path().stat().st_mode) == 0o600


def test_windows_locking_fallback_works_without_fcntl(store: jobs.JobStore, monkeypatch: pytest.MonkeyPatch) -> None:
    spec = importlib.util.spec_from_file_location("no_fcntl_jobs_test", jobs.__file__)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    with monkeypatch.context() as patch:
        patch.setitem(sys.modules, "fcntl", None)
        patch.setitem(sys.modules, spec.name, module)
        spec.loader.exec_module(module)
        reloaded_store = module.JobStore(store.path)
        reloaded_job = module.DownstreamJob.from_dict(JOB.to_dict())
        assert reloaded_store.save([reloaded_job]) == reloaded_store.load() == (reloaded_job,)


def test_staging_and_other_process_serialize_via_file_lock(
    source: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parent_tmp, child_tmp = tmp_path / "parent_tmp", tmp_path / "child_tmp"
    parent_tmp.mkdir()
    child_tmp.mkdir()
    monkeypatch.setenv("TMPDIR", str(parent_tmp))
    monkeypatch.setattr(tempfile, "tempdir", None)
    target, alias = tmp_path / "sub" / "jobs.json", tmp_path / "alias.json"
    alias.symlink_to(target)
    store = jobs.JobStore(alias)
    assert store._db_path() == target.parent / "state.db"
    store._db().ensure_ready()
    orig_update_locked = jobs.JobStore._update_locked
    with subprocess.Popen(
        [
            sys.executable,
            "-c",
            LOCK_CONTENTION_SCRIPT,
            str(target),
            json.dumps(JOB.to_dict()),
            BATCH,
            LATER_BATCH,
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env={**os.environ, "TMPDIR": str(child_tmp)},
    ) as saver:
        assert saver.stdin is not None and saver.stdout is not None
        start, output = saver.stdin, saver.stdout
        assert select.select([output], [], [], 10)[0], "The other process did not initialize"
        assert output.readline().strip() == "ready"

        def hold_tx_while_saver_waits(self, conn, db, *args, **kwargs):
            result = orig_update_locked(self, conn, db, *args, **kwargs)
            start.write("save\n")
            start.flush()
            assert select.select([output], [], [], 10)[0], "The other process did not reach its save"
            assert output.readline().strip() == "blocked"
            return result

        monkeypatch.setattr(jobs.JobStore, "_update_locked", hold_tx_while_saver_waits)
        try:
            staged = jobs.convert_legacy_queue_file(source, store)
            stdout, stderr = saver.communicate(timeout=10)
            assert saver.returncode == 0, stderr
            assert stdout.strip() == "saved"
        finally:
            if saver.poll() is None:
                saver.kill()
    assert [job.id for job in staged] == [BATCH, LATER_BATCH]
    assert alias.is_symlink()
    assert store.load() == jobs.JobStore(target).load() == (JOB,)
    assert (target.parent / "state.db").is_file()
    assert not any(parent_tmp.iterdir()) and not any(child_tmp.iterdir())


def test_abrupt_process_exit_mid_transaction_rolls_back_and_releases_sqlite_lock(
    source: Path, store: jobs.JobStore
) -> None:
    crash_script = """
import os, sys
from pathlib import Path
from downstream.web import jobs, state_db

store = jobs.JobStore(Path(sys.argv[1]))
db = store._db()
with db.write() as conn:
    conn.execute(
        "INSERT INTO jobs_meta(id, schema_version, revision) VALUES (1, 1, 1)"
    )
    os._exit(0)
"""
    proc = subprocess.run(
        [sys.executable, "-c", crash_script, str(store.path)],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert store.load() == ()
    assert not store.exists()
    assert store.save([JOB]) == (JOB,)
    assert jobs.JobStore(store.path).load() == (JOB,)


def test_converts_both_queue_formats_offline(monkeypatch: pytest.MonkeyPatch) -> None:
    def deny_side_effect(*args: object, **kwargs: object) -> None:
        pytest.fail("Offline conversion started work or performed I/O")

    manual = {"episodes": [3], "proxy": "nordvpn:fr"}
    retry = {
        "episodes": [4],
        "paused": True,
        "replace": True,
        "kind": "retry",
        "audio": "fr",
        "sonarr": "4K",
        "numbering": {"season_map": {"2": 1}},
    }
    for obj, name in (
        (socket, "socket"),
        (threading.Thread, "start"),
        (Path, "read_bytes"),
        (Path, "read_text"),
    ):
        monkeypatch.setattr(obj, name, deny_side_effect)
    first, second = jobs.convert_legacy_queue(OLD_QUEUE, converted_at=CONVERTED)
    entries = {batch: [entry] for batch, entry in LEGACY.items()}
    assert jobs.convert_legacy_queue(entries, converted_at=CONVERTED) == (first, second)
    (active,) = jobs.convert_legacy_queue(
        {
            BATCH: [
                manual,
                retry,
                {**manual, "episodes": [5, 4]},
                {**retry, "episodes": [4, 4]},
            ]
        },
        converted_at=CONVERTED,
    )
    assert [job.id for job in (first, second)] == [BATCH, LATER_BATCH]
    assert (first.state, first.request.sonarr, first.created_at, first.updated_at) == (
        "paused",
        "4K",
        CREATED,
        CONVERTED,
    )
    assert [(item.id, item.label) for item in first.request.items] == [
        ("sonarr:4K:3", "4K Episode 3"),
        ("sonarr:4K:4", "4K Episode 4"),
    ]
    assert first.request.effective_options == {
        "kind": "retry",
        "replace": True,
        "options": {"options": {"--a-lang": ("fr",)}},
        "proxy": "nordvpn:fr",
        "video": {"vcodec": "H.265", "quality": 2160},
        "numbering": {"season_map": {2: 1}},
    }
    assert second.request.effective_options["numbering"] == {}
    assert active.state == "paused" and active.id == BATCH
    assert [child.id for child in active.children] == [f"{BATCH}:sonarr:{ep}" for ep in (3, "4K:4", 5, 4)]
    assert [item.label for item in active.request.items] == [
        "Episode 3",
        "4K Episode 4",
        "Episode 5",
        "Episode 4",
    ]
    assert active.request.effective_options == {
        "kind": "manual",
        "replace": False,
        "proxy": "nordvpn:fr",
        "item_options": {
            "sonarr:4K:4": {
                "kind": "retry",
                "replace": True,
                "audio": "fr",
                "sonarr": "4K",
                "numbering": {"season_map": {2: 1}},
            },
        },
    }


@pytest.mark.parametrize("instance, escaped", [("4K", "4K"), ("4K:/%", "4K%3A%2F%25")])
def test_episode_identity_is_scoped_to_its_sonarr_instance(instance: str, escaped: str) -> None:
    main = {"sonarr": "", "episodes": [3], "audio": "en"}
    named = {"sonarr": instance, "episodes": [3], "audio": "fr"}
    named_id = f"sonarr:{escaped}:3"
    (job,) = jobs.convert_legacy_queue({BATCH: [main, named]})
    assert [child.id for child in job.children] == [
        f"{BATCH}:sonarr:3",
        f"{BATCH}:{named_id}",
    ]
    assert [item.label for item in job.request.items] == [
        "Episode 3",
        f"{instance} Episode 3",
    ]
    assert job.request.effective_options["item_options"] == {
        named_id: {
            "kind": "manual",
            "replace": False,
            "sonarr": instance,
            "audio": "fr",
        },
    }
    (remaining,) = jobs.convert_legacy_queue({BATCH: named})
    assert remaining.children == (job.children[1],)
    (reversed_job,) = jobs.convert_legacy_queue({BATCH: [named, main]})
    assert reversed_job.children == tuple(reversed(job.children))
    assert reversed_job.request.effective_options["item_options"] == {
        "sonarr:3": {"kind": "manual", "replace": False, "sonarr": None, "audio": "en"},
    }


@pytest.mark.parametrize("when", [None, CONVERTED.astimezone(timezone(timedelta(hours=11)))])
def test_invalid_batch_calendar_uses_utc_fallback(when: datetime | None) -> None:
    (job,) = jobs.convert_legacy_queue({"20261321-121217-33d6d0": {"episodes": [3]}}, converted_at=when)
    expected = datetime(1970, 1, 1, tzinfo=timezone.utc) if when is None else CONVERTED
    assert job.created_at == job.updated_at == expected and job.created_at.tzinfo is timezone.utc


def test_coalesces_syncs_with_canonical_numbering_in_episode_order() -> None:
    numbering = {
        "season_map": {"2": "1"},
        "episode_map": {" s2e3 ": "s1e2.2"},
        "episode_offset": "-1",
        "season_offset": "1",
        "season_offset_from": "3",
        "parts": "2",
        "join_parts": False,
        "episode_name": "always",
        "file_name": " Title ",
    }
    options = {"quality": 2160, "langs": ["fr"]}
    entry = {
        "episodes": [5, 3, 5],
        "sonarr": "4K",
        "options": options,
        "numbering": numbering,
    }
    equivalent = {
        **entry,
        "episodes": [3, 4, 5],
        "options": dict(reversed(tuple(options.items()))),
        "numbering": {**numbering, "season_map": {2: 1}},
    }
    (job,) = jobs.convert_legacy_queue({BATCH: [entry, equivalent]})
    assert [child.request.sonarr_episode_id for child in job.children] == [5, 3, 4]
    for sync in (entry, equivalent):
        assert jobs.convert_legacy_queue({BATCH: {**sync, "episodes": [5, 3, 4]}}) == (job,)
    assert job.request.effective_options["numbering"] == {
        **numbering,
        "season_map": {2: 1},
        "episode_map": {"S02E03": "S01E02.2"},
        "episode_offset": -1,
        "season_offset": 1,
        "season_offset_from": 3,
        "parts": 2,
        "file_name": "Title",
    }


@pytest.mark.parametrize("parts, name", [(0, "joined"), (None, None), ("", ""), (False, False)])
def test_legacy_numbering_omits_defaults(parts: int | str | None, name: str | bool | None) -> None:
    numbering = {
        "parts": parts,
        "episode_offset": "0",
        "season_offset": 0,
        "season_offset_from": "9",
        "join_parts": True,
        "episode_name": name,
        "file_name": "  ",
    }
    (job,) = jobs.convert_legacy_queue({BATCH: {"episodes": [3], "numbering": numbering}})
    assert job.request.effective_options["numbering"] == {}


@pytest.mark.parametrize(
    "case",
    [
        {"parts": 0.0},
        {"episode_map": False},
        {"season_map": False},
        {"join_parts": 0},
        {"join_parts": 1},
        {"join_parts": "no"},
        {"file_name": False},
        {"season_offset_from": "unused"},
        {"season_offset": 0, "season_offset_from": "unused"},
        {"episode_name": 0},
        {"episode_name": False},
        {"extra": "ignored"},
        {"episode_offset": True, "season_offset": 2.0, "file_name": 7},
        {"season_map": {"2": True, "3": 1.0, "04": "4"}},
        {"season_offset": 1, "season_offset_from": True},
        {"season_offset": 1, "season_offset_from": 3.0},
        {
            "season_map": {"2": "1"},
            "episode_map": {" s2e3 ": "s1e2.2"},
            "episode_offset": "-1",
            "season_offset": "1",
            "season_offset_from": "3",
            "parts": "2",
            "join_parts": False,
            "episode_name": "always",
            "file_name": " Title ",
            "extra": "ignored",
        },
    ],
)
def test_legacy_numbering_matches_web(case: dict[str, object]) -> None:
    from downstream.web import web

    (job,) = jobs.convert_legacy_queue({BATCH: {"episodes": [3], "numbering": case}})
    assert job.request.effective_options["numbering"] == web.check_numbering(case, "job")


def test_legacy_numbering_matches_resaved_queue(
    source: Path, store: jobs.JobStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    from downstream.web import sync, web

    entry = {
        "episodes": [3],
        "numbering": {"episode_offset": True, "season_offset": 2.0, "file_name": 7},
    }
    source.write_text(json.dumps({BATCH: entry}))
    monkeypatch.setattr(sync, "QUEUE_FILE", source)
    monkeypatch.setattr(sync, "JOBS_FILE", store.path)
    monkeypatch.setattr(sync, "batch_jobs", {})
    started: list[object] = []
    monkeypatch.setattr(web, "run_sync", lambda ids, **kwargs: started.append(kwargs["numbering"]))
    expected = {"episode_offset": 1, "season_offset": 2, "file_name": "7"}
    assert web.resume_queue() == 1
    assert started == [expected]
    sync.save_queue()
    assert json.loads(source.read_bytes()) == {BATCH: entry}
    (job,) = store.load()
    assert job.request.effective_options["numbering"] == expected


def test_legacy_numbering_accepts_falsy_fields_in_read_only_snapshots() -> None:
    numbering = MappingProxyType(
        {
            "parts": False,
            "episode_offset": False,
            "season_offset": False,
            "episode_name": False,
            "file_name": False,
            "season_offset_from": False,
            "join_parts": None,
            "season_map": None,
            "episode_map": None,
        }
    )
    mapped = MappingProxyType(
        {
            "episode_offset": "",
            "season_offset": "1",
            "season_offset_from": 0,
            "season_map": MappingProxyType({2: 1}),
            "episode_map": MappingProxyType({"s2e3": "s1e2.2"}),
        }
    )
    first = MappingProxyType(
        {
            "episodes": (3,),
            "options": MappingProxyType({"langs": ("fr",)}),
            "numbering": numbering,
        }
    )
    second = MappingProxyType({"episodes": (4,), "numbering": mapped})
    (job,) = jobs.convert_legacy_queue(MappingProxyType({BATCH: (first, second)}))
    assert job.request.effective_options == {
        "kind": "manual",
        "replace": False,
        "options": {"langs": ("fr",)},
        "numbering": {},
        "item_options": {
            "sonarr:4": {
                "kind": "manual",
                "replace": False,
                "numbering": {
                    "season_offset": 1,
                    "season_map": {2: 1},
                    "episode_map": {"S02E03": "S01E02.2"},
                },
            }
        },
    }


@pytest.mark.parametrize(
    "raw",
    [
        b"\xff",
        '{"broken":',
        "null",
        "[]",
        {"bad-batch": {"episodes": [3]}},
        f'{{"{BATCH}":{{"episodes":[3]}},"{BATCH}":{{"episodes":[4]}}}}',
        f'{{"{BATCH}":{{"episodes":[3],"options":{{"quality":720,"quality":1080}}}}}}',
        {BATCH: []},
        {BATCH: [None]},
        {BATCH: {"episodes": []}},
        {BATCH: {"episodes": [True]}},
        {BATCH: {"episodes": [-1]}},
    ],
)
def test_rejects_invalid_legacy_queue(raw: bytes | str | Mapping[str, object]) -> None:
    with pytest.raises(jobs.LegacyQueueConversionError):
        jobs.convert_legacy_queue(raw)


@pytest.mark.parametrize(
    "fields",
    [
        {"paused": 1},
        {"kind": ""},
        {"replace": 1},
        {"sonarr": False},
        {"options": []},
        {"service_options": False},
        {"proxy": ""},
        {"video": []},
        {"audio": 1},
        {"numbering": None},
        *(
            {"numbering": {key: value}}
            for key, value in (
                ("episode_offset", "x"),
                ("season_offset", "x"),
                ("season_offset", float("inf")),
                ("season_map", {"2": "x"}),
                ("season_map", [1]),
                ("episode_map", [1]),
                ("episode_map", {"S02E03": "wrong"}),
                ("parts", True),
                ("parts", "0"),
                ("parts", "02"),
                ("parts", 2.0),
                ("parts", 5),
                ("episode_name", "raw"),
            )
        ),
        *({"numbering": {"season_offset": 1, "season_offset_from": bad}} for bad in ("unused", float("nan"))),
    ],
)
def test_rejects_damaged_legacy_options(fields: dict[str, object]) -> None:
    with pytest.raises(jobs.LegacyQueueConversionError):
        jobs.convert_legacy_queue({BATCH: {"episodes": [3], **fields}})


def test_file_staging_reconciles_the_whole_snapshot(source: Path, store: jobs.JobStore) -> None:
    retry = {"episodes": [9], "kind": "retry", "numbering": {"season_map": {"2": 1}}}
    original = json.dumps({**LEGACY, BATCH: [{"episodes": [3]}, retry]}).encode()
    source.write_bytes(original)
    unowned = replace(JOB, id="20261021-121219-55d6d0")
    store.save([unowned])
    initial = jobs.convert_legacy_queue_file(source, store, converted_at=CONVERTED)
    assert [job.id for job in initial] == [unowned.id, BATCH, LATER_BATCH]
    next_day = CONVERTED + timedelta(days=1)
    assert jobs.convert_legacy_queue_file(source, store.path, converted_at=next_day) == initial
    assert source.read_bytes() == original
    _, active, later = initial
    earlier = CREATED - timedelta(days=1)
    store.save([unowned, replace(active, created_at=earlier), later])
    assert sorted(store._load_document().staged_job_ids) == [BATCH, LATER_BATCH]
    source.write_text(json.dumps({BATCH: [retry]}))
    _, updated = jobs.convert_legacy_queue_file(source, store, converted_at=next_day)
    assert updated.id == BATCH and updated.updated_at == next_day and updated.created_at == earlier
    assert [child.id for child in updated.children] == [f"{BATCH}:sonarr:9"]
    assert store.load() == (unowned, updated)
    source.write_bytes(b"{}")
    assert jobs.convert_legacy_queue_file(source, store) == store.load() == (unowned,)
    doc = store._load_document()
    assert not doc.staged_job_ids and not doc.staged_baselines and not doc.paused_all and not doc.paused_job_ids
    assert source.read_bytes() == b"{}"


@pytest.mark.parametrize("state", ["running", "waiting"])
def test_restaging_preserves_saved_job_and_child_progress(
    source: Path, store: jobs.JobStore, state: jobs.JobState
) -> None:
    first, later = jobs.convert_legacy_queue_file(source, store, converted_at=CONVERTED)
    failed = replace(
        first.children[0],
        state="failed",
        attempt_job_id="attempt-1",
        interruption_count=2,
        failure=jobs.FailureClassification("child", "download"),
    )
    saved = replace(
        first,
        state=state,
        children=(failed, *first.children[1:]),
        created_at=CREATED - timedelta(days=1),
        updated_at=CONVERTED + timedelta(days=1),
    )
    store.save([saved, later])
    assert (
        jobs.convert_legacy_queue_file(
            source,
            store,
            converted_at=CONVERTED + timedelta(days=2),
        )
        == store.load()
        == (saved, later)
    )

    revised_options = {"options": {"--a-lang": ["de"]}}
    source.write_text(json.dumps({**LEGACY, BATCH: {**LEGACY[BATCH], "options": revised_options}}))
    updated, untouched = jobs.convert_legacy_queue_file(source, store, converted_at=CONVERTED)
    assert updated.request.effective_options["options"] == {"options": {"--a-lang": ("de",)}}
    assert updated.children == saved.children and updated.state == state
    assert (updated.created_at, updated.updated_at) == (
        saved.created_at,
        saved.updated_at,
    )
    assert untouched == later and store.load() == (updated, later)


def test_first_restage_of_pre_baseline_store_preserves_saved_parent_state(source: Path, store: jobs.JobStore) -> None:
    source.write_text(json.dumps({BATCH: {**LEGACY[BATCH], "paused": True}}))
    (incoming,) = jobs.convert_legacy_queue(source.read_bytes())
    saved = replace(incoming, state="waiting")
    store.path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "jobs": [saved.to_dict()],
                "staged_job_ids": [BATCH],
            }
        )
    )
    assert store.load() == (saved,)

    assert jobs.convert_legacy_queue_file(source, store) == store.load() == (saved,)
    baselines = store._load_document().staged_baselines
    assert baselines == {BATCH: (incoming.request, "paused")}


@pytest.mark.parametrize(
    ("paused", "saved_state", "expected_state"),
    [
        (False, "waiting", "paused"),
        (True, "paused", "waiting"),
        (False, "running", "running"),
        (True, "running", "running"),
    ],
)
def test_restaging_applies_source_pause_changes_only_to_waiting_or_paused_parents(
    source: Path,
    store: jobs.JobStore,
    paused: bool,
    saved_state: jobs.JobState,
    expected_state: jobs.JobState,
) -> None:
    source.write_text(json.dumps({BATCH: {**LEGACY[BATCH], "paused": paused}}))
    (initial,) = jobs.convert_legacy_queue_file(source, store)
    store.save([replace(initial, state=saved_state)])

    source.write_text(json.dumps({BATCH: {**LEGACY[BATCH], "paused": not paused}}))
    (updated,) = jobs.convert_legacy_queue_file(source, store)
    assert updated.state == expected_state
    assert store.load() == (updated,)


def test_restaging_pause_preserves_live_request_and_new_episode_reopens_terminal(
    source: Path, store: jobs.JobStore
) -> None:
    first, _ = jobs.convert_legacy_queue_file(source, store, converted_at=CONVERTED)
    live_request = replace(
        first.request,
        service="crunchyroll",
        title_id="show-1",
        effective_options={**first.request.effective_options, "custom": "live"},
    )
    live = replace(
        first,
        state="paused",
        request=live_request,
        children=tuple(
            replace(child, request=item) for child, item in zip(first.children, live_request.items, strict=True)
        ),
    )
    store.save([live])

    source.write_text(json.dumps({BATCH: {**LEGACY[BATCH], "paused": False}}))
    (toggled,) = jobs.convert_legacy_queue_file(source, store, converted_at=CONVERTED + timedelta(hours=1))
    assert toggled.state == "waiting" and toggled.request == live_request and toggled.children == live.children

    done = replace(
        toggled,
        state="completed",
        children=tuple(replace(c, state="completed") for c in toggled.children),
    )
    store.save([done])
    source.write_text(json.dumps({BATCH: {**LEGACY[BATCH], "paused": False, "episodes": [3, 4, 5]}}))
    (reopened,) = jobs.convert_legacy_queue_file(source, store, converted_at=CONVERTED + timedelta(hours=2))
    assert reopened.state == "waiting"
    assert [child.state for child in reopened.children] == [
        "completed",
        "completed",
        "waiting",
    ]
    terminal_states: tuple[jobs.JobState, ...] = ("cancelled", "removed")
    for terminal in terminal_states:
        blocked = replace(reopened, state=terminal)
        store.save([blocked])
        source.write_text(json.dumps({BATCH: {**LEGACY[BATCH], "paused": False, "episodes": [3, 4, 5, 6]}}))
        with pytest.raises(jobs.LegacyQueueConversionError):
            jobs.convert_legacy_queue_file(source, store, converted_at=CONVERTED + timedelta(hours=3))
        assert store.load() == (blocked,)


def test_overlapping_staging_publishes_in_lock_order(
    source: Path, store: jobs.JobStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    source.write_text(json.dumps({BATCH: {"episodes": [101]}}))
    latest = json.dumps({BATCH: {"episodes": [102]}}).encode()
    reached_lock, release = threading.Event(), threading.Event()
    orig_write = state_db.StateDB.write
    caller = threading.current_thread()

    def wait_before_lock(self: state_db.StateDB, *args: object, **kwargs: object):
        if threading.current_thread() is not caller:
            reached_lock.set()
            assert release.wait(timeout=10), "The first conversion was never released"
        return orig_write(self, *args, **kwargs)

    monkeypatch.setattr(state_db.StateDB, "write", wait_before_lock)
    with ThreadPoolExecutor(max_workers=1) as executor:
        first = executor.submit(jobs.convert_legacy_queue_file, source, store)
        try:
            assert reached_lock.wait(timeout=10), "The first conversion did not reach the lock"
            source.write_bytes(latest)
            (second,) = jobs.convert_legacy_queue_file(source, store)
            assert [child.request.sonarr_episode_id for child in second.children] == [102]
        finally:
            release.set()
        (staged,) = first.result(timeout=10)

    assert [child.request.sonarr_episode_id for child in staged.children] == [102]
    assert source.read_bytes() == latest
    assert store.load() == (second,)


def test_file_conversion_refuses_source_alias(tmp_path: Path) -> None:
    source, alias = tmp_path / "legacy.json", tmp_path / "alias.json"
    source.write_bytes(OLD_QUEUE)
    targets = [source, tmp_path / "queue.json"]
    try:
        alias.symlink_to(source)
    except (OSError, NotImplementedError):
        if os.name != "nt":
            raise
    else:
        targets.append(alias)
    for target in targets:
        with pytest.raises(ValueError):
            jobs.convert_legacy_queue_file(source, target)
    assert source.read_bytes() == OLD_QUEUE


def test_staging_cannot_claim_an_unstaged_job(source: Path, store: jobs.JobStore) -> None:
    running = replace(JOB, id=BATCH, state="running")
    store.save([running])
    original_token = store.revision_token()
    with pytest.raises(jobs.JobStoreError):
        jobs.convert_legacy_queue_file(source, store)
    assert store.revision_token() == original_token
    assert store.load() == (running,)
    source.write_bytes(b"{}")
    assert jobs.convert_legacy_queue_file(source, store) == store.load() == (running,)


def test_staging_distinguishes_boolean_integer_and_float_options(source: Path, store: jobs.JobStore) -> None:
    def sync(episode: int, flag: bool | int | float) -> dict[str, object]:
        return {"episodes": [episode], "service_options": {"-B": flag}}

    source.write_text(json.dumps({BATCH: [sync(3, True), sync(4, 1), sync(5, 1.0)]}))
    (initial,) = jobs.convert_legacy_queue_file(source, store)
    source.write_text(json.dumps({BATCH: [sync(3, 1), sync(4, True), sync(5, 1.0)]}))
    (updated,) = jobs.convert_legacy_queue_file(source, store, converted_at=CONVERTED)
    (saved,) = store.load()
    assert updated == saved and updated != initial
    base = saved.request.effective_options["service_options"]
    assert isinstance(base, Mapping) and base["-B"] == 1 and type(base["-B"]) is int
    overrides = saved.request.effective_options["item_options"]
    assert isinstance(overrides, Mapping)
    assert overrides["sonarr:4"]["service_options"]["-B"] is True
    flag = overrides["sonarr:5"]["service_options"]["-B"]
    assert type(flag) is float and flag == 1.0
    encoded = saved.to_dict()["request"]
    assert isinstance(encoded, dict)
    assert set(encoded) == {
        "service",
        "title_id",
        "items",
        "effective_options",
        "sonarr",
    }


def test_store_rejects_option_type_changes_during_encoding(
    store: jobs.JobStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = replace(
        JOB,
        request=replace(REQUEST, effective_options={"service_options": {"-B": True}}),
    )
    store.save([original])
    altered = replace(
        original,
        request=replace(REQUEST, effective_options={"service_options": {"-B": 1}}),
    ).to_dict()
    monkeypatch.setattr(jobs.DownstreamJob, "to_dict", lambda self: altered)
    with pytest.raises(jobs.JobStoreError):
        store.save([original])
    assert store.load() == (original,)


def test_staging_keeps_an_interleaved_save(source: Path, store: jobs.JobStore, monkeypatch: pytest.MonkeyPatch) -> None:
    original = json.dumps(
        {f"{key[:16]}{index:06x}": entry for key, entry in LEGACY.items() for index in range(10)}
    ).encode()
    source.write_bytes(original)
    store.save([])
    orig_write = state_db.StateDB.write
    interleaved = [False]

    def save_before_stage_write(self: state_db.StateDB, *args: object, **kwargs: object):
        if not interleaved[0]:
            interleaved[0] = True
            monkeypatch.setattr(state_db.StateDB, "write", orig_write)
            jobs.JobStore(store.path.resolve()).save([JOB])
        return orig_write(self, *args, **kwargs)

    monkeypatch.setattr(state_db.StateDB, "write", save_before_stage_write)
    extra, *converted = jobs.convert_legacy_queue_file(source, store)
    assert extra == JOB and len(converted) == 20
    assert len({child.id for job in converted for child in job.children}) == 30
    assert store.load() == jobs.convert_legacy_queue_file(source, store) == (extra, *converted)
    assert source.read_bytes() == original


def test_legacy_option_edit_keeps_staged_ids(source: Path, store: jobs.JobStore) -> None:
    staged = jobs.convert_legacy_queue_file(source, store)
    options = {"options": {"--a-lang": "en"}, "service_options": {}}
    source.write_text(json.dumps({**LEGACY, BATCH: {**LEGACY[BATCH], "options": options}}))

    updated, later = jobs.convert_legacy_queue_file(source, store)
    assert later == staged[1] and staged[0].id == updated.id == BATCH
    assert [child.id for child in updated.children] == [child.id for child in staged[0].children]
    assert updated.request.effective_options["options"] == options
    assert sorted(store._load_document().staged_job_ids) == [BATCH, LATER_BATCH]


def test_live_option_edit_preserves_migrated_job_and_child_ids(
    source: Path, store: jobs.JobStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DOWNSTREAM_DATA", str(source.parent))
    from downstream.web import sync, web

    sync, web = importlib.reload(sync), importlib.reload(web)
    started: list[tuple[list[int], object]] = []
    monkeypatch.setattr(web, "run_sync", lambda ids, **kwargs: started.append((ids, kwargs["replace"])))
    staged = jobs.convert_legacy_queue_file(source, store)
    assert not started
    assert web.resume_queue() == 3 and started == [([3, 4], True), ([7], False)]
    sync.save_queue()
    assert sync.QUEUE_FILE.read_bytes() == OLD_QUEUE
    document = store._load_document()
    assert not document.staged_job_ids and not document.staged_baselines and document.legacy_migrated
    assert store.load() == staged

    monkeypatch.setattr(web, "known_services", lambda: None)
    sync.running_jobs[BATCH] = {"episodes": [], "stubs": {}}
    sync.batch_jobs[BATCH] = [sync.running_jobs[BATCH]]
    body = {"options": {"--a-lang": "en"}}
    request = SimpleNamespace(method="POST", match_info={"batch": BATCH}, json=AsyncMock(return_value=body))
    assert asyncio.run(web.job_options(request)).status == 200
    sync.save_queue()
    updated, later = store.migrate_legacy_queue(source)
    assert later == staged[1] and staged[0].id == updated.id == BATCH
    assert [child.id for child in updated.children] == [child.id for child in staged[0].children]
    assert updated.request.effective_options["options"] == {
        **body,
        "service_options": {},
    }


def test_durable_admission_outcomes(store: jobs.JobStore) -> None:
    assert store.admit(REQUEST, job_id=BATCH, now=CREATED).outcome == "added"
    assert store.admit(REQUEST).outcome == "already_queued"
    overlap = replace(REQUEST, effective_options={"replace": True})
    refusal = store.admit(overlap)
    assert isinstance(refusal, jobs.Refused) and refusal.code == "partial_overlap"
    store.complete_child(BATCH, ITEM.id)
    assert store.admit(overlap).outcome == "added"


def test_live_migration_ignores_legacy_after_cutover(source: Path, store: jobs.JobStore) -> None:
    source.write_bytes(OLD_QUEUE)
    records = store.migrate_legacy_queue(source, converted_at=CONVERTED)
    assert source.read_bytes() == OLD_QUEUE
    source.write_bytes(b"broken")
    assert store.migrate_legacy_queue(source) == records


def test_live_migration_reads_queue_after_empty_staging(source: Path, store: jobs.JobStore) -> None:
    source.write_text("{}")
    assert jobs.convert_legacy_queue_file(source, store) == ()
    assert store.exists()
    source.write_text(json.dumps({BATCH: LEGACY[BATCH]}))

    (migrated,) = store.migrate_legacy_queue(source, converted_at=CONVERTED)
    assert migrated.id == BATCH
    assert [child.request.sonarr_episode_id for child in migrated.children] == [3, 4]
    source.write_text(json.dumps({LATER_BATCH: LEGACY[LATER_BATCH]}))
    assert jobs.JobStore(store.path).migrate_legacy_queue(source) == (migrated,)


def test_missing_legacy_source_promotes_staged_records_and_keeps_pause(
    source: Path,
    store: jobs.JobStore,
) -> None:
    first, later = jobs.convert_legacy_queue_file(source, store)
    store.set_job_paused(later.id, True)
    store.pause_all()
    paused_first = store.get_job(first.id)
    assert paused_first is not None
    store.save([paused_first])
    staged = store._load_document()
    assert sorted(staged.staged_job_ids) == [first.id]
    assert set(staged.staged_baselines) == {first.id}
    assert staged.paused_job_ids == () and staged.paused_all is True

    source.unlink()
    assert store.migrate_legacy_queue(source) == (paused_first,)
    assert store.pause_state() == (True, ())
    live = store._load_document()
    assert not live.staged_job_ids and not live.staged_baselines and live.legacy_migrated is True


def test_missing_attempt_is_recovered_once(store: jobs.JobStore) -> None:
    store.admit(REQUEST, job_id=BATCH, now=CREATED)
    for attempt in ("first", "second"):
        store.start_child_attempt(BATCH, ITEM.id, attempt)
        records = store.reconcile_startup(lambda job, child: "missing")
    child = records[0].children[0]
    assert (child.state, child.interruption_count, child.attempt_job_id) == (
        "failed",
        2,
        None,
    )


@pytest.mark.parametrize(
    "document",
    [
        b'{"schema_version": 1, "jobs": [], "jobs": []}',
        b'{"schema_version": 1, "jobs": [], "paused_all": 1}',
    ],
)
def test_durable_store_rejects_ambiguous_documents(store: jobs.JobStore, document: bytes) -> None:
    store.path.write_bytes(document)
    with pytest.raises(jobs.JobStoreError):
        store.load()
    assert store.path.read_bytes() == document


def test_active_failure_points_to_failed_child_and_retry_preserves_terminal_siblings(
    store: jobs.JobStore,
) -> None:
    request = jobs.NormalizedJobRequest(None, None, tuple(jobs.episode_item(None, index) for index in range(1, 6)), {})
    assert store.admit(request, job_id=BATCH) == jobs.Added(BATCH)
    one, two, three, four, five = request.items
    store.complete_child(BATCH, one.id)
    store.cancel_child(BATCH, two.id)
    store.fail_child(BATCH, three.id, SHARED_FAILURE)
    failed = store.fail_child(BATCH, four.id, jobs.FailureClassification("child", "mux"))
    assert failed.state == "paused"
    refusal = store.admit(replace(request, items=(three,)))
    assert isinstance(refusal, jobs.Refused)
    assert (refusal.code, refusal.job_id, refusal.child_id) == (
        "active_failed_child",
        BATCH,
        failed.children[2].id,
    )
    retried = store.retry_item(BATCH, three.id)
    assert [child.state for child in retried.children] == [
        "completed",
        "cancelled",
        "waiting",
        "failed",
        "waiting",
    ]
    retried = store.retry_failed(BATCH)
    assert [child.state for child in retried.children] == [
        "completed",
        "cancelled",
        "waiting",
        "waiting",
        "waiting",
    ]
    assert retried.state == "paused"
    for item in (three, four, five):
        finished = store.complete_child(BATCH, item.id)
    assert finished.state == "completed_with_errors"
    assert isinstance(store.admit(request), jobs.Added)


def test_retry_failed_refuses_completed_child_of_another_active_job(
    store: jobs.JobStore,
) -> None:
    first, second = (jobs.episode_item(None, episode_id) for episode_id in (1, 2))
    request = jobs.NormalizedJobRequest(None, None, (first,), {})
    assert store.admit(request, job_id=BATCH) == jobs.Added(BATCH)
    failed = store.fail_child(BATCH, first.id, jobs.FailureClassification("child", "download"))
    assert store.admit(replace(request, items=(first, second)), job_id=LATER_BATCH) == jobs.Added(LATER_BATCH)
    active = store.complete_child(LATER_BATCH, first.id)
    assert [child.state for child in active.children] == ["completed", "waiting"]

    with pytest.raises(jobs.JobStoreError, match="Cannot save job store"):
        store.retry_failed(BATCH)
    assert store.load() == (failed, active)


def test_startup_observes_attempts_without_rewriting_unchanged_records(
    store: jobs.JobStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert store.admit(REQUEST, job_id=BATCH) == jobs.Added(BATCH)
    queued = store.start_child_attempt(BATCH, ITEM.id, "serve-job")
    assert queued.state == "running"
    before_token = store.revision_token()
    with monkeypatch.context() as patch:
        patch.setattr(
            state_db.StateDB,
            "write",
            lambda *args, **kwargs: pytest.fail("Should avoid writing unchanged records"),
        )
        assert store.reconcile_startup(lambda job, child: "unreachable") == (queued,)
        assert store.reconcile_startup(lambda job, child: "queued") == (queued,)
    assert store.revision_token() == before_token
    (observed,) = store.reconcile_startup(lambda job, child: "completed")
    assert observed.children[0].state == "downloading"
    assert observed.children[0].attempt_job_id == "serve-job"
    assert store.complete_child(BATCH, ITEM.id).state == "completed"


def test_failed_migration_sync_restores_staged_destination(
    source: Path, store: jobs.JobStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    staged = jobs.convert_legacy_queue_file(source, store)
    staged_doc = store._load_document()
    original = source.read_bytes()
    orig_update = jobs.JobStore._update_locked

    def fail_before_commit(self, conn, db, *args, **kwargs):
        orig_update(self, conn, db, *args, **kwargs)
        raise state_db.StateDBError("commit failed")

    monkeypatch.setattr(jobs.JobStore, "_update_locked", fail_before_commit)
    with pytest.raises(jobs.JobStoreError):
        store.migrate_legacy_queue(source)
    assert store._load_document() == staged_doc
    assert store.load() == staged
    assert source.read_bytes() == original


@pytest.mark.parametrize(
    ("reason", "scope", "code"),
    [
        ("Login failed", "shared", "provider_access"),
        ("No CDM", "shared", "cdm_route"),
        ("proxy check failed", "shared", "proxy"),
        ("No space left on device", "shared", "storage"),
        ("Permission denied writing downloads", "shared", "output_path"),
        ("this is another episode, by its title", "child", "title"),
        ("list-tracks failed", "child", "manifest"),
        ("Widevine rejected the licence", "child", "licence"),
        ("mp4decrypt failed", "child", "decrypt"),
        ("mkvmerge failed", "child", "mux"),
        ("ffprobe failed", "child", "decode"),
    ],
)
def test_download_failure_classification(reason: str, scope: str, code: str) -> None:
    classified = jobs.classify_failure(reason)
    assert (classified.scope, classified.code) == (scope, code)


def test_files_403_do_not_pause_the_parent() -> None:
    result = jobs.classify_failure("403 download failed (authentication required)", error_code="FILES_REFUSED")
    assert result == jobs.FailureClassification("child", "download")


@pytest.mark.parametrize("existing", [False, True])
def test_review_admission_rolls_back_after_rename(
    store: jobs.JobStore, monkeypatch: pytest.MonkeyPatch, existing: bool
) -> None:
    if existing:
        store.save([JOB])
    prior = store.load()
    orig_update = jobs.JobStore._update_locked

    def fail_before_commit(self, conn, db, *args, **kwargs):
        orig_update(self, conn, db, *args, **kwargs)
        raise state_db.StateDBError("commit failed")

    monkeypatch.setattr(jobs.JobStore, "_update_locked", fail_before_commit)
    other = replace(REQUEST, items=(jobs.episode_item(None, 42),))
    assert store.admit(other) == jobs.ADMISSION_PERSISTENCE_FAILURE
    assert store.load() == prior
    assert jobs.JobStore(store.path).load() == prior
    assert store.exists() is existing


def test_review_mutation_rolls_back_after_failed_readback(
    store: jobs.JobStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    store.admit(REQUEST, job_id=BATCH)
    original = store.load()
    orig_update = jobs.JobStore._update_locked

    def fail_before_commit(self, conn, db, *args, **kwargs):
        orig_update(self, conn, db, *args, **kwargs)
        raise state_db.StateDBError("commit unavailable")

    monkeypatch.setattr(jobs.JobStore, "_update_locked", fail_before_commit)
    with pytest.raises(jobs.JobStoreError):
        store.complete_child(BATCH, ITEM.id)
    assert store.load() == original
    assert jobs.JobStore(store.path).load() == original


def test_review_completed_item_still_belongs_to_active_parent(
    store: jobs.JobStore,
) -> None:
    request = replace(REQUEST, items=(ITEM, jobs.episode_item(None, 4)))
    store.admit(request, job_id=BATCH)
    store.complete_child(BATCH, ITEM.id)
    assert store.admit(request) == jobs.AlreadyQueued(BATCH)
    overlap = store.admit(REQUEST)
    assert isinstance(overlap, jobs.Refused) and overlap.code == "partial_overlap"


def test_review_legacy_queue_rejects_duplicate_json_keys() -> None:
    with pytest.raises(jobs.LegacyQueueConversionError):
        jobs.convert_legacy_queue(f'{{"{BATCH}":{{"episodes":[3],"episodes":[4]}}}}')


def test_review_explicit_pause_survives_running_child(store: jobs.JobStore) -> None:
    request = replace(REQUEST, items=(ITEM, jobs.episode_item(None, 4)))
    store.admit(request, job_id=BATCH)
    store.start_child_attempt(BATCH, ITEM.id, "attempt")
    store.set_job_paused(BATCH, True)
    assert store.mark_child_downloading(BATCH, ITEM.id).state == "running"
    store = jobs.JobStore(store.path)
    finished = store.complete_child(BATCH, ITEM.id)
    assert finished.state == "paused"
    assert store.pause_state() == (False, (BATCH,))
    store.resume_all()
    assert store.pause_state() == (False, ())


def test_a_job_that_paused_itself_keeps_why_until_resumed(store: jobs.JobStore) -> None:
    store.admit(replace(REQUEST, items=(ITEM, jobs.episode_item(None, 4))), job_id=BATCH)
    store.start_child_attempt(BATCH, ITEM.id, "attempt")
    paused = store.fail_child(BATCH, ITEM.id, SHARED_FAILURE)
    assert (paused.state, paused.pause_reason) == ("paused", SHARED_FAILURE)
    with store._db().read() as conn:
        raw_payload = json.loads(conn.execute("SELECT payload_json FROM jobs WHERE id = ?", (BATCH,)).fetchone()[0])
    assert raw_payload["pause_reason"] == {"scope": "shared", "code": "storage"}
    retried = store.retry_items(BATCH, [ITEM.id])  # Retry before Resume: the failure that paused it is cleared
    assert (retried.state, retried.children[0].failure, retried.pause_reason) == (
        "paused",
        None,
        SHARED_FAILURE,
    )
    assert store.set_job_paused(BATCH, True).pause_reason == SHARED_FAILURE  # paused already: still why
    assert jobs.JobStore(store.path).get_job(BATCH).pause_reason == SHARED_FAILURE
    resumed = store.set_job_paused(BATCH, False)
    assert (resumed.state, resumed.pause_reason) == ("waiting", None)
    with store._db().read() as conn:
        resumed_payload = json.loads(conn.execute("SELECT payload_json FROM jobs WHERE id = ?", (BATCH,)).fetchone()[0])
    assert "pause_reason" not in resumed_payload
    assert store.set_job_paused(BATCH, True).pause_reason is None  # by hand
    assert store.set_job_paused(
        BATCH, True, reason=jobs.FailureClassification("shared", "proxy")
    ).pause_reason == jobs.FailureClassification("shared", "proxy")  # the proxy failed on every try


def test_a_job_that_paused_itself_says_why_after_a_later_episode_ran_first(
    store: jobs.JobStore,
) -> None:
    second = jobs.episode_item(None, 4)
    store.admit(replace(REQUEST, items=(ITEM, second, jobs.episode_item(None, 5))), job_id=BATCH)
    store.start_child_attempt(BATCH, ITEM.id, "attempt-1")
    store.fail_child(BATCH, ITEM.id, jobs.FailureClassification("child", "manifest"))
    store.start_child_attempt(BATCH, second.id, "attempt-2")
    store.complete_child(BATCH, second.id)
    store.retry_items(BATCH, [ITEM.id])
    store.start_child_attempt(BATCH, ITEM.id, "attempt-3")
    paused = store.fail_child(BATCH, ITEM.id, SHARED_FAILURE)
    assert (paused.state, paused.pause_reason) == ("paused", SHARED_FAILURE)


def test_resume_all_takes_why_away(store: jobs.JobStore) -> None:
    store.admit(replace(REQUEST, items=(ITEM, jobs.episode_item(None, 4))), job_id=BATCH)
    store.start_child_attempt(BATCH, ITEM.id, "attempt")
    store.fail_child(BATCH, ITEM.id, SHARED_FAILURE)
    store.pause_all()
    assert store.get_job(BATCH).pause_reason == SHARED_FAILURE
    store.resume_all()
    assert (store.get_job(BATCH).state, store.get_job(BATCH).pause_reason) == (
        "waiting",
        None,
    )


def test_a_job_that_ended_keeps_no_why(store: jobs.JobStore) -> None:
    second = jobs.episode_item(None, 4)
    store.admit(replace(REQUEST, items=(ITEM, second)), job_id=BATCH)
    store.start_child_attempt(BATCH, ITEM.id, "attempt")
    store.fail_child(BATCH, ITEM.id, SHARED_FAILURE)
    ended = store.cancel_child(BATCH, second.id)  # its last waiting episode: the job fails
    assert (ended.state, ended.pause_reason) == ("failed", None)
    with store._db().read() as conn:
        ended_payload = json.loads(conn.execute("SELECT payload_json FROM jobs WHERE id = ?", (BATCH,)).fetchone()[0])
    assert "pause_reason" not in ended_payload
    assert store.retry_items(BATCH, [ITEM.id]).state == "waiting"
    assert [(job.state, job.pause_reason) for job in store.pause_all()] == [
        ("paused", None)
    ]  # by hand, not the old failure


def test_a_paused_job_written_before_pause_reasons_loads_without_one(
    tmp_path: Path,
) -> None:
    job_dict = replace(JOB, id=BATCH, state="paused").to_dict()
    assert "pause_reason" not in job_dict
    legacy_path = tmp_path / "jobs.json"
    legacy_path.write_text(
        json.dumps({"schema_version": 1, "jobs": [job_dict], "paused_job_ids": [BATCH]}),
        encoding="utf-8",
    )
    job = jobs.JobStore(legacy_path).get_job(BATCH)
    assert job is not None
    assert (job.state, job.pause_reason) == ("paused", None)
    assert (
        jobs.DownstreamJob.from_dict(replace(job, pause_reason=SHARED_FAILURE).to_dict()).pause_reason == SHARED_FAILURE
    )


@pytest.mark.parametrize(("operation", "existing"), [("admit", False), ("admit", True), ("pause", True)])
def test_admission_double_fault_never_leaves_candidate(
    store: jobs.JobStore,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
    existing: bool,
) -> None:
    if existing:
        assert store.admit(REQUEST, job_id=BATCH) == jobs.Added(BATCH)
    prior = store.load()
    orig_update = jobs.JobStore._update_locked

    def fail_commit(self, conn, db, *args, **kwargs):
        orig_update(self, conn, db, *args, **kwargs)
        raise state_db.StateDBError("forced commit failure")

    monkeypatch.setattr(jobs.JobStore, "_update_locked", fail_commit)

    other = replace(REQUEST, items=(jobs.episode_item(None, 42),))
    if operation == "admit":
        assert store.admit(other) == jobs.ADMISSION_PERSISTENCE_FAILURE
    else:
        with pytest.raises(jobs.JobStoreError):
            store.pause_all()
    assert store.load() == prior
    assert jobs.JobStore(store.path).load() == prior
    assert store.exists() is existing
    monkeypatch.undo()
    assert isinstance(store.admit(other), jobs.Added)
    if prior:
        assert jobs.JobStore(store.path).load()[0] == prior[0]


def direct_request(*selectors: str | None) -> jobs.DirectDownloadRequest:
    return jobs.DirectDownloadRequest(
        "TEST",
        "title",
        tuple(
            jobs.DirectItemRequest(str(index), selector, f"Item {index}") for index, selector in enumerate(selectors)
        ),
    )


@pytest.mark.parametrize(
    "selectors",
    [
        (),
        (None, None),
        (None, "S01E01"),
        ("",),
        ("S01",),
        ("S01E01-E02",),
        ("S01E01,S01E02",),
        ("s1e1", "S1E1"),
        ("S01E01\n",),
    ],
)
def test_direct_invalid_selection(tmp_path, selectors):
    with pytest.raises(jobs.DirectRequestValidationError):
        direct_request(*selectors).to_normalized_request(tmp_path)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("service", "EXAMPLE"),
        ("service", "a b"),
        ("title_id", "-option"),
        ("title_id", "https://u:p@host/title"),
        ("title_id", "file:///movie"),
        ("title_id", "http:movie"),
        ("title_id", "https://host/"),
        ("title_id", "/absolute"),
        ("title_id", "a/../b"),
        ("title_id", "a\\b"),
        ("title_id", "a b"),
        ("output_dir", "relative"),
        ("output_dir", "/outside"),
    ],
)
def test_direct_invalid_field(tmp_path, field, value):
    with pytest.raises(jobs.DirectRequestValidationError):
        replace(direct_request(None), **{field: value}).to_normalized_request(tmp_path)


def test_direct_title_and_label_keep_a_harmless_query(tmp_path):
    title = "https://provider.example/show/abc?language=en"
    label = "Extras from https://provider.example/watch?v=abc"
    request = replace(
        direct_request(None),
        title_id=title,
        items=(jobs.DirectItemRequest("0", None, label),),
    )
    normalized = request.to_normalized_request(tmp_path)
    assert (normalized.title_id, normalized.items[0].label) == (title, label)


def test_a_refusal_message_keeps_no_signed_query():
    refused = jobs.Refused(
        "invalid_request",
        "Downloader: HTTP 403 for url: https://cdn.example/seg.mp4?hdnea=fixture",
    )
    assert refused.message == "Downloader: HTTP 403 for url: https://cdn.example/seg.mp4"


def test_direct_path_symlink_and_traversal(tmp_path):
    link = tmp_path / "link"
    link.symlink_to(tmp_path)
    for path in (link / "nested", tmp_path / ".." / tmp_path.name):
        with pytest.raises(jobs.DirectRequestValidationError):
            replace(direct_request(None), output_dir=str(path)).to_normalized_request(tmp_path)


def test_direct_admission_isolation_and_retry(store, tmp_path):
    req = direct_request(" s01e01 ", "S01E02.1").to_normalized_request(tmp_path)
    first = req.items[0]
    assert (first.selector, first.id) == ("S01E01", "direct:TEST:title:0")
    added = store.admit(req)
    assert isinstance(added, jobs.Added)
    assert store.admit(req) == jobs.AlreadyQueued(added.job_id)
    other = replace(req, items=(replace(first, id="direct:TEST:title:renamed"),))
    assert store.admit(other).code == "partial_overlap"
    store.start_child_attempt(added.job_id, "0", "attempt")
    store.fail_child(added.job_id, "0", jobs.classify_failure())
    assert store.admit(other).code == "active_failed_child"
    with pytest.raises(ValueError):
        store.start_child_attempt(added.job_id, "1", "attempt")
    with pytest.raises(ValueError):
        store.reconcile_child_attempt(
            added.job_id,
            "1",
            None,
            jobs.AttemptObservation("queued", attempt_id="attempt"),
        )
    store.retry_items(added.job_id, ["0"])
    for item in req.items:
        store.complete_child(added.job_id, item.id)
    assert store.get_job(added.job_id).children[0].attempt_history == ("attempt",)
    assert isinstance(store.admit(other), jobs.Added)


def test_direct_retry_cannot_overlap_identical_new_job(tmp_path, store):
    req = direct_request(None).to_normalized_request(tmp_path)
    first = store.admit(req)
    store.fail_child(first.job_id, "0", jobs.classify_failure())
    second = store.admit(req)
    refusal = store.stage_activity_retry(first.job_id, req, reserve=lambda: None)
    assert refusal == jobs.Refused(
        "partial_overlap",
        f"Already in active job {second.job_id}: Item 0. Change the selection or wait for that job to finish.",
        second.job_id,
    )


def test_direct_startup_cannot_claim_attempt_twice(tmp_path, store):
    req = direct_request("S1E1", "S1E2").to_normalized_request(tmp_path)
    batch = store.admit(req).job_id
    submission = jobs.Submission("", "TEST", "title", str(tmp_path), (), CREATED)
    for item in req.items:
        store.set_child_submission(batch, item.id, submission)
    (job,) = store.reconcile_startup(lambda *_: jobs.AttemptObservation("completed", attempt_id="claimed"))
    assert all(c.attempt_job_id is None and c.submission == submission for c in job.children)
    store.start_child_attempt(batch, "0", "current")
    with pytest.raises(ValueError):
        store.reconcile_child_attempt(
            batch,
            "0",
            "current",
            jobs.AttemptObservation("completed", attempt_id="wrong"),
        )
    with pytest.raises(ValueError):
        store.reconcile_child_attempt(batch, "0", None, "completed")


def test_direct_store_prefers_qualified_child_identity(tmp_path, store):
    first, second = direct_request("S1E1", "S1E2").items
    req = replace(direct_request(None), items=(replace(first, id="direct:TEST:title:1"), second)).to_normalized_request(
        tmp_path
    )
    batch = store.admit(req).job_id
    job = store.complete_child(batch, req.items[1].id)
    assert [c.state for c in job.children] == ["waiting", "completed"]


@pytest.mark.parametrize(
    "item",
    [
        jobs.DirectItemRequest("", None, "Film"),
        jobs.DirectItemRequest("has space", None, "Film"),
        jobs.DirectItemRequest("id" * 65, None, "Film"),
        jobs.DirectItemRequest("id", None, ""),
        jobs.DirectItemRequest("id", None, "label" * 52),
        jobs.DirectItemRequest("id", None, "x\ny"),
        jobs.DirectItemRequest("id", None, "Bearer private"),
        jobs.DirectItemRequest("id", None, "x" * 32),
    ],
)
def test_direct_invalid_item_identity_and_label(tmp_path, item):
    with pytest.raises(jobs.DirectRequestValidationError):
        replace(direct_request(None), items=(item,)).to_normalized_request(tmp_path)


def test_direct_duplicate_trimmed_ids(tmp_path):
    items = (
        jobs.DirectItemRequest(" x", "S1E1", "One"),
        jobs.DirectItemRequest("x ", "S1E2", "Two"),
    )
    with pytest.raises(jobs.DirectRequestValidationError):
        replace(direct_request(None), items=items).to_normalized_request(tmp_path)


@pytest.mark.parametrize(
    "title",
    [
        "550e8400-e29b-41d4-a716-446655440000",
        "https://www.disneyplus.com/movies/the-lord-of-the-rings-the-fellowship-of-the-ring/550e8400-e29b-41d4-a716-446655440000",
        "https://www.stan.com.au/watch/everything-everywhere-all-at-once-2022",
    ],
)
def test_direct_public_title_ids(tmp_path, title):
    assert replace(direct_request(None), title_id=title).to_normalized_request(tmp_path).title_id == title


@pytest.mark.parametrize(
    "title",
    [
        "https://example.org/a/../b",
        "https://example.org/a/%2e%2e/b",
        "a/%2e%2e/b",
        "https://example.org/a%5Cb",
        "a%20b",
        "eyJheader.payload.signature",
        *[
            "https://example.org/a?" + k + "=x"
            for k in (
                "key",
                "sig",
                "signature",
                "session",
                "auth",
                "credential",
                "jwt",
                "passwd",
            )
        ],
    ],
)
def test_direct_unsafe_title_ids(tmp_path, title):
    with pytest.raises(jobs.DirectRequestValidationError):
        replace(direct_request(None), title_id=title).to_normalized_request(tmp_path)


def test_direct_output_inside_aliased_ancestor(tmp_path):
    alias = tmp_path / "alias"
    alias.symlink_to(tmp_path)
    root = alias / "downloads"
    root.mkdir()
    for selected in (None, str(root / "movie"), str(root.resolve() / "movie")):
        assert jobs.direct_output_path(selected, root) == (Path(selected) if selected else root).resolve()
    (root / "linked").symlink_to(root)
    with pytest.raises(jobs.DirectRequestValidationError):
        jobs.direct_output_path(str(root / "linked" / "movie"), root)


def test_direct_selector_padding(tmp_path, store):
    with pytest.raises(jobs.DirectRequestValidationError):
        direct_request("S1E1", "S01E01").to_normalized_request(tmp_path)
    req = direct_request("S1E1.01").to_normalized_request(tmp_path)
    assert req.items[0].selector == "S01E01.1"
    store.admit(req)
    other = replace(
        direct_request(None),
        items=(jobs.DirectItemRequest("other", "S01E01.1", "Other"),),
    )
    assert store.admit(other.to_normalized_request(tmp_path)).code == "partial_overlap"


def test_reconciliation_cannot_restore_ended_attempt(store, tmp_path):
    batch = store.admit(direct_request(None).to_normalized_request(tmp_path)).job_id
    store.start_child_attempt(batch, "0", "prior")
    store.clear_child_attempt(batch, "0", "prior")
    submission = jobs.Submission("", "TEST", "title", str(tmp_path), (), CREATED)
    store.set_child_submission(batch, "0", submission)
    observed = jobs.AttemptObservation("queued", attempt_id="prior")
    with pytest.raises(jobs.AttemptConflict):
        store.reconcile_child_attempt(batch, "0", None, observed)
    (job,) = store.reconcile_startup(lambda *_: observed)
    assert job.children[0].submission == submission
    assert job.children[0].attempt_job_id is None


def test_direct_stored_selector_normalizes_on_read():
    item = jobs.JobItemRequest.from_dict(
        {
            "id": "direct:TEST:title:old",
            "label": "Episode",
            "sonarr_episode_id": None,
            "selector": "S1E1.01",
        }
    )
    assert item.selector == "S01E01.1"


@pytest.mark.parametrize("rel", ["downloader-111-S01E01", "downloader-111-S01E01/nested", "downloader-audio-1"])
def test_direct_output_rejects_sonarr_namespace(tmp_path, rel):
    with pytest.raises(jobs.DirectRequestValidationError):
        jobs.direct_output_path(str(tmp_path / rel), tmp_path)


def test_convert_legacy_queue_preserves_retry_extra_options() -> None:
    extra = {"options": {"--quality": "720"}, "service_options": {"-B": True}}
    [job] = jobs.convert_legacy_queue({BATCH: {"episodes": [70], "kind": "retry", "extra": extra}})
    assert job.request.runtime_options()["extra"] == extra


@pytest.mark.parametrize("episode", [999, 1000, 9999, 10000])
def test_long_season_selectors(episode):
    from downstream.web import jobs, web

    code = f"S2024E{episode}"
    assert jobs.direct_selector(code.lower()) == code
    assert web.check_programme_map({code: "programme"}, "show") == {code: "programme"}
    assert web.sonarr_sync.service_episode({}, 2024, episode) == code


def test_combined_claim_survives_reload_and_completes_siblings_together(store, tmp_path):
    one, two, three = [jobs.episode_item(None, i) for i in range(1, 4)]
    request = replace(REQUEST, items=(one, two))
    assert store.admit(request, job_id=BATCH).outcome == "added"
    store.claim_episodes(BATCH, one.id, [1, 2, 3])
    restored = jobs.JobStore(tmp_path / "jobs.json")
    assert restored.admit(replace(REQUEST, items=(three,))).outcome == "refused"
    other = replace(REQUEST, items=(jobs.episode_item("other", 3),), sonarr="other")
    assert restored.admit(other).outcome == "added"
    job = restored.complete_child(BATCH, one.id)
    assert [child.state for child in job.children] == ["completed", "completed"]
    assert restored.admit(replace(REQUEST, items=(three,))).outcome == "added"


def test_combined_claim_rejects_another_owner(store):
    one, two = [jobs.episode_item(None, i) for i in (1, 2)]
    assert store.admit(replace(REQUEST, items=(one,)), job_id=BATCH).outcome == "added"
    assert store.admit(replace(REQUEST, items=(two,)), job_id="other").outcome == "added"
    store.claim_episodes(BATCH, one.id, [1, 2])
    with pytest.raises(jobs.AttemptConflict):
        store.claim_episodes("other", two.id, [1, 2])


@pytest.mark.parametrize("bulk", [False, True])
def test_combined_retry_has_only_one_attempt_owner(store, bulk):
    one, two = [jobs.episode_item(None, i) for i in (1, 2)]
    request = replace(REQUEST, items=(one, two))
    store.admit(request, job_id=BATCH)
    store.claim_episodes(BATCH, one.id, [1, 2])
    job = store.fail_child(BATCH, one.id, jobs.FailureClassification("child", "title"))
    assert [child.state for child in job.children] == ["failed", "failed"]
    if bulk:
        store.retry_failed(BATCH)
    else:
        store.retry_item(BATCH, two.id)
    store.claim_episodes(BATCH, two.id, [1, 2])
    with pytest.raises(jobs.AttemptConflict):
        store.claim_episodes(BATCH, one.id, [1, 2])
    job = store.complete_child(BATCH, two.id)
    assert [child.state for child in job.children] == ["completed", "completed"]


def test_combined_retry_can_reselect_after_mapping_correction(store):
    one, two = [jobs.episode_item(None, i) for i in (1, 2)]
    store.admit(replace(REQUEST, items=(one, two)), job_id=BATCH)
    store.claim_episodes(BATCH, one.id, [1, 2])
    store.fail_child(BATCH, one.id, jobs.FailureClassification("child", "title"))
    job = store.retry_item(BATCH, two.id)
    assert not job.find_child(two.id).covered_items
    store.claim_episodes(BATCH, two.id, [2, 3])
    job = store.complete_child(BATCH, two.id)
    assert [c.state for c in job.children] == ["failed", "completed"]


@pytest.mark.parametrize(("observed_status", "expected_state"), [("failed", "failed"), ("cancelled", "stopped")])
def test_reconcile_startup_propagates_combined_terminal_outcome_to_siblings(
    store, tmp_path, observed_status, expected_state
):
    one, two = [jobs.episode_item(None, i) for i in (101, 102)]
    store.admit(replace(REQUEST, items=(one, two)), job_id=BATCH)
    store.claim_episodes(BATCH, one.id, [101, 102])
    store.start_child_attempt(BATCH, one.id, "attempt-1")
    (job,) = store.reconcile_startup(lambda *_: jobs.AttemptObservation(observed_status, attempt_id="attempt-1"))
    assert [child.state for child in job.children] == [expected_state, expected_state]
    assert job.children[1].coverage_owner is False
    assert job.children[1].covered_items == job.children[0].covered_items
    assert job.state in jobs.TERMINAL_JOB_STATES
    reloaded = jobs.JobStore(tmp_path / "jobs.json").get_job(BATCH)
    assert [child.state for child in reloaded.children] == [expected_state, expected_state]


def test_combined_stopped_sibling_is_completed_when_owner_retries(store, tmp_path):
    one, two = [jobs.episode_item(None, i) for i in (1, 2)]
    store.admit(replace(REQUEST, items=(one, two)), job_id=BATCH)
    store.claim_episodes(BATCH, one.id, [1, 2])
    job = store.stop_child(BATCH, one.id)
    assert [child.state for child in job.children] == ["stopped", "stopped"]
    store.retry_item(BATCH, one.id)
    store.claim_episodes(BATCH, one.id, [1, 2])
    job = store.complete_child(BATCH, one.id)
    assert [child.state for child in job.children] == ["completed", "completed"]
    reloaded = jobs.JobStore(tmp_path / "jobs.json").get_job(BATCH)
    assert [child.state for child in reloaded.children] == ["completed", "completed"]


def test_covered_items_and_destination_path_conflicts_refuse_admission_and_retry(store, tmp_path):
    primary = jobs.JobItemRequest(
        "sonarr:10",
        "Episode 10",
        covered_items=("sonarr:10", "sonarr:11"),
        destination_path="/downloads/Show/Season 01/S01E10-E11.mkv",
    )
    res_first = store.admit(replace(REQUEST, items=(primary,)), job_id=BATCH)
    assert isinstance(res_first, jobs.Added)

    # Secondary episode already covered on admission item must refuse even before claim_episodes().
    overlap_req = replace(REQUEST, items=(jobs.episode_item(None, 11),))
    res_overlap = store.admit(overlap_req, job_id="20261214-010000-000001")
    assert isinstance(res_overlap, jobs.Refused) and res_overlap.code == "partial_overlap"

    # Unrelated episode targeting same normalized destination path must refuse with destination_conflict.
    same_dest = jobs.JobItemRequest(
        "sonarr:99",
        "Episode 99",
        destination_path="/downloads//Show/Season 01/S01E10-E11.mkv/",
    )
    res_dest = store.admit(replace(REQUEST, items=(same_dest,)), job_id="20261214-010000-000002")
    assert isinstance(res_dest, jobs.Refused) and res_dest.code == "destination_conflict"

    # Retrying a failed child whose destination is now reserved by another active job is refused cleanly.
    store.fail_child(BATCH, primary.id, jobs.FailureClassification("child", "download"))
    res_second = store.admit(
        replace(
            REQUEST,
            items=(
                jobs.JobItemRequest(
                    "sonarr:50", "Episode 50", destination_path="/downloads/Show/Season 01/S01E10-E11.mkv"
                ),
            ),
        ),
        job_id="20261214-010000-000003",
    )
    assert isinstance(res_second, jobs.Added)
    with pytest.raises(jobs.JobStoreError) as exc_info:
        store.retry_item(BATCH, primary.id)
    assert isinstance(exc_info.value.__cause__, ValueError)
    assert "active elsewhere" in str(exc_info.value.__cause__)


def test_replacing_pending_submission_bumps_attempt_generation(store):
    item = jobs.episode_item(None, 22)
    store.admit(replace(REQUEST, items=(item,)), job_id=BATCH)
    now = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)
    first = jobs.Submission("worker-a", "NF", "title", "/dl", (), now)
    second = jobs.Submission("worker-b", "NF", "title", "/dl", (), now)

    assert store.set_child_submission(BATCH, item.id, first).children[0].attempt_generation == 1
    # Re-setting the identical submission is idempotent.
    assert store.set_child_submission(BATCH, item.id, first).children[0].attempt_generation == 1
    # Replacing a pending submission without clearing it first invalidates the old generation.
    assert store.set_child_submission(BATCH, item.id, second).children[0].attempt_generation == 2
    with pytest.raises(jobs.AttemptConflict):
        store.verify_attempt_ownership(BATCH, item.id, generation=1)

    job = store.start_child_attempt(BATCH, item.id, "attempt-1", backend="worker-b")
    assert job.children[0].attempt_generation == 2
    # Clearing the submission leaves the generation alone.
    assert store.set_child_submission(BATCH, item.id, None).children[0].attempt_generation == 2


def test_attempt_generation_and_ownership_reject_stale_worker_results(store, tmp_path):
    item = jobs.episode_item(None, 21)
    store.admit(replace(REQUEST, items=(item,)), job_id=BATCH)
    now = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)
    store.set_child_submission(BATCH, item.id, jobs.Submission("worker-a", "NF", "title", "/dl", (), now))
    job = store.start_child_attempt(BATCH, item.id, "attempt-1", backend="worker-a")
    assert job.children[0].attempt_generation == 1
    assert (
        store.verify_attempt_ownership(BATCH, item.id, attempt_id="attempt-1", backend="worker-a", generation=1).id
        == job.children[0].id
    )

    # Stale attempt ID, wrong backend, and stale generation are rejected before mutation.
    for kw in (
        {"expected_attempt_id": "attempt-old"},
        {"expected_backend": "worker-b"},
        {"expected_generation": 0},
    ):
        with pytest.raises(jobs.AttemptConflict):
            store.complete_child(BATCH, item.id, **kw)

    # Fail and retry bumps generation monotonically across reload and invalidates attempt-1.
    store.fail_child(
        BATCH,
        item.id,
        jobs.FailureClassification("child", "download"),
        expected_attempt_id="attempt-1",
        expected_backend="worker-a",
        expected_generation=1,
    )
    store.retry_item(BATCH, item.id)
    store.start_child_attempt(BATCH, item.id, "attempt-2", backend="worker-b")
    reloaded = jobs.JobStore(tmp_path / "jobs.json").get_job(BATCH)
    assert reloaded.children[0].attempt_generation == 2

    with pytest.raises(jobs.AttemptConflict):
        store.complete_child(BATCH, item.id, expected_attempt_id="attempt-1", expected_generation=1)
    finished = store.complete_child(
        BATCH, item.id, expected_attempt_id="attempt-2", expected_backend="worker-b", expected_generation=2
    )
    assert finished.children[0].state == "completed"
    with pytest.raises(jobs.AttemptConflict):
        store.complete_child(BATCH, item.id, expected_attempt_id="attempt-2", expected_generation=2)


def test_clear_child_attempt_clears_source_and_resubmit_uses_new_submission(store, tmp_path):
    item = jobs.episode_item(None, 30)
    store.admit(replace(REQUEST, items=(item,)), job_id=BATCH)
    now = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)

    store.set_child_submission(BATCH, item.id, jobs.Submission("worker-a", "STAN", "stan-title", "/dl", (), now))
    started = store.start_child_attempt(BATCH, item.id, "attempt-1", backend="worker-a")
    assert started.children[0].attempt_service == "STAN"
    assert started.children[0].attempt_title == "stan-title"

    cleared = store.clear_child_attempt(BATCH, item.id, "attempt-1")
    child = cleared.children[0]
    assert child.attempt_job_id is None
    assert child.attempt_backend is None
    assert child.attempt_service is None
    assert child.attempt_title is None
    assert child.state == "waiting"

    reloaded = jobs.JobStore(tmp_path / "jobs.json").get_job(BATCH)
    assert reloaded.children[0].attempt_service is None
    assert reloaded.children[0].attempt_title is None

    # Resubmit to a different service and confirm start_child_attempt records the new coordinates.
    store.set_child_submission(BATCH, item.id, jobs.Submission("worker-b", "ATVP", "atvp-title", "/dl", (), now))
    restarted = store.start_child_attempt(BATCH, item.id, "attempt-2", backend="worker-b")
    assert restarted.children[0].attempt_service == "ATVP"
    assert restarted.children[0].attempt_title == "atvp-title"


@pytest.mark.parametrize("via_reconcile", [False, True])
def test_submission_source_precedes_stale_attempt_source(store, via_reconcile):
    item = jobs.episode_item(None, 31)
    store.admit(replace(REQUEST, items=(item,)), job_id=BATCH)
    now = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)

    # Pre-existing source coordinates on the child must not override a newer submission.
    store.set_child_source(BATCH, item.id, "STAN", "stan-old")
    store.set_child_submission(BATCH, item.id, jobs.Submission("worker-b", "ATVP", "atvp-new", "/dl", (), now))

    if via_reconcile:
        job = store.reconcile_child_attempt(
            BATCH,
            item.id,
            None,
            jobs.AttemptObservation("downloading", attempt_id="attempt-reconciled"),
        )
    else:
        job = store.start_child_attempt(BATCH, item.id, "attempt-started", backend="worker-b")

    child = job.children[0]
    assert child.attempt_service == "ATVP"
    assert child.attempt_title == "atvp-new"
    assert child.submission is None


def test_clear_then_resubmit_reconcile_uses_new_submission(store):
    item = jobs.episode_item(None, 32)
    store.admit(replace(REQUEST, items=(item,)), job_id=BATCH)
    now = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)

    store.set_child_submission(BATCH, item.id, jobs.Submission("worker-a", "STAN", "stan-title", "/dl", (), now))
    store.start_child_attempt(BATCH, item.id, "attempt-1", backend="worker-a")
    store.clear_child_attempt(BATCH, item.id, "attempt-1")

    store.set_child_submission(BATCH, item.id, jobs.Submission("worker-b", "NF", "nf-title", "/dl", (), now))
    (reconciled,) = store.reconcile_startup(lambda *_: jobs.AttemptObservation("queued", attempt_id="attempt-2"))
    child = reconciled.children[0]
    assert child.attempt_job_id == "attempt-2"
    assert child.attempt_backend == "worker-b"
    assert child.attempt_service == "NF"
    assert child.attempt_title == "nf-title"


def test_attempt_source_preserved_when_no_submission_present(store):
    item = jobs.episode_item(None, 33)
    store.admit(replace(REQUEST, items=(item,)), job_id=BATCH)

    store.set_child_source(BATCH, item.id, "STAN", "stan-title")
    started = store.start_child_attempt(BATCH, item.id, "attempt-1", backend="worker-a")
    assert started.children[0].attempt_service == "STAN"
    assert started.children[0].attempt_title == "stan-title"

    reconciled = store.reconcile_child_attempt(
        BATCH,
        item.id,
        "attempt-1",
        jobs.AttemptObservation("downloading", attempt_id="attempt-1"),
    )
    assert reconciled.children[0].attempt_service == "STAN"
    assert reconciled.children[0].attempt_title == "stan-title"


def test_terminal_jobs_are_pruned_to_bounded_retention_limit(tmp_path: Path) -> None:
    store = jobs.JobStore(tmp_path / "jobs.json", max_terminal_jobs=3)
    base = datetime(2026, 10, 1, 0, 0, 0, tzinfo=timezone.utc)
    seeded = []
    for index in range(6):
        ts = base + timedelta(minutes=index)
        item = jobs.episode_item(None, index + 1)
        req = jobs.NormalizedJobRequest(None, None, (item,), {"kind": "manual"})
        child = jobs.JobChild(f"done-{index}:{item.id}", item, state="completed")
        seeded.append(jobs.DownstreamJob(1, f"done-{index}", req, (child,), "completed", ts, ts))
    active_item = jobs.episode_item(None, 99)
    active_req = jobs.NormalizedJobRequest(None, None, (active_item,), {"kind": "manual"})
    active_job = jobs.DownstreamJob(
        1,
        "active-keep",
        active_req,
        (jobs.JobChild(f"active-keep:{active_item.id}", active_item, state="waiting"),),
        "waiting",
        base,
        base,
    )
    store.save([*seeded, active_job])

    new_item = jobs.episode_item(None, 100)
    new_req = jobs.NormalizedJobRequest(None, None, (new_item,), {"kind": "manual"})
    assert store.admit(new_req, job_id="new-active", now=base + timedelta(hours=1)).outcome == "added"

    records = store.load()
    active_ids = [j.id for j in records if j.state in jobs.ACTIVE_JOB_STATES]
    terminal_ids = [j.id for j in records if j.state in jobs.TERMINAL_JOB_STATES]
    assert active_ids == ["active-keep", "new-active"]
    assert terminal_ids == ["done-3", "done-4", "done-5"]

    # Completing an active job also enforces the retention cap while preserving the just-completed job.
    finished = store.complete_child("active-keep", active_item.id, now=base + timedelta(hours=2))
    assert finished.state == "completed"
    terminal_after = [j.id for j in store.load() if j.state in jobs.TERMINAL_JOB_STATES]
    assert terminal_after == ["done-4", "done-5", "active-keep"]


def test_prune_terminal_jobs_supports_explicit_count_and_age(tmp_path: Path) -> None:
    store = jobs.JobStore(tmp_path / "jobs.json")
    now = datetime(2026, 12, 15, 0, 0, 0, tzinfo=timezone.utc)
    records = []
    for idx, age_days in enumerate((90, 45, 10, 2)):
        ts = now - timedelta(days=age_days)
        item = jobs.episode_item(None, idx + 1)
        req = jobs.NormalizedJobRequest(None, None, (item,), {"kind": "manual"})
        child = jobs.JobChild(f"term-{idx}:{item.id}", item, state="completed")
        records.append(jobs.DownstreamJob(1, f"term-{idx}", req, (child,), "completed", ts, ts))
    old_active_item = jobs.episode_item(None, 50)
    old_active_req = jobs.NormalizedJobRequest(None, None, (old_active_item,), {"kind": "manual"})
    old_ts = now - timedelta(days=120)
    records.append(
        jobs.DownstreamJob(
            1,
            "old-active",
            old_active_req,
            (jobs.JobChild(f"old-active:{old_active_item.id}", old_active_item, state="waiting"),),
            "waiting",
            old_ts,
            old_ts,
        )
    )
    store.save(records)

    removed = store.prune_terminal_jobs(max_terminal_jobs=2, max_age=timedelta(days=30), now=now)
    assert removed == 2
    assert [j.id for j in store.load()] == ["term-2", "term-3", "old-active"]


def test_migrate_legacy_queue_skips_file_lock_once_migrated_or_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = jobs.JobStore(tmp_path / "jobs.json")
    legacy = tmp_path / "queue.json"

    writes = 0
    orig_write = state_db.StateDB.write

    def counting_write(self: state_db.StateDB, *args: object, **kwargs: object):
        nonlocal writes
        writes += 1
        return orig_write(self, *args, **kwargs)

    monkeypatch.setattr(state_db.StateDB, "write", counting_write)

    # Fresh install (neither state.db jobs_meta nor queue.json): no write transaction needed.
    assert store.migrate_legacy_queue(legacy) == ()
    assert writes == 0

    # First migration runs inside a single db.write() transaction and writes .jobs-migrated (0o600).
    legacy.write_bytes(OLD_QUEUE)
    records = store.migrate_legacy_queue(legacy, converted_at=CONVERTED)
    assert len(records) == 2
    assert writes == 1
    marker = tmp_path / jobs.JOBS_MIGRATED_MARKER
    assert marker.is_file()
    if os.name != "nt":
        assert stat.S_IMODE(marker.stat().st_mode) == 0o600

    # Once migrated, subsequent migrate_legacy_queue calls hit snapshot without writing or reparsing.
    writes = 0
    parses = 0
    orig_decode = jobs._decode_meta_and_rows

    def counting_decode(*args: object, **kwargs: object):
        nonlocal parses
        parses += 1
        return orig_decode(*args, **kwargs)

    monkeypatch.setattr(jobs, "_decode_meta_and_rows", counting_decode)
    assert store.migrate_legacy_queue(legacy) == records
    assert store.migrate_legacy_queue(legacy) == records
    assert writes == 0
    assert parses == 0


def test_rollback_activity_retry_protects_restored_job_from_pruning(tmp_path: Path) -> None:
    store = jobs.JobStore(tmp_path / "jobs.json", max_terminal_jobs=2)
    base = datetime(2026, 10, 1, 0, 0, 0, tzinfo=timezone.utc)
    records = []
    for idx in range(3):
        ts = base + timedelta(minutes=idx)
        item = jobs.episode_item(None, idx + 1)
        req = jobs.NormalizedJobRequest(None, None, (item,), {"kind": "manual"})
        child = jobs.JobChild(
            f"job-{idx}:{item.id}",
            item,
            state="failed" if idx == 0 else "completed",
        )
        records.append(
            jobs.DownstreamJob(
                1,
                f"job-{idx}",
                req,
                (child,),
                "failed" if idx == 0 else "completed",
                ts,
                ts,
            )
        )
    store.save(records)

    staged_result = store.stage_activity_retry("job-0", records[0].request, reserve=lambda: None)
    assert isinstance(staged_result, tuple)
    before, staged = staged_result
    restored = store.rollback_activity_retry(before, staged, [records[0].children[0].request.id])
    assert restored is not None
    assert restored.id == "job-0"
    assert restored.state == "failed"
    assert store.get_job("job-0") is not None


def test_job_store_snapshot_never_stays_stale_after_mid_read_replacement(
    tmp_path: Path,
) -> None:
    store = jobs.JobStore(tmp_path / "jobs.json")
    item1 = jobs.episode_item(None, 1)
    req1 = jobs.NormalizedJobRequest(None, None, (item1,), {"kind": "manual"})
    assert store.admit(req1, job_id="job-old").outcome == "added"
    assert [j.id for j in store.load()] == ["job-old"]

    writer_store = jobs.JobStore(tmp_path / "jobs.json")
    item2 = jobs.episode_item(None, 2)
    req2 = jobs.NormalizedJobRequest(None, None, (item2,), {"kind": "manual"})
    assert writer_store.admit(req2, job_id="job-new").outcome == "added"

    # Revision-validated snapshot immediately sees writes from another JobStore instance.
    assert [j.id for j in store.load()] == ["job-old", "job-new"]


def test_fresh_snapshot_detects_cross_process_sqlite_edit(store: jobs.JobStore) -> None:
    store.save([JOB])
    assert store.load() == (JOB,)
    replacement = replace(JOB, id="x" * len(JOB.id))
    script = """
import json, sys
from pathlib import Path
from downstream.web import jobs

store = jobs.JobStore(Path(sys.argv[1]))
store.save([jobs.DownstreamJob.from_dict(json.loads(sys.argv[2]))])
"""
    proc = subprocess.run(
        [sys.executable, "-c", script, str(store.path), json.dumps(replacement.to_dict())],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert store.load()[0].id == "x" * len(JOB.id)


# ---- SQLite JobStore migration, anti-resurrection, export, and lock ordering (#460) ----


def test_sqlite_jobs_exists_distinguishes_uninitialized_from_empty_after_write(tmp_path: Path) -> None:
    store = jobs.JobStore(tmp_path / "jobs.json")
    assert not store.exists()
    assert not (tmp_path / "state.db").exists()

    # Initializing state.db schema leaves jobs_meta at 0 rows -> still uninitialized.
    db = store._db()
    db.ensure_ready()
    with db.read() as conn:
        assert conn.execute("SELECT COUNT(*) FROM jobs_meta").fetchone()[0] == 0
    assert not store.exists()

    # Explicit empty save inserts jobs_meta row id=1 -> exists() becomes True.
    assert store.save([]) == ()
    assert store.exists()
    assert store.load() == ()
    with db.read() as conn:
        assert conn.execute("SELECT COUNT(*) FROM jobs_meta").fetchone()[0] == 1


def test_sqlite_one_time_import_archives_jobs_bak_and_queue_with_private_mode(tmp_path: Path) -> None:
    jobs_path = tmp_path / "jobs.json"
    bak_path = tmp_path / "jobs.json.bak"
    queue_path = tmp_path / "queue.json"
    legacy_doc = {
        "schema_version": 1,
        "paused_all": False,
        "paused_job_ids": [JOB.id],
        "legacy_migrated": True,
        "jobs": [JOB.to_dict()],
    }
    raw = json.dumps(legacy_doc).encode("utf-8")
    jobs_path.write_bytes(raw)
    bak_path.write_bytes(raw)
    queue_path.write_bytes(OLD_QUEUE)
    if os.name != "nt":
        jobs_path.chmod(0o644)
        bak_path.chmod(0o644)

    store = jobs.JobStore(jobs_path)
    assert store.load() == (JOB,)
    assert store.exists()
    assert store.pause_state() == (False, (JOB.id,))
    assert store._load_document().legacy_migrated is True

    # Legacy files archived and private permissions preserved on jobs.json* and .jobs-migrated.
    assert not jobs_path.exists()
    assert not bak_path.exists()
    assert not queue_path.exists()
    archived_jobs = tmp_path / "jobs.json.migrated"
    archived_bak = tmp_path / "jobs.json.bak.migrated"
    archived_queue = tmp_path / "queue.json.migrated"
    marker = tmp_path / jobs.JOBS_MIGRATED_MARKER
    assert archived_jobs.is_file() and archived_bak.is_file() and archived_queue.is_file() and marker.is_file()
    if os.name != "nt":
        assert stat.S_IMODE(archived_jobs.stat().st_mode) == 0o600
        assert stat.S_IMODE(archived_bak.stat().st_mode) == 0o600
        assert stat.S_IMODE(marker.stat().st_mode) == 0o600


def test_sqlite_one_time_import_falls_back_to_bak_file(tmp_path: Path) -> None:
    jobs_path = tmp_path / "jobs.json"
    bak_path = tmp_path / "jobs.json.bak"
    bak_path.write_text(json.dumps({"schema_version": 1, "jobs": [JOB.to_dict()]}), encoding="utf-8")

    store = jobs.JobStore(jobs_path)
    assert store.load() == (JOB,)
    assert not bak_path.exists()
    assert (tmp_path / "jobs.json.bak.migrated").is_file()


def test_sqlite_import_corrupt_jobs_json_fails_closed_without_archiving_or_marking(tmp_path: Path) -> None:
    jobs_path = tmp_path / "jobs.json"
    bak_path = tmp_path / "jobs.json.bak"
    queue_path = tmp_path / "queue.json"
    jobs_path.write_bytes(b"{corrupt")
    bak_path.write_bytes(b"{also-corrupt")
    queue_path.write_bytes(OLD_QUEUE)

    store = jobs.JobStore(jobs_path)
    with pytest.raises(jobs.JobStoreError):
        store.load()

    assert jobs_path.read_bytes() == b"{corrupt"
    assert bak_path.read_bytes() == b"{also-corrupt"
    assert queue_path.read_bytes() == OLD_QUEUE
    assert not (tmp_path / "jobs.json.migrated").exists()
    assert not (tmp_path / jobs.JOBS_MIGRATED_MARKER).exists()
    db = store._db()
    with db.read() as conn:
        assert conn.execute("SELECT COUNT(*) FROM jobs_meta").fetchone()[0] == 0
        assert (
            conn.execute("SELECT COUNT(*) FROM schema_migrations WHERE store = ?", (state_db.JOBS_STORE,)).fetchone()[0]
            == 0
        )


def test_sqlite_anti_resurrection_on_corrupt_state_db_quarantine(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    jobs_path = tmp_path / "jobs.json"
    queue_path = tmp_path / "queue.json"
    queue_path.write_bytes(OLD_QUEUE)

    store = jobs.JobStore(jobs_path)
    migrated = store.migrate_legacy_queue(queue_path, converted_at=CONVERTED)
    assert len(migrated) == 2
    assert (tmp_path / jobs.JOBS_MIGRATED_MARKER).is_file()

    # Corrupt state.db on disk after closing handles.
    db_path = tmp_path / "state.db"
    store._db().close()
    for suffix in ("-wal", "-shm"):
        Path(f"{db_path}{suffix}").unlink(missing_ok=True)
    db_path.write_bytes(b"corrupt sqlite database header" * 64)

    fresh_store = jobs.JobStore(jobs_path)
    with caplog.at_level("ERROR", logger="downstream.web.jobs"):
        assert fresh_store.migrate_legacy_queue(queue_path) == ()

    assert fresh_store.exists()
    assert fresh_store.is_paused_all() is True
    assert fresh_store._load_document().legacy_migrated is True
    assert list(tmp_path.glob("state.db.corrupt-*"))
    assert any("paused_all=1" in rec.message and "legacy_migrated=1" in rec.message for rec in caplog.records)


@pytest.mark.parametrize("marker_name", [jobs.JOBS_MIGRATED_MARKER, "jobs.json.migrated"])
def test_sqlite_anti_resurrection_on_missing_state_db_with_marker(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, marker_name: str
) -> None:
    jobs_path = tmp_path / "jobs.json"
    queue_path = tmp_path / "queue.json"
    queue_path.write_bytes(OLD_QUEUE)
    (tmp_path / marker_name).write_text("1\n", encoding="utf-8")

    store = jobs.JobStore(jobs_path)
    with caplog.at_level("ERROR", logger="downstream.web.jobs"):
        assert store.migrate_legacy_queue(queue_path) == ()

    assert store.exists()
    assert store.is_paused_all() is True
    assert store._load_document().legacy_migrated is True
    assert store.load() == ()
    assert any("paused_all=1" in rec.message and "legacy_migrated=1" in rec.message for rec in caplog.records)


def test_export_jobs_json_round_trips_and_refuses_queue_json(tmp_path: Path) -> None:
    src_dir = tmp_path / "src"
    dst_dir = tmp_path / "dst"
    src_dir.mkdir()
    dst_dir.mkdir()

    src_store = jobs.JobStore(src_dir / "jobs.json")
    second = replace(JOB, id="job-2", children=(replace(CHILD, id="child-2"),))
    src_store.save([JOB, second])
    src_store.set_job_paused(JOB.id, True, reason=SHARED_FAILURE)
    src_store.pause_all()

    exported = src_store.export_jobs_json(dst_dir / "jobs.json")
    assert exported == dst_dir / "jobs.json"
    if os.name != "nt":
        assert stat.S_IMODE(exported.stat().st_mode) == 0o600

    with pytest.raises(jobs.JobStoreError):
        src_store.export_jobs_json(dst_dir / jobs.LEGACY_QUEUE_FILENAME)

    restored_store = jobs.JobStore(dst_dir / "jobs.json")
    assert restored_store.load() == src_store.load()
    assert restored_store.pause_state() == src_store.pause_state()


def test_lock_ordering_resolves_max_terminal_jobs_before_db_write_and_holds_capacity_lock_outer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from downstream.web.coordinator import JobCoordinator

    limit_saw_db_write_locked: list[bool] = []
    coord = JobCoordinator(data_dir=tmp_path, capacity_limit=1)
    db = coord.state_db()
    orig_limit = coord._terminal_job_limit

    def spy_limit() -> int:
        limit_saw_db_write_locked.append(db._write_lock.locked())
        return orig_limit()

    monkeypatch.setattr(coord, "_terminal_job_limit", spy_limit)
    store = jobs.JobStore(tmp_path / "jobs.json", max_terminal_jobs=spy_limit)

    cap_lock_held_at_db_write: list[bool] = []
    orig_db_write = db.write

    def spy_db_write(*args: object, **kwargs: object):
        cap_lock_held_at_db_write.append(coord.capacity_lock.locked())
        return orig_db_write(*args, **kwargs)

    monkeypatch.setattr(db, "write", spy_db_write)

    req1 = jobs.NormalizedJobRequest(None, None, (jobs.episode_item(None, 1),), {"kind": "manual"})
    req2 = jobs.NormalizedJobRequest(None, None, (jobs.episode_item(None, 2),), {"kind": "manual"})
    assert isinstance(coord.admit_download(req1, "20261215-000001-aaaaaa", store=store), jobs.Added)
    assert cap_lock_held_at_db_write == [True]
    assert limit_saw_db_write_locked and all(locked is False for locked in limit_saw_db_write_locked)

    # At capacity: a new job is refused with capacity_full, while duplicate of req1 still returns AlreadyQueued.
    refused = coord.admit_download(req2, "20261215-000002-bbbbbb", store=store)
    assert isinstance(refused, jobs.Refused) and refused.code == "capacity_full"
    dup = coord.admit_download(req1, "20261215-000003-cccccc", store=store)
    assert isinstance(dup, jobs.AlreadyQueued) and dup.job_id == "20261215-000001-aaaaaa"


def test_lock_ordering_in_grouped_downloads_and_stage_activity_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from downstream.web import web
    from downstream.web.coordinator import JobCoordinator

    coord = JobCoordinator(data_dir=tmp_path, capacity_limit=1)
    store = coord.job_store()
    db = coord.state_db()
    lock_states: list[tuple[bool, bool]] = []
    orig_db_write = db.write

    def spy_db_write(*args: object, **kwargs: object):
        lock_states.append((coord.jobs_lock.locked(), coord.capacity_lock.locked()))
        return orig_db_write(*args, **kwargs)

    monkeypatch.setattr(db, "write", spy_db_write)
    monkeypatch.setattr(web, "start_admitted_download", lambda *a, **kw: None)

    # 1. admit_v1_grouped_downloads acquires jobs_lock -> capacity_lock outer to db.write().
    res = web.admit_v1_grouped_downloads(
        [([10], {"kind": "manual"})],
        lambda: None,
        deadline=jobs.monotonic() + 5.0,
        cancelled=threading.Event(),
        coordinator=coord,
    )
    assert res["outcome"] == "added"
    assert lock_states and all(jl and cl for jl, cl in lock_states)

    # Duplicate at capacity still returns already_queued.
    coord.running_jobs[res["job_id"]] = {}
    dup_res = web.admit_v1_grouped_downloads(
        [([10], {"kind": "manual"})],
        lambda: None,
        deadline=jobs.monotonic() + 5.0,
        cancelled=threading.Event(),
        coordinator=coord,
    )
    assert dup_res == {"outcome": "already_queued", "job_id": res["job_id"]}

    # 2. stage_activity_retry acquires jobs_lock -> capacity_lock outer to db.write().
    coord.running_jobs.clear()
    coord.reserved_starts.clear()
    store.fail_child(res["job_id"], jobs.episode_item(None, 10).id, jobs.FailureClassification("child", "download"))
    lock_states.clear()
    retry_req = web.v1_download_request([10], {"kind": "manual"})
    staged = web.stage_activity_retry(store, res["job_id"], retry_req, coordinator=coord)
    assert isinstance(staged, tuple) and staged[0] is True
    assert lock_states == [(True, True)]

    # Duplicate activity retry at capacity still returns AlreadyQueued.
    dup_retry = web.stage_activity_retry(store, res["job_id"], retry_req, coordinator=coord)
    assert dup_retry == jobs.AlreadyQueued(res["job_id"])


def test_migration_marker_takes_precedence_over_leftover_legacy_jobs_file(tmp_path: Path) -> None:
    jobs_path = tmp_path / "jobs.json"
    store = jobs.JobStore(jobs_path)
    store.admit(REQUEST, job_id=BATCH, now=CREATED)
    stale_export = tmp_path / "stale.json"
    store.export_jobs_json(stale_export)

    # Simulate an already-migrated installation where state.db was lost/recreated while a leftover
    # jobs.json and .jobs-migrated marker remain on disk.
    state_db.StateDB.for_path(tmp_path / "state.db").close()
    for suffix in ("", "-wal", "-shm"):
        p = Path(f"{tmp_path / 'state.db'}{suffix}")
        if p.exists():
            p.unlink()
    jobs_path.write_bytes(stale_export.read_bytes())
    (tmp_path / jobs.JOBS_MIGRATED_MARKER).write_text("1\n", encoding="utf-8")

    reopened = jobs.JobStore(jobs_path)
    assert reopened.load() == ()
    assert reopened.pause_state() == (True, ())
    assert reopened._load_document().legacy_migrated is True
