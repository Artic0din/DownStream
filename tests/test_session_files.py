from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

import session_files
from session_files import (
    SESSION_LOCK_TIMEOUT_SECONDS,
    UnsafeSessionFileError,
    ensure_outside_repository,
    ensure_user_active,
    ensure_user_present,
    exclusive_session_lock,
    read_private_json,
    session_file_lock,
    write_private_json,
    write_private_json_or_warn,
)


def test_user_activity_check_ignores_the_api_no_user_bridge() -> None:
    class NoUserBridge:
        def ensure_active(self) -> None:
            raise RuntimeError("This login needs the user")

    ensure_user_active(NoUserBridge())


def test_user_activity_check_still_stops_a_cancelled_run() -> None:
    class CancelledBridge:
        def ensure_active(self) -> None:
            raise RuntimeError("Session was cancelled")

    with pytest.raises(RuntimeError, match="cancelled"):
        ensure_user_active(CancelledBridge())


def test_user_presence_check_raises_the_core_error_for_a_real_no_user_bridge() -> None:
    from unshackle.core.api.input_bridge import NO_USER_MESSAGE, NoUserBridge

    with pytest.raises(RuntimeError, match=NO_USER_MESSAGE):
        ensure_user_present(NoUserBridge())


def test_user_presence_check_allows_interactive_and_bridgeless_runs() -> None:
    class InteractiveBridge:
        def ensure_active(self) -> None:
            raise AssertionError("an interactive run must not be asked")

    ensure_user_present(InteractiveBridge())
    ensure_user_present(None)


def test_write_private_json_replaces_file_with_private_atomic_state(tmp_path, monkeypatch):
    session_path = tmp_path / "provider.json"
    session_path.write_text('{"old":true}\n', encoding="utf-8")
    synced_file_types: list[int] = []
    real_fsync = os.fsync

    def record_fsync(descriptor: int) -> None:
        synced_file_types.append(stat.S_IFMT(os.fstat(descriptor).st_mode))
        real_fsync(descriptor)

    monkeypatch.setattr("session_files.os.fsync", record_fsync)

    write_private_json(session_path, {"new": 1})

    assert json.loads(session_path.read_text(encoding="utf-8")) == {"new": 1}
    assert stat.S_IMODE(session_path.stat().st_mode) == 0o600
    assert list(tmp_path.glob(f".{session_path.name}.*")) == []
    assert synced_file_types == [stat.S_IFREG, stat.S_IFDIR]


def test_exclusive_session_lock_does_not_follow_existing_symlink(tmp_path):
    session_path = tmp_path / "provider.json"
    target = tmp_path / "target"
    target.write_text("unchanged", encoding="utf-8")
    session_path.with_name(f"{session_path.name}.lock").symlink_to(target)

    with pytest.raises(OSError):
        with exclusive_session_lock(session_path):
            pass

    assert target.read_text(encoding="utf-8") == "unchanged"


def test_session_file_lock_resolves_symlinked_parent_before_collapsing_dotdot(tmp_path):
    private_directory = tmp_path / "private" / "sub"
    private_directory.mkdir(parents=True)
    linked_directory = tmp_path / "linked"
    linked_directory.symlink_to(private_directory, target_is_directory=True)

    linked_path = linked_directory / ".." / "provider.json"
    resolved_path = private_directory.parent / "provider.json"

    assert session_file_lock(linked_path) is session_file_lock(resolved_path)


def test_read_private_json_uses_the_opened_regular_file(tmp_path):
    session_path = tmp_path / "provider.json"
    session_path.write_text('{"saved":true}\n', encoding="utf-8")
    session_path.chmod(0o600)

    assert read_private_json(session_path) == {"saved": True}


@pytest.mark.parametrize("unsafe_type", ["symlink", "directory"])
def test_read_private_json_rejects_unsafe_file_types_without_touching_the_target(tmp_path, unsafe_type):
    session_path = tmp_path / "provider.json"
    target = tmp_path / "target"
    target.write_text('{"saved":true}\n', encoding="utf-8")
    target.chmod(0o600)
    if unsafe_type == "symlink":
        session_path.symlink_to(target)
    else:
        session_path.mkdir()

    with pytest.raises(ValueError, match="regular owner-only file"):
        read_private_json(session_path)

    assert target.read_text(encoding="utf-8") == '{"saved":true}\n'


@pytest.mark.parametrize("unsafe_case", ["symlink", "directory", "fifo", "group-readable", "other-owner"])
def test_read_private_json_raises_the_unsafe_file_error_for_each_unsafe_case(tmp_path, monkeypatch, unsafe_case):
    session_path = tmp_path / "provider.json"
    if unsafe_case == "symlink":
        target = tmp_path / "target"
        target.write_text("{}", encoding="utf-8")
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
            monkeypatch.setattr("session_files.os.geteuid", lambda: session_path.stat().st_uid + 1)

    with pytest.raises(UnsafeSessionFileError, match="regular owner-only file"):
        read_private_json(session_path)


@pytest.mark.parametrize("contents", [b'{"saved":', b"[]", b"\xff\xfe"], ids=["truncated", "not-object", "not-utf8"])
def test_read_private_json_raises_a_plain_value_error_for_bad_contents(tmp_path, contents):
    session_path = tmp_path / "provider.json"
    session_path.write_bytes(contents)
    session_path.chmod(0o600)

    with pytest.raises(ValueError) as raised:
        read_private_json(session_path)

    assert not isinstance(raised.value, UnsafeSessionFileError)


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads any file")
def test_read_private_json_treats_an_unreadable_owner_only_file_as_bad_contents(tmp_path):
    session_path = tmp_path / "provider.json"
    session_path.write_text("{}", encoding="utf-8")
    session_path.chmod(0o000)

    with pytest.raises(ValueError) as raised:
        read_private_json(session_path)

    assert not isinstance(raised.value, UnsafeSessionFileError)


HOLD_SESSION_LOCK = """
import sys, time
from pathlib import Path
from session_files import exclusive_session_lock
with exclusive_session_lock(Path(sys.argv[1])):
    print("held", flush=True)
    time.sleep(60)
"""


def test_exclusive_session_lock_is_cancellable_and_recovers_after_process_exit(tmp_path):
    session_path = tmp_path / "provider.json"
    holder = subprocess.Popen(
        [sys.executable, "-c", HOLD_SESSION_LOCK, str(session_path)],
        cwd=Path(__file__).resolve().parents[1],
        stdout=subprocess.PIPE,
        text=True,
    )
    checks = 0

    def check_active() -> None:
        nonlocal checks
        checks += 1
        if checks > 1:
            raise RuntimeError("cancelled")

    try:
        assert holder.stdout is not None and holder.stdout.readline().strip() == "held"
        with pytest.raises(RuntimeError, match="cancelled"):
            with exclusive_session_lock(session_path, timeout=5, check_active=check_active):
                pass
    finally:
        holder.kill()
        holder.wait()

    with exclusive_session_lock(session_path, timeout=1):
        pass


def test_default_session_lock_wait_covers_existing_pairing_windows():
    assert SESSION_LOCK_TIMEOUT_SECONDS > 1_800


def test_write_private_json_keeps_saved_state_when_parent_is_not_readable(tmp_path):
    session_directory = tmp_path / "sessions"
    session_directory.mkdir(mode=0o300)
    session_path = session_directory / "provider.json"

    try:
        write_private_json(session_path, {"saved": True})
        assert json.loads(session_path.read_text(encoding="utf-8")) == {"saved": True}
    finally:
        session_directory.chmod(0o700)


def test_write_private_json_does_not_close_transferred_descriptor_on_directory_sync_failure(tmp_path, monkeypatch):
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

    monkeypatch.setattr("session_files.os.open", fail_directory_open)
    monkeypatch.setattr("session_files.os.close", record_close)

    with pytest.raises(OSError, match="directory sync failed"):
        write_private_json(session_path, {"saved": True})

    assert explicit_close_calls == []


REPOSITORY_ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("relative", ["session.json", "nested/session.json", "."])
def test_ensure_outside_repository_rejects_paths_inside_the_repository(relative: str) -> None:
    with pytest.raises(ValueError, match="keep it out"):
        ensure_outside_repository(REPOSITORY_ROOT / relative, "keep it out")


def test_ensure_outside_repository_rejects_a_symlink_into_the_repository(tmp_path: Path) -> None:
    link = tmp_path / "link"
    link.symlink_to(REPOSITORY_ROOT)

    with pytest.raises(ValueError, match="keep it out"):
        ensure_outside_repository(link / "session.json", "keep it out")


def test_ensure_outside_repository_accepts_a_path_outside_the_repository(tmp_path: Path) -> None:
    ensure_outside_repository(tmp_path / "session.json", "keep it out")


def test_write_private_json_or_warn_logs_one_warning_when_the_disk_write_fails(tmp_path, monkeypatch, caplog):
    session_path = tmp_path / "session.json"
    session_path.write_text('{"saved": true}\n')
    session_path.chmod(0o600)

    def failing_mkstemp(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(session_files.tempfile, "mkstemp", failing_mkstemp)
    caplog.set_level("WARNING", logger="EXAMPLE")

    assert write_private_json_or_warn(session_path, {"new": 1}, service="EXAMPLE") is False

    assert [record.getMessage() for record in caplog.records if record.name == "EXAMPLE"] == [
        "EXAMPLE session could not be stored; this run continues, and the next run renews the saved session "
        "or re-pairs: disk full"
    ]
    assert json.loads(session_path.read_text()) == {"saved": True}


def test_write_private_json_or_warn_still_raises_for_an_unsafe_session_file(tmp_path):
    target = tmp_path / "target.json"
    target.write_text("{}\n")
    session_path = tmp_path / "session.json"
    session_path.symlink_to(target)

    with pytest.raises(ValueError, match="regular owner-only file"):
        write_private_json_or_warn(session_path, {"new": 1}, service="EXAMPLE")


def test_write_private_json_or_warn_stores_the_state_and_reports_success(tmp_path):
    session_path = tmp_path / "session.json"

    assert write_private_json_or_warn(session_path, {"new": 1}, service="EXAMPLE") is True

    assert json.loads(session_path.read_text()) == {"new": 1}


def test_write_private_json_or_warn_reports_success_when_only_the_directory_sync_fails(tmp_path, monkeypatch):
    # os.replace has already published the file; the sync error must not make callers treat it as unsaved.
    session_path = tmp_path / "session.json"
    real_fsync = os.fsync

    def fsync_failing_on_directories(descriptor):
        if stat.S_ISDIR(os.fstat(descriptor).st_mode):
            raise OSError("directory sync failed")
        real_fsync(descriptor)

    monkeypatch.setattr(session_files.os, "fsync", fsync_failing_on_directories)

    assert write_private_json_or_warn(session_path, {"new": 1}, service="EXAMPLE") is True

    assert json.loads(session_path.read_text()) == {"new": 1}
