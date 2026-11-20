"""Reusable runtime spike helpers for adapter loading, same-PID hot reload, and YAML round-trips."""

from __future__ import annotations

import importlib
import os
import shutil
import stat
import sys
import tempfile
import threading
from collections.abc import Callable
from io import StringIO
from pathlib import Path
from typing import Any

from ruamel.yaml import YAML

_PATH_LOCKS_GUARD = threading.Lock()
_PATH_LOCKS: dict[Path, threading.Lock] = {}


def _lock_for_path(target: Path) -> threading.Lock:
    with _PATH_LOCKS_GUARD:
        lock = _PATH_LOCKS.get(target)
        if lock is None:
            lock = threading.Lock()
            _PATH_LOCKS[target] = lock
        return lock


def _module_is_under(module: Any, root: Path) -> bool:
    mod_file = getattr(module, "__file__", None)
    if not mod_file:
        return False
    try:
        Path(mod_file).resolve().relative_to(root)
    except ValueError:
        return False
    return True


def _module_is_direct_child_of(module: Any, root: Path) -> bool:
    mod_file = getattr(module, "__file__", None)
    if not mod_file:
        return False
    try:
        rel = Path(mod_file).resolve().relative_to(root)
    except ValueError:
        return False
    return len(rel.parts) == 1


def load_adapter_module(services_dir: Path, tag: str) -> tuple[Any, dict[str, Any]]:
    """Import an external adapter package (`<tag>/__init__.py`) and its optional `config.yaml`.

    Raises `RuntimeError` if `tag` is already cached in `sys.modules` from a different directory
    or resolves outside `services_dir`, preventing mismatched adapter code and configuration.
    """
    services_root = services_dir.resolve()
    existing = sys.modules.get(tag)
    if existing is not None and not _module_is_under(existing, services_root):
        raise RuntimeError(
            f"Adapter {tag!r} is already loaded from {getattr(existing, '__file__', None)!r}, "
            f"not under {services_root}"
        )

    services_str = str(services_root)
    if services_str not in sys.path:
        sys.path.insert(0, services_str)
    importlib.invalidate_caches()
    module = importlib.import_module(tag)
    if not _module_is_under(module, services_root):
        raise RuntimeError(
            f"Imported adapter {tag!r} resolved to {getattr(module, '__file__', None)!r}, "
            f"outside {services_root}"
        )

    cfg_path = services_root / tag / "config.yaml"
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
    """Evict an adapter package, root shared helpers, and `__pycache__`, then re-import in-process.

    Clearing `__pycache__` (without suppressing cleanup errors) ensures same-second, same-size
    edits cannot silently load stale `.pyc` bytecode under CPython's 1-second mtime granularity.
    """
    services_root = services_dir.resolve()
    prefix = f"{tag}."
    for mod_name in list(sys.modules):
        mod = sys.modules.get(mod_name)
        if (
            mod_name == tag
            or mod_name.startswith(prefix)
            or (mod is not None and _module_is_direct_child_of(mod, services_root))
        ):
            del sys.modules[mod_name]

    root_pycache = services_root / "__pycache__"
    if root_pycache.exists():
        shutil.rmtree(root_pycache)

    pkg_dir = services_root / tag
    if pkg_dir.is_dir():
        for pycache in list(pkg_dir.rglob("__pycache__")):
            if pycache.exists():
                shutil.rmtree(pycache)

    importlib.invalidate_caches()
    return load_adapter_module(services_root, tag)


def evict_adapter(services_dir: Path, tag: str, *, remove_path: bool = False) -> None:
    """Remove an adapter package from `sys.modules` and optionally its root from `sys.path`.

    `remove_path` defaults to `False` so evicting one adapter does not break sibling adapters
    loaded from the same `services_dir`.
    """
    prefix = f"{tag}."
    for mod_name in [name for name in list(sys.modules) if name == tag or name.startswith(prefix)]:
        del sys.modules[mod_name]
    if remove_path:
        for candidate in (str(services_dir), str(services_dir.resolve())):
            while candidate in sys.path:
                sys.path.remove(candidate)


def _fsync_directory(directory: Path) -> None:
    if not hasattr(os, "O_RDONLY"):
        return
    try:
        dir_fd = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def update_yaml_preserving(
    path: Path,
    updates: dict[str, Any],
    *,
    validator: Callable[[dict[str, Any]], None] | None = None,
) -> None:
    """Apply nested mapping updates while preserving comments, quotes, symlinks, and key order.

    Serializes in-process writes per resolved target path, fsyncs both the staged file and its
    parent directory after `os.replace`, and preserves POSIX file permissions.
    """
    target_path = path.resolve()
    lock = _lock_for_path(target_path)

    with lock:
        yaml = YAML(typ="rt")
        yaml.preserve_quotes = True
        yaml.width = 4096

        raw = target_path.read_text(encoding="utf-8")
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
        if validator is not None:
            validator(data)

        buf = StringIO()
        yaml.dump(data, buf)
        rendered = buf.getvalue()
        orig_mode = stat.S_IMODE(target_path.stat().st_mode)
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=target_path.parent,
                prefix=f".{target_path.name}.",
                suffix=".tmp",
                delete=False,
            ) as handle:
                tmp_path = Path(handle.name)
                handle.write(rendered)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(tmp_path, orig_mode)
            os.replace(tmp_path, target_path)
            _fsync_directory(target_path.parent)
        except BaseException:
            if tmp_path is not None and tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
            raise
