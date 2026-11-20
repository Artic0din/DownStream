"""Fixture tests for Phase 4 (#5): Docker spine, health, startup errors, and auth scope separation."""

from __future__ import annotations

import logging
import os
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from downstream.app import create_app
from downstream.health import REQUIRED_MEDIA_TOOLS
from downstream.logging import RedactQuerySecretsFilter, build_uvicorn_log_config
from downstream.settings import RuntimeSettings, StartupConfigError

APP_TOKEN = "test-app-bearer-token-0123456789"
ARR_KEY = "test-arr-api-key-9876543210"


def _make_settings(
    tmp_path: Path,
    *,
    api_token: str = APP_TOKEN,
    arr_api_key: str | None = ARR_KEY,
) -> RuntimeSettings:
    data_dir = tmp_path / "data"
    config_dir = tmp_path / "config"
    data_dir.mkdir(exist_ok=True)
    config_dir.mkdir(exist_ok=True)
    return RuntimeSettings.from_mapping(
        {
            "DOWNSTREAM_HOST": "127.0.0.1",
            "DOWNSTREAM_PORT": "8788",
            "DOWNSTREAM_API_TOKEN": api_token,
            **({"DOWNSTREAM_ARR_API_KEY": arr_api_key} if arr_api_key is not None else {}),
            "DOWNSTREAM_DATA_DIR": str(data_dir),
            "DOWNSTREAM_CONFIG_DIR": str(config_dir),
        }
    )


def test_startup_settings_reject_missing_token_duplicate_keys_and_bad_port(tmp_path: Path) -> None:
    with pytest.raises(StartupConfigError, match="DOWNSTREAM_API_TOKEN"):
        RuntimeSettings.from_mapping({})

    with pytest.raises(StartupConfigError, match="DOWNSTREAM_API_TOKEN"):
        RuntimeSettings.from_mapping({"DOWNSTREAM_API_TOKEN": "   "})

    with pytest.raises(StartupConfigError, match="must differ"):
        RuntimeSettings.from_mapping(
            {
                "DOWNSTREAM_API_TOKEN": APP_TOKEN,
                "DOWNSTREAM_ARR_API_KEY": APP_TOKEN,
            }
        )

    with pytest.raises(StartupConfigError, match="DOWNSTREAM_PORT"):
        RuntimeSettings.from_mapping(
            {
                "DOWNSTREAM_API_TOKEN": APP_TOKEN,
                "DOWNSTREAM_PORT": "99999",
            }
        )

    with pytest.raises(StartupConfigError, match="DOWNSTREAM_LOG_LEVEL"):
        RuntimeSettings.from_mapping(
            {
                "DOWNSTREAM_API_TOKEN": APP_TOKEN,
                "DOWNSTREAM_LOG_LEVEL": "trace",
            }
        )

    not_a_dir = tmp_path / "regular-file"
    not_a_dir.write_text("x", encoding="utf-8")
    with pytest.raises(StartupConfigError, match="DOWNSTREAM_DATA_DIR"):
        RuntimeSettings.from_mapping(
            {
                "DOWNSTREAM_API_TOKEN": APP_TOKEN,
                "DOWNSTREAM_DATA_DIR": str(not_a_dir),
            }
        )


def test_settings_repr_never_exposes_raw_secrets(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    rendered = repr(settings)
    assert APP_TOKEN not in rendered
    assert ARR_KEY not in rendered


def test_cli_exits_nonzero_with_visible_stderr_on_invalid_startup_env() -> None:
    env = {k: v for k, v in os.environ.items() if not k.startswith("DOWNSTREAM_")}
    proc = subprocess.run(
        [sys.executable, "-m", "downstream.cli"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode != 0
    assert "DOWNSTREAM_API_TOKEN" in proc.stderr


def test_health_reports_real_media_tools_and_strict_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _make_settings(tmp_path)
    app = create_app(settings)
    client = TestClient(app)

    # All required media tools present -> healthy (200 in both normal and strict mode).
    monkeypatch.setattr("downstream.health.shutil.which", lambda tool: f"/usr/local/bin/{tool}")
    resp = client.get("/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert set(body["media_tools"].keys()) == set(REQUIRED_MEDIA_TOOLS)
    assert all(body["media_tools"].values())

    strict_ok = client.get("/health", params={"strict": "true"})
    assert strict_ok.status_code == 200
    assert strict_ok.json()["status"] == "ok"

    # Missing a required tool -> degraded (200 non-strict, 503 strict).
    monkeypatch.setattr(
        "downstream.health.shutil.which",
        lambda tool: None if tool == "shaka-packager" else f"/usr/local/bin/{tool}",
    )
    degraded = client.get("/health")
    assert degraded.status_code == 200
    assert degraded.json()["status"] == "degraded"
    assert degraded.json()["media_tools"]["shaka-packager"] is False

    strict_fail = client.get("/health", params={"strict": "true"})
    assert strict_fail.status_code == 503
    assert strict_fail.json()["status"] == "degraded"


def test_bearer_and_arr_key_route_separation_unauthorised_and_wrong_scope(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    client = TestClient(create_app(settings))

    # --- Application routes (/api/v1/system, /api/v1/health) ---
    for path in ("/api/v1/system", "/api/v1/health"):
        # Unauthorised: missing or wrong credentials -> 401
        r_unauth = client.get(path)
        assert r_unauth.status_code == 401
        assert "Bearer" in r_unauth.headers.get("www-authenticate", "")

        r_bad = client.get(path, headers={"Authorization": "Bearer wrong-token"})
        assert r_bad.status_code == 401

        # Wrong-scope: arr key via Bearer, X-Api-Key, or ?apikey= must NOT unlock app routes -> 403
        assert client.get(path, headers={"Authorization": f"Bearer {ARR_KEY}"}).status_code == 403
        assert client.get(path, headers={"X-Api-Key": ARR_KEY}).status_code == 403
        assert client.get(path, params={"apikey": ARR_KEY}).status_code == 403

        # Wrong-transport: app token via query param or X-Api-Key is rejected -> 401
        assert client.get(path, params={"apikey": APP_TOKEN}).status_code == 401
        assert client.get(path, headers={"X-Api-Key": APP_TOKEN}).status_code == 401

        # Valid bearer token -> 200
        r_ok = client.get(path, headers={"Authorization": f"Bearer {APP_TOKEN}"})
        assert r_ok.status_code == 200

    system_payload = client.get("/api/v1/system", headers={"Authorization": f"Bearer {APP_TOKEN}"}).json()
    assert system_payload["scheduler_enabled"] is False
    assert system_payload["arr_key_configured"] is True

    # --- *arr-scoped route (/api/v1/arr/status) ---
    # Unauthorised: missing or unknown key -> 401
    assert client.get("/api/v1/arr/status").status_code == 401
    assert client.get("/api/v1/arr/status", headers={"X-Api-Key": "wrong"}).status_code == 401
    assert client.get("/api/v1/arr/status", params={"apikey": "wrong"}).status_code == 401

    # Conflicting header and query keys -> 401
    assert (
        client.get(
            "/api/v1/arr/status",
            headers={"X-Api-Key": ARR_KEY},
            params={"apikey": "other-key"},
        ).status_code
        == 401
    )

    # Wrong-scope: application bearer token must NOT unlock *arr routes -> 403
    assert (
        client.get("/api/v1/arr/status", headers={"Authorization": f"Bearer {APP_TOKEN}"}).status_code == 403
    )
    assert client.get("/api/v1/arr/status", headers={"X-Api-Key": APP_TOKEN}).status_code == 403
    assert client.get("/api/v1/arr/status", params={"apikey": APP_TOKEN}).status_code == 403

    # Valid *arr key via X-Api-Key header or ?apikey= query param -> 200
    arr_hdr = client.get("/api/v1/arr/status", headers={"X-Api-Key": ARR_KEY})
    assert arr_hdr.status_code == 200
    assert arr_hdr.json()["scope"] == "arr"
    assert arr_hdr.json()["indexer_enabled"] is False
    assert arr_hdr.json()["download_client_enabled"] is False

    arr_qry = client.get("/api/v1/arr/status", params={"apikey": ARR_KEY})
    assert arr_qry.status_code == 200


def test_arr_routes_stay_locked_when_arr_key_is_unset(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path, arr_api_key=None)
    client = TestClient(create_app(settings))

    assert client.get("/api/v1/arr/status").status_code == 401
    assert client.get("/api/v1/arr/status", params={"apikey": ARR_KEY}).status_code == 401
    assert (
        client.get("/api/v1/arr/status", headers={"Authorization": f"Bearer {APP_TOKEN}"}).status_code == 403
    )

    r_sys = client.get("/api/v1/system", headers={"Authorization": f"Bearer {APP_TOKEN}"})
    assert r_sys.status_code == 200
    assert r_sys.json()["arr_key_configured"] is False


def test_duplicate_keys_and_conflicting_headers_cannot_bypass_scope_checks(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    client = TestClient(create_app(settings))

    # Duplicate query params with wrong + valid key -> 401
    assert client.get(f"/api/v1/arr/status?apikey=wrong&apikey={ARR_KEY}").status_code == 401

    # Duplicate query params smuggling app token alongside valid arr key -> 403
    assert client.get(f"/api/v1/arr/status?apikey={APP_TOKEN}&apikey={ARR_KEY}").status_code == 403

    # Duplicate X-Api-Key headers with valid + wrong key -> 401
    assert (
        client.get(
            "/api/v1/arr/status",
            headers=[("X-Api-Key", ARR_KEY), ("X-Api-Key", "wrong")],
        ).status_code
        == 401
    )

    # Duplicate X-Api-Key headers smuggling app token -> 403
    assert (
        client.get(
            "/api/v1/arr/status",
            headers=[("X-Api-Key", ARR_KEY), ("X-Api-Key", APP_TOKEN)],
        ).status_code
        == 403
    )

    # Bearer route rejects arr key smuggled via second apikey query param -> 403
    assert client.get(f"/api/v1/system?apikey=other&apikey={ARR_KEY}").status_code == 403


def test_uvicorn_access_log_redacts_query_secrets() -> None:
    log_filter = RedactQuerySecretsFilter()
    for path in (
        f"/api/v1/arr/status?apikey={ARR_KEY}&foo=bar",
        f"/api/v1/arr/status?%61pikey={ARR_KEY}&foo=bar",
        f"/api/v1/arr/status?foo=1&%41%50%49%4B%45%59={ARR_KEY}==",
        f"/api/v1/arr/status?foo='&apikey={ARR_KEY}",
        f'/api/v1/arr/status?foo="&apikey={ARR_KEY}',
    ):
        record = logging.LogRecord(
            name="uvicorn.access",
            level=logging.INFO,
            pathname=__file__,
            lineno=1,
            msg='%s - "%s %s HTTP/%s" %d',
            args=("127.0.0.1:5000", "GET", path, "1.1", 200),
            exc_info=None,
        )
        assert log_filter.filter(record) is True
        formatted = record.getMessage()
        assert ARR_KEY not in formatted
        assert "=REDACTED" in formatted

    cfg = build_uvicorn_log_config("debug")
    assert "redact_query_secrets" in cfg["handlers"]["access"]["filters"]
    assert "redact_query_secrets" in cfg["handlers"]["default"]["filters"]
    assert cfg["loggers"]["uvicorn.asgi"]["level"] == "WARNING"
