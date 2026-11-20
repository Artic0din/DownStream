"""Safe file-backed YAML configuration store preserving comments, key order, and quotes."""

from __future__ import annotations

import hashlib
import os
import stat
import tempfile
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from io import StringIO
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap
from ruamel.yaml.error import YAMLError

_SECRET_KEY_TOKENS = (
    "secret",
    "password",
    "passwd",
    "token",
    "api_key",
    "apikey",
    "cookie",
    "private_key",
    "passphrase",
    "credential",
)
_SECRET_REF_PREFIX = "secret://"
_MASKED_INLINE_SECRET = "<redacted:use-secret-ref>"

_LOCKS_GUARD = threading.Lock()
_PATH_LOCKS: dict[Path, threading.Lock] = {}


def _lock_for(target: Path) -> threading.Lock:
    with _LOCKS_GUARD:
        lock = _PATH_LOCKS.get(target)
        if lock is None:
            lock = threading.Lock()
            _PATH_LOCKS[target] = lock
        return lock


class ConfigConflictError(RuntimeError):
    """Raised when the config file changed externally since it was loaded."""


class ConfigValidationError(ValueError):
    """Raised when config YAML syntax, schema validation, or secret-ref rules fail."""


class DownloadsConfig(BaseModel):
    """Download worker and language defaults."""

    model_config = ConfigDict(extra="allow")

    workers: int = Field(default=8, ge=1, le=64)
    min_free_gb: float = Field(default=5.0, ge=0.0)
    lang: str = Field(default="en", min_length=1)


class SchedulerConfig(BaseModel):
    """Background sync schedule settings (disabled by default until cutover)."""

    model_config = ConfigDict(extra="allow")

    enabled: bool = Field(default=False)
    sync_every_hours: int = Field(default=6, ge=1, le=168)
    default_timezone: str = Field(default="Australia/Melbourne", min_length=1)
    default_release_time: str = Field(default="06:00", min_length=4)
    series_rules: dict[str, Any] = Field(default_factory=dict)


class DirectoriesConfig(BaseModel):
    """Configured runtime directories inside the container."""

    model_config = ConfigDict(extra="allow")

    services: str = Field(default="/config/services", min_length=1)
    downloads: str = Field(default="/downloads", min_length=1)


class AdapterConfig(BaseModel):
    """Per-service adapter configuration (secret references only)."""

    model_config = ConfigDict(extra="allow")

    enabled: bool = Field(default=True)
    profile: str = Field(default="default", min_length=1)
    cookie_ref: str | None = Field(default=None)
    options: dict[str, Any] = Field(default_factory=dict)


class DrmConfig(BaseModel):
    """Retained CDM, remote CDM, decryptor, and SQLite vault settings (secret refs only)."""

    model_config = ConfigDict(extra="allow")

    default_cdm_ref: str | None = Field(default=None)
    service_cdm_refs: dict[str, str] = Field(default_factory=dict)
    remote_cdm_url: str | None = Field(default=None)
    remote_cdm_secret_ref: str | None = Field(default=None)
    decryptor: Literal["shaka-packager", "mp4decrypt"] = Field(default="shaka-packager")
    key_vault_path: str = Field(default="/data/key_vault.db", min_length=1)


class PipelineConfig(BaseModel):
    """Retained media pipeline settings (DASH/HLS, resume, subtitles, HDR, naming, proxies)."""

    model_config = ConfigDict(extra="allow")

    segment_workers: int = Field(default=8, ge=1, le=64)
    max_retries: int = Field(default=3, ge=0, le=20)
    subtitle_format: Literal["srt", "vtt"] = Field(default="srt")
    container: Literal["mkv", "mp4"] = Field(default="mkv")
    preserve_hdr_metadata: bool = Field(default=True)
    default_proxy: str | None = Field(default=None)
    service_proxies: dict[str, str] = Field(default_factory=dict)


class QueueConfig(BaseModel):
    """Job queue concurrency, retry, and persistence settings."""

    model_config = ConfigDict(extra="allow")

    max_concurrent_jobs: int = Field(default=2, ge=1, le=16)
    retry_limit: int = Field(default=3, ge=0, le=20)
    db_path: str = Field(default="/data/jobs.db", min_length=1)


class AdapterReloadConfig(BaseModel):
    """Same-PID adapter hot-reload settings."""

    model_config = ConfigDict(extra="allow")

    enabled: bool = Field(default=True)
    reload_shared_helpers: bool = Field(default=True)
    clear_pycache: bool = Field(default=True)


class SonarrConfig(BaseModel):
    """Verified Sonarr v5/v3 client and mount-path mapping settings (secret ref only)."""

    model_config = ConfigDict(extra="allow")

    enabled: bool = Field(default=False)
    url: str | None = Field(default=None)
    api_key_ref: str | None = Field(default=None)
    api_version: Literal["v5", "v3"] = Field(default="v5")
    timeout_seconds: float = Field(default=60.0, ge=5.0, le=300.0)
    local_downloads_root: str = Field(default="/downloads", min_length=1)
    remote_downloads_root: str = Field(default="/downloads", min_length=1)


class NumberingConfig(BaseModel):
    """Shared episode numbering correction settings (`AUTO-06`)."""

    model_config = ConfigDict(extra="allow")

    enabled: bool = Field(default=True)
    default_join_parts: bool = Field(default=False)
    series_overrides: dict[str, Any] = Field(default_factory=dict)


class RadarrConfig(BaseModel):
    """Verified Radarr v3 client and mount-path mapping settings (secret ref only)."""

    model_config = ConfigDict(extra="allow")

    enabled: bool = Field(default=False)
    url: str | None = Field(default=None)
    api_key_ref: str | None = Field(default=None)
    api_version: Literal["v3"] = Field(default="v3")
    timeout_seconds: float = Field(default=30.0, ge=5.0, le=300.0)
    local_downloads_root: str = Field(default="/downloads", min_length=1)
    remote_downloads_root: str = Field(default="/downloads", min_length=1)


class IndexerConfig(BaseModel):
    """Newznab indexer settings (RSS cache + explicit adapter searches)."""

    model_config = ConfigDict(extra="allow")

    enabled: bool = Field(default=True)
    default_quality: str = Field(default="1080p", min_length=1)
    rss_cache_limit: int = Field(default=200, ge=1, le=2000)


class DownloadClientConfig(BaseModel):
    """SABnzbd download-client emulation settings."""

    model_config = ConfigDict(extra="allow")

    enabled: bool = Field(default=True)
    tv_category: str = Field(default="tv", min_length=1)
    movie_category: str = Field(default="movies", min_length=1)
    complete_dir: str = Field(default="/downloads/complete", min_length=1)


class AppConfig(BaseModel):
    """Typed DownStream configuration schema; unrelated keys survive edits untouched."""

    model_config = ConfigDict(extra="allow")

    tag: str = Field(default="NOGRP", min_length=1)
    downloads: DownloadsConfig = Field(default_factory=DownloadsConfig)
    scheduler: SchedulerConfig = Field(default_factory=SchedulerConfig)
    directories: DirectoriesConfig = Field(default_factory=DirectoriesConfig)
    drm: DrmConfig = Field(default_factory=DrmConfig)
    pipeline: PipelineConfig = Field(default_factory=PipelineConfig)
    queue: QueueConfig = Field(default_factory=QueueConfig)
    adapter_reload: AdapterReloadConfig = Field(default_factory=AdapterReloadConfig)
    sonarr: SonarrConfig = Field(default_factory=SonarrConfig)
    numbering: NumberingConfig = Field(default_factory=NumberingConfig)
    radarr: RadarrConfig = Field(default_factory=RadarrConfig)
    indexer: IndexerConfig = Field(default_factory=IndexerConfig)
    download_client: DownloadClientConfig = Field(default_factory=DownloadClientConfig)
    adapters: dict[str, AdapterConfig] = Field(default_factory=dict)
    secret_refs: dict[str, str] = Field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ConfigSnapshot:
    """Versioned, secret-safe snapshot of the file-backed configuration."""

    version: str
    config: dict[str, Any]


def _is_secret_key(key: str) -> bool:
    lowered = key.lower()
    if lowered == "secret_refs":
        return False
    return any(tok in lowered for tok in _SECRET_KEY_TOKENS)


def _is_valid_secret_ref(value: Any) -> bool:
    return (
        isinstance(value, str)
        and value.startswith(_SECRET_REF_PREFIX)
        and len(value) > len(_SECRET_REF_PREFIX)
    )


def _reject_inline_secrets(mapping: Mapping[str, Any], prefix: str = "") -> None:
    for key, value in mapping.items():
        field_path = f"{prefix}.{key}" if prefix else str(key)
        if key == "secret_refs":
            if not isinstance(value, Mapping):
                raise ConfigValidationError("secret_refs must be a mapping of names to secret:// references")
            for ref_name, ref_val in value.items():
                if not _is_valid_secret_ref(ref_val):
                    raise ConfigValidationError(
                        f"secret_refs.{ref_name} must be a secret:// reference (inline secret rejected)"
                    )
            continue
        if _is_secret_key(str(key)):
            if value is not None and value != "" and not _is_valid_secret_ref(value):
                raise ConfigValidationError(
                    f"Inline secret rejected for '{field_path}'; store secrets via the credentials store "
                    "and reference them with secret://..."
                )
        elif isinstance(value, Mapping):
            _reject_inline_secrets(value, field_path)
        elif isinstance(value, list):
            for idx, item in enumerate(value):
                if isinstance(item, Mapping):
                    _reject_inline_secrets(item, f"{field_path}[{idx}]")


def _mask_mapping(mapping: Mapping[str, Any]) -> dict[str, Any]:
    masked: dict[str, Any] = {}
    for key, value in mapping.items():
        key_str = str(key)
        if _is_secret_key(key_str) and value not in (None, "") and not _is_valid_secret_ref(value):
            masked[key_str] = _MASKED_INLINE_SECRET
        else:
            masked[key_str] = _mask_inline_secrets(value)
    return masked


def _mask_inline_secrets(obj: Any) -> Any:
    if isinstance(obj, Mapping):
        return _mask_mapping(obj)
    if isinstance(obj, list):
        return [_mask_inline_secrets(item) for item in obj]
    return obj


def _to_plain_dict(obj: Any) -> Any:
    if isinstance(obj, Mapping):
        return {str(k): _to_plain_dict(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_to_plain_dict(v) for v in obj]
    return obj


def _make_yaml() -> YAML:
    yaml = YAML(typ="rt")
    yaml.preserve_quotes = True
    yaml.width = 4096
    return yaml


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


def _atomic_write_text(target: Path, content: str, mode: int) -> None:
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=target.parent,
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, target)
        _fsync_dir(target.parent)
    except BaseException:
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def _apply_patch(target: CommentedMap, patch: Mapping[str, Any]) -> None:
    for key, value in patch.items():
        if isinstance(value, Mapping) and isinstance(target.get(key), Mapping):
            _apply_patch(target[key], value)
        else:
            target[key] = value


def _validate_document(doc: Mapping[str, Any]) -> dict[str, Any]:
    plain = _to_plain_dict(doc)
    try:
        validated = AppConfig.model_validate(plain)
    except ValidationError as exc:
        # Format field locations and messages only; never echo raw input values.
        parts = [f"{'.'.join(str(p) for p in err['loc'])}: {err['msg']}" for err in exc.errors()]
        raise ConfigValidationError("; ".join(parts)) from None
    return _mask_mapping(validated.model_dump())


class ConfigStore:
    """File-backed YAML config store with optimistic locking, backups, and secret redaction."""

    def __init__(self, path: Path) -> None:
        self._path = path

    @property
    def path(self) -> Path:
        return self._path

    def schema(self) -> dict[str, Any]:
        """Return the JSON Schema for the typed application configuration."""
        return AppConfig.model_json_schema()

    def _read_raw_locked(self, target: Path) -> tuple[str, str, CommentedMap]:
        if not target.exists():
            raw_bytes = b""
            version = hashlib.sha256(raw_bytes).hexdigest()
            return version, "", CommentedMap()

        raw_bytes = target.read_bytes()
        version = hashlib.sha256(raw_bytes).hexdigest()
        try:
            raw_text = raw_bytes.decode("utf-8")
        except UnicodeDecodeError:
            raise ConfigValidationError("Configuration file is not valid UTF-8") from None
        yaml = _make_yaml()
        try:
            loaded = yaml.load(raw_text)
        except YAMLError as exc:
            mark = getattr(exc, "problem_mark", None)
            loc = f" at line {mark.line + 1}, column {mark.column + 1}" if mark is not None else ""
            problem = getattr(exc, "problem", "invalid YAML syntax")
            raise ConfigValidationError(f"YAML parse error{loc}: {problem}") from None

        if loaded is None:
            return version, raw_text, CommentedMap()
        if not isinstance(loaded, CommentedMap):
            raise ConfigValidationError("Top-level configuration YAML must be a mapping")
        return version, raw_text, loaded

    def load(self) -> ConfigSnapshot:
        """Read and validate the current config file from disk, masking any inline secrets."""
        target = self._path.resolve()
        with _lock_for(target):
            version, _, doc = self._read_raw_locked(target)
            sanitized = _validate_document(doc)
            return ConfigSnapshot(version=version, config=sanitized)

    def update(self, expected_version: str, updates: Mapping[str, Any]) -> ConfigSnapshot:
        """Apply a partial nested update atomically if the file has not changed externally."""
        _reject_inline_secrets(updates)
        target = self._path.resolve()
        target.parent.mkdir(parents=True, exist_ok=True)

        with _lock_for(target):
            current_version, current_text, doc = self._read_raw_locked(target)
            if expected_version != current_version:
                raise ConfigConflictError(
                    "Configuration file changed externally since it was loaded; reload and retry"
                )

            _apply_patch(doc, updates)
            sanitized = _validate_document(doc)

            buf = StringIO()
            _make_yaml().dump(doc, buf)
            rendered = buf.getvalue()
            mode = stat.S_IMODE(target.stat().st_mode) if target.exists() else 0o600

            if target.exists():
                backup_path = target.with_suffix(target.suffix + ".bak")
                _atomic_write_text(backup_path, current_text, mode)

            _atomic_write_text(target, rendered, mode)
            new_version = hashlib.sha256(rendered.encode("utf-8")).hexdigest()
            return ConfigSnapshot(version=new_version, config=sanitized)
