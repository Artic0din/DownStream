"""Retained CDM selection, Widevine/PlayReady licence flow, SQLite key vault, and CENC decryption."""

from __future__ import annotations

import os
import shutil
import sqlite3
import subprocess
import threading
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from downstream.config_store import DrmConfig
from downstream.secrets_store import CdmFormat, SecretNotFoundError, SecretStore

DrmErrorCode = Literal[
    "cdm_missing",
    "cdm_invalid",
    "licence_rejected",
    "decryptor_missing",
    "decrypt_failed",
    "unsupported_drm",
]
DecryptorName = Literal["shaka-packager", "mp4decrypt"]


class DrmError(RuntimeError):
    """Classified DRM/CDM/decryption failure (never includes raw keys or licence bytes)."""

    def __init__(self, code: DrmErrorCode, message: str) -> None:
        super().__init__(message)
        self.code: DrmErrorCode = code


class KeyVault:
    """SQLite content-key cache (0600 permissions) keyed by `(service, kid)`."""

    def __init__(self, db_path: Path) -> None:
        self._db_path = db_path
        self._lock = threading.Lock()
        self._init_db()

    def _init_db(self) -> None:
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._lock, sqlite3.connect(self._db_path) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS content_keys (
                    service TEXT NOT NULL,
                    kid TEXT NOT NULL,
                    key_hex TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (service, kid)
                )
                """
            )
            conn.commit()
        os.chmod(self._db_path, 0o600)

    def get(self, service: str, kid: str) -> str | None:
        norm_kid = kid.lower().replace("-", "")
        with self._lock, sqlite3.connect(self._db_path) as conn:
            row = conn.execute(
                "SELECT key_hex FROM content_keys WHERE service = ? AND kid = ?",
                (service, norm_kid),
            ).fetchone()
            return str(row[0]) if row else None

    def put(self, service: str, kid: str, key_hex: str) -> None:
        norm_kid = kid.lower().replace("-", "")
        norm_key = key_hex.lower()
        now = datetime.now(UTC).isoformat()
        with self._lock, sqlite3.connect(self._db_path) as conn:
            conn.execute(
                """
                INSERT INTO content_keys (service, kid, key_hex, created_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(service, kid) DO UPDATE SET
                    key_hex = excluded.key_hex,
                    created_at = excluded.created_at
                """,
                (service, norm_kid, norm_key, now),
            )
            conn.commit()


def select_cdm(service: str, drm_cfg: DrmConfig, secret_store: SecretStore) -> tuple[CdmFormat, Path]:
    """Select per-service or default CDM path from the private SecretStore."""
    ref = drm_cfg.service_cdm_refs.get(service) or drm_cfg.default_cdm_ref
    if not ref or not ref.startswith("secret://cdms/"):
        raise DrmError("cdm_missing", f"No CDM reference configured for service {service!r}")
    name = ref.removeprefix("secret://cdms/")
    try:
        return secret_store.cdm_path(name)
    except SecretNotFoundError:
        raise DrmError("cdm_missing", f"Configured CDM {ref!r} not found in secret store") from None


def resolve_keys_with_vault(
    *,
    service: str,
    kids: Sequence[str],
    vault: KeyVault,
    acquire_fn: Callable[[], Mapping[str, str]],
) -> dict[str, str]:
    """Return content keys from SQLite vault when cached; otherwise acquire and cache them."""
    normalized = [k.lower().replace("-", "") for k in kids if k]
    found: dict[str, str] = {}
    missing: list[str] = []
    for kid in normalized:
        cached = vault.get(service, kid)
        if cached is not None:
            found[kid] = cached
        else:
            missing.append(kid)

    if missing or not normalized:
        acquired = acquire_fn()
        for kid, key_hex in acquired.items():
            norm_kid = kid.lower().replace("-", "")
            norm_key = key_hex.lower()
            vault.put(service, norm_kid, norm_key)
            found[norm_kid] = norm_key
    return found


def acquire_widevine_keys(
    cdm_path: Path,
    pssh_b64: str,
    licence_callback: Callable[[bytes], bytes],
) -> dict[str, str]:
    """Acquire Widevine CONTENT keys using `pywidevine` without logging licence or key material."""
    try:
        from pywidevine.cdm import Cdm
        from pywidevine.device import Device
        from pywidevine.pssh import PSSH
    except ImportError as exc:
        raise DrmError("cdm_invalid", "pywidevine is not installed in this environment") from exc

    try:
        device = Device.load(cdm_path)
        cdm = Cdm.from_device(device)
    except Exception as exc:
        raise DrmError("cdm_invalid", f"Failed to load Widevine CDM: {type(exc).__name__}") from None

    session_id = cdm.open()
    try:
        challenge = cdm.get_license_challenge(session_id, PSSH(pssh_b64))
        try:
            licence_bytes = licence_callback(challenge)
        except Exception as exc:
            raise DrmError("licence_rejected", f"Licence callback failed: {type(exc).__name__}") from None
        if not licence_bytes:
            raise DrmError("licence_rejected", "Licence server returned an empty payload")
        try:
            cdm.parse_license(session_id, licence_bytes)
        except Exception as exc:
            raise DrmError(
                "licence_rejected", f"Failed to parse Widevine licence: {type(exc).__name__}"
            ) from None

        keys: dict[str, str] = {}
        for key in cdm.get_keys(session_id):
            if getattr(key, "type", "") == "CONTENT":
                keys[key.kid.hex.lower()] = key.key.hex().lower()
        if not keys:
            raise DrmError("licence_rejected", "Widevine licence contained no CONTENT keys")
        return keys
    finally:
        cdm.close(session_id)


def acquire_playready_keys(
    cdm_path: Path,
    wrm_header: str,
    licence_callback: Callable[[bytes], bytes],
) -> dict[str, str]:
    """Acquire PlayReady content keys using `pyplayready` without logging licence or key material."""
    try:
        from pyplayready.cdm import Cdm
        from pyplayready.device import Device
        from pyplayready.system.pssh import PSSH
    except ImportError as exc:
        raise DrmError("cdm_invalid", "pyplayready is not installed in this environment") from exc

    try:
        device = Device.load(cdm_path)
        cdm = Cdm.from_device(device)
    except Exception as exc:
        raise DrmError("cdm_invalid", f"Failed to load PlayReady CDM: {type(exc).__name__}") from None

    session_id = cdm.open()
    try:
        pssh = PSSH(wrm_header)
        wrm = pssh.wrm_headers[0] if getattr(pssh, "wrm_headers", None) else wrm_header
        challenge = cdm.get_license_challenge(session_id, wrm)
        challenge_bytes = challenge.encode("utf-8") if isinstance(challenge, str) else bytes(challenge)
        try:
            licence_bytes = licence_callback(challenge_bytes)
        except Exception as exc:
            raise DrmError("licence_rejected", f"Licence callback failed: {type(exc).__name__}") from None
        if not licence_bytes:
            raise DrmError("licence_rejected", "Licence server returned an empty payload")
        try:
            cdm.parse_license(session_id, licence_bytes.decode("utf-8", errors="ignore"))
        except Exception as exc:
            raise DrmError(
                "licence_rejected", f"Failed to parse PlayReady licence: {type(exc).__name__}"
            ) from None

        keys: dict[str, str] = {}
        for key in cdm.get_keys(session_id):
            kid_val: Any = getattr(key, "key_id", None) or getattr(key, "kid", None)
            key_val: Any = getattr(key, "key", None)
            if kid_val is not None and key_val is not None:
                kid_hex = (
                    kid_val.hex if hasattr(kid_val, "hex") and not callable(kid_val.hex) else str(kid_val)
                )
                key_hex = key_val.hex() if isinstance(key_val, (bytes, bytearray)) else str(key_val)
                keys[str(kid_hex).replace("-", "").lower()] = key_hex.lower()
        if not keys:
            raise DrmError("licence_rejected", "PlayReady licence contained no content keys")
        return keys
    finally:
        cdm.close(session_id)


def build_decrypt_command(
    decryptor: DecryptorName,
    binary_path: str,
    encrypted_path: Path,
    output_path: Path,
    keys: Mapping[str, str],
    *,
    stream_type: Literal["video", "audio"] = "video",
) -> list[str]:
    """Build exact argv for `shaka-packager` 2.6.1 or Bento4 `mp4decrypt`."""
    if not keys:
        raise DrmError("decrypt_failed", "At least one KID:KEY pair is required for decryption")
    if decryptor == "shaka-packager":
        key_specs = [
            f"label={idx}:key_id={kid.lower().replace('-', '')}:key={key.lower()}"
            for idx, (kid, key) in enumerate(keys.items())
        ]
        return [
            binary_path,
            f"in={encrypted_path},stream={stream_type},output={output_path}",
            "--enable_raw_key_decryption",
            "--keys",
            ",".join(key_specs),
        ]
    if decryptor == "mp4decrypt":
        cmd = [binary_path]
        for kid, key in keys.items():
            cmd.extend(["--key", f"{kid.lower().replace('-', '')}:{key.lower()}"])
        cmd.extend([str(encrypted_path), str(output_path)])
        return cmd
    raise DrmError("unsupported_drm", f"Unsupported decryptor: {decryptor!r}")


def decrypt_cenc_file(
    encrypted_path: Path,
    output_path: Path,
    keys: Mapping[str, str],
    *,
    decryptor: DecryptorName = "shaka-packager",
    stream_type: Literal["video", "audio"] = "video",
) -> Path:
    """Decrypt a CENC-encrypted MP4 track atomically without exposing key material on error."""
    binary = shutil.which(decryptor)
    if binary is None:
        raise DrmError("decryptor_missing", f"Decryptor binary {decryptor!r} not found on PATH")

    output_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_out = output_path.with_suffix(".dec" + output_path.suffix)
    cmd = build_decrypt_command(decryptor, binary, encrypted_path, tmp_out, keys, stream_type=stream_type)
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=300)
        if proc.returncode != 0:
            # Never echo stderr verbatim in case a tool prints command flags containing content keys.
            raise DrmError("decrypt_failed", f"{decryptor} exited with status {proc.returncode}")
        tmp_out.replace(output_path)
    except BaseException:
        tmp_out.unlink(missing_ok=True)
        raise
    return output_path
