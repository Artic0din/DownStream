"""Stan session state, CAS file persistence, renewal, and cookie fallback.

Collapses Stan's paired Android TV session lifecycle, web cookie exchange,
ABA generation tracking, and no-clobber hard-link persistence into one
deep provider-local module behind an explicit snapshot and callback seam.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Generator
from contextlib import contextmanager, nullcontext
from copy import copy
from dataclasses import dataclass, replace
from http.cookiejar import CookieJar
from pathlib import Path
from typing import Any

import requests
from downstream.downloader.core.authentication import AuthenticationObservation
from downstream.downloader.core.credential import Credential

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
    run_device_pairing,
)
from downstream.services._common.payloads import JsonObject, PayloadValidator, jwt_expiry
from downstream.services._common.provider_http import ProviderUnavailableError, request as provider_request
from downstream.services._common.session_files import (
    SessionFileBusyError,
    SessionFileLockError,
    SessionStore,
    UnsafeSessionFileError,
)

from .pairing import FORM_CONTENT_TYPE, DevicePairing, SessionDeniedError, _is_login_denial, renew_paired_token
from .session import REQUEST_TIMEOUT_SECONDS, RenewalDeferred


# The Android TV device profile the pairing bootstrap presents, mirroring
# the official TV app's DeviceSpec (reference/stan-androidtv-contract.md).
# The video codec is variant-specific and is added per request.
TV_DEVICE = {
    "appName": "Stan-AndroidTV",
    "appVersion": "5.24.0",
    "type": "tv",
    "manufacturer": "Google",
    "model": "AndroidTV",
    "product": "AndroidTV",
    "device": "androidtv",
    "os": "Android-14",
    "sdk": "34",
    "drm": "widevine",
    "hdcpVersion": "2.2",
    "audioCodec": "aac",
    "screenSize": "1920x1080",
    "colorSpace": "sdr",
    "timezone": "Australia/Melbourne",
}

_PAYLOAD = PayloadValidator("Stan")
_jwt_expiry = jwt_expiry
require_object = _PAYLOAD.object
require_list = _PAYLOAD.list
require_string = _PAYLOAD.string


def _select_account_profile(payload: object, preferred_profile_id: str = "") -> tuple[str, str]:
    profiles = [require_object(item, "profile") for item in require_list(payload, "profile list")]
    selected = next(
        (profile for profile in profiles if preferred_profile_id and profile.get("id") == preferred_profile_id),
        None,
    )
    if selected is None:
        selected = next((profile for profile in profiles if profile.get("isPrimary") is True), None)
    if selected is None and profiles:
        selected = profiles[0]
    if selected is None:
        raise ValueError("Stan returned no account profiles")
    return require_string(selected.get("userId"), "profile user ID"), require_string(selected.get("id"), "profile ID")


@dataclass(frozen=True, slots=True)
class SessionSnapshot:
    """Immutable snapshot of Stan's active authentication identity and playback token."""

    paired: bool = False
    session_value: str = ""
    cookie_token: str = ""
    cookie_device_id: str = ""
    cookie_profile_id: str = ""
    device_id: str = ""
    user_id: str = ""
    profile_id: str = ""
    playback_token: str = ""
    playback_token_expiry: float = 0.0
    paired_profile_id: str = ""
    paired_device_id: str = ""

    @property
    def client_id(self) -> str:
        return self.cookie_device_id or self.device_id

    @property
    def auth_method(self) -> str:
        return "pairing" if self.paired else "cookies"


@dataclass(frozen=True, slots=True)
class StreamAllocation:
    """Consistent playback token and identity snapshot captured for one /streams call."""

    token: str
    generation: int
    paired: bool
    client_id: str


@dataclass(frozen=True, slots=True)
class RequestAuth:
    """Atomic authentication context captured for one provider JSON request."""

    rejected_token: str
    method: str
    generation: int


class StanSession:
    """Coordinate Stan's paired TV session, web cookies, CAS persistence, and renewals."""

    def __init__(
        self,
        *,
        store: SessionStore | Callable[[], SessionStore],
        http: requests.Session | Callable[[], requests.Session],
        endpoint: Callable[[str, str], str],
        load_endpoints: Callable[[], None],
        observe: Callable[[AuthenticationObservation], None],
        wait_for_approval: Callable[..., JsonObject],
        apply_cookies: Callable[[CookieJar | None, Credential | None], None],
        on_identity_change: Callable[[], None],
        has_active_leases: Callable[[], bool] = lambda: False,
        input_bridge: Callable[[], object] = lambda: None,
        auth_methods: tuple[str, ...] = ("pairing", "cookies"),
        initial_state: SessionSnapshot | None = None,
    ) -> None:
        self._store_source = store
        self._http_source = http
        self._endpoint = endpoint
        self._load_endpoints = load_endpoints
        self._observe = observe
        self._lifecycle = AuthLifecycle(observe, auth_methods)  # type: ignore[arg-type]
        self._wait_for_approval = wait_for_approval
        self._apply_cookies = apply_cookies
        self._on_identity_change = on_identity_change
        self._has_active_leases = has_active_leases
        self._input_bridge = input_bridge
        self._auth_methods = auth_methods

        self.lock = threading.RLock()
        self._state: SessionSnapshot = initial_state if initial_state is not None else SessionSnapshot()
        # Bumped on every session install (cookie re-authentication, paired
        # adoption). Stream allocations capture it around the token mint and
        # at lease registration, so any identity switch — including an ABA
        # flip that restores the same values — is detected and retried.
        self._generation = 0
        self._transitioning = False
        # The last state this instance persisted (or restored); future
        # persistence compares the file against it, not the in-memory token.
        self._persisted_state: JsonObject | None = None
        self._fallback_cookies: CookieJar | None = None
        self._authentication_recovery_pending: tuple[str, int] | None = None
        self._expected_pairing_generation: int | None = None

    def _store(self) -> SessionStore:
        return self._store_source() if callable(self._store_source) else self._store_source

    def _http(self) -> requests.Session:
        return self._http_source() if callable(self._http_source) else self._http_source

    @property
    def snapshot(self) -> SessionSnapshot:
        with self.lock:
            return self._state

    @property
    def generation(self) -> int:
        with self.lock:
            return self._generation

    @property
    def persisted_state(self) -> JsonObject | None:
        return self._persisted_state

    @persisted_state.setter
    def persisted_state(self, state: JsonObject | None) -> None:
        self._persisted_state = state

    @property
    def fallback_cookies(self) -> CookieJar | None:
        with self.lock:
            return self._fallback_cookies

    def set_fallback_cookies(self, cookies: CookieJar | None) -> None:
        with self.lock:
            self._fallback_cookies = cookies

    @property
    def recovery_pending(self) -> tuple[str, int] | None:
        with self.lock:
            return self._authentication_recovery_pending

    def replace_snapshot(self, **changes: Any) -> SessionSnapshot:
        with self.lock:
            self._state = replace(self._state, **changes)
            return self._state

    def begin_session_transition(self) -> None:
        """Mark the identity transition before releasing outgoing leases.

        An allocation in flight while the registry snapshot runs must not
        register its lease against the outgoing identity afterwards: bumping
        the generation first makes its registration check refuse the lease.
        """
        with self.lock:
            self._generation += 1

    def begin_request_auth(self, *, retry_paired_denial: bool, has_jw_token: bool) -> RequestAuth:
        with self.lock:
            state = self._state
            rejected_token = state.session_value if state.paired and retry_paired_denial and not has_jw_token else ""
            return RequestAuth(
                rejected_token=rejected_token,
                method=state.auth_method,
                generation=self._generation,
            )

    def mark_recovery_pending(self, kind: str, *, preserve_tracks: bool = False) -> tuple[int, str]:
        with self.lock:
            pending = self._authentication_recovery_pending
            resolved_kind = "tracks" if preserve_tracks and pending and pending[0] == "tracks" else kind
            self._authentication_recovery_pending = (resolved_kind, self._generation)
            return self._generation, self._state.session_value

    def clear_recovery_pending(self) -> None:
        with self.lock:
            self._authentication_recovery_pending = None

    def complete_authentication_recovery(
        self,
        kind: str,
        *,
        method: str,
        generation: int | None = None,
        session_value: str | None = None,
    ) -> None:
        with self.lock:
            expected_generation = self._generation if generation is None else generation
            if self._authentication_recovery_pending != (kind, expected_generation):
                return
            if self._generation != expected_generation:
                return
            if session_value is not None and self._state.session_value != session_value:
                return
            self._authentication_recovery_pending = None
            self._lifecycle.authenticated(method)  # type: ignore[arg-type]

    def _authenticate_paired_pass(
        self,
        *,
        cookies: CookieJar | None,
        allow_cookie_defer: bool,
        had_prior_state: bool = False,
    ) -> tuple[Path | None, JsonObject | None, bool]:
        locked_info: dict[str, Any] = {
            "session_path": None,
            "state": None,
            "endpoints_loaded": False,
            "renewal_due": False,
        }
        deferred_cookies = False

        @contextmanager
        def lock_session() -> Generator[None, None, None]:
            with self._session_state_under_lock() as (session_path, state, endpoints_loaded, renewal_due):
                locked_info["session_path"] = session_path
                locked_info["state"] = state
                locked_info["endpoints_loaded"] = endpoints_loaded
                locked_info["renewal_due"] = renewal_due
                yield

        def read_state() -> JsonObject | None:
            session_path = locked_info["session_path"]
            state = locked_info["state"]
            if allow_cookie_defer and state is None and session_path is not None and os.path.lexists(session_path):
                logging.getLogger("STAN").warning(
                    "Stan ignored session file %s; it must be an owner-only (0600) regular file "
                    "holding a paired session, and it is replaced if pairing runs",
                    session_path,
                )
            return state

        def inspect_saved(state: JsonObject) -> SavedSession[JsonObject | None]:
            self._persisted_state = dict(state)
            return SavedSession(SavedSessionStatus.USABLE, session=state)

        def install(state: JsonObject | None) -> bool:
            if state is None:
                return True
            return self.adopt_or_renew_paired_session(
                state,
                endpoints_loaded=locked_info["endpoints_loaded"],
                renewal_due=locked_info["renewal_due"],
                emit_rejected=False,
            )

        def _usable_cookie_present() -> bool:
            if not allow_cookie_defer:
                return False
            session_value = next((cookie.value for cookie in cookies or [] if cookie.name == "streamco_token"), "")
            if session_value and locked_info["session_path"] is not None:
                try:
                    self.cookie_session_value(cookies)
                except ValueError:
                    # An expired or malformed export is no session, exactly as
                    # the mid-run cookie fallback treats it: pair instead.
                    return False
            return bool(session_value)

        def try_fallback(reason: FallbackReason) -> FallbackOutcome | None:
            nonlocal deferred_cookies
            if reason not in {FallbackReason.NO_SAVED_SESSION, FallbackReason.SESSION_REJECTED}:
                return None
            if _usable_cookie_present():
                deferred_cookies = True
                return FallbackOutcome("cookies", failure=None, authenticated_already_emitted=True)
            if locked_info["session_path"] is None:
                if not allow_cookie_defer:
                    raise SessionDeniedError(
                        "Stan authentication session exchange was denied; export current Australian account cookies"
                    )
                # Without a file the approval lives in memory only, so every
                # run would pair again and register another device.
                raise ValueError(
                    "Stan authentication device pairing requires services.STAN.session_file; "
                    "set it, or export current app.stan.com.au cookies to STAN.txt"
                )
            return None

        def pair(_prior: JsonObject | None) -> PairedResult[JsonObject | None]:
            if had_prior_state and locked_info["state"] is None:
                self._lifecycle.repairing("pairing")
            self.pair_interactively()
            return PairedResult(session=None)

        PairedSessionCoordinator(
            self._store(),
            self._lifecycle,
            PairedSessionAdapter(
                inspect_saved=inspect_saved,
                install=install,
                pair=pair,
                read_state=read_state,
                lock_context=lock_session,
                try_fallback=try_fallback,
            ),
            input_bridge=lambda: self._input_bridge(),  # type: ignore[arg-type,return-value]
        ).authenticate(emit_ready=False)
        return locked_info["session_path"], locked_info["state"], deferred_cookies

    def authenticate(self, cookies: CookieJar | None = None, credential: Credential | None = None) -> None:
        self._lifecycle.ready()
        fallback = CookieJar()
        for cookie in cookies or []:
            domain = cookie.domain.lstrip(".").lower()
            if cookie.name in {"streamco_token", "streamco_device_id", "streamco_profileid"} and (
                domain == "stan.com.au" or domain.endswith(".stan.com.au")
            ):
                fallback.set_cookie(copy(cookie))
        with self.lock:
            self._fallback_cookies = fallback or None
        if self._fallback_cookies is not None:
            self._lifecycle.session_present("cookies")
        # A stored paired session is the durable identity: it survives cookie
        # exports and carries its own playback device. It is adopted first so
        # an expiring STAN.txt can never strand the account.
        # Serialize the restore/renew/pair sequence per session file so a
        # concurrent run cannot overwrite this session with another pairing.
        session_path, state, deferred_cookies = self._authenticate_paired_pass(
            cookies=cookies,
            allow_cookie_defer=True,
        )
        if not deferred_cookies:
            return
        try:
            self.authenticate_cookies(
                cookies,
                self.cookie_session_value(cookies),
                credential,
                reject_denied_session=session_path is not None,
            )
        except SessionDeniedError as error:
            if session_path is None:
                raise
            install_generation = getattr(error, "install_generation", None)
            with self.lock:
                # If another authentication replaced our cookie install while
                # the exchange was in flight, leave that newer session intact.
                if install_generation is not None and self._generation != install_generation:
                    return
                # The retained cookie export was refused by Stan's login service too:
                # clear its cookies and fall through to interactive pairing instead
                # of stranding the run on the rejected cookie export.
                self._http().cookies.clear()
                self._fallback_cookies = None
            self._authenticate_paired_pass(
                cookies=None,
                allow_cookie_defer=False,
                had_prior_state=state is not None,
            )
            return
        if state is not None:
            self._lifecycle.fallback("pairing", "cookies")
        self._lifecycle.authenticated("cookies")

    @contextmanager
    def _session_state_under_lock(
        self,
    ) -> Generator[tuple[Path | None, JsonObject | None, bool, bool], None, None]:
        """Hold the session-file lock and yield its path, state, endpoint-load flag and renewal decision.

        Adopting or renewing a stored session needs the endpoint groups. When
        the state read under the lock is usable and they are not loaded, the
        lock is released for the configuration request and the state is read
        again, so a stored session never waits on that request while the lock
        is held. Only a new pairing still loads them under the lock, which it
        keeps for the whole approval anyway. The renewal decision is made once
        per locked read and handed on, so adoption never re-reads the clock
        and cannot find the token newly due while locked.
        """
        endpoints_loaded = False
        while True:
            with self._store().lock() as session_path:
                state = self.read_session_state()
                renewal_due = state is not None and self.renewal_due(state)
                usable = state is not None and not self.is_rejected_session(state)
                if endpoints_loaded or not usable:
                    yield session_path, state, endpoints_loaded, renewal_due
                    return
            self._load_endpoints()
            endpoints_loaded = True

    @staticmethod
    def cookie_session_value(cookies: CookieJar | None) -> str:
        session_value = next((cookie.value for cookie in cookies or [] if cookie.name == "streamco_token"), "")
        expiry = _jwt_expiry(session_value)
        if expiry is None:
            raise ValueError("Stan authentication requires current app.stan.com.au cookies in STAN.txt")
        if expiry <= time.time():
            raise ValueError("Stan login session expired; sign in and export STAN.txt again")
        return session_value

    def authenticate_cookies(
        self,
        cookies: CookieJar | None,
        session_value: str,
        credential: Credential | None = None,
        *,
        reject_denied_session: bool = False,
    ) -> None:
        # Read the identity cookies before touching any state: an unchanged
        # session cookie keeps its streams only when the playback identity it
        # carries is unchanged too.
        device_id = next((cookie.value for cookie in cookies or [] if cookie.name == "streamco_device_id"), "")
        profile_id = next((cookie.value for cookie in cookies or [] if cookie.name == "streamco_profileid"), "")
        with self.lock:
            current = self._state
            session_switched = session_value != current.cookie_token
            identity_changed = device_id != current.cookie_device_id or profile_id != current.cookie_profile_id

        # A re-authentication with a different cookie switches sessions:
        # existing stream locks belong to the previous one and cannot be
        # maintained with the new session's playback tokens, so release them
        # before swapping credentials. A re-export that keeps the session but
        # changes the playback device or profile severs its locks the same
        # way: the retained leases keep heartbeating under the old identity.
        if session_switched or (identity_changed and self._has_active_leases()):
            # Mark the transition before releasing the outgoing leases: an
            # allocation in flight while the registry snapshot runs must not
            # register its lease against the outgoing identity afterwards.
            self.begin_session_transition()
            self._on_identity_change()
        # The exported web session rides on the HTTP session like a browser:
        # the concurrency service resolves stream allocations against it. It
        # is installed only after the cookie has been validated, so a rejected
        # re-authentication cannot leave the jar paired with the previous
        # session's playback token.
        self._apply_cookies(cookies, credential)
        with self.lock:
            # A re-export without the device cookie keeps the previously
            # pinned fallback id: retained leases keep heartbeating under the
            # id their locks were granted, and the token exchanges refreshing
            # them must mint for the same id. Rotating it here would silently
            # detach those locks, so it is reset only when the exported device
            # cookie appears, changes, or the session itself switches.
            kept_device_id = "" if (device_id or identity_changed or session_switched) else self._state.device_id
            # The web path and the paired TV path are distinct playback
            # identities: an already-paired instance falling back to cookies
            # must not keep renewing or streaming as the TV device.
            # A new cookie belongs to a new session: never serve the previous
            # account's cached playback token for it.
            self._state = SessionSnapshot(
                paired=False,
                session_value=session_value,
                cookie_token=session_value,
                cookie_device_id=device_id,
                cookie_profile_id=profile_id,
                device_id=kept_device_id,
                user_id="",
                profile_id="",
                playback_token="",
                playback_token_expiry=0.0,
                paired_profile_id="",
                paired_device_id="",
            )
            self._authentication_recovery_pending = None
            self._generation += 1
            install_generation = self._generation
        self._http().headers.update(
            {
                "Content-Type": "application/json",
                "Origin": "https://app.stan.com.au",
                "Referer": "https://app.stan.com.au/",
            }
        )
        self._load_endpoints()

        # Exchange while the cookie is fresh so a cookie that expires during
        # browsing cannot strand playback; if the login service is down the
        # exchange stays deferred to the first stream as before. When falling
        # back from a paired session, an explicit session denial propagates so
        # the caller can fall through to interactive re-pairing instead of
        # stranding the run on the rejected cookie export.
        try:
            self.playback_session()
        except SessionDeniedError as error:
            if reject_denied_session:
                error.install_generation = install_generation  # type: ignore[attr-defined]
                raise
        except (ValueError, ProviderUnavailableError):
            pass

    def fallback_to_cookies(self, rejected_token: str) -> bool:
        self._lifecycle.session_rejected("pairing")
        with self.lock:
            cookies = self._fallback_cookies
            if not self._state.paired or self._state.session_value != rejected_token or not cookies:
                return False
        try:
            session_value = self.cookie_session_value(cookies)
        except ValueError:
            return False
        with self.lock:
            if (
                not self._state.paired
                or self._state.session_value != rejected_token
                or self._fallback_cookies is not cookies
            ):
                return False
            previous_state = self._state
            self._fallback_cookies = None
            self._transitioning = True
            self._generation += 1
        try:
            logging.getLogger("STAN").info(
                "Stan authentication path: cookie_fallback after paired authentication rejection"
            )
            try:
                self.authenticate_cookies(cookies, session_value, reject_denied_session=True)
            except SessionDeniedError as error:
                install_generation = getattr(error, "install_generation", None)
                with self.lock:
                    if install_generation is None or self._generation == install_generation:
                        self._http().cookies.clear()
                        self._state = previous_state
                        self._generation += 1
                return False
            self._lifecycle.fallback("pairing", "cookies")
            self._lifecycle.authenticated("cookies")
        finally:
            with self.lock:
                self._transitioning = False
        return True

    def read_session_state(self) -> JsonObject | None:
        """Return the stored paired session, or None when absent or malformed."""
        stored = self._store().read(from_disk=True)
        if stored is None:
            return None
        try:
            state = require_object(stored, "stored session")
            require_string(state.get("jwToken"), "stored session token")
            require_string(state.get("clientId"), "stored client id")
            require_string(state.get("deviceID"), "stored device id")
            # An unusable profile cannot adopt the session, and adopting must
            # not abort authentication mid-way: reject the state here so the
            # caller falls back to cookies or a fresh pairing.
            if not isinstance(state.get("profileId"), str):
                raise ValueError("stored session has an invalid profile")
            if "rejected" in state and not isinstance(state.get("rejected"), bool):
                raise ValueError("stored session has an invalid rejection flag")
        except (TypeError, ValueError):
            return None
        return state

    @staticmethod
    def is_rejected_session(state: JsonObject) -> bool:
        return state.get("rejected") is True

    @staticmethod
    def require_usable_paired_token(token: str) -> None:
        expiry = _jwt_expiry(token)
        if expiry is None or expiry <= time.time() + 60:
            raise ValueError("Stan returned an invalid or already expired paired session token")

    def store_session_state_required(
        self,
        state: JsonObject,
        *,
        replace_rejected: bool = False,
        expected_generation: int | None = None,
    ) -> bool:
        self.require_usable_paired_token(require_string(state.get("jwToken"), "paired session token"))
        if not isinstance(state.get("profileId"), str):
            raise ValueError("Stan paired session has an invalid profile")
        require_string(state.get("clientId"), "paired client id")
        require_string(state.get("deviceID"), "paired device id")
        if expected_generation is not None:
            with self.lock:
                if self._generation != expected_generation:
                    return False
        self.store_session_state_locked(
            state,
            replace_rejected=replace_rejected,
            expected_generation=expected_generation,
        )
        if self.read_session_state() != state:
            if expected_generation is not None:
                with self.lock:
                    if self._generation != expected_generation:
                        return False
            raise OSError("Stan could not persist the approved session")
        return True

    @classmethod
    def renewal_due(cls, state: JsonObject) -> bool:
        if cls.is_rejected_session(state):
            return False
        expiry = _jwt_expiry(require_string(state.get("jwToken"), "stored session token"))
        return expiry is not None and expiry <= time.time() + 60

    def adopt_or_renew_paired_session(
        self,
        state: JsonObject,
        *,
        endpoints_loaded: bool = False,
        renewal_due: bool | None = None,
        emit_rejected: bool = True,
    ) -> bool:
        """Adopt the stored paired session, renewing it first when expired.

        ``endpoints_loaded`` means the caller already fetched the endpoint
        groups outside the session lock, so no configuration request is made
        while the lock is held. ``renewal_due`` is the caller's decision for
        this state; None decides from the clock now.
        """
        if self.is_rejected_session(state):
            if emit_rejected:
                self._lifecycle.session_rejected("pairing")
            return False
        token = require_string(state.get("jwToken"), "stored session token")
        renewed = False
        if renewal_due is None:
            renewal_due = self.renewal_due(state)
        if renewal_due:
            self._lifecycle.session_expired("pairing")
            # The stored token is inside its refresh margin: renew through the
            # login service before adopting it.
            if not endpoints_loaded:
                self._load_endpoints()
            profile_id = state.get("profileId")
            if not isinstance(profile_id, str):
                profile_id = ""
            client_id = require_string(state.get("clientId"), "stored client id")
            device_id = require_string(state.get("deviceID"), "stored device id")
            try:
                self._lifecycle.renewing("pairing")
                state["jwToken"] = renew_paired_token(
                    self._http(),
                    self._endpoint("login", "v1"),
                    {**TV_DEVICE, "videoCodec": "h264,h265", "clientId": client_id, "deviceID": device_id},
                    token,
                    profile_id,
                )
            except SessionDeniedError:
                if emit_rejected:
                    self._lifecycle.session_rejected("pairing")
                self.mark_stored_session_rejected(
                    token=token,
                    profile_id=profile_id,
                    client_id=client_id,
                    device_id=device_id,
                )
                # A renewal the login service refuses is a dead session, not a
                # reason to stop: fall back to cookies or a fresh pairing.
                return False
            renewed = True
            state.pop("rejected", None)
            if state.get("profileId") == "":
                self.require_usable_paired_token(state["jwToken"])
                # The renewed token is already in memory: a failed write warns and the run continues.
                self.store_session_state_locked(state)
            else:
                try:
                    self.adopt_paired_session(state, load_endpoints=not endpoints_loaded)
                finally:
                    # The renewal was accepted: persist it even when adoption
                    # fails at the endpoint load, so the renewed token survives
                    # to the next run instead of being re-minted from the old.
                    self.store_session_state_locked(state)
                return True
        else:
            if state.get("profileId") == "" and not endpoints_loaded:
                self._load_endpoints()
        if state.get("profileId") == "":
            try:
                self._resolve_paired_profile(state)
            except SessionDeniedError:
                if emit_rejected:
                    self._lifecycle.session_rejected("pairing")
                self.mark_stored_session_rejected(
                    token=require_string(state.get("jwToken"), "stored session token"),
                    profile_id="",
                    client_id=require_string(state.get("clientId"), "stored client id"),
                    device_id=require_string(state.get("deviceID"), "stored device id"),
                )
                return False
            if renewed:
                self.store_session_state_locked(state)
            else:
                self.store_session_state_required(state)
        self.adopt_paired_session(state, load_endpoints=not endpoints_loaded)
        return True

    def adopt_paired_session(
        self,
        state: JsonObject,
        *,
        load_endpoints: bool = True,
        expected_generation: int | None = None,
    ) -> None:
        token = require_string(state.get("jwToken"), "paired session token")
        profile_id = state.get("profileId")
        if not isinstance(profile_id, str):
            raise ValueError("Stan paired session has an invalid profile")
        client_id = require_string(state.get("clientId"), "paired client id")
        device_id = require_string(state.get("deviceID"), "paired device id")
        expiry = _jwt_expiry(token)
        with self.lock:
            current = self._state
            identity_switched = (
                client_id != current.device_id
                or profile_id != current.paired_profile_id
                or device_id != current.paired_device_id
            )
        if self._has_active_leases() and identity_switched:
            # A different paired identity cannot maintain the previous
            # identity's locks: its heartbeats would carry the new account's
            # token to the old account's device and lock. Release them before
            # switching, exactly like the cookie re-authentication path. The
            # comparison uses stable identity fields, not the rotating token:
            # another instance's renewal of the same session must not
            # interrupt this instance's active streams. The transition is
            # marked first, so an allocation registering between the registry
            # snapshot and the install is refused by its generation check.
            with self.lock:
                if expected_generation is not None and self._generation != expected_generation:
                    return
                self._generation += 1
                if expected_generation is not None:
                    expected_generation = self._generation
            self._on_identity_change()
        with self.lock:
            if expected_generation is not None and self._generation != expected_generation:
                return
            current = self._state
            identity_changed = (
                not current.paired
                or client_id != current.device_id
                or profile_id != current.paired_profile_id
                or device_id != current.paired_device_id
            )
            # The paired token plays every role itself: it authorizes
            # catalogue reads and is the playback token for streams.
            self._state = SessionSnapshot(
                paired=True,
                session_value=token,
                cookie_token=token,
                cookie_device_id="",
                cookie_profile_id=current.cookie_profile_id,
                device_id=client_id,
                user_id=current.user_id,
                profile_id=profile_id,
                playback_token=token,
                playback_token_expiry=expiry if expiry is not None else time.time() + 30 * 60,
                paired_profile_id=profile_id,
                paired_device_id=device_id,
            )
            if identity_changed:
                self._generation += 1
        self._http().headers.update(
            {
                "Content-Type": "application/json",
                "Origin": "https://app.stan.com.au",
                "Referer": "https://app.stan.com.au/",
            }
        )
        if load_endpoints:
            self._load_endpoints()

    def pair_interactively(self) -> None:
        """Bootstrap the account with the stan.com.au/activate code flow."""
        client_id = ""
        device_id = ""

        def start() -> PairingPrompt[JsonObject]:
            nonlocal client_id, device_id
            self._load_endpoints()
            client_id = str(uuid.uuid4())
            device_id = str(uuid.uuid4())
            device = {**TV_DEVICE, "videoCodec": "h264,h265", "clientId": client_id, "deviceID": device_id}
            pairing = DevicePairing(self._http(), self._endpoint("login", "v1"), device)
            pairing.start()
            return PairingPrompt(
                message=f"Open {pairing.approval_url}, sign in, and enter code {pairing.code}",
                check=pairing.poll,
                timeout=300,
                interval=5,
                url=pairing.approval_url,
                code=pairing.code,
            )

        paired = run_device_pairing(
            input_bridge=self._input_bridge(),  # type: ignore[arg-type]
            wait_for_approval=self._wait_for_approval,
            start=start,
        )
        profile_id = paired.get("profileId")
        if profile_id is None:
            profile_id = ""
        elif not isinstance(profile_id, str):
            raise ValueError("Stan paired session has an invalid profile")
        jw_token = require_string(paired.get("jwToken"), "paired session token")
        expiry = _jwt_expiry(jw_token)
        if expiry is None or expiry <= time.time() + 60:
            raise ValueError("Stan returned an invalid or already expired paired session token")
        state: JsonObject = {
            "jwToken": jw_token,
            "profileId": profile_id,
            "clientId": client_id,
            "deviceID": device_id,
        }
        expected_generation = self._expected_pairing_generation
        if not self.store_session_state_required(
            state,
            replace_rejected=True,
            expected_generation=expected_generation,
        ):
            return
        if not profile_id:
            try:
                self._resolve_paired_profile(state)
            except SessionDeniedError:
                self.mark_stored_session_rejected(
                    token=jw_token,
                    profile_id="",
                    client_id=client_id,
                    device_id=device_id,
                )
                raise
            if not self.store_session_state_required(state, expected_generation=expected_generation):
                return
        self.adopt_paired_session(state, expected_generation=expected_generation)

    def _resolve_paired_profile(self, state: JsonObject) -> None:
        jw_token = require_string(state.get("jwToken"), "paired session token")
        response = provider_request(
            self._http(),
            "GET",
            f"{self._endpoint('accounts', 'v1')}/accounts/profiles",
            service="Stan",
            operation="pairing profile request",
            raise_on_outage=True,
            params={"jwToken": jw_token},
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
        if response.status_code == 401:
            raise SessionDeniedError("Stan approved the device but authentication denied its account profiles")
        if response.status_code >= 400:
            raise ValueError("Stan pairing profile request failed; check account access")
        try:
            payload = response.json()
        except ValueError:
            raise ValueError("Stan pairing profile request returned invalid JSON") from None
        _, state["profileId"] = _select_account_profile(payload)

    def playback_device_id(self) -> str:
        """Return the stable playback device identity.

        Stan scopes stream locks to a clientId. The web client persists one id
        in a ten-year streamco_device_id cookie, so prefer the exported value;
        otherwise pin one per session. Minting a fresh id per /streams call
        presents each request as a brand-new device, which the provider flags.
        """
        with self.lock:
            if not self._state.device_id:
                self._state = replace(
                    self._state,
                    device_id=self._state.cookie_device_id or str(uuid.uuid4()),
                )
            return self._state.device_id

    def playback_profile(self) -> tuple[str, str]:
        """Return the user and profile identifiers the web client exchanges for.

        The web login mint is bound to an account profile: a bare jwToken
        exchange yields a token the concurrency service cannot resolve, which
        it rejects with Streamco.Concurrency.VideoNotFound. The exported
        streamco_profileid cookie names the profile the web session was
        using; otherwise the account's primary profile is selected. An
        in-flight lookup can cross a re-authentication, so the session
        identity is captured before the request and a lookup that outlives
        its session is discarded rather than cached.
        """
        with self.lock:
            generation = self._generation
            cookie = self._state.cookie_token
            cookie_profile_id = self._state.cookie_profile_id
            if self._state.user_id and self._state.profile_id:
                return self._state.user_id, self._state.profile_id
        # The profiles endpoint returns a bare array, so it bypasses the
        # object-typed provider request helper.
        response = provider_request(
            self._http(),
            "GET",
            f"{self._endpoint('accounts', 'v1')}/accounts/profiles",
            service="Stan",
            operation="profile request",
            raise_on_outage=True,
            params={"jwToken": cookie},
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
        if _is_login_denial(response):
            raise SessionDeniedError(
                "Stan authentication failed: session expired or access was denied; "
                "export current Australian account cookies"
            )
        if response.status_code >= 400:
            raise ValueError("Stan profile request failed; check account access")
        try:
            payload = response.json()
        except ValueError:
            raise ValueError("Stan profile request returned invalid JSON") from None
        user_id, profile_id = _select_account_profile(payload, cookie_profile_id)
        with self.lock:
            if self._generation != generation or cookie != self._state.cookie_token:
                # The account or selected cookie profile changed while the
                # lookup was in flight: the previous session's identifiers
                # must not be cached for it.
                raise ValueError("Stan session changed during profile lookup")
            self._state = replace(self._state, user_id=user_id, profile_id=profile_id)
        return user_id, profile_id

    def playback_session(self, lock_wait: float | None = 1.0) -> str:
        """Return a freshly minted app-session token for playback.

        The cookie token authorizes catalogue reads, but playback requires the
        exchange token; the concurrency service rejects a bare-cookie exchange
        with Streamco.Concurrency.VideoNotFound, so the exchange mirrors the
        web client's device-bound mint (client, profile, browser identity).
        The exchange is deferred until the first stream so catalogue
        operations survive a login-service outage, and the exchanged token is
        refreshed once its JWT expiry (or a conservative fallback TTL) passes.

        Heartbeat callers keep the default short lock wait: a contended
        renewal raises RenewalDeferred so the lease cleanup join stays
        within budget and no untrusted credential reaches /update.
        Foreground allocation passes the full session-lock wait — transient
        contention must wait out the peer rather than abort the title
        (Codex review on #219).
        """
        with self.lock:
            generation = self._generation
            state = self._state
        if state.playback_token and state.playback_token_expiry > time.time() + 60:
            return state.playback_token
        if state.paired:
            return self.renew_playback_session(lock_wait=lock_wait)
        cookie = state.cookie_token
        user_id, profile_id = self.playback_profile()
        exchange_url = f"{self._endpoint('login', 'v1')}/sessions/web/app"
        exchange_response = provider_request(
            self._http(),
            "POST",
            exchange_url,
            service="Stan",
            operation="playback exchange",
            raise_on_outage=True,
            data={
                "clientId": self.playback_device_id(),
                "source": "play",
                "stanName": "Stan-Web",
                "appName": "Stan-Web",
                "userId": user_id,
                "profileId": profile_id,
                "jwToken": cookie,
                "type": "web",
                "manufacturer": "Google",
                "os": "MacIntel",
                "sdk": "Macintosh; Intel Mac OS X 10_15_7",
                "model": "Chrome/157.0.0.0 Safari/537.36",
                "stanVersion": "5101f4a",
                "appVersion": "5101f4a",
                "audioCodec": "aac",
                "videoCodec": "h264,av1",
                "screen": "1440x900",
                "tz": "Australia/Melbourne",
            },
            headers={"Content-Type": FORM_CONTENT_TYPE},
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
        if _is_login_denial(exchange_response):
            raise SessionDeniedError(
                "Stan authentication session exchange was denied; export current Australian account cookies"
            )
        if exchange_response.status_code >= 400:
            raise ValueError("Stan session exchange failed; check account access")
        try:
            exchange_payload = exchange_response.json()
        except ValueError:
            raise ValueError("Stan session exchange returned invalid JSON") from None
        exchanged = require_object(exchange_payload, "session exchange")
        token = require_string(exchanged.get("jwToken"), "exchanged session token")
        expiry = _jwt_expiry(token)
        if expiry is not None and expiry <= time.time() + 60:
            # An exp of zero lands here too: it is an expired token, not a
            # missing claim, so the fallback TTL must not rescue it.
            raise ValueError("Stan session exchange returned an already expired token")
        with self.lock:
            if self._generation != generation or cookie != self._state.cookie_token:
                # Re-authentication switched sessions mid-exchange; a stale
                # result must not overwrite the new session's cached token.
                raise ValueError("Stan session changed during token exchange")
            self._state = replace(
                self._state,
                playback_token=token,
                session_value=token,
                playback_token_expiry=expiry if expiry is not None else time.time() + 30 * 60,
            )
        return token

    def prepare_stream_allocation(self) -> StreamAllocation:
        """Mint a playback token and guarantee the session identity stayed stable across the mint."""
        # Pin the fallback device id before the identity snapshots so the
        # snapshots are stable across retries.
        with self.lock:
            if not self._state.device_id and not self._state.cookie_device_id:
                self._state = replace(self._state, device_id=str(uuid.uuid4()))
        for _ in range(3):
            with self.lock:
                before = (self._generation, self._state.paired, self._state.client_id)
            # Foreground allocation waits out a contended session lock rather
            # than aborting the title on the heartbeat's short deferral.
            playback_token = self.playback_session(lock_wait=None)
            # Capture the playback identity after the mint and require it to
            # be unchanged across the mint, so a re-authentication landing
            # mid-allocation cannot mix one session's token with the other's
            # request shape or device id. The generation catches account and
            # profile switches that keep the same device values, and ABA
            # flips that restore them. A flip during the mint retries the
            # allocation against the new identity instead of sending a mixed
            # request.
            with self.lock:
                paired = self._state.paired
                client_id = self._state.client_id
                if not client_id:
                    # A re-authentication may have cleared the pinned fallback
                    # id; re-pin it so the request always carries a client id,
                    # and so the re-pin itself makes the identities disagree.
                    client_id = str(uuid.uuid4())
                    self._state = replace(self._state, device_id=client_id)
                generation = self._generation
            if (generation, paired, client_id) == before:
                return StreamAllocation(
                    token=playback_token,
                    generation=generation,
                    paired=paired,
                    client_id=client_id,
                )
        raise ValueError("Stan playback identity kept changing during the stream request")

    def renew_playback_session(self, lock_wait: float | None = 1.0, *, replace_rejected: bool = False) -> str:
        """Renew the paired TV session's playback token through the login service."""
        # Snapshot the token and the session generation together under the
        # token lock: read separately, a re-authentication — even one
        # keeping the same paired identity, like a cookie refresh — can
        # land between the reads, pairing a stale token with the fresh
        # generation; the adoption below and the renewal guard would then
        # accept the pre-re-auth credential and let it overwrite or rotate
        # past the freshly installed session (Kody review on #219). The
        # generation check below also prevents an in-flight renewal from
        # crossing a cookie fallback that keeps the same paired identity.
        with self.lock:
            if self._transitioning:
                raise RenewalDeferred("Stan session renewal deferred during authentication transition")
            token = self._state.playback_token or self._state.cookie_token
            generation = self._generation
        # Take the session-file lock before rotating: when another run holds
        # it, defer the renewal to the next call rather than rotating memory
        # while the disk keeps the pre-rotation token, whose server-side
        # invalidation the next adoption then re-reads (#215). The renewal's
        # single request plus the store stay inside the lease cleanup budget,
        # and the lock is re-entrant, so the guarded store below re-acquires
        # it without blocking.
        try:
            with self._store().lock(timeout=lock_wait):
                stored = self.read_session_state()
                stored_token = stored.get("jwToken") if stored else None
                persisted_token = (self._persisted_state or {}).get("jwToken")
                with self.lock:
                    snap_for_check = self._state
                if (
                    isinstance(stored_token, str)
                    and stored_token
                    and stored_token != persisted_token
                    and stored is not None
                    and not self.is_rejected_session(stored)
                    and stored.get("profileId") == snap_for_check.paired_profile_id
                    and stored.get("clientId") == snap_for_check.device_id
                    and stored.get("deviceID") == snap_for_check.paired_device_id
                ):
                    # The file moved past the last state this instance persisted
                    # or adopted: a peer rotated the shared session while this
                    # call waited (or during an earlier deferral), and renewing
                    # with the pre-rotation token would be rejected. Adopt the
                    # peer's stored session when it is still fresh; this installs
                    # a token, not an identity, so the generation is untouched
                    # and in-flight allocations keep their leases. When the file
                    # still matches the baseline there was no peer write — any
                    # divergence is this instance's own unwritten rotation, and
                    # memory stays authoritative for the renewal below.
                    stored_expiry = _jwt_expiry(stored_token)
                    if stored_expiry is None or stored_expiry > time.time() + 60:
                        with self.lock:
                            current = self._state
                            identity_intact = (
                                self._generation == generation
                                and current.paired
                                and current.paired_profile_id == stored.get("profileId")
                                and current.device_id == stored.get("clientId")
                                and current.paired_device_id == stored.get("deviceID")
                            )
                            if identity_intact:
                                self._state = replace(
                                    current,
                                    playback_token=stored_token,
                                    session_value=stored_token,
                                    cookie_token=stored_token,
                                    playback_token_expiry=(
                                        stored_expiry if stored_expiry is not None else time.time() + 30 * 60
                                    ),
                                )
                                self._persisted_state = dict(stored)
                                return stored_token
                        # A re-authentication between the identity comparisons
                        # and the install switched sessions: the peer's
                        # old-identity token must not overwrite the new
                        # session's credentials, and falling through to the
                        # renewal would rotate the pre-change token under the
                        # new identity — the guard would discard the result
                        # while the server invalidates the peer's persisted
                        # credential. Abort with the same retryable error the
                        # renewal guard raises (Kody review on #219).
                        raise ValueError("Stan session changed during renewal")
                # Capture the full in-memory identity the renewal is made for and
                # build the request from that snapshot alone: a re-authentication
                # swapping any of it while the renewal is in flight must not have
                # the result grafted onto the new session.
                client_id = self.playback_device_id()
                with self.lock:
                    profile_id = self._state.paired_profile_id
                    device_id = self._state.paired_device_id
                try:
                    renewed = renew_paired_token(
                        self._http(),
                        self._endpoint("login", "v1"),
                        {**TV_DEVICE, "videoCodec": "h264,h265", "clientId": client_id, "deviceID": device_id},
                        token,
                        profile_id,
                    )
                except SessionDeniedError:
                    self.mark_stored_session_rejected(
                        token=token,
                        profile_id=profile_id,
                        client_id=client_id,
                        device_id=device_id,
                    )
                    raise
                expiry = _jwt_expiry(renewed)
                if expiry is not None and expiry <= time.time() + 60:
                    raise ValueError("Stan session renewal returned an already expired token")
                with self.lock:
                    current = self._state
                    identity_intact = (
                        (token == current.playback_token or token == current.cookie_token)
                        and current.paired
                        and current.device_id == client_id
                        and self._generation == generation
                        and not self._transitioning
                        and current.paired_profile_id == profile_id
                        and current.paired_device_id == device_id
                    )
                    if not identity_intact:
                        # Re-pairing or re-authentication switched sessions or the
                        # in-memory identity mid-renewal; the stale result must not
                        # overwrite the new session's token or be persisted for it.
                        raise ValueError("Stan session changed during renewal")
                    self._state = replace(
                        current,
                        playback_token=renewed,
                        session_value=renewed,
                        cookie_token=renewed,
                        playback_token_expiry=expiry if expiry is not None else time.time() + 30 * 60,
                    )

                def memory_still_holds_the_renewal() -> bool:
                    # Re-validate under the token lock inside the file lock: a
                    # re-authentication between the token install and this write (a
                    # restore of the same stored session, for example) leaves memory
                    # holding its own token, and the renewal is not this session's
                    # to persist.
                    with self.lock:
                        cur = self._state
                        return (
                            cur.playback_token == renewed
                            and cur.paired
                            and cur.device_id == client_id
                            and cur.paired_profile_id == profile_id
                            and cur.paired_device_id == device_id
                        )

                self.store_session_state_locked(
                    {
                        "jwToken": renewed,
                        "profileId": profile_id,
                        "clientId": client_id,
                        "deviceID": device_id,
                    },
                    memory_guard=memory_still_holds_the_renewal,
                    replace_rejected=replace_rejected,
                )
        except SessionFileLockError as error:
            raise RenewalDeferred("Stan session renewal deferred; session coordination is unavailable") from error
        except SessionFileBusyError as error:
            # The lock holder may be rotating the session right now, and
            # there is no guarantee the previous token stays valid after a
            # rotation — an unexpired JWT is not proof the credential is
            # still accepted. Defer without using it: the lease skips the
            # beat (heartbeat) or fails fast with a retryable error
            # (foreground) instead of sending an invalid credential to
            # /streams or /update (Kody review on #219).
            raise RenewalDeferred(
                "Stan session renewal deferred; another session operation holds the session file"
            ) from error
        return renewed

    def repair_rejected_paired_session(self, rejected_token: str) -> None:
        """Force renewal after Stan rejects an otherwise unexpired paired session."""
        try:
            with self._store().lock(timeout=REQUEST_TIMEOUT_SECONDS):
                with self.lock:
                    if self._state.session_value != rejected_token:
                        return
                    repair_generation = self._generation
                    paired_profile_id = self._state.paired_profile_id
                    device_id = self._state.device_id
                    paired_device_id = self._state.paired_device_id
                stored = self.read_session_state()
                stored_token = stored.get("jwToken") if stored is not None else None
                persisted_token = self._persisted_state.get("jwToken") if self._persisted_state is not None else None
                if (
                    isinstance(stored_token, str)
                    and stored_token
                    and stored_token != rejected_token
                    and stored_token != persisted_token
                ):
                    if stored is not None and self.is_rejected_session(stored):
                        with self.lock:
                            if self._generation != repair_generation:
                                return
                        self._persisted_state = dict(stored)
                        self._lifecycle.repairing("pairing")
                        self._pair_for_repair(repair_generation)
                        return
                    previous_persisted_state = self._persisted_state
                    self._persisted_state = dict(stored)
                    try:
                        adopted = self.adopt_or_renew_paired_session(stored)
                    except Exception:
                        self._persisted_state = previous_persisted_state
                        raise
                    if adopted:
                        return
                    with self.lock:
                        if self._generation != repair_generation:
                            return
                    self._lifecycle.repairing("pairing")
                    self._pair_for_repair(repair_generation)
                    return
                if (
                    stored is not None
                    and self.is_rejected_session(stored)
                    and stored_token == rejected_token
                    and stored.get("profileId") == paired_profile_id
                    and stored.get("clientId") == device_id
                    and stored.get("deviceID") == paired_device_id
                ):
                    with self.lock:
                        if self._generation != repair_generation:
                            return
                    self._persisted_state = dict(stored)
                    self._lifecycle.repairing("pairing")
                    self._pair_for_repair(repair_generation)
                    return
                self._lifecycle.repairing("pairing")
                try:
                    self.renew_playback_session(lock_wait=REQUEST_TIMEOUT_SECONDS, replace_rejected=True)
                except SessionDeniedError:
                    with self.lock:
                        if self._generation != repair_generation:
                            return
                    self._pair_for_repair(repair_generation)
        except SessionFileLockError as error:
            raise RenewalDeferred("Stan session repair deferred; session coordination is unavailable") from error
        except SessionFileBusyError as error:
            raise RenewalDeferred(
                "Stan session repair deferred; another session operation holds the session file"
            ) from error

    def _pair_for_repair(self, expected_generation: int) -> None:
        previous = self._expected_pairing_generation
        self._expected_pairing_generation = expected_generation
        try:
            self.pair_interactively()
        finally:
            self._expected_pairing_generation = previous

    def mark_stored_session_rejected(
        self,
        *,
        token: str,
        profile_id: str,
        client_id: str,
        device_id: str,
    ) -> None:
        """Record a login-service refusal on the stored session when it still matches.

        A paired token carries a long expiry, so a later authenticate() — such
        as an interactive sign-in after a non-interactive check saw the refusal
        — would otherwise adopt the dead file without contacting Stan. Marking
        it under the session lock lets the next run repair or fall back at
        once, while leaving any concurrent rotation or new pairing alone.
        """
        try:
            with self._store().lock(timeout=1.0) as path:
                if path is None:
                    return
                stored = self.read_session_state()
                if stored is None or self.is_rejected_session(stored):
                    return
                if (
                    stored.get("jwToken") != token
                    or stored.get("profileId") != profile_id
                    or stored.get("clientId") != client_id
                    or stored.get("deviceID") != device_id
                ):
                    return
                marked: JsonObject = {**stored, "rejected": True}
                try:
                    self._store().write(marked, strict=True)
                except UnsafeSessionFileError:
                    raise
                except (OSError, ValueError) as error:
                    if self.read_session_state() != marked:
                        logging.getLogger("STAN").warning(
                            "Stan could not record the rejected session; the next run may retry it before pairing: %s",
                            error,
                        )
                        return
                persisted = self._persisted_state
                if persisted is not None and all(
                    persisted.get(key) == stored.get(key) for key in ("jwToken", "profileId", "clientId", "deviceID")
                ):
                    self._persisted_state = dict(marked)
        except SessionFileLockError as error:
            logging.getLogger("STAN").warning(
                "Stan could not record the rejected session; session lock unavailable: %s", error
            )
            return
        except SessionFileBusyError:
            logging.getLogger("STAN").warning(
                "Stan could not record the rejected session; another session operation holds the session file"
            )
            return

    def _session_replacement_allowed(self) -> bool:
        """Report whether a fresh pairing may replace the current file.

        The file is replaceable when nothing readable is on disk, when it is
        already marked rejected, or when it still holds the exact session this
        process watched the login service refuse — that refusal is why the
        pairing ran, so that token is dead. A rotation of the same pairing
        installed in the meantime is a live credential and wins; a different
        identity is another process's file and wins too.
        """
        stored_now = self.read_session_state()
        if stored_now is None or self.is_rejected_session(stored_now):
            return True
        baseline = self._persisted_state
        if baseline is None:
            return False
        if stored_now.get("jwToken") != baseline.get("jwToken"):
            # The file rotated since the refusal: another process renewed,
            # and its live token is never replaced.
            return False
        return all(stored_now.get(key) == baseline.get(key) for key in ("profileId", "clientId", "deviceID"))

    def store_session_state_locked(
        self,
        state: JsonObject,
        *,
        memory_guard: Callable[[], bool] | None = None,
        replace_rejected: bool = False,
        expected_generation: int | None = None,
    ) -> None:
        """Persist the session under the per-file lock, surviving store errors.

        The write is skipped when the file no longer matches the last state
        this instance persisted (a newer pairing superseded it), when the
        in-memory identity changed since the write was prepared
        (memory_guard), or when the file lock stays held for a request timeout
        (authentication may be pairing; heartbeat persistence is best-effort
        and must never block lease cleanup, which joins this thread while
        holding the file lock). The last persisted state is remembered
        separately so a transient write failure cannot wedge the comparison:
        once the filesystem recovers, the next renewal compares against the
        last *successfully written* state instead of the advanced in-memory
        token, and persistence resumes.
        """
        # A one-second wait, not a request timeout: a heartbeat holding this
        # wait would stretch a beat's worst case past the lease cleanup
        # budget that close() joins with. Persistence is best-effort — under
        # contention with an active pairing the store skips and the next
        # renewal persists.
        try:
            with self._store().lock(timeout=1.0) as path:
                if path is None:
                    return
                persisted = self._persisted_state
                current = self.read_session_state()
                if replace_rejected and (current is None or self.is_rejected_session(current)):
                    # A fresh pairing replaces a file its read rejected or one
                    # already marked rejected — that rejection is why the pairing
                    # ran — whether or not this process still holds an earlier
                    # baseline: a retained baseline must not strand the new
                    # pairing's token the way a vanished file strands a renewal.
                    # A valid live file that appeared meanwhile belongs to a
                    # concurrent process and wins (the checks below).
                    pass
                elif persisted is None:
                    if current is not None or (not replace_rejected and path.exists()):
                        # A live file already exists without a matching baseline,
                        # or baseline-free renewal recovery sees an unreadable or
                        # insecure file: never overwrite it.
                        return
                else:
                    if current is None:
                        # The file vanished or became unreadable: skip, never
                        # abort the renewal that is about to play.
                        return
                    if any(current.get(key) != persisted.get(key) for key in ("profileId", "clientId", "deviceID")):
                        # Another pairing superseded the file; never overwrite it.
                        return
                    if current.get("jwToken") != persisted.get("jwToken") and not self.is_rejected_session(current):
                        # A peer instance of the same pairing renewed first and stored
                        # its rotation: adopt the file as the persistence baseline so
                        # the next renewal writes again instead of being rejected
                        # forever. The peer's token stays authoritative on disk.
                        self._persisted_state = dict(current)
                        return
                    new_expiry = _jwt_expiry(state.get("jwToken"))
                    current_expiry = _jwt_expiry(current.get("jwToken"))
                    if (
                        not replace_rejected
                        and not self.is_rejected_session(current)
                        and new_expiry is not None
                        and current_expiry is not None
                        and current_expiry > new_expiry
                    ):
                        # The stored rotation outlives this renewal; keep it so a
                        # restart in that window cannot lose a still-valid
                        # credential and force a re-pair.
                        return
                if memory_guard is not None and not memory_guard():
                    return
                if persisted is None or replace_rejected:
                    # Publish a complete file: write a same-directory temporary,
                    # then hard-link it into place — atomic and no-clobber, so a
                    # reader never sees partial JSON, a crashed write cannot
                    # leave a truncated file blocking recovery forever, and a
                    # pairing created by another process is never replaced. The
                    # session lock only excludes runs that take it; the link also
                    # refuses a writer that does not.
                    # A filesystem error warns and continues: the in-memory
                    # token is already renewed and must keep playing.
                    published = False
                    try:
                        path.parent.mkdir(parents=True, exist_ok=True)
                        descriptor, temporary_path = tempfile.mkstemp(dir=path.parent)
                        ownership_taken = False
                        try:
                            os.fchmod(descriptor, 0o600)
                            with os.fdopen(descriptor, "w", encoding="utf-8") as file:
                                ownership_taken = True
                                json.dump(state, file)
                                file.flush()
                                # The link publishes the approval at once, so its
                                # bytes must be on disk before they are visible.
                                os.fsync(file.fileno())
                            with self.lock if expected_generation is not None else nullcontext():
                                if expected_generation is not None and self._generation != expected_generation:
                                    return
                                try:
                                    os.link(temporary_path, path)
                                except FileExistsError:
                                    if replace_rejected and self._session_replacement_allowed():
                                        # The refused target is the file the read
                                        # rejected or the dead session the service
                                        # refused; a valid pairing installed meanwhile
                                        # still wins this re-check.
                                        os.replace(temporary_path, path)
                                        published = True
                                except OSError:
                                    # No hard-link support on this filesystem (FAT,
                                    # some SMB shares). A fresh pairing may replace
                                    # the file its read rejected or the dead session
                                    # the service refused (the re-verify guards a
                                    # pairing another process installed meanwhile)
                                    # because that replacement is its purpose.
                                    # Baseline-free recovery is best-effort: it
                                    # skips instead — os.replace is not no-clobber,
                                    # and an unverified target may be another
                                    # process's pairing published in the gap.
                                    if replace_rejected and self._session_replacement_allowed():
                                        os.replace(temporary_path, path)
                                        published = True
                                else:
                                    published = True
                        finally:
                            if not ownership_taken:
                                os.close(descriptor)
                            if os.path.exists(temporary_path):
                                os.unlink(temporary_path)
                        if published:
                            # The link or rename is durable only once its directory entry is.
                            # The file is already published, so a failed sync only warns:
                            # the baseline below must still advance.
                            try:
                                directory = os.open(path.parent, os.O_RDONLY)
                                try:
                                    os.fsync(directory)
                                finally:
                                    os.close(directory)
                            except PermissionError:
                                pass
                            except OSError as error:
                                logging.getLogger("STAN").warning(
                                    "Stan paired session was stored but its directory could not be synced: %s", error
                                )
                    except FileExistsError:
                        # Another process published first; never replace it.
                        return
                    except OSError as error:
                        logging.getLogger("STAN").warning(
                            "Stan paired session could not be stored; the next run restores the previous state or re-pairs: %s",
                            error,
                        )
                        return
                    if not published and not path.exists():
                        return
                    if not published:
                        # The link refused a file that appeared concurrently:
                        # another process's pairing wins. Adopt it as the
                        # persistence baseline only when it is a rotation of
                        # this same pairing; a foreign identity must not become
                        # the baseline, or the next renewal's identity checks
                        # would pass against it and overwrite it.
                        stored_now = self.read_session_state()
                        if stored_now is None:
                            return
                        if all(stored_now.get(key) == state.get(key) for key in ("profileId", "clientId", "deviceID")):
                            self._persisted_state = dict(stored_now)
                        return
                    self._persisted_state = dict(state)
                    return
                with self.lock if expected_generation is not None else nullcontext():
                    if expected_generation is not None and self._generation != expected_generation:
                        return
                    try:
                        self._store().write(state, strict=True)
                    except OSError as error:
                        if self.read_session_state() == state:
                            self._persisted_state = dict(state)
                        else:
                            logging.getLogger("STAN").warning(
                                "Stan paired session could not be stored; the next run restores the previous token: %s",
                                error,
                            )
                    else:
                        self._persisted_state = dict(state)
        except SessionFileLockError as error:
            logging.getLogger("STAN").warning("Stan paired session store skipped; session lock unavailable: %s", error)
            return
        except SessionFileBusyError:
            logging.getLogger("STAN").warning(
                "Stan paired session store skipped; another session operation holds the session file"
            )
            return
