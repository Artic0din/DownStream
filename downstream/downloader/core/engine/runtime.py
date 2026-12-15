"""Shared internal runtime state and single execution gate for EmbeddedEngine."""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, TypeVar

from downstream.downloader.core import config as core_config_module
from downstream.downloader.core.api.errors import EngineError, categorize_exception
from downstream.downloader.core.api.key_policy import KeyPolicy
from downstream.downloader.core.api.relay_pool import RelayStop
from downstream.downloader.core.engine.types import RelayServices
from downstream.downloader.core.remote_protocol import APIErrorCode

if TYPE_CHECKING:
    from downstream.downloader.core.server_runtime import ServerRuntime

log = logging.getLogger("downstream.engine")

T = TypeVar("T")

PROXY_HINT = "DownStream's proxy setting was refused: check proxy_providers and proxy settings in downstream.yaml."


class EngineRuntime:
    """Internal runtime state and unified execution gate shared by the five Engine sub-modules.

    Every EmbeddedEngine operation funnels through :meth:`run`, giving one place for:
    - startup config-load-error gating,
    - default ``KeyPolicy.internal()`` resolution (zero per-call disk scans),
    - uniform ``SystemExit`` / exception categorization into redacted :class:`EngineError`,
    - structured ``proxy_refused`` hint recording.
    """

    def __init__(
        self,
        *,
        relay_stop: RelayStop | None = None,
        server_runtime: ServerRuntime | None = None,
    ) -> None:
        self.started_at: datetime = datetime.now(UTC)
        self.proxy_refused: str = ""
        self.relay_stop: RelayStop = relay_stop if relay_stop is not None else RelayStop()
        self.server_runtime: ServerRuntime | None = server_runtime
        self._standalone_server_runtime: ServerRuntime | None = None
        self._relay_cache: tuple[float, list[RelayServices]] = (0.0, [])
        self._relay_cache_generation: int = 0
        self._relay_cache_lock = threading.Lock()

    def active_server_runtime(self) -> ServerRuntime:
        """Return the attached ServerRuntime or a lazily created headless standalone ServerRuntime."""
        if self.server_runtime is not None:
            return self.server_runtime
        if self._standalone_server_runtime is None:
            from downstream.downloader.core.server_runtime import ServerRuntime

            self._standalone_server_runtime = ServerRuntime.standalone()
        return self._standalone_server_runtime

    def reload_lock(self) -> asyncio.Lock:
        """Return the active ServerRuntime's per-loop asyncio.Lock."""
        return self.active_server_runtime().async_reload_lock()

    def configure_hooks(
        self,
        *,
        relay_stop: RelayStop | None = None,
        server_runtime: ServerRuntime | None = None,
    ) -> None:
        """Bind server-level runtime hooks when an aiohttp server is assembled."""
        if relay_stop is not None:
            self.relay_stop = relay_stop
        if server_runtime is not None:
            self.server_runtime = server_runtime

    @property
    def relay_cache_generation(self) -> int:
        with self._relay_cache_lock:
            return self._relay_cache_generation

    def invalidate_relay_cache(self) -> None:
        from downstream.downloader.core.remote_service import reset_remote_lists

        with self._relay_cache_lock:
            self._relay_cache_generation += 1
            self._relay_cache = (0.0, [])
            reset_remote_lists()

    def get_cached_relay_services(self) -> list[RelayServices] | None:
        with self._relay_cache_lock:
            until, items = self._relay_cache
            if time.monotonic() < until:
                return list(items)
            return None

    def set_cached_relay_services(
        self,
        items: list[RelayServices],
        ttl_seconds: float,
        *,
        generation: int | None = None,
    ) -> None:
        with self._relay_cache_lock:
            if generation is not None and generation != self._relay_cache_generation:
                return
            self._relay_cache = (time.monotonic() + ttl_seconds, list(items))

    def resolve_relay_payload(
        self,
        options: Mapping[str, Any] | None,
        remote: str | bool | None,
    ) -> dict[str, Any]:
        """Build a clean option payload with ``remote=True`` resolved against ``config.remote_services``."""
        payload: dict[str, Any] = dict(options or {})
        effective_remote: Any = remote if remote is not None else payload.get("remote")
        if effective_remote is True:
            names = list(core_config_module.config.remote_services or {})
            server = payload.get("server") or (names[0] if len(names) == 1 else None)
            if not server:
                raise EngineError(
                    APIErrorCode.INVALID_PARAMETERS,
                    "--remote needs --server: name one of remote_services in downstream.yaml"
                    if names
                    else "--remote needs a server in remote_services of downstream.yaml",
                )
            payload.pop("server", None)
            payload["remote"] = str(server)
        elif isinstance(effective_remote, str) and effective_remote.strip():
            payload.pop("server", None)
            payload["remote"] = effective_remote.strip()
        elif effective_remote is False:
            payload.pop("remote", None)
            payload.pop("server", None)
        return payload

    async def run(
        self,
        operation: str,
        fn: Callable[[KeyPolicy], Awaitable[T]],
        *,
        policy: KeyPolicy | None = None,
        context: dict[str, Any] | None = None,
        allow_config_error: bool = False,
        categorize_unknown: bool = True,
    ) -> T:
        """Single internal gate for all async EmbeddedEngine operations."""
        if not allow_config_error and core_config_module.config_load_error:
            raise EngineError(
                APIErrorCode.SERVICE_UNAVAILABLE,
                core_config_module.config_load_error,
                http_status=503,
            )
        effective_policy = policy if policy is not None else KeyPolicy.internal()
        try:
            return await fn(effective_policy)
        except EngineError as err:
            if effective_policy.is_internal and err.proxy_refused:
                self.proxy_refused = PROXY_HINT
            raise
        except (Exception, SystemExit) as exc:
            if not categorize_unknown and not effective_policy.is_internal:
                raise
            log.exception("Error in engine operation %s", operation)
            categorized_err = categorize_exception(exc, context={"operation": operation, **(context or {})})
            if effective_policy.is_internal and categorized_err.proxy_refused:
                self.proxy_refused = PROXY_HINT
            raise categorized_err from None
