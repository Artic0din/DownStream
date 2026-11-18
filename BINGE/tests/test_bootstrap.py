"""Tests for the supported BINGE private session import flow."""

from __future__ import annotations

import fcntl
import getpass
import json
import os
import stat
import sys
import uuid
import warnings
from collections import deque
from pathlib import Path

import pytest

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
if str(REPOSITORY_ROOT) not in sys.path:
    sys.path.insert(0, str(REPOSITORY_ROOT))

from BINGE import bootstrap  # noqa: E402


class FakeResponse:
    def __init__(self, status_code: int, payload: object = None) -> None:
        self.status_code = status_code
        self.payload = payload

    def json(self) -> object:
        return self.payload


class FakeSession:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict[str, object]]] = []
        self.responses: deque[FakeResponse] = deque()

    def add(self, *responses: FakeResponse) -> None:
        self.responses.extend(responses)

    def post(self, url: str, **kwargs: object) -> FakeResponse:
        self.calls.append(("POST", url, kwargs))
        return self.responses.popleft()


def prompted(values: dict[str, str]):
    def prompt(message: str) -> str:
        for key, value in values.items():
            if key in message:
                return value
        raise AssertionError(f"unexpected prompt: {message}")

    return prompt


def run_import(
    tmp_path: Path,
    session: FakeSession,
    *argv: str,
    answers: dict[str, str] | None = None,
) -> int:
    return bootstrap.main(
        [*argv],
        session=session,
        prompt=prompted(answers or {}),
    )


def test_import_writes_private_session_file(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    session = FakeSession()
    session.add(FakeResponse(200, {"AuthToken": {"Token": "renewed-token"}}))
    target = tmp_path / "binge-session.json"

    result = run_import(
        tmp_path,
        session,
        "--output",
        str(target),
        answers={"Bearer": "captured-token", "device": "captured-device"},
    )

    assert result == 0
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    state = json.loads(target.read_text(encoding="utf-8"))
    assert state == {"device_id": "captured-device", "token": "renewed-token"}
    output = capsys.readouterr().out
    assert "captured-token" not in output
    assert "renewed-token" not in output
    assert "captured-device" not in output


def test_import_validates_against_the_refresh_endpoint(tmp_path: Path) -> None:
    session = FakeSession()
    session.add(FakeResponse(200, {"AuthToken": {"Token": "renewed-token"}}))

    run_import(
        tmp_path,
        session,
        "--output",
        str(tmp_path / "session.json"),
        answers={"Bearer": "captured-token", "device": "captured-device"},
    )

    method, url, kwargs = session.calls[0]
    assert method == "POST"
    assert url == bootstrap.REFRESH_ENDPOINT
    headers = kwargs["headers"]
    assert headers["Authorization"] == "Bearer captured-token"
    assert headers["X-BRAND"] == "binge"
    assert headers["x-dazn-device"] == "captured-device"
    assert kwargs["json"] == {"DeviceId": "captured-device"}


def test_import_keeps_the_captured_token_when_the_output_is_not_writable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Renewal rotates the captured token server-side; it must not run unless the
    # renewed one can be stored.
    session = FakeSession()
    session.add(FakeResponse(200, {"AuthToken": {"Token": "renewed-token"}}))
    real_open = os.open

    def unwritable_temporary(path: object, *args: object, **kwargs: object) -> int:
        if isinstance(path, str) and path.startswith(".session-") and path.endswith(".tmp"):
            raise PermissionError(13, "Permission denied")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", unwritable_temporary)

    with pytest.raises(PermissionError):
        run_import(
            tmp_path,
            session,
            "--output",
            str(tmp_path / "session.json"),
            answers={"Bearer": "captured-token", "device": "captured-device"},
        )

    assert session.calls == []


def test_import_keeps_a_short_lock_wait_for_the_manual_command(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # The import is run by hand and shows nothing while it waits, so it must not
    # inherit the 31 minute wait that unattended jobs use.
    waits: list[float] = []

    class RecordingLock:
        def acquire(self, timeout: float) -> bool:
            waits.append(timeout)
            return False

    monkeypatch.setattr(bootstrap, "_session_file_lock", lambda target: RecordingLock())

    with pytest.raises(SystemExit, match="Another run is using"):
        run_import(
            tmp_path,
            FakeSession(),
            "--output",
            str(tmp_path / "session.json"),
            answers={"Bearer": "captured-token", "device": "captured-device"},
        )

    assert waits == [60.0]


def test_import_waits_for_the_adapter_session_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # A running adapter may be rotating the same session file; a forced import
    # must not renew or replace it underneath that run.
    monkeypatch.setattr(bootstrap, "IMPORT_LOCK_WAIT_SECONDS", 0.1)
    session = FakeSession()
    session.add(FakeResponse(200, {"AuthToken": {"Token": "renewed-token"}}))
    target = tmp_path / "session.json"
    target.write_text('{"token": "existing"}', encoding="utf-8")
    descriptor = os.open(f"{target}.session-lock", os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        with pytest.raises(SystemExit, match="Another run is using"):
            run_import(
                tmp_path,
                session,
                "--output",
                str(target),
                "--force",
                answers={"Bearer": "captured-token", "device": "captured-device"},
            )
    finally:
        os.close(descriptor)

    assert session.calls == []
    assert json.loads(target.read_text(encoding="utf-8")) == {"token": "existing"}


def test_write_session_file_never_clobbers_without_force(tmp_path: Path) -> None:
    target = tmp_path / "session.json"
    target.write_text('{"token": "existing"}', encoding="utf-8")

    with pytest.raises(SystemExit):
        bootstrap._write_session_file(target, renew=lambda: "new-token", device_id="device", force=False)

    assert json.loads(target.read_text(encoding="utf-8")) == {"token": "existing"}


def test_write_session_file_refuses_to_clobber_a_late_destination(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "session.json"
    real_link = os.link

    def racing_link(src: str, dst: str, **kwargs: object) -> None:
        # Another writer lands the destination between the existence check and
        # the install; its contents must survive and the import must abort.
        target.write_text('{"token": "racer"}', encoding="utf-8")
        return real_link(src, dst, **kwargs)

    monkeypatch.setattr(os, "link", racing_link)

    with pytest.raises(SystemExit):
        bootstrap._write_session_file(target, renew=lambda: "new-token", device_id="device", force=False)

    assert json.loads(target.read_text(encoding="utf-8")) == {"token": "racer"}


def test_write_session_file_installs_without_hardlink_support(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "session.json"

    def no_hardlinks(src: str, dst: str, **kwargs: object) -> None:
        raise OSError(18, "Invalid cross-device link")

    monkeypatch.setattr(os, "link", no_hardlinks)

    bootstrap._write_session_file(target, renew=lambda: "new-token", device_id="device", force=False)

    assert json.loads(target.read_text(encoding="utf-8"))["token"] == "new-token"
    assert stat.S_IMODE(target.stat().st_mode) == 0o600


def test_write_session_file_fallback_still_refuses_to_clobber(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "session.json"
    target.write_text('{"token": "existing"}', encoding="utf-8")

    def no_hardlinks(src: str, dst: str, **kwargs: object) -> None:
        raise OSError(18, "Invalid cross-device link")

    monkeypatch.setattr(os, "link", no_hardlinks)

    with pytest.raises(SystemExit):
        bootstrap._write_session_file(target, renew=lambda: "new-token", device_id="device", force=False)

    assert json.loads(target.read_text(encoding="utf-8")) == {"token": "existing"}


def test_write_session_file_ignores_a_parent_swapped_mid_write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    decoy = tmp_path / "decoy"
    decoy.mkdir()
    moved = tmp_path / "moved"
    target = out_dir / "session.json"
    real_link = os.link

    def swapping_link(src: str, dst: str, **kwargs: object) -> None:
        # The parent is swapped for a symlink after it was validated and
        # opened; the descriptor-anchored install must not follow it.
        if out_dir.is_dir() and not out_dir.is_symlink():
            out_dir.rename(moved)
            out_dir.symlink_to(decoy)
        return real_link(src, dst, **kwargs)

    monkeypatch.setattr(os, "link", swapping_link)

    bootstrap._write_session_file(target, renew=lambda: "new-token", device_id="device", force=False)

    # The token lands in the originally validated directory (now renamed),
    # never through the swapped symlink.
    assert not (decoy / "session.json").exists()
    assert json.loads((moved / "session.json").read_text(encoding="utf-8"))["token"] == "new-token"


def test_write_session_file_fallback_keeps_a_concurrently_replaced_destination(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "session.json"
    real_open = os.open
    final_fds: set[int] = set()

    def no_hardlinks(src: str, dst: str, **kwargs: object) -> None:
        raise OSError(18, "Invalid cross-device link")

    def tracking_open(path: object, flags: int, mode: int = 0o777, *, dir_fd: int | None = None) -> int:
        descriptor = real_open(path, flags, mode, **({"dir_fd": dir_fd} if dir_fd is not None else {}))
        if str(path) == target.name:
            final_fds.add(descriptor)
        return descriptor

    real_write = os.write

    def failing_write(descriptor: int, data: object) -> int:
        if descriptor in final_fds:
            # A concurrent --force import replaces the destination while our
            # fallback write is failing; its file must survive the cleanup.
            target.unlink()
            target.write_text('{"token": "other"}', encoding="utf-8")
            raise OSError(28, "No space left on device")
        return real_write(descriptor, data)

    monkeypatch.setattr(os, "link", no_hardlinks)
    monkeypatch.setattr(os, "open", tracking_open)
    monkeypatch.setattr(os, "write", failing_write)

    with pytest.raises(OSError):
        bootstrap._write_session_file(target, renew=lambda: "new-token", device_id="device", force=False)

    assert json.loads(target.read_text(encoding="utf-8")) == {"token": "other"}


def test_write_session_file_keeps_private_mode_under_a_restrictive_umask(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_hardlinks(src: str, dst: str, **kwargs: object) -> None:
        raise OSError(18, "Invalid cross-device link")

    monkeypatch.setattr(os, "link", no_hardlinks)
    previous_umask = os.umask(0o777)
    try:
        fallback_target = tmp_path / "fallback.json"
        bootstrap._write_session_file(fallback_target, renew=lambda: "new-token", device_id="device", force=False)
        linked_target = tmp_path / "linked.json"
        monkeypatch.undo()
        bootstrap._write_session_file(linked_target, renew=lambda: "new-token", device_id="device", force=False)
    finally:
        os.umask(previous_umask)

    assert stat.S_IMODE(fallback_target.stat().st_mode) == 0o600
    assert stat.S_IMODE(linked_target.stat().st_mode) == 0o600


def test_write_session_file_supports_a_near_limit_basename(tmp_path: Path) -> None:
    target = tmp_path / ("s" * 250)

    bootstrap._write_session_file(target, renew=lambda: "new-token", device_id="device", force=False)

    assert json.loads(target.read_text(encoding="utf-8"))["token"] == "new-token"
    assert not list(tmp_path.glob(".session-*.tmp"))


def test_write_session_file_replaces_with_force(tmp_path: Path) -> None:
    target = tmp_path / "session.json"
    target.write_text('{"token": "existing"}', encoding="utf-8")

    bootstrap._write_session_file(target, renew=lambda: "new-token", device_id="device", force=True)

    assert json.loads(target.read_text(encoding="utf-8"))["token"] == "new-token"
    assert stat.S_IMODE(target.stat().st_mode) == 0o600


def test_import_aborts_when_hidden_input_is_unavailable(tmp_path: Path) -> None:
    session = FakeSession()
    target = tmp_path / "session.json"

    def echoing_prompt(message: str) -> str:
        warnings.warn("input may be echoed", getpass.GetPassWarning, stacklevel=2)
        return "visible-token"

    with pytest.raises(SystemExit):
        bootstrap.main(["--output", str(target)], session=session, prompt=echoing_prompt)

    assert not target.exists()
    assert not session.calls


def test_import_revalidates_the_target_after_prompts(tmp_path: Path) -> None:
    session = FakeSession()
    session.add(FakeResponse(200, {"AuthToken": {"Token": "renewed-token"}}))
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    # A unique name keeps the assertion independent of any pre-existing file.
    target = out_dir / f"session-{uuid.uuid4().hex}.json"

    def swapping_prompt(message: str) -> str:
        # An attacker swaps the validated output directory for a symlink into
        # the repository while the user is typing at the hidden prompts.
        if out_dir.is_dir() and not out_dir.is_symlink():
            out_dir.rmdir()
            out_dir.symlink_to(REPOSITORY_ROOT)
        return "captured-value"

    with pytest.raises(SystemExit):
        bootstrap.main(["--output", str(target)], session=session, prompt=swapping_prompt)

    assert not (REPOSITORY_ROOT / target.name).exists()
    assert not session.calls


def test_import_strips_a_pasted_bearer_prefix(tmp_path: Path) -> None:
    session = FakeSession()
    session.add(FakeResponse(200, {"AuthToken": {"Token": "renewed-token"}}))

    run_import(
        tmp_path,
        session,
        "--output",
        str(tmp_path / "session.json"),
        answers={"Bearer": "Bearer captured-token", "device": "captured-device"},
    )

    headers = session.calls[0][2]["headers"]
    assert headers["Authorization"] == "Bearer captured-token"


def test_import_rejects_a_denied_token_without_writing(tmp_path: Path) -> None:
    session = FakeSession()
    session.add(FakeResponse(401, {}))
    target = tmp_path / "session.json"

    with pytest.raises(SystemExit):
        run_import(
            tmp_path,
            session,
            "--output",
            str(target),
            answers={"Bearer": "stale-token", "device": "captured-device"},
        )

    assert not target.exists()


def test_import_refuses_to_overwrite_without_force(tmp_path: Path) -> None:
    session = FakeSession()
    session.add(FakeResponse(200, {"AuthToken": {"Token": "renewed-token"}}))
    target = tmp_path / "session.json"
    target.write_text('{"token": "existing"}', encoding="utf-8")

    with pytest.raises(SystemExit):
        run_import(
            tmp_path,
            session,
            "--output",
            str(target),
            answers={"Bearer": "captured-token", "device": "captured-device"},
        )

    assert json.loads(target.read_text(encoding="utf-8")) == {"token": "existing"}


def test_import_overwrites_with_force_and_keeps_private_mode(tmp_path: Path) -> None:
    session = FakeSession()
    session.add(FakeResponse(200, {"AuthToken": {"Token": "renewed-token"}}))
    target = tmp_path / "session.json"
    target.write_text('{"token": "existing"}', encoding="utf-8")
    os.chmod(target, 0o644)

    result = run_import(
        tmp_path,
        session,
        "--output",
        str(target),
        "--force",
        answers={"Bearer": "captured-token", "device": "captured-device"},
    )

    assert result == 0
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert json.loads(target.read_text(encoding="utf-8"))["token"] == "renewed-token"


def test_import_refuses_a_path_inside_the_repository(tmp_path: Path) -> None:
    session = FakeSession()
    inside = REPOSITORY_ROOT / "binge-session.json"

    with pytest.raises(SystemExit):
        run_import(
            tmp_path,
            session,
            "--output",
            str(inside),
            answers={"Bearer": "captured-token", "device": "captured-device"},
        )

    assert not inside.exists()
    assert not session.calls


def test_import_refuses_an_unwritable_existing_symlink(tmp_path: Path) -> None:
    session = FakeSession()
    session.add(FakeResponse(200, {"AuthToken": {"Token": "renewed-token"}}))
    target = tmp_path / "session.json"
    target.symlink_to(tmp_path / "elsewhere.json")

    with pytest.raises(SystemExit):
        run_import(
            tmp_path,
            session,
            "--output",
            str(target),
            "--force",
            answers={"Bearer": "captured-token", "device": "captured-device"},
        )


@pytest.mark.parametrize("force", [True, False])
def test_write_session_file_syncs_the_token_before_installing_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, force: bool
) -> None:
    target = tmp_path / "session.json"
    events: list[str] = []
    real_fsync, real_replace, real_link = os.fsync, os.replace, os.link

    def spy(name: str, real):
        def call(*args: object, **kwargs: object):
            events.append(name)
            return real(*args, **kwargs)

        return call

    monkeypatch.setattr(bootstrap.os, "fsync", spy("fsync", real_fsync))
    monkeypatch.setattr(bootstrap.os, "replace", spy("install", real_replace))
    monkeypatch.setattr(bootstrap.os, "link", spy("install", real_link))

    bootstrap._write_session_file(target, renew=lambda: "new-token", device_id="device", force=force)

    assert events[:2] == ["fsync", "install"]
    assert json.loads(target.read_text())["token"] == "new-token"
