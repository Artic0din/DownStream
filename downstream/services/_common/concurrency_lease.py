"""Shared background concurrency-lease heartbeat engine and weak token provider."""

from __future__ import annotations

import atexit
import logging
import threading
import weakref
from collections.abc import Callable
from typing import Any

import requests

from downstream.services._common.provider_http import ProviderRequestError

__all__ = [
    "ConcurrencyLease",
    "weak_token_provider",
]


def weak_token_provider(method: Callable[[], str]) -> Callable[[], str | None]:
    """Return a token provider that reaches its owner through a weak reference.

    A playback/stream lease outlives normal attribute ownership (its heartbeat
    thread and atexit hook retain the lease), so a strong reference back to the
    service would prevent the service's finalizers from ever running. The
    provider returns None once the owner is gone.
    """
    weak_method = weakref.WeakMethod(method)

    def provider() -> str | None:
        resolved = weak_method()
        return resolved() if resolved is not None else None

    return provider


class ConcurrencyLease:
    """Base lifecycle and deferral-aware heartbeat loop for provider concurrency leases.

    Subclasses validate provider-specific payloads, supply the HTTP heartbeat
    and release calls, and configure the thread name, deferral/denial exception
    types, retry wait schedule, and cleanup timeout.
    """

    _thread_name: str = "concurrency-lease"
    _logger_name: str = "downstream"
    _defer_exception: type[Exception]
    _denied_exception: type[Exception]
    _cleanup_timeout: float = 60.0
    _cleanup_timeout_message: str = "Playback lease cleanup did not finish"
    _heartbeat_failure_message: str = "Playback lease heartbeat failed"
    _release_failure_message: str = "Playback lease release failed"
    _heartbeat_errors: tuple[type[Exception], ...] = (requests.RequestException,)
    _refresh_errors: tuple[type[Exception], ...] = (
        requests.RequestException,
        ProviderRequestError,
        ValueError,
        OSError,
    )
    _stop_on_status_codes: frozenset[int] = frozenset()
    _max_denials: int = 3
    _max_heartbeat_failures: int = 3

    def __init__(
        self,
        *,
        token_provider: Callable[[], str | None],
        interval: float,
        transport: Any,
        autostart: bool = True,
    ) -> None:
        self._token_provider = token_provider
        self._interval = interval
        self._transport = transport
        self._stopped = threading.Event()
        self._lifecycle_lock = threading.Lock()
        self._release_lock = threading.RLock()
        self._released = False
        self._thread: threading.Thread | None = None
        if autostart:
            self.start()

    def start(self) -> None:
        """Start the background heartbeat thread if it has not been started yet."""
        with self._lifecycle_lock:
            if self._thread is not None or self._stopped.is_set():
                return
            thread = threading.Thread(target=self._run, daemon=True, name=self._thread_name)
            atexit.register(self.close)
            try:
                thread.start()
            except BaseException:
                atexit.unregister(self.close)
                raise
            self._thread = thread

    def _initial_deferral_wait(self) -> float:
        return min(1.0, self._interval / 10)

    def _next_deferral_wait(self, current_wait: float) -> float:
        return min(current_wait * 2, self._interval / 2)

    def _on_refresh_error(self, error: Exception, *, during_deferral: bool) -> None:
        return

    def _on_deferral_denied(self, denials: int, error: Exception) -> None:
        return

    def _apply_token(self, token: str) -> None:
        raise NotImplementedError

    def _send_heartbeat(self) -> int:
        raise NotImplementedError

    def _send_release(self) -> None:
        raise NotImplementedError

    def _resolve_token_for_beat(self) -> bool:
        """Refresh the bearer/playback token before a beat; return False to abort and release."""
        deferred = False
        token: str | None = None
        try:
            token = self._token_provider()
        except self._defer_exception:
            deferred = True
        except self._refresh_errors as error:
            # A failed refresh must not stop the beat: the last token can remain
            # valid for up to the refresh margin, so keep using it and retry next beat.
            self._on_refresh_error(error, during_deferral=False)
            token = None

        # Run deferral retries outside the except suite so the active traceback
        # never retains frames referencing the weakly-held service instance.
        if deferred:
            retry_wait = self._initial_deferral_wait()
            denials = 0
            while deferred:
                if self._stopped.wait(retry_wait):
                    return False
                try:
                    token = self._token_provider()
                except self._defer_exception:
                    pass
                except self._denied_exception as error:
                    # Three denials, not one: during a peer's rotation the pre-rotation
                    # token can be denied briefly until the peer's write lands (#219).
                    denials += 1
                    self._on_deferral_denied(denials, error)
                    if denials >= self._max_denials:
                        self._stopped.set()
                        return False
                except self._refresh_errors as error:
                    # A transient error must not clear deferral: the pre-rotation token
                    # is untrusted and spending it can burn the heartbeat failure budget (#219).
                    self._on_refresh_error(error, during_deferral=True)
                else:
                    deferred = False
                if deferred:
                    retry_wait = self._next_deferral_wait(retry_wait)

        # Apply any freshly rotated token before checking stopped so release DELETE
        # uses the latest credential if close() arrived mid-refresh.
        if token:
            self._apply_token(token)
        if self._stopped.is_set():
            return False
        return True

    def _heartbeat_once(self) -> int | None:
        """Resolve the current token and send one heartbeat; return status code or None if stopped."""
        if not self._resolve_token_for_beat():
            return None
        return self._send_heartbeat()

    def _run(self) -> None:
        failures = 0
        try:
            while not self._stopped.wait(self._interval):
                try:
                    status_code = self._heartbeat_once()
                    if status_code is None:
                        return
                    failures = 0
                except self._heartbeat_errors as error:
                    logging.getLogger(self._logger_name).warning(self._heartbeat_failure_message)
                    failures += 1
                    response = getattr(error, "response", None)
                    status_code = getattr(response, "status_code", 0)
                    if failures >= self._max_heartbeat_failures or status_code in self._stop_on_status_codes:
                        return
        finally:
            self._release()

    def request_close(self) -> None:
        self._stopped.set()

    def close(self) -> None:
        self.request_close()
        with self._lifecycle_lock:
            thread = self._thread
        if thread is None:
            self._release()
            return
        if threading.current_thread() is not thread:
            thread.join(timeout=self._cleanup_timeout)
            if thread.is_alive():
                raise ValueError(self._cleanup_timeout_message)

    def _release(self) -> None:
        with self._release_lock:
            if self._released:
                return
            self._released = True
            try:
                self._send_release()
            except requests.RequestException:
                logging.getLogger(self._logger_name).warning(self._release_failure_message)
            finally:
                self._transport.close()
                atexit.unregister(self.close)
