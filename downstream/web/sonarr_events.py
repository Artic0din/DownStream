"""Durable Sonarr change signals. The library remains authoritative."""

import contextlib
import hashlib
import hmac
import json
import threading
import time
from collections.abc import Callable
from pathlib import Path

from downstream.web.files import write_atomic

HEADER = "X-DownStream-Sonarr"
PATH = "/api/sonarr/webhook"
_LOCK = threading.Lock()
_INSTALL = threading.Lock()
_TESTS: dict[tuple[Path, str], str] = {}


def digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


class EventQueue:
    """Only the exact connection and generation reconciled can be cleared."""

    def __init__(self, directory: Path, clock: Callable[[], float] | None = None):
        self.path = directory / "sonarr-events.json"
        self.clock = clock  # seconds since the epoch, for telling a replay from a new event; None: the system clock

    def _load(self) -> dict:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except json.JSONDecodeError:
            data = None
        # The empty key holds the original primary connection. Never adopt a named hook or its pending work.
        if isinstance(data, dict) and isinstance(entry := data.get("", {}), dict):
            return entry
        with contextlib.suppress(OSError):
            self.path.replace(self.path.with_suffix(".json.corrupt"))
        print("Ignoring corrupt Sonarr event store; starting fresh.", flush=True)
        return {}

    def _save(self, entry: dict) -> None:
        write_atomic(self.path, json.dumps({"": entry}), sync_dir=True)

    @contextlib.contextmanager
    def install(self, address: str, token: str):
        # Sonarr must be able to send its Test while saving. Only promote the new
        # credential after success, so a failed reconnect leaves the old hook usable.
        with _INSTALL:
            key = (self.path, address)
            with _LOCK:
                self._save(self._load())
                _TESTS[key] = digest(token)
            try:
                yield
                self.configure(address, token)
            finally:
                with _LOCK:
                    _TESTS.pop(key, None)

    def configure(self, address: str, token: str) -> None:
        with _LOCK:
            entry = self._load()
            address_hash = digest(address)
            if entry.get("address") != address_hash:
                entry.pop("recent", None)
                if "pending" in entry:
                    entry["seq"] = entry["pending"] = int(entry["seq"]) + 1
            entry.update(address=address_hash, key=digest(token))
            self._save(entry)

    def accept(self, address: str, token: str, body: dict) -> bool:
        with _LOCK:
            if body["eventType"] == "Test" and hmac.compare_digest(_TESTS.get((self.path, address), ""), digest(token)):
                return True
            entry = self._load()
            if (
                not token
                or not hmac.compare_digest(entry.get("key", ""), digest(token))
                or entry.get("address") != digest(address)
            ):
                return False
            if body["eventType"] == "Test":
                return True
            now = self.clock() if self.clock else time.time()
            fingerprint = digest(json.dumps(body, sort_keys=True))
            recent = {k: v for k, v in entry.get("recent", {}).items() if 0 <= now - v < 60}
            if fingerprint in recent:
                return True
            recent[fingerprint] = now
            entry["recent"] = dict(list(recent.items())[-256:])
            seq = int(entry.get("seq") or 0) + 1
            entry["seq"] = seq
            entry["pending"] = seq
            self._save(entry)
            return True

    def pending(self) -> tuple[str, int] | None:
        with _LOCK:
            entry = self._load()
            if "pending" in entry:
                return entry["address"], entry["pending"]
            return None

    def complete(self, generation: tuple[str, int]) -> None:
        with _LOCK:
            entry = self._load()
            if (entry.get("address"), entry.get("pending")) == generation:
                del entry["pending"]
                self._save(entry)
