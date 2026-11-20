"""Fixture tests for Phase 5 (#6): safe file-backed configuration editing."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from downstream.app import create_app
from downstream.settings import RuntimeSettings

APP_TOKEN = "cfg-test-bearer-token-012345"
ARR_KEY = "cfg-test-arr-key-67890"

SAMPLE_YAML = """\
# Top-level DownStream configuration
tag: "NOGRP"

# Download defaults
downloads:
  workers: 8  # parallel segment workers
  min_free_gb: 5.0
  lang: "no"  # quoted Norwegian ISO tag

scheduler:
  enabled: false  # stays off until cutover
  sync_every_hours: 6

# Unrelated custom section must survive GUI edits intact
custom_hand_section:
  keep_me: true
"""


def _client(tmp_path: Path, initial_yaml: str | None = SAMPLE_YAML) -> tuple[TestClient, Path]:
    data_dir = tmp_path / "data"
    config_dir = tmp_path / "config"
    data_dir.mkdir(exist_ok=True)
    config_dir.mkdir(exist_ok=True)
    cfg_file = config_dir / "config.yaml"
    if initial_yaml is not None:
        cfg_file.write_text(initial_yaml, encoding="utf-8")
    settings = RuntimeSettings.from_mapping(
        {
            "DOWNSTREAM_API_TOKEN": APP_TOKEN,
            "DOWNSTREAM_ARR_API_KEY": ARR_KEY,
            "DOWNSTREAM_DATA_DIR": str(data_dir),
            "DOWNSTREAM_CONFIG_DIR": str(config_dir),
        }
    )
    return TestClient(create_app(settings)), cfg_file


def _auth() -> dict[str, str]:
    return {"Authorization": f"Bearer {APP_TOKEN}"}


def test_config_routes_require_bearer_and_reject_arr_key(tmp_path: Path) -> None:
    client, _ = _client(tmp_path)
    for method, path in (
        ("GET", "/api/v1/config"),
        ("GET", "/api/v1/config/schema"),
        ("PUT", "/api/v1/config"),
    ):
        payload = {"expected_version": "abc", "updates": {"tag": "NEW"}} if method == "PUT" else None
        assert client.request(method, path, json=payload).status_code == 401
        assert (
            client.request(
                method, path, headers={"Authorization": f"Bearer {ARR_KEY}"}, json=payload
            ).status_code
            == 403
        )
        assert client.request(method, path, headers={"X-Api-Key": ARR_KEY}, json=payload).status_code == 403
        assert client.request(method, path, params={"apikey": ARR_KEY}, json=payload).status_code == 403


def test_valid_edit_preserves_comments_order_quotes_unrelated_values_and_backup(tmp_path: Path) -> None:
    client, cfg_file = _client(tmp_path)

    schema_resp = client.get("/api/v1/config/schema", headers=_auth())
    assert schema_resp.status_code == 200
    assert "downloads" in schema_resp.json()["properties"]

    initial = client.get("/api/v1/config", headers=_auth())
    assert initial.status_code == 200
    v1 = initial.json()["version"]
    assert initial.json()["config"]["tag"] == "NOGRP"
    assert initial.json()["config"]["downloads"]["workers"] == 8

    updated = client.put(
        "/api/v1/config",
        headers=_auth(),
        json={"expected_version": v1, "updates": {"tag": "DSGRP", "downloads": {"workers": 12}}},
    )
    assert updated.status_code == 200
    v2 = updated.json()["version"]
    assert v2 != v1
    assert updated.json()["config"]["tag"] == "DSGRP"
    assert updated.json()["config"]["downloads"]["workers"] == 12

    # Backup of the last valid file exists and holds the original content
    bak = cfg_file.with_suffix(".yaml.bak")
    assert bak.is_file()
    assert bak.read_text(encoding="utf-8") == SAMPLE_YAML

    # Disk file preserves all comments, quotes, key order, and unrelated custom section
    raw_after = cfg_file.read_text(encoding="utf-8")
    for snippet in (
        "# Top-level DownStream configuration",
        "# Download defaults",
        "# parallel segment workers",
        'lang: "no"  # quoted Norwegian ISO tag',
        "# stays off until cutover",
        "# Unrelated custom section must survive GUI edits intact",
        "keep_me: true",
    ):
        assert snippet in raw_after
    assert (
        raw_after.index("tag:")
        < raw_after.index("downloads:")
        < raw_after.index("scheduler:")
        < raw_after.index("custom_hand_section:")
    )

    # Survives a fresh app reload
    reloaded_client, _ = _client(tmp_path, initial_yaml=None)
    reloaded = reloaded_client.get("/api/v1/config", headers=_auth())
    assert reloaded.status_code == 200
    assert reloaded.json()["version"] == v2
    assert reloaded.json()["config"]["tag"] == "DSGRP"
    assert reloaded.json()["config"]["downloads"]["workers"] == 12


def test_hand_edit_reloads_and_stale_version_conflicts_without_overwriting(tmp_path: Path) -> None:
    client, cfg_file = _client(tmp_path)
    loaded = client.get("/api/v1/config", headers=_auth()).json()
    stale_version = loaded["version"]

    # Simulate an external hand edit on disk
    hand_edited = SAMPLE_YAML.replace("workers: 8", "workers: 16")
    cfg_file.write_text(hand_edited, encoding="utf-8")

    # Stale PUT must fail with 409 Conflict and preserve the hand edit
    conflict = client.put(
        "/api/v1/config",
        headers=_auth(),
        json={"expected_version": stale_version, "updates": {"tag": "CLOBBER"}},
    )
    assert conflict.status_code == 409
    assert cfg_file.read_text(encoding="utf-8") == hand_edited

    # Reload picks up the valid hand edit cleanly
    reloaded = client.get("/api/v1/config", headers=_auth())
    assert reloaded.status_code == 200
    assert reloaded.json()["config"]["downloads"]["workers"] == 16


def test_invalid_edits_parse_errors_and_interrupted_writes_preserve_last_valid_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, cfg_file = _client(tmp_path)
    v1 = client.get("/api/v1/config", headers=_auth()).json()["version"]

    # Invalid typed value -> 422, file untouched
    bad_val = client.put(
        "/api/v1/config",
        headers=_auth(),
        json={"expected_version": v1, "updates": {"downloads": {"workers": 0}}},
    )
    assert bad_val.status_code == 422
    assert cfg_file.read_text(encoding="utf-8") == SAMPLE_YAML

    # Interrupted atomic replace -> error raised, file untouched, no stray .tmp files left
    def boom_replace(src: Path | str, dst: Path | str) -> None:
        raise OSError("simulated disk full during replace")

    monkeypatch.setattr("downstream.config_store.os.replace", boom_replace)
    with pytest.raises(OSError, match="simulated disk full"):
        client.put(
            "/api/v1/config",
            headers=_auth(),
            json={"expected_version": v1, "updates": {"tag": "CRASH"}},
        )
    assert cfg_file.read_text(encoding="utf-8") == SAMPLE_YAML
    assert not list(cfg_file.parent.glob("*.tmp"))

    # Broken hand-edited YAML syntax -> visible 422 error without silently replacing the file
    broken_yaml = "tag: OK\ndownloads:\n  workers: [unterminated\n"
    cfg_file.write_text(broken_yaml, encoding="utf-8")
    parse_err = client.get("/api/v1/config", headers=_auth())
    assert parse_err.status_code == 422
    assert cfg_file.read_text(encoding="utf-8") == broken_yaml


def test_secret_values_rejected_and_never_returned_in_reads_or_errors(tmp_path: Path) -> None:
    client, cfg_file = _client(tmp_path)
    v1 = client.get("/api/v1/config", headers=_auth()).json()["version"]
    raw_secret = "super-sensitive-sonarr-key-xyz999"

    # Reject raw inline secret value and never echo it in error response
    rejected = client.put(
        "/api/v1/config",
        headers=_auth(),
        json={"expected_version": v1, "updates": {"sonarr_api_key": raw_secret}},
    )
    assert rejected.status_code == 422
    assert raw_secret not in rejected.text
    assert cfg_file.read_text(encoding="utf-8") == SAMPLE_YAML

    # Allow secret:// references in secret_refs
    ok_ref = client.put(
        "/api/v1/config",
        headers=_auth(),
        json={"expected_version": v1, "updates": {"secret_refs": {"sonarr": "secret://sonarr/api_key"}}},
    )
    assert ok_ref.status_code == 200
    assert ok_ref.json()["config"]["secret_refs"]["sonarr"] == "secret://sonarr/api_key"

    # Even if a hand edit placed an inline secret on disk, GET masks it and never returns it
    cfg_file.write_text(
        SAMPLE_YAML + f"\nlegacy_section:\n  api_key: {raw_secret}\n",
        encoding="utf-8",
    )
    read_back = client.get("/api/v1/config", headers=_auth())
    assert read_back.status_code == 200
    assert raw_secret not in read_back.text
