from __future__ import annotations

import logging
import os
import stat
import sys
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner

from downstream.downloader.commands import cfg as cfg_module


@pytest.fixture
def config_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "downstream.yaml"
    monkeypatch.setattr(cfg_module, "get_config_path", lambda: path)
    return path


def test_a_duplicate_key_logs_its_lines_once_and_names_no_key_or_value(
    config_file: Path, caplog: pytest.LogCaptureFixture
) -> None:
    config_file.write_text(
        "theme: rainbow\ncredentials:\n  EXAMPLE: first-secret\n  OTHER: other\n  EXAMPLE: second-secret\n"
        "serve:\n  users:\n    key-secret: {tier: a}\n    key-secret: {tier: b}\n",
        encoding="utf-8",
    )
    with caplog.at_level(logging.WARNING, logger="config"):
        result = CliRunner().invoke(cfg_module.cfg, ["theme"])
        CliRunner().invoke(cfg_module.cfg, ["theme"])
    assert isinstance(result.exception, SystemExit), result.exception
    assert result.exit_code == 1
    assert caplog.messages == [
        f"{config_file}: duplicate key on lines 3 and 5, lines 8 and 9. DownStream uses the later one."
    ]
    assert "Error" not in result.output and "lines" not in result.output
    for output in (result.output, caplog.text):
        assert "secret" not in output and "EXAMPLE" not in output


def test_a_duplicate_key_blocks_a_write(config_file: Path) -> None:
    original = "theme: rainbow\ncredentials:\n  EXAMPLE: a\n  EXAMPLE: b\n"
    config_file.write_text(original, encoding="utf-8")
    result = CliRunner().invoke(cfg_module.cfg, ["theme", "plain"])
    assert result.exit_code == 1
    assert config_file.read_text(encoding="utf-8") == original


def test_lowercase_true_and_false_are_written_as_booleans_and_no_stays_a_language(config_file: Path) -> None:
    config_file.write_text("theme: rainbow\n", encoding="utf-8")
    for key, value in (("wide_output", "false"), ("debug_requests", "TRUE"), ("lang", "no")):
        assert CliRunner().invoke(cfg_module.cfg, [key, value]).exit_code == 0
    text = config_file.read_text(encoding="utf-8")
    assert "wide_output: false\n" in text and "debug_requests: true\n" in text and "lang: no\n" in text


def test_nested_write_preserves_sibling_keys_and_logs_full_key(
    config_file: Path, caplog: pytest.LogCaptureFixture
) -> None:
    config_file.write_text(
        "directories:\n  downloads: /media/downloads\n  temp: /media/temp\n",
        encoding="utf-8",
    )
    with caplog.at_level(logging.INFO, logger="cfg"):
        result = CliRunner().invoke(cfg_module.cfg, ["directories.sub.leaf", "value"])

    assert result.exit_code == 0, result.output
    parsed = yaml.safe_load(config_file.read_text(encoding="utf-8"))
    assert parsed == {
        "directories": {
            "downloads": "/media/downloads",
            "temp": "/media/temp",
            "sub": {"leaf": "value"},
        }
    }
    assert "Set directories.sub.leaf to 'value'" in caplog.messages


def test_nested_write_handles_mapping_method_name_segment(config_file: Path) -> None:
    config_file.write_text("theme: rainbow\n", encoding="utf-8")
    result = CliRunner().invoke(cfg_module.cfg, ["custom.items.flag", "true"])

    assert result.exit_code == 0, result.output
    parsed = yaml.safe_load(config_file.read_text(encoding="utf-8"))
    assert parsed["custom"] == {"items": {"flag": True}}
    assert parsed["theme"] == "rainbow"


def test_unset_missing_nested_key_preserves_config_and_reports_full_key(config_file: Path) -> None:
    original = "directories:\n  downloads: /media/downloads\n"
    config_file.write_text(original, encoding="utf-8")

    result = CliRunner().invoke(cfg_module.cfg, ["directories.missing.leaf", "--unset"])

    assert result.exit_code != 0
    assert "Key 'directories.missing.leaf' does not exist in the config." in result.output
    assert config_file.read_text(encoding="utf-8") == original


def test_nested_write_under_scalar_parent_fails_cleanly(config_file: Path) -> None:
    original = "theme: rainbow\n"
    config_file.write_text(original, encoding="utf-8")

    result = CliRunner().invoke(cfg_module.cfg, ["theme.sub", "value"])

    assert result.exit_code != 0
    assert isinstance(result.exception, SystemExit)
    assert "not a mapping" in result.output
    assert config_file.read_text(encoding="utf-8") == original


def test_cfg_write_succeeds_without_fchmod_and_restricts_existing_and_new_file_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "downstream.yaml"
    monkeypatch.setattr(cfg_module, "get_config_path", lambda: None)
    monkeypatch.setattr(cfg_module, "get_writable_config_path", lambda: path)
    monkeypatch.delattr(os, "fchmod", raising=False)

    result = CliRunner().invoke(cfg_module.cfg, ["theme", "plain"])

    assert result.exit_code == 0, result.output
    assert yaml.safe_load(path.read_text(encoding="utf-8")) == {"theme": "plain"}
    if sys.platform != "win32":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600

        path.chmod(0o644)
        monkeypatch.setattr(cfg_module, "get_config_path", lambda: path)
        result2 = CliRunner().invoke(cfg_module.cfg, ["theme", "rainbow"])
        assert result2.exit_code == 0, result2.output
        assert stat.S_IMODE(path.stat().st_mode) == 0o600

        # Editing an existing 0o600 file inside a shared directory must not widen permissions.
        monkeypatch.setattr(cfg_module, "shared_or_private", lambda _folder: 0o660)
        result3 = CliRunner().invoke(cfg_module.cfg, ["theme", "plain"])
        assert result3.exit_code == 0, result3.output
        assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_cfg_write_uses_windows_owner_only_opener_on_win32(config_file: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config_file.write_text("theme: rainbow\n", encoding="utf-8")
    seen: list[object] = []

    def fake_write_atomic(path: Path, content: str, *, mode: int | None = None, opener: object = None) -> None:
        seen.append(opener)
        path.write_text(content, encoding="utf-8")

    monkeypatch.setattr(cfg_module.sys, "platform", "win32")
    monkeypatch.setattr(cfg_module, "write_atomic", fake_write_atomic)

    result = CliRunner().invoke(cfg_module.cfg, ["theme", "plain"])

    assert result.exit_code == 0, result.output
    assert seen == [cfg_module.windows_files.create_new]
