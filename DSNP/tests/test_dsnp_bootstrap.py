"""Tests for the DSNP pairing bootstrap entry point."""

from __future__ import annotations

import json
import logging
import stat
import sys
import threading
from pathlib import Path

import pytest

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
if str(REPOSITORY_ROOT) not in sys.path:
    sys.path.insert(0, str(REPOSITORY_ROOT))

from DSNP import bootstrap  # noqa: E402
from session_files import SessionFileBusyError, SessionStore  # noqa: E402
from unshackle.core.service import TimeoutSession  # noqa: E402


def test_bootstrap_pairs_to_a_temporary_path_then_replaces_the_output(tmp_path: Path) -> None:
    target = tmp_path / "dsnp-session.json"
    seen: list[dict] = []

    def runner(config: dict) -> None:
        seen.append(config)
        session_file = Path(config["session_file"])
        session_file.write_text(json.dumps({"refresh_token": "account-refresh"}), encoding="utf-8")

    result = bootstrap.main(["--output", str(target)], runner=runner)

    assert result == 0
    # Pairing runs against an isolated sibling; the destination is replaced only
    # after the session is fully stored.
    (temporary,) = [Path(config["session_file"]) for config in seen]
    assert temporary.parent == target.parent
    assert temporary.name != target.name
    assert not temporary.exists()
    assert json.loads(target.read_text(encoding="utf-8")) == {"refresh_token": "account-refresh"}
    assert stat.S_IMODE((tmp_path / "dsnp-session.json.lock").stat().st_mode) == 0o600


def test_bootstrap_creates_a_missing_output_directory(tmp_path: Path) -> None:
    # First runs target paths such as ~/.config/unshackle/dsnp-session.json
    # whose parents do not exist yet.
    target = tmp_path / "nested" / "config" / "dsnp-session.json"

    def runner(config: dict) -> None:
        # The adapter creates the directory when it stores the session.
        SessionStore.for_path(Path(config["session_file"]), provider="DSNP").write(
            {"refresh_token": "account-refresh"}, strict=True
        )

    result = bootstrap.main(["--output", str(target)], runner=runner)

    assert result == 0
    assert json.loads(target.read_text(encoding="utf-8")) == {"refresh_token": "account-refresh"}
    assert stat.S_IMODE((target.parent / "dsnp-session.json.lock").stat().st_mode) == 0o600


def test_bootstrap_refuses_a_path_inside_the_repository(tmp_path: Path) -> None:
    called = False

    def runner(config: dict) -> None:
        nonlocal called
        called = True

    with pytest.raises(SystemExit):
        bootstrap.main(["--output", str(REPOSITORY_ROOT / "dsnp-session.json")], runner=runner)

    assert not called
    assert not (REPOSITORY_ROOT / "dsnp-session.json").exists()


def test_bootstrap_refuses_to_overwrite_without_force(tmp_path: Path) -> None:
    target = tmp_path / "dsnp-session.json"
    target.write_text('{"refresh_token": "existing"}', encoding="utf-8")

    with pytest.raises(SystemExit):
        bootstrap.main(["--output", str(target)], runner=lambda config: None)

    assert json.loads(target.read_text(encoding="utf-8")) == {"refresh_token": "existing"}


def test_bootstrap_allows_overwrite_with_force(tmp_path: Path) -> None:
    target = tmp_path / "dsnp-session.json"
    target.write_text('{"refresh_token": "existing"}', encoding="utf-8")
    target.chmod(0o600)

    def runner(config: dict) -> None:
        Path(config["session_file"]).write_text('{"refresh_token": "new"}', encoding="utf-8")

    assert bootstrap.main(["--output", str(target), "--force"], runner=runner) == 0
    assert json.loads(target.read_text(encoding="utf-8")) == {"refresh_token": "new"}


def test_bootstrap_force_refuses_an_unsafe_existing_file(tmp_path: Path) -> None:
    target = tmp_path / "dsnp-session.json"
    target.write_text('{"refresh_token": "existing"}', encoding="utf-8")
    target.chmod(0o644)
    called = False

    def runner(config: dict) -> None:
        nonlocal called
        called = True
        Path(config["session_file"]).write_text('{"refresh_token": "new"}', encoding="utf-8")

    with pytest.raises(SystemExit, match="regular owner-only file"):
        bootstrap.main(["--output", str(target), "--force"], runner=runner)
    assert not called
    assert json.loads(target.read_text(encoding="utf-8")) == {"refresh_token": "existing"}


def test_bootstrap_accepts_a_relative_output_path_outside_the_repository(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)

    def runner(config: dict) -> None:
        Path(config["session_file"]).write_text('{"refresh_token": "account-refresh"}', encoding="utf-8")

    assert bootstrap.main(["--output", "dsnp-session.json"], runner=runner) == 0
    assert json.loads((tmp_path / "dsnp-session.json").read_text(encoding="utf-8")) == {
        "refresh_token": "account-refresh"
    }


def test_bootstrap_force_keeps_the_existing_session_until_replacement(tmp_path: Path) -> None:
    # A forced bootstrap must pair against an isolated path: the old session stays
    # usable until the new one is fully stored, and the adapter never sees it
    # (it would refresh the old account instead of pairing a new one).
    target = tmp_path / "dsnp-session.json"
    target.write_text('{"refresh_token": "existing"}', encoding="utf-8")
    target.chmod(0o600)
    observed: list[tuple[bool, str]] = []

    def runner(config: dict) -> None:
        session_file = Path(config["session_file"])
        observed.append((session_file.exists(), target.read_text(encoding="utf-8")))
        session_file.write_text('{"refresh_token": "new"}', encoding="utf-8")

    assert bootstrap.main(["--output", str(target), "--force"], runner=runner) == 0
    assert observed == [(False, '{"refresh_token": "existing"}')]
    assert json.loads(target.read_text(encoding="utf-8")) == {"refresh_token": "new"}


def test_bootstrap_force_keeps_the_existing_session_when_pairing_fails(tmp_path: Path) -> None:
    target = tmp_path / "dsnp-session.json"
    target.write_text('{"refresh_token": "existing"}', encoding="utf-8")
    target.chmod(0o600)

    def runner(config: dict) -> None:
        Path(config["session_file"]).write_text('{"refresh_token": "partial"}', encoding="utf-8")
        raise RuntimeError("pairing aborted")

    with pytest.raises(RuntimeError, match="pairing aborted"):
        bootstrap.main(["--output", str(target), "--force"], runner=runner)

    assert target.read_text(encoding="utf-8") == '{"refresh_token": "existing"}'
    assert [path.name for path in tmp_path.iterdir()] == ["dsnp-session.json"]


def test_bootstrap_force_keeps_the_existing_session_when_pairing_stores_nothing(tmp_path: Path) -> None:
    target = tmp_path / "dsnp-session.json"
    target.write_text('{"refresh_token": "existing"}', encoding="utf-8")
    target.chmod(0o600)

    with pytest.raises(SystemExit):
        bootstrap.main(["--output", str(target), "--force"], runner=lambda config: None)

    assert target.read_text(encoding="utf-8") == '{"refresh_token": "existing"}'


def test_run_pairing_wires_the_attributes_wait_for_approval_needs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """run_pairing bypasses Service.__init__ with object.__new__; the instance
    must still carry the attributes the pairing path touches. Regression: the
    real device-pairing run crashed in wait_for_approval on self.log (and
    self._input_bridge was next)."""
    from DSNP import DSNP as DSNPService

    seen: dict[str, object] = {}

    def fake_authenticate(self) -> None:
        seen["log_name"] = self.log.name
        seen["approval"] = self.wait_for_approval("approve", lambda: "paired", timeout=5, interval=0)

    monkeypatch.setattr(DSNPService, "authenticate", fake_authenticate)

    from unshackle.core.console import set_approval_handler

    approvals = []
    set_approval_handler(approvals.append)
    try:
        bootstrap.run_pairing({"session_file": str(tmp_path / "dsnp-session.json")})
    finally:
        set_approval_handler(None)

    assert seen == {"log_name": "DSNP", "approval": "paired"}
    assert len(approvals) == 2
    assert approvals[0] is not None
    assert approvals[0].message == "approve"
    assert approvals[1] is None


def test_bootstrap_makes_the_pairing_log_visible(tmp_path: Path) -> None:
    """Pairing progress is logged at INFO; with the root logger at its WARNING
    default the run would look silent while it waits for approval."""
    root = logging.getLogger()
    saved_handlers, saved_level = root.handlers[:], root.level
    root.handlers.clear()
    try:
        target = tmp_path / "dsnp-session.json"

        def runner(config: dict) -> None:
            Path(config["session_file"]).write_text(json.dumps({"refresh_token": "account-refresh"}))

        assert bootstrap.main(["--output", str(target)], runner=runner) == 0

        assert root.handlers, "bootstrap must install a log handler"
        assert logging.getLogger("DSNP").getEffectiveLevel() == logging.INFO
    finally:
        root.handlers[:] = saved_handlers
        root.level = saved_level


def test_bootstrap_refuses_an_invalid_stored_session(tmp_path: Path) -> None:
    target = tmp_path / "dsnp-session.json"
    target.write_text('{"refresh_token": "existing"}', encoding="utf-8")

    def runner(config: dict) -> None:
        Path(config["session_file"]).write_text('{"not_a_session": true}', encoding="utf-8")

    with pytest.raises(SystemExit):
        bootstrap.main(["--output", str(target), "--force"], runner=runner)

    assert target.read_text(encoding="utf-8") == '{"refresh_token": "existing"}'


def test_bootstrap_does_not_hold_the_target_lock_while_pairing(tmp_path: Path) -> None:
    target = tmp_path / "dsnp-session.json"
    other_run_got_the_lock: list[bool] = []

    def other_run() -> None:
        store = SessionStore.for_path(target, provider="DSNP")
        try:
            with store.lock(timeout=0):
                other_run_got_the_lock.append(True)
        except SessionFileBusyError:
            other_run_got_the_lock.append(False)

    def runner(config: dict) -> None:
        # The lock is re-entrant per thread, so probe it from another thread.
        probe = threading.Thread(target=other_run)
        probe.start()
        probe.join()
        Path(config["session_file"]).write_text(json.dumps({"refresh_token": "account-refresh"}), encoding="utf-8")

    assert bootstrap.main(["--output", str(target)], runner=runner) == 0

    assert other_run_got_the_lock == [True]


def test_bootstrap_refuses_to_publish_while_another_run_holds_the_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(bootstrap, "PUBLISH_LOCK_WAIT_SECONDS", 0.2)
    target = tmp_path / "dsnp-session.json"
    called = False
    started = threading.Event()
    release = threading.Event()
    store = SessionStore.for_path(target, provider="DSNP")

    def hold_lock() -> None:
        with store.lock():
            started.set()
            release.wait()

    holder = threading.Thread(target=hold_lock)
    holder.start()
    assert started.wait(5)

    def runner(config: dict) -> None:
        nonlocal called
        called = True
        Path(config["session_file"]).write_text(json.dumps({"refresh_token": "account-refresh"}), encoding="utf-8")

    try:
        with pytest.raises(SystemExit, match="Another bootstrap"):
            bootstrap.main(["--output", str(target), "--force"], runner=runner)
    finally:
        release.set()
        holder.join()

    assert called
    assert not target.exists()


def test_bootstrap_does_not_replace_a_session_another_run_created_while_pairing(tmp_path: Path) -> None:
    target = tmp_path / "dsnp-session.json"

    def runner(config: dict) -> None:
        target.write_text('{"refresh_token": "other-run"}', encoding="utf-8")
        Path(config["session_file"]).write_text('{"refresh_token": "paired"}', encoding="utf-8")

    with pytest.raises(SystemExit, match="already exists"):
        bootstrap.main(["--output", str(target)], runner=runner)

    assert json.loads(target.read_text(encoding="utf-8")) == {"refresh_token": "other-run"}


def test_bootstrap_leaves_no_temporary_lock_file(tmp_path: Path) -> None:
    target = tmp_path / "dsnp-session.json"

    def runner(config: dict) -> None:
        session_file = Path(config["session_file"])
        with SessionStore.for_path(session_file, provider="DSNP").lock(timeout=0):
            session_file.write_text(json.dumps({"refresh_token": "account-refresh"}), encoding="utf-8")

    assert bootstrap.main(["--output", str(target)], runner=runner) == 0

    assert [path.name for path in tmp_path.iterdir() if path.name.endswith(".tmp.lock")] == []


def test_bootstrap_removes_the_temporary_lock_file_when_pairing_fails(tmp_path: Path) -> None:
    target = tmp_path / "dsnp-session.json"

    def runner(config: dict) -> None:
        with SessionStore.for_path(Path(config["session_file"]), provider="DSNP").lock(timeout=0):
            raise RuntimeError("pairing failed")

    with pytest.raises(RuntimeError):
        bootstrap.main(["--output", str(target)], runner=runner)

    assert [path.name for path in tmp_path.iterdir() if path.name.endswith(".tmp.lock")] == []


def test_run_pairing_uses_the_service_session_with_its_timeout(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from DSNP import DSNP as DSNPService

    seen: list[object] = []
    monkeypatch.setattr(DSNPService, "authenticate", lambda self: seen.append(self.session))

    bootstrap.run_pairing({"session_file": str(tmp_path / "dsnp-session.json")})

    (session,) = seen
    assert isinstance(session, TimeoutSession)


def test_bootstrap_stores_the_output_with_private_permissions(tmp_path: Path) -> None:
    target = tmp_path / "dsnp-session.json"

    def runner(config: dict) -> None:
        session_file = Path(config["session_file"])
        session_file.write_text('{"refresh_token": "account-refresh"}', encoding="utf-8")
        session_file.chmod(0o644)

    assert bootstrap.main(["--output", str(target)], runner=runner) == 0
    assert stat.S_IMODE(target.stat().st_mode) == 0o600


def test_bootstrap_fails_when_pairing_stores_no_session(tmp_path: Path) -> None:
    target = tmp_path / "dsnp-session.json"
    called = False

    def runner(config: dict) -> None:
        nonlocal called
        called = True

    with pytest.raises(SystemExit):
        bootstrap.main(["--output", str(target)], runner=runner)

    # The SystemExit must come from the post-pairing check, not before the runner.
    assert called


def test_bootstrap_refuses_a_symlink(tmp_path: Path) -> None:
    target = tmp_path / "dsnp-session.json"
    target.symlink_to(tmp_path / "elsewhere.json")

    with pytest.raises(SystemExit):
        bootstrap.main(["--output", str(target), "--force"], runner=lambda config: None)
