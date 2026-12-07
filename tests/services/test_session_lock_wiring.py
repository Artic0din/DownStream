"""Every service that stores a Session File must wire SessionStore with the shared lock contract.

Each case holds the `.lock` from another thread, then enters the service's own
lock path with a cancelled bridge or a zeroed timeout. This proves no provider
accidentally bypasses SessionStore, drops cancellation polling, or uses a
non-retryable busy error.
"""

from __future__ import annotations

import importlib
import threading
import time
from collections.abc import Callable, Generator
from pathlib import Path
from typing import Any

import pytest

from downstream.services._common import session_files
from downstream.services._common.session_files import (
    SESSION_LOCK_TIMEOUT_SECONDS,
    SessionFileBusyError,
    SessionStore,
    SessionStoreDescriptor,
)

PATCHED_TIMEOUT_SECONDS = 5.0

CONFIG_SESSION_PROVIDERS = (
    "AMZN",
    "AUBC",
    "BINGE",
    "DSNP",
    "HAYU",
    "HMAX",
    "NINE",
    "PMTP",
    "SBS",
    "SEVEN",
    "STAN",
    "TEN",
)


class CancelledBridge:
    def ensure_active(self) -> None:
        raise RuntimeError("Session was cancelled")


def _enter_session_lock(service: Any) -> None:
    with service._sessions.lock():
        pass


def _enter_stan_session_state(service: Any) -> None:
    with service._build_auth()._session_state_under_lock():
        pass


# tag, attributes the entry point reads before locking, entry point
CASES: list[tuple[str, dict[str, object], Callable[[Any], object]]] = [
    ("AMZN", {}, lambda service: service._ensure_fresh_paired_session()),
    ("AMZN", {}, lambda service: service._repair_rejected_paired_session(None)),
    ("AUBC", {}, _enter_session_lock),
    ("BINGE", {}, lambda service: service._pair_interactively()),
    ("DSNP", {}, _enter_session_lock),
    ("HAYU", {}, _enter_session_lock),
    (
        "HMAX",
        {"_paired": False, "_paired_token": None, "_paired_expires_at": 0},
        lambda service: service._ensure_fresh_paired_session(),
    ),
    ("NINE", {}, _enter_session_lock),
    ("PMTP", {}, _enter_session_lock),
    (
        "SBS",
        {"access_token": None, "_access_token_expires_at": 0},
        lambda service: service._ensure_fresh_access_token(),
    ),
    ("SEVEN", {}, _enter_session_lock),
    ("STAN", {}, _enter_stan_session_state),
    (
        "TEN",
        {"access_token": None, "_access_token_expires_at": 0},
        lambda service: service._ensure_fresh_access_token(),
    ),
]
CASE_IDS = [f"{case[0]}-{index}" for index, case in enumerate(CASES)]


@pytest.fixture
def held_session_file(tmp_path: Path) -> Generator[Path, None, None]:
    session_file = tmp_path / "session.json"
    store = SessionStore.for_path(session_file, provider="TEST")
    held = threading.Event()
    release = threading.Event()

    def hold() -> None:
        with store.lock():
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
    module = importlib.import_module(f"downstream.services.{tag}")
    service = object.__new__(getattr(module, tag))
    service.config = {"session_file": str(session_file)}
    service._input_bridge = bridge
    for name, value in attributes.items():
        setattr(service, name, value)
    return service


@pytest.mark.parametrize("tag", CONFIG_SESSION_PROVIDERS)
def test_every_config_session_provider_declares_a_session_store(tag: str) -> None:
    cls = getattr(importlib.import_module(f"downstream.services.{tag}"), tag)
    assert isinstance(getattr(cls, "_sessions", None), SessionStoreDescriptor)


@pytest.mark.parametrize(("tag", "attributes", "enter"), CASES, ids=CASE_IDS)
def test_cancelled_run_stops_waiting_for_a_held_session_lock(
    tag: str,
    attributes: dict[str, object],
    enter: Callable[[Any], object],
    held_session_file: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(session_files, "SESSION_LOCK_TIMEOUT_SECONDS", PATCHED_TIMEOUT_SECONDS)
    service = _service(tag, held_session_file, attributes, CancelledBridge())

    with pytest.raises(RuntimeError, match="cancelled"):
        enter(service)


@pytest.mark.parametrize(("tag", "attributes", "enter"), CASES, ids=CASE_IDS)
def test_busy_session_lock_reports_a_retryable_timeout_naming_the_service(
    tag: str,
    attributes: dict[str, object],
    enter: Callable[[Any], object],
    held_session_file: Path,
    monkeypatch: pytest.MonkeyPatch,
    assert_retryable_outage: Callable[..., None],
) -> None:
    monkeypatch.setattr(session_files, "SESSION_LOCK_TIMEOUT_SECONDS", 0)
    service = _service(tag, held_session_file, attributes, None)

    started = time.monotonic()
    with pytest.raises(SessionFileBusyError, match=tag) as raised:
        enter(service)
    assert time.monotonic() - started < PATCHED_TIMEOUT_SECONDS / 2
    assert_retryable_outage(raised.value)


def test_binge_first_run_pairing_waits_the_core_default(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    binge = importlib.import_module("downstream.services.BINGE")
    waits: list[float] = []

    class Stop(Exception):
        pass

    def fake_lock(path: Path, *, timeout: float, **_: object) -> Any:
        waits.append(timeout)
        raise Stop

    monkeypatch.setattr(session_files, "_exclusive_session_lock", fake_lock)
    service = object.__new__(binge.BINGE)
    service.config = {"session_file": str(tmp_path / "binge-session.json")}
    service._input_bridge = None
    with pytest.raises(Stop):
        service._pair_interactively()
    assert waits == [SESSION_LOCK_TIMEOUT_SECONDS]
