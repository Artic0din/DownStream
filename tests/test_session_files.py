from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import pytest

from session_files import exclusive_session_lock, write_private_json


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


def test_write_private_json_keeps_saved_state_when_parent_is_not_readable(tmp_path):
    session_directory = tmp_path / "sessions"
    session_directory.mkdir(mode=0o300)
    session_path = session_directory / "provider.json"

    try:
        write_private_json(session_path, {"saved": True})
        assert json.loads(session_path.read_text(encoding="utf-8")) == {"saved": True}
    finally:
        session_directory.chmod(0o700)


def test_write_private_json_does_not_close_transferred_descriptor_on_directory_sync_failure(
    tmp_path, monkeypatch
):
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
