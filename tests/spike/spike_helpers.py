"""Reusable runtime spike helpers for adapter loading, same-PID hot reload, and YAML round-trips."""

from __future__ import annotations

import importlib
import os
import shutil
import stat
import sys
import tempfile
from io import StringIO
from pathlib import Path
from typing import Any

from ruamel.yaml import YAML


def load_adapter_module(services_dir: Path, tag: str) -> tuple[Any, dict[str, Any]]:
    """Import an external adapter package (`<tag>/__init__.py`) and its optional `config.yaml`."""
    services_str = str(services_dir)
    if services_str not in sys.path:
        sys.path.insert(0, services_str)
    importlib.invalidate_caches()
    module = importlib.import_module(tag)
    cfg_path = services_dir / tag / "config.yaml"
    cfg: dict[str, Any] = {}
    if cfg_path.exists():
        safe_yaml = YAML(typ="safe")
        loaded = safe_yaml.load(cfg_path.read_text(encoding="utf-8"))
        if loaded is not None:
            if not isinstance(loaded, dict):
                raise ValueError(f"Adapter config must be a YAML mapping: {cfg_path}")
            cfg = loaded
    return module, cfg


def hot_reload_adapter(services_dir: Path, tag: str) -> tuple[Any, dict[str, Any]]:
    """Evict an adapter package, all submodules, and `__pycache__`, then re-import in the same PID.

    Clearing `__pycache__` is required so same-second, same-size edits do not load stale `.pyc`
    bytecode under CPython's 1-second mtime granularity.
    """
    prefix = f"{tag}."
    for mod_name in [name for name in list(sys.modules) if name == tag or name.startswith(prefix)]:
        del sys.modules[mod_name]
    pkg_dir = services_dir / tag
    if pkg_dir.is_dir():
        for pycache in pkg_dir.rglob("__pycache__"):
            shutil.rmtree(pycache, ignore_errors=True)
    importlib.invalidate_caches()
    return load_adapter_module(services_dir, tag)


def evict_adapter(services_dir: Path, tag: str, *, remove_path: bool = False) -> None:
    """Remove an adapter package from `sys.modules` and optionally its root from `sys.path`.

    `remove_path` defaults to `False` so evicting one adapter does not break sibling adapters
    loaded from the same `services_dir`.
    """
    prefix = f"{tag}."
    for mod_name in [name for name in list(sys.modules) if name == tag or name.startswith(prefix)]:
        del sys.modules[mod_name]
    if remove_path:
        services_str = str(services_dir)
        if services_str in sys.path:
            sys.path.remove(services_str)


def update_yaml_preserving(path: Path, updates: dict[str, Any]) -> None:
    """Apply nested mapping updates while preserving comments, quotes, and key order atomically."""
    yaml = YAML(typ="rt")
    yaml.preserve_quotes = True
    yaml.width = 4096

    raw = path.read_text(encoding="utf-8")
    data = yaml.load(raw)
    if not isinstance(data, dict):
        raise ValueError("Top-level YAML document must be a mapping")

    dl_updates = updates.get("dl")
    if isinstance(dl_updates, dict) and "workers" in dl_updates:
        workers = dl_updates["workers"]
        if not isinstance(workers, int) or isinstance(workers, bool) or workers < 1:
            raise ValueError(f"dl.workers must be a positive integer, got {workers!r}")

    def apply_patch(target: dict[str, Any], patch_map: dict[str, Any]) -> None:
        for key, value in patch_map.items():
            if isinstance(value, dict) and isinstance(target.get(key), dict):
                apply_patch(target[key], value)
            else:
                target[key] = value

    apply_patch(data, updates)

    buf = StringIO()
    yaml.dump(data, buf)
    rendered = buf.getvalue()
    orig_mode = stat.S_IMODE(path.stat().st_mode)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(rendered)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_path, orig_mode)
        os.replace(tmp_path, path)
    except BaseException:
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise
