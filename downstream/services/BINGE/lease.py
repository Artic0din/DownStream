"""Maintain Binge's playback concurrency lease during downloads."""

from __future__ import annotations

import atexit
import logging
import threading
import uuid
from collections.abc import Callable

import requests
from downstream.downloader.core.session import RnetSession

from downstream.services._common.payloads import PayloadValidator, optional_int
from downstream.services._common.provider_http import ProviderRequestError, clone_session

_PAYLOAD = PayloadValidator("Binge")
MAX_UPDATE_INTERVAL_SECONDS = min(86_400, int(threading.TIMEOUT_MAX))


class SessionDeniedError(ValueError):
    """The provider rejected a session that must be paired again."""


class RefreshDeferred(Exception):
    """The provider skipped its refresh: another run holds the session file,
    so this beat's bearer may already be invalid. The lease retries the
    refresh on a short interruptible schedule within the beat (#215)."""


class PlaybackLease:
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
        self.interval = interval
        # Heartbeats outlive the token minted at authenticate, so the lease
        # asks the provider for the current access token on every beat. The
        # provider may be a weak reference (returning None once its owner is
        # gone); the lease must not keep the service alive by itself.
        self._token_provider = token_provider
        self.stopped = threading.Event()
        self._lifecycle_lock = threading.Lock()
        self._release_lock = threading.RLock()
        self._released = False
        headers = {
            "Authorization": f"Bearer {initial_token}",
            "X-BRAND": "BINGE",
            "x-correlation-id": str(uuid.uuid4()),
        }
        if transport is not None:
            self.session = transport
            for name, value in headers.items():
                self.session.headers[name] = value
        else:
            assert source is not None
            self.session = clone_session(source, headers=headers)
        self.thread: threading.Thread | None = None
        if autostart:
            self.start()

    def start(self) -> None:
        """Start the background heartbeat thread if it has not been started yet."""
        with self._lifecycle_lock:
            if self.thread is not None or self.stopped.is_set():
                return
            thread = threading.Thread(target=self._run, daemon=True, name="binge-playback")
            atexit.register(self.close)
            try:
                thread.start()
            except BaseException:
                atexit.unregister(self.close)
                raise
            self.thread = thread

    def _run(self) -> None:
        try:
            failures = 0
            while not self.stopped.wait(self.interval):
                status_code = 0
                try:
                    deferred = False
                    try:
                        token = self._token_provider()
                    except RefreshDeferred:
                        # Another run holds the session file, so the provider
                        # could not rotate this beat's bearer; the PUT would
                        # spend it on a token the peer's rotation may already
                        # have invalidated. Skip the beat and retry shortly (#215).
                        deferred = True
                    except SessionDeniedError as error:
                        logging.getLogger("BINGE").warning(
                            "Binge token refresh denied; stopping playback lease: %s", error
                        )
                        return
                    except (requests.RequestException, ProviderRequestError, ValueError, OSError) as error:
                        # OSError: the refresh persists the session file, so a full disk
                        # or read-only directory surfaces here and must not kill the beat.
                        # Log it: a persistent outage must surface during the run.
                        logging.getLogger("BINGE").warning(
                            "Binge token refresh failed; heartbeat keeps its last bearer: %s", error
                        )
                    else:
                        if token:
                            self.session.headers["Authorization"] = f"Bearer {token}"

                    if deferred:
                        # A deferred beat skipped its PUT, so skipping to the
                        # next full interval lets a promptly released playback
                        # lock expire. Retry the refresh on a short,
                        # stop-interruptible schedule so the beat's PUT still
                        # lands in time. The bearer is untrusted while
                        # deferred, so only a real post-deferral token (or a
                        # garbage-collected weak provider returning None) ends
                        # the retry. Permanent auth denials (401/403) cap at
                        # three so a revoked session releases the lock instead
                        # of spinning forever. Unproductive retries back off
                        # exponentially, capped at half the interval (Kody
                        # review on #219).
                        retry_wait = min(1.0, self.interval / 10)
                        denials = 0
                        while deferred:
                            # A close during the retry stops waiting promptly
                            # instead of sleeping out the backoff.
                            if self.stopped.wait(retry_wait):
                                return
                            try:
                                token = self._token_provider()
                            except RefreshDeferred:
                                pass
                            except SessionDeniedError as error:
                                denials += 1
                                logging.getLogger("BINGE").warning(
                                    "Binge token refresh denied during deferral (%d/3): %s", denials, error
                                )
                                if denials >= 3:
                                    return
                            except (requests.RequestException, ProviderRequestError, ValueError, OSError) as error:
                                logging.getLogger("BINGE").warning(
                                    "Binge token refresh failed during deferral: %s", error
                                )
                            else:
                                if token:
                                    self.session.headers["Authorization"] = f"Bearer {token}"
                                deferred = False
                            if deferred:
                                retry_wait = min(retry_wait * 2, self.interval / 2)
                    if self.stopped.is_set():
                        # close() landed during the refresh: skip the
                        # heartbeat PUT and release the lock straight away.
                        continue
                    response = self.session.put(
                        f"{self.endpoint}/refresh/{self.identifier}",
                        timeout=10,
                    )
                    status_code = response.status_code
                    response.raise_for_status()
                    failures = 0
                except requests.RequestException:
                    logging.getLogger("BINGE").warning("Binge playback lease refresh failed")
                    failures += 1
                    if failures >= 3 or status_code in (401, 403, 404):
                        return
        finally:
            self._release()

    def request_close(self) -> None:
        self.stopped.set()

    def close(self) -> None:
        self.request_close()
        with self._lifecycle_lock:
            thread = self.thread
        if thread is None:
            self._release()
            return
        if threading.current_thread() is not thread:
            # A beat can hold the thread for a capped token refresh (30s) plus the
            # heartbeat PUT (10s) before the release DELETE (10s); the deadline
            # must cover that worst case or a slow refresh fails the next title.
            thread.join(timeout=60)
            if thread.is_alive():
                raise ValueError("Binge playback lease cleanup did not finish")

    def _release(self) -> None:
        with self._release_lock:
            if self._released:
                return
            self._released = True
            try:
                response = self.session.delete(f"{self.endpoint}/{self.identifier}", timeout=10)
                response.raise_for_status()
            except requests.RequestException:
                logging.getLogger("BINGE").warning("Binge playback lease release failed")
            finally:
                self.session.close()
                atexit.unregister(self.close)
