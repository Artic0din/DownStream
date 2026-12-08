"""EmbeddedEngine: production in-process Engine adapter."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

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


class EmbeddedEngine:
    """Production in-process Engine adapter satisfying the :class:`Engine` Protocol."""

    def __init__(
        self,
        *,
        relay_stop: RelayStop | None = None,
        check_reload_topology: Callable[[Any], list[str]] | None = None,
        reload_serve_config: Callable[[], None] | None = None,
    ) -> None:
        self._runtime = EngineRuntime(
            relay_stop=relay_stop,
            check_reload_topology=check_reload_topology,
            reload_serve_config=reload_serve_config,
        )
        self._catalogue = EmbeddedCatalogue(self._runtime)
        self._jobs = EmbeddedJobs(self._runtime)
        self._auth = EmbeddedAuth(self._runtime)
        self._cdm = EmbeddedCdm(self._runtime)
        self._system = EmbeddedSystem(self._runtime)

    def configure_hooks(
        self,
        *,
        relay_stop: RelayStop | None = None,
        check_reload_topology: Callable[[Any], list[str]] | None = None,
        reload_serve_config: Callable[[], None] | None = None,
    ) -> None:
        """Bind server-level lifecycle hooks when the unified aiohttp app is assembled."""
        self._runtime.configure_hooks(
            relay_stop=relay_stop,
            check_reload_topology=check_reload_topology,
            reload_serve_config=reload_serve_config,
        )

    def invalidate_caches(self) -> None:
        """Invalidate Relay catalogue caches (e.g. after config file edits)."""
        self._runtime.invalidate_relay_cache()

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
