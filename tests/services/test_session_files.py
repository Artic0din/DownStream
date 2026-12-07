from __future__ import annotations

import gc
import json
import os
import stat
import subprocess
import sys
import threading
import weakref
from pathlib import Path

import pytest

from downstream.services._common import session_files
from downstream.services._common.session_files import (
    SESSION_LOCK_TIMEOUT_SECONDS,
    SessionFileBusyError,
    SessionStore,
    UnsafeSessionFileError,
    ensure_user_present,
)


REPOSITORY_ROOT = Path(__file__).resolve().parents[2]


def test_user_presence_check_raises_the_core_error_for_a_real_no_user_bridge() -> None:
    from downstream.downloader.core.api.input_bridge import NO_USER_MESSAGE, NoUserBridge

    with pytest.raises(RuntimeError, match=NO_USER_MESSAGE):
        ensure_user_present(NoUserBridge())


def test_user_presence_check_still_rejects_when_the_bridge_allows_activity(monkeypatch: pytest.MonkeyPatch) -> None:
    from downstream.downloader.core.api.input_bridge import NO_USER_MESSAGE, NoUserBridge

    monkeypatch.setattr(NoUserBridge, "ensure_active", lambda self: None)

    with pytest.raises(RuntimeError, match=NO_USER_MESSAGE):
        ensure_user_present(NoUserBridge())


def test_user_presence_check_allows_interactive_and_bridgeless_runs() -> None:
    class InteractiveBridge:
        def ensure_active(self) -> None:
            raise AssertionError("an interactive run must not be asked")

    ensure_user_present(InteractiveBridge())
    ensure_user_present(None)


def test_default_session_lock_wait_covers_existing_pairing_windows() -> None:
    assert SESSION_LOCK_TIMEOUT_SECONDS > 1_800


def test_session_store_write_replaces_file_with_private_atomic_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_path = tmp_path / "provider.json"
    session_path.write_text('{"old":true}\n', encoding="utf-8")
    session_path.chmod(0o600)
    synced_file_types: list[int] = []
    real_fsync = os.fsync

    def record_fsync(descriptor: int) -> None:
        synced_file_types.append(stat.S_IFMT(os.fstat(descriptor).st_mode))
        real_fsync(descriptor)

    monkeypatch.setattr("downstream.services._common.session_files.os.fsync", record_fsync)

    store = SessionStore.for_path(session_path, provider="DEMO")
    assert store.write({"new": 1}, strict=True) is True

    assert json.loads(session_path.read_text(encoding="utf-8")) == {"new": 1}
    assert stat.S_IMODE(session_path.stat().st_mode) == 0o600
    assert list(tmp_path.glob(f".{session_path.name}.*")) == []
    assert synced_file_types == [stat.S_IFREG, stat.S_IFDIR]


def test_session_store_lock_does_not_follow_existing_symlink(tmp_path: Path) -> None:
    session_path = tmp_path / "provider.json"
    target = tmp_path / "target"
    target.write_text("unchanged", encoding="utf-8")
    session_path.with_name(f"{session_path.name}.lock").symlink_to(target)

    store = SessionStore.for_path(session_path, provider="DEMO")
    with pytest.raises(OSError):
        with store.lock():
            pass

    assert target.read_text(encoding="utf-8") == "unchanged"


def test_session_store_lock_resolves_symlinked_parent_before_collapsing_dotdot(tmp_path: Path) -> None:
    private_directory = tmp_path / "private" / "sub"
    private_directory.mkdir(parents=True)
    linked_directory = tmp_path / "linked"
    linked_directory.symlink_to(private_directory, target_is_directory=True)

    linked_store = SessionStore.for_path(linked_directory / ".." / "provider.json", provider="DEMO")
    resolved_store = SessionStore.for_path(private_directory.parent / "provider.json", provider="DEMO")
    contended: list[BaseException] = []

    def try_lock_resolved() -> None:
        try:
            with resolved_store.lock(timeout=0):
                pass
        except BaseException as exc:
            contended.append(exc)

    with linked_store.lock():
        worker = threading.Thread(target=try_lock_resolved)
        worker.start()
        worker.join()

    assert len(contended) == 1
    assert isinstance(contended[0], SessionFileBusyError)


def test_session_store_read_uses_the_opened_regular_file(tmp_path: Path) -> None:
    session_path = tmp_path / "provider.json"
    session_path.write_text('{"saved":true}\n', encoding="utf-8")
    session_path.chmod(0o600)

    assert SessionStore.for_path(session_path, provider="DEMO").read() == {"saved": True}


@pytest.mark.parametrize("unsafe_case", ["symlink", "directory", "fifo", "group-readable", "other-owner"])
def test_session_store_read_raises_unsafe_error_without_touching_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unsafe_case: str
) -> None:
    session_path = tmp_path / "provider.json"
    target = tmp_path / "target"
    if unsafe_case == "symlink":
        target.write_text('{"saved":true}\n', encoding="utf-8")
        target.chmod(0o600)
        session_path.symlink_to(target)
    elif unsafe_case == "directory":
        session_path.mkdir()
    elif unsafe_case == "fifo":
        os.mkfifo(session_path, 0o600)
    else:
        session_path.write_text("{}", encoding="utf-8")
        session_path.chmod(0o640 if unsafe_case == "group-readable" else 0o600)
        if unsafe_case == "other-owner":
            monkeypatch.setattr(
                "downstream.services._common.session_files.os.geteuid", lambda: session_path.stat().st_uid + 1
            )

    with pytest.raises(UnsafeSessionFileError, match="regular owner-only file"):
        SessionStore.for_path(session_path, provider="DEMO").read()

    if unsafe_case == "symlink":
        assert target.read_text(encoding="utf-8") == '{"saved":true}\n'


@pytest.mark.parametrize("contents", [b'{"saved":', b"[]", b"\xff\xfe"], ids=["truncated", "not-object", "not-utf8"])
def test_session_store_read_raises_plain_value_error_for_bad_contents(tmp_path: Path, contents: bytes) -> None:
    session_path = tmp_path / "provider.json"
    session_path.write_bytes(contents)
    session_path.chmod(0o600)

    with pytest.raises(ValueError) as raised:
        SessionStore.for_path(session_path, provider="DEMO").read()

    assert not isinstance(raised.value, UnsafeSessionFileError)


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads any file")
def test_session_store_read_treats_unreadable_owner_only_file_as_bad_contents(tmp_path: Path) -> None:
    session_path = tmp_path / "provider.json"
    session_path.write_text("{}", encoding="utf-8")
    session_path.chmod(0o000)

    with pytest.raises(ValueError) as raised:
        SessionStore.for_path(session_path, provider="DEMO").read()

    assert not isinstance(raised.value, UnsafeSessionFileError)


HOLD_SESSION_LOCK = """
import sys, time
from pathlib import Path
from downstream.services._common.session_files import SessionStore
with SessionStore.for_path(Path(sys.argv[1]), provider="DEMO").lock():
    print("held", flush=True)
    time.sleep(60)
"""


def test_session_store_lock_is_cancellable_and_recovers_after_process_exit(tmp_path: Path) -> None:
    session_path = tmp_path / "provider.json"
    holder = subprocess.Popen(
        [sys.executable, "-c", HOLD_SESSION_LOCK, str(session_path)],
        cwd=REPOSITORY_ROOT,
        stdout=subprocess.PIPE,
        text=True,
    )
    checks = 0

    class CancellingBridge:
        def ensure_active(self) -> None:
            nonlocal checks
            checks += 1
            if checks > 1:
                raise RuntimeError("cancelled")

    try:
        assert holder.stdout is not None and holder.stdout.readline().strip() == "held"
        store = SessionStore.for_path(session_path, provider="DEMO", bridge=CancellingBridge())
        with pytest.raises(RuntimeError, match="cancelled"):
            with store.lock(timeout=5):
                pass
    finally:
        holder.kill()
        holder.wait()

    with SessionStore.for_path(session_path, provider="DEMO").lock(timeout=1):
        pass


def test_session_store_write_keeps_saved_state_when_parent_is_not_readable(tmp_path: Path) -> None:
    session_directory = tmp_path / "sessions"
    session_directory.mkdir(mode=0o300)
    session_path = session_directory / "provider.json"

    try:
        SessionStore.for_path(session_path, provider="DEMO").write({"saved": True}, strict=True)
        assert json.loads(session_path.read_text(encoding="utf-8")) == {"saved": True}
    finally:
        session_directory.chmod(0o700)


def test_session_store_strict_write_does_not_close_transferred_descriptor_on_directory_sync_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_path = tmp_path / "provider.json"
    real_open = os.open
    real_close = os.close
    explicit_close_calls: list[int] = []

    def fail_directory_open(path: str | bytes | Path, flags: int, mode: int = 0o777) -> int:
        if Path(path) == tmp_path and flags & os.O_DIRECTORY:
            raise OSError("directory sync failed")
        return real_open(path, flags, mode)

    def record_close(descriptor: int) -> None:
        explicit_close_calls.append(descriptor)
        real_close(descriptor)

    monkeypatch.setattr("downstream.services._common.session_files.os.open", fail_directory_open)
    monkeypatch.setattr("downstream.services._common.session_files.os.close", record_close)

    with pytest.raises(OSError, match="directory sync failed"):
        SessionStore.for_path(session_path, provider="DEMO").write({"saved": True}, strict=True)

    assert explicit_close_calls == []


@pytest.mark.parametrize("relative", ["session.json", "nested/session.json", "."])
def test_session_store_rejects_paths_inside_the_repository(relative: str) -> None:
    with pytest.raises(ValueError, match="outside this repository"):
        SessionStore.for_path(REPOSITORY_ROOT / relative, provider="DEMO")


def test_session_store_rejects_a_symlink_parent_into_the_repository(tmp_path: Path) -> None:
    link = tmp_path / "link"
    link.symlink_to(REPOSITORY_ROOT)

    with pytest.raises(ValueError, match="outside this repository"):
        SessionStore.for_path(link / "session.json", provider="DEMO")


def test_session_store_write_warns_once_when_disk_write_fails_and_reports_success_after_replace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    session_path = tmp_path / "session.json"
    session_path.write_text('{"saved": true}\n', encoding="utf-8")
    session_path.chmod(0o600)
    store = SessionStore.for_path(session_path, provider="EXAMPLE")

    real_mkstemp = session_files.tempfile.mkstemp

    def failing_mkstemp(*_args: object, **_kwargs: object) -> tuple[int, str]:
        raise OSError("disk full")

    monkeypatch.setattr(session_files.tempfile, "mkstemp", failing_mkstemp)
    caplog.set_level("WARNING", logger="EXAMPLE")

    assert store.write({"new": 1}) is False
    assert [record.getMessage() for record in caplog.records if record.name == "EXAMPLE"] == [
        "EXAMPLE session could not be stored; this run continues, and the next run renews the saved session "
        "or re-pairs: disk full"
    ]
    assert json.loads(session_path.read_text(encoding="utf-8")) == {"saved": True}

    # If only the directory sync fails after os.replace, the write still counts as saved.
    monkeypatch.setattr(session_files.tempfile, "mkstemp", real_mkstemp)
    real_fsync = os.fsync

    def fsync_failing_on_directories(descriptor: int) -> None:
        if stat.S_ISDIR(os.fstat(descriptor).st_mode):
            raise OSError("directory sync failed")
        real_fsync(descriptor)

    monkeypatch.setattr(session_files.os, "fsync", fsync_failing_on_directories)
    assert store.write({"new": 2}) is True
    assert store.has_unsaved is False
    assert json.loads(session_path.read_text(encoding="utf-8")) == {"new": 2}


def test_session_store_busy_error_is_retryable_and_avoids_sign_in_words(
    assert_retryable_outage, tmp_path: Path
) -> None:
    session_path = tmp_path / "binge-session.json"
    store = SessionStore.for_path(session_path, provider="BINGE")
    with store.lock():
        other = SessionStore.for_path(session_path, provider="BINGE")
        held_error: BaseException | None = None

        def contend() -> None:
            nonlocal held_error
            try:
                with other.lock(timeout=0):
                    pass
            except BaseException as exc:
                held_error = exc

        worker = threading.Thread(target=contend)
        worker.start()
        worker.join()

    assert isinstance(held_error, SessionFileBusyError)
    assert isinstance(held_error, TimeoutError)
    assert "BINGE" in str(held_error)
    assert "session" not in str(held_error).lower()
    assert session_path.name not in str(held_error)
    assert_retryable_outage(held_error)


def test_session_store_from_config_works_with_object_new_and_releases_weakref(tmp_path: Path) -> None:
    class FakeProvider:
        _sessions = SessionStore.from_config("DEMO")

    provider = object.__new__(FakeProvider)
    session_path = tmp_path / "demo.json"
    provider.config = {"session_file": str(session_path)}
    provider._input_bridge = None

    assert provider._sessions.is_configured is True
    with provider._sessions.lock() as locked_path:
        assert locked_path == session_path.parent.resolve() / session_path.name
        assert provider._sessions.read() is None
        assert provider._sessions.write({"token": "abc"}) is True
        assert provider._sessions.read() == {"token": "abc"}

    finalized = False

    def mark_finalized() -> None:
        nonlocal finalized
        finalized = True

    weakref.finalize(provider, mark_finalized)
    del provider
    gc.collect()
    assert finalized is True


def test_session_store_path_policy_enforces_absolute_outside_repo_and_preserves_leaf_symlink(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="absolute path"):
        SessionStore.for_path(Path("relative/session.json"), provider="DEMO")

    with pytest.raises(ValueError, match="outside"):
        SessionStore.for_path(REPOSITORY_ROOT / "session.json", provider="DEMO")

    target = tmp_path / "real.json"
    target.write_text('{"secret": 1}\n', encoding="utf-8")
    target.chmod(0o600)
    leaf_link = tmp_path / "link.json"
    leaf_link.symlink_to(target)

    # Even though target is outside the repo, the leaf symlink must NOT be resolved away.
    store = SessionStore.for_path(leaf_link, provider="DEMO")
    with pytest.raises(UnsafeSessionFileError):
        store.read()
    with pytest.raises(UnsafeSessionFileError):
        store.write({"secret": 2})


def test_session_store_write_rejects_group_readable_existing_file_as_unsafe(tmp_path: Path) -> None:
    session_path = tmp_path / "demo.json"
    session_path.write_text('{"old": 1}\n', encoding="utf-8")
    session_path.chmod(0o640)

    store = SessionStore.for_path(session_path, provider="DEMO")
    with pytest.raises(UnsafeSessionFileError):
        store.write({"new": 2})


def test_session_store_optional_mode_handles_missing_and_invalid_config(tmp_path: Path) -> None:
    class OptionalProvider:
        _sessions = SessionStore.from_config("OPT", required=False)

    provider = object.__new__(OptionalProvider)
    provider.config = {}
    provider._input_bridge = None

    assert provider._sessions.is_configured is False
    with provider._sessions.lock() as locked_path:
        assert locked_path is None
    assert provider._sessions.read() is None
    with pytest.raises(ValueError, match="session_file"):
        provider._sessions.write({"a": 1})

    # Configured but invalid (relative or non-string) is still considered configured and raises.
    provider.config = {"session_file": "relative.json"}
    assert provider._sessions.is_configured is True
    with pytest.raises(ValueError, match="absolute path"):
        provider._sessions.read()

    provider.config = {"session_file": True}
    assert provider._sessions.is_configured is True
    with pytest.raises(ValueError, match="path string"):
        provider._sessions.read()


def test_session_store_corrupt_json_default_raises_and_recover_corrupt_warns_and_returns_none(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    session_path = tmp_path / "broken.json"
    session_path.write_text("{truncated", encoding="utf-8")
    session_path.chmod(0o600)

    strict_store = SessionStore.for_path(session_path, provider="DEMO")
    with pytest.raises(ValueError) as raised:
        strict_store.read()
    assert not isinstance(raised.value, UnsafeSessionFileError)

    recover_store = SessionStore.for_path(session_path, provider="DEMO", recover_corrupt=True)
    caplog.set_level("WARNING", logger="DEMO")
    assert recover_store.read() is None
    assert any(session_path.name in r.getMessage() and str(tmp_path) not in r.getMessage() for r in caplog.records)

    # Unsafe file must STILL raise even with recover_corrupt=True.
    session_path.chmod(0o644)
    with pytest.raises(UnsafeSessionFileError):
        recover_store.read()


def test_session_store_unsaved_cache_isolation_and_strict_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    class Provider:
        _sessions = SessionStore.from_config("DEMO")

    provider = object.__new__(Provider)
    first_path = tmp_path / "first.json"
    first_path.write_text('{"token": "disk"}\n', encoding="utf-8")
    first_path.chmod(0o600)
    provider.config = {"session_file": str(first_path)}
    provider._input_bridge = None

    real_mkstemp = session_files.tempfile.mkstemp

    def fail_mkstemp(*_args: object, **_kwargs: object) -> tuple[int, str]:
        raise OSError("disk full")

    monkeypatch.setattr(session_files.tempfile, "mkstemp", fail_mkstemp)
    caplog.set_level("WARNING", logger="DEMO")

    assert provider._sessions.write({"token": "memory"}) is False
    assert provider._sessions.has_unsaved is True
    read_back = provider._sessions.read()
    assert read_back == {"token": "memory"}
    # Mutating the returned copy must not corrupt cached unsaved state.
    assert read_back is not None
    read_back["token"] = "mutated"
    assert provider._sessions.read() == {"token": "memory"}
    assert provider._sessions.read(from_disk=True) == {"token": "disk"}

    with pytest.raises(OSError, match="disk full"):
        provider._sessions.write({"token": "strict"}, strict=True)

    # Switching config path invalidates unsaved state for the old path.
    second_path = tmp_path / "second.json"
    provider.config["session_file"] = str(second_path)
    assert provider._sessions.has_unsaved is False
    assert provider._sessions.read() is None

    # Restoring disk write clears unsaved state.
    provider.config["session_file"] = str(first_path)
    assert provider._sessions.write({"token": "memory2"}) is False
    assert provider._sessions.has_unsaved is True
    monkeypatch.setattr(session_files.tempfile, "mkstemp", real_mkstemp)
    assert provider._sessions.write({"token": "saved"}) is True
    assert provider._sessions.has_unsaved is False
    assert provider._sessions.read(from_disk=True) == {"token": "saved"}


def test_session_store_lock_polls_bridge_cancellation_and_ignores_no_user_bridge(tmp_path: Path) -> None:
    class NoUserBridge:
        def ensure_active(self) -> None:
            raise RuntimeError("This login needs the user")

    class CancelledBridge:
        def ensure_active(self) -> None:
            raise RuntimeError("Session was cancelled")

    class Provider:
        _sessions = SessionStore.from_config("DEMO")

    session_path = tmp_path / "demo.json"
    provider = object.__new__(Provider)
    provider.config = {"session_file": str(session_path)}
    provider._input_bridge = NoUserBridge()

    with provider._sessions.lock():
        pass

    held = threading.Event()
    release = threading.Event()

    def hold() -> None:
        holder = SessionStore.for_path(session_path, provider="DEMO")
        with holder.lock():
            held.set()
            release.wait()

    thread = threading.Thread(target=hold)
    thread.start()
    assert held.wait(5)
    try:
        provider._input_bridge = CancelledBridge()
        with pytest.raises(RuntimeError, match="cancelled"):
            with provider._sessions.lock(timeout=5):
                pass
    finally:
        release.set()
        thread.join()


def test_session_store_lock_is_reentrant_and_releases_only_on_outer_exit(tmp_path: Path) -> None:
    session_path = tmp_path / "demo.json"
    store = SessionStore.for_path(session_path, provider="DEMO")

    def other_thread_can_lock() -> bool:
        acquired = False

        def probe() -> None:
            nonlocal acquired
            try:
                with SessionStore.for_path(session_path, provider="DEMO").lock(timeout=0):
                    acquired = True
            except SessionFileBusyError:
                acquired = False

        worker = threading.Thread(target=probe)
        worker.start()
        worker.join()
        return acquired

    with store.lock():
        with store.lock():
            assert other_thread_can_lock() is False
        # Inner exit must not release the OS or thread lock while the outer lock is still held.
        assert other_thread_can_lock() is False
    assert other_thread_can_lock() is True


def test_session_store_lock_releases_thread_lock_when_os_close_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_path = tmp_path / "demo.json"
    store = SessionStore.for_path(session_path, provider="DEMO")
    real_close = os.close
    failed_once = False

    def fail_first_close(descriptor: int) -> None:
        nonlocal failed_once
        if not failed_once:
            failed_once = True
            real_close(descriptor)
            raise OSError("storage close failed")
        real_close(descriptor)

    monkeypatch.setattr("downstream.services._common.session_files.os.close", fail_first_close)

    with pytest.raises(OSError, match="storage close failed"):
        with store.lock():
            pass

    # A subsequent caller on another thread must still acquire the lock instead of deadlocking.
    acquired = False

    def probe() -> None:
        nonlocal acquired
        with SessionStore.for_path(session_path, provider="DEMO").lock(timeout=1):
            acquired = True

    worker = threading.Thread(target=probe)
    worker.start()
    worker.join()
    assert acquired is True
