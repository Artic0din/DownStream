"""Maintain Binge's playback concurrency lease during downloads."""

from __future__ import annotations

import atexit
import logging
import threading
import uuid
from urllib.parse import urlsplit

import requests
from unshackle.core.session import RnetSession


class PlaybackLease:
    def __init__(
        self,
        endpoint: str,
        access_token: str,
        lock: dict[str, object],
        source: requests.Session | RnetSession,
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
        self.stopped = threading.Event()
        self.session = requests.Session()
        self.session.proxies.update(source.proxies)
        self.session.trust_env = isinstance(source, requests.Session) and source.trust_env
        self.session.headers.update(
            {
                "Authorization": f"Bearer {access_token}",
                "X-BRAND": "BINGE",
                "x-correlation-id": str(uuid.uuid4()),
            }
        )
        self.thread = threading.Thread(target=self._run, daemon=True, name="binge-playback")
        atexit.register(self.close)
        self.thread.start()

    def _run(self) -> None:
        try:
            failures = 0
            while not self.stopped.wait(self.interval):
                status_code = 0
                try:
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
        self.thread.join(timeout=25)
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
