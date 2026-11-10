"""Tests for the DSNP pairing bootstrap entry point."""

from __future__ import annotations

import json
import stat
import sys
from pathlib import Path

import pytest

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
if str(REPOSITORY_ROOT) not in sys.path:
    sys.path.insert(0, str(REPOSITORY_ROOT))

from DSNP import bootstrap  # noqa: E402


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
    assert not (tmp_path / "dsnp-session.json.lock").exists()


def test_bootstrap_creates_a_missing_output_directory(tmp_path: Path) -> None:
    # First runs target paths such as ~/.config/unshackle/dsnp-session.json
    # whose parents do not exist yet.
    target = tmp_path / "nested" / "config" / "dsnp-session.json"

    def runner(config: dict) -> None:
        Path(config["session_file"]).write_text(json.dumps({"refresh_token": "account-refresh"}), encoding="utf-8")

    result = bootstrap.main(["--output", str(target)], runner=runner)

    assert result == 0
    assert json.loads(target.read_text(encoding="utf-8")) == {"refresh_token": "account-refresh"}
    assert not (target.parent / "dsnp-session.json.lock").exists()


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

    def runner(config: dict) -> None:
        Path(config["session_file"]).write_text('{"refresh_token": "new"}', encoding="utf-8")

    assert bootstrap.main(["--output", str(target), "--force"], runner=runner) == 0
    assert json.loads(target.read_text(encoding="utf-8")) == {"refresh_token": "new"}


def test_bootstrap_force_keeps_the_existing_session_until_replacement(tmp_path: Path) -> None:
    # A forced bootstrap must pair against an isolated path: the old session stays
    # usable until the new one is fully stored, and the adapter never sees it
    # (it would refresh the old account instead of pairing a new one).
    target = tmp_path / "dsnp-session.json"
    target.write_text('{"refresh_token": "existing"}', encoding="utf-8")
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

    with pytest.raises(SystemExit):
        bootstrap.main(["--output", str(target), "--force"], runner=lambda config: None)

    assert target.read_text(encoding="utf-8") == '{"refresh_token": "existing"}'


def test_bootstrap_refuses_an_invalid_stored_session(tmp_path: Path) -> None:
    target = tmp_path / "dsnp-session.json"
    target.write_text('{"refresh_token": "existing"}', encoding="utf-8")

    def runner(config: dict) -> None:
        Path(config["session_file"]).write_text('{"not_a_session": true}', encoding="utf-8")

    with pytest.raises(SystemExit):
        bootstrap.main(["--output", str(target), "--force"], runner=runner)

    assert target.read_text(encoding="utf-8") == '{"refresh_token": "existing"}'


def test_bootstrap_refuses_to_run_while_another_bootstrap_holds_the_lock(tmp_path: Path) -> None:
    target = tmp_path / "dsnp-session.json"
    (tmp_path / "dsnp-session.json.lock").write_text("", encoding="utf-8")
    called = False

    def runner(config: dict) -> None:
        nonlocal called
        called = True

    with pytest.raises(SystemExit, match="Another bootstrap"):
        bootstrap.main(["--output", str(target), "--force"], runner=runner)

    assert not called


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
