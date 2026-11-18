"""Every service that takes the session-file lock must bound the wait and notice a cancel.

Each case holds the lock from another thread, then enters the service's own
lock path with a cancelled bridge. Dropping ``check_active`` or ``timeout`` from
that path leaves the call waiting, so a short patched timeout turns the missing
argument into the wrong exception instead of a hang.
"""

import importlib
import threading
import time
from collections.abc import Callable, Generator
from pathlib import Path
from typing import Any

import pytest

from session_files import SESSION_LOCK_TIMEOUT_SECONDS, session_file_lock

PATCHED_TIMEOUT_SECONDS = 5.0


class CancelledBridge:
    def ensure_active(self) -> None:
        raise RuntimeError("Session was cancelled")


def _enter_session_file_lock(service: Any) -> None:
    with service._session_file_lock(service._session_path()):
        pass


def _enter_pairing_lock(service: Any) -> None:
    with service._pairing_lock():
        pass


# tag, timeout constant, attributes the entry point reads before locking, entry point
CASES: list[tuple[str, str, dict[str, object], Callable[[Any], object]]] = [
    ("AMZN", "SESSION_LOCK_TIMEOUT", {}, lambda service: service._ensure_fresh_paired_session()),
    ("AMZN", "SESSION_LOCK_TIMEOUT", {}, lambda service: service._repair_rejected_paired_session(None)),
    (
        "HMAX",
        "SESSION_LOCK_TIMEOUT",
        {"_paired": False, "_paired_token": None, "_paired_expires_at": 0},
        lambda service: service._ensure_fresh_paired_session(),
    ),
    (
        "SBS",
        "SESSION_LOCK_TIMEOUT",
        {"access_token": None, "_access_token_expires_at": 0},
        lambda service: service._ensure_fresh_access_token(),
    ),
    (
        "TEN",
        "SESSION_LOCK_TIMEOUT",
        {"access_token": None, "_access_token_expires_at": 0},
        lambda service: service._ensure_fresh_access_token(),
    ),
    ("NINE", "SESSION_LOCK_TIMEOUT", {}, _enter_session_file_lock),
    ("SEVEN", "PAIRING_LOCK_WAIT_SECONDS", {}, _enter_pairing_lock),
]
CASE_IDS = [f"{case[0]}-{index}" for index, case in enumerate(CASES)]
NEW_TIMEOUT_MESSAGES = {
    "AMZN": "Timed out waiting for the Amazon session lock",
    "HMAX": "Timed out waiting for the HBO Max session lock",
    "SBS": "Timed out waiting for the SBS session lock",
    "TEN": "Timed out waiting for the 10 session lock",
}


@pytest.fixture
def held_session_file(tmp_path: Path) -> Generator[Path, None, None]:
    session_file = tmp_path / "session.json"
    lock = session_file_lock(session_file)
    held = threading.Event()
    release = threading.Event()

    def hold() -> None:
        with lock:
            held.set()
            release.wait()

    holder = threading.Thread(target=hold)
    holder.start()
    assert held.wait(5)
    try:
        yield session_file
    finally:
        release.set()
        holder.join()


def _service(tag: str, session_file: Path, attributes: dict[str, object], bridge: object | None) -> Any:
    module = importlib.import_module(tag)
    service = object.__new__(getattr(module, tag))
    service.config = {"session_file": str(session_file)}
    service._input_bridge = bridge
    for name, value in attributes.items():
        setattr(service, name, value)
    return service


@pytest.mark.parametrize(("tag", "timeout_name", "attributes", "enter"), CASES, ids=CASE_IDS)
def test_cancelled_run_stops_waiting_for_a_held_session_lock(
    tag: str,
    timeout_name: str,
    attributes: dict[str, object],
    enter: Callable[[Any], object],
    held_session_file: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = importlib.import_module(tag)  # before the patch, so the module keeps the real default
    monkeypatch.setattr("session_files.SESSION_LOCK_TIMEOUT_SECONDS", PATCHED_TIMEOUT_SECONDS)
    monkeypatch.setattr(module, timeout_name, PATCHED_TIMEOUT_SECONDS)
    service = _service(tag, held_session_file, attributes, CancelledBridge())

    with pytest.raises(RuntimeError, match="cancelled"):
        enter(service)


NEW_CASES = [case for case in CASES if case[0] in NEW_TIMEOUT_MESSAGES]
NEW_CASE_IDS = [case_id for case, case_id in zip(CASES, CASE_IDS, strict=True) if case in NEW_CASES]


@pytest.mark.parametrize(("tag", "timeout_name", "attributes", "enter"), NEW_CASES, ids=NEW_CASE_IDS)
def test_busy_session_lock_reports_a_timeout_naming_the_service(
    tag: str,
    timeout_name: str,
    attributes: dict[str, object],
    enter: Callable[[Any], object],
    held_session_file: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = importlib.import_module(tag)  # before the patch, so the module keeps the real default
    monkeypatch.setattr("session_files.SESSION_LOCK_TIMEOUT_SECONDS", PATCHED_TIMEOUT_SECONDS)
    monkeypatch.setattr(module, timeout_name, 0)
    service = _service(tag, held_session_file, attributes, None)

    started = time.monotonic()
    with pytest.raises(ValueError, match=NEW_TIMEOUT_MESSAGES[tag]):
        enter(service)
    assert time.monotonic() - started < PATCHED_TIMEOUT_SECONDS / 2


@pytest.mark.parametrize(
    ("tag", "timeout_name"),
    [
        ("AUBC", "SESSION_LOCK_TIMEOUT"),
        ("DSNP", "_SESSION_FILE_LOCK_WAIT_SECONDS"),
        ("SEVEN", "PAIRING_LOCK_WAIT_SECONDS"),
        ("BINGE", "_SESSION_FILE_LOCK_WAIT_SECONDS"),
    ],
)
def test_pairing_services_queue_a_second_job_for_the_core_default_wait(tag: str, timeout_name: str) -> None:
    assert getattr(importlib.import_module(tag), timeout_name) == SESSION_LOCK_TIMEOUT_SECONDS


def test_binge_first_run_pairing_waits_the_core_default(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    binge = importlib.import_module("BINGE")
    waits: list[float] = []

    class Stop(Exception):
        pass

    def fake_lock(path: Path, *, timeout: float, **_: object) -> Any:
        waits.append(timeout)
        raise Stop

    monkeypatch.setattr(binge, "exclusive_session_lock", fake_lock)
    service = object.__new__(binge.BINGE)
    with pytest.raises(Stop):
        service._pair_interactively(tmp_path / "binge-session.json")
    assert waits == [SESSION_LOCK_TIMEOUT_SECONDS]
