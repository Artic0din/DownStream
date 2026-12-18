"""Unit and integration tests for downstream.web.state_db (PR-0 / #453)."""

from __future__ import annotations

import asyncio
import gc
import json
import logging
import os
import sqlite3
import stat
import threading
import weakref
from pathlib import Path

import aiohttp.test_utils
import pytest

from downstream.web import state_db
from downstream.web.coordinator import JobCoordinator
from downstream.web.state_db import StateDB, StateDBError


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def test_state_db_opens_wal_full_and_private_permissions(tmp_path: Path):
    db_path = tmp_path / "state.db"
    db = StateDB.for_path(db_path)
    try:
        with db.read() as conn:
            journal = conn.execute("PRAGMA journal_mode").fetchone()[0].lower()
            synchronous = conn.execute("PRAGMA synchronous").fetchone()[0]
            fk = conn.execute("PRAGMA foreign_keys").fetchone()[0]
            mmap = conn.execute("PRAGMA mmap_size").fetchone()[0]
            busy = conn.execute("PRAGMA busy_timeout").fetchone()[0]
            user_ver = conn.execute("PRAGMA user_version").fetchone()[0]
        assert journal == "wal"
        assert synchronous == 2  # FULL
        assert fk == 1
        assert mmap == 0
        assert busy >= 10000
        assert user_ver == state_db.SCHEMA_VERSION
        if os.name != "nt":
            assert _mode(db_path) == 0o600
            for suffix in ("-wal", "-shm"):
                sidecar = Path(f"{db_path}{suffix}")
                if sidecar.exists():
                    assert _mode(sidecar) == 0o600
    finally:
        db.close()


@pytest.mark.parametrize("fstype", ["nfs", "nfs4", "cifs", "smb3", "fuse.sshfs", "9p"])
def test_network_fs_denylist_falls_back_to_delete_extra(tmp_path: Path, monkeypatch, caplog, fstype: str):
    monkeypatch.setattr(state_db, "_detect_filesystem_type", lambda _path: fstype)
    db_path = tmp_path / f"net-{fstype}.db"
    with caplog.at_level(logging.WARNING, logger="downstream.web.state_db"):
        db = StateDB(db_path)
        try:
            with db.read() as conn:
                journal = conn.execute("PRAGMA journal_mode").fetchone()[0].lower()
                synchronous = conn.execute("PRAGMA synchronous").fetchone()[0]
            assert journal == "delete"
            assert synchronous == 3  # EXTRA
            assert db.journal_mode == "delete"
            assert any(fstype in rec.message for rec in caplog.records)
        finally:
            db.close()


@pytest.mark.parametrize("fstype", ["btrfs", "ext4", "xfs", "zfs", "apfs", "tmpfs", "overlay"])
def test_local_filesystems_use_wal_full(tmp_path: Path, monkeypatch, fstype: str):
    monkeypatch.setattr(state_db, "_detect_filesystem_type", lambda _path: fstype)
    db_path = tmp_path / f"local-{fstype}.db"
    db = StateDB(db_path)
    try:
        assert db.journal_mode == "wal"
        with db.read() as conn:
            assert conn.execute("PRAGMA synchronous").fetchone()[0] == 2
    finally:
        db.close()


def test_proc_mounts_prefers_active_overmount(tmp_path: Path, monkeypatch):
    mounts = tmp_path / "mounts"
    mounts.write_text(
        "/dev/sda1 /data ext4 rw 0 0\nnas:/export /data nfs4 rw 0 0\n",
        encoding="utf-8",
    )
    orig_path = state_db.Path

    class _FakePath(type(Path())):
        def __new__(cls, *args, **kwargs):
            if args == ("/proc/mounts",):
                return mounts
            return orig_path(*args, **kwargs)

    monkeypatch.setattr(state_db, "Path", _FakePath)
    assert state_db._detect_filesystem_type(orig_path("/data/state.db")) == "nfs4"


def test_loose_existing_corrupt_sidecar_is_tightened_on_open(tmp_path: Path):
    if os.name == "nt" or os.geteuid() == 0:
        pytest.skip("POSIX non-root chmod test")
    db_path = tmp_path / "state.db"
    old_corrupt = tmp_path / "state.db.corrupt-20260101-000000-000000"
    old_corrupt.write_bytes(b"corrupt")
    os.chmod(old_corrupt, 0o644)
    db = StateDB(db_path)
    try:
        db.ensure_ready()
        assert _mode(old_corrupt) == 0o600
    finally:
        db.close()


def test_state_db_gc_evicts_from_registry_without_reference_cycle(tmp_path: Path):
    db_path = (tmp_path / "gc.db").resolve()
    db = StateDB.for_path(db_path)
    db.ensure_ready()
    ref = weakref.ref(db)
    del db
    gc.collect()
    assert ref() is None
    assert db_path not in state_db._REGISTRY


def test_sqlite_errors_convert_to_state_db_error_subclassing_oserror(tmp_path: Path):
    db = StateDB(tmp_path / "state.db")
    try:
        with pytest.raises(OSError) as exc_info:
            with db.write() as conn:
                conn.execute(
                    "INSERT INTO schema_migrations(store, source_path, migrated_at, row_count) VALUES (NULL, 'x', 'now', 0)"
                )
        err = exc_info.value
        assert isinstance(err, StateDBError)
        assert isinstance(err, OSError)
        assert isinstance(err.__cause__, sqlite3.Error)
        assert err.sqlite_errorcode is not None
    finally:
        db.close()


def test_readonly_database_raises_state_db_error_without_quarantine(tmp_path: Path):
    if os.name == "nt" or os.geteuid() == 0:
        pytest.skip("POSIX non-root chmod test")
    db_path = tmp_path / "ro.db"
    seed = StateDB(db_path)
    with seed.write() as conn:
        seed.bump_revision(conn, "ro")
    seed.close()

    os.chmod(db_path, 0o400)
    os.chmod(tmp_path, 0o500)
    ro_db = StateDB(db_path)
    try:
        with pytest.raises(StateDBError):
            with ro_db.write() as conn:
                ro_db.bump_revision(conn, "ro")
        assert not list(tmp_path.glob("ro.db.corrupt-*"))
    finally:
        ro_db.close()
        os.chmod(tmp_path, 0o700)
        os.chmod(db_path, 0o600)


def test_busy_database_is_not_quarantined(tmp_path: Path):
    db_path = tmp_path / "state.db"
    seed = StateDB(db_path)
    with seed.write() as conn:
        rev = seed.bump_revision(conn, "runs")
    assert rev == 1
    seed.close()

    blocker = sqlite3.connect(db_path, isolation_level=None)
    try:
        blocker.execute("BEGIN EXCLUSIVE")
        busy_db = StateDB(db_path, busy_timeout_ms=50)
        try:
            with pytest.raises(StateDBError):
                busy_db.ensure_ready()
            assert not list(tmp_path.glob("state.db.corrupt-*"))
            assert db_path.exists()
        finally:
            busy_db.close()
    finally:
        blocker.execute("ROLLBACK")
        blocker.close()

    # Original data survived untouched.
    check = StateDB(db_path)
    try:
        with check.read() as conn:
            assert check.read_revision(conn, "runs") == 1
    finally:
        check.close()


def test_notadb_file_is_quarantined_and_recreated(tmp_path: Path):
    db_path = tmp_path / "state.db"
    db_path.write_bytes(b"definitely not a sqlite database header" * 100)
    if os.name != "nt":
        os.chmod(db_path, 0o644)

    recovered: list[Path] = []
    db = StateDB(db_path)
    db.register_corruption_handler(lambda quarantined: recovered.append(quarantined))
    try:
        db.ensure_ready()
        assert db.recovered_from_corruption is True
        assert db.quarantined_path is not None
        assert db.quarantined_path.exists()
        assert recovered == [db.quarantined_path]
        if os.name != "nt":
            assert _mode(db.quarantined_path) == 0o600
            assert _mode(db_path) == 0o600
        with db.read() as conn:
            assert conn.execute("PRAGMA quick_check(1)").fetchall() == [("ok",)]
    finally:
        db.close()


def test_corrupt_page_detected_by_quick_check_row_is_quarantined(tmp_path: Path):
    db_path = tmp_path / "state.db"
    seed = StateDB(db_path)
    with seed.write() as conn:
        conn.execute("CREATE TABLE scratch_corrupt (k TEXT PRIMARY KEY, v TEXT NOT NULL)")
        for i in range(400):
            conn.execute("INSERT INTO scratch_corrupt VALUES (?, ?)", (f"k{i:04d}", "x" * 200))
    seed.close()

    # Corrupt a non-header data page so sqlite3.connect() succeeds, while PRAGMA quick_check(1) returns a text row != 'ok'.
    raw = bytearray(db_path.read_bytes())
    assert len(raw) >= 16384
    raw[8192 : 8192 + 128] = b"\xff" * 128
    db_path.write_bytes(bytes(raw))

    db = StateDB(db_path)
    try:
        db.ensure_ready()
        assert db.recovered_from_corruption is True
        assert db.quarantined_path is not None
        assert db.quarantined_path.exists()
        with db.read() as conn:
            assert conn.execute("PRAGMA quick_check(1)").fetchall() == [("ok",)]
    finally:
        db.close()


def test_write_runs_corruption_handlers_before_transaction_even_if_write_fails(tmp_path: Path):
    db_path = tmp_path / "state.db"
    db_path.write_bytes(b"corrupt header bytes" * 100)

    order: list[str] = []
    db = StateDB(db_path)

    def on_corrupt(_quarantined: Path) -> None:
        order.append("handler")
        with db.write() as conn:
            conn.execute("CREATE TABLE recovered_flag (val INTEGER NOT NULL)")
            conn.execute("INSERT INTO recovered_flag VALUES (1)")

    db.register_corruption_handler(on_corrupt)
    try:
        with pytest.raises(RuntimeError, match="caller boom"):
            with db.write() as conn:
                order.append("caller_write")
                assert conn.execute("SELECT val FROM recovered_flag").fetchone() == (1,)
                raise RuntimeError("caller boom")
        assert order == ["handler", "caller_write"]
    finally:
        db.close()


def test_store_revisions_and_cache_token_are_consistent_across_threads(tmp_path: Path):
    db_path = tmp_path / "state.db"
    db = StateDB.for_path(db_path)
    try:
        with db.read() as conn:
            t0 = db.cache_token(conn, "movies")
        assert t0[2] == 0

        tokens_from_worker: list[tuple[Path, int, int]] = []

        def writer():
            with db.write() as wconn:
                r = db.bump_revision(wconn, "movies")
                assert r == 1
            with db.read() as rconn:
                tokens_from_worker.append(db.cache_token(rconn, "movies"))

        t = threading.Thread(target=writer)
        t.start()
        t.join()

        with db.read() as conn:
            t1 = db.cache_token(conn, "movies")
        assert t1 == tokens_from_worker[0]
        assert t1[2] == 1
        assert t1 != t0
    finally:
        db.close()


def test_write_rolls_back_on_base_exception(tmp_path: Path):
    db = StateDB(tmp_path / "state.db")
    try:

        class _Abort(BaseException):
            pass

        with pytest.raises(_Abort):
            with db.write() as conn:
                db.bump_revision(conn, "inbox")
                raise _Abort()

        with db.read() as conn:
            assert db.read_revision(conn, "inbox") == 0
    finally:
        db.close()


def test_16_thread_concurrent_read_write_stress(tmp_path: Path):
    db = StateDB.for_path(tmp_path / "state.db")
    errors: list[BaseException] = []
    threads_count = 16
    ops_per_thread = 50

    def worker(idx: int):
        try:
            for step in range(ops_per_thread):
                with db.write() as conn:
                    db.bump_revision(conn, "stress")
                if step % 5 == 0:
                    with db.read() as conn:
                        val = db.read_revision(conn, "stress")
                        assert val >= 1
        except BaseException as exc:
            errors.append(exc)

    try:
        threads = [threading.Thread(target=worker, args=(i,)) for i in range(threads_count)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert not errors
        with db.read() as conn:
            assert db.read_revision(conn, "stress") == threads_count * ops_per_thread
    finally:
        db.close()


def test_registry_shares_instance_for_resolved_and_symlinked_paths(tmp_path: Path):
    real_dir = tmp_path / "real"
    real_dir.mkdir()
    link_dir = tmp_path / "link"
    link_dir.symlink_to(real_dir)

    db1 = StateDB.for_path(real_dir / "state.db")
    db2 = StateDB.for_path(link_dir / "state.db")
    try:
        assert db1 is db2
    finally:
        db1.close()


def test_coordinator_state_db_tracks_dynamic_data_dir(tmp_path: Path):
    d1 = tmp_path / "d1"
    d2 = tmp_path / "d2"
    d1.mkdir()
    d2.mkdir()
    current = [d1]
    coord = JobCoordinator(data_dir=lambda: current[0])
    try:
        db1 = coord.state_db()
        assert db1.path == (d1 / "state.db").resolve()
        current[0] = d2
        db2 = coord.state_db()
        assert db2.path == (d2 / "state.db").resolve()
        assert db2 is not db1
    finally:
        coord.close_state_db()
        db1.close()


def test_migrate_store_validates_row_counts_and_is_idempotent(tmp_path: Path, caplog):
    db = StateDB(tmp_path / "state.db")
    try:
        with db.write() as conn:
            conn.execute("CREATE TABLE demo (k TEXT PRIMARY KEY, v TEXT NOT NULL)")

        bad_src = tmp_path / "bad.json"
        bad_src.write_text('{"a": null}', encoding="utf-8")

        # 1) Plain INSERT fails on NOT NULL -> rolls back, no marker, source kept intact.
        with pytest.raises(StateDBError):
            db.migrate_store(
                "demo_bad",
                bad_src,
                lambda _p: [("a", None)],
                lambda conn, rows: sum(
                    conn.execute("INSERT INTO demo(k, v) VALUES (?, ?)", row).rowcount for row in rows
                ),
            )
        assert bad_src.exists()
        assert not (tmp_path / "bad.json.migrated").exists()
        assert not db.is_migrated("demo_bad")

        # 2) Row-count mismatch rolls back without marking migrated.
        mismatch_src = tmp_path / "mismatch.json"
        mismatch_src.write_text("{}", encoding="utf-8")
        with pytest.raises(StateDBError):
            db.migrate_store(
                "demo_mismatch",
                mismatch_src,
                lambda _p: [("a", "1"), ("b", "2")],
                lambda conn, rows: conn.execute("INSERT INTO demo(k, v) VALUES (?, ?)", rows[0]).rowcount,
            )
        assert mismatch_src.exists()
        assert not db.is_migrated("demo_mismatch")

        # 3) Valid migration commits atomically and archives source preserving 0o600.
        ok_src = tmp_path / "ok.json"
        ok_src.write_text("{}", encoding="utf-8")
        if os.name != "nt":
            os.chmod(ok_src, 0o600)
        migrated = db.migrate_store(
            "demo_ok",
            ok_src,
            lambda _p: [("a", "1"), ("b", "2")],
            lambda conn, rows: sum(conn.execute("INSERT INTO demo(k, v) VALUES (?, ?)", row).rowcount for row in rows),
        )
        assert migrated is True
        assert db.is_migrated("demo_ok")
        assert not ok_src.exists()
        archived = tmp_path / "ok.json.migrated"
        assert archived.exists()
        if os.name != "nt":
            assert _mode(archived) == 0o600

        # 4) Reappearing legacy file after migration logs warning and does NOT re-import.
        ok_src.write_text('{"reappeared": true}', encoding="utf-8")
        with caplog.at_level(logging.WARNING, logger="downstream.web.state_db"):
            again = db.migrate_store(
                "demo_ok",
                ok_src,
                lambda _p: [("c", "3")],
                lambda conn, rows: sum(
                    conn.execute("INSERT INTO demo(k, v) VALUES (?, ?)", row).rowcount for row in rows
                ),
            )
        assert again is False
        assert any("demo_ok" in rec.message for rec in caplog.records)
        with db.read() as conn:
            assert conn.execute("SELECT COUNT(*) FROM demo").fetchone()[0] == 2

        # 5) Interrupted post-commit archive finishes rename on next call without re-importing.
        archived.unlink()
        assert ok_src.exists()
        again2 = db.migrate_store(
            "demo_ok",
            ok_src,
            lambda _p: [("d", "4")],
            lambda conn, rows: sum(conn.execute("INSERT INTO demo(k, v) VALUES (?, ?)", row).rowcount for row in rows),
        )
        assert again2 is False
        assert not ok_src.exists()
        assert archived.exists()

        # 6) Fresh install (row_count=0) warns and leaves a later-appearing legacy file untouched.
        fresh_src = tmp_path / "fresh.json"
        assert db.migrate_store("demo_fresh", fresh_src, lambda _p: [], lambda _c, _r: 0) is False
        fresh_src.write_text('{"late": true}', encoding="utf-8")
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="downstream.web.state_db"):
            assert db.migrate_store("demo_fresh", fresh_src, lambda _p: [], lambda _c, _r: 0) is False
        assert fresh_src.exists()
        assert not (tmp_path / "fresh.json.migrated").exists()
        assert any("demo_fresh" in rec.message for rec in caplog.records)
    finally:
        db.close()


def test_backup_to_produces_consistent_private_snapshot(tmp_path: Path):
    db = StateDB(tmp_path / "state.db")
    try:
        with db.write() as conn:
            db.bump_revision(conn, "runs")
            db.bump_revision(conn, "runs")
        dest = tmp_path / "backups" / "state-copy.db"
        out = db.backup_to(dest)
        assert out == dest
        assert dest.exists()
        if os.name != "nt":
            assert _mode(dest) == 0o600
        snap = sqlite3.connect(dest)
        try:
            assert snap.execute("PRAGMA quick_check(1)").fetchall() == [("ok",)]
            assert snap.execute("SELECT rev FROM store_revisions WHERE store='runs'").fetchone()[0] == 2
        finally:
            snap.close()
    finally:
        db.close()


def test_dead_thread_pruning_and_cross_thread_close(tmp_path: Path):
    db = StateDB(tmp_path / "state.db")
    try:

        def short_lived():
            with db.write() as conn:
                db.bump_revision(conn, "threads")

        for _ in range(5):
            t = threading.Thread(target=short_lived)
            t.start()
            t.join()

        # Touch from main thread triggers dead-thread pruning; cross-thread close raises no ProgrammingError.
        with db.read() as conn:
            assert db.read_revision(conn, "threads") == 5
        assert db.open_connection_count() == 1
    finally:
        db.close()
    assert db.open_connection_count() == 0


def test_build_app_startup_and_shutdown_lifecycle_order(tmp_path: Path, monkeypatch):
    from downstream.downloader.core.engine import FakeEngine
    from downstream.web import web as web_mod

    events: list[str] = []
    loop_started_evt: asyncio.Event | None = None
    coord = JobCoordinator(data_dir=tmp_path, engine=FakeEngine())
    db = coord.state_db()
    orig_migrate = db.migrate_all
    orig_close_locked = db._close_locked

    def tracked_migrate():
        events.append("migrate_all")
        return orig_migrate()

    def tracked_close_locked():
        events.append("state_db_close")
        return orig_close_locked()

    monkeypatch.setattr(db, "migrate_all", tracked_migrate)
    monkeypatch.setattr(db, "_close_locked", tracked_close_locked)
    monkeypatch.setattr(web_mod, "resume_queue", lambda coordinator=None: (events.append("restore_queue"), 0)[1])

    async def probe_loop():
        events.append("loop_started")
        if loop_started_evt is not None:
            loop_started_evt.set()
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            events.append("loop_stopped")
            raise

    coord.loops.register("probe_loop", probe_loop)

    async def run():
        nonlocal loop_started_evt
        loop_started_evt = asyncio.Event()
        app = web_mod.build_app(coordinator=coord, register_loops=False)
        server = aiohttp.test_utils.TestServer(app)
        await server.start_server()
        await asyncio.wait_for(loop_started_evt.wait(), timeout=2.0)
        await server.close()

    asyncio.run(run())

    assert events.index("migrate_all") < events.index("restore_queue")
    assert events.index("restore_queue") < events.index("loop_started")
    assert events.index("loop_stopped") < events.index("state_db_close")


def test_shared_coordinator_state_db_refcounts_cleanup(tmp_path: Path, monkeypatch):
    from downstream.downloader.core.engine import FakeEngine
    from downstream.web import web as web_mod

    coord = JobCoordinator(data_dir=tmp_path, engine=FakeEngine())
    db = coord.state_db()
    closes: list[int] = []
    orig_close_locked = db._close_locked
    monkeypatch.setattr(db, "_close_locked", lambda: (closes.append(1), orig_close_locked())[1])
    monkeypatch.setattr(web_mod, "resume_queue", lambda coordinator=None: 0)

    async def run():
        app1 = web_mod.build_app(coordinator=coord, register_loops=False)
        app2 = web_mod.build_app(coordinator=coord, register_loops=False)
        s1 = aiohttp.test_utils.TestServer(app1)
        s2 = aiohttp.test_utils.TestServer(app2)
        await s1.start_server()
        await s2.start_server()
        await s1.close()
        assert closes == []  # app2 still active
        await s2.close()
        assert len(closes) == 1  # last app closed

    asyncio.run(run())


def test_state_db_cleanup_ctx_releases_refcount_when_migrate_raises(tmp_path: Path, monkeypatch):
    from downstream.downloader.core.engine import FakeEngine
    from downstream.web import web as web_mod

    coord = JobCoordinator(data_dir=tmp_path, engine=FakeEngine())
    db = coord.state_db()
    monkeypatch.setattr(db, "migrate_all", lambda: (_ for _ in ()).throw(StateDBError("boom")))

    async def run():
        app = web_mod.build_app(coordinator=coord, register_loops=False)
        server = aiohttp.test_utils.TestServer(app)
        with pytest.raises(StateDBError):
            await server.start_server()

    asyncio.run(run())
    assert db._active_users == 0


def test_backup_to_rejects_live_database_path(tmp_path: Path):
    db_path = tmp_path / "state.db"
    db = StateDB(db_path)
    try:
        with pytest.raises(StateDBError, match="must not overwrite"):
            db.backup_to(db_path)
    finally:
        db.close()


def test_proc_mounts_decodes_octal_escapes(tmp_path: Path, monkeypatch):
    mounts = tmp_path / "mounts"
    mounts.write_text(
        r"nas:/export /mnt/a\011b\134c nfs4 rw 0 0" + "\n",
        encoding="utf-8",
    )
    orig_path = state_db.Path

    class _FakePath(type(Path())):
        def __new__(cls, *args, **kwargs):
            if args == ("/proc/mounts",):
                return mounts
            return orig_path(*args, **kwargs)

    monkeypatch.setattr(state_db, "Path", _FakePath)
    assert state_db._detect_filesystem_type(orig_path("/mnt/a\tb\\c/state.db")) == "nfs4"


def test_migrate_store_inaccessible_source_raises_instead_of_marking_empty(tmp_path: Path):
    if os.name == "nt" or os.geteuid() == 0:
        pytest.skip("POSIX non-root chmod test")
    locked_dir = tmp_path / "locked"
    locked_dir.mkdir()
    src = locked_dir / "legacy.json"
    src.write_text('{"k": "v"}', encoding="utf-8")
    os.chmod(locked_dir, 0o000)
    db = StateDB(tmp_path / "state.db")
    try:
        with pytest.raises(StateDBError):
            db.migrate_store("demo_inaccessible", src, lambda _p: [], lambda _c, _r: 0)
        assert not db.is_migrated("demo_inaccessible")
    finally:
        os.chmod(locked_dir, 0o700)
        db.close()


def test_close_state_db_respects_active_lifecycle_and_closes_evicted_db(tmp_path: Path):
    d1 = tmp_path / "d1"
    d2 = tmp_path / "d2"
    d1.mkdir()
    d2.mkdir()
    current = [d1]
    coord = JobCoordinator(data_dir=lambda: current[0])
    db1 = coord.state_db()
    db1.ensure_ready()
    db1.acquire_lifecycle()
    try:
        # While lifecycle refcount > 0, close_state_db() must NOT kill active connections.
        coord.close_state_db()
        assert db1.open_connection_count() >= 1
    finally:
        db1.release_lifecycle()
    assert db1.open_connection_count() == 0

    # Re-open db1 with no active lifecycle, then swap data_dir -> db1 closes automatically.
    db1_again = coord.state_db()
    db1_again.ensure_ready()
    assert db1_again.open_connection_count() == 1
    current[0] = d2
    db2 = coord.state_db()
    try:
        assert db1_again.open_connection_count() == 0
        assert db2.path == (d2 / "state.db").resolve()
    finally:
        coord.close_state_db()


def test_schema_upgrades_from_v1_to_v2_and_creates_cache_entries(tmp_path: Path):
    db_path = tmp_path / "state.db"
    raw = sqlite3.connect(db_path)
    raw.executescript(
        """
        CREATE TABLE schema_migrations (
            store TEXT PRIMARY KEY NOT NULL,
            source_path TEXT NOT NULL,
            migrated_at TEXT NOT NULL,
            row_count INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE store_revisions (
            store TEXT PRIMARY KEY NOT NULL,
            rev INTEGER NOT NULL DEFAULT 0
        );
        PRAGMA user_version = 1;
        """
    )
    raw.commit()
    raw.close()

    db = StateDB(db_path)
    try:
        db.ensure_ready()
        with db.read() as conn:
            assert conn.execute("PRAGMA user_version").fetchone()[0] == state_db.SCHEMA_VERSION
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            assert "cache_entries" in tables
        db.set_cache_entry("availability_cache", "349422", {"checked": "2026-06-01T00:00:00Z", "services": []})
        assert db.get_cache_entry("availability_cache", "349422") == {
            "checked": "2026-06-01T00:00:00Z",
            "services": [],
        }
    finally:
        db.close()


def test_cache_entries_crud_chunked_reads_and_revisions(tmp_path: Path):
    db = StateDB(tmp_path / "state.db")
    try:
        items = {str(i): {"v": i} for i in range(620)}
        assert db.set_cache_entries("demo_cache", items) == 620
        with db.read() as conn:
            assert db.read_revision(conn, "demo_cache") == 1
        # Chunked IN query above 500 keys returns all matches accurately.
        fetched = db.get_cache_entries("demo_cache", [str(i) for i in range(620)])
        assert len(fetched) == 620
        assert fetched["0"] == {"v": 0}
        assert fetched["619"] == {"v": 619}
        assert db.get_cache_entries("demo_cache", []) == {}
        assert db.delete_cache_entry("demo_cache", "0") is True
        assert db.delete_cache_entry("demo_cache", "0") is False
        assert db.get_cache_entry("demo_cache", "0") is None
        assert db.clear_cache_store("demo_cache") == 619
        assert db.get_cache_entries("demo_cache") == {}
    finally:
        db.close()


def test_migrate_json_dict_cache_imports_valid_and_leaves_malformed_intact(tmp_path: Path):
    legacy = tmp_path / "availability_cache.json"
    legacy.write_text(
        json.dumps(
            {
                "349422": {"checked": "2026-06-01T00:00:00Z", "services": [{"service": "STAN"}]},
                "202": {"checked": "2026-06-02T00:00:00Z", "services": []},
            }
        ),
        encoding="utf-8",
    )
    db = StateDB(tmp_path / "state.db")
    try:
        migrated = db.migrate_json_dict_cache(
            state_db.AVAILABILITY_STORE,
            legacy,
            updated_at_fn=lambda v: str(v.get("checked") or "") if isinstance(v, dict) else "",
            value_filter=lambda v: isinstance(v, dict),
        )
        assert migrated is True
        assert not legacy.exists()
        assert (tmp_path / "availability_cache.json.migrated").is_file()
        assert db.get_cache_entry(state_db.AVAILABILITY_STORE, "349422")["services"] == [{"service": "STAN"}]
        assert db.get_cache_entry(state_db.AVAILABILITY_STORE, "202")["checked"] == "2026-06-02T00:00:00Z"

        # Malformed JSON file is left untouched and NOT marked migrated.
        bad = tmp_path / "bad_cache.json"
        bad_text = '{"999": {"checked": "broken"'
        bad.write_text(bad_text, encoding="utf-8")
        with pytest.raises(StateDBError):
            db.migrate_json_dict_cache("bad_store", bad)
        assert not db.is_migrated("bad_store")
        assert bad.read_text(encoding="utf-8") == bad_text
        assert not (tmp_path / "bad_cache.json.migrated").exists()
    finally:
        db.close()


def test_availability_membership_observations_are_monotonic_and_scoped_per_db(tmp_path: Path):
    db1 = StateDB(tmp_path / "a" / "state.db")
    db2 = StateDB(tmp_path / "b" / "state.db")
    try:
        db1.record_availability_membership("availability_cache", "349422", 200, ["STAN", "ATVP"])
        db1.record_availability_membership("availability_cache", "349422", 100, ["BINGE"])
        assert db1.get_availability_membership("availability_cache", "349422") == (200, ["ATVP", "STAN"])
        db1.record_availability_membership("availability_cache", "349422", 300, ["STAN"])
        assert db1.get_availability_membership("availability_cache", "349422") == (300, ["STAN"])
        assert db2.get_availability_membership("availability_cache", "349422") is None
        db1.close()
        assert db1.get_availability_membership("availability_cache", "349422") is None
    finally:
        db1.close()
        db2.close()


def test_migrate_json_dict_cache_handles_non_utf8_and_write_on_commit_skips_rollback(tmp_path: Path):
    bad = tmp_path / "binary_cache.json"
    bad_bytes = b"\xff\xfe\x00\x01not-utf8"
    bad.write_bytes(bad_bytes)
    db = StateDB(tmp_path / "state.db")
    try:
        with pytest.raises(state_db.LegacyStoreFormatError):
            db.migrate_json_dict_cache("bin_store", bad)
        assert not db.is_migrated("bin_store")
        assert bad.read_bytes() == bad_bytes

        committed: list[str] = []
        with pytest.raises(RuntimeError, match="abort"):
            with db.write(on_commit=lambda: committed.append("ran")):
                raise RuntimeError("abort")
        assert committed == []
        with db.write(on_commit=lambda: committed.append("ran")):
            pass
        assert committed == ["ran"]
    finally:
        db.close()


def test_schema_upgrades_from_v2_to_v3_and_creates_runs_table_and_indexes(tmp_path: Path):
    db_path = tmp_path / "state.db"
    raw = sqlite3.connect(db_path)
    raw.executescript(
        """
        CREATE TABLE schema_migrations (
            store TEXT PRIMARY KEY NOT NULL,
            source_path TEXT NOT NULL,
            migrated_at TEXT NOT NULL,
            row_count INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE store_revisions (
            store TEXT PRIMARY KEY NOT NULL,
            rev INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE cache_entries (
            store TEXT NOT NULL,
            key TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (store, key)
        );
        PRAGMA user_version = 2;
        """
    )
    raw.commit()
    raw.close()

    db = StateDB(db_path)
    try:
        db.ensure_ready()
        with db.read() as conn:
            assert conn.execute("PRAGMA user_version").fetchone()[0] == state_db.SCHEMA_VERSION
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            indexes = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
            assert "runs" in tables
            assert {
                "idx_runs_tvdb_ep_inst",
                "idx_runs_batch",
                "idx_runs_episode_inst",
                "idx_runs_unconfirmed",
                "idx_runs_open",
                "idx_runs_job_id",
            }.issubset(indexes)
    finally:
        db.close()


def test_runs_crud_incremental_rev_and_indexed_queries(tmp_path: Path):
    db = StateDB(tmp_path / "state.db")
    try:
        card1 = {
            "id": "20260601-100000-000001-101-S01E01",
            "started": "2026-06-01T10:00:00+00:00",
            "ended": "2026-06-01T10:05:00+00:00",
            "outcome": "failed",
            "series": "Show A",
            "tvdbId": 101,
            "sxxeyy": "S01E01",
            "episodeId": 501,
            "instance": "",
            "service": "STAN",
            "backend": "worker-1",
            "kind": "manual",
            "batch": "b-1",
            "childId": "b-1:ep:501",
            "job_id": "job-1",
        }
        card2 = {
            "id": "20260602-100000-000001-101-S01E01",
            "started": "2026-06-02T10:00:00+00:00",
            "ended": None,
            "outcome": None,
            "series": "Show A",
            "tvdbId": 101,
            "sxxeyy": "S01E01",
            "episodeId": 501,
            "instance": "",
            "service": "STAN",
            "backend": "worker-2",
            "kind": "manual",
            "batch": "b-2",
            "childId": "b-2:ep:501",
            "job_id": "",
            "unconfirmed_job": {"backend": "worker-2", "job_id": "unc-2"},
        }
        db.upsert_run(card1["id"], card1)
        db.upsert_run(card2["id"], card2)

        assert db.run_exists(card1["id"]) is True
        assert db.run_exists("missing") is False
        assert db.run_is_ended(card1["id"]) is True
        assert db.run_is_ended(card2["id"]) is False
        assert db.get_run(card1["id"]) == card1
        assert db.has_unconfirmed_runs() is True
        assert db.find_run_backend_by_job_id("job-1") == "worker-1"
        assert [c["id"] for c in db.list_runs_by_episode(101, "S01E01", ascending=True)] == [
            card1["id"],
            card2["id"],
        ]
        assert [c["id"] for c in db.list_runs_by_batches(["b-1"])] == [card1["id"]]
        assert [c["id"] for c in db.list_recent_runs(1)] == [card2["id"]]
        assert db.latest_run_for_episode(501)["id"] == card2["id"]
        assert list(db.latest_runs_for_episodes([501]).keys()) == [501]
        assert {c["id"] for c in db.list_claimed_run_jobs()} == {card1["id"], card2["id"]}

        # Incremental rev read parses only updated cards, 0 on unchanged or delete.
        entries: dict[str, tuple[int, dict]] = {}
        parses = 0

        def counting_loads(raw: str):
            nonlocal parses
            parses += 1
            return json.loads(raw)

        tok1, cards1, changed1 = db.read_runs_incremental(None, entries, loads=counting_loads)
        assert changed1 is True and len(cards1) == 2 and parses == 2

        tok2, cards2, changed2 = db.read_runs_incremental(tok1, entries, loads=counting_loads)
        assert changed2 is False and tok2 == tok1 and parses == 2

        card2_updated = {
            **card2,
            "ended": "2026-06-02T10:10:00+00:00",
            "outcome": "downloaded",
            "unconfirmed_job": None,
        }
        db.upsert_run(card2["id"], card2_updated)
        assert db.has_unconfirmed_runs() is False
        parses = 0
        tok3, cards3, changed3 = db.read_runs_incremental(tok2, entries, loads=counting_loads)
        assert changed3 is True and parses == 1 and cards3[0]["outcome"] == "downloaded"

        parses = 0
        assert db.delete_runs([card1["id"]]) == 1
        tok4, cards4, changed4 = db.read_runs_incremental(tok3, entries, loads=counting_loads)
        assert changed4 is True and parses == 0 and [c["id"] for c in cards4] == [card2["id"]]
    finally:
        db.close()


def test_episode_lookups_ignore_newer_history_from_a_retired_library(tmp_path: Path):
    db = StateDB(tmp_path / "state.db")
    try:
        current = {"id": "20260601-100000-000001-101-S01E01", "tvdbId": 101, "sxxeyy": "S01E01", "episodeId": 501}
        retired = {**current, "id": "20260602-100000-000001-101-S01E01", "instance": "cinema"}
        db.upsert_runs([(c["id"], c) for c in (current, retired)])

        assert db.list_recent_runs(1) == [retired]
        assert db.list_runs_by_episode(101, "S01E01") == [current]
        assert db.latest_run_for_episode(501) == current
        assert db.latest_runs_for_episodes([501]) == {501: current}
    finally:
        db.close()


def test_migrate_runs_dir_archives_valid_keeps_corrupt_logs_and_journals(tmp_path: Path):
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir()
    (runs_dir / "publish-journals").mkdir()
    valid_id = "20260601-120000-000001-101-S01E01"
    (runs_dir / f"{valid_id}.json").write_text(
        json.dumps({"id": valid_id, "tvdbId": 101, "sxxeyy": "S01E01", "outcome": "downloaded"}),
        encoding="utf-8",
    )
    (runs_dir / f"{valid_id}.log").write_text("log output\n", encoding="utf-8")
    (runs_dir / "corrupt-card.json").write_text("{broken json", encoding="utf-8")
    (runs_dir / "publish-journals" / f"{valid_id}.json").write_text('{"journal": true}', encoding="utf-8")

    db = StateDB(tmp_path / "state.db")
    try:
        assert db.migrate_runs_dir(runs_dir) is True
        assert db.is_migrated(state_db.RUNS_STORE) is True
        assert db.get_run(valid_id)["outcome"] == "downloaded"
        assert not (runs_dir / f"{valid_id}.json").exists()
        assert (runs_dir / ".migrated-json" / f"{valid_id}.json").is_file()
        assert (runs_dir / f"{valid_id}.log").is_file()
        assert (runs_dir / "publish-journals" / f"{valid_id}.json").is_file()
        assert (runs_dir / "corrupt-card.json").is_file()

        # Interrupted post-commit archive: copy valid card back to runs/ and re-run -> archived without reimport.
        (runs_dir / f"{valid_id}.json").write_text(
            (runs_dir / ".migrated-json" / f"{valid_id}.json").read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        (runs_dir / ".migrated-json" / f"{valid_id}.json").unlink()
        assert db.migrate_runs_dir(runs_dir) is False
        assert not (runs_dir / f"{valid_id}.json").exists()
        assert (runs_dir / ".migrated-json" / f"{valid_id}.json").is_file()
    finally:
        db.close()


def test_runs_incremental_cache_invalidates_on_delete_reinsert_and_generation_change(tmp_path: Path):
    db = StateDB(tmp_path / "state.db")
    try:
        entries: dict[str, tuple[int, dict]] = {}
        db.upsert_run("r1", {"id": "r1", "outcome": "failed"})
        tok1, cards1, changed1 = db.read_runs_incremental(None, entries)
        assert changed1 is True and cards1 == [{"id": "r1", "outcome": "failed"}]

        # Delete and re-insert the exact same run_id -> monotonic rev must invalidate cached entry.
        assert db.delete_runs(["r1"]) == 1
        db.upsert_run("r1", {"id": "r1", "outcome": "downloaded"})
        tok2, cards2, changed2 = db.read_runs_incremental(tok1, entries)
        assert changed2 is True and cards2 == [{"id": "r1", "outcome": "downloaded"}]

        # Close and replace DB on disk -> generation bump clears cached_entries even if new row has matching rev.
        db.close()
        for suffix in ("", "-wal", "-shm"):
            p = Path(f"{db.path}{suffix}")
            if p.exists():
                p.unlink()
        db.upsert_run("r1", {"id": "r1", "outcome": "stopped"})
        tok3, cards3, changed3 = db.read_runs_incremental(tok2, entries)
        assert changed3 is True and tok3.generation != tok2.generation
        assert cards3 == [{"id": "r1", "outcome": "stopped"}]

        # Verify find_run_backend_by_job_id uses partial index idx_runs_job_id.
        with db.read() as conn:
            plan = " ".join(
                str(row[3])
                for row in conn.execute(
                    "EXPLAIN QUERY PLAN SELECT backend FROM runs WHERE job_id = ? AND job_id != '' ORDER BY id DESC LIMIT 1",
                    ("job-1",),
                ).fetchall()
            )
            assert "idx_runs_job_id" in plan
    finally:
        db.close()

    # Fresh install (row_count=0): a later reappearing JSON file is warned & left untouched, not archived.
    fresh_dir = tmp_path / "fresh_runs"
    db2 = StateDB(tmp_path / "fresh.db")
    try:
        assert db2.migrate_runs_dir(fresh_dir) is False
        assert db2.is_migrated(state_db.RUNS_STORE) is True
        db2.upsert_run("r-new", {"id": "r-new", "outcome": "downloaded"})
        fresh_dir.mkdir()
        straggler = fresh_dir / "r-new.json"
        straggler.write_text('{"id": "r-new"}', encoding="utf-8")
        assert db2.migrate_runs_dir(fresh_dir) is False
        assert straggler.is_file()
        assert not (fresh_dir / ".migrated-json" / "r-new.json").exists()
    finally:
        db2.close()


def test_migrate_runs_dir_aborts_on_io_error_and_tolerates_post_commit_archive_error(tmp_path: Path, monkeypatch):
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir()
    card_path = runs_dir / "r-io.json"
    card_path.write_text(json.dumps({"id": "r-io", "outcome": "downloaded"}), encoding="utf-8")

    # 1. Transient read OSError aborts migration without setting marker so retry succeeds.
    db = StateDB(tmp_path / "state.db")
    try:
        orig_read_text = Path.read_text

        def flaky_read_text(self, *args, **kwargs):
            if self == card_path:
                raise PermissionError("transient EACCES")
            return orig_read_text(self, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", flaky_read_text)
        with pytest.raises(StateDBError, match="Cannot read legacy run card"):
            db.migrate_runs_dir(runs_dir)
        assert not db.is_migrated(state_db.RUNS_STORE)
        assert card_path.is_file()

        monkeypatch.setattr(Path, "read_text", orig_read_text)
        # 2. Post-commit archive OSError warns instead of blocking access to the committed SQLite store.
        orig_replace = state_db.os.replace

        def fail_archive(src, dst):
            if Path(src) == card_path:
                raise OSError("archive EIO")
            return orig_replace(src, dst)

        monkeypatch.setattr(state_db.os, "replace", fail_archive)
        assert db.migrate_runs_dir(runs_dir) is True
        assert db.is_migrated(state_db.RUNS_STORE) is True
        assert db.get_run("r-io")["outcome"] == "downloaded"
        assert card_path.is_file()

        # Next run finishes the interrupted archive cleanly once os.replace works again.
        monkeypatch.setattr(state_db.os, "replace", orig_replace)
        assert db.migrate_runs_dir(runs_dir) is False
        assert not card_path.exists()
        assert (runs_dir / ".migrated-json" / "r-io.json").is_file()
    finally:
        db.close()


def test_pool_checkout_retries_on_concurrent_close_and_protects_active_reads(tmp_path: Path, monkeypatch):
    db = StateDB(tmp_path / "state.db")
    try:
        db.upsert_run("r-1", {"id": "r-1", "outcome": "downloaded"})

        # 1. close() running while a worker thread is mid-connect retries cleanly instead of failing.
        orig_open = state_db._open_configured_connection
        entered_open = threading.Event()
        allow_finish_open = threading.Event()
        triggered = False

        def intercepted_open(cfg):
            nonlocal triggered
            if not triggered and threading.current_thread() is not threading.main_thread():
                triggered = True
                entered_open.set()
                assert allow_finish_open.wait(timeout=5.0)
            return orig_open(cfg)

        monkeypatch.setattr(state_db, "_open_configured_connection", intercepted_open)
        result: dict[str, object] = {}

        def reader_worker():
            try:
                result["card"] = db.get_run("r-1")
            except BaseException as exc:
                result["error"] = exc

        worker = threading.Thread(target=reader_worker)
        worker.start()
        assert entered_open.wait(timeout=5.0)
        db.close()
        allow_finish_open.set()
        worker.join(timeout=5.0)
        assert not worker.is_alive()
        assert "error" not in result
        assert result["card"] == {"id": "r-1", "outcome": "downloaded"}

        # 2. close() running while another thread is actively inside read() never interrupts it,
        #    and the detached connection closes once that read finishes.
        monkeypatch.setattr(state_db, "_open_configured_connection", orig_open)
        in_read = threading.Event()
        allow_exit_read = threading.Event()
        active_result: dict[str, object] = {}

        def active_reader():
            try:
                with db.read() as conn:
                    in_read.set()
                    assert allow_exit_read.wait(timeout=5.0)
                    row = conn.execute("SELECT id FROM runs WHERE id = ?", ("r-1",)).fetchone()
                    active_result["id"] = row[0] if row else None
                    active_result["conn"] = conn
            except BaseException as exc:
                active_result["error"] = exc

        reader_thread = threading.Thread(target=active_reader)
        reader_thread.start()
        assert in_read.wait(timeout=5.0)
        db.close()
        allow_exit_read.set()
        reader_thread.join(timeout=5.0)
        assert not reader_thread.is_alive()
        assert "error" not in active_result
        assert active_result["id"] == "r-1"
        with pytest.raises(sqlite3.ProgrammingError):
            active_result["conn"].execute("SELECT 1")
    finally:
        db.close()


def test_runs_state_db_binds_custom_runs_dir_in_migrator(tmp_path: Path):
    from downstream.web.coordinator import JobCoordinator

    data_dir = tmp_path / "data"
    custom_runs = tmp_path / "custom_cards"
    custom_runs.mkdir(parents=True)
    (custom_runs / "r-custom.json").write_text(
        json.dumps({"id": "r-custom", "outcome": "downloaded"}),
        encoding="utf-8",
    )
    coord = JobCoordinator(data_dir=data_dir, runs_dir=custom_runs)
    db, resolved = coord.runs_state_db()
    try:
        assert resolved == custom_runs.resolve()
        db.migrate_all()
        assert db.get_run("r-custom") == {"id": "r-custom", "outcome": "downloaded"}
    finally:
        db.close()


def test_migrate_store_tolerates_post_commit_archive_error_and_retries_next_call(tmp_path: Path, monkeypatch):
    src = tmp_path / "service_lists.json"
    src.write_text(json.dumps({"42": {"checked": "2026-11-10T00:00:00+00:00", "service": "IV"}}), encoding="utf-8")
    db = StateDB(tmp_path / "state.db")
    try:
        orig_replace = state_db.os.replace

        def fail_archive(old, new):
            if Path(old) == src:
                raise OSError("archive EIO")
            return orig_replace(old, new)

        monkeypatch.setattr(state_db.os, "replace", fail_archive)
        assert db.migrate_json_dict_cache(state_db.SERVICE_LISTS_STORE, src) is True
        assert db.is_migrated(state_db.SERVICE_LISTS_STORE) is True
        assert db.get_cache_entry(state_db.SERVICE_LISTS_STORE, "42") == {
            "checked": "2026-11-10T00:00:00+00:00",
            "service": "IV",
        }
        assert src.is_file()

        # Subsequent call finishes archiving without hiding the migrated SQLite entry.
        monkeypatch.setattr(state_db.os, "replace", orig_replace)
        assert db.migrate_json_dict_cache(state_db.SERVICE_LISTS_STORE, src) is False
        assert not src.exists()
        assert (tmp_path / "service_lists.json.migrated").is_file()
    finally:
        db.close()


def test_schema_v3_upgrades_to_v4_with_movies_state_and_cache_token(tmp_path: Path):
    db_path = tmp_path / "state.db"
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE schema_migrations (
            store TEXT PRIMARY KEY NOT NULL,
            source_path TEXT NOT NULL,
            migrated_at TEXT NOT NULL,
            row_count INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE store_revisions (
            store TEXT PRIMARY KEY NOT NULL,
            rev INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE cache_entries (
            store TEXT NOT NULL,
            key TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (store, key)
        );
        CREATE TABLE runs (
            id TEXT PRIMARY KEY NOT NULL,
            rev INTEGER NOT NULL DEFAULT 1,
            started TEXT NOT NULL DEFAULT '',
            ended TEXT,
            outcome TEXT,
            series TEXT NOT NULL DEFAULT '',
            tvdb_id INTEGER,
            sxxeyy TEXT NOT NULL DEFAULT '',
            episode_id INTEGER,
            instance TEXT NOT NULL DEFAULT '',
            service TEXT NOT NULL DEFAULT '',
            backend TEXT NOT NULL DEFAULT '',
            kind TEXT NOT NULL DEFAULT '',
            batch TEXT NOT NULL DEFAULT '',
            child_id TEXT NOT NULL DEFAULT '',
            job_id TEXT NOT NULL DEFAULT '',
            has_unconfirmed_job INTEGER NOT NULL DEFAULT 0,
            payload_json TEXT NOT NULL
        );
        PRAGMA user_version = 3;
        """
    )
    conn.close()

    db = StateDB(db_path)
    try:
        db.ensure_ready()
        with db.read() as read_conn:
            assert read_conn.execute("PRAGMA user_version").fetchone()[0] == state_db.SCHEMA_VERSION
            tables = {row[0] for row in read_conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            assert "movies_state" in tables

        tok0, data0 = db.read_movies_cached(None)
        assert data0 == {}
        with db.write() as wconn:
            db.upsert_movies_in(wconn, {"603": {"imported": {"file": 1, "at": 2}}})
        tok1, data1 = db.read_movies_cached((tok0, data0))
        assert tok1 != tok0 and data1 == {"603": {"imported": {"file": 1, "at": 2}}}
        tok2, data2 = db.read_movies_cached((tok1, data1))
        assert tok2 == tok1 and data2 is data1

        # Generation bump on close() + reopen invalidates CacheToken even when revision is unchanged.
        db.close()
        tok3, data3 = db.read_movies_cached((tok2, data2))
        assert tok3.generation != tok2.generation and data3 == data1 and data3 is not data2

        # Non-strict read skips corrupt/non-object rows; strict read raises StateDBError.
        with db.write() as wconn:
            wconn.execute(
                "INSERT INTO movies_state(tmdb_id, payload_json, updated_at) VALUES (?, ?, ?)",
                ("999", "{corrupt", "2026-11-10T00:00:00+00:00"),
            )
            wconn.execute(
                "INSERT INTO movies_state(tmdb_id, payload_json, updated_at) VALUES (?, ?, ?)",
                ("998", "[1,2]", "2026-11-10T00:00:00+00:00"),
            )
        assert db.get_all_movies(strict=False) == {"603": {"imported": {"file": 1, "at": 2}}}
        with pytest.raises(StateDBError):
            db.get_all_movies(strict=True)
    finally:
        db.close()

    # migrate_movies_file fails closed on non-UTF-8 bytes, top-level non-object JSON, and non-object values.
    for idx, raw_bytes in enumerate((b"\xff\xfe", b"[]", b'{"603": "not-an-object"}')):
        case_dir = tmp_path / f"bad-case-{idx}"
        case_dir.mkdir()
        bad_src = case_dir / "movies.json"
        bad_src.write_bytes(raw_bytes)
        bad_db = StateDB(case_dir / "state.db")
        try:
            with pytest.raises(state_db.LegacyStoreFormatError):
                bad_db.migrate_movies_file(bad_src)
            assert bad_src.is_file()
            assert not bad_db.is_migrated(state_db.MOVIES_STORE)
        finally:
            bad_db.close()


def test_schema_v4_upgrades_to_v5_inbox_lifo_migration_and_indexed_counts(tmp_path: Path):
    db_path = tmp_path / "state.db"
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE schema_migrations (
            store TEXT PRIMARY KEY NOT NULL,
            source_path TEXT NOT NULL,
            migrated_at TEXT NOT NULL,
            row_count INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE store_revisions (
            store TEXT PRIMARY KEY NOT NULL,
            rev INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE cache_entries (
            store TEXT NOT NULL,
            key TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (store, key)
        );
        CREATE TABLE runs (
            id TEXT PRIMARY KEY NOT NULL,
            rev INTEGER NOT NULL DEFAULT 1,
            started TEXT NOT NULL DEFAULT '',
            ended TEXT,
            outcome TEXT,
            series TEXT NOT NULL DEFAULT '',
            tvdb_id INTEGER,
            sxxeyy TEXT NOT NULL DEFAULT '',
            episode_id INTEGER,
            instance TEXT NOT NULL DEFAULT '',
            service TEXT NOT NULL DEFAULT '',
            backend TEXT NOT NULL DEFAULT '',
            kind TEXT NOT NULL DEFAULT '',
            batch TEXT NOT NULL DEFAULT '',
            child_id TEXT NOT NULL DEFAULT '',
            job_id TEXT NOT NULL DEFAULT '',
            has_unconfirmed_job INTEGER NOT NULL DEFAULT 0,
            payload_json TEXT NOT NULL
        );
        CREATE TABLE movies_state (
            tmdb_id TEXT PRIMARY KEY NOT NULL,
            payload_json TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        PRAGMA user_version = 4;
        """
    )
    conn.close()

    # Tied timestamps in inbox.json must preserve exact LIFO list order (index 0 first) after migration.
    tied = "2026-11-10T12:00:00+00:00"
    legacy_path = tmp_path / "inbox.json"
    legacy_path.write_text(
        json.dumps(
            {
                "read_at": None,
                "items": [
                    {"id": "newest-tie", "at": tied, "level": "warning", "title": "First", "message": "m1"},
                    {
                        "id": "older-tie",
                        "at": tied,
                        "level": "warning",
                        "title": "Second",
                        "message": "m2",
                        "action": {"kind": "confirm-audio", "id": "audio:1"},
                    },
                    {
                        "id": "answered-audio",
                        "at": "2026-11-10T11:00:00+00:00",
                        "level": "warning",
                        "title": "Done",
                        "message": "m3",
                        "action": {"kind": "confirm-audio", "id": "audio:2", "done": True},
                    },
                ],
            }
        ),
        encoding="utf-8",
    )

    db = StateDB(db_path)
    try:
        db.ensure_ready()
        with db.read() as rconn:
            assert rconn.execute("PRAGMA user_version").fetchone()[0] == state_db.SCHEMA_VERSION
            tables = {row[0] for row in rconn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            assert {"inbox_meta", "inbox_items"} <= tables

        assert db.migrate_inbox_file(legacy_path) is True
        assert not legacy_path.exists()
        assert (tmp_path / "inbox.json.migrated").is_file()

        box = db.read_inbox()
        assert box["read_at"] is None
        assert [i["id"] for i in box["items"]] == ["newest-tie", "older-tie", "answered-audio"]
        # Null read_at counts all 3 items as unread; only 1 confirm-audio is pending.
        assert db.inbox_counts() == (1, 3)

        # Verify query plans use partial audio index and (at DESC, seq DESC) index.
        with db.read() as rconn:
            audio_plan = " ".join(
                str(row[3])
                for row in rconn.execute(
                    "EXPLAIN QUERY PLAN SELECT COUNT(*) FROM inbox_items "
                    "WHERE action_kind = 'confirm-audio' AND action_done = 0"
                ).fetchall()
            )
            unread_plan = " ".join(
                str(row[3])
                for row in rconn.execute(
                    "EXPLAIN QUERY PLAN SELECT COUNT(*) FROM inbox_items "
                    "WHERE at > COALESCE((SELECT read_at FROM inbox_meta WHERE id = 1), '')"
                ).fetchall()
            )
            assert "idx_inbox_audio_pending" in audio_plan
            assert "idx_inbox_at_seq" in unread_plan

        # Marking read_at and resolving audio action updates indexed counts accurately.
        with db.write() as wconn:
            db.replace_inbox_in(wconn, "2026-11-10T11:30:00+00:00", box["items"])
        assert db.inbox_counts() == (1, 2)
        assert db.inbox_resolve_key("audio:1", too_old="2020-01-01T00:00:00+00:00", keep=200) == 1
        assert db.inbox_counts() == (0, 2)

        # Dedupe by key replaces prior item and places the newest tied item at index 0.
        db.inbox_add_item(
            {"id": "dup-1", "at": tied, "level": "warning", "title": "v1", "message": "a", "key": "exp:DSNP"},
            too_old="2020-01-01T00:00:00+00:00",
            keep=200,
        )
        db.inbox_add_item(
            {"id": "dup-2", "at": tied, "level": "warning", "title": "v2", "message": "b", "key": "exp:DSNP"},
            too_old="2020-01-01T00:00:00+00:00",
            keep=200,
        )
        ids = [i["id"] for i in db.read_inbox()["items"]]
        assert ids[0] == "dup-2" and "dup-1" not in ids
    finally:
        db.close()


def test_clean_approval_history_scrubs_already_migrated_sqlite_inbox(tmp_path: Path, monkeypatch):
    import importlib

    import downstream.web.sync as sync_mod

    sync = importlib.reload(sync_mod)
    monkeypatch.setattr(sync, "DATA", tmp_path)
    monkeypatch.setattr(sync, "RUNS_DIR", tmp_path / "runs")
    monkeypatch.setattr(sync, "INBOX_FILE", tmp_path / "inbox.json")
    monkeypatch.setattr(sync, "SENT_FILE", tmp_path / "notifications_sent.json")
    code = "SQLITE-CODE-42"
    url = "https://example.invalid/sqlite-approve"
    sync.inbox_add("warning", f"DSNP needs you: {code}", "Open the action", action={"url": url, "code": code})
    sync.inbox_add("error", f"Pairing failed for {code}", f"{url} refused {code}")
    sync.inbox_add("success", "Download complete", "Show S01E01")
    assert (tmp_path / "state.db").is_file()
    assert not sync.INBOX_FILE.exists()

    assert sync.clean_approval_history() == {"cards": 0, "logs": 0, "inbox": 1, "sent": 0}
    items = sync.read_inbox()["items"]
    assert [i["title"] for i in items] == ["Download complete", "Pairing failed for [approval removed]"]
    assert code not in items[1]["message"] and url not in items[1]["message"]
    assert sync.clean_approval_history() == {"cards": 0, "logs": 0, "inbox": 0, "sent": 0}


def test_schema_v5_upgrades_to_v6_with_empty_jobs_meta_and_indexes(tmp_path: Path) -> None:
    db_path = tmp_path / "state.db"
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE schema_migrations (
            store TEXT PRIMARY KEY NOT NULL,
            source_path TEXT NOT NULL,
            migrated_at TEXT NOT NULL,
            row_count INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE store_revisions (
            store TEXT PRIMARY KEY NOT NULL,
            rev INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE movies_state (
            tmdb_id TEXT PRIMARY KEY NOT NULL,
            payload_json TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE inbox_meta (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            read_at TEXT
        );
        CREATE TABLE inbox_items (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            id TEXT NOT NULL UNIQUE,
            at TEXT NOT NULL,
            level TEXT NOT NULL,
            dedupe_key TEXT,
            action_kind TEXT,
            action_done INTEGER NOT NULL DEFAULT 0,
            payload_json TEXT NOT NULL
        );
        PRAGMA user_version = 5;
        """
    )
    conn.close()

    db = StateDB(db_path)
    try:
        db.ensure_ready()
        with db.read() as read_conn:
            assert read_conn.execute("PRAGMA user_version").fetchone()[0] == state_db.SCHEMA_VERSION
            tables = {row[0] for row in read_conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            indexes = {row[0] for row in read_conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
            assert {"jobs_meta", "jobs"} <= tables
            assert {"idx_jobs_seq", "idx_jobs_state"} <= indexes
            assert read_conn.execute("SELECT COUNT(*) FROM jobs_meta").fetchone()[0] == 0
            assert read_conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0

        # jobs_meta CHECK constraint enforces singleton id = 1.
        with pytest.raises(StateDBError):
            with db.write() as wconn:
                wconn.execute(
                    "INSERT INTO jobs_meta(id, schema_version) VALUES (2, 1)",
                )
    finally:
        db.close()


def test_query_runs_paginated_filters_virtual_outcomes_progress_and_failures(tmp_path: Path) -> None:
    db = StateDB(tmp_path / "state.db")
    try:
        rows = [
            # Active running card (ended=None, id in active_runs) -> excluded from history & counts.
            (
                "20261217-100009-000001-100-S01E09",
                {
                    "id": "20261217-100009-000001-100-S01E09",
                    "episodeId": 109,
                    "tvdbId": 100,
                    "sxxeyy": "S01E09",
                    "outcome": "running",
                    "ended": None,
                    "batch": "b-mix",
                },
            ),
            # Interrupted card (ended=None, NOT in active_runs) -> counted under 'all' and 'stopped'.
            (
                "20261217-100008-000001-100-S01E08",
                {
                    "id": "20261217-100008-000001-100-S01E08",
                    "episodeId": 108,
                    "tvdbId": 100,
                    "sxxeyy": "S01E08",
                    "outcome": "running",
                    "ended": None,
                    "batch": "b-other",
                },
            ),
            # Batch b-fail: ep 201 failed newest, ep 202 failed then downloaded newest, ep 203 failed newest, ep 204 failed but queued.
            (
                "20261217-100007-000001-100-S02E02",
                {
                    "id": "20261217-100007-000001-100-S02E02",
                    "episodeId": 202,
                    "tvdbId": 100,
                    "sxxeyy": "S02E02",
                    "outcome": "downloaded",
                    "ended": "2026-12-17T10:00:07+00:00",
                    "batch": "b-fail",
                },
            ),
            (
                "20261217-100006-000001-100-S02E01",
                {
                    "id": "20261217-100006-000001-100-S02E01",
                    "episodeId": 201,
                    "tvdbId": 100,
                    "sxxeyy": "S02E01",
                    "outcome": "failed",
                    "ended": "2026-12-17T10:00:06+00:00",
                    "batch": "b-fail",
                },
            ),
            (
                "20261217-100005-000001-100-S02E03",
                {
                    "id": "20261217-100005-000001-100-S02E03",
                    "episodeId": 203,
                    "tvdbId": 100,
                    "sxxeyy": "S02E03",
                    "outcome": "failed",
                    "ended": "2026-12-17T10:00:05+00:00",
                    "batch": "b-fail",
                },
            ),
            (
                "20261217-100004-000001-100-S02E04",
                {
                    "id": "20261217-100004-000001-100-S02E04",
                    "episodeId": 204,
                    "tvdbId": 100,
                    "sxxeyy": "S02E04",
                    "outcome": "failed",
                    "ended": "2026-12-17T10:00:04+00:00",
                    "batch": "b-fail",
                },
            ),
            (
                "20261217-100003-000001-100-S02E02",
                {
                    "id": "20261217-100003-000001-100-S02E02",
                    "episodeId": 202,
                    "tvdbId": 100,
                    "sxxeyy": "S02E02",
                    "outcome": "failed",
                    "ended": "2026-12-17T10:00:03+00:00",
                    "batch": "b-fail",
                },
            ),
            # Kept / import / unavailable / cancelled / paused batch progress.
            (
                "20261217-100002-000001-100-S03E01",
                {
                    "id": "20261217-100002-000001-100-S03E01",
                    "episodeId": 301,
                    "tvdbId": 100,
                    "sxxeyy": "S03E01",
                    "outcome": "import",
                    "ended": "2026-12-17T10:00:02+00:00",
                    "batch": "b-paused",
                },
            ),
            (
                "20261217-100001-000001-100-S03E02",
                {
                    "id": "20261217-100001-000001-100-S03E02",
                    "episodeId": 302,
                    "tvdbId": 100,
                    "sxxeyy": "S03E02",
                    "outcome": "downloaded",
                    "ended": "2026-12-17T10:00:01+00:00",
                    "batch": "b-paused",
                },
            ),
            (
                "20261217-100000-000001-100-S03E03",
                {
                    "id": "20261217-100000-000001-100-S03E03",
                    "episodeId": 303,
                    "tvdbId": 100,
                    "sxxeyy": "S03E03",
                    "outcome": "unavailable",
                    "ended": "2026-12-17T10:00:00+00:00",
                    "batch": "b-u",
                },
            ),
        ]
        db.upsert_runs(rows)
        queued = [
            {
                "id": "waiting-204",
                "episodeId": 204,
                "tvdbId": 100,
                "sxxeyy": "S02E04",
                "waiting": True,
                "outcome": "running",
                "batch": "b-fail",
            },
            {
                "id": "waiting-303",
                "episodeId": 303,
                "tvdbId": 100,
                "sxxeyy": "S03E03",
                "waiting": True,
                "paused": True,
                "outcome": "running",
                "batch": "b-paused",
            },
            {
                "id": "waiting-304",
                "episodeId": 304,
                "tvdbId": 100,
                "sxxeyy": "S03E04",
                "waiting": True,
                "paused": True,
                "outcome": "running",
                "batch": "b-paused",
            },
        ]

        page1 = db.query_runs_paginated(
            limit=3,
            offset=0,
            outcome="all",
            run_id="20261217-100000-000001-100-S03E03",
            active_runs={"20261217-100009-000001-100-S01E09"},
            queued_cards=queued,
        )
        assert page1["counts"] == {
            "all": 9,
            "downloaded": 2,
            "failed": 4,
            "stopped": 1,
            "kept": 1,
            "unavailable": 1,
        }
        assert page1["total"] == 9 and page1["has_more"] is True
        assert [c["id"] for c in page1["items"]] == [
            "20261217-100008-000001-100-S01E08",
            "20261217-100007-000001-100-S02E02",
            "20261217-100006-000001-100-S02E01",
        ]
        assert page1["items"][0]["outcome"] == "interrupted"
        # Deep-linked run_id outside page 1 returned in selected without shifting items/offset.
        assert page1["selected"] is not None and page1["selected"]["id"] == "20261217-100000-000001-100-S03E03"
        # Paused job progress: 1 downloaded out of 2 DB rows + 2 queued = 4 total.
        assert page1["batch_progress"] == {"b-paused": {"done": 1, "total": 4}}
        # b-fail retryable failures: ep 201 and 203 (202 is now downloaded; 204 is currently queued).
        assert page1["batch_failures"] == {"b-fail": [201, 203]}
        assert page1["batch_imports"]["b-fail"] == 1

        attention = db.query_runs_paginated(
            outcome="attention", active_runs={"20261217-100009-000001-100-S01E09"}, queued_cards=queued
        )
        assert attention["total"] == 7
        assert len(attention["items"]) == 7
        assert all(row["outcome"] not in ("running", "downloaded") for row in attention["items"])

        # Grouped filters: stopped includes interrupted, kept includes import.
        stopped = db.query_runs_paginated(
            limit=20,
            offset=0,
            outcome="stopped",
            active_runs={"20261217-100009-000001-100-S01E09"},
            queued_cards=queued,
        )
        assert stopped["total"] == 1 and [c["id"] for c in stopped["items"]] == ["20261217-100008-000001-100-S01E08"]
        assert stopped["has_more"] is False

        kept = db.query_runs_paginated(
            limit=20,
            offset=0,
            outcome="kept",
            active_runs={"20261217-100009-000001-100-S01E09"},
            queued_cards=queued,
        )
        assert kept["total"] == 1 and [c["id"] for c in kept["items"]] == ["20261217-100002-000001-100-S03E01"]
    finally:
        db.close()


def test_api_runs_paginated_batch_and_bare_endpoints(tmp_path: Path, monkeypatch) -> None:
    import asyncio
    import importlib

    from aiohttp.test_utils import TestClient, TestServer

    import downstream.web.sync as sync_mod
    import downstream.web.web as web_mod

    monkeypatch.setenv("DOWNSTREAM_DATA", str(tmp_path))
    sync = importlib.reload(sync_mod)
    web = importlib.reload(web_mod)
    coord = web.COORDINATOR
    db, _ = coord.runs_state_db()
    db.upsert_runs(
        [
            (
                f"20261217-1200{i:02d}-000001-900001-S01E{i:02d}",
                {
                    "id": f"20261217-1200{i:02d}-000001-900001-S01E{i:02d}",
                    "series": "Harbor Lights",
                    "tvdbId": 900001,
                    "sxxeyy": f"S01E{i:02d}",
                    "episodeId": 1004 if i == 0 else 1000 + i,
                    "instance": "cinema" if i == 0 else "",
                    "outcome": "failed" if i % 2 == 0 else "downloaded",
                    "started": f"2026-12-17T12:00:{i:02d}+00:00",
                    "ended": f"2026-12-17T12:00:{i:02d}+00:00",
                    "batch": "batch-a" if i < 3 else "batch-b",
                },
            )
            for i in range(6)
        ]
    )
    # The retired run and the current library's S01E04 have the same local episode ID.
    retry_at = web.defer_retry({"episodeIds": [1004], "retry": True}, coord)
    coord.waiting["waiting-9999"] = {
        "id": "waiting-9999",
        "series": "Harbor Lights",
        "episodeId": 9999,
        "tvdbId": 900001,
        "sxxeyy": "S02E01",
        "waiting": True,
        "outcome": "running",
        "batch": "batch-a",
    }

    async def scenario() -> None:
        app = web.web.Application()
        app.router.add_get("/api/runs", web.runs)
        app.router.add_get("/api/v1/downloads", web.v1_downloads)
        async with TestClient(TestServer(app)) as client:
            # Bare /api/runs remains a backward-compatible JSON list.
            bare = await client.get("/api/runs")
            assert bare.status == 200
            bare_data = await bare.json()
            assert isinstance(bare_data, list) and len(bare_data) == 7
            assert bare_data[-1]["episodeId"] is None
            assert bare_data[-2]["episodeId"] == 1001
            downloads = await (await client.get("/api/v1/downloads")).json()
            assert downloads[-1]["episodeId"] is None
            assert downloads[-2]["episodeId"] == 1001

            # Paginated + filtered + deep-link.
            pag = await client.get(
                "/api/runs?paginated=1&limit=2&offset=0&outcome=all&run_id=20261217-120000-000001-900001-S01E00"
            )
            assert pag.status == 200
            body = await pag.json()
            assert len(body["items"]) == 2
            assert body["total"] == 6 and body["has_more"] is True
            assert body["counts"]["failed"] == 3 and body["counts"]["downloaded"] == 3
            assert body["selected"]["id"] == "20261217-120000-000001-900001-S01E00"
            assert body["selected"]["episodeId"] is None
            assert "retry_at" not in body["selected"]
            assert body["items"][1]["retry_at"] == retry_at
            assert body["batch_failures"]["batch-a"] == [1002]
            assert [q["id"] for q in body["queued"]] == ["waiting-9999"]

            last_page = await client.get("/api/runs?paginated=1&limit=1&offset=5")
            assert (await last_page.json())["items"] == [body["selected"]]

            # Multi-batch query includes matching queued_cards() + DB history rows.
            by_batch = await client.get("/api/runs?batch=batch-a")
            assert by_batch.status == 200
            batch_cards = await by_batch.json()
            assert batch_cards[-1]["episodeId"] is None
            assert {c["id"] for c in batch_cards} == {
                "waiting-9999",
                "20261217-120000-000001-900001-S01E00",
                "20261217-120001-000001-900001-S01E01",
                "20261217-120002-000001-900001-S01E02",
            }

            # Validation rejects invalid outcome/limit/offset.
            assert (await client.get("/api/runs?paginated=1&outcome=bogus")).status == 400
            assert (await client.get("/api/runs?paginated=1&limit=0")).status == 400
            assert (await client.get("/api/runs?paginated=1&offset=-1")).status == 400

    asyncio.run(scenario())
    coord.close_state_db()
    del sync
