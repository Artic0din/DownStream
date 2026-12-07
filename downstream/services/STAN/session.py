"""Keep a Stan playback allocation alive and release it when finished."""

from __future__ import annotations

import atexit
import logging
import threading
from collections.abc import Callable

import requests

from downstream.services._common.provider_http import ProviderRequestError, clone_session
from downstream.downloader.core.session import BACKOFF_FACTOR, MAX_RETRIES

from .pairing import REQUEST_TIMEOUT_SECONDS, SessionDeniedError


# A heartbeat during close() can run an exchange, an update, and the unlock
# sequentially. The exchange goes through the core session, which can try
# MAX_RETRIES more times with exponential backoff between tries; the update
# and the unlock use the lease's own transport and run once. Each try can
# spend the request timeout twice: once connecting and once reading.
# shortcut: a Retry-After reply can stretch one retry to 60 s, which this does not cover; raise it if Stan sends one.
CLEANUP_TIMEOUT_SECONDS = 2 * REQUEST_TIMEOUT_SECONDS * (MAX_RETRIES + 3) + BACKOFF_FACTOR * 2**MAX_RETRIES + 5


class RenewalDeferred(ValueError):
    """The provider skipped its renewal: another run holds the session file,
    so this beat's credential cannot be trusted — the holder may be rotating
    the session, and nothing guarantees the pre-rotation token stays valid.
    The lease skips the update instead of spending a failure budget on a
    possible rejection (#219 review). A ValueError so existing
    refresh-failure handling still applies to foreground callers."""


class StreamLease:
    """Maintain Stan's concurrency lock until the service finishes the download."""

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
        if isinstance(interval, bool) or not isinstance(interval, (int, float)) or interval <= 0:
            raise ValueError("Stan returned invalid stream update interval")
        if transport is None and source is None:
            raise ValueError("Stan stream lease requires a session or transport")

        self._base_url = base_url.rstrip("/")
        # Heartbeats outlive the token minted at /streams time, so the lease
        # asks the provider for the current playback token on every beat. The
        # provider may be a weak reference (returning None once its owner is
        # gone); the lease must not keep the service alive by itself.
        self._token_provider = token_provider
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
        self._interval = max(1.0, float(interval))
        self._stopped = threading.Event()
        self._lifecycle_lock = threading.Lock()
        self._release_lock = threading.Lock()
        self._released = False
        self._transport = transport if transport is not None else clone_session(source, headers=source.headers)
        self._thread: threading.Thread | None = None
        if autostart:
            self.start()

    def start(self) -> None:
        """Start the background heartbeat thread if it has not been started yet."""
        with self._lifecycle_lock:
            if self._thread is not None or self._stopped.is_set():
                return
            thread = threading.Thread(target=self._run, daemon=True, name="stan-stream-lease")
            atexit.register(self.close)
            try:
                thread.start()
            except BaseException:
                atexit.unregister(self.close)
                raise
            self._thread = thread

    def _run(self) -> None:
        failures = 0
        try:
            while not self._stopped.wait(self._interval):
                try:
                    if self._heartbeat_once() is not None:
                        failures = 0
                    # A skipped (deferred) beat sends no update, so it must
                    # not reset the failure count: alternating failures and
                    # deferrals still reach the give-up threshold (Kody
                    # review on #219).
                except (requests.RequestException, ProviderRequestError, ValueError):
                    logging.getLogger("STAN").warning("Stan stream heartbeat failed; the stream may expire")
                    failures += 1
                    if failures >= 3:
                        return
        finally:
            self._release()

    def _heartbeat_once(self) -> int | None:
        deferred = False
        try:
            token = self._token_provider()
        except RenewalDeferred:
            deferred = True
        except (requests.RequestException, ProviderRequestError, ValueError):
            token = None
        renewal_failures = 0
        while deferred:
            # The provider deferred its renewal, so its last credential
            # cannot be trusted — but skipping to the next interval lets a
            # peer holding the session file (interactive pairing can take
            # minutes) suppress every update until the lock expires. Retry
            # on a short schedule, waiting on the stop event so close()
            # interrupts the loop promptly, and never PUT the untrusted
            # token. The loop runs outside the except suite: the active
            # RenewalDeferred traceback holds the provider's service
            # frames, and staying in the suite would pin the weakly
            # referenced service — and stall its finalizers — for the
            # whole retry (Kody review on #219). None marks the shutdown
            # skip so _run does not treat it as a success.
            if self._stopped.wait(min(5.0, self._interval / 2)):
                return None
            try:
                token = self._token_provider()
            except RenewalDeferred:
                continue
            except SessionDeniedError:
                # A permanent auth denial (the login service's 401/403)
                # cannot be retried away, but it must not trap the lease in
                # an endless retry either: after three denials the session
                # cannot be renewed, so stop the lease and let _run release
                # the transport instead of waiting for the lock to expire
                # silently. Three, not one: during a peer's rotation the
                # pre-rotation token is denied until the peer's write lands
                # and the retry adopts or renews past it (Kody review on #219).
                renewal_failures += 1
                if renewal_failures < 3:
                    continue
                self._stopped.set()
                return None
            except (requests.RequestException, ProviderRequestError, ValueError):
                # A transient renewal error (network, 5xx, a torn peer
                # write) must not clear the deferral: the pre-rotation
                # credential is specifically untrusted, and an update that
                # spends it can burn the failure budget and release an
                # active stream (Codex review on #219). It must not stop
                # the lease either — the login service may recover on the
                # next retry within the stream's remaining lifetime (Kody
                # review on #219).
                continue
            # A provider whose owner is gone (None) ends the beat with the
            # last credential instead — the weak-provider contract must not
            # trap the lease in a retry that can never succeed.
            deferred = False
        # A failed refresh (or a provider whose owner is gone) must not stop
        # the beat: the last token can remain valid for up to the refresh
        # margin, so keep using it and retry the refresh on the next beat.
        if token:
            self._params["jwToken"] = token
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
            thread.join(timeout=CLEANUP_TIMEOUT_SECONDS)
            if thread.is_alive():
                raise ValueError("Stan stream cleanup is still running")

    def _release(self) -> None:
        with self._release_lock:
            if self._released:
                return
            self._released = True
        try:
            response = self._transport.delete(
                f"{self._base_url}/unlock",
                params=self._params,
                headers=self._headers,
                timeout=REQUEST_TIMEOUT_SECONDS,
            )
            response.raise_for_status()
        except requests.RequestException:
            logging.getLogger("STAN").warning("Stan stream release failed; the provider lock will expire")
        finally:
            self._transport.close()
            atexit.unregister(self.close)
