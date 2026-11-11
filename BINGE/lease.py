"""Maintain Binge's playback concurrency lease during downloads."""

from __future__ import annotations

import atexit
import logging
import threading
import uuid
from collections.abc import Callable
from urllib.parse import urlsplit

import requests
from unshackle.core.session import RnetSession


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
        source: requests.Session | RnetSession,
        *,
        initial_token: str,
    ) -> None:
        parsed = urlsplit(endpoint)
        identifier = lock.get("LockId")
        interval = lock.get("UpdateLockIntervalSeconds")
        if parsed.scheme != "https" or not parsed.hostname or parsed.username:
            raise ValueError("Binge concurrency endpoint must use HTTPS")
        if not isinstance(identifier, str) or not identifier or "/" in identifier:
            raise ValueError("Binge returned an invalid playback lock ID")
        if not isinstance(interval, int) or isinstance(interval, bool) or interval < 1:
            raise ValueError("Binge returned an invalid playback lock interval")

        self.endpoint = endpoint.rstrip("/")
        self.identifier = identifier
        self.interval = interval
        # Heartbeats outlive the token minted at authenticate, so the lease
        # asks the provider for the current access token on every beat. The
        # provider may be a weak reference (returning None once its owner is
        # gone); the lease must not keep the service alive by itself.
        self._token_provider = token_provider
        self.stopped = threading.Event()
        self.session = requests.Session()
        self.session.proxies.update(source.proxies)
        self.session.trust_env = isinstance(source, requests.Session) and source.trust_env
        self.session.headers.update(
            {
                "Authorization": f"Bearer {initial_token}",
                "X-BRAND": "BINGE",
                "x-correlation-id": str(uuid.uuid4()),
            }
        )
        self.thread = threading.Thread(target=self._run, daemon=True, name="binge-playback")
        atexit.register(self.close)
        self.thread.start()

    def _refresh_bearer(self) -> str | None:
        """Refresh the bearer from the provider; None when the refresh failed
        or the provider is gone, in which case the beat keeps its last bearer:
        the last token can remain valid for a while longer. A deferral
        propagates as RefreshDeferred so the caller can distrust the bearer
        until a post-deferral token arrives (#215)."""
        try:
            token = self._token_provider()
        except (requests.RequestException, ValueError, OSError) as error:
            # OSError: the refresh persists the session file, so a full disk
            # or read-only directory surfaces here and must not kill the beat.
            # Log it: a persistent outage must surface during the run.
            logging.getLogger("BINGE").warning("Binge token refresh failed; heartbeat keeps its last bearer: %s", error)
            return None
        if token:
            self.session.headers["Authorization"] = f"Bearer {token}"
        return token

    def _run(self) -> None:
        try:
            failures = 0
            while not self.stopped.wait(self.interval):
                status_code = 0
                try:
                    deferred = False
                    try:
                        self._refresh_bearer()
                    except RefreshDeferred:
                        # Another run holds the session file, so the provider
                        # could not rotate this beat's bearer; the PUT would
                        # spend it on a token the peer's rotation may already
                        # have invalidated. Skip the beat and retry shortly (#215).
                        deferred = True
                    if deferred:
                        # A deferred beat skipped its PUT, so skipping to the
                        # next full interval lets a promptly released playback
                        # lock expire. Retry the refresh on a short,
                        # stop-interruptible schedule so the beat's PUT still
                        # lands in time. The bearer is untrusted while
                        # deferred, so only a real post-deferral token ends
                        # the retry; a failed refresh or a continued deferral
                        # keeps waiting. Unproductive retries back off
                        # exponentially, capped at half the interval:
                        # persistent failures must not poll and log every
                        # second — thirty times the heartbeat cadence (Kody
                        # review on #219).
                        retry_wait = min(1.0, self.interval / 10)
                        while deferred:
                            # A close during the retry stops waiting promptly
                            # instead of sleeping out the backoff.
                            if self.stopped.wait(retry_wait):
                                return
                            try:
                                deferred = not self._refresh_bearer()
                            except RefreshDeferred:
                                pass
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
        # A beat can hold the thread for a capped token refresh (30s) plus the
        # heartbeat PUT (10s) before the release DELETE (10s); the deadline
        # must cover that worst case or a slow refresh fails the next title.
        self.thread.join(timeout=60)
        if self.thread.is_alive():
            raise ValueError("Binge playback lease cleanup did not finish")

    def _release(self) -> None:
        try:
            response = self.session.delete(f"{self.endpoint}/{self.identifier}", timeout=10)
            response.raise_for_status()
        except requests.RequestException:
            logging.getLogger("BINGE").warning("Binge playback lease release failed")
        finally:
            self.session.close()
            atexit.unregister(self.close)
