"""Maintain Binge's playback concurrency lease during downloads."""

from __future__ import annotations

import logging
import threading
import uuid
from collections.abc import Callable

import requests

from downstream.downloader.core.session import RnetSession
from downstream.services._common.concurrency_lease import (
    CLEANUP_TIMEOUT_SECONDS,
    MAX_UPDATE_INTERVAL_SECONDS,
    ConcurrencyLease,
)
from downstream.services._common.payloads import PayloadValidator, optional_int
from downstream.services._common.provider_http import clone_session

_PAYLOAD = PayloadValidator("Binge")


class SessionDeniedError(ValueError):
    """The provider rejected a session that must be paired again."""


class RefreshDeferred(Exception):
    """The provider skipped its refresh: another run holds the session file,
    so this beat's bearer may already be invalid. The lease retries the
    refresh on a short interruptible schedule within the beat (#215)."""


class PlaybackLease(ConcurrencyLease):
    _thread_name = "binge-playback"
    _logger_name = "BINGE"
    _defer_exception = RefreshDeferred
    _denied_exception = SessionDeniedError
    # A beat can hold the thread for a capped token refresh (30s) plus the
    # heartbeat PUT (10s) before the release DELETE (10s); the deadline
    # must cover that worst case or a slow refresh fails the next title.
    _cleanup_timeout = CLEANUP_TIMEOUT_SECONDS
    _cleanup_timeout_message = "Binge playback lease cleanup did not finish"
    _exit_timeout_label = "Binge playback lease cleanup"
    _heartbeat_failure_message = "Binge playback lease refresh failed"
    _release_failure_message = "Binge playback lease release failed"
    _heartbeat_errors = (requests.RequestException,)
    _stop_on_status_codes = frozenset({401, 403, 404})

    def __init__(
        self,
        endpoint: str,
        token_provider: Callable[[], str | None],
        lock: dict[str, object],
        source: requests.Session | RnetSession | None = None,
        *,
        initial_token: str,
        transport: requests.Session | RnetSession | None = None,
        autostart: bool = True,
    ) -> None:
        endpoint = _PAYLOAD.https_url(
            endpoint,
            "concurrency",
            message="Binge concurrency endpoint must use HTTPS",
        )
        identifier = lock.get("LockId")
        interval = optional_int(lock.get("UpdateLockIntervalSeconds"), minimum=1)
        if not isinstance(identifier, str) or not identifier or "/" in identifier:
            raise ValueError("Binge returned an invalid playback lock ID")
        if interval is None or interval > MAX_UPDATE_INTERVAL_SECONDS:
            raise ValueError("Binge returned an invalid playback lock interval")
        if transport is None and source is None:
            raise ValueError("Binge playback lease requires a session or transport")

        self.endpoint = endpoint.rstrip("/")
        self.identifier = identifier
        headers = {
            "Authorization": f"Bearer {initial_token}",
            "X-BRAND": "BINGE",
            "x-correlation-id": str(uuid.uuid4()),
        }
        if transport is not None:
            session = transport
            for name, value in headers.items():
                session.headers[name] = value
        else:
            assert source is not None
            session = clone_session(source, headers=headers)
        super().__init__(
            token_provider=token_provider,
            interval=interval,
            transport=session,
            autostart=autostart,
        )

    @property
    def session(self) -> requests.Session | RnetSession:
        return self._transport

    @session.setter
    def session(self, value: requests.Session | RnetSession) -> None:
        self._transport = value

    @property
    def stopped(self) -> threading.Event:
        return self._stopped

    @stopped.setter
    def stopped(self, value: threading.Event) -> None:
        self._stopped = value

    @property
    def thread(self) -> threading.Thread | None:
        return self._thread

    @thread.setter
    def thread(self, value: threading.Thread | None) -> None:
        self._thread = value

    def _on_refresh_denied(self, error: Exception) -> None:
        logging.getLogger("BINGE").warning("Binge token refresh denied; stopping playback lease: %s", error)

    def _on_refresh_error(self, error: Exception, *, during_deferral: bool) -> None:
        if during_deferral:
            logging.getLogger("BINGE").warning("Binge token refresh failed during deferral: %s", error)
        else:
            logging.getLogger("BINGE").warning("Binge token refresh failed; heartbeat keeps its last bearer: %s", error)

    def _on_deferral_denied(self, denials: int, error: Exception) -> None:
        logging.getLogger("BINGE").warning(
            "Binge token refresh denied during deferral (%d/%d): %s",
            denials,
            self._max_denials,
            error,
        )

    def _apply_token(self, token: str) -> None:
        self.session.headers["Authorization"] = f"Bearer {token}"

    def _send_heartbeat(self) -> int:
        response = self.session.put(
            f"{self.endpoint}/refresh/{self.identifier}",
            timeout=10,
        )
        status_code = response.status_code
        response.raise_for_status()
        return status_code

    def _send_release(self) -> None:
        response = self.session.delete(f"{self.endpoint}/{self.identifier}", timeout=10)
        response.raise_for_status()
