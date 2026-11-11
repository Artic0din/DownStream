"""Keep a Stan playback allocation alive and release it when finished."""

from __future__ import annotations

import atexit
import logging
import re
import threading
from collections.abc import Callable

import requests


REQUEST_TIMEOUT_SECONDS = 10
# A heartbeat during close() can run an exchange, an update, and the unlock
# sequentially, so the cleanup budget must cover three request timeouts.
CLEANUP_TIMEOUT_SECONDS = REQUEST_TIMEOUT_SECONDS * 3 + 5


class QueryTokenFilter(logging.Filter):
    """Redact the provider session value if HTTP debug logging is enabled."""

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        redacted = re.sub(r"(?i)([?&]jwToken=)[^&\s]+", r"\1[REDACTED]", message)
        if redacted != message:
            record.msg, record.args = redacted, ()
        return True


transport_log = logging.getLogger("urllib3.connectionpool")
if not any(filter_.name == "stan-query-token" for filter_ in transport_log.filters):
    transport_log.addFilter(QueryTokenFilter("stan-query-token"))


class StreamLease:
    """Maintain Stan's concurrency lock until the service finishes the download."""

    def __init__(
        self,
        base_url: str,
        token_provider: Callable[[], str | None],
        client_id: str,
        metadata: dict[str, object],
        source: requests.Session,
        *,
        initial_token: str,
        app_name: str | None = None,
        common_access_token: str | None = None,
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
        self._transport = requests.Session()
        self._transport.proxies.update(source.proxies)
        self._transport.trust_env = source.trust_env
        self._transport.headers.update(source.headers)
        self._thread = threading.Thread(target=self._run, daemon=True, name="stan-stream-lease")
        atexit.register(self.close)
        self._thread.start()

    def _run(self) -> None:
        failures = 0
        try:
            while not self._stopped.wait(self._interval):
                try:
                    self._heartbeat_once()
                    failures = 0
                except (requests.RequestException, ValueError):
                    logging.getLogger("STAN").warning("Stan stream heartbeat failed; the stream may expire")
                    failures += 1
                    if failures >= 3:
                        return
        finally:
            self._release()

    def _heartbeat_once(self) -> int:
        try:
            token = self._token_provider()
        except (requests.RequestException, ValueError):
            token = None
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
        if threading.current_thread() is not self._thread:
            self._thread.join(timeout=CLEANUP_TIMEOUT_SECONDS)
            if self._thread.is_alive():
                raise ValueError("Stan stream cleanup is still running")

    def _release(self) -> None:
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
