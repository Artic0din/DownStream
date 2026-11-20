"""Fixture tests for Phase 8 (#9): retained CDM selection, key vault, licence callbacks, and decryption."""

from __future__ import annotations

import base64
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from downstream.app import create_app
from downstream.config_store import DrmConfig
from downstream.drm import (
    DrmError,
    KeyVault,
    acquire_playready_keys,
    acquire_widevine_keys,
    build_decrypt_command,
    decrypt_cenc_file,
    resolve_keys_with_vault,
    select_cdm,
)
from downstream.secrets_store import SecretStore
from downstream.settings import RuntimeSettings

APP_TOKEN = "drm-test-bearer-token-012345"
ARR_KEY = "drm-test-arr-key-67890"
VALID_WVD = b"WVD\x02" + b"\x00\x01\x02\x03" * 10
VALID_PRD = b"PRDY\x03" + b"\x04\x05\x06\x07" * 10
SYNTHETIC_KID = "00112233445566778899aabbccddeeff"
SYNTHETIC_KEY = "ffeeddccbbaa99887766554433221100"


def test_cdm_selection_prefers_service_override_and_rejects_missing(tmp_path: Path) -> None:
    secrets = SecretStore(tmp_path / "secrets")
    secrets.put_cdm("default_wv", "wvd", base64.b64encode(VALID_WVD).decode())
    secrets.put_cdm("seven_pr", "prd", base64.b64encode(VALID_PRD).decode())

    cfg = DrmConfig(
        default_cdm_ref="secret://cdms/default_wv",
        service_cdm_refs={"SEVEN": "secret://cdms/seven_pr"},
    )
    fmt1, path1 = select_cdm("NINE", cfg, secrets)
    assert fmt1 == "wvd" and path1.name == "default_wv.wvd"

    fmt2, path2 = select_cdm("SEVEN", cfg, secrets)
    assert fmt2 == "prd" and path2.name == "seven_pr.prd"

    with pytest.raises(DrmError) as exc_info:
        select_cdm("NINE", DrmConfig(), secrets)
    assert exc_info.value.code == "cdm_missing"


def test_sqlite_key_vault_caches_and_reuses_keys_without_redundant_licence_call(tmp_path: Path) -> None:
    vault_path = tmp_path / "vault.db"
    vault = KeyVault(vault_path)
    assert oct(vault_path.stat().st_mode)[-3:] == "600"

    acquirer = MagicMock(return_value={SYNTHETIC_KID: SYNTHETIC_KEY})
    keys1 = resolve_keys_with_vault(
        service="SEVEN",
        kids=[SYNTHETIC_KID],
        vault=vault,
        acquire_fn=acquirer,
    )
    assert keys1 == {SYNTHETIC_KID: SYNTHETIC_KEY}
    assert acquirer.call_count == 1

    # Second call hits SQLite vault and skips licence exchange
    keys2 = resolve_keys_with_vault(
        service="SEVEN",
        kids=[SYNTHETIC_KID],
        vault=vault,
        acquire_fn=acquirer,
    )
    assert keys2 == {SYNTHETIC_KID: SYNTHETIC_KEY}
    assert acquirer.call_count == 1


def test_decrypt_commands_and_error_redaction(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    enc = tmp_path / "in.mp4"
    enc.write_bytes(b"encrypted-stub")
    out = tmp_path / "out.mp4"

    shaka_cmd = build_decrypt_command(
        "shaka-packager",
        "/usr/local/bin/shaka-packager",
        enc,
        out,
        {SYNTHETIC_KID: SYNTHETIC_KEY},
        stream_type="video",
    )
    assert "--enable_raw_key_decryption" in shaka_cmd
    assert f"label=0:key_id={SYNTHETIC_KID}:key={SYNTHETIC_KEY}" in shaka_cmd

    mp4_cmd = build_decrypt_command(
        "mp4decrypt",
        "/usr/local/bin/mp4decrypt",
        enc,
        out,
        {SYNTHETIC_KID: SYNTHETIC_KEY},
    )
    assert "--key" in mp4_cmd and f"{SYNTHETIC_KID}:{SYNTHETIC_KEY}" in mp4_cmd

    # Missing decryptor binary fails cleanly with classified error
    monkeypatch.setattr("downstream.drm.shutil.which", lambda _: None)
    with pytest.raises(DrmError) as missing_err:
        decrypt_cenc_file(enc, out, {SYNTHETIC_KID: SYNTHETIC_KEY}, decryptor="mp4decrypt")
    assert missing_err.value.code == "decryptor_missing"

    # Subprocess failure never leaks raw content keys in error message
    monkeypatch.setattr("downstream.drm.shutil.which", lambda _: "/usr/local/bin/mp4decrypt")
    monkeypatch.setattr(
        "downstream.drm.subprocess.run",
        lambda *a, **kw: SimpleNamespace(returncode=1, stderr=f"failed with key {SYNTHETIC_KEY}"),
    )
    with pytest.raises(DrmError) as fail_err:
        decrypt_cenc_file(enc, out, {SYNTHETIC_KID: SYNTHETIC_KEY}, decryptor="mp4decrypt")
    assert fail_err.value.code == "decrypt_failed"
    assert SYNTHETIC_KEY not in str(fail_err.value)


def test_drm_config_schema_registered_and_rejects_inline_secrets(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    cfg_dir = tmp_path / "config"
    data_dir.mkdir()
    cfg_dir.mkdir()
    settings = RuntimeSettings.from_mapping(
        {
            "DOWNSTREAM_API_TOKEN": APP_TOKEN,
            "DOWNSTREAM_ARR_API_KEY": ARR_KEY,
            "DOWNSTREAM_DATA_DIR": str(data_dir),
            "DOWNSTREAM_CONFIG_DIR": str(cfg_dir),
        }
    )
    client = TestClient(create_app(settings))
    headers = {"Authorization": f"Bearer {APP_TOKEN}"}

    schema = client.get("/api/v1/config/schema", headers=headers).json()
    assert "drm" in schema["properties"]

    v1 = client.get("/api/v1/config", headers=headers).json()["version"]
    ok = client.put(
        "/api/v1/config",
        headers=headers,
        json={
            "expected_version": v1,
            "updates": {
                "drm": {
                    "default_cdm_ref": "secret://cdms/wvd_main",
                    "decryptor": "shaka-packager",
                    "remote_cdm_secret_ref": "secret://credentials/remote_cdm",
                }
            },
        },
    )
    assert ok.status_code == 200
    assert ok.json()["config"]["drm"]["default_cdm_ref"] == "secret://cdms/wvd_main"

    v2 = ok.json()["version"]
    bad = client.put(
        "/api/v1/config",
        headers=headers,
        json={"expected_version": v2, "updates": {"drm": {"remote_cdm_secret_ref": "raw-api-secret"}}},
    )
    assert bad.status_code == 422
    assert "raw-api-secret" not in bad.text


def test_widevine_and_playready_licence_callbacks_and_error_paths(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cdm_file = tmp_path / "device.wvd"
    cdm_file.write_bytes(VALID_WVD)

    # Stub pywidevine package in sys.modules
    wv_mod = ModuleType("pywidevine")
    wv_cdm_mod = ModuleType("pywidevine.cdm")
    wv_dev_mod = ModuleType("pywidevine.device")
    wv_pssh_mod = ModuleType("pywidevine.pssh")

    class _FakeWvCdm:
        def __init__(self) -> None:
            self.closed = False
            self.parsed: bytes = b""

        @classmethod
        def from_device(cls, _dev: object) -> _FakeWvCdm:
            return cls()

        def open(self) -> bytes:
            return b"sess"

        def get_license_challenge(self, _sid: bytes, _pssh: object) -> bytes:
            return b"wv-challenge"

        def parse_license(self, _sid: bytes, lic: bytes) -> None:
            if lic == b"bad":
                raise ValueError("corrupt licence")
            self.parsed = lic

        def get_keys(self, _sid: bytes) -> list[object]:
            return [
                SimpleNamespace(
                    type="CONTENT",
                    kid=SimpleNamespace(hex=SYNTHETIC_KID),
                    key=bytes.fromhex(SYNTHETIC_KEY),
                ),
                SimpleNamespace(
                    type="SIGNING",
                    kid=SimpleNamespace(hex="0" * 32),
                    key=b"\x00" * 16,
                ),
            ]

        def close(self, _sid: bytes) -> None:
            self.closed = True

    wv_cdm_mod.Cdm = _FakeWvCdm  # type: ignore[attr-defined]
    wv_dev_mod.Device = SimpleNamespace(load=lambda p: p)  # type: ignore[attr-defined]
    wv_pssh_mod.PSSH = lambda b64: b64  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "pywidevine", wv_mod)
    monkeypatch.setitem(sys.modules, "pywidevine.cdm", wv_cdm_mod)
    monkeypatch.setitem(sys.modules, "pywidevine.device", wv_dev_mod)
    monkeypatch.setitem(sys.modules, "pywidevine.pssh", wv_pssh_mod)

    seen_challenges: list[bytes] = []
    keys = acquire_widevine_keys(
        cdm_file,
        "AAAA",
        lambda ch: (seen_challenges.append(ch), b"valid-lic")[1],
    )
    assert seen_challenges == [b"wv-challenge"]
    assert keys == {SYNTHETIC_KID: SYNTHETIC_KEY}

    with pytest.raises(DrmError) as empty_err:
        acquire_widevine_keys(cdm_file, "AAAA", lambda _ch: b"")
    assert empty_err.value.code == "licence_rejected"

    with pytest.raises(DrmError) as parse_err:
        acquire_widevine_keys(cdm_file, "AAAA", lambda _ch: b"bad")
    assert parse_err.value.code == "licence_rejected"

    # Stub pyplayready package in sys.modules
    pr_mod = ModuleType("pyplayready")
    pr_cdm_mod = ModuleType("pyplayready.cdm")
    pr_dev_mod = ModuleType("pyplayready.device")
    pr_sys_mod = ModuleType("pyplayready.system")
    pr_pssh_mod = ModuleType("pyplayready.system.pssh")

    class _FakePrCdm:
        @classmethod
        def from_device(cls, _dev: object) -> _FakePrCdm:
            return cls()

        def open(self) -> bytes:
            return b"pr-sess"

        def get_license_challenge(self, _sid: bytes, _wrm: str) -> str:
            return "<Challenge/>"

        def parse_license(self, _sid: bytes, _lic: str) -> None:
            return None

        def get_keys(self, _sid: bytes) -> list[object]:
            return [
                SimpleNamespace(
                    key_id=SimpleNamespace(hex=SYNTHETIC_KID),
                    key=bytes.fromhex(SYNTHETIC_KEY),
                )
            ]

        def close(self, _sid: bytes) -> None:
            return None

    pr_cdm_mod.Cdm = _FakePrCdm  # type: ignore[attr-defined]
    pr_dev_mod.Device = SimpleNamespace(load=lambda p: p)  # type: ignore[attr-defined]
    pr_pssh_mod.PSSH = lambda raw: SimpleNamespace(wrm_headers=[raw])  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "pyplayready", pr_mod)
    monkeypatch.setitem(sys.modules, "pyplayready.cdm", pr_cdm_mod)
    monkeypatch.setitem(sys.modules, "pyplayready.device", pr_dev_mod)
    monkeypatch.setitem(sys.modules, "pyplayready.system", pr_sys_mod)
    monkeypatch.setitem(sys.modules, "pyplayready.system.pssh", pr_pssh_mod)

    pr_keys = acquire_playready_keys(cdm_file, "<WRMHEADER/>", lambda _ch: b"<License/>")
    assert pr_keys == {SYNTHETIC_KID: SYNTHETIC_KEY}
