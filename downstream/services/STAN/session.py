"""Keep a Stan playback allocation alive and release it when finished."""

from __future__ import annotations

import logging
import math
import time
from collections.abc import Callable

import requests

from downstream.services._common.concurrency_lease import (
    CLEANUP_TIMEOUT_SECONDS,
    MAX_UPDATE_INTERVAL_SECONDS,
    ConcurrencyLease,
    _ATEXIT_LEASES,
    _ATEXIT_LOCK,
    _close_leases_at_exit,
)
from downstream.services._common.provider_http import ProviderRequestError, clone_session

from .pairing import REQUEST_TIMEOUT_SECONDS, SessionDeniedError

__all__ = [
    "CLEANUP_TIMEOUT_SECONDS",
    "MAX_UPDATE_INTERVAL_SECONDS",
    "RenewalDeferred",
    "StreamLease",
    "_ATEXIT_LEASES",
    "_ATEXIT_LOCK",
    "_close_leases_at_exit",
    "time",
]


class RenewalDeferred(ValueError):
    """The provider skipped its renewal: another run holds the session file,
    so this beat's credential cannot be trusted — the holder may be rotating
    the session, and nothing guarantees the pre-rotation token stays valid.
    The lease skips the update instead of spending a failure budget on a
    possible rejection (#219 review). A ValueError so existing
    refresh-failure handling still applies to foreground callers."""


class StreamLease(ConcurrencyLease):
    """Maintain Stan's concurrency lock until the service finishes the download."""

    _thread_name = "stan-stream-lease"
    _logger_name = "STAN"
    _defer_exception = RenewalDeferred
    _denied_exception = SessionDeniedError
    _cleanup_timeout = CLEANUP_TIMEOUT_SECONDS
    _cleanup_timeout_message = "Stan stream cleanup is still running"
    _exit_timeout_label = "Stan stream cleanup"
    _heartbeat_failure_message = "Stan stream heartbeat failed; the stream may expire"
    _release_failure_message = "Stan stream release failed; the provider lock will expire"
    _heartbeat_errors = (requests.RequestException, ProviderRequestError, ValueError)
    _refresh_errors = (requests.RequestException, ProviderRequestError, ValueError)

    def __init__(
        self,
        base_url: str,
        token_provider: Callable[[], str | None],
        client_id: str,
        metadata: dict[str, object],
        source: requests.Session | None = None,
        *,
        initial_token: str,
        app_name: str | None = None,
        common_access_token: str | None = None,
        transport: requests.Session | None = None,
        autostart: bool = True,
    ) -> None:
        lock_id = metadata.get("lockID")
        sequence = metadata.get("lockSequenceToken")
        interval = metadata.get("updateInterval")
        if not isinstance(lock_id, (str, int)) or isinstance(lock_id, bool) or str(lock_id) == "":
            raise ValueError("Stan returned invalid stream lock ID")
        if not isinstance(sequence, (str, int)) or isinstance(sequence, bool) or str(sequence) == "":
            raise ValueError("Stan returned invalid stream sequence")
        if isinstance(interval, bool) or not isinstance(interval, (int, float)):
            raise ValueError("Stan returned invalid stream update interval")
        try:
            interval_seconds = float(interval)
        except OverflowError:
            raise ValueError("Stan returned invalid stream update interval") from None
        if (
            not math.isfinite(interval_seconds)
            or interval_seconds <= 0
            or interval_seconds > MAX_UPDATE_INTERVAL_SECONDS
        ):
            raise ValueError("Stan returned invalid stream update interval")
        if transport is None and source is None:
            raise ValueError("Stan stream lease requires a session or transport")

        self._base_url = base_url.rstrip("/")
        self._params = {
            "form": "json",
            "schema": "1.0",
            "_clientId": client_id,
            "_id": str(lock_id),
            "_sequenceToken": str(sequence),
            "_encryptedLock": "STAN",
            # Seed with the token that allocated the stream: a fresh exchange
            # here could fail and strand the provider's brand-new lock.
            "jwToken": initial_token,
        }
        if app_name is not None:
            # The Android TV contract requires the app name on every
            # heartbeat and unlock; the web capture sends none.
            self._params["appName"] = app_name
        # The TV contract requires the concurrency service's
        # common-access-token response header (captured at /streams time) on
        # every heartbeat and unlock; the web capture sends none.
        self._headers = {"common-access-token": common_access_token} if common_access_token else {}
        resolved_transport = (
            transport if transport is not None else clone_session(source, headers=source.headers)  # type: ignore[union-attr]
        )
        super().__init__(
            token_provider=token_provider,
            interval=max(1.0, interval_seconds),
            transport=resolved_transport,
            autostart=autostart,
        )

    def _initial_deferral_wait(self) -> float:
        return min(5.0, self._interval / 2)

    def _next_deferral_wait(self, current_wait: float) -> float:
        return min(5.0, self._interval / 2)

    def _on_refresh_denied(self, error: Exception) -> None:
        logging.getLogger("STAN").warning("Stan stream token renewal was denied; stopping stream lease")

    def _apply_token(self, token: str) -> None:
        self._params["jwToken"] = token

    def _send_heartbeat(self) -> int:
        response = self._transport.put(
            f"{self._base_url}/update",
            params=self._params,
            headers=self._headers,
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
        status_code = response.status_code
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict) or not isinstance(payload.get("updateResponse"), dict):
            raise ValueError("Stan returned invalid stream heartbeat")
        sequence = payload["updateResponse"].get("lockSequenceToken")
        if not isinstance(sequence, (str, int)) or isinstance(sequence, bool) or str(sequence) == "":
            raise ValueError("Stan returned invalid stream heartbeat sequence")
        self._params["_sequenceToken"] = str(sequence)
        return status_code

    def _send_release(self) -> None:
        response = self._transport.delete(
            f"{self._base_url}/unlock",
            params=self._params,
            headers=self._headers,
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
        response.raise_for_status()
