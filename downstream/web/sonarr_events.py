"""Durable, instance-scoped Sonarr change signals. The library remains authoritative."""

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
_TESTS: dict[tuple[Path, str, str], str] = {}


def digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


class EventQueue:
    """One dirty marker per connection. Only the exact generation reconciled can be cleared."""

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
        if isinstance(data, dict):
            return data
        with contextlib.suppress(OSError):
            self.path.replace(self.path.with_suffix(".json.corrupt"))
        print("Ignoring corrupt Sonarr event store; starting fresh.", flush=True)
        return {}

    def _save(self, state: dict) -> None:
        write_atomic(self.path, json.dumps(state), sync_dir=True)

    @contextlib.contextmanager
    def install(self, name: str, address: str, token: str):
        # Sonarr must be able to send its Test while saving. Only promote the new
        # credential after success, so a failed reconnect leaves the old hook usable.
        with _INSTALL:
            key = (self.path, name, address)
            with _LOCK:
                self._save(self._load())
                _TESTS[key] = digest(token)
            try:
                yield
                self.configure(name, address, token)
            finally:
                with _LOCK:
                    _TESTS.pop(key, None)

    def configure(self, name: str, address: str, token: str) -> None:
        with _LOCK:
            state = self._load()
            entry = state.get(name, {})
            seq = int(entry.get("seq") or 0)
            was_pending = "pending" in entry
            if entry.get("address") != digest(address):
                entry = {"seq": seq} if seq else {}
                if was_pending:
                    seq += 1
                    entry["seq"] = seq
                    entry["pending"] = seq
            entry.update(address=digest(address), key=digest(token))
            state[name] = entry
            self._save(state)

    def rebind(self, moves: dict[str, tuple[str, str] | None]) -> dict[str, str]:
        """Each connection's entry, pending work included, follows its Sonarr to its new name and address (None:
        removed), so no stale check drops the work before it is hooked again. All at once, so two Sonarrs can swap
        names. Returns the old names that had one, each with the key its hook sends."""
        with _LOCK:
            state = self._load()
            entries = {old: state.pop(old) for old in moves if old in state}
            for old, entry in entries.items():
                if (move := moves[old]) is not None:
                    state[move[0]] = {**entry, "address": digest(move[1])}
            if entries:
                self._save(state)
            return {old: entry.get("key", "") for old, entry in entries.items()}

    @staticmethod
    def sent_by(key: str, token: str) -> bool:
        """The hook sending token is the one this DownStream installed (its entry keeps key)."""
        return bool(key and isinstance(token, str) and token) and hmac.compare_digest(key, digest(token))

    def accept(self, name: str, address: str, token: str, body: dict) -> bool:
        with _LOCK:
            if body["eventType"] == "Test" and hmac.compare_digest(
                _TESTS.get((self.path, name, address), ""), digest(token)
            ):
                return True
            state = self._load()
            entry = state.get(name, {})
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
            self._save(state)
            return True

    def pending(self) -> dict[str, tuple[str, int]]:
        with _LOCK:
            return {name: (e["address"], e["pending"]) for name, e in self._load().items() if "pending" in e}

    def complete(self, name: str, generation: tuple[str, int]) -> None:
        with _LOCK:
            state = self._load()
            entry = state.get(name, {})
            if (entry.get("address"), entry.get("pending")) == generation:
                del entry["pending"]
                self._save(state)
