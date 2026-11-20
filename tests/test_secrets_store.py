"""Fixture tests for Phase 6 (#7): private credentials, cookies, and CDM store API."""

from __future__ import annotations

import base64
from pathlib import Path

from fastapi.testclient import TestClient

from downstream.app import create_app
from downstream.settings import RuntimeSettings

APP_TOKEN = "sec-test-bearer-token-012345"
ARR_KEY = "sec-test-arr-key-67890"

VALID_COOKIE_TEXT = (
    "# Netscape HTTP Cookie File\n"
    ".example.com\tTRUE\t/\tTRUE\t1999999999\tsession_id\tsuper-secret-cookie-value-123\n"
)
VALID_WVD_BYTES = b"WVD\x02" + b"\x01\x02\x03\x04" * 12 + b"SECRET-PRIVATE-KEY-MATERIAL"
VALID_PRD_BYTES = b"PRDY\x03" + b"\x05\x06\x07\x08" * 12 + b"SECRET-PRDY-MATERIAL"


def _make_app_and_client(tmp_path: Path) -> tuple[TestClient, Path]:
    data_dir = tmp_path / "data"
    config_dir = tmp_path / "config"
    data_dir.mkdir(exist_ok=True)
    config_dir.mkdir(exist_ok=True)
    settings = RuntimeSettings.from_mapping(
        {
            "DOWNSTREAM_API_TOKEN": APP_TOKEN,
            "DOWNSTREAM_ARR_API_KEY": ARR_KEY,
            "DOWNSTREAM_DATA_DIR": str(data_dir),
            "DOWNSTREAM_CONFIG_DIR": str(config_dir),
        }
    )
    return TestClient(create_app(settings)), config_dir


def _auth() -> dict[str, str]:
    return {"Authorization": f"Bearer {APP_TOKEN}"}


def test_secrets_routes_require_bearer_and_block_arr_key(tmp_path: Path) -> None:
    client, _ = _make_app_and_client(tmp_path)
    cases = [
        ("GET", "/api/v1/secrets", None),
        ("PUT", "/api/v1/secrets/credentials/sonarr", {"value": "raw-secret"}),
        ("PUT", "/api/v1/secrets/cookies/AUBC", {"content": VALID_COOKIE_TEXT}),
        (
            "PUT",
            "/api/v1/secrets/cdms/default",
            {"format": "wvd", "content_b64": base64.b64encode(VALID_WVD_BYTES).decode()},
        ),
        ("DELETE", "/api/v1/secrets/credentials/sonarr", None),
    ]
    for method, path, body in cases:
        assert client.request(method, path, json=body).status_code == 401
        assert (
            client.request(
                method, path, headers={"Authorization": f"Bearer {ARR_KEY}"}, json=body
            ).status_code
            == 403
        )
        assert client.request(method, path, headers={"X-Api-Key": ARR_KEY}, json=body).status_code == 403
        assert client.request(method, path, params={"apikey": ARR_KEY}, json=body).status_code == 403


def test_store_replace_and_restart_usability_without_exposing_values(tmp_path: Path) -> None:
    client, config_dir = _make_app_and_client(tmp_path)

    # 1. Store credential, cookie jar, and both WVD & PRD CDMs
    raw_cred = "my-ultra-secret-password-999"
    r_cred = client.put(
        "/api/v1/secrets/credentials/sonarr",
        headers=_auth(),
        json={"username": "admin", "password": raw_cred},
    )
    assert r_cred.status_code == 200
    assert r_cred.json()["ref"] == "secret://credentials/sonarr"
    assert raw_cred not in r_cred.text

    r_cookie = client.put(
        "/api/v1/secrets/cookies/AUBC",
        headers=_auth(),
        json={"content": VALID_COOKIE_TEXT},
    )
    assert r_cookie.status_code == 200
    assert r_cookie.json()["ref"] == "secret://cookies/AUBC"
    assert "super-secret-cookie-value-123" not in r_cookie.text

    r_wvd = client.put(
        "/api/v1/secrets/cdms/wvd_main",
        headers=_auth(),
        json={"format": "wvd", "content_b64": base64.b64encode(VALID_WVD_BYTES).decode()},
    )
    assert r_wvd.status_code == 200
    assert r_wvd.json()["ref"] == "secret://cdms/wvd_main"
    assert r_wvd.json()["format"] == "wvd"
    assert "SECRET-PRIVATE-KEY-MATERIAL" not in r_wvd.text

    r_prd = client.put(
        "/api/v1/secrets/cdms/prd_main",
        headers=_auth(),
        json={"format": "prd", "content_b64": base64.b64encode(VALID_PRD_BYTES).decode()},
    )
    assert r_prd.status_code == 200
    assert r_prd.json()["format"] == "prd"

    # Stored files are 0600
    for path in (
        config_dir / "secrets" / "credentials" / "sonarr.json",
        config_dir / "secrets" / "cookies" / "AUBC.txt",
        config_dir / "secrets" / "cdms" / "wvd_main.wvd",
        config_dir / "secrets" / "cdms" / "prd_main.prd",
    ):
        assert path.is_file()
        assert oct(path.stat().st_mode)[-3:] == "600"

    # 2. Metadata route exposes references and safe metadata only
    listing = client.get("/api/v1/secrets", headers=_auth())
    assert listing.status_code == 200
    for forbidden in (raw_cred, "super-secret-cookie-value-123", "SECRET-PRIVATE-KEY-MATERIAL"):
        assert forbidden not in listing.text
    refs = {item["ref"] for item in listing.json()["items"]}
    assert refs == {
        "secret://credentials/sonarr",
        "secret://cookies/AUBC",
        "secret://cdms/wvd_main",
        "secret://cdms/prd_main",
    }

    # 3. Config references stored secrets without exposing values
    cfg = client.get("/api/v1/config", headers=_auth()).json()
    put_cfg = client.put(
        "/api/v1/config",
        headers=_auth(),
        json={
            "expected_version": cfg["version"],
            "updates": {"secret_refs": {"cdm": "secret://cdms/wvd_main"}},
        },
    )
    assert put_cfg.status_code == 200
    assert put_cfg.json()["config"]["secret_refs"]["cdm"] == "secret://cdms/wvd_main"

    # 4. Restart simulation: fresh app instance sees metadata AND internal store resolves material
    restarted_client, _ = _make_app_and_client(tmp_path)
    restarted_list = restarted_client.get("/api/v1/secrets", headers=_auth())
    assert restarted_list.status_code == 200
    assert {item["ref"] for item in restarted_list.json()["items"]} == refs

    store = restarted_client.app.state.secret_store  # type: ignore[attr-defined]
    assert store.read_credential("sonarr")["password"] == raw_cred
    assert "super-secret-cookie-value-123" in store.read_cookies("AUBC")
    assert store.read_cdm("wvd_main") == ("wvd", VALID_WVD_BYTES)


def test_invalid_uploads_fail_visibly_and_preserve_existing_valid_material(tmp_path: Path) -> None:
    client, _ = _make_app_and_client(tmp_path)

    # Seed valid material first
    assert (
        client.put(
            "/api/v1/secrets/credentials/svc",
            headers=_auth(),
            json={"value": "good-token"},
        ).status_code
        == 200
    )
    assert (
        client.put(
            "/api/v1/secrets/cookies/AUBC",
            headers=_auth(),
            json={"content": VALID_COOKIE_TEXT},
        ).status_code
        == 200
    )
    assert (
        client.put(
            "/api/v1/secrets/cdms/main",
            headers=_auth(),
            json={"format": "wvd", "content_b64": base64.b64encode(VALID_WVD_BYTES).decode()},
        ).status_code
        == 200
    )

    # Invalid uploads must fail visibly (422) without echoing secrets or overwriting good files
    bad_cred = client.put("/api/v1/secrets/credentials/svc", headers=_auth(), json={"value": "   "})
    assert bad_cred.status_code == 422

    bad_cookie_secret = "not-a-cookie-secret-zzz"
    bad_cookie = client.put(
        "/api/v1/secrets/cookies/AUBC",
        headers=_auth(),
        json={"content": bad_cookie_secret},
    )
    assert bad_cookie.status_code == 422
    assert bad_cookie_secret not in bad_cookie.text

    bad_cdm_b64 = base64.b64encode(b"GARBAGE-NOT-A-WVD-SECRET").decode()
    bad_cdm = client.put(
        "/api/v1/secrets/cdms/main",
        headers=_auth(),
        json={"format": "wvd", "content_b64": bad_cdm_b64},
    )
    assert bad_cdm.status_code == 422
    assert "GARBAGE-NOT-A-WVD-SECRET" not in bad_cdm.text

    # Path traversal name rejected
    traversal = client.put(
        "/api/v1/secrets/credentials/..escape",
        headers=_auth(),
        json={"value": "x"},
    )
    assert traversal.status_code == 422

    # Existing valid material remains completely intact
    store = client.app.state.secret_store  # type: ignore[attr-defined]
    assert store.read_credential("svc")["value"] == "good-token"
    assert store.read_cookies("AUBC") == VALID_COOKIE_TEXT
    assert store.read_cdm("main") == ("wvd", VALID_WVD_BYTES)

    # Delete works cleanly
    assert client.delete("/api/v1/secrets/credentials/svc", headers=_auth()).status_code == 204
    assert client.delete("/api/v1/secrets/credentials/svc", headers=_auth()).status_code == 404
