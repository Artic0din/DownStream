"""Tests for the DSNP pairing bootstrap entry point."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
if str(REPOSITORY_ROOT) not in sys.path:
    sys.path.insert(0, str(REPOSITORY_ROOT))

from DSNP import bootstrap  # noqa: E402


def test_bootstrap_runs_pairing_with_the_output_as_session_file(tmp_path: Path) -> None:
    target = tmp_path / "dsnp-session.json"
    seen: list[dict] = []

    def runner(config: dict) -> None:
        seen.append(config)
        session_file = Path(config["session_file"])
        session_file.write_text(json.dumps({"refresh_token": "account-refresh"}), encoding="utf-8")

    result = bootstrap.main(["--output", str(target)], runner=runner)

    assert result == 0
    assert seen == [{"session_file": str(target)}]
    assert json.loads(target.read_text(encoding="utf-8")) == {"refresh_token": "account-refresh"}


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


def test_bootstrap_force_unlinks_the_existing_session_before_pairing(tmp_path: Path) -> None:
    # A forced bootstrap must start a fresh pairing; if the old session file is
    # still present the adapter refreshes that account instead of pairing a new one.
    target = tmp_path / "dsnp-session.json"
    target.write_text('{"refresh_token": "existing"}', encoding="utf-8")
    existed_at_pairing: list[bool] = []

    def runner(config: dict) -> None:
        session_file = Path(config["session_file"])
        existed_at_pairing.append(session_file.exists())
        session_file.write_text('{"refresh_token": "new"}', encoding="utf-8")

    assert bootstrap.main(["--output", str(target), "--force"], runner=runner) == 0
    assert existed_at_pairing == [False]
    assert json.loads(target.read_text(encoding="utf-8")) == {"refresh_token": "new"}


def test_bootstrap_fails_when_pairing_stores_no_session(tmp_path: Path) -> None:
    target = tmp_path / "dsnp-session.json"

    with pytest.raises(SystemExit):
        bootstrap.main(["--output", str(target)], runner=lambda config: None)


def test_bootstrap_refuses_a_symlink(tmp_path: Path) -> None:
    target = tmp_path / "dsnp-session.json"
    target.symlink_to(tmp_path / "elsewhere.json")

    with pytest.raises(SystemExit):
        bootstrap.main(["--output", str(target), "--force"], runner=lambda config: None)
