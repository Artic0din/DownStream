"""Unit tests for resource cleanup, connection closing, and concurrency synchronization (#314)."""

from __future__ import annotations

import importlib
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock
from uuid import UUID

import pytest
import requests

from downstream.downloader.core.api.stats import SeqRing
from downstream.downloader.core.remote_service import RemoteClient
from downstream.downloader.core.session import RnetResponse, RnetSession
from downstream.downloader.core.vault import Vault
from downstream.downloader.core.vaults import Vaults
from downstream.downloader.vaults.SQLite import SQLite

dl_requests = importlib.import_module("downstream.downloader.core.downloaders.requests")


def test_download_closes_auto_created_session(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """When download() creates its own Session, it must close it when finished."""
    closed: list[bool] = []
    real_session = requests.Session

    class TrackingSession(real_session):
        def close(self) -> None:
            closed.append(True)
            super().close()

    monkeypatch.setattr(dl_requests, "Session", TrackingSession)
    target = tmp_path / "already.bin"
    target.write_bytes(b"ok")

    events = list(dl_requests.download("https://example.invalid/file.bin", target, session=None))
    assert events == [{"file_downloaded": target, "written": 2}]
    assert closed == [True]


def test_requests_closes_auto_created_session(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """When requests() creates its own Session, it must close it after downloading."""
    closed: list[bool] = []
    real_session = requests.Session

    class TrackingSession(real_session):
        def close(self) -> None:
            closed.append(True)
            super().close()

    monkeypatch.setattr(dl_requests, "Session", TrackingSession)
    target = tmp_path / "seg.bin"
    target.write_bytes(b"data")

    events = list(dl_requests.requests("https://example.invalid/seg.bin", tmp_path, "seg.bin", session=None))
    assert any(ev.get("file_downloaded") == target for ev in events)
    assert closed == [True]


def test_download_multiprocess_closes_queue_and_processes_on_start_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """If spawning a worker fails midway, started procs, pipes, and the MP queue must all be cleaned up."""
    events: list[str] = []

    class FakeQueue:
        def cancel_join_thread(self) -> None:
            events.append("queue.cancel_join_thread")

        def close(self) -> None:
            events.append("queue.close")

        def join_thread(self) -> None:
            events.append("queue.join_thread")

    class FakeProc:
        def __init__(self, idx: int) -> None:
            self.idx = idx
            self.alive = False
            self.exitcode: int | None = None

        def start(self) -> None:
            if self.idx == 1:
                raise OSError("spawn failed")
            self.alive = True
            events.append(f"proc{self.idx}.start")

        def is_alive(self) -> bool:
            return self.alive

        def terminate(self) -> None:
            events.append(f"proc{self.idx}.terminate")

        def kill(self) -> None:
            self.alive = False
            events.append(f"proc{self.idx}.kill")

        def join(self, timeout: float | None = None) -> None:
            events.append(f"proc{self.idx}.join")

        def close(self) -> None:
            events.append(f"proc{self.idx}.close")

    proc_counter = 0

    class FakeContext:
        def Queue(self) -> FakeQueue:
            return FakeQueue()

        def Process(self, **_kw: Any) -> FakeProc:
            nonlocal proc_counter
            proc = FakeProc(proc_counter)
            proc_counter += 1
            return proc

    monkeypatch.setattr(dl_requests.multiprocessing, "get_context", lambda _mode: FakeContext())

    gen = dl_requests.download_multiprocess(
        urls=[f"https://example.invalid/{i}.ts" for i in range(4)],
        output_dir=tmp_path,
        filename="{i}.ts",
        headers=None,
        cookies=None,
        proxy=None,
        max_workers=2,
        adaptive=False,
        spec={"kind": "none"},
        processes=2,
        debug_logger=None,
    )
    with pytest.raises(OSError, match="spawn failed"):
        list(gen)

    assert "proc0.terminate" in events
    assert "proc0.kill" in events
    assert "proc0.close" in events
    assert "queue.close" in events


def test_download_multiprocess_closes_real_queue_pipes_on_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Parent-only multiprocessing.Queue pipe ends must be closed even when no feeder thread started."""
    real_ctx = dl_requests.multiprocessing.get_context("spawn")
    created_queues: list[Any] = []

    class WrappingContext:
        def Queue(self) -> Any:
            q = real_ctx.Queue()
            created_queues.append(q)
            return q

        def Process(self, **_kw: Any) -> Any:
            class _FailingProc:
                def start(self) -> None:
                    raise OSError("cannot spawn")

            return _FailingProc()

    monkeypatch.setattr(dl_requests.multiprocessing, "get_context", lambda _mode: WrappingContext())
    gen = dl_requests.download_multiprocess(
        urls=[f"https://example.invalid/{i}.ts" for i in range(4)],
        output_dir=tmp_path,
        filename="{i}.ts",
        headers=None,
        cookies=None,
        proxy=None,
        max_workers=2,
        adaptive=False,
        spec={"kind": "none"},
        processes=2,
        debug_logger=None,
    )
    with pytest.raises(OSError, match="cannot spawn"):
        list(gen)

    assert len(created_queues) == 1
    assert created_queues[0]._reader.closed is True
    assert created_queues[0]._writer.closed is True


def test_rnet_session_close_releases_client_and_is_thread_safe(monkeypatch: pytest.MonkeyPatch) -> None:
    created: list[MagicMock] = []
    barrier = threading.Barrier(4)

    def fake_client(**_kw: Any) -> MagicMock:
        time.sleep(0.02)
        c = MagicMock()
        created.append(c)
        return c

    monkeypatch.setattr("downstream.downloader.core.session.rnet.BlockingClient", fake_client)

    sess = RnetSession()
    results: list[Any] = []

    def worker() -> None:
        barrier.wait()
        results.append(sess.ensure_client())

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(created) == 1, "concurrent ensure_client() calls must construct only one client"
    assert all(r is created[0] for r in results)

    sess.close()
    created[0].close.assert_called_once()
    assert sess._client is None
    assert sess.headers._client is None
    assert sess.cookies._client is None


def test_rnet_session_closes_retried_responses(monkeypatch: pytest.MonkeyPatch) -> None:
    closed_responses: list[int] = []

    class FakeRawResp:
        def __init__(self, status: int) -> None:
            self.status_code = status
            self.ok = 200 <= status < 300
            self.headers: dict[str, str] = {}
            self.url = "https://example.invalid/test"
            self.content_length = 0
            self.cookies: list[Any] = []
            self.version = "HTTP_11"
            self.encoding = "utf-8"

        def bytes(self) -> bytes:
            return b"ok"

        def close(self) -> None:
            closed_responses.append(self.status_code)

    raw_resps = [FakeRawResp(503), FakeRawResp(200)]

    class FakeClient:
        def update(self, **_kw: Any) -> None:
            return None

        def request(self, *_a: Any, **_kw: Any) -> FakeRawResp:
            return raw_resps.pop(0)

    monkeypatch.setattr("downstream.downloader.core.session.rnet.BlockingClient", lambda **_kw: FakeClient())
    sess = RnetSession(max_retries=2, backoff_factor=0.0)
    resp = sess.get("https://example.invalid/test", stream=True)
    assert isinstance(resp, RnetResponse)
    assert resp.status_code == 200
    assert closed_responses == [503], "intermediate retried response must be closed before next attempt"


def test_remote_client_close_and_thread_safe_auth_headers() -> None:
    client = RemoteClient("http://srv:8786", "secret", auth_headers=["H1", "H2", "H3"])
    sess = client.session
    closed = []
    orig_close = sess.close
    sess.close = lambda: (closed.append(True), orig_close())[1]  # type: ignore[method-assign]

    # Passing the same failed_index from two threads must advance only once.
    assert client.next_auth_header(0) is True
    assert client._auth_header_index == 1
    assert "H1" not in client.session.headers
    assert client.session.headers.get("H2") == "secret"
    assert client.next_auth_header(0) is True
    assert client._auth_header_index == 1, "concurrent 401 on stale index must not skip H2"
    assert "H1" not in client.session.headers
    assert client.session.headers.get("H2") == "secret"

    client.close()
    assert closed == [True]
    assert client._session is None


def test_sqlite_vault_prunes_dead_thread_connections_and_closes(tmp_path: Path) -> None:
    db_path = tmp_path / "vault.db"
    vault = SQLite("local", db_path)
    assert vault.get_key("0" * 32, "SVC") is None

    # Open connections from ephemeral worker threads; subsequent access must prune dead threads.
    err: list[BaseException] = []

    def reader() -> None:
        try:
            vault.get_key("1" * 32, "SVC")
        except BaseException as exc:
            err.append(exc)

    for _ in range(4):
        t = threading.Thread(target=reader)
        t.start()
        t.join()
    assert err == []

    # Trigger pruning on the main thread: only the live main thread connection remains tracked.
    assert vault.get_key("2" * 32, "SVC") is None
    assert len(vault.conn_factory._connections) == 1

    vaults = Vaults("SVC")
    vaults.vaults.append(vault)
    vaults.close()

    # After close, tracked connections are cleared and closed.
    assert len(vault.conn_factory._connections) == 0


def test_vaults_close_closes_all_vaults() -> None:
    class DummyRemoteVault(Vault):
        local = False

        def __init__(self, name: str) -> None:
            super().__init__(name)
            self.closed = False

        def get_key(self, kid: UUID | str, service: str) -> str | None:
            return None

        def get_keys(self, service: str) -> Iterator[tuple[str, str]]:
            return iter(())

        def add_key(self, service: str, kid: UUID | str, key: str) -> bool:
            return False

        def add_keys(self, service: str, kid_keys: dict) -> int:
            return 0

        def get_services(self) -> Iterator[str]:
            return iter(())

        def close(self) -> None:
            self.closed = True

    v1, v2 = DummyRemoteVault("r1"), DummyRemoteVault("r2")
    with Vaults("SVC") as vaults:
        vaults.vaults = [v1, v2]
        vaults.get_key("a" * 32)
    assert v1.closed and v2.closed


def test_vaults_defers_close_until_slow_remote_lookup_finishes(tmp_path: Path) -> None:
    """Calling close() while a slow remote vault is still running must not block or close SQLite mid-query."""
    release_slow = threading.Event()
    slow_finished = threading.Event()

    class FastRemote(Vault):
        local = False

        def __init__(self) -> None:
            super().__init__("fast")
            self.closed = False

        def get_key(self, kid: UUID | str, service: str) -> str | None:
            return "aa" * 16

        def get_keys(self, service: str) -> Iterator[tuple[str, str]]:
            return iter(())

        def add_key(self, service: str, kid: UUID | str, key: str) -> bool:
            return False

        def add_keys(self, service: str, kid_keys: dict) -> int:
            return 0

        def get_services(self) -> Iterator[str]:
            return iter(())

        def close(self) -> None:
            self.closed = True

    class SlowRemote(Vault):
        local = False

        def __init__(self) -> None:
            super().__init__("slow")
            self.closed = False

        def get_key(self, kid: UUID | str, service: str) -> str | None:
            release_slow.wait(timeout=5.0)
            return "bb" * 16

        def get_keys(self, service: str) -> Iterator[tuple[str, str]]:
            return iter(())

        def add_key(self, service: str, kid: UUID | str, key: str) -> bool:
            return False

        def add_keys(self, service: str, kid_keys: dict) -> int:
            return 0

        def get_services(self) -> Iterator[str]:
            return iter(())

        def close(self) -> None:
            self.closed = True
            slow_finished.set()

    sqlite_vault = SQLite("local", tmp_path / "deferred.db")
    fast = FastRemote()
    slow = SlowRemote()
    vaults = Vaults("SVC")
    vaults.vaults = [sqlite_vault, fast, slow]

    key, source = vaults.get_key("1" * 32)
    assert key == "aa" * 16 and source is fast

    # close() returns immediately without blocking on slow remote or closing SQLite while slow is still running.
    t0 = time.monotonic()
    vaults.close()
    assert time.monotonic() - t0 < 0.5
    assert not fast.closed
    assert not slow.closed

    # Once slow finishes (including its SQLite is_bad_key check), deferred close runs cleanly.
    release_slow.set()
    assert slow_finished.wait(timeout=5.0)
    assert fast.closed and slow.closed
    assert len(sqlite_vault.conn_factory._connections) == 0


def test_dashboard_vault_probe_closes_vaults(monkeypatch: pytest.MonkeyPatch) -> None:
    from downstream.downloader.commands import env as env_cmd
    from downstream.downloader.core import vaults as vaults_mod
    from downstream.downloader.core.api import dashboard_handlers

    closed: list[bool] = []

    class FakeVaults:
        def probe(self, _kid: str) -> str:
            return "ok-vault"

        def close(self) -> None:
            closed.append(True)

    monkeypatch.setattr(dashboard_handlers.config, "key_vaults", [{"type": "SQLite", "name": "test"}])
    monkeypatch.setattr(dashboard_handlers.config, "proxy_providers", {})
    monkeypatch.setattr(env_cmd, "get_dependencies", lambda: [])
    monkeypatch.setattr(vaults_mod, "load_config_vaults", lambda _svc, _cfgs: (FakeVaults(), {}))
    monkeypatch.setattr(vaults_mod, "flag_stores", lambda _cfgs: ["test"])

    results = dashboard_handlers.run_health_checks()
    assert any(r["id"] == "vault:test" and r["status"] == "ok" for r in results)
    assert closed == [True]


def test_seq_ring_is_thread_safe_under_concurrent_appends_and_reads() -> None:
    ring = SeqRing(maxlen=50)
    errors: list[BaseException] = []

    def writer(tid: int) -> None:
        try:
            for i in range(200):
                ring.append({"tid": tid, "i": i})
        except BaseException as exc:
            errors.append(exc)

    def reader() -> None:
        try:
            for _ in range(200):
                items = ring.since(0)
                seqs = [item["seq"] for item in items]
                assert seqs == sorted(seqs)
                assert len(seqs) == len(set(seqs)), f"duplicate seqs: {seqs}"
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=writer, args=(i,)) for i in range(4)] + [
        threading.Thread(target=reader) for _ in range(2)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    assert ring.seq == 800


def test_burst_runs_pruning_removes_dead_threads() -> None:
    import downstream.web.web as web_mod

    dead = SimpleNamespace(is_alive=lambda: False)
    alive = SimpleNamespace(is_alive=lambda: True)
    web_mod.burst_runs.clear()
    web_mod.burst_runs[("", 1)] = dead  # type: ignore[assignment]
    web_mod.burst_runs[("", 2)] = alive  # type: ignore[assignment]

    web_mod.prune_burst_runs()
    assert ("", 1) not in web_mod.burst_runs
    assert ("", 2) in web_mod.burst_runs
    web_mod.burst_runs.clear()


def test_unit_seen_is_thread_safe_under_concurrent_updates() -> None:
    import downstream.web.web as web_mod

    errors: list[BaseException] = []
    with web_mod.UNIT_SEEN_LOCK:
        saved = dict(web_mod.UNIT_SEEN)
        web_mod.UNIT_SEEN.clear()

    try:
        recorded: list[tuple[str, dict[str, str]]] = []
        recorded_lock = threading.Lock()

        def worker(offset: int) -> None:
            try:
                for i in range(50):
                    payload = {"--quality": f"{offset}-{i}"}
                    versions = web_mod.unit_versions({"defaults": payload})
                    with recorded_lock:
                        recorded.append((versions["defaults"], payload))
            except BaseException as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(t,)) for t in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert errors == []
        assert len(recorded) == 200
        with web_mod.UNIT_SEEN_LOCK:
            assert len(web_mod.UNIT_SEEN) == 200
            for digest, payload in recorded:
                assert web_mod.UNIT_SEEN.get(digest) == payload
    finally:
        with web_mod.UNIT_SEEN_LOCK:
            web_mod.UNIT_SEEN.clear()
            web_mod.UNIT_SEEN.update(saved)


def test_dl_with_vault_cleanup_flushes_and_closes_on_success_and_error() -> None:
    from downstream.downloader.commands.dl import dl as dl_cls

    class FakeVaults:
        def __init__(self) -> None:
            self.calls: list[str] = []

        def wait_writes(self) -> None:
            self.calls.append("wait_writes")

        def close(self) -> None:
            self.calls.append("close")

    # Success path
    inst = dl_cls.__new__(dl_cls)
    fake_ok = FakeVaults()
    inst.vaults = fake_ok  # type: ignore[assignment]
    ok_fn = dl_cls._with_vault_cleanup(lambda _self: "ok")  # type: ignore[arg-type, return-value]
    assert ok_fn(inst) == "ok"
    assert fake_ok.calls == ["wait_writes", "close"]

    # Error path
    fake_err = FakeVaults()
    inst.vaults = fake_err  # type: ignore[assignment]

    def boom(_self: Any) -> Any:
        raise RuntimeError("download failed")

    err_fn = dl_cls._with_vault_cleanup(boom)
    with pytest.raises(RuntimeError, match="download failed"):
        err_fn(inst)
    assert fake_err.calls == ["wait_writes", "close"]


def test_handle_single_server_cdm_closes_only_owned_vaults(monkeypatch: pytest.MonkeyPatch) -> None:
    from downstream.downloader.core.api import server_keys

    class FakeVaults:
        def __init__(self) -> None:
            self.closed = 0

        def close(self) -> None:
            self.closed += 1

    owned = FakeVaults()
    caller_owned = FakeVaults()

    def fake_inner(*_args: Any, shared: dict[str, Any] | None = None, **_kwargs: Any) -> dict[str, Any]:
        if shared is not None and "vaults" not in shared:
            shared["vaults"] = owned
        return {}

    monkeypatch.setattr(server_keys, "_handle_single_server_cdm", fake_inner)

    # When shared is None, wrapper creates and closes owned vaults.
    server_keys.handle_single_server_cdm(
        SimpleNamespace(),
        SimpleNamespace(),
        SimpleNamespace(),
        None,
        "wv",
        SimpleNamespace(),
        None,
        None,
        shared=None,
    )
    assert owned.closed == 1

    # When caller supplies shared, wrapper must not close caller's vaults.
    caller_shared: dict[str, Any] = {"vaults": caller_owned}
    server_keys.handle_single_server_cdm(
        SimpleNamespace(),
        SimpleNamespace(),
        SimpleNamespace(),
        None,
        "wv",
        SimpleNamespace(),
        None,
        None,
        shared=caller_shared,
    )
    assert caller_owned.closed == 0
