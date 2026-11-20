"""Private persistent storage for credentials, provider cookies, and CDM device material."""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
import re
import tempfile
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel

SecretKind = Literal["credentials", "cookies", "cdms"]
CdmFormat = Literal["wvd", "prd"]

_SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_MAX_CDM_BYTES = 512 * 1024
_MAX_COOKIE_BYTES = 512 * 1024
_MIN_CDM_BYTES = 16
_CDM_MAGIC: dict[CdmFormat, bytes] = {"wvd": b"WVD", "prd": b"PRDY"}


class SecretValidationError(ValueError):
    """Raised when a secret name, payload, or format fails boundary validation."""


class SecretNotFoundError(FileNotFoundError):
    """Raised when a requested secret does not exist."""


class SecretMetadata(BaseModel):
    """Safe metadata returned for stored secrets (never contains secret values)."""

    ref: str
    kind: SecretKind
    name: str
    format: str
    size_bytes: int
    sha256_prefix: str
    updated_at: str


def _validate_name(name: str) -> str:
    if not _SAFE_NAME_RE.match(name) or ".." in name:
        raise SecretValidationError(
            "Secret name must match ^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$ and contain no '..'"
        )
    return name


def _fsync_dir(directory: Path) -> None:
    if not hasattr(os, "O_RDONLY"):
        return
    try:
        fd = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _atomic_write_private(target: Path, data: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(target.parent, 0o700)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=target.parent,
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            os.chmod(tmp_path, 0o600)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
        _fsync_dir(target.parent)
    except BaseException:
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def _has_valid_cookie_row(content: str) -> bool:
    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        # Netscape cookie jar format has 7 tab-separated columns.
        parts = raw_line.split("\t")
        if len(parts) == 7 and parts[0].strip() and parts[5].strip():
            return True
    return False


def _metadata_for(kind: SecretKind, name: str, fmt: str, path: Path) -> SecretMetadata:
    data = path.read_bytes()
    st = path.stat()
    updated = datetime.fromtimestamp(st.st_mtime, tz=UTC).isoformat()
    return SecretMetadata(
        ref=f"secret://{kind}/{name}",
        kind=kind,
        name=name,
        format=fmt,
        size_bytes=len(data),
        sha256_prefix=hashlib.sha256(data).hexdigest()[:8],
        updated_at=updated,
    )


class SecretStore:
    """Write-only API secret store backed by 0600 files under `<config_dir>/secrets/`."""

    def __init__(self, root_dir: Path) -> None:
        self._root = root_dir
        self._lock = threading.Lock()

    @property
    def root_dir(self) -> Path:
        return self._root

    def _subdir(self, kind: SecretKind) -> Path:
        return self._root / kind

    def list_metadata(self) -> list[SecretMetadata]:
        """Return safe metadata for all stored credentials, cookies, and CDMs."""
        items: list[SecretMetadata] = []
        kinds: tuple[tuple[SecretKind, tuple[str, ...]], ...] = (
            ("credentials", (".json",)),
            ("cookies", (".txt",)),
            ("cdms", (".wvd", ".prd")),
        )
        with self._lock:
            for kind, exts in kinds:
                d = self._subdir(kind)
                if not d.is_dir():
                    continue
                for path in sorted(d.iterdir()):
                    if not path.is_file() or path.suffix not in exts:
                        continue
                    fmt = path.suffix.lstrip(".")
                    items.append(_metadata_for(kind, path.stem, fmt, path))
        return items

    def put_credential(
        self,
        name: str,
        *,
        value: str | None = None,
        username: str | None = None,
        password: str | None = None,
    ) -> SecretMetadata:
        """Store or replace a credential entry atomically with 0600 permissions."""
        safe = _validate_name(name)
        payload: dict[str, str] = {}
        if value is not None:
            if not value.strip():
                raise SecretValidationError("Credential value must not be blank")
            payload["value"] = value
        if username is not None:
            if not username.strip():
                raise SecretValidationError("Credential username must not be blank")
            payload["username"] = username
        if password is not None:
            if not password.strip():
                raise SecretValidationError("Credential password must not be blank")
            payload["password"] = password
        if not payload or ("username" in payload and "password" not in payload):
            raise SecretValidationError("Provide a non-empty 'value' or both 'username' and 'password'")

        encoded = (json.dumps(payload, sort_keys=True) + "\n").encode("utf-8")
        target = self._subdir("credentials") / f"{safe}.json"
        with self._lock:
            _atomic_write_private(target, encoded)
            return _metadata_for("credentials", safe, "json", target)

    def put_cookies(self, provider: str, content: str) -> SecretMetadata:
        """Validate and store a Netscape-format cookie file atomically with 0600 permissions."""
        safe = _validate_name(provider)
        encoded = content.encode("utf-8")
        if not encoded or len(encoded) > _MAX_COOKIE_BYTES:
            raise SecretValidationError("Cookie content must be non-empty and under 512 KiB")
        if not _has_valid_cookie_row(content):
            raise SecretValidationError(
                "Cookie upload must contain at least one valid 7-column Netscape cookie row"
            )
        target = self._subdir("cookies") / f"{safe}.txt"
        with self._lock:
            _atomic_write_private(target, encoded)
            return _metadata_for("cookies", safe, "txt", target)

    def put_cdm(self, name: str, fmt: CdmFormat, content_b64: str) -> SecretMetadata:
        """Decode, validate magic bytes, and store a Widevine (.wvd) or PlayReady (.prd) CDM."""
        safe = _validate_name(name)
        try:
            raw = base64.b64decode(content_b64, validate=True)
        except (binascii.Error, ValueError):
            raise SecretValidationError("CDM content must be valid base64") from None

        if len(raw) < _MIN_CDM_BYTES or len(raw) > _MAX_CDM_BYTES:
            raise SecretValidationError(
                f"CDM payload size must be between {_MIN_CDM_BYTES} and {_MAX_CDM_BYTES} bytes"
            )
        expected_magic = _CDM_MAGIC[fmt]
        if not raw.startswith(expected_magic):
            raise SecretValidationError(f"CDM payload does not match expected {fmt.upper()} header")

        cdm_dir = self._subdir("cdms")
        target = cdm_dir / f"{safe}.{fmt}"
        other_fmt: CdmFormat = "prd" if fmt == "wvd" else "wvd"
        other_target = cdm_dir / f"{safe}.{other_fmt}"
        with self._lock:
            _atomic_write_private(target, raw)
            if other_target.exists():
                other_target.unlink()
            return _metadata_for("cdms", safe, fmt, target)

    def delete(self, kind: SecretKind, name: str) -> None:
        """Delete a stored secret entry, raising SecretNotFoundError if absent."""
        safe = _validate_name(name)
        with self._lock:
            if kind == "credentials":
                candidates = [self._subdir("credentials") / f"{safe}.json"]
            elif kind == "cookies":
                candidates = [self._subdir("cookies") / f"{safe}.txt"]
            else:
                candidates = [self._subdir("cdms") / f"{safe}.wvd", self._subdir("cdms") / f"{safe}.prd"]
            removed = False
            for path in candidates:
                if path.is_file():
                    path.unlink()
                    removed = True
            if not removed:
                raise SecretNotFoundError(f"Secret not found: secret://{kind}/{safe}")

    # Internal runtime accessors (never exposed via HTTP routes).

    def read_credential(self, name: str) -> dict[str, Any]:
        safe = _validate_name(name)
        path = self._subdir("credentials") / f"{safe}.json"
        if not path.is_file():
            raise SecretNotFoundError(f"Credential not found: {safe}")
        loaded: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
        return loaded

    def read_cookies(self, provider: str) -> str:
        safe = _validate_name(provider)
        path = self._subdir("cookies") / f"{safe}.txt"
        if not path.is_file():
            raise SecretNotFoundError(f"Cookie jar not found: {safe}")
        return path.read_text(encoding="utf-8")

    def read_cdm(self, name: str) -> tuple[CdmFormat, bytes]:
        safe = _validate_name(name)
        for fmt in ("wvd", "prd"):
            path = self._subdir("cdms") / f"{safe}.{fmt}"
            if path.is_file():
                return fmt, path.read_bytes()
        raise SecretNotFoundError(f"CDM not found: {safe}")

    def cdm_path(self, name: str) -> tuple[CdmFormat, Path]:
        safe = _validate_name(name)
        for fmt in ("wvd", "prd"):
            path = self._subdir("cdms") / f"{safe}.{fmt}"
            if path.is_file():
                return fmt, path
        raise SecretNotFoundError(f"CDM not found: {safe}")
