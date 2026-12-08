"""Unit tests for the shared paired-session authentication coordinator."""

from __future__ import annotations

import logging
import os
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from downstream.downloader.core.api.input_bridge import NO_USER_MESSAGE, InputBridge, NoUserBridge
from downstream.downloader.core.authentication import (
    AuthenticationFailure,
    AuthenticationObservation,
    AuthenticationState,
)
from downstream.services._common.paired_auth import (
    AuthLifecycle,
    FallbackOutcome,
    FallbackReason,
    PairedResult,
    PairedSessionAdapter,
    PairedSessionCoordinator,
    PairingPrompt,
    SavedSession,
    SavedSessionStatus,
    execute_with_auth_retry,
    run_device_pairing,
)
from downstream.services._common.provider_http import ProviderUnavailableError
from downstream.services._common.session_files import (
    SessionFileBusyError,
    SessionStore,
    UnsafeSessionFileError,
)


def _states(
    events: list[AuthenticationObservation],
) -> list[tuple[AuthenticationState, str | None, str | None, AuthenticationFailure | None]]:
    return [(e.state, e.method, e.next_method, e.failure) for e in events]


class _FakeMemory:
    def __init__(self) -> None:
        self.token: str | None = None
        self.expires_at: float = 0.0
        self.method: str = "pairing"

    def install(self, token: str, expires_at: float) -> bool:
        self.token = token
        self.expires_at = expires_at
        self.method = "pairing"
        return True

    def is_fresh(self) -> bool:
        return self.token is not None and self.expires_at > time.time() + 60


def _build_coordinator(
    tmp_path: Path,
    *,
    events: list[AuthenticationObservation],
    memory: _FakeMemory,
    bridge: object | None = None,
    available_methods: tuple[str, ...] = ("pairing",),
    refresh: object = None,
    pair: object = None,
    install: object = None,
    try_fallback: object = None,
    try_no_user_fallback: object = None,
    on_before_pair: object = None,
    on_post_pair_check_error: object = None,
    read_from_disk: bool = False,
    rejected_pairing_error: str = "Paired session rejected",
) -> tuple[PairedSessionCoordinator[tuple[str, float]], SessionStore, AuthLifecycle]:
    store = SessionStore.for_path(tmp_path / "session.json", provider="TEST")
    lifecycle = AuthLifecycle(events.append, available_methods)  # type: ignore[arg-type]

    def inspect_saved(state: dict[str, object]) -> SavedSession[tuple[str, float]]:
        if state.get("invalid"):
            return SavedSession(SavedSessionStatus.INVALID)
        if state.get("rejected"):
            return SavedSession(SavedSessionStatus.REJECTED, identity=state.get("token"))
        token = str(state["token"])
        expires_at = float(state["expires_at"])  # type: ignore[arg-type]
        if expires_at > time.time() + 60:
            return SavedSession(SavedSessionStatus.USABLE, identity=token, session=(token, expires_at))
        return SavedSession(
            SavedSessionStatus.EXPIRED,
            identity=token,
            session=(token, expires_at),
            grace_expires_at=expires_at,
        )

    def default_install(session: tuple[str, float]) -> bool:
        return memory.install(session[0], session[1])

    def default_pair(_prior: dict[str, object] | None) -> PairedResult[tuple[str, float]]:
        exp = time.time() + 3600
        return PairedResult(session=("paired-tok", exp), state={"token": "paired-tok", "expires_at": exp})

    adapter = PairedSessionAdapter(
        inspect_saved=inspect_saved,
        pair=pair or default_pair,  # type: ignore[arg-type]
        install=install or default_install,  # type: ignore[arg-type]
        refresh=refresh,  # type: ignore[arg-type]
        is_memory_fresh=memory.is_fresh,
        current_identity=lambda: memory.token,
        read_state=(lambda: store.read(from_disk=True)) if read_from_disk else None,
        try_fallback=try_fallback,  # type: ignore[arg-type]
        try_no_user_fallback=try_no_user_fallback,  # type: ignore[arg-type]
        on_before_pair=on_before_pair,  # type: ignore[arg-type]
        on_post_pair_check_error=on_post_pair_check_error,  # type: ignore[arg-type]
        rejected_pairing_error=rejected_pairing_error,
    )
    coordinator = PairedSessionCoordinator(
        store,
        lifecycle,
        adapter,
        input_bridge=lambda: bridge,  # type: ignore[arg-type,return-value]
    )
    return coordinator, store, lifecycle


# --- AuthLifecycle ---


def test_lifecycle_deferred_recovery_completes_once_and_respects_key() -> None:
    events: list[AuthenticationObservation] = []
    lifecycle = AuthLifecycle(events.append, ("pairing", "cookies"))

    lifecycle.mark_recovery_pending("cookies", key=("GET", "/home"))
    assert lifecycle.complete_recovery(ok=False, key=("GET", "/home")) is False
    assert lifecycle.complete_recovery(ok=True, key=("POST", "/other")) is False
    assert events == []

    assert lifecycle.complete_recovery(ok=True, key=("GET", "/home")) is True
    assert lifecycle.complete_recovery(ok=True, key=("GET", "/home")) is False
    assert _states(events) == [(AuthenticationState.AUTHENTICATED, "cookies", None, None)]


# --- run_device_pairing ---


def test_run_device_pairing_blocks_no_user_before_contacting_provider() -> None:
    started = Mock()
    closed = Mock()
    wait = Mock()

    with pytest.raises(RuntimeError, match=NO_USER_MESSAGE):
        run_device_pairing(
            input_bridge=NoUserBridge(),
            wait_for_approval=wait,
            start=started,
            close=closed,
        )

    started.assert_not_called()
    wait.assert_not_called()
    closed.assert_not_called()


def test_run_device_pairing_emits_timeout_on_non_positive_window_and_closes() -> None:
    events: list[AuthenticationObservation] = []
    lifecycle = AuthLifecycle(events.append, ("pairing",))
    closed = Mock()

    with pytest.raises(TimeoutError, match="No approval within 0s"):
        run_device_pairing(
            input_bridge=InputBridge(),
            wait_for_approval=Mock(),
            start=lambda: PairingPrompt(
                message="Open url and enter code",
                check=lambda: None,
                timeout=0,
                interval=5,
                url="https://example.invalid/pair",
                code="SECRET99",
            ),
            close=closed,
            lifecycle=lifecycle,
        )

    closed.assert_called_once()
    assert _states(events) == [(AuthenticationState.TIMED_OUT, "pairing", None, None)]


def test_run_device_pairing_forwards_approval_without_logging_secrets(caplog: pytest.LogCaptureFixture) -> None:
    expiry = datetime.now(UTC) + timedelta(seconds=120)
    captured: dict[str, object] = {}
    closed = Mock()

    def fake_wait(message: str, check: object, **kwargs: object) -> str:
        captured["message"] = message
        captured["kwargs"] = kwargs
        return "approved-token"

    with caplog.at_level(logging.DEBUG):
        result = run_device_pairing(
            input_bridge=InputBridge(),
            wait_for_approval=fake_wait,  # type: ignore[arg-type]
            start=lambda: PairingPrompt(
                message="Open https://example.invalid/pair and enter CODE42",
                check=lambda: "approved-token",
                timeout=120,
                interval=5,
                url="https://example.invalid/pair",
                code="CODE42",
                expires_at=expiry,
            ),
            close=closed,
        )

    assert result == "approved-token"
    closed.assert_called_once()
    assert captured["kwargs"] == {
        "timeout": 120,
        "interval": 5,
        "url": "https://example.invalid/pair",
        "code": "CODE42",
        "expires_at": expiry,
    }
    assert "CODE42" not in caplog.text
    assert "example.invalid" not in caplog.text


# --- PairedSessionCoordinator ---


def test_coordinator_adopts_fresh_saved_session_and_fast_paths_subsequent_calls(tmp_path: Path) -> None:
    events: list[AuthenticationObservation] = []
    memory = _FakeMemory()
    pair = Mock(side_effect=AssertionError("should not pair"))
    coordinator, store, _ = _build_coordinator(tmp_path, events=events, memory=memory, pair=pair)
    exp = time.time() + 3600
    store.write({"token": "saved-tok", "expires_at": exp})

    outcome = coordinator.authenticate()
    assert outcome.method == "pairing"
    assert memory.token == "saved-tok"
    assert _states(events) == [
        (AuthenticationState.READY, None, None, None),
        (AuthenticationState.SESSION_PRESENT, "pairing", None, None),
        (AuthenticationState.AUTHENTICATED, "pairing", None, None),
    ]

    # Fast path skips lock and emits nothing when memory is still fresh.
    events.clear()
    second = coordinator.ensure_session()
    assert second.changed is False
    assert events == []


def test_coordinator_refreshes_expired_session_and_persists_atomically(tmp_path: Path) -> None:
    events: list[AuthenticationObservation] = []
    memory = _FakeMemory()
    new_exp = time.time() + 3600
    refresh = Mock(
        return_value=PairedResult(
            session=("refreshed-tok", new_exp),
            state={"token": "refreshed-tok", "expires_at": new_exp},
        )
    )
    pair = Mock(side_effect=AssertionError("should not pair"))
    coordinator, store, _ = _build_coordinator(tmp_path, events=events, memory=memory, refresh=refresh, pair=pair)
    store.write({"token": "old-tok", "expires_at": time.time() - 10})

    outcome = coordinator.authenticate()
    assert outcome.method == "pairing"
    assert outcome.persisted is True
    assert memory.token == "refreshed-tok"
    assert store.read(from_disk=True) == {"token": "refreshed-tok", "expires_at": new_exp}
    assert _states(events) == [
        (AuthenticationState.READY, None, None, None),
        (AuthenticationState.SESSION_PRESENT, "pairing", None, None),
        (AuthenticationState.SESSION_EXPIRED, "pairing", None, None),
        (AuthenticationState.RENEWING, "pairing", None, None),
        (AuthenticationState.AUTHENTICATED, "pairing", None, None),
    ]


def test_coordinator_falls_back_to_grace_usable_token_on_transient_refresh_outage(tmp_path: Path) -> None:
    events: list[AuthenticationObservation] = []
    memory = _FakeMemory()
    refresh = Mock(side_effect=ProviderUnavailableError("upstream 503"))
    coordinator, store, _ = _build_coordinator(tmp_path, events=events, memory=memory, refresh=refresh)
    # Within 60s expiry margin, but still unexpired right now -> grace_usable=True.
    exp = time.time() + 20
    store.write({"token": "margin-tok", "expires_at": exp})

    outcome = coordinator.authenticate()
    assert outcome.method == "pairing"
    assert memory.token == "margin-tok"

    # Forced refresh must NOT use the grace token.
    with pytest.raises(ProviderUnavailableError):
        coordinator.ensure_session(force=True, rejected_identity="margin-tok")


def test_coordinator_repairs_after_refresh_denial(tmp_path: Path) -> None:
    events: list[AuthenticationObservation] = []
    memory = _FakeMemory()
    before_pair = Mock()
    refresh = Mock(return_value=None)
    coordinator, store, _ = _build_coordinator(
        tmp_path,
        events=events,
        memory=memory,
        refresh=refresh,
        on_before_pair=before_pair,
    )
    store.write({"token": "revoked-tok", "expires_at": time.time() - 10})

    outcome = coordinator.authenticate()
    assert outcome.method == "pairing"
    assert memory.token == "paired-tok"
    before_pair.assert_called_once()
    assert _states(events) == [
        (AuthenticationState.READY, None, None, None),
        (AuthenticationState.SESSION_PRESENT, "pairing", None, None),
        (AuthenticationState.SESSION_EXPIRED, "pairing", None, None),
        (AuthenticationState.RENEWING, "pairing", None, None),
        (AuthenticationState.SESSION_REJECTED, "pairing", None, None),
        (AuthenticationState.REPAIRING, "pairing", None, None),
        (AuthenticationState.AUTHENTICATED, "pairing", None, None),
    ]


def test_coordinator_adopts_concurrent_worker_refresh_under_lock(tmp_path: Path) -> None:
    """Two threads race on a rejected token; the second adopts the first's disk write without re-pairing."""
    events: list[AuthenticationObservation] = []
    memory = _FakeMemory()
    old_exp = time.time() + 3600
    memory.install("stale-tok", old_exp)
    pair = Mock(side_effect=AssertionError("second worker must adopt peer's refresh"))
    refresh = Mock(side_effect=AssertionError("second worker must adopt peer's refresh"))
    coordinator, store, _ = _build_coordinator(
        tmp_path,
        events=events,
        memory=memory,
        refresh=refresh,
        pair=pair,
        read_from_disk=True,
    )
    store.write({"token": "stale-tok", "expires_at": old_exp})

    peer_locked = threading.Event()
    release_peer = threading.Event()
    peer_store = SessionStore.for_path(tmp_path / "session.json", provider="PEER")
    fresh_exp = time.time() + 7200

    def peer_worker() -> None:
        with peer_store.lock():
            peer_locked.set()
            release_peer.wait(5)
            peer_store.write({"token": "peer-fresh-tok", "expires_at": fresh_exp})

    peer = threading.Thread(target=peer_worker)
    peer.start()
    assert peer_locked.wait(5)

    result_holder: list[object] = []

    def waiter() -> None:
        result_holder.append(coordinator.ensure_session(force=True, rejected_identity="stale-tok"))

    worker = threading.Thread(target=waiter)
    worker.start()
    time.sleep(0.08)
    release_peer.set()
    peer.join(5)
    worker.join(5)

    assert len(result_holder) == 1
    outcome = result_holder[0]
    assert outcome.adopted_from_peer is True  # type: ignore[attr-defined]
    assert memory.token == "peer-fresh-tok"
    pair.assert_not_called()
    refresh.assert_not_called()


def test_coordinator_does_not_readopt_rejected_token_left_on_disk(tmp_path: Path) -> None:
    events: list[AuthenticationObservation] = []
    memory = _FakeMemory()
    exp = time.time() + 3600
    memory.install("unsaved-bad-tok", exp)
    coordinator, store, _ = _build_coordinator(tmp_path, events=events, memory=memory, read_from_disk=True)
    # Disk still holds a previously rejected token (e.g., from an earlier failed write).
    store.write({"token": "earlier-bad-tok", "expires_at": exp})
    coordinator.record_rejected_identity("earlier-bad-tok")

    outcome = coordinator.ensure_session(force=True, rejected_identity="unsaved-bad-tok")
    assert outcome.adopted_from_peer is False
    assert memory.token == "paired-tok"


def test_coordinator_tolerates_oserror_after_spent_approval_369(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    events: list[AuthenticationObservation] = []
    memory = _FakeMemory()
    coordinator, store, _ = _build_coordinator(tmp_path, events=events, memory=memory)

    monkeypatch.setattr(
        "downstream.services._common.session_files._write_private_json",
        Mock(side_effect=OSError("disk full")),
    )

    with caplog.at_level(logging.WARNING):
        outcome = coordinator.authenticate()

    assert outcome.method == "pairing"
    assert outcome.persisted is False
    assert memory.token == "paired-tok"
    assert store.has_unsaved is True
    assert "could not be stored" in caplog.text


def test_coordinator_falls_back_to_cookies_on_no_user_bridge_and_on_rejection(tmp_path: Path) -> None:
    events: list[AuthenticationObservation] = []
    memory = _FakeMemory()
    reasons: list[FallbackReason] = []

    def try_fallback(reason: FallbackReason) -> FallbackOutcome | None:
        if reason is FallbackReason.NO_SAVED_SESSION:
            return None
        reasons.append(reason)
        if reason is FallbackReason.NO_USER:
            memory.method = "cookies"
            return FallbackOutcome("cookies", AuthenticationFailure.APPLICATION)
        if reason is FallbackReason.SESSION_REJECTED:
            memory.method = "cookies"
            return FallbackOutcome("cookies", AuthenticationFailure.AUTHENTICATION_REJECTED)
        return None

    coordinator, store, _ = _build_coordinator(
        tmp_path,
        events=events,
        memory=memory,
        bridge=NoUserBridge(),
        available_methods=("pairing", "cookies"),
        try_fallback=try_fallback,
        try_no_user_fallback=lambda: try_fallback(FallbackReason.NO_USER),
        pair=Mock(side_effect=AssertionError("must not pair without user")),
    )

    outcome = coordinator.authenticate()
    assert outcome.method == "cookies"
    assert reasons == [FallbackReason.NO_USER]
    assert _states(events) == [
        (AuthenticationState.READY, None, None, None),
        (AuthenticationState.FALLBACK, "pairing", "cookies", AuthenticationFailure.APPLICATION),
        (AuthenticationState.AUTHENTICATED, "cookies", None, None),
    ]

    # Rejected saved session also falls back with AUTHENTICATION_REJECTED.
    events.clear()
    reasons.clear()
    store.write({"token": "bad", "rejected": True})
    outcome = coordinator.authenticate()
    assert outcome.method == "cookies"
    assert reasons == [FallbackReason.SESSION_REJECTED]
    assert _states(events) == [
        (AuthenticationState.READY, None, None, None),
        (AuthenticationState.SESSION_PRESENT, "pairing", None, None),
        (AuthenticationState.SESSION_REJECTED, "pairing", None, None),
        (AuthenticationState.FALLBACK, "pairing", "cookies", AuthenticationFailure.AUTHENTICATION_REJECTED),
        (AuthenticationState.AUTHENTICATED, "cookies", None, None),
    ]


def test_coordinator_propagates_unsafe_file_and_busy_lock_without_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[AuthenticationObservation] = []
    memory = _FakeMemory()
    fallback = Mock(return_value="cookies")
    coordinator, _, _ = _build_coordinator(
        tmp_path,
        events=events,
        memory=memory,
        available_methods=("pairing", "cookies"),
        try_fallback=fallback,
    )
    session_file = tmp_path / "session.json"
    session_file.write_text('{"token":"x","expires_at":9999999999}')
    os.chmod(session_file, 0o644)

    with pytest.raises(UnsafeSessionFileError):
        coordinator.authenticate()
    fallback.assert_not_called()

    os.chmod(session_file, 0o600)
    monkeypatch.setattr("downstream.services._common.session_files.SESSION_LOCK_TIMEOUT_SECONDS", 0)
    peer = SessionStore.for_path(session_file, provider="PEER")
    held = threading.Event()
    release = threading.Event()

    def hold() -> None:
        with peer.lock():
            held.set()
            release.wait(5)

    thread = threading.Thread(target=hold)
    thread.start()
    assert held.wait(5)
    try:
        with pytest.raises(SessionFileBusyError):
            coordinator.authenticate()
    finally:
        release.set()
        thread.join(5)
    fallback.assert_not_called()


def test_coordinator_post_pair_rejection_and_check_error_hook(tmp_path: Path) -> None:
    events: list[AuthenticationObservation] = []
    memory = _FakeMemory()
    coordinator, _, _ = _build_coordinator(
        tmp_path,
        events=events,
        memory=memory,
        rejected_pairing_error="Provider refused new pairing",
    )
    coordinator = PairedSessionCoordinator(
        coordinator._store,
        coordinator.lifecycle,
        PairedSessionAdapter(
            inspect_saved=coordinator._adapter.inspect_saved,
            pair=coordinator._adapter.pair,
            verify_paired=lambda _session: False,
            rejected_pairing_error="Provider refused new pairing",
        ),
        input_bridge=lambda: InputBridge(),
    )
    with pytest.raises(ValueError, match="Provider refused new pairing"):
        coordinator.authenticate()
    assert not (tmp_path / "session.json").exists()
    assert _states(events) == [
        (AuthenticationState.READY, None, None, None),
        (AuthenticationState.SESSION_REJECTED, "pairing", None, None),
    ]

    # Transient post-pair check error invokes on_post_pair_check_error before re-raising.
    events.clear()
    saved_on_error: list[PairedResult[tuple[str, float]]] = []
    coordinator2, store2, _ = _build_coordinator(
        tmp_path,
        events=events,
        memory=memory,
        install=Mock(side_effect=ProviderUnavailableError("503")),
        on_post_pair_check_error=lambda paired, _err: (
            saved_on_error.append(paired),
            store2.write(paired.state) if paired.state else None,
        ),
    )
    # Wire verify_paired so provider check runs before persistence.
    coordinator2 = PairedSessionCoordinator(
        store2,
        coordinator2.lifecycle,
        PairedSessionAdapter(
            inspect_saved=coordinator2._adapter.inspect_saved,
            pair=coordinator2._adapter.pair,
            verify_paired=Mock(side_effect=ProviderUnavailableError("503")),
            on_post_pair_check_error=coordinator2._adapter.on_post_pair_check_error,
        ),
        input_bridge=lambda: None,
    )
    with pytest.raises(ProviderUnavailableError):
        coordinator2.authenticate()
    assert len(saved_on_error) == 1
    assert store2.read(from_disk=True)["token"] == "paired-tok"  # type: ignore[index]


def test_coordinator_rechecks_grace_expiry_after_refresh_outage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [1_000.0]
    monkeypatch.setattr("downstream.services._common.paired_auth.time.time", lambda: now[0])
    events: list[AuthenticationObservation] = []
    memory = _FakeMemory()

    def slow_refresh(_state: dict[str, object]) -> PairedResult[tuple[str, float]] | None:
        now[0] = 1_050.0  # Token expires while refresh is in flight.
        raise ProviderUnavailableError("upstream 503")

    coordinator, store, _ = _build_coordinator(tmp_path, events=events, memory=memory, refresh=slow_refresh)
    store.write({"token": "margin-tok", "expires_at": 1_020.0})

    with pytest.raises(ProviderUnavailableError):
        coordinator.authenticate()
    assert memory.token is None


def test_coordinator_handles_unhashable_saved_identity_without_type_error(tmp_path: Path) -> None:
    events: list[AuthenticationObservation] = []
    memory = _FakeMemory()
    store = SessionStore.for_path(tmp_path / "session.json", provider="TEST")
    lifecycle = AuthLifecycle(events.append, ("pairing",))
    coordinator = PairedSessionCoordinator(
        store,
        lifecycle,
        PairedSessionAdapter(
            inspect_saved=lambda state: SavedSession(SavedSessionStatus.EXPIRED, identity=state.get("token")),
            pair=lambda _prior: PairedResult(session="fresh", state={"token": "fresh"}),
            install=lambda token: (setattr(memory, "token", token), True)[1],
        ),
        input_bridge=lambda: InputBridge(),
    )
    store.write({"token": ["unhashable", "list"]})

    outcome = coordinator.authenticate()
    assert outcome.method == "pairing"
    assert memory.token == "fresh"


def test_coordinator_writes_before_installing_so_unsafe_file_never_poisons_memory(tmp_path: Path) -> None:
    events: list[AuthenticationObservation] = []
    memory = _FakeMemory()
    coordinator, _, _ = _build_coordinator(tmp_path, events=events, memory=memory)
    session_file = tmp_path / "session.json"

    def sabotage_during_pair(_prior: dict[str, object] | None) -> PairedResult[tuple[str, float]]:
        session_file.write_text("{}")
        os.chmod(session_file, 0o644)
        exp = time.time() + 3600
        return PairedResult(session=("leaked-tok", exp), state={"token": "leaked-tok", "expires_at": exp})

    coordinator = PairedSessionCoordinator(
        coordinator._store,
        coordinator.lifecycle,
        PairedSessionAdapter(
            inspect_saved=coordinator._adapter.inspect_saved,
            pair=sabotage_during_pair,
            install=coordinator._adapter.install,
            is_memory_fresh=memory.is_fresh,
        ),
        input_bridge=lambda: InputBridge(),
    )

    with pytest.raises(UnsafeSessionFileError):
        coordinator.authenticate()
    assert memory.token is None
    with pytest.raises(UnsafeSessionFileError):
        coordinator.ensure_session()


def test_coordinator_publishes_authenticated_before_releasing_session_lock(tmp_path: Path) -> None:
    store = SessionStore.for_path(tmp_path / "session.json", provider="TEST")
    exp = time.time() + 3600
    store.write({"token": "saved-tok", "expires_at": exp})
    lock_held_at_authenticated: list[bool] = []

    def observe(obs: AuthenticationObservation) -> None:
        if obs.state is AuthenticationState.AUTHENTICATED:
            # Verify from another thread that the SessionStore lock is still held during publication.
            busy: list[bool] = []

            def probe() -> None:
                try:
                    with store.lock(timeout=0):
                        busy.append(False)
                except SessionFileBusyError:
                    busy.append(True)

            thread = threading.Thread(target=probe)
            thread.start()
            thread.join(5)
            lock_held_at_authenticated.append(busy == [True])

    lifecycle = AuthLifecycle(observe, ("pairing",))
    coordinator = PairedSessionCoordinator(
        store,
        lifecycle,
        PairedSessionAdapter(
            inspect_saved=lambda state: SavedSession(SavedSessionStatus.USABLE, identity=state["token"], session=state),
            pair=Mock(side_effect=AssertionError("should not pair")),
        ),
        input_bridge=lambda: InputBridge(),
    )

    coordinator.authenticate()
    assert lock_held_at_authenticated == [True]


def test_coordinator_needs_renewal_skips_session_expired_observation(tmp_path: Path) -> None:
    events: list[AuthenticationObservation] = []
    store = SessionStore.for_path(tmp_path / "session.json", provider="TEST")
    store.write({"token": "old"})
    lifecycle = AuthLifecycle(events.append, ("pairing",))
    coordinator = PairedSessionCoordinator(
        store,
        lifecycle,
        PairedSessionAdapter(
            inspect_saved=lambda state: SavedSession(SavedSessionStatus.NEEDS_RENEWAL, identity=state["token"]),
            refresh=lambda _state: PairedResult(session="new", state={"token": "new"}),
            pair=Mock(side_effect=AssertionError("should not pair")),
        ),
        input_bridge=lambda: InputBridge(),
    )

    coordinator.authenticate()
    assert _states(events) == [
        (AuthenticationState.READY, None, None, None),
        (AuthenticationState.SESSION_PRESENT, "pairing", None, None),
        (AuthenticationState.RENEWING, "pairing", None, None),
        (AuthenticationState.AUTHENTICATED, "pairing", None, None),
    ]


def test_saved_session_usable_requires_payload() -> None:
    with pytest.raises(ValueError, match="must include a session payload"):
        SavedSession(SavedSessionStatus.USABLE, identity="tok", session=None)


def test_coordinator_does_not_adopt_stale_disk_token_after_failed_refresh_write(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[AuthenticationObservation] = []
    memory = _FakeMemory()
    exp = time.time() + 3600
    refreshed_tokens = iter(
        [
            PairedResult(session=("tok-2", exp), state={"token": "tok-2", "expires_at": exp}),
            PairedResult(session=("tok-3", exp), state={"token": "tok-3", "expires_at": exp}),
        ]
    )
    coordinator, store, _ = _build_coordinator(
        tmp_path,
        events=events,
        memory=memory,
        refresh=lambda _state: next(refreshed_tokens),
        read_from_disk=True,
    )
    store.write({"token": "tok-1", "expires_at": exp})
    memory.install("tok-1", exp)

    monkeypatch.setattr(
        "downstream.services._common.session_files._write_private_json",
        Mock(side_effect=OSError("read-only")),
    )
    first = coordinator.ensure_session(force=True, rejected_identity="tok-1")
    assert first.persisted is False
    assert memory.token == "tok-2"

    # Next forced recovery must NOT adopt stale disk tok-1 as a peer's newer refresh.
    second = coordinator.ensure_session(force=True, rejected_identity="tok-2")
    assert second.adopted_from_peer is False
    assert memory.token == "tok-3"


def test_coordinator_rejects_unsafe_file_before_verify_paired(tmp_path: Path) -> None:
    events: list[AuthenticationObservation] = []
    store = SessionStore.for_path(tmp_path / "session.json", provider="TEST")
    session_file = tmp_path / "session.json"
    verify = Mock(return_value=True)

    def pair_and_sabotage(_prior: dict[str, object] | None) -> PairedResult[str]:
        session_file.write_text("{}")
        os.chmod(session_file, 0o644)
        return PairedResult(session="paired", state={"token": "paired"})

    coordinator = PairedSessionCoordinator(
        store,
        AuthLifecycle(events.append, ("pairing",)),
        PairedSessionAdapter(
            inspect_saved=lambda state: SavedSession(SavedSessionStatus.USABLE, session=str(state["token"])),
            pair=pair_and_sabotage,
            verify_paired=verify,
        ),
        input_bridge=lambda: InputBridge(),
    )

    with pytest.raises(UnsafeSessionFileError):
        coordinator.authenticate()
    verify.assert_not_called()


def test_coordinator_skips_early_user_check_when_no_user_fallback_is_absent(tmp_path: Path) -> None:
    events: list[AuthenticationObservation] = []
    store = SessionStore.for_path(tmp_path / "session.json", provider="TEST")
    adopted: list[str] = []

    def pair_that_adopts(_prior: dict[str, object] | None) -> PairedResult[str]:
        adopted.append("adopted-under-lock")
        return PairedResult(session="peer-session")

    coordinator = PairedSessionCoordinator(
        store,
        AuthLifecycle(events.append, ("pairing", "cookies")),
        PairedSessionAdapter(
            inspect_saved=lambda state: SavedSession(SavedSessionStatus.USABLE, session=str(state["token"])),
            pair=pair_that_adopts,
            try_fallback=lambda _reason: None,
        ),
        input_bridge=lambda: NoUserBridge(),
    )

    outcome = coordinator.authenticate()
    assert outcome.method == "pairing"
    assert adopted == ["adopted-under-lock"]


# --- execute_with_auth_retry (#169) ---


def test_execute_with_auth_retry_recovers_once_on_401_and_never_loops(tmp_path: Path) -> None:
    del tmp_path
    events: list[AuthenticationObservation] = []
    lifecycle = AuthLifecycle(events.append, ("pairing", "cookies"))
    replies = iter([SimpleNamespace(status_code=401), SimpleNamespace(status_code=200)])
    recover = Mock(return_value="pairing")

    response = execute_with_auth_retry(
        lifecycle,
        lambda: next(replies),
        is_rejected=lambda r: r.status_code == 401,
        is_success=lambda r: 200 <= r.status_code < 300,
        recover=recover,
    )

    assert response.status_code == 200
    recover.assert_called_once()
    assert _states(events) == [
        (AuthenticationState.SESSION_REJECTED, "pairing", None, None),
        (AuthenticationState.AUTHENTICATED, "pairing", None, None),
    ]

    # Persistent 401: only ONE retry, emits retry rejection, completes later on a 200.
    events.clear()
    recover2 = Mock(return_value="cookies")
    replies2 = iter([SimpleNamespace(status_code=401), SimpleNamespace(status_code=401)])
    second = execute_with_auth_retry(
        lifecycle,
        lambda: next(replies2),
        is_rejected=lambda r: r.status_code == 401,
        is_success=lambda r: 200 <= r.status_code < 300,
        recover=recover2,
        observe_retry_rejection=True,
    )
    assert second.status_code == 401
    recover2.assert_called_once()
    assert _states(events) == [
        (AuthenticationState.SESSION_REJECTED, "pairing", None, None),
        (AuthenticationState.SESSION_REJECTED, "cookies", None, None),
    ]

    # Next request succeeds -> deferred AUTHENTICATED fires for the recovered method.
    events.clear()
    third = execute_with_auth_retry(
        lifecycle,
        lambda: SimpleNamespace(status_code=200),
        is_rejected=lambda r: r.status_code == 401,
        is_success=lambda r: 200 <= r.status_code < 300,
        recover=Mock(side_effect=AssertionError("should not recover")),
    )
    assert third.status_code == 200
    assert _states(events) == [(AuthenticationState.AUTHENTICATED, "cookies", None, None)]


def test_execute_with_auth_retry_does_not_retry_when_recovery_declines() -> None:
    events: list[AuthenticationObservation] = []
    lifecycle = AuthLifecycle(events.append, ("pairing",))
    send = Mock(return_value=SimpleNamespace(status_code=401))

    response = execute_with_auth_retry(
        lifecycle,
        send,
        is_rejected=lambda r: r.status_code == 401,
        is_success=lambda r: 200 <= r.status_code < 300,
        recover=lambda _r: None,
    )

    assert response.status_code == 401
    assert send.call_count == 1
    assert _states(events) == [(AuthenticationState.SESSION_REJECTED, "pairing", None, None)]
