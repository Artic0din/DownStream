"""Stan Australia service for current programme URLs and numeric IDs."""

from __future__ import annotations

import base64
import binascii
import json
import logging
import os
import re
import tempfile
import threading
import time
import uuid
import weakref
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager, nullcontext
from copy import copy
from http.cookiejar import CookieJar
from pathlib import Path
from typing import cast
from urllib.parse import urlsplit

import click
import requests
from langcodes import Language
from lxml.etree import _Element
from pywidevine.pssh import PSSH

from unshackle.core.constants import AnyTrack
from unshackle.core.authentication import AuthenticationFailure, AuthenticationObservation, AuthenticationState
from unshackle.core.cdm.detect import is_playready_cdm
from unshackle.core.credential import Credential
from unshackle.core.drm import Widevine
from unshackle.core.manifests import DASH
from unshackle.core.search_result import SearchResult
from unshackle.core.service import Service
from unshackle.core.titles import Episode, Movie, Movies, Series, Title_T, Titles_T
from unshackle.core.tracks import Chapter, Chapters, Tracks, Video
import retry_log_filter  # noqa: F401
from session_files import (
    ensure_outside_repository,
    ensure_user_active,
    ensure_user_present,
    SessionFileLock,
    SessionFileLockError,
    exclusive_session_lock,
    read_private_json,
    session_file_lock,
    write_private_json,
)

from .pairing import FORM_CONTENT_TYPE, DevicePairing, SessionDeniedError, _provider_url, renew_paired_token
from .session import REQUEST_TIMEOUT_SECONDS, RenewalDeferred, StreamLease


JsonObject = dict[str, object]


class _PairedStreamRejected(RuntimeError):
    def __init__(self, rejected_token: str) -> None:
        super().__init__("Stan session expired or access was denied; export current Australian account cookies")
        self.rejected_token = rejected_token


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

# Stan's PlayReady licence endpoint is a SOAP service and refuses a bare challenge.
PLAYREADY_LICENSE_HEADERS = {
    "Content-Type": "text/xml; charset=UTF-8",
    "SOAPAction": "http://schemas.microsoft.com/DRM/2007/03/protocols/AcquireLicense",
}

# Seconds a session operation waits for another run's session-file lock before
# failing, so a hung run never deadlocks another.
_SESSION_FILE_LOCK_WAIT_SECONDS = 60.0


def _session_file_lock(path: Path) -> SessionFileLock:
    """Return the shared lock using Stan's established lock-file suffix."""
    return session_file_lock(path, lock_suffix=".session-lock")


def _weak_token_provider(method: Callable[[], str]) -> Callable[[], str | None]:
    """Return a token provider that reaches its owner through a weak reference.

    A stream lease outlives normal attribute ownership (its heartbeat thread
    and atexit hook retain the lease), so a strong reference back to the
    service would prevent the service's finalizers from ever running. The
    provider returns None once the owner is gone.
    """
    weak_method = weakref.WeakMethod(method)

    def provider() -> str | None:
        resolved = weak_method()
        return resolved() if resolved is not None else None

    return provider


def _jwt_expiry(token: str) -> float | None:
    """Return the JWT exp claim as a POSIX timestamp, or None when unreadable."""
    try:
        payload_segment = token.split(".")[1]
        payload_segment += "=" * (-len(payload_segment) % 4)
        claims = json.loads(base64.urlsafe_b64decode(payload_segment))
        if not isinstance(claims, dict):
            return None
        expiry = claims.get("exp")
        if isinstance(expiry, bool) or not isinstance(expiry, (int, float)):
            return None
        return float(expiry)
    except (IndexError, TypeError, UnicodeDecodeError, OverflowError, binascii.Error, json.JSONDecodeError):
        return None


def require_object(value: object, name: str) -> JsonObject:
    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        raise ValueError(f"Stan returned invalid {name}")
    return cast(JsonObject, value)


def require_list(value: object, name: str) -> list[object]:
    if not isinstance(value, list):
        raise ValueError(f"Stan returned invalid {name}")
    return value


def require_string(value: object, name: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"Stan returned invalid {name}")
    return value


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


def require_int(value: object, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"Stan returned invalid {name}")
    return value


class STAN(Service):
    """Fetch Stan Australia metadata and Widevine or PlayReady DASH tracks.

    Authenticates with an exported browser cookie, a stored stan.com.au/activate
    paired TV session, or a fresh activation code when neither exists.
    """

    ALIASES = ("stan",)
    AUTH_METHODS = ("pairing", "cookies")
    GEOFENCE = ("AU",)
    TITLE_RE = re.compile(
        r"(?:https://(?:app|play)\.stan\.com\.au/programs/)?(?P<id>\d+)(?:/play)?/?(?:\?.*)?",
        re.IGNORECASE,
    )

    @staticmethod
    @click.command(name="STAN", short_help="https://www.stan.com.au", help=__doc__)
    @click.argument("title", type=str)
    @click.pass_context
    def cli(ctx: click.Context, title: str) -> STAN:
        return STAN(ctx, title)

    def __init__(self, ctx: click.Context, title: str) -> None:
        self.title = title
        self._session_value = ""
        self._cookie_token = ""
        self._cookie_device_id = ""
        self._cookie_profile_id = ""
        self._device_id = ""
        self._user_id = ""
        self._profile_id = ""
        self._playback_token = ""
        self._playback_token_expiry = 0.0
        self._paired = False
        self._paired_profile_id = ""
        self._paired_device_id = ""
        # Bumped on every session install (cookie re-authentication, paired
        # adoption). Stream allocations capture it around the token mint and
        # at lease registration, so any identity switch — including an ABA
        # flip that restores the same values — is detected and retried.
        self._session_generation = 0
        # The last state this instance persisted (or restored); future
        # persistence compares the file against it, not the in-memory token.
        self._persisted_state: JsonObject | None = None
        self._token_lock = threading.RLock()
        self._session_transitioning = False
        self._endpoints: JsonObject = {}
        self._stream_leases: list[StreamLease] = []
        self._stream_cleanups: list[weakref.finalize] = []
        self._fallback_cookies: CookieJar | None = None
        self._authentication_recovery_pending: tuple[str, int] | None = None
        self._expected_pairing_generation: int | None = None
        # Stan packages a stream for the one DRM system the request names,
        # and some titles carry no Widevine packaging at all, so the request
        # must follow the CDM this run loaded.
        self.drm_system = "playready" if is_playready_cdm(getattr(ctx.obj, "cdm", None)) else "widevine"
        super().__init__(ctx)

    def authenticate(self, cookies: CookieJar | None = None, credential: Credential | None = None) -> None:
        self.observe_authentication(
            AuthenticationObservation(AuthenticationState.READY, available_methods=self.AUTH_METHODS)
        )
        fallback = CookieJar()
        for cookie in cookies or []:
            domain = cookie.domain.lstrip(".").lower()
            if cookie.name in {"streamco_token", "streamco_device_id", "streamco_profileid"} and (
                domain == "stan.com.au" or domain.endswith(".stan.com.au")
            ):
                fallback.set_cookie(copy(cookie))
        self._fallback_cookies = fallback or None
        if self._fallback_cookies is not None:
            self.observe_authentication(
                AuthenticationObservation(AuthenticationState.SESSION_PRESENT, method="cookies")
            )
        # A stored paired session is the durable identity: it survives cookie
        # exports and carries its own playback device. It is adopted first so
        # an expiring STAN.txt can never strand the account.
        session_path = self._session_state_path()
        # Serialize the restore/renew/pair sequence per session file so a
        # concurrent run cannot overwrite this session with another pairing.
        with self._session_state_under_lock(session_path) as (state, endpoints_loaded, renewal_due):
            if state is None and session_path is not None and os.path.lexists(session_path):
                logging.getLogger("STAN").warning(
                    "Stan ignored session file %s; it must be an owner-only (0600) regular file "
                    "holding a paired session, and it is replaced if pairing runs",
                    session_path,
                )
            if state is not None:
                self.observe_authentication(
                    AuthenticationObservation(AuthenticationState.SESSION_PRESENT, method="pairing")
                )
                # The file's content is the persisted state this instance
                # compares future persistence against.
                self._persisted_state = dict(state)
            if state is not None and self._adopt_or_renew_paired_session(
                state, endpoints_loaded=endpoints_loaded, renewal_due=renewal_due
            ):
                self.observe_authentication(
                    AuthenticationObservation(AuthenticationState.AUTHENTICATED, method="pairing")
                )
                return
            session_value = next((cookie.value for cookie in cookies or [] if cookie.name == "streamco_token"), "")
            if session_value and session_path is not None:
                try:
                    self._cookie_session_value(cookies)
                except ValueError:
                    # An expired or malformed export is no session, exactly as
                    # the mid-run cookie fallback treats it: pair instead.
                    session_value = ""
            if not session_value:
                # No paired session and no usable cookie export: bootstrap the
                # account with the stan.com.au/activate code flow.
                if session_path is None:
                    # Without a file the approval lives in memory only, so every
                    # run would pair again and register another device.
                    raise ValueError(
                        "Stan device pairing requires services.STAN.session_file; "
                        "set it, or export current app.stan.com.au cookies to STAN.txt"
                    )
                if state is not None:
                    self.observe_authentication(
                        AuthenticationObservation(AuthenticationState.REPAIRING, method="pairing")
                    )
                self._pair_interactively()
                self.observe_authentication(
                    AuthenticationObservation(AuthenticationState.AUTHENTICATED, method="pairing")
                )
                return
        self._authenticate_cookies(cookies, self._cookie_session_value(cookies), credential)
        if state is not None:
            self.observe_authentication(
                AuthenticationObservation(
                    AuthenticationState.FALLBACK,
                    method="pairing",
                    next_method="cookies",
                    failure=AuthenticationFailure.AUTHENTICATION_REJECTED,
                )
            )
        self.observe_authentication(AuthenticationObservation(AuthenticationState.AUTHENTICATED, method="cookies"))

    @contextmanager
    def _session_state_under_lock(
        self, session_path: Path | None
    ) -> Generator[tuple[JsonObject | None, bool, bool], None, None]:
        """Hold the session-file lock and yield its state, endpoint-load flag and renewal decision.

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
            with (
                exclusive_session_lock(
                    session_path,
                    timeout=_SESSION_FILE_LOCK_WAIT_SECONDS,
                    check_active=self._check_session_wait_active,
                    lock_suffix=".session-lock",
                )
                if session_path is not None
                else nullcontext()
            ):
                state = self._read_session_state()
                renewal_due = state is not None and self._renewal_due(state)
                usable = state is not None and not self._is_rejected_session(state)
                if endpoints_loaded or not usable:
                    yield state, endpoints_loaded, renewal_due
                    return
            self._load_endpoints()
            endpoints_loaded = True

    @staticmethod
    def _cookie_session_value(cookies: CookieJar | None) -> str:
        session_value = next((cookie.value for cookie in cookies or [] if cookie.name == "streamco_token"), "")
        expiry = _jwt_expiry(session_value)
        if expiry is None:
            raise ValueError("Stan requires current app.stan.com.au cookies in STAN.txt")
        if expiry <= time.time():
            raise ValueError("Stan session expired; sign in and export STAN.txt again")
        return session_value

    def _authenticate_cookies(
        self, cookies: CookieJar | None, session_value: str, credential: Credential | None = None
    ) -> None:
        # Read the identity cookies before touching any state: an unchanged
        # session cookie keeps its streams only when the playback identity it
        # carries is unchanged too.
        device_id = next((cookie.value for cookie in cookies or [] if cookie.name == "streamco_device_id"), "")
        profile_id = next((cookie.value for cookie in cookies or [] if cookie.name == "streamco_profileid"), "")
        session_switched = session_value != self._cookie_token
        identity_changed = device_id != self._cookie_device_id or profile_id != self._cookie_profile_id

        # A re-authentication with a different cookie switches sessions:
        # existing stream locks belong to the previous one and cannot be
        # maintained with the new session's playback tokens, so release them
        # before swapping credentials. A re-export that keeps the session but
        # changes the playback device or profile severs its locks the same
        # way: the retained leases keep heartbeating under the old identity.
        if session_switched or (identity_changed and self._stream_leases):
            # Mark the transition before releasing the outgoing leases: an
            # allocation in flight while the registry snapshot runs must not
            # register its lease against the outgoing identity afterwards.
            self._begin_session_transition()
            self.close()
        # The exported web session rides on the HTTP session like a browser:
        # the concurrency service resolves stream allocations against it. It
        # is installed only after the cookie has been validated, so a rejected
        # re-authentication cannot leave the jar paired with the previous
        # session's playback token.
        super().authenticate(cookies, credential)
        with self._token_lock:
            self._cookie_token = session_value
            self._session_value = session_value
            # The web client persists one playback device identity in a
            # ten-year streamco_device_id cookie; a new export may carry a new
            # device, so re-derive on the next stream.
            self._cookie_device_id = device_id
            # The web session names its selected profile in a
            # streamco_profileid cookie; a new export may carry another
            # profile, so re-read the account profiles on the next exchange.
            self._cookie_profile_id = profile_id
            # A re-export without the device cookie keeps the previously
            # pinned fallback id: retained leases keep heartbeating under the
            # id their locks were granted, and the token exchanges refreshing
            # them must mint for the same id. Rotating it here would silently
            # detach those locks, so it is reset only when the exported device
            # cookie appears, changes, or the session itself switches.
            if device_id or identity_changed or session_switched:
                self._device_id = ""
            self._user_id = ""
            self._profile_id = ""
            # The web path and the paired TV path are distinct playback
            # identities: an already-paired instance falling back to cookies
            # must not keep renewing or streaming as the TV device.
            self._paired = False
            self._paired_profile_id = ""
            self._paired_device_id = ""
            self._authentication_recovery_pending = None
            # A new cookie belongs to a new session: never serve the previous
            # account's cached playback token for it.
            self._playback_token = ""
            self._playback_token_expiry = 0.0
            self._session_generation += 1
        self.session.headers.update(
            {
                "Content-Type": "application/json",
                "Origin": "https://app.stan.com.au",
                "Referer": "https://app.stan.com.au/",
            }
        )
        self._load_endpoints()

        # Exchange while the cookie is fresh so a cookie that expires during
        # browsing cannot strand playback; if the login service is down the
        # exchange stays deferred to the first stream as before.
        try:
            self._playback_session()
        except ValueError:
            pass

    def _fallback_to_cookies(self, rejected_token: str) -> bool:
        self.observe_authentication(AuthenticationObservation(AuthenticationState.SESSION_REJECTED, method="pairing"))
        with self._token_lock:
            cookies = self._fallback_cookies
            if not self._paired or self._session_value != rejected_token or not cookies:
                return False
        try:
            session_value = self._cookie_session_value(cookies)
        except ValueError:
            return False
        with self._token_lock:
            if not self._paired or self._session_value != rejected_token or self._fallback_cookies is not cookies:
                return False
            self._fallback_cookies = None
            self._session_transitioning = True
            self._session_generation += 1
        try:
            logging.getLogger("STAN").info(
                "Stan authentication path: cookie_fallback after paired authentication rejection"
            )
            self._authenticate_cookies(cookies, session_value)
            self.observe_authentication(
                AuthenticationObservation(
                    AuthenticationState.FALLBACK,
                    method="pairing",
                    next_method="cookies",
                    failure=AuthenticationFailure.AUTHENTICATION_REJECTED,
                )
            )
            self.observe_authentication(AuthenticationObservation(AuthenticationState.AUTHENTICATED, method="cookies"))
        finally:
            with self._token_lock:
                self._session_transitioning = False
        return True

    def _load_endpoints(self) -> None:
        """Fetch the flat service configuration and its endpoint groups."""
        config = require_object(self.config, "service configuration")
        endpoints = require_object(config.get("endpoints"), "endpoint configuration")
        self._endpoints = self._request_json(
            "GET",
            require_string(endpoints.get("config"), "configuration URL"),
            _retry_paired_denial=False,
        )

    def _session_state_path(self) -> Path | None:
        configured = self.config.get("session_file")
        if not isinstance(configured, str) or not configured:
            return None
        path = Path(configured).expanduser()
        ensure_outside_repository(path, "STAN session_file must be outside this repository")
        return path

    def _check_session_wait_active(self) -> None:
        bridge = getattr(self, "_input_bridge", None)
        if bridge is not None:
            ensure_user_active(bridge)

    def _read_session_state(self) -> JsonObject | None:
        """Return the stored paired session, or None when absent or unsafe."""
        path = self._session_state_path()
        if path is None:
            return None
        try:
            stored = read_private_json(path)
            if stored is None:
                return None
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
        except (OSError, TypeError, ValueError, json.JSONDecodeError):
            return None
        return state

    @staticmethod
    def _is_rejected_session(state: JsonObject) -> bool:
        return state.get("rejected") is True

    @staticmethod
    def _require_usable_paired_token(token: str) -> None:
        expiry = _jwt_expiry(token)
        if expiry is None or expiry <= time.time() + 60:
            raise ValueError("Stan returned an invalid or already expired paired session token")

    def _store_session_state_required(
        self,
        state: JsonObject,
        *,
        replace_rejected: bool = False,
        expected_generation: int | None = None,
    ) -> bool:
        self._require_usable_paired_token(require_string(state.get("jwToken"), "paired session token"))
        if not isinstance(state.get("profileId"), str):
            raise ValueError("Stan paired session has an invalid profile")
        require_string(state.get("clientId"), "paired client id")
        require_string(state.get("deviceID"), "paired device id")
        if expected_generation is not None:
            with self._token_lock:
                if self._session_generation != expected_generation:
                    return False
        self._store_session_state_locked(
            state,
            replace_rejected=replace_rejected,
            expected_generation=expected_generation,
        )
        if self._read_session_state() != state:
            if expected_generation is not None:
                with self._token_lock:
                    if self._session_generation != expected_generation:
                        return False
            raise OSError("Stan could not persist the approved session")
        return True

    @classmethod
    def _renewal_due(cls, state: JsonObject) -> bool:
        if cls._is_rejected_session(state):
            return False
        expiry = _jwt_expiry(require_string(state.get("jwToken"), "stored session token"))
        return expiry is not None and expiry <= time.time() + 60

    def _adopt_or_renew_paired_session(
        self, state: JsonObject, *, endpoints_loaded: bool = False, renewal_due: bool | None = None
    ) -> bool:
        """Adopt the stored paired session, renewing it first when expired.

        ``endpoints_loaded`` means the caller already fetched the endpoint
        groups outside the session lock, so no configuration request is made
        while the lock is held. ``renewal_due`` is the caller's decision for
        this state; None decides from the clock now.
        """
        if self._is_rejected_session(state):
            self.observe_authentication(
                AuthenticationObservation(AuthenticationState.SESSION_REJECTED, method="pairing")
            )
            return False
        token = require_string(state.get("jwToken"), "stored session token")
        renewed = False
        if renewal_due is None:
            renewal_due = self._renewal_due(state)
        if renewal_due:
            self.observe_authentication(
                AuthenticationObservation(AuthenticationState.SESSION_EXPIRED, method="pairing")
            )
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
                self.observe_authentication(AuthenticationObservation(AuthenticationState.RENEWING, method="pairing"))
                state["jwToken"] = renew_paired_token(
                    self.session,
                    self._endpoint("login", "v1"),
                    {**TV_DEVICE, "videoCodec": "h264,h265", "clientId": client_id, "deviceID": device_id},
                    token,
                    profile_id,
                )
            except SessionDeniedError:
                self.observe_authentication(
                    AuthenticationObservation(AuthenticationState.SESSION_REJECTED, method="pairing")
                )
                self._mark_stored_session_rejected(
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
                self._require_usable_paired_token(state["jwToken"])
                # The renewed token is already in memory: a failed write warns and the run continues.
                self._store_session_state_locked(state)
            else:
                try:
                    self._adopt_paired_session(state, load_endpoints=not endpoints_loaded)
                finally:
                    # The renewal was accepted: persist it even when adoption
                    # fails at the endpoint load, so the renewed token survives
                    # to the next run instead of being re-minted from the old.
                    self._store_session_state_locked(state)
                return True
        else:
            if state.get("profileId") == "" and not endpoints_loaded:
                self._load_endpoints()
        if state.get("profileId") == "":
            try:
                self._resolve_paired_profile(state)
            except SessionDeniedError:
                self.observe_authentication(
                    AuthenticationObservation(AuthenticationState.SESSION_REJECTED, method="pairing")
                )
                self._mark_stored_session_rejected(
                    token=require_string(state.get("jwToken"), "stored session token"),
                    profile_id="",
                    client_id=require_string(state.get("clientId"), "stored client id"),
                    device_id=require_string(state.get("deviceID"), "stored device id"),
                )
                return False
            if renewed:
                self._store_session_state_locked(state)
            else:
                self._store_session_state_required(state)
        self._adopt_paired_session(state, load_endpoints=not endpoints_loaded)
        return True

    def _begin_session_transition(self) -> None:
        """Mark the identity transition before releasing outgoing leases.

        An allocation in flight while the registry snapshot runs must not
        register its lease against the outgoing identity afterwards: bumping
        the generation first makes its registration check refuse the lease.
        """
        with self._token_lock:
            self._session_generation += 1

    def _adopt_paired_session(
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
        if self._stream_leases and (
            client_id != self._device_id or profile_id != self._paired_profile_id or device_id != self._paired_device_id
        ):
            # A different paired identity cannot maintain the previous
            # identity's locks: its heartbeats would carry the new account's
            # token to the old account's device and lock. Release them before
            # switching, exactly like the cookie re-authentication path. The
            # comparison uses stable identity fields, not the rotating token:
            # another instance's renewal of the same session must not
            # interrupt this instance's active streams. The transition is
            # marked first, so an allocation registering between the registry
            # snapshot and the install is refused by its generation check.
            with self._token_lock:
                if expected_generation is not None and self._session_generation != expected_generation:
                    return
                self._session_generation += 1
                if expected_generation is not None:
                    expected_generation = self._session_generation
            self.close()
        with self._token_lock:
            if expected_generation is not None and self._session_generation != expected_generation:
                return
            identity_changed = (
                not self._paired
                or client_id != self._device_id
                or profile_id != self._paired_profile_id
                or device_id != self._paired_device_id
            )
            self._paired = True
            self._paired_profile_id = profile_id
            self._paired_device_id = device_id
            # The paired token plays every role itself: it authorizes
            # catalogue reads and is the playback token for streams.
            self._cookie_token = token
            self._session_value = token
            self._cookie_device_id = ""
            self._device_id = client_id
            self._profile_id = profile_id
            self._playback_token = token
            self._playback_token_expiry = expiry if expiry is not None else time.time() + 30 * 60
            if identity_changed:
                self._session_generation += 1
        self.session.headers.update(
            {
                "Content-Type": "application/json",
                "Origin": "https://app.stan.com.au",
                "Referer": "https://app.stan.com.au/",
            }
        )
        if load_endpoints:
            self._load_endpoints()

    def _pair_interactively(self) -> None:
        """Bootstrap the account with the stan.com.au/activate code flow."""
        ensure_user_present(self._input_bridge)
        self._load_endpoints()
        client_id = str(uuid.uuid4())
        device_id = str(uuid.uuid4())
        device = {**TV_DEVICE, "videoCodec": "h264,h265", "clientId": client_id, "deviceID": device_id}
        pairing = DevicePairing(self.session, self._endpoint("login", "v1"), device)
        pairing.start()
        paired = self.wait_for_approval(
            f"Open {pairing.approval_url}, sign in, and enter code {pairing.code}",
            pairing.poll,
            timeout=300,
            interval=5,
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
        expected_generation = getattr(self, "_expected_pairing_generation", None)
        if not self._store_session_state_required(
            state,
            replace_rejected=True,
            expected_generation=expected_generation,
        ):
            return
        if not profile_id:
            try:
                self._resolve_paired_profile(state)
            except SessionDeniedError:
                self._mark_stored_session_rejected(
                    token=jw_token,
                    profile_id="",
                    client_id=client_id,
                    device_id=device_id,
                )
                raise
            if not self._store_session_state_required(state, expected_generation=expected_generation):
                return
        self._adopt_paired_session(state, expected_generation=expected_generation)

    def _resolve_paired_profile(self, state: JsonObject) -> None:
        jw_token = require_string(state.get("jwToken"), "paired session token")
        try:
            response = self.session.request(
                "GET",
                f"{self._endpoint('accounts', 'v1')}/accounts/profiles",
                params={"jwToken": jw_token},
                timeout=REQUEST_TIMEOUT_SECONDS,
            )
        except requests.RequestException:
            raise ValueError("Stan pairing profile request failed or returned invalid JSON") from None
        if response.status_code == 401:
            raise SessionDeniedError("Stan approved the device but denied its account profiles")
        if response.status_code >= 400:
            raise ValueError("Stan pairing profile request failed; check account access")
        try:
            payload = response.json()
        except (ValueError, json.JSONDecodeError):
            raise ValueError("Stan pairing profile request failed or returned invalid JSON") from None
        _, state["profileId"] = _select_account_profile(payload)

    def _playback_device_id(self) -> str:
        """Return the stable playback device identity.

        Stan scopes stream locks to a clientId. The web client persists one id
        in a ten-year streamco_device_id cookie, so prefer the exported value;
        otherwise pin one per session. Minting a fresh id per /streams call
        presents each request as a brand-new device, which the provider flags.
        """
        with self._token_lock:
            if not self._device_id:
                self._device_id = self._cookie_device_id or str(uuid.uuid4())
            return self._device_id

    def _playback_profile(self) -> tuple[str, str]:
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
        cookie = self._cookie_token
        with self._token_lock:
            if self._user_id and self._profile_id:
                return self._user_id, self._profile_id
        # The profiles endpoint returns a bare array, so it bypasses the
        # object-typed provider request helper.
        try:
            response = self.session.request(
                "GET",
                f"{self._endpoint('accounts', 'v1')}/accounts/profiles",
                params={"jwToken": cookie},
                timeout=REQUEST_TIMEOUT_SECONDS,
            )
            payload = response.json()
        except (requests.RequestException, ValueError, json.JSONDecodeError):
            raise ValueError("Stan profile request failed or returned invalid JSON") from None
        if response.status_code in {401, 403}:
            raise ValueError("Stan session expired or access was denied; export current Australian account cookies")
        if response.status_code >= 400:
            raise ValueError("Stan profile request failed; check account access")
        user_id, profile_id = _select_account_profile(payload, self._cookie_profile_id)
        with self._token_lock:
            if cookie != self._cookie_token:
                # The account changed while the lookup was in flight: the
                # previous account's identifiers must not be cached for it.
                raise ValueError("Stan session changed during profile lookup")
            self._user_id = user_id
            self._profile_id = profile_id
        return user_id, profile_id

    def _playback_session(self, lock_wait: float = 1.0) -> str:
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
        if self._playback_token and self._playback_token_expiry > time.time() + 60:
            return self._playback_token
        if self._paired:
            return self._renew_playback_session(lock_wait=lock_wait)
        cookie = self._cookie_token
        user_id, profile_id = self._playback_profile()
        exchange_url = f"{self._endpoint('login', 'v1')}/sessions/web/app"
        try:
            exchange_response = self.session.post(
                exchange_url,
                data={
                    "clientId": self._playback_device_id(),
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
            exchange_payload = exchange_response.json()
        except (requests.RequestException, ValueError, json.JSONDecodeError):
            raise ValueError("Stan session exchange failed or returned invalid JSON") from None
        if exchange_response.status_code in {401, 403}:
            raise ValueError("Stan session exchange was denied; export current Australian account cookies")
        if exchange_response.status_code >= 400:
            raise ValueError("Stan session exchange failed; check account access")
        exchanged = require_object(exchange_payload, "session exchange")
        token = require_string(exchanged.get("jwToken"), "exchanged session token")
        expiry = _jwt_expiry(token)
        if expiry is not None and expiry <= time.time() + 60:
            # An exp of zero lands here too: it is an expired token, not a
            # missing claim, so the fallback TTL must not rescue it.
            raise ValueError("Stan session exchange returned an already expired token")
        with self._token_lock:
            if cookie != self._cookie_token:
                # Re-authentication switched sessions mid-exchange; a stale
                # result must not overwrite the new session's cached token.
                raise ValueError("Stan session changed during token exchange")
            self._playback_token = token
            self._session_value = token
            self._playback_token_expiry = expiry if expiry is not None else time.time() + 30 * 60
        return token

    def search(self) -> Generator[SearchResult, None, None]:
        payload = self._request_json("GET", f"{self._endpoint('search', 'v12')}/search", params={"q": self.title})
        for raw_entry in require_list(payload.get("entries"), "search entries"):
            entry = require_object(raw_entry, "search entry")
            identifier = require_string(entry.get("id"), "search ID")
            yield SearchResult(
                id_=identifier,
                title=require_string(entry.get("title"), "search title"),
                description=entry.get("description") if isinstance(entry.get("description"), str) else None,
                label=entry.get("programType") if isinstance(entry.get("programType"), str) else None,
                url=f"https://app.stan.com.au/programs/{identifier}",
            )

    def get_titles(self) -> Titles_T:
        match = self.TITLE_RE.fullmatch(self.title)
        if not match:
            raise ValueError("Expected a numeric Stan program ID or programme URL")

        root = self._program(match.group("id"))
        kind = require_string(root.get("programType"), "programme type")
        if kind == "movie":
            return Movies([self._movie(root)])
        if kind == "episode":
            root = self._program(require_string(root.get("seriesId"), "episode series ID"))
            kind = require_string(root.get("programType"), "parent programme type")
        if kind != "series":
            raise ValueError(f"Stan returned unsupported programme type {kind}")

        series_title = require_string(root.get("title"), "series title")
        episodes: list[Episode] = []
        seen_pages: set[str] = set()
        for raw_season in require_list(root.get("seasons"), "season list"):
            season = require_object(raw_season, "season")
            if season.get("bonusFeature") is True or season.get("seasonNumber") == 99:
                continue
            next_url: object = season.get("url")
            while next_url:
                page_url = require_string(next_url, "season page URL")
                if page_url in seen_pages:
                    raise ValueError("Stan returned repeated season pagination")
                seen_pages.add(page_url)
                page = self._request_json("GET", page_url)
                for raw_entry in require_list(page.get("entries"), "episode list"):
                    entry = require_object(raw_entry, "episode")
                    if entry.get("programType") == "episode":
                        episodes.append(self._episode(entry, series_title))
                next_url = page.get("next")

        if not episodes:
            raise ValueError("Stan returned no available episodes for this series")
        return Series(episodes)

    def get_tracks(self, title: Title_T) -> Tracks:
        self.close()
        title.data = self._program(str(title.id))
        try:
            try:
                tracks = self.get_tracks_for_variants(title, self._get_tracks_variant)
                if tracks:
                    self._complete_authentication_recovery("tracks", method="pairing")
                return tracks
            except _PairedStreamRejected as error:
                self.close()
                repaired_pairing = not self._fallback_to_cookies(error.rejected_token)
                if repaired_pairing:
                    self._repair_rejected_paired_session(error.rejected_token)
                    with self._token_lock:
                        self._authentication_recovery_pending = ("tracks", self._session_generation)
                else:
                    self._authentication_recovery_pending = None
                try:
                    tracks = self.get_tracks_for_variants(title, self._get_tracks_variant)
                except _PairedStreamRejected as retry_error:
                    raise ValueError(str(retry_error)) from None
                if tracks:
                    self._complete_authentication_recovery("tracks", method="pairing")
                return tracks
        except Exception:
            self.close()
            raise

    def _complete_authentication_recovery(
        self,
        kind: str,
        *,
        method: str,
        generation: int | None = None,
        session_value: str | None = None,
    ) -> None:
        with self._token_lock:
            expected_generation = self._session_generation if generation is None else generation
            if self._authentication_recovery_pending != (kind, expected_generation):
                return
            if self._session_generation != expected_generation:
                return
            if session_value is not None and self._session_value != session_value:
                return
            self._authentication_recovery_pending = None
            self.observe_authentication(AuthenticationObservation(AuthenticationState.AUTHENTICATED, method=method))

    def _renew_playback_session(self, lock_wait: float = 1.0, *, replace_rejected: bool = False) -> str:
        """Renew the paired TV session's playback token through the login service."""
        # Snapshot the token and the session generation together under the
        # token lock: read separately, a re-authentication — even one
        # keeping the same paired identity, like a cookie refresh — can
        # land between the reads, pairing a stale token with the fresh
        # generation; the adoption below and the renewal guard would then
        # accept the pre-re-auth credential and let it overwrite or rotate
        # past the freshly installed session (Kody review on #219). The
        # The generation check below also prevents an in-flight renewal from
        # crossing a cookie fallback that keeps the same paired identity.
        with self._token_lock:
            if self._session_transitioning:
                raise RenewalDeferred("Stan session renewal deferred during authentication transition")
            token = self._playback_token or self._cookie_token
            generation = self._session_generation
        # Take the session-file lock before rotating: when another run holds
        # it, defer the renewal to the next call rather than rotating memory
        # while the disk keeps the pre-rotation token, whose server-side
        # invalidation the next adoption then re-reads (#215). The renewal's
        # single request plus the store stay inside the lease cleanup budget,
        # and the lock is re-entrant, so the guarded store below re-acquires
        # it without blocking.
        path = self._session_state_path()
        lock = _session_file_lock(path) if path is not None else None
        try:
            acquired = lock is None or lock.acquire(timeout=lock_wait)
        except SessionFileLockError as error:
            raise RenewalDeferred("Stan session renewal deferred; session coordination is unavailable") from error
        if not acquired:
            # The lock holder may be rotating the session right now, and
            # there is no guarantee the previous token stays valid after a
            # rotation — an unexpired JWT is not proof the credential is
            # still accepted. Defer without using it: the lease skips the
            # beat (heartbeat) or fails fast with a retryable error
            # (foreground) instead of sending an invalid credential to
            # /streams or /update (Kody review on #219).
            raise RenewalDeferred("Stan session renewal deferred; another session operation holds the session file")
        try:
            stored = self._read_session_state()
            stored_token = stored.get("jwToken") if stored else None
            persisted_token = (self._persisted_state or {}).get("jwToken")
            if (
                isinstance(stored_token, str)
                and stored_token
                and stored_token != persisted_token
                and stored is not None
                and not self._is_rejected_session(stored)
                and stored.get("profileId") == self._paired_profile_id
                and stored.get("clientId") == self._device_id
                and stored.get("deviceID") == self._paired_device_id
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
                    with self._token_lock:
                        identity_intact = (
                            self._session_generation == generation
                            and self._paired
                            and self._paired_profile_id == stored.get("profileId")
                            and self._device_id == stored.get("clientId")
                            and self._paired_device_id == stored.get("deviceID")
                        )
                        if identity_intact:
                            self._playback_token = stored_token
                            self._session_value = stored_token
                            self._cookie_token = stored_token
                            self._playback_token_expiry = (
                                stored_expiry if stored_expiry is not None else time.time() + 30 * 60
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
            client_id = self._playback_device_id()
            profile_id = self._paired_profile_id
            device_id = self._paired_device_id
            try:
                renewed = renew_paired_token(
                    self.session,
                    self._endpoint("login", "v1"),
                    {**TV_DEVICE, "videoCodec": "h264,h265", "clientId": client_id, "deviceID": device_id},
                    token,
                    profile_id,
                )
            except SessionDeniedError:
                self._mark_stored_session_rejected(
                    token=token,
                    profile_id=profile_id,
                    client_id=client_id,
                    device_id=device_id,
                )
                raise
            expiry = _jwt_expiry(renewed)
            if expiry is not None and expiry <= time.time() + 60:
                raise ValueError("Stan session renewal returned an already expired token")
            with self._token_lock:
                identity_intact = (
                    (token == self._playback_token or token == self._cookie_token)
                    and self._paired
                    and self._device_id == client_id
                    and self._session_generation == generation
                    and not self._session_transitioning
                )
                identity_intact = identity_intact and self._paired_profile_id == profile_id
                identity_intact = identity_intact and self._paired_device_id == device_id
                if not identity_intact:
                    # Re-pairing or re-authentication switched sessions or the
                    # in-memory identity mid-renewal; the stale result must not
                    # overwrite the new session's token or be persisted for it.
                    raise ValueError("Stan session changed during renewal")
                self._playback_token = renewed
                self._session_value = renewed
                self._cookie_token = renewed
                self._playback_token_expiry = expiry if expiry is not None else time.time() + 30 * 60

            def memory_still_holds_the_renewal() -> bool:
                # Re-validate under the token lock inside the file lock: a
                # re-authentication between the token install and this write (a
                # restore of the same stored session, for example) leaves memory
                # holding its own token, and the renewal is not this session's
                # to persist.
                with self._token_lock:
                    return (
                        self._playback_token == renewed
                        and self._paired
                        and self._device_id == client_id
                        and self._paired_profile_id == profile_id
                        and self._paired_device_id == device_id
                    )

            self._store_session_state_locked(
                {
                    "jwToken": renewed,
                    "profileId": profile_id,
                    "clientId": client_id,
                    "deviceID": device_id,
                },
                memory_guard=memory_still_holds_the_renewal,
                replace_rejected=replace_rejected,
            )
        finally:
            if lock is not None:
                lock.release()
        return renewed

    def _repair_rejected_paired_session(self, rejected_token: str) -> None:
        """Force renewal after Stan rejects an otherwise unexpired paired session."""
        path = self._session_state_path()
        lock = _session_file_lock(path) if path is not None else None
        try:
            acquired = lock is None or lock.acquire(timeout=REQUEST_TIMEOUT_SECONDS)
        except SessionFileLockError as error:
            raise RenewalDeferred("Stan session repair deferred; session coordination is unavailable") from error
        if not acquired:
            raise RenewalDeferred("Stan session repair deferred; another session operation holds the session file")
        try:
            with self._token_lock:
                if self._session_value != rejected_token:
                    return
                repair_generation = self._session_generation
                paired_profile_id = self._paired_profile_id
                device_id = self._device_id
                paired_device_id = self._paired_device_id
            stored = self._read_session_state()
            stored_token = stored.get("jwToken") if stored is not None else None
            persisted_token = self._persisted_state.get("jwToken") if self._persisted_state is not None else None
            if (
                isinstance(stored_token, str)
                and stored_token
                and stored_token != rejected_token
                and stored_token != persisted_token
            ):
                if stored is not None and self._is_rejected_session(stored):
                    with self._token_lock:
                        if self._session_generation != repair_generation:
                            return
                    self._persisted_state = dict(stored)
                    self.observe_authentication(
                        AuthenticationObservation(AuthenticationState.REPAIRING, method="pairing")
                    )
                    self._pair_for_repair(repair_generation)
                    return
                previous_persisted_state = self._persisted_state
                self._persisted_state = dict(stored)
                try:
                    adopted = self._adopt_or_renew_paired_session(stored)
                except Exception:
                    self._persisted_state = previous_persisted_state
                    raise
                if adopted:
                    return
                with self._token_lock:
                    if self._session_generation != repair_generation:
                        return
                self.observe_authentication(AuthenticationObservation(AuthenticationState.REPAIRING, method="pairing"))
                self._pair_for_repair(repair_generation)
                return
            if (
                stored is not None
                and self._is_rejected_session(stored)
                and stored_token == rejected_token
                and stored.get("profileId") == paired_profile_id
                and stored.get("clientId") == device_id
                and stored.get("deviceID") == paired_device_id
            ):
                with self._token_lock:
                    if self._session_generation != repair_generation:
                        return
                self._persisted_state = dict(stored)
                self.observe_authentication(AuthenticationObservation(AuthenticationState.REPAIRING, method="pairing"))
                self._pair_for_repair(repair_generation)
                return
            self.observe_authentication(AuthenticationObservation(AuthenticationState.REPAIRING, method="pairing"))
            try:
                self._renew_playback_session(lock_wait=REQUEST_TIMEOUT_SECONDS, replace_rejected=True)
            except SessionDeniedError:
                with self._token_lock:
                    if self._session_generation != repair_generation:
                        return
                self._pair_for_repair(repair_generation)
        finally:
            if lock is not None:
                lock.release()

    def _pair_for_repair(self, expected_generation: int) -> None:
        previous = getattr(self, "_expected_pairing_generation", None)
        self._expected_pairing_generation = expected_generation
        try:
            self._pair_interactively()
        finally:
            self._expected_pairing_generation = previous

    def _mark_stored_session_rejected(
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
        path = self._session_state_path()
        if path is None:
            return
        lock = _session_file_lock(path)
        try:
            acquired = lock.acquire(timeout=1.0)
        except SessionFileLockError as error:
            logging.getLogger("STAN").warning(
                "Stan could not record the rejected session; session lock unavailable: %s", error
            )
            return
        if not acquired:
            logging.getLogger("STAN").warning(
                "Stan could not record the rejected session; another session operation holds the session file"
            )
            return
        try:
            stored = self._read_session_state()
            if stored is None or self._is_rejected_session(stored):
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
                write_private_json(path, marked)
            except (OSError, ValueError) as error:
                if self._read_session_state() != marked:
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
        finally:
            lock.release()

    def _session_replacement_allowed(self) -> bool:
        """Report whether a fresh pairing may replace the current file.

        The file is replaceable when nothing readable is on disk, when it is
        already marked rejected, or when it still holds the exact session this
        process watched the login service refuse — that refusal is why the
        pairing ran, so that token is dead. A rotation of the same pairing
        installed in the meantime is a live credential and wins; a different
        identity is another process's file and wins too.
        """
        stored_now = self._read_session_state()
        if stored_now is None or self._is_rejected_session(stored_now):
            return True
        baseline = self._persisted_state
        if baseline is None:
            return False
        if stored_now.get("jwToken") != baseline.get("jwToken"):
            # The file rotated since the refusal: another process renewed,
            # and its live token is never replaced.
            return False
        return all(stored_now.get(key) == baseline.get(key) for key in ("profileId", "clientId", "deviceID"))

    def _store_session_state_locked(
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
        path = self._session_state_path()
        if path is None:
            return
        lock = _session_file_lock(path)
        # A one-second wait, not a request timeout: a heartbeat holding this
        # wait would stretch a beat's worst case past the lease cleanup
        # budget that close() joins with. Persistence is best-effort — under
        # contention with an active pairing the store skips and the next
        # renewal persists.
        try:
            acquired = lock.acquire(timeout=1.0)
        except SessionFileLockError as error:
            logging.getLogger("STAN").warning("Stan paired session store skipped; session lock unavailable: %s", error)
            return
        if not acquired:
            logging.getLogger("STAN").warning(
                "Stan paired session store skipped; another session operation holds the session file"
            )
            return
        try:
            persisted = self._persisted_state
            current = self._read_session_state()
            if replace_rejected and (current is None or self._is_rejected_session(current)):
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
                if current.get("jwToken") != persisted.get("jwToken") and not self._is_rejected_session(current):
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
                    and not self._is_rejected_session(current)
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
                            # The link publishes the approval at once, so its
                            # bytes must be on disk before they are visible.
                            file.flush()
                            os.fsync(file.fileno())
                        with self._token_lock if expected_generation is not None else nullcontext():
                            if expected_generation is not None and self._session_generation != expected_generation:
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
                    stored_now = self._read_session_state()
                    if stored_now is None:
                        return
                    if all(stored_now.get(key) == state.get(key) for key in ("profileId", "clientId", "deviceID")):
                        self._persisted_state = dict(stored_now)
                    return
                self._persisted_state = dict(state)
                return
            with self._token_lock if expected_generation is not None else nullcontext():
                if expected_generation is not None and self._session_generation != expected_generation:
                    return
                try:
                    write_private_json(path, state)
                except OSError as error:
                    logging.getLogger("STAN").warning(
                        "Stan paired session could not be stored; the next run restores the previous token: %s", error
                    )
                else:
                    self._persisted_state = dict(state)
        finally:
            lock.release()

    def _get_tracks_variant(self, title: Title_T, codec: Video.Codec | None, range_: Video.Range) -> Tracks:
        if range_ != Video.Range.SDR:
            raise ValueError("Stan web playback currently supports SDR video only")
        if codec is None or codec == Video.Codec.HEVC:
            video_codec = "h265"
        elif codec == Video.Codec.AVC:
            video_codec = "h264"
        else:
            raise ValueError("Stan supports AVC or HEVC for this web client")

        # Pin the fallback device id before the identity snapshots so the
        # snapshots are stable across retries.
        with self._token_lock:
            if not self._device_id and not self._cookie_device_id:
                self._device_id = str(uuid.uuid4())
        for _ in range(3):
            with self._token_lock:
                before = (self._session_generation, self._paired, self._cookie_device_id or self._device_id)
            # Foreground allocation waits out a contended session lock rather
            # than aborting the title on the heartbeat's short deferral.
            playback_token = self._playback_session(lock_wait=_SESSION_FILE_LOCK_WAIT_SECONDS)
            # Capture the playback identity after the mint and require it to
            # be unchanged across the mint, so a re-authentication landing
            # mid-allocation cannot mix one session's token with the other's
            # request shape or device id. The generation catches account and
            # profile switches that keep the same device values, and ABA
            # flips that restore them. A flip during the mint retries the
            # allocation against the new identity instead of sending a mixed
            # request.
            with self._token_lock:
                paired = self._paired
                client_id = self._cookie_device_id or self._device_id
                if not client_id:
                    # A re-authentication may have cleared the pinned fallback
                    # id; re-pin it so the request always carries a client id,
                    # and so the re-pin itself makes the identities disagree.
                    client_id = self._device_id = str(uuid.uuid4())
                generation = self._session_generation
            if (generation, paired, client_id) == before:
                break
        else:
            raise ValueError("Stan playback identity kept changing during the stream request")
        concurrency_url = self._endpoint("concurrency", "v1")
        # The TV contract requires the concurrency service's common-access-token
        # response header on every heartbeat and unlock; the web capture shows
        # the web player sends neither, so only the TV path captures it.
        stream_headers: dict[str, str] = {}
        if paired:
            # Paired sessions speak the Android TV profile: the official TV
            # app sends the stream allocation as a form-encoded POST with its
            # device spec (verified live; the shape is in the TV contract).
            # The session-level JSON content type serves catalogue reads; the
            # stream body is form data and must say so.
            payload = self._request_json(
                "POST",
                f"{concurrency_url}/streams",
                headers={"Content-Type": FORM_CONTENT_TYPE},
                capture_headers=stream_headers,
                _retry_paired_denial=False,
                data={
                    "jwToken": playback_token,
                    "programId": str(title.id),
                    "appName": TV_DEVICE["appName"],
                    "appVersion": TV_DEVICE["appVersion"],
                    "quality": "high",
                    "format": "dash",
                    "capabilities.audioCodec": TV_DEVICE["audioCodec"],
                    "capabilities.drm": self.drm_system,
                    "capabilities.screenSize": TV_DEVICE["screenSize"],
                    "capabilities.videoCodec": video_codec,
                    "clientId": client_id,
                    "features": "",
                    "manufacturer": TV_DEVICE["manufacturer"],
                    "model": TV_DEVICE["model"],
                    "os": TV_DEVICE["os"],
                    "sdk": TV_DEVICE["sdk"],
                    "type": TV_DEVICE["type"],
                    "colorSpace": TV_DEVICE["colorSpace"],
                    "mediapackagev2": "true",
                    "encryption": "cenc",
                    "insertionMode": "STITCHED",
                    "rdid": "",
                    "rdidtype": "",
                    "dnt": "true",
                    "position": "0",
                },
            )
        else:
            payload = self._request_json(
                "POST",
                f"{concurrency_url}/streams",
                params={
                    "programId": str(title.id),
                    "jwToken": playback_token,
                    "clientId": client_id,
                    "cid": str(uuid.uuid4()),
                    "format": "dash",
                    "capabilities.drm": self.drm_system,
                    "player": "html5",
                    "quality": "high",
                    "stanName": "Stan-Web",
                    "appName": "Stan-Web",
                    "encryption": "cenc",
                    "mediapackagev2": "true",
                    "insertionMode": "STITCHED",
                    "dnt": "true",
                    "videoCodec": video_codec,
                    "position": "0",
                    "manifestproxy.audioType": "all",
                    "manifestproxy.type": "chrome",
                },
            )
        # The provider reaches the service through a weak reference so the
        # lease cannot keep a discarded service alive (which would defeat the
        # finalizer that stops heartbeats). The lease seeds with the token
        # that allocated the stream: refreshing again at construction could
        # fail and strand the provider's brand-new lock.
        lease = StreamLease(
            concurrency_url,
            _weak_token_provider(self._playback_session),
            client_id,
            require_object(payload.get("concurrency"), "stream session"),
            self.session,
            initial_token=playback_token,
            app_name=TV_DEVICE["appName"] if paired else None,
            common_access_token=stream_headers.get("common-access-token") if paired else None,
        )
        cleanup = weakref.finalize(self, lease.request_close)
        # Registration is atomic with close()'s registry snapshot under the
        # token lock, and the generation check catches a re-authentication
        # that landed while the lock response was in flight: such a lease
        # belongs to the previous identity and is released immediately
        # instead of outliving the switch and heartbeating with the new
        # session's token provider.
        with self._token_lock:
            stale = self._session_generation != generation
            if not stale:
                self._stream_leases.append(lease)
                self._stream_cleanups.append(cleanup)
        if stale:
            cleanup.detach()
            lease.close()
            raise ValueError("Stan session changed during the stream allocation")
        try:
            return self._load_tracks(title, payload.get("media"))
        except Exception:
            cleanup.detach()
            self._stream_cleanups.remove(cleanup)
            self._stream_leases.remove(lease)
            lease.close()
            raise

    def get_chapters(self, title: Title_T) -> Chapters:
        data = require_object(title.data, "title data")
        chapters = data.get("chapters")
        if chapters is None:
            return Chapters()
        parsed: list[Chapter] = []
        for raw_chapter in require_list(chapters, "chapter list"):
            chapter = require_object(raw_chapter, "chapter")
            start = chapter.get("start")
            if isinstance(start, bool) or not isinstance(start, (int, float)):
                raise ValueError("Stan returned invalid chapter start")
            name = chapter.get("name")
            parsed.append(Chapter(start, name if isinstance(name, str) else None))
        return Chapters(parsed)

    def get_widevine_license(self, *, challenge: bytes, title: Title_T, track: AnyTrack) -> bytes:
        return self._license(challenge, title, track, {})

    def get_playready_license(self, *, challenge: bytes, title: Title_T, track: AnyTrack) -> bytes:
        return self._license(challenge, title, track, PLAYREADY_LICENSE_HEADERS)

    def _license(self, challenge: bytes, title: Title_T, track: AnyTrack, headers: Mapping[str, str]) -> bytes:
        title_data = require_object(title.data, "title data")
        track_data = require_object(track.data, "track data")
        playback = require_object(track_data.get("stan_playback", title_data.get("playback")), "playback data")
        drm = require_object(playback.get("drm"), "DRM data")
        license_url = self._secure_url(drm.get("licenseServerUrl"), "license")
        custom_data = require_string(drm.get("customData"), "license custom data")
        try:
            response = self.session.post(
                license_url,
                data=challenge,
                headers={**headers, "dt-custom-data": custom_data},
                timeout=REQUEST_TIMEOUT_SECONDS,
            )
            response.raise_for_status()
            if "json" not in response.headers.get("Content-Type", "").lower():
                return response.content
            payload = require_object(response.json(), "license response")
            encoded = require_string(payload.get("license"), "license response")
            return base64.b64decode(encoded, validate=True)
        except requests.HTTPError as error:
            raise ValueError(f"Stan license request failed (HTTP {error.response.status_code})") from None
        except (requests.RequestException, ValueError, TypeError, binascii.Error, json.JSONDecodeError):
            raise ValueError("Stan license request failed") from None

    def close(self) -> None:
        # The lease and finalizer registries swap under the token lock so a
        # concurrent stream registration either lands before this snapshot
        # (and is released with the rest) or is caught by its own generation
        # check. The network releases run outside the lock: a heartbeat
        # refresh takes the token lock and close() joins the heartbeat thread.
        with self._token_lock:
            cleanups, self._stream_cleanups = self._stream_cleanups, []
            leases, self._stream_leases = self._stream_leases, []
        for cleanup in cleanups:
            cleanup.detach()

        cleanup_error: ValueError | None = None
        for lease in leases:
            try:
                lease.close()
            except ValueError as error:
                cleanup_error = cleanup_error or error
        if cleanup_error is not None:
            raise cleanup_error

    def _program(self, identifier: str) -> JsonObject:
        return self._request_json("GET", f"{self._endpoint('cat', 'v12')}/programs/{identifier}.json")

    @staticmethod
    def _movie(data: JsonObject) -> Movie:
        identifier = require_string(data.get("id"), "movie ID")
        title = require_string(data.get("title"), "movie title")
        year = data.get("releaseYear")
        if year:
            year = require_int(year, "movie release year")
        else:
            year = None
        return Movie(
            id_=int(identifier),
            service=STAN,
            name=title,
            year=year,
            language=STAN._audio_language(data),
            data=data,
            description=data.get("description") if isinstance(data.get("description"), str) else None,
        )

    @staticmethod
    def _episode(data: JsonObject, series_title: str) -> Episode:
        identifier = require_string(data.get("id"), "episode ID")
        year = data.get("releaseYear")
        if year:
            year = require_int(year, "episode release year")
        else:
            year = None
        return Episode(
            id_=int(identifier),
            service=STAN,
            title=series_title,
            season=require_int(data.get("tvSeasonNumber"), "season number"),
            number=require_int(data.get("tvSeasonEpisodeNumber"), "episode number"),
            name=require_string(data.get("title"), "episode title"),
            year=year,
            language=STAN._audio_language(data),
            data=data,
            description=data.get("description") if isinstance(data.get("description"), str) else None,
        )

    @staticmethod
    def _audio_language(data: JsonObject) -> str | None:
        audio_tracks = data.get("audioTracks")
        if audio_tracks is None:
            return None
        for raw_track in require_list(audio_tracks, "audio track list"):
            track = require_object(raw_track, "audio track")
            if track.get("type") != "main":
                continue
            language = require_object(track.get("language"), "audio language")
            return require_string(language.get("iso"), "audio language code")
        return None

    def _load_tracks(self, title: Title_T, raw_media: object) -> Tracks:
        media = require_object(raw_media, "playback media")
        if media.get("format") != "dash":
            raise ValueError("Stan returned an unsupported manifest format")
        manifest_url = self._secure_url(media.get("videoUrl"), "manifest")
        title_data = require_object(title.data, "title data")
        title_data["playback"] = media

        manifest = DASH.from_url(manifest_url, session=self.session)
        self._unwrap_nested_widevine_pssh(manifest.manifest)
        language = self._audio_language(title_data)
        if title.language is None and language:
            title.language = Language.get(language)
        tracks = manifest.to_tracks(language=title.language or "en")
        for track in tracks:
            track.data["stan_playback"] = media
        if self.drm_system == "widevine":
            self._license_by_key_id(tracks, media)
        if title.language is None:
            for track in tracks:
                track.is_original_lang = False
        return tracks

    @staticmethod
    def _license_by_key_id(tracks: Tracks, media: JsonObject) -> None:
        """Give Widevine protection to the video and audio tracks that lack it.

        Stan's manifest names generic CENC and PlayReady protection only, even
        for a stream it authorised for Widevine, so the parsed tracks carry no
        protection and the downloader later finds PlayReady alone. The reply
        names the Widevine licence proxy and the key ID, from which a Widevine
        client builds its init data (verified live). Other protection on
        a track is replaced, not kept: the reply's licence server answers one
        DRM system. A reply without a key ID leaves the tracks as they are.
        """
        drm = media.get("drm")
        bare = [
            track
            for track in (*tracks.videos, *tracks.audio)
            if not any(isinstance(held, Widevine) for held in track.drm or [])
        ]
        if not bare or not isinstance(drm, dict) or "keyId" not in drm:
            return
        try:
            kid = uuid.UUID(hex=require_string(drm["keyId"], "DRM key ID"))
        except ValueError:
            raise ValueError("Stan returned no usable DRM key ID") from None
        for track in bare:
            track.drm = [Widevine(pssh=PSSH.new(PSSH.SystemId.Widevine, key_ids=[kid]), kid=kid)]

    @staticmethod
    def _unwrap_nested_widevine_pssh(manifest: _Element) -> None:
        for node in manifest.xpath("//*[local-name()='pssh']"):
            outer = PSSH(require_string(node.text, "manifest DRM metadata"))
            embedded = outer.init_data
            if outer.system_id != PSSH.SystemId.Widevine or embedded[4:8] != b"pssh":
                continue
            inner = PSSH(embedded)
            if inner.system_id != outer.system_id or not inner.key_ids:
                raise ValueError("Stan returned invalid nested DRM metadata")
            node.text = inner.dumps()

    def _endpoint(self, group: str, version: str) -> str:
        endpoints = require_object(self._endpoints.get(group), f"{group} endpoint configuration")
        return _provider_url(endpoints.get(version), f"{group} endpoint").rstrip("/")

    def _request_json(
        self,
        method: str,
        url: str,
        *,
        params: Mapping[str, str] | None = None,
        data: Mapping[str, str] | None = None,
        headers: Mapping[str, str] | None = None,
        capture_headers: dict[str, str] | None = None,
        _retry_paired_denial: bool = True,
    ) -> JsonObject:
        provider_url = _provider_url(url, "provider URL")
        request_params = dict(params) if params is not None else {}
        with self._token_lock:
            rejected_token = (
                self._session_value
                if self._paired
                and _retry_paired_denial
                and "jwToken" not in request_params
                and (data is None or "jwToken" not in data)
                else ""
            )
            authentication_method = "pairing" if self._paired else "cookies"
            request_generation = self._session_generation
        if rejected_token:
            request_params["jwToken"] = rejected_token
        request_token = request_params.get("jwToken") or (data is not None and data.get("jwToken"))
        try:
            response = self.session.request(
                method,
                provider_url,
                params=request_params or None,
                data=data,
                headers=dict(headers) if headers else None,
                timeout=REQUEST_TIMEOUT_SECONDS,
            )
            if capture_headers is not None:
                # Normalize names to lower case so the caller's lookup does
                # not depend on the transport's header casing.
                capture_headers.update({str(name).lower(): value for name, value in response.headers.items()})
        except requests.RequestException:
            raise ValueError("Stan network request failed or returned invalid JSON") from None
        paired_stream = self._paired and data is not None and "jwToken" in data and provider_url.endswith("/streams")
        rejected = False
        if self._paired:
            rejected = response.status_code == 401
            if not rejected:
                try:
                    denial = response.json()
                except (ValueError, json.JSONDecodeError):
                    denial = None
                errors = denial.get("errors") if isinstance(denial, dict) else None
                rejected = isinstance(errors, list) and any(
                    isinstance(error, dict)
                    and (
                        error.get("code") == "Streamco.Login.UNAUTHORIZED"
                        or (paired_stream and error.get("code") == "Streamco.Concurrency.InvalidMPXToken")
                    )
                    for error in errors
                )
            if not rejected and response.status_code in {401, 403}:
                raise ValueError(
                    f"Stan request was denied (HTTP {response.status_code}); check account access and title availability"
                )
            if rejected and paired_stream and data is not None:
                # Rebuild the allocation as a web request instead of replaying the TV form.
                raise _PairedStreamRejected(require_string(data.get("jwToken"), "rejected stream session"))
            if rejected and rejected_token and self._fallback_to_cookies(rejected_token):
                return self._request_json(
                    method,
                    provider_url,
                    params=params,
                    data=data,
                    headers=headers,
                    capture_headers=capture_headers,
                    _retry_paired_denial=False,
                )
        if rejected_token and rejected:
            self._repair_rejected_paired_session(rejected_token)
            retry_params = dict(params) if params is not None else {}
            with self._token_lock:
                pending = self._authentication_recovery_pending
                recovery_kind = "tracks" if pending and pending[0] == "tracks" else "request"
                self._authentication_recovery_pending = (recovery_kind, self._session_generation)
                if "jwToken" not in retry_params and (data is None or "jwToken" not in data):
                    retry_params["jwToken"] = self._session_value
            return self._request_json(
                method,
                provider_url,
                params=retry_params,
                data=data,
                headers=headers,
                capture_headers=capture_headers,
                _retry_paired_denial=False,
            )
        if response.status_code in {401, 403}:
            raise ValueError("Stan session expired or access was denied; export current Australian account cookies")
        try:
            payload = response.json()
        except (ValueError, json.JSONDecodeError):
            raise ValueError("Stan network request failed or returned invalid JSON") from None
        if response.status_code >= 400:
            raise ValueError(
                f"Stan rejected the request (HTTP {response.status_code}); check account access and title availability"
            )
        parsed = require_object(payload, "provider response")
        errors = parsed.get("errors")
        if isinstance(errors, list) and errors:
            raise ValueError(
                f"Stan rejected the request (HTTP {response.status_code}); check account access and title availability"
            )
        if isinstance(request_token, str) and request_token:
            self._complete_authentication_recovery(
                "request",
                method=authentication_method,
                generation=request_generation,
                session_value=request_token,
            )
        return parsed

    @staticmethod
    def _secure_url(value: object, name: str) -> str:
        url = require_string(value, f"{name} URL")
        parsed = urlsplit(url)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
            raise ValueError(f"Stan returned invalid {name} URL")
        return url
