"""Runtime environment settings and startup validation for DownStream."""

from __future__ import annotations

import hashlib
import hmac
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

VALID_LOG_LEVELS = frozenset({"critical", "error", "warning", "info", "debug", "trace"})


class StartupConfigError(ValueError):
    """Raised when required startup configuration is missing or invalid."""


def hash_secret(secret: str) -> bytes:
    """Return a SHA-256 digest of a UTF-8 secret for constant-time comparison."""
    return hashlib.sha256(secret.encode("utf-8")).digest()


def _validate_dir(name: str, raw_value: str) -> Path:
    stripped = raw_value.strip()
    if not stripped:
        raise StartupConfigError(f"{name} must not be blank")
    path = Path(stripped)
    if path.exists() and not path.is_dir():
        raise StartupConfigError(f"{name} exists but is not a directory: {path}")
    return path


@dataclass(frozen=True, slots=True)
class RuntimeSettings:
    """Validated process configuration for the DownStream API spine."""

    host: str
    port: int
    log_level: str
    data_dir: Path
    config_dir: Path
    downloads_dir: Path
    api_token_hash: bytes = field(repr=False)
    arr_api_key_hash: bytes | None = field(default=None, repr=False)

    @property
    def arr_key_configured(self) -> bool:
        """Whether a dedicated `*arr` API key is configured."""
        return self.arr_api_key_hash is not None

    @classmethod
    def from_env(cls) -> RuntimeSettings:
        """Load and validate settings from the current process environment."""
        return cls.from_mapping(os.environ)

    @classmethod
    def from_mapping(cls, mapping: Mapping[str, str]) -> RuntimeSettings:
        """Load and validate settings from a string mapping."""
        api_token = (mapping.get("DOWNSTREAM_API_TOKEN") or "").strip()
        if not api_token:
            raise StartupConfigError("DOWNSTREAM_API_TOKEN is required and must be a non-empty secret token")
        api_token_hash = hash_secret(api_token)

        raw_arr_key = (mapping.get("DOWNSTREAM_ARR_API_KEY") or "").strip()
        arr_api_key_hash: bytes | None = None
        if raw_arr_key:
            arr_api_key_hash = hash_secret(raw_arr_key)
            if hmac.compare_digest(api_token_hash, arr_api_key_hash):
                raise StartupConfigError("DOWNSTREAM_ARR_API_KEY must differ from DOWNSTREAM_API_TOKEN")

        host = (mapping.get("DOWNSTREAM_HOST") or "0.0.0.0").strip()
        if not host:
            raise StartupConfigError("DOWNSTREAM_HOST must not be blank")

        raw_port = (mapping.get("DOWNSTREAM_PORT") or "8788").strip()
        try:
            port = int(raw_port)
        except ValueError as exc:
            raise StartupConfigError(
                f"DOWNSTREAM_PORT must be an integer between 1 and 65535, got {raw_port!r}"
            ) from exc
        if not (1 <= port <= 65535):
            raise StartupConfigError(f"DOWNSTREAM_PORT must be an integer between 1 and 65535, got {port}")

        log_level = (mapping.get("DOWNSTREAM_LOG_LEVEL") or "info").strip().lower()
        if log_level not in VALID_LOG_LEVELS:
            allowed = ", ".join(sorted(VALID_LOG_LEVELS))
            raise StartupConfigError(f"DOWNSTREAM_LOG_LEVEL must be one of ({allowed}), got {log_level!r}")

        data_dir = _validate_dir("DOWNSTREAM_DATA_DIR", mapping.get("DOWNSTREAM_DATA_DIR") or "/data")
        config_dir = _validate_dir("DOWNSTREAM_CONFIG_DIR", mapping.get("DOWNSTREAM_CONFIG_DIR") or "/config")
        downloads_dir = _validate_dir(
            "DOWNSTREAM_DOWNLOADS_DIR", mapping.get("DOWNSTREAM_DOWNLOADS_DIR") or "/downloads"
        )

        return cls(
            host=host,
            port=port,
            log_level=log_level,
            data_dir=data_dir,
            config_dir=config_dir,
            downloads_dir=downloads_dir,
            api_token_hash=api_token_hash,
            arr_api_key_hash=arr_api_key_hash,
        )

    def validate_writable_runtime_dirs(self) -> None:
        """Fail visibly if configured state directories exist but cannot be written to."""
        for name, directory in (
            ("DOWNSTREAM_DATA_DIR", self.data_dir),
            ("DOWNSTREAM_CONFIG_DIR", self.config_dir),
        ):
            if directory.exists() and not os.access(directory, os.W_OK | os.X_OK):
                raise StartupConfigError(f"{name} is not writable: {directory}")
