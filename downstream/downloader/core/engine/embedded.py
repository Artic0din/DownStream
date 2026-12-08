"""EmbeddedEngine: production in-process Engine adapter."""

from __future__ import annotations

import logging
import threading
from typing import TYPE_CHECKING, Any

from downstream.downloader.core.api.handlers import RelayStop
from downstream.downloader.core.engine._auth import EmbeddedAuth
from downstream.downloader.core.engine._catalogue import EmbeddedCatalogue
from downstream.downloader.core.engine._cdm import EmbeddedCdm
from downstream.downloader.core.engine._jobs import EmbeddedJobs
from downstream.downloader.core.engine._system import EmbeddedSystem
from downstream.downloader.core.engine.runtime import EngineRuntime
from downstream.downloader.core.engine.types import (
    AuthOperations,
    CatalogueOperations,
    CdmOperations,
    Engine,
    JobOperations,
    SystemOperations,
)

if TYPE_CHECKING:
    from downstream.downloader.core.server_runtime import ServerRuntime

log = logging.getLogger(__name__)


class EmbeddedEngine:
    """Production in-process Engine adapter satisfying the :class:`Engine` Protocol."""

    def __init__(
        self,
        *,
        relay_stop: RelayStop | None = None,
        server_runtime: ServerRuntime | None = None,
    ) -> None:
        self._runtime = EngineRuntime(
            relay_stop=relay_stop,
            server_runtime=server_runtime,
        )
        self._reload_lock = threading.Lock()
        self._catalogue = EmbeddedCatalogue(self._runtime)
        self._jobs = EmbeddedJobs(self._runtime)
        self._auth = EmbeddedAuth(self._runtime)
        self._cdm = EmbeddedCdm(self._runtime)
        self._system = EmbeddedSystem(self._runtime)

    def configure_hooks(
        self,
        *,
        relay_stop: RelayStop | None = None,
        server_runtime: ServerRuntime | None = None,
    ) -> None:
        """Bind server-level runtime hooks when an aiohttp server is assembled."""
        self._runtime.configure_hooks(
            relay_stop=relay_stop,
            server_runtime=server_runtime,
        )

    def invalidate_caches(self) -> None:
        """Invalidate Relay catalogue caches (e.g. after config file edits)."""
        self._runtime.invalidate_relay_cache()

    def reload_config(self, config_path: Any = None, *, loop: Any = None) -> bool:
        """Reload core_config_module.config from disk in-process without tearing down active downloads (#127)."""
        from contextlib import suppress
        from pathlib import Path

        from downstream.downloader.core import config as core_config_module
        from downstream.downloader.core.api import handlers
        from downstream.downloader.core.api.key_policy import invalidate_internal_policy
        from downstream.downloader.core.proxies.proxy import CATALOGUES

        with self._reload_lock:
            canonical_path = core_config_module.get_config_path()
            active_path = core_config_module.config_path or canonical_path
            cfg_path = Path(config_path) if config_path else active_path
            if (
                config_path is not None
                and active_path is not None
                and active_path.is_file()
                and cfg_path is not None
                and cfg_path.parent.resolve() != active_path.parent.resolve()
                and (canonical_path is None or cfg_path.resolve() != canonical_path.resolve())
            ):
                self._runtime.invalidate_relay_cache()
                return False
            reloaded = None
            if cfg_path and cfg_path.is_file():
                try:
                    reloaded = core_config_module.Config.from_yaml(cfg_path)
                except (Exception, SystemExit) as exc:
                    log.warning("In-process config reload failed for %s: %s", cfg_path, exc)
                    self._runtime.invalidate_relay_cache()
                    return False
            if reloaded is not None:
                # Topology changes (serve / directories) need a restart so parent and worker yaml_text never diverge.
                import yaml

                old_raw = (
                    yaml.safe_load(old_txt)
                    if isinstance(old_txt := getattr(core_config_module.config, "yaml_text", None), str) and old_txt
                    else None
                )
                new_raw = (
                    yaml.safe_load(new_txt)
                    if isinstance(new_txt := getattr(reloaded, "yaml_text", None), str) and new_txt
                    else None
                )
                if isinstance(old_raw, dict) and isinstance(new_raw, dict):
                    serve_changed = old_raw.get("serve") != new_raw.get("serve")
                    dirs_changed = old_raw.get("directories") != new_raw.get("directories")
                else:
                    old_dirs = getattr(core_config_module.config, "directories", None)
                    new_dirs = getattr(reloaded, "directories", None)
                    dirs_changed = (vars(old_dirs) if hasattr(old_dirs, "__dict__") else old_dirs) != (
                        vars(new_dirs) if hasattr(new_dirs, "__dict__") else new_dirs
                    )
                    serve_changed = getattr(reloaded, "serve", None) != getattr(
                        core_config_module.config, "serve", None
                    )
                if serve_changed or dirs_changed:
                    self._runtime.invalidate_relay_cache()
                    return False
                # Keep runtime-populated serve fields (e.g. devices / playready_devices) intact across hot reloads.
                if hasattr(core_config_module.config, "serve"):
                    reloaded.serve = core_config_module.config.serve
                core_config_module.config.__dict__.update(reloaded.__dict__)
                core_config_module.config_path = cfg_path
                core_config_module.config_load_error = None
            CATALOGUES.clear()
            invalidate_internal_policy()
            self._runtime.invalidate_relay_cache()
            self._runtime.proxy_refused = ""
            if loop is not None and getattr(loop, "is_running", lambda: False)():
                with suppress(Exception):
                    loop.call_soon_threadsafe(handlers.reset_remote_pool)
            else:
                with suppress(Exception):
                    handlers.reset_remote_pool()
            return reloaded is not None

    @property
    def runtime(self) -> EngineRuntime:
        return self._runtime

    @property
    def catalogue(self) -> CatalogueOperations:
        return self._catalogue

    @property
    def jobs(self) -> JobOperations:
        return self._jobs

    @property
    def auth(self) -> AuthOperations:
        return self._auth

    @property
    def cdm(self) -> CdmOperations:
        return self._cdm

    @property
    def system(self) -> SystemOperations:
        return self._system

    async def close(self) -> None:
        self._runtime.invalidate_relay_cache()


_default_engine: Engine | None = None


def get_default_engine() -> Engine:
    """Return the process-wide Engine instance, creating an EmbeddedEngine lazily."""
    global _default_engine
    if _default_engine is None:
        _default_engine = EmbeddedEngine()
    return _default_engine


def set_default_engine(engine: Engine | None) -> Engine | None:
    """Replace the process-wide Engine (used by server startup and tests); returns previous Engine."""
    global _default_engine
    prev = _default_engine
    _default_engine = engine
    return prev
