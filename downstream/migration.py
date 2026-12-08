"""Allowlisted non-destructive migration module for legacy config, env vars, and exports.

All legacy reads are strictly non-destructive: original files and folders are left
untouched on disk so rollback to the legacy stack remains safe.
"""

from __future__ import annotations

import copy
import logging
import os
import sys
from pathlib import Path
from typing import Any

from platformdirs import PlatformDirs

log = logging.getLogger("downstream.migration")

# mediaexport.from_unshackle_v2() stores legacy v2 extension metadata under this key.
LEGACY_EXPORT_EXTENSION_KEY = "x-unshackle"
LEGACY_ENGINE_CONFIG_FILENAME = "unshackle.yaml"


def is_legacy_engine_config(path: Path) -> bool:
    """Return True when ``path`` refers to the legacy engine YAML filename."""
    return path.name == LEGACY_ENGINE_CONFIG_FILENAME


LEGACY_ENV_ALIASES: dict[str, tuple[str, ...]] = {
    "DOWNSTREAM_CONFIG_DIR": ("UNSHACKLE_CONFIG_DIR", "UNSHACKLE_CONFIG"),
    "DOWNSTREAM_DATA_DIR": ("UNSHACKLE_DATA_DIR", "UNSHACKLARR_DATA"),
    "DOWNSTREAM_DATA": ("DOWNSTREAM_DATA_DIR", "UNSHACKLARR_DATA", "UNSHACKLE_DATA_DIR"),
    "DOWNSTREAM_SERVICES_DIR": ("UNSHACKLE_SERVICES_DIR",),
    "DOWNSTREAM_DOWNLOADS": ("UNSHACKLE_DOWNLOADS",),
    "DOWNSTREAM_TEMP_DIR": ("UNSHACKLE_TEMP_DIR",),
}

DEPRECATED_ENV_VARS: tuple[str, ...] = (
    "UNSHACKLE_URL",
    "UNSHACKLE_API_KEY",
    "DOWNSTREAM_DL_URL",
    "DOWNSTREAM_DL_API_KEY",
)

LEGACY_WEB_SETTING_KEYS: frozenset[str] = frozenset(
    {
        "downloader_mode",
        "downloader_url",
        "downloader_api_key",
        "downloader_command",
        "backends",
    }
)

_warned_deprecated: set[str] = set()


def resolve_env(canonical: str, default: str = "") -> str:
    """Return canonical env var value if set, else the first set allowlisted legacy alias, else default."""
    if value := os.environ.get(canonical):
        return value
    for alias in LEGACY_ENV_ALIASES.get(canonical, ()):
        if value := os.environ.get(alias):
            return value
    return default


def warn_deprecated_env() -> list[str]:
    """Log a one-time notice for deprecated remote-hop env vars that are ignored in single-process mode."""
    found: list[str] = []
    for name in DEPRECATED_ENV_VARS:
        if os.environ.get(name):
            found.append(name)
            if name not in _warned_deprecated:
                _warned_deprecated.add(name)
                log.info(
                    "Environment variable %s is ignored in single-process DownStream (engine runs in-process).",
                    name,
                )
    return found


def legacy_engine_config_path(explicit_dir: Path | None = None) -> Path | None:
    """Locate a legacy unshackle.yaml read-only fallback without moving or modifying it."""
    if explicit_dir is not None:
        candidate = explicit_dir / "unshackle.yaml"
        return candidate if candidate.is_file() else None
    legacy_dirs = PlatformDirs("unshackle", False)
    candidate = Path(legacy_dirs.user_config_path) / "unshackle.yaml"
    return candidate if candidate.is_file() else None


def legacy_web_config_path() -> Path | None:
    """Locate a legacy Unshacklarr config.yaml read-only fallback without modifying it."""
    if os.name == "nt":
        base = Path(os.environ.get("APPDATA", Path.home())) / "Unshacklarr"
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support" / "Unshacklarr"
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "unshacklarr"
    candidate = base / "config.yaml"
    return candidate if candidate.is_file() else None


def strip_legacy_web_keys(data: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of web config/backup dict with obsolete multi-backend/subprocess keys removed."""
    cleaned = copy.deepcopy(data)
    settings = cleaned.get("settings")
    if isinstance(settings, dict):
        for key in LEGACY_WEB_SETTING_KEYS:
            settings.pop(key, None)
    service_defaults = cleaned.get("service_defaults")
    if isinstance(service_defaults, dict):
        for entry in service_defaults.values():
            if isinstance(entry, dict):
                entry.pop("backend", None)
    return cleaned
