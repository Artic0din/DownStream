"""Unit tests for shared atomic file writes, inode-aware file_stamp, and cross-platform file locks."""

from __future__ import annotations

import errno
import os
import stat
import subprocess
import sys
import threading
from pathlib import Path
from types import ModuleType

import pytest

from downstream.downloader.core.utils import atomic_io
from downstream.downloader.core.utils.atomic_io import (
    PRIVATE,
    exclusive_file_lock,
    file_stamp,
    lock_fd,
    shared_or_private,
    unlock_fd,
    write_atomic,
)
from downstream.web import files as web_files

pytestmark = pytest.mark.unit


def test_web_files_reexports_shared_atomic_io_primitives() -> None:
    assert web_files.PRIVATE == atomic_io.PRIVATE
    assert web_files.file_stamp is atomic_io.file_stamp
    assert web_files.shared_or_private is atomic_io.shared_or_private
    assert web_files.write_atomic is atomic_io.write_atomic
    assert web_files.exclusive_file_lock is atomic_io.exclusive_file_lock


def test_file_stamp_detects_same_mtime_same_size_atomic_replace(tmp_path: Path) -> None:
    target = tmp_path / "state.json"
    write_atomic(target, '{"v": 111}')
    before = file_stamp(target)
    first_mtime_ns = target.stat().st_mtime_ns

    write_atomic(target, '{"v": 222}')
    os.utime(target, ns=(first_mtime_ns, first_mtime_ns))

    after = file_stamp(target)
    assert (after[0], after[1]) == (before[0], before[1])
    assert after != before


def test_write_atomic_preserves_permissions_and_cleans_up_on_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "nested" / "secret.json"
    write_atomic(target, '{"a": 1}')
    assert stat.S_IMODE(target.stat().st_mode) == PRIVATE

    os.chmod(target, 0o640)
    write_atomic(target, '{"a": 2}')
    assert stat.S_IMODE(target.stat().st_mode) == 0o640

    def fail_replace(_src: str | os.PathLike[str], _dst: str | os.PathLike[str]) -> None:
        raise OSError("simulated replace failure")

    monkeypatch.setattr(os, "replace", fail_replace)
    with pytest.raises(OSError, match="simulated replace failure"):
        write_atomic(target, '{"a": 3}')

    assert target.read_text(encoding="utf-8") == '{"a": 2}'
    assert list(target.parent.glob(".*.tmp")) == []


def test_shared_or_private_distinguishes_setgid_group_writable_folders(tmp_path: Path) -> None:
    private_dir = tmp_path / "private"
    private_dir.mkdir(mode=0o700)
    assert shared_or_private(private_dir) == PRIVATE

    shared_dir = tmp_path / "shared"
    shared_dir.mkdir()
    os.chmod(shared_dir, 0o2770)
    if shared_dir.stat().st_mode & 0o2020 == 0o2020:
        assert shared_or_private(shared_dir) == 0o660


def test_exclusive_file_lock_is_reentrant_and_mutually_exclusive_across_threads(tmp_path: Path) -> None:
    lock_path = tmp_path / ".state.lock"
    errors: list[BaseException] = []

    def try_acquire() -> None:
        try:
            with exclusive_file_lock(lock_path, timeout=0):
                pass
        except BaseException as exc:
            errors.append(exc)

    with exclusive_file_lock(lock_path):
        with exclusive_file_lock(lock_path):
            worker = threading.Thread(target=try_acquire)
            worker.start()
            worker.join()
        assert len(errors) == 1 and isinstance(errors[0], TimeoutError)

        # Still held after inner exit.
        worker2 = threading.Thread(target=try_acquire)
        worker2.start()
        worker2.join()
        assert len(errors) == 2

    # Released after outer exit.
    worker3 = threading.Thread(target=try_acquire)
    worker3.start()
    worker3.join()
    assert len(errors) == 2


HOLD_LOCK_SCRIPT = """
import sys, time
from pathlib import Path
from downstream.downloader.core.utils.atomic_io import exclusive_file_lock
with exclusive_file_lock(Path(sys.argv[1])):
    print("locked", flush=True)
    time.sleep(30)
"""


def test_exclusive_file_lock_serializes_across_processes_and_supports_cancellation(tmp_path: Path) -> None:
    lock_path = tmp_path / ".cross.lock"
    repo_root = Path(__file__).resolve().parents[3]
    holder = subprocess.Popen(
        [sys.executable, "-c", HOLD_LOCK_SCRIPT, str(lock_path)],
        cwd=repo_root,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout is not None and holder.stdout.readline().strip() == "locked"
        with pytest.raises(TimeoutError):
            with exclusive_file_lock(lock_path, timeout=0):
                pass

        checks = 0

        def cancel_after_one() -> None:
            nonlocal checks
            checks += 1
            if checks > 1:
                raise RuntimeError("cancelled-wait")

        with pytest.raises(RuntimeError, match="cancelled-wait"):
            with exclusive_file_lock(lock_path, timeout=5.0, poll_interval=0.01, check_active=cancel_after_one):
                pass
    finally:
        holder.kill()
        holder.wait()

    with exclusive_file_lock(lock_path, timeout=1.0):
        pass


def test_windows_msvcrt_blocking_and_nonblocking_lock_dispatch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_msvcrt = ModuleType("msvcrt")
    lk_lock, lk_nblck, lk_unlck = 1, 2, 0
    seen: list[int] = []
    busy_once = {"blocking": True, "nonblocking": True}

    def fake_locking(fd: int, op: int, length: int) -> None:
        assert os.lseek(fd, 0, os.SEEK_CUR) == 0 and length == 1
        seen.append(op)
        os.lseek(fd, 1, os.SEEK_SET)
        if op == lk_lock and busy_once["blocking"]:
            busy_once["blocking"] = False
            raise OSError(errno.EACCES, "busy")
        if op == lk_nblck and busy_once["nonblocking"]:
            busy_once["nonblocking"] = False
            raise OSError(errno.EDEADLK, "busy")

    vars(fake_msvcrt).update(LK_LOCK=lk_lock, LK_NBLCK=lk_nblck, LK_UNLCK=lk_unlck, locking=fake_locking)

    probe = tmp_path / "probe.lock"
    fd = os.open(probe, os.O_CREAT | os.O_RDWR, PRIVATE)
    try:
        with monkeypatch.context() as patch:
            patch.setattr(sys, "platform", "win32")
            patch.setitem(sys.modules, "fcntl", None)
            patch.setitem(sys.modules, "msvcrt", fake_msvcrt)
            patch.setattr(atomic_io, "WINDOWS_LOCK_RETRY_SECONDS", 0.0)

            assert lock_fd(fd, blocking=True) is True
            unlock_fd(fd)
            assert lock_fd(fd, blocking=False) is False
            assert lock_fd(fd, blocking=False) is True
            unlock_fd(fd)
    finally:
        os.close(fd)

    assert seen == [lk_lock, lk_lock, lk_unlck, lk_nblck, lk_nblck, lk_unlck]


def test_web_read_json_uses_explicit_utf8_encoding(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "unicode.json"
    payload = {"title": "Café — 日本語 🎬"}
    write_atomic(target, '{"title": "Café — 日本語 🎬"}')

    observed_encodings: list[str | None] = []
    real_read_text = Path.read_text

    def spy_read_text(self: Path, encoding: str | None = None, errors: str | None = None) -> str:
        if self == target:
            observed_encodings.append(encoding)
        return real_read_text(self, encoding=encoding, errors=errors)

    monkeypatch.setattr(Path, "read_text", spy_read_text)
    assert web_files.read_json(target, {}) == payload
    assert observed_encodings == ["utf-8"]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX flock interoperability check")
def test_session_store_lock_interoperates_with_external_posix_flock(tmp_path: Path) -> None:
    from downstream.services._common.session_files import SessionFileBusyError, SessionStore

    session_path = tmp_path / "provider.json"
    lock_path = session_path.with_name(f"{session_path.name}.lock")
    hold_flock = (
        "import fcntl, os, sys, time\n"
        "fd = os.open(sys.argv[1], os.O_CREAT | os.O_RDWR, 0o600)\n"
        "fcntl.flock(fd, fcntl.LOCK_EX)\n"
        "print('held', flush=True)\n"
        "time.sleep(30)\n"
    )
    holder = subprocess.Popen(
        [sys.executable, "-c", hold_flock, str(lock_path)],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout is not None and holder.stdout.readline().strip() == "held"
        store = SessionStore.for_path(session_path, provider="DEMO")
        with pytest.raises(SessionFileBusyError):
            with store.lock(timeout=0):
                pass
    finally:
        holder.kill()
        holder.wait()


def test_write_atomic_retries_windows_replace_sharing_violation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "history.jsonl"
    real_replace = os.replace
    attempts = 0

    def flaky_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise PermissionError("file held open by reader")
        real_replace(src, dst)

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(os, "replace", flaky_replace)
    monkeypatch.setattr(atomic_io.time, "sleep", lambda _s: None)

    write_atomic(target, "line1\n")
    assert attempts == 3
    assert target.read_text(encoding="utf-8") == "line1\n"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX lockf EACCES contention check")
def test_posix_nonblocking_lock_fd_treats_eacces_as_contention(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import fcntl

    probe = tmp_path / "probe.lock"
    fd = os.open(probe, os.O_CREAT | os.O_RDWR, PRIVATE)
    try:
        monkeypatch.setattr(
            fcntl, "lockf", lambda _fd, _op: (_ for _ in ()).throw(PermissionError(errno.EACCES, "busy"))
        )
        assert lock_fd(fd, blocking=False, posix_backend="lockf") is False
    finally:
        os.close(fd)


def test_write_atomic_opener_creates_the_temp_file_and_skips_a_taken_name(tmp_path: Path) -> None:
    target = tmp_path / "session.json"
    opened: list[Path] = []

    def opener(path: Path) -> int:
        opened.append(path)
        if len(opened) == 1:
            raise FileExistsError(errno.EEXIST, "taken", str(path))
        return os.open(path, os.O_CREAT | os.O_EXCL | os.O_RDWR | getattr(os, "O_BINARY", 0), PRIVATE)

    write_atomic(target, "{}\n", mode=PRIVATE, opener=opener)

    assert target.read_text(encoding="utf-8") == "{}\n"
    assert len(opened) == 2 and opened[0] != opened[1]
    assert all(path.parent == tmp_path and path.name.startswith(".session.json.") for path in opened)
    assert sorted(path.name for path in tmp_path.iterdir()) == ["session.json"]


def test_write_atomic_opener_temp_file_is_removed_when_the_swap_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "session.json"

    def opener(path: Path) -> int:
        return os.open(path, os.O_CREAT | os.O_EXCL | os.O_RDWR | getattr(os, "O_BINARY", 0), PRIVATE)

    monkeypatch.setattr(atomic_io, "_replace_atomic", lambda _src, _dst: (_ for _ in ()).throw(OSError("disk")))

    with pytest.raises(OSError, match="disk"):
        write_atomic(target, "{}\n", opener=opener)

    assert list(tmp_path.iterdir()) == []


def test_exclusive_file_lock_opens_the_lock_with_the_given_opener(tmp_path: Path) -> None:
    lock_path = tmp_path / "state.lock"
    opened: list[Path] = []

    def opener(path: Path) -> int:
        opened.append(path)
        return os.open(path, os.O_CREAT | os.O_RDWR | getattr(os, "O_BINARY", 0), PRIVATE)

    with exclusive_file_lock(lock_path, timeout=0, opener=opener):
        with exclusive_file_lock(lock_path, timeout=0, opener=opener):
            pass

    assert opened == [tmp_path.resolve() / "state.lock"]


def test_fsync_fd_and_fsync_file_excuse_unsupported_but_raise_io_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "record.json"
    target.write_text("ok", encoding="utf-8")

    monkeypatch.setattr(atomic_io.os, "fsync", lambda _fd: (_ for _ in ()).throw(OSError(errno.ENOTSUP, "no sync")))
    atomic_io.fsync_fd(1)
    atomic_io.fsync_file(target)

    # Default fsync_directory still surfaces OSError unless ignore_errnos is specified.
    if os.name != "nt" and hasattr(os, "O_DIRECTORY"):
        with pytest.raises(OSError) as exc_info:
            atomic_io.fsync_directory(tmp_path)
        assert exc_info.value.errno == errno.ENOTSUP
        atomic_io.fsync_directory(tmp_path, ignore_errnos=atomic_io.FSYNC_UNSUPPORTED_ERRNOS)

    monkeypatch.setattr(atomic_io.os, "fsync", lambda _fd: (_ for _ in ()).throw(OSError(errno.EIO, "io fail")))
    with pytest.raises(OSError) as io_exc:
        atomic_io.fsync_fd(1)
    assert io_exc.value.errno == errno.EIO
    with pytest.raises(OSError) as file_io_exc:
        atomic_io.fsync_file(target)
    assert file_io_exc.value.errno == errno.EIO

    # Missing file is a silent no-op for fsync_file.
    atomic_io.fsync_file(tmp_path / "does-not-exist")
