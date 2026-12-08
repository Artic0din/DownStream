"""Deep paired-session authentication coordinator shared across streaming Services.

Sits directly above ``SessionStore`` (``session_files.py``) and centralises the
recurring paired-session authentication state machine, redacted lifecycle
observations, transient device-pairing approval flow, concurrent-worker
adoption under lock, spent-approval persistence tolerance (#369), and
single-retry-on-401 recovery (#169).

Each Service supplies a slim declarative ``PairedSessionAdapter`` of genuine
protocol hooks (inspect saved state, optional refresh, interactive pairing,
optional fallback) while keeping its own ``AUTH_METHODS``, fallback graph, and
provider-specific error redaction intact.
"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
import threading
import time
import weakref
from typing import Any, Generic, Protocol, TypeVar, cast, overload

from downstream.downloader.core.authentication import (
    AuthMethod,
    AuthenticationFailure,
    AuthenticationObservation,
    AuthenticationState,
)

if __package__:
    from .provider_http import ProviderUnavailableError
    from .session_files import ActivityBridge, JsonObject, SessionStore, ensure_user_present
else:
    from provider_http import ProviderUnavailableError  # type: ignore[import-not-found,no-redef]
    from session_files import (  # type: ignore[import-not-found,no-redef]
        ActivityBridge,
        JsonObject,
        SessionStore,
        ensure_user_present,
    )

__all__ = [
    "ApprovalWaiter",
    "AuthLifecycle",
    "AuthLifecycleDescriptor",
    "AuthOutcome",
    "FallbackOutcome",
    "FallbackReason",
    "PairedResult",
    "PairedSessionAdapter",
    "PairedSessionCoordinator",
    "PairingPrompt",
    "SavedSession",
    "SavedSessionStatus",
    "execute_with_auth_retry",
    "run_device_pairing",
]

T = TypeVar("T")
TSession = TypeVar("TSession")
TResponse = TypeVar("TResponse")


def _hashable_identity(value: object) -> object | None:
    if value is None:
        return None
    try:
        hash(value)
    except TypeError:
        return None
    return value


class ApprovalWaiter(Protocol):
    """Core approval-wait callable matching ``Service.wait_for_approval``."""

    def __call__(
        self,
        message: str,
        check: Callable[[], T | None],
        *,
        timeout: float,
        interval: float = ...,
        url: str | None = None,
        code: str | None = None,
        expires_at: datetime | None = None,
    ) -> T: ...


class SavedSessionStatus(StrEnum):
    """Classification of a persisted paired-session payload read from disk."""

    USABLE = "usable"
    NEEDS_RENEWAL = "needs_renewal"
    EXPIRED = "expired"
    REJECTED = "rejected"
    INVALID = "invalid"


class FallbackReason(StrEnum):
    """Why the coordinator is offering control to a Service's secondary auth method."""

    NO_SAVED_SESSION = "no_saved_session"
    SESSION_REJECTED = "session_rejected"
    NEW_PAIRING_REJECTED = "new_pairing_rejected"
    SESSION_INVALID = "session_invalid"
    NO_USER = "no_user"
    FORCED_RECOVERY = "forced_recovery"


@dataclass(frozen=True, slots=True)
class SavedSession(Generic[TSession]):
    """Outcome of parsing and checking a saved paired-session payload."""

    status: SavedSessionStatus
    identity: object = None
    session: TSession | None = None
    grace_expires_at: float | None = None
    method: AuthMethod = "pairing"

    def __post_init__(self) -> None:
        if self.status is SavedSessionStatus.USABLE and self.session is None:
            raise ValueError("SavedSession with status USABLE must include a session payload")


@dataclass(frozen=True, slots=True)
class PairedResult(Generic[TSession]):
    """Result of refreshing or interactively pairing a session."""

    session: TSession
    state: JsonObject | None = None
    method: AuthMethod = "pairing"


@dataclass(frozen=True, slots=True)
class FallbackOutcome:
    """Result of falling back from pairing to a Service's secondary auth method."""

    method: AuthMethod
    failure: AuthenticationFailure | None = AuthenticationFailure.AUTHENTICATION_REJECTED
    emit_authenticated: bool = False
    authenticated_already_emitted: bool = False


@dataclass(frozen=True, slots=True)
class AuthOutcome:
    """Summary returned by ``PairedSessionCoordinator.ensure_session``."""

    method: AuthMethod
    changed: bool
    adopted_from_peer: bool = False
    persisted: bool = True
    authenticated_emitted: bool = False
    fallback_reason: FallbackReason | None = None


@dataclass(frozen=True, slots=True)
class PairingPrompt(Generic[T]):
    """Transient user-approval details produced by starting a provider ``DevicePairing``."""

    message: str
    check: Callable[[], T | None]
    timeout: float
    interval: float
    url: str
    code: str
    expires_at: datetime | None = None


class AuthLifecycleDescriptor:
    """Lazy per-instance descriptor binding an ``AuthLifecycle`` to a Service instance."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._instances: weakref.WeakKeyDictionary[object, AuthLifecycle] = weakref.WeakKeyDictionary()

    @overload
    def __get__(self, instance: None, owner: type[object]) -> AuthLifecycleDescriptor: ...
    @overload
    def __get__(self, instance: object, owner: type[object]) -> AuthLifecycle: ...

    def __get__(self, instance: object | None, owner: type[object]) -> AuthLifecycleDescriptor | AuthLifecycle:
        if instance is None:
            return self
        with self._lock:
            lifecycle = self._instances.get(instance)
            if lifecycle is None:
                owner_ref = weakref.ref(instance)

                def observe(observation: AuthenticationObservation) -> None:
                    resolved = owner_ref()
                    if resolved is not None:
                        resolved.observe_authentication(observation)  # type: ignore[attr-defined]

                available = cast(tuple[AuthMethod, ...], getattr(instance, "AUTH_METHODS", ("pairing",)))
                lifecycle = AuthLifecycle(observe, available)
                self._instances[instance] = lifecycle
            return lifecycle


class AuthLifecycle:
    """Emit redacted authentication observations and track deferred recovery completion."""

    @classmethod
    def descriptor(cls) -> AuthLifecycleDescriptor:
        """Declare a class-level ``AuthLifecycle`` bound lazily per Service instance."""
        return AuthLifecycleDescriptor()

    def __init__(
        self,
        observe: Callable[[AuthenticationObservation], None] | None,
        available_methods: tuple[AuthMethod, ...],
    ) -> None:
        self._observe = observe
        self._available_methods = available_methods
        self._pending_recovery_method: AuthMethod | None = None
        self._pending_recovery_key: object = None

    @property
    def pending_recovery_method(self) -> AuthMethod | None:
        return self._pending_recovery_method

    @property
    def pending_recovery_key(self) -> object:
        return self._pending_recovery_key

    def emit(self, observation: AuthenticationObservation) -> None:
        if self._observe is not None:
            self._observe(observation)

    def ready(self) -> None:
        self.emit(AuthenticationObservation(AuthenticationState.READY, available_methods=self._available_methods))

    def session_present(self, method: AuthMethod = "pairing") -> None:
        self.emit(AuthenticationObservation(AuthenticationState.SESSION_PRESENT, method=method))

    def session_expired(self, method: AuthMethod = "pairing") -> None:
        self.emit(AuthenticationObservation(AuthenticationState.SESSION_EXPIRED, method=method))

    def session_rejected(self, method: AuthMethod = "pairing") -> None:
        self.emit(AuthenticationObservation(AuthenticationState.SESSION_REJECTED, method=method))

    def renewing(self, method: AuthMethod = "pairing") -> None:
        self.emit(AuthenticationObservation(AuthenticationState.RENEWING, method=method))

    def repairing(self, method: AuthMethod = "pairing") -> None:
        self.emit(AuthenticationObservation(AuthenticationState.REPAIRING, method=method))

    def fallback(
        self,
        method: AuthMethod,
        next_method: AuthMethod,
        *,
        failure: AuthenticationFailure = AuthenticationFailure.AUTHENTICATION_REJECTED,
    ) -> None:
        self.emit(
            AuthenticationObservation(
                AuthenticationState.FALLBACK,
                method=method,
                next_method=next_method,
                failure=failure,
            )
        )

    def timed_out(self, method: AuthMethod = "pairing") -> None:
        self.emit(AuthenticationObservation(AuthenticationState.TIMED_OUT, method=method))

    def authenticated(self, method: AuthMethod = "pairing") -> None:
        self.emit(AuthenticationObservation(AuthenticationState.AUTHENTICATED, method=method))
        self.clear_recovery_pending()

    def mark_recovery_pending(self, method: AuthMethod, *, key: object = None) -> None:
        self._pending_recovery_method = method
        self._pending_recovery_key = key

    def clear_recovery_pending(self) -> None:
        self._pending_recovery_method = None
        self._pending_recovery_key = None

    def complete_recovery(
        self,
        *,
        ok: bool,
        method: AuthMethod | None = None,
        key: object = None,
    ) -> bool:
        pending = self._pending_recovery_method
        if not ok or pending is None:
            return False
        if self._pending_recovery_key is not None and self._pending_recovery_key != key:
            return False
        self.authenticated(method or pending)
        return True


def run_device_pairing(
    *,
    input_bridge: ActivityBridge | None,
    wait_for_approval: ApprovalWaiter | None,
    start: Callable[[], PairingPrompt[T]],
    close: Callable[[], None] | None = None,
    lifecycle: AuthLifecycle | None = None,
    missing_handler_error: str = "Device pairing requires an approval handler",
) -> T:
    """Enforce user presence, start pairing, wait for transient approval, and clean up.

    Approval URLs and codes are forwarded exclusively to ``wait_for_approval`` and
    never written to any durable logger.
    """
    ensure_user_present(input_bridge)
    if wait_for_approval is None:
        raise RuntimeError(missing_handler_error)
    try:
        prompt = start()
        if prompt.timeout <= 0:
            if lifecycle is not None:
                lifecycle.timed_out("pairing")
            raise TimeoutError("No approval within 0s")
        kwargs: dict[str, Any] = {
            "timeout": prompt.timeout,
            "interval": prompt.interval,
            "url": prompt.url,
            "code": prompt.code,
        }
        if prompt.expires_at is not None:
            kwargs["expires_at"] = prompt.expires_at
        return wait_for_approval(prompt.message, prompt.check, **kwargs)
    finally:
        if close is not None:
            close()


ALL_SAVED_STATUSES = frozenset(SavedSessionStatus)


@dataclass(frozen=True, slots=True)
class PairedSessionAdapter(Generic[TSession]):
    """Declarative protocol hooks supplied by one streaming Service."""

    inspect_saved: Callable[[JsonObject], SavedSession[TSession]]
    pair: Callable[[JsonObject | None], PairedResult[TSession]]
    install: Callable[[TSession], bool] | None = None
    verify_paired: Callable[[TSession], bool] | None = None
    commit_paired: Callable[[TSession], None] | None = None
    refresh: Callable[[JsonObject], PairedResult[TSession] | None] | None = None
    is_memory_fresh: Callable[[], bool] | None = None
    current_identity: Callable[[], object | None] | None = None
    read_state: Callable[[], JsonObject | None] | None = None
    lock_context: Callable[[], AbstractContextManager[object]] | None = None
    try_fallback: Callable[[FallbackReason], FallbackOutcome | AuthMethod | None] | None = None
    try_no_user_fallback: Callable[[], FallbackOutcome | AuthMethod | None] | None = None
    on_before_pair: Callable[[JsonObject | None], None] | None = None
    on_post_pair_check_error: Callable[[PairedResult[TSession], Exception], None] | None = None
    repair_states: frozenset[SavedSessionStatus] = ALL_SAVED_STATUSES
    rejected_pairing_error: str = "Paired authentication session was not accepted"


def _normalize_fallback(
    result: FallbackOutcome | AuthMethod | None,
    default_failure: AuthenticationFailure | None,
) -> FallbackOutcome | None:
    if result is None:
        return None
    if isinstance(result, FallbackOutcome):
        return result
    return FallbackOutcome(method=result, failure=default_failure)


class PairedSessionCoordinator(Generic[TSession]):
    """Coordinate locked paired-session restore, renewal, fallback, and interactive pairing."""

    def __init__(
        self,
        store: SessionStore,
        lifecycle: AuthLifecycle,
        adapter: PairedSessionAdapter[TSession],
        *,
        input_bridge: Callable[[], ActivityBridge | None],
    ) -> None:
        self._store = store
        self._lifecycle = lifecycle
        self._adapter = adapter
        self._input_bridge = input_bridge
        self._rejected_ids: set[object] = set()

    @property
    def lifecycle(self) -> AuthLifecycle:
        return self._lifecycle

    def record_rejected_identity(self, identity: object) -> None:
        """Remember a hashable rejected token/identity so an unsaved file cannot resurrect it."""
        key = _hashable_identity(identity)
        if key is not None:
            self._rejected_ids.add(key)

    def _read_saved_state(self) -> JsonObject | None:
        if self._adapter.read_state is not None:
            return self._adapter.read_state()
        return self._store.read()

    def _install_session(self, session: TSession) -> bool:
        if self._adapter.install is None:
            return True
        return self._adapter.install(session)

    def _attempt_fallback(
        self,
        reason: FallbackReason,
        default_failure: AuthenticationFailure | None,
        *,
        source_method: AuthMethod = "pairing",
    ) -> FallbackOutcome | None:
        if self._adapter.try_fallback is None:
            return None
        outcome = _normalize_fallback(self._adapter.try_fallback(reason), default_failure)
        if outcome is None:
            return None
        if outcome.failure is not None and outcome.method != source_method:
            self._lifecycle.fallback(source_method, outcome.method, failure=outcome.failure)
        if outcome.emit_authenticated:
            self._lifecycle.authenticated(outcome.method)
        return outcome

    def _acquire_lock(self) -> AbstractContextManager[object]:
        if self._adapter.lock_context is not None:
            return self._adapter.lock_context()
        return self._store.lock()

    def _finalize(self, outcome: AuthOutcome, *, emit_authenticated: bool) -> AuthOutcome:
        if emit_authenticated and not outcome.authenticated_emitted:
            self._lifecycle.authenticated(outcome.method)
            return AuthOutcome(
                method=outcome.method,
                changed=outcome.changed,
                adopted_from_peer=outcome.adopted_from_peer,
                persisted=outcome.persisted,
                authenticated_emitted=True,
                fallback_reason=outcome.fallback_reason,
            )
        return outcome

    def authenticate(self, *, emit_ready: bool = True, emit_authenticated: bool = True) -> AuthOutcome:
        """Run the full initial authentication sequence: READY -> locked ensure_session -> AUTHENTICATED."""
        if emit_ready:
            self._lifecycle.ready()
        return self._run(force=False, rejected_identity=None, emit_authenticated=emit_authenticated)

    def ensure_session(
        self,
        *,
        force: bool = False,
        rejected_identity: object = None,
    ) -> AuthOutcome:
        """Ensure a fresh paired session (or fallback) under the SessionStore lock.

        Fast-paths when memory already holds a fresh session unless ``force=True``
        with a matching ``rejected_identity``. Under the lock, re-reads disk to
        adopt a concurrent worker's refresh/repair before renewing, falling back,
        or starting interactive pairing.
        """
        return self._run(force=force, rejected_identity=rejected_identity, emit_authenticated=False)

    def _run(
        self,
        *,
        force: bool,
        rejected_identity: object,
        emit_authenticated: bool,
    ) -> AuthOutcome:
        current_id = self._adapter.current_identity() if self._adapter.current_identity is not None else None
        had_active = current_id is not None

        if self._adapter.is_memory_fresh is not None and self._adapter.is_memory_fresh():
            if not force or (rejected_identity is not None and current_id != rejected_identity):
                if emit_authenticated:
                    with self._acquire_lock():
                        return self._finalize(
                            AuthOutcome(method="pairing", changed=False),
                            emit_authenticated=True,
                        )
                return AuthOutcome(method="pairing", changed=False)

        if force:
            self.record_rejected_identity(rejected_identity if rejected_identity is not None else current_id)

        effective_rejected = rejected_identity if rejected_identity is not None else current_id

        with self._acquire_lock():
            state = self._read_saved_state()
            saved_status: SavedSessionStatus | None = None
            saved_method: AuthMethod = "pairing"
            saved_identity: object = None
            if state is not None:
                outcome, saved_status, saved_method, saved_identity = self._handle_saved_state(
                    state,
                    force=force,
                    had_active=had_active,
                    effective_rejected=effective_rejected,
                )
                if outcome is not None:
                    return self._finalize(outcome, emit_authenticated=emit_authenticated)
            else:
                fallback = self._attempt_fallback(FallbackReason.NO_SAVED_SESSION, None)
                if fallback is not None:
                    return self._finalize(
                        AuthOutcome(
                            method=fallback.method,
                            changed=True,
                            authenticated_emitted=fallback.emit_authenticated or fallback.authenticated_already_emitted,
                            fallback_reason=FallbackReason.NO_SAVED_SESSION,
                        ),
                        emit_authenticated=emit_authenticated,
                    )

            if force:
                fallback = self._attempt_fallback(
                    FallbackReason.FORCED_RECOVERY,
                    AuthenticationFailure.AUTHENTICATION_REJECTED,
                    source_method=saved_method,
                )
                if fallback is not None:
                    return self._finalize(
                        AuthOutcome(
                            method=fallback.method,
                            changed=True,
                            authenticated_emitted=fallback.emit_authenticated or fallback.authenticated_already_emitted,
                            fallback_reason=FallbackReason.FORCED_RECOVERY,
                        ),
                        emit_authenticated=emit_authenticated,
                    )

            if self._adapter.try_no_user_fallback is not None:
                try:
                    ensure_user_present(self._input_bridge())
                except RuntimeError:
                    raw = self._adapter.try_no_user_fallback()
                    fallback = _normalize_fallback(raw, AuthenticationFailure.APPLICATION)
                    if fallback is not None:
                        if fallback.failure is not None and fallback.method != saved_method:
                            self._lifecycle.fallback(saved_method, fallback.method, failure=fallback.failure)
                        if fallback.emit_authenticated:
                            self._lifecycle.authenticated(fallback.method)
                        return self._finalize(
                            AuthOutcome(
                                method=fallback.method,
                                changed=True,
                                authenticated_emitted=(
                                    fallback.emit_authenticated or fallback.authenticated_already_emitted
                                ),
                                fallback_reason=FallbackReason.NO_USER,
                            ),
                            emit_authenticated=emit_authenticated,
                        )
                    raise

            if self._adapter.on_before_pair is not None:
                self._adapter.on_before_pair(state)
            if state is not None and saved_status is not None and saved_status in self._adapter.repair_states:
                if saved_method != "pairing":
                    self._lifecycle.fallback(
                        saved_method,
                        "pairing",
                        failure=AuthenticationFailure.AUTHENTICATION_REJECTED,
                    )
                else:
                    self._lifecycle.repairing("pairing")

            paired = self._adapter.pair(state)
            outcome = self._finish_pairing(paired, prior_identity=saved_identity)
            return self._finalize(outcome, emit_authenticated=emit_authenticated)

    def _handle_saved_state(
        self,
        state: JsonObject,
        *,
        force: bool,
        had_active: bool,
        effective_rejected: object,
    ) -> tuple[AuthOutcome | None, SavedSessionStatus, AuthMethod, object]:
        saved = self._adapter.inspect_saved(state)
        method = saved.method
        if saved.status is SavedSessionStatus.INVALID:
            fallback = self._attempt_fallback(
                FallbackReason.SESSION_INVALID,
                AuthenticationFailure.APPLICATION,
                source_method=method,
            )
            if fallback is not None:
                return (
                    AuthOutcome(
                        method=fallback.method,
                        changed=True,
                        authenticated_emitted=fallback.emit_authenticated or fallback.authenticated_already_emitted,
                        fallback_reason=FallbackReason.SESSION_INVALID,
                    ),
                    saved.status,
                    method,
                    saved.identity,
                )
            return None, saved.status, method, saved.identity

        self._lifecycle.session_present(method)

        if saved.status is SavedSessionStatus.REJECTED:
            self._lifecycle.session_rejected(method)
            fallback = self._attempt_fallback(
                FallbackReason.SESSION_REJECTED,
                AuthenticationFailure.AUTHENTICATION_REJECTED,
                source_method=method,
            )
            if fallback is not None:
                return (
                    AuthOutcome(
                        method=fallback.method,
                        changed=True,
                        authenticated_emitted=fallback.emit_authenticated or fallback.authenticated_already_emitted,
                        fallback_reason=FallbackReason.SESSION_REJECTED,
                    ),
                    saved.status,
                    method,
                    saved.identity,
                )
            return None, saved.status, method, saved.identity

        identity_key = _hashable_identity(saved.identity)
        another_worker_updated = (
            force
            and effective_rejected is not None
            and saved.identity is not None
            and saved.identity != effective_rejected
        )
        already_rejected = identity_key is not None and identity_key in self._rejected_ids

        if saved.status is SavedSessionStatus.USABLE and (not force or another_worker_updated) and not already_rejected:
            if saved.session is None:
                raise ValueError("SavedSession with status USABLE must include a session payload")
            if self._install_session(saved.session):
                if another_worker_updated and self._store.has_unsaved:
                    self._store.clear_unsaved()
                return (
                    AuthOutcome(
                        method=method,
                        changed=had_active or another_worker_updated,
                        adopted_from_peer=another_worker_updated,
                    ),
                    saved.status,
                    method,
                    saved.identity,
                )
            self._lifecycle.session_rejected(method)
            fallback = self._attempt_fallback(
                FallbackReason.SESSION_REJECTED,
                AuthenticationFailure.AUTHENTICATION_REJECTED,
                source_method=method,
            )
            if fallback is not None:
                return (
                    AuthOutcome(
                        method=fallback.method,
                        changed=True,
                        authenticated_emitted=fallback.emit_authenticated or fallback.authenticated_already_emitted,
                        fallback_reason=FallbackReason.SESSION_REJECTED,
                    ),
                    SavedSessionStatus.REJECTED,
                    method,
                    saved.identity,
                )
            return None, SavedSessionStatus.REJECTED, method, saved.identity

        if saved.status is SavedSessionStatus.EXPIRED:
            self._lifecycle.session_expired(method)
        elif saved.status is SavedSessionStatus.USABLE and self._adapter.refresh is not None:
            self._lifecycle.session_rejected(method)

        if self._adapter.refresh is None:
            return None, saved.status, method, saved.identity

        self._lifecycle.renewing(method)
        try:
            refreshed = self._adapter.refresh(state)
        except ProviderUnavailableError:
            if (
                not force
                and saved.grace_expires_at is not None
                and saved.grace_expires_at > time.time()
                and saved.session is not None
            ):
                if self._install_session(saved.session):
                    return AuthOutcome(method=method, changed=had_active), saved.status, method, saved.identity
            raise

        if refreshed is not None:
            persisted = self._store.write(refreshed.state) if refreshed.state is not None else True
            if not persisted:
                # Disk still holds the pre-refresh token; remember it so a later forced recovery
                # does not mistake that stale disk token for a concurrent worker's newer refresh.
                self.record_rejected_identity(saved.identity)
            if not self._install_session(refreshed.session):
                self._lifecycle.session_rejected(refreshed.method)
                fallback = self._attempt_fallback(
                    FallbackReason.SESSION_REJECTED,
                    AuthenticationFailure.AUTHENTICATION_REJECTED,
                    source_method=refreshed.method,
                )
                if fallback is not None:
                    return (
                        AuthOutcome(
                            method=fallback.method,
                            changed=True,
                            authenticated_emitted=fallback.emit_authenticated or fallback.authenticated_already_emitted,
                            fallback_reason=FallbackReason.SESSION_REJECTED,
                        ),
                        SavedSessionStatus.REJECTED,
                        refreshed.method,
                        saved.identity,
                    )
                return None, SavedSessionStatus.REJECTED, refreshed.method, saved.identity
            return (
                AuthOutcome(method=refreshed.method, changed=True, persisted=persisted),
                saved.status,
                refreshed.method,
                saved.identity,
            )

        self._lifecycle.session_rejected(method)
        fallback = self._attempt_fallback(
            FallbackReason.SESSION_REJECTED,
            AuthenticationFailure.AUTHENTICATION_REJECTED,
            source_method=method,
        )
        if fallback is not None:
            return (
                AuthOutcome(
                    method=fallback.method,
                    changed=True,
                    authenticated_emitted=fallback.emit_authenticated or fallback.authenticated_already_emitted,
                    fallback_reason=FallbackReason.SESSION_REJECTED,
                ),
                SavedSessionStatus.REJECTED,
                method,
                saved.identity,
            )
        return None, SavedSessionStatus.REJECTED, method, saved.identity

    def _finish_pairing(self, paired: PairedResult[TSession], *, prior_identity: object = None) -> AuthOutcome:
        if self._adapter.verify_paired is not None:
            if paired.state is not None:
                self._store.validate_existing()
            try:
                accepted = self._adapter.verify_paired(paired.session)
            except Exception as error:
                if self._adapter.on_post_pair_check_error is not None:
                    self._adapter.on_post_pair_check_error(paired, error)
                raise
            if not accepted:
                self._lifecycle.session_rejected(paired.method)
                fallback = self._attempt_fallback(
                    FallbackReason.NEW_PAIRING_REJECTED,
                    AuthenticationFailure.AUTHENTICATION_REJECTED,
                    source_method=paired.method,
                )
                if fallback is not None:
                    return AuthOutcome(
                        method=fallback.method,
                        changed=True,
                        authenticated_emitted=fallback.emit_authenticated or fallback.authenticated_already_emitted,
                        fallback_reason=FallbackReason.NEW_PAIRING_REJECTED,
                    )
                raise ValueError(self._adapter.rejected_pairing_error)
            persisted = self._store.write(paired.state) if paired.state is not None else True
            if not persisted:
                self.record_rejected_identity(prior_identity)
            if self._adapter.commit_paired is not None:
                self._adapter.commit_paired(paired.session)
            return AuthOutcome(method=paired.method, changed=True, persisted=persisted)

        persisted = self._store.write(paired.state) if paired.state is not None else True
        if not persisted:
            self.record_rejected_identity(prior_identity)
        if not self._install_session(paired.session):
            self._lifecycle.session_rejected(paired.method)
            fallback = self._attempt_fallback(
                FallbackReason.NEW_PAIRING_REJECTED,
                AuthenticationFailure.AUTHENTICATION_REJECTED,
                source_method=paired.method,
            )
            if fallback is not None:
                return AuthOutcome(
                    method=fallback.method,
                    changed=True,
                    authenticated_emitted=fallback.emit_authenticated or fallback.authenticated_already_emitted,
                    fallback_reason=FallbackReason.NEW_PAIRING_REJECTED,
                )
            raise ValueError(self._adapter.rejected_pairing_error)
        return AuthOutcome(method=paired.method, changed=True, persisted=persisted)


def execute_with_auth_retry(
    lifecycle: AuthLifecycle,
    send: Callable[[], TResponse],
    *,
    is_rejected: Callable[[TResponse], bool],
    is_success: Callable[[TResponse], bool],
    recover: Callable[[TResponse], AuthMethod | None],
    prepare: Callable[[], AuthMethod | None] | None = None,
    rejected_method: AuthMethod = "pairing",
    observe_rejection: bool = True,
    observe_retry_rejection: bool = False,
    recovery_key: object = None,
) -> TResponse:
    """Execute one provider request with single-retry-on-401 recovery (#169).

    Completes any previously pending recovery observation on the first 2xx
    response. When ``is_rejected(response)`` triggers, emits ``SESSION_REJECTED``
    (unless ``observe_rejection=False``), invokes ``recover`` once, and retries
    ``send`` at most once.
    """
    if prepare is not None:
        prepared_method = prepare()
        if prepared_method is not None:
            lifecycle.mark_recovery_pending(prepared_method, key=recovery_key)

    response = send()
    if not is_rejected(response):
        lifecycle.complete_recovery(ok=is_success(response), key=recovery_key)
        return response

    if observe_rejection:
        lifecycle.session_rejected(rejected_method)

    recovered_method = recover(response)
    if recovered_method is None:
        return response

    lifecycle.mark_recovery_pending(recovered_method, key=recovery_key)
    retried = send()
    if is_success(retried):
        lifecycle.complete_recovery(ok=True, method=recovered_method, key=recovery_key)
    elif observe_retry_rejection and is_rejected(retried):
        lifecycle.session_rejected(recovered_method)
    return retried
