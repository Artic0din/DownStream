"""Binge Australia service for movie and episode URLs or asset IDs."""

from __future__ import annotations

import base64
import json
import logging
import re
import threading
import time
import uuid
import weakref
from collections.abc import Callable, Generator
from http.cookiejar import CookieJar
from pathlib import Path
from typing import cast
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import click
import requests
from langcodes import Language

from unshackle.core.constants import AnyTrack
from unshackle.core.authentication import AuthenticationObservation, AuthenticationState
from unshackle.core.credential import Credential
from unshackle.core.manifests import DASH
from unshackle.core.search_result import SearchResult
from unshackle.core.service import Service
from unshackle.core.session import MaxRetriesError, RnetResponse, RnetSession, session
from unshackle.core.titles import Episode, Movie, Movies, Series, Title_T, Titles_T
from unshackle.core.tracks import Chapters, Tracks

from session_files import (
    SessionFileBusyError as _SessionFileBusyError,
    SessionFileLockError as _SessionFileLockError,
    SessionFileLock as _SessionFileLock,
    exclusive_session_lock,
    read_private_json,
    session_file_lock,
    write_private_json,
)

from .lease import PlaybackLease, RefreshDeferred
from .pairing import DevicePairing, OAuthRenewalDeniedError, OAuthTokens


JsonObject = dict[str, object]

# Seconds before a token's expiry at which it is refreshed.
_TOKEN_EXPIRY_MARGIN_SECONDS = 60
# Seconds the heartbeat's token refresh waits for another run's session-file
# lock; it must fit, with the refresh request, inside lease cleanup's join.
_HEARTBEAT_LOCK_WAIT_SECONDS = 1.0

# Seconds a session operation waits for another run's session-file lock before
# failing, so a hung run never deadlocks another.
_SESSION_FILE_LOCK_WAIT_SECONDS = 60.0
_PAIRING_TRANSACTION_TIMEOUT_SECONDS = 960.0
_SESSION_FILE_LOCK_SUFFIX = ".session-lock"


class _SessionDeniedError(ValueError):
    """The provider rejected a session that must be paired again."""


def _session_file_lock(path: Path) -> _SessionFileLock:
    """Keep coordinating with BINGE versions that use the legacy lock name."""
    return session_file_lock(path, _SESSION_FILE_LOCK_SUFFIX)


def _weak_token_provider(method: Callable[[], str]) -> Callable[[], str | None]:
    """Return a token provider that reaches its owner through a weak reference.

    A playback lease outlives normal attribute ownership (its heartbeat thread
    and atexit hook retain the lease), so a strong reference back to the
    service would prevent the service's finalizers from ever running. The
    provider returns None once the owner is gone.
    """
    weak_method = weakref.WeakMethod(method)

    def provider() -> str | None:
        resolved = weak_method()
        return resolved() if resolved is not None else None

    return provider


def require_object(value: object, name: str) -> JsonObject:
    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        raise ValueError(f"Binge returned invalid {name}")
    return cast(JsonObject, value)


def require_list(value: object, name: str) -> list[object]:
    if not isinstance(value, list):
        raise ValueError(f"Binge returned invalid {name}")
    return value


def require_string(value: object, name: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"Binge returned invalid {name}")
    return value


class BINGE(Service):
    """Fetch Binge Australia metadata, DASH tracks, and Widevine licences."""

    ALIASES = ("BINGE",)
    AUTH_METHODS = ("pairing",)
    GEOFENCE = ("AU",)
    ANONYMOUS_SEARCH = True
    TITLE_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")
    URL_ID_RE = re.compile(r"(?:^|/)ArticleId:(?P<id>[A-Za-z0-9_-]+)(?:/|$)")

    @staticmethod
    @click.command(name="BINGE", short_help="https://binge.com.au", help=__doc__)
    @click.argument("title", type=str)
    @click.pass_context
    def cli(ctx: click.Context, title: str) -> BINGE:
        return BINGE(ctx, title)

    @staticmethod
    def get_session() -> RnetSession:
        return session("OkHttp4_12")

    def __init__(self, ctx: click.Context, title: str) -> None:
        self.title = title
        self.access_token = ""
        self.dazn_id = ""
        self.device_id = ""
        self._oauth_refresh_token: str | None = None
        self._token_expiry: float | None = None
        self._token_lock = threading.Lock()
        # The token this run last read from or wrote to the session file; a
        # different stored token means another run rotated the session.
        self._stored_token = ""
        self._playback_lease: PlaybackLease | None = None
        self._playback_finalizer: weakref.finalize | None = None
        super().__init__(ctx)

    def _endpoint(self, name: str) -> str:
        endpoints = require_object(self.config.get("endpoints"), "endpoint configuration")
        endpoint = require_string(endpoints.get(name), f"{name} endpoint")
        parsed = urlsplit(endpoint)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username:
            raise ValueError(f"Binge {name} endpoint must use HTTPS")
        return endpoint

    @staticmethod
    def _authorized_headers(
        access_token: str,
        device_id: str,
        dazn_id: str = "",
        *,
        include_device: bool = True,
    ) -> dict[str, str]:
        headers = {
            "Authorization": f"Bearer {access_token}",
            "X-BRAND": "binge",
            "x-correlation-id": str(uuid.uuid4()),
        }
        if include_device:
            headers["x-dazn-device"] = device_id
        if dazn_id:
            headers["X-DAZNID"] = dazn_id
        return headers

    def _send(
        self,
        method: str,
        endpoint: str,
        *,
        params: dict[str, str] | None = None,
        payload: JsonObject | None = None,
        authorized: bool = False,
    ) -> requests.Response | RnetResponse:
        headers = (
            self._authorized_headers(self.access_token, self.device_id, self.dazn_id)
            if authorized
            else {"X-BRAND": "binge"}
        )
        request_args: dict[str, object] = {"headers": headers, "timeout": 30}
        if params is not None:
            request_args["params"] = params
        if payload is not None:
            request_args["json"] = payload
        try:
            return self.session.request(method, endpoint, **request_args)
        except (requests.RequestException, MaxRetriesError):
            raise ValueError("Binge request failed or returned invalid JSON") from None

    @staticmethod
    def _decode(response: requests.Response | RnetResponse) -> JsonObject:
        if response.status_code in (401, 403):
            raise _SessionDeniedError("Binge session expired or access was denied")
        if response.status_code >= 400:
            raise ValueError(f"Binge request failed with HTTP {response.status_code}")
        try:
            data = response.json()
        except ValueError:
            raise ValueError("Binge request failed or returned invalid JSON") from None
        return require_object(data, "response")

    def _request_json(
        self,
        method: str,
        endpoint: str,
        *,
        params: dict[str, str] | None = None,
        payload: JsonObject | None = None,
        authorized: bool = False,
    ) -> JsonObject:
        response = self._send(method, endpoint, params=params, payload=payload, authorized=authorized)
        if (
            authorized
            and getattr(self, "_authentication_recovery_pending", False)
            and 200 <= response.status_code < 300
        ):
            self.observe_authentication(AuthenticationObservation(AuthenticationState.AUTHENTICATED, method="pairing"))
            self._authentication_recovery_pending = False
        if authorized and response.status_code == 401:
            self.observe_authentication(
                AuthenticationObservation(AuthenticationState.SESSION_REJECTED, method="pairing")
            )
            self.observe_authentication(AuthenticationObservation(AuthenticationState.RENEWING, method="pairing"))
            # The token minted at authenticate can expire mid-batch: refresh
            # the session once and retry before giving up on the title.
            retried = False
            try:
                self._refresh_session()
            except _SessionFileBusyError:
                # Lock contention is not an expired session; say so instead
                # of sending the user to re-import a valid one.
                raise
            except _SessionFileLockError:
                raise
            except _SessionDeniedError:
                self.observe_authentication(
                    AuthenticationObservation(AuthenticationState.SESSION_REJECTED, method="pairing")
                )
            except ValueError:
                pass
            except OSError:
                # The refresh minted the token but could not persist it:
                # retry with the usable in-memory token instead of failing
                # the title, and surface the persistence failure.
                logging.getLogger("BINGE").warning(
                    "Binge session file write failed; the refreshed token is held in memory only"
                )
                self._authentication_recovery_pending = True
                response = self._send(method, endpoint, params=params, payload=payload, authorized=authorized)
                retried = True
            else:
                self._authentication_recovery_pending = True
                response = self._send(method, endpoint, params=params, payload=payload, authorized=authorized)
                retried = True
            if retried and 200 <= response.status_code < 300:
                self.observe_authentication(
                    AuthenticationObservation(AuthenticationState.AUTHENTICATED, method="pairing")
                )
                self._authentication_recovery_pending = False
            elif retried and response.status_code == 401:
                self.observe_authentication(
                    AuthenticationObservation(AuthenticationState.SESSION_REJECTED, method="pairing")
                )
        return self._decode(response)

    def authenticate(self, cookies: CookieJar | None = None, credential: Credential | None = None) -> None:
        super().authenticate(cookies, credential)
        self.observe_authentication(
            AuthenticationObservation(AuthenticationState.READY, available_methods=self.AUTH_METHODS)
        )
        session_path = self._session_path()
        session_was_paired = False
        if not session_path.exists():
            self._pair_interactively(session_path)
            session_was_paired = True
        try:
            state = self._read_session_state(session_path)
            self.observe_authentication(
                AuthenticationObservation(AuthenticationState.SESSION_PRESENT, method="pairing")
            )
            self.access_token = require_string(state.get("token"), "session token")
            self.device_id = require_string(state.get("device_id"), "session device")
            self._stored_token = self.access_token
            stored_oauth_refresh_token = state.get("oauth_refresh_token")
            self._oauth_refresh_token = (
                require_string(stored_oauth_refresh_token, "OAuth refresh token")
                if stored_oauth_refresh_token is not None
                else None
            )
            if self._oauth_refresh_token is not None:
                self._install_token(self.access_token)
        except (TypeError, ValueError):
            raise ValueError("Binge session_file must be valid JSON in a private 0600 file") from None
        if session_was_paired:
            self.observe_authentication(AuthenticationObservation(AuthenticationState.AUTHENTICATED, method="pairing"))
            return
        try:
            self.observe_authentication(AuthenticationObservation(AuthenticationState.RENEWING, method="pairing"))
            self._refresh_session()
            self.observe_authentication(AuthenticationObservation(AuthenticationState.AUTHENTICATED, method="pairing"))
        except _SessionDeniedError:
            self.observe_authentication(
                AuthenticationObservation(AuthenticationState.SESSION_REJECTED, method="pairing")
            )
            self.observe_authentication(AuthenticationObservation(AuthenticationState.REPAIRING, method="pairing"))
            self._pair_interactively(session_path, self._stored_token)
            self.observe_authentication(AuthenticationObservation(AuthenticationState.AUTHENTICATED, method="pairing"))
        except _SessionFileBusyError:
            raise
        except _SessionFileLockError:
            raise
        except (ValueError, requests.RequestException):
            if (
                self._oauth_refresh_token is None
                or self._token_expiry is None
                or self._token_expiry <= time.time() + _TOKEN_EXPIRY_MARGIN_SECONDS
            ):
                raise
            logging.getLogger("BINGE").warning(
                "Binge session renewal is temporarily unavailable; using the saved access token"
            )
            self.observe_authentication(AuthenticationObservation(AuthenticationState.AUTHENTICATED, method="pairing"))
        except OSError as error:
            # #169: the refreshed token is already in memory; a failed write
            # must not kill the run with only the old token on disk.
            logging.getLogger("BINGE").warning(
                "Binge session could not be stored; the next login may require re-importing the browser session: %s",
                error,
            )
            self.observe_authentication(AuthenticationObservation(AuthenticationState.AUTHENTICATED, method="pairing"))

    def _pair_interactively(self, session_path: Path, replaced_token: str | None = None) -> None:
        """Bootstrap a renewable session with Binge's TV approval flow."""
        with exclusive_session_lock(
            session_path,
            timeout=_PAIRING_TRANSACTION_TIMEOUT_SECONDS,
            check_active=self._check_session_wait_active,
            lock_suffix=_SESSION_FILE_LOCK_SUFFIX,
        ):
            if self._adopt_saved_pairing(session_path, replaced_token):
                return
            pairing_session = requests.Session()
            try:
                pairing = self._device_pairing(pairing_session)
                try:
                    pairing.start()
                    paired_tokens = self.wait_for_approval(
                        f"Open {pairing.approval_url} to approve Binge code {pairing.code}",
                        pairing.poll,
                        timeout=pairing.expires_in,
                        interval=pairing.interval,
                    )
                    renewed_tokens = pairing.renew(paired_tokens.refresh_token)
                finally:
                    pairing.close()
            finally:
                pairing_session.close()
            self.device_id = str(uuid.uuid4())
            self._install_token(renewed_tokens.access_token)
            self._oauth_refresh_token = renewed_tokens.refresh_token
            if self._adopt_saved_pairing(session_path, replaced_token):
                return
            self._write_session_state(
                session_path,
                {
                    "token": self.access_token,
                    "oauth_refresh_token": renewed_tokens.refresh_token,
                    "device_id": self.device_id,
                },
            )
            self._stored_token = self.access_token

    def _adopt_saved_pairing(self, session_path: Path, replaced_token: str | None) -> bool:
        state = read_private_json(session_path)
        if state is None:
            return False
        stored_token = require_string(state.get("token"), "session token")
        if replaced_token is not None and stored_token == replaced_token:
            return False
        self._install_token(stored_token)
        self.device_id = require_string(state.get("device_id"), "session device")
        stored_oauth_refresh_token = state.get("oauth_refresh_token")
        self._oauth_refresh_token = (
            require_string(stored_oauth_refresh_token, "OAuth refresh token")
            if stored_oauth_refresh_token is not None
            else None
        )
        self._stored_token = stored_token
        return True

    def _check_session_wait_active(self) -> None:
        bridge = getattr(self, "_input_bridge", None)
        if bridge is not None:
            bridge.ensure_active()

    def _device_pairing(self, pairing_session: requests.Session) -> DevicePairing:
        pairing_session.proxies.update(self.session.proxies)
        pairing_session.trust_env = bool(getattr(self.session, "trust_env", False))
        auth = require_object(self.config.get("auth"), "authentication configuration")
        return DevicePairing(
            pairing_session,
            device_code_url=require_string(auth.get("device_code_url"), "device-code endpoint"),
            token_url=require_string(auth.get("token_url"), "token endpoint"),
            client_id=require_string(auth.get("client_id"), "OAuth client ID"),
            audience=require_string(auth.get("audience"), "OAuth audience"),
            scope=require_string(auth.get("scope"), "OAuth scope"),
        )

    def _session_path(self) -> Path:
        configured_path = self.config.get("session_file")
        if not isinstance(configured_path, str) or not configured_path:
            raise ValueError("Binge requires a private session_file in the user configuration")
        session_path = Path(configured_path).expanduser()
        repository_root = Path(__file__).resolve().parents[1]
        resolved_path = session_path.resolve()
        if resolved_path == repository_root or repository_root in resolved_path.parents or session_path.is_symlink():
            raise ValueError("Binge session_file must be a regular path outside this repository")
        return session_path

    @staticmethod
    def _read_session_state(session_path: Path) -> JsonObject:
        try:
            state = read_private_json(session_path)
            if state is None:
                raise ValueError("missing session")
            return require_object(state, "session file")
        except (OSError, TypeError, ValueError):
            raise ValueError("Binge session_file must be valid JSON in a private 0600 file") from None

    def _refresh_session(self) -> None:
        """Mint a new access token and persist it to the session file atomically.

        Runs at authenticate, and again when an authorized call answers 401 or
        the token reaches its expiry margin, so a long batch is not tied to one
        token's lifetime. The rewrite preserves the session file's other fields
        and its private permissions.
        """
        with self._token_lock:
            self._refresh_session_locked()

    def _request_legacy_token(self) -> str:
        refreshed = self._decode(
            self._send(
                "POST",
                self._endpoint("refresh"),
                payload={"DeviceId": self.device_id},
                authorized=True,
            )
        )
        auth = require_object(refreshed.get("AuthToken"), "renewed session")
        return require_string(auth.get("Token"), "renewed session token")

    def _renew_oauth_session(self, refresh_token: str) -> OAuthTokens:
        pairing_session = requests.Session()
        try:
            pairing = self._device_pairing(pairing_session)
            try:
                try:
                    return pairing.renew(refresh_token)
                except OAuthRenewalDeniedError:
                    raise _SessionDeniedError("Binge OAuth session was denied") from None
            finally:
                pairing.close()
        finally:
            pairing_session.close()

    def _refresh_session_locked(self, lock_wait: float = -1) -> bool:
        """Body of _refresh_session; the caller must hold _token_lock.

        With a lock_wait, skip the refresh when another run holds the session
        file that long: the heartbeat must fit lease cleanup's join budget,
        and the next call adopts whatever that run stores. Returns False only
        for that deferral, so the caller can skip the work that needed the
        refresh instead of proceeding on the stale token.
        """
        session_path = self._session_path()
        # Overlapping runs share the session file: serialize the read, refresh,
        # and write across processes so two runs never rotate the same token.
        lock = _session_file_lock(session_path)
        wait = _SESSION_FILE_LOCK_WAIT_SECONDS if lock_wait < 0 else lock_wait
        if not lock.acquire(timeout=wait, check_active=self._check_session_wait_active):
            if lock_wait < 0:
                raise _SessionFileBusyError(f"Another run is using {session_path.name}; retry when it finishes")
            logging.getLogger("BINGE").warning("Binge session refresh deferred; another run holds the session file")
            return False
        try:
            state = self._read_session_state(session_path)
            stored_token = state.get("token")
            stored_oauth_refresh_token = state.get("oauth_refresh_token")
            oauth_refresh_token = (
                require_string(stored_oauth_refresh_token, "OAuth refresh token")
                if stored_oauth_refresh_token is not None
                else None
            )
            if self._stored_token and isinstance(stored_token, str) and stored_token != self._stored_token:
                # Another run rotated the session since this one last read or
                # wrote the file; its token is current, and refreshing would
                # send the bearer that rotation invalidated.
                # A forced re-import may replace the device too; the token
                # must travel with the device it was minted for.
                stored_device = require_string(state.get("device_id"), "session device")
                self._install_token(stored_token)
                self.device_id = stored_device
                self._stored_token = stored_token
                self._oauth_refresh_token = oauth_refresh_token
                if self._token_expiry is None or self._token_expiry > time.time() + _TOKEN_EXPIRY_MARGIN_SECONDS:
                    return True
                # The adopted token is itself expiring: refresh with it.
            else:
                oauth_refresh_token = getattr(self, "_oauth_refresh_token", None)
            if oauth_refresh_token is None:
                self._install_token(self._request_legacy_token())
            else:
                renewed_tokens = self._renew_oauth_session(oauth_refresh_token)
                self._install_token(renewed_tokens.access_token)
                self._oauth_refresh_token = renewed_tokens.refresh_token
                state["oauth_refresh_token"] = renewed_tokens.refresh_token
            state["token"] = self.access_token
            self._write_session_state(session_path, state)
            self._stored_token = self.access_token
            return True
        finally:
            lock.release()

    def _install_token(self, token: str) -> None:
        try:
            payload = token.split(".")[1]
            claims = require_object(
                json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))),
                "renewed session token",
            )
            dazn_id = require_string(claims.get("user") or claims.get("sub"), "renewed session user")
        except (IndexError, UnicodeError, ValueError):
            raise ValueError("Binge returned an invalid renewed session token") from None
        expiry = claims.get("exp")
        # Assign only after the token is fully validated: a malformed
        # minted token must not replace the still-usable previous one.
        self.access_token = token
        self.dazn_id = dazn_id
        self._token_expiry = (
            float(expiry) if isinstance(expiry, (int, float)) and not isinstance(expiry, bool) else None
        )

    @staticmethod
    def _write_session_state(session_path: Path, state: JsonObject) -> None:
        # The minted token is already live in memory, so a transient
        # filesystem error must not leave it unpersisted for later runs.
        # Retry the atomic write, then let OSError propagate: the lease
        # heartbeat treats it as a refresh failure and keeps its token.
        for attempt in range(3):
            try:
                write_private_json(session_path, state)
            except OSError:
                if attempt == 2:
                    raise
                time.sleep(0.1)
            else:
                break

    def _session_token(self) -> str:
        """Return the current access token, refreshing once it reaches its expiry margin.

        The playback lease asks for a token on every heartbeat, so a token
        minted at authenticate is renewed before it expires mid-download. A
        token with no readable expiry is used as-is: the refresh-and-retry in
        _request_json covers the service's own requests, while a rejected
        heartbeat exits and the next title re-authenticates.

        When another run holds the session file past the heartbeat's short
        lock wait, the refresh is deferred and RefreshDeferred is raised: the
        lease skips that beat instead of spending it on a bearer the peer's
        rotation may already have invalidated, and retries on its next
        interruptible interval (#215).
        """
        if self._token_expiry is not None and self._token_expiry <= time.time() + _TOKEN_EXPIRY_MARGIN_SECONDS:
            # Recheck under the lock: a thread that waited here while the
            # 401-retry path refreshed must not rotate that fresh token out
            # from under the retry's next read.
            with self._token_lock:
                if self._token_expiry is not None and self._token_expiry <= time.time() + _TOKEN_EXPIRY_MARGIN_SECONDS:
                    try:
                        refreshed = self._refresh_session_locked(lock_wait=_HEARTBEAT_LOCK_WAIT_SECONDS)
                    except _SessionFileLockError as error:
                        raise RefreshDeferred("Binge session refresh deferred; session file lock failed") from error
                    except OSError:
                        # The refresh minted and rotated the token but could not
                        # persist it. The in-memory token is now the only usable
                        # bearer (rotation invalidated the previous one server-side);
                        # the next refresh retries the write.
                        logging.getLogger("BINGE").warning(
                            "Binge session file write failed; the refreshed token is held in memory only"
                        )
                    else:
                        if not refreshed:
                            raise RefreshDeferred("Binge session refresh deferred; another run holds the session file")
        return self.access_token

    @staticmethod
    def _tiles(response: JsonObject) -> list[JsonObject]:
        return [
            require_object(tile, "catalogue tile") for tile in require_list(response.get("Tiles"), "catalogue tiles")
        ]

    def _rail(self, rail: str, content: str) -> JsonObject:
        return self._request_json(
            "GET",
            self._endpoint("rail"),
            params={
                "platform": "web",
                "id": rail,
                "country": "au",
                "brand": "binge",
                "languageCode": "en",
                "params": content,
            },
        )

    @classmethod
    def _parse_title_value(cls, value: str) -> tuple[str, bool]:
        if cls.TITLE_ID_RE.fullmatch(value):
            return value, False
        parsed = urlsplit(value)
        match = cls.URL_ID_RE.search(parsed.path)
        if parsed.scheme != "https" or parsed.hostname not in ("binge.com.au", "www.binge.com.au") or not match:
            raise ValueError("Expected a Binge title URL or asset ID")
        # Only a literal /watch/ segment marks the episode player route: a show
        # slug starting with "watch" (e.g. /watchmen) must not match.
        return match.group("id"), "watch" in parsed.path.split("/")

    def _parse_title(self) -> tuple[str, bool]:
        return self._parse_title_value(self.title)

    def _title_from(self, item: JsonObject) -> Episode | Movie:
        asset_id = require_string(item.get("AssetId"), "asset ID")
        item_type = item.get("Type")
        if item_type == "Episode":
            event = require_object(item.get("Event"), "show metadata")
            season = require_object(item.get("Season"), "season metadata")
            episode = require_object(item.get("Episode"), "episode metadata")
            season_number = season.get("SeasonNumber")
            episode_number = episode.get("EpisodeNumber")
            if not isinstance(season_number, int) or not isinstance(episode_number, int):
                raise ValueError("Binge returned invalid episode numbering")
            return Episode(
                id_=asset_id,
                service=self.__class__,
                title=require_string(event.get("ShowTitle"), "show title"),
                season=season_number,
                number=episode_number,
                name=require_string(item.get("Title"), "episode title"),
                year=event.get("ReleaseYear"),
                language=None,
                data=item,
                description=item.get("Description") if isinstance(item.get("Description"), str) else None,
            )
        if item_type == "Movie":
            return Movie(
                id_=asset_id,
                service=self.__class__,
                name=require_string(item.get("Title"), "movie title"),
                year=item.get("ReleaseYear"),
                language=None,
                data=item,
                description=item.get("Synopsis") if isinstance(item.get("Synopsis"), str) else None,
            )
        raise ValueError("Binge asset is not a movie or episode")

    def search(self) -> Generator[SearchResult, None, None]:
        # Unshacklarr's "Find it on Binge" button — the one that started all this. Binge's
        # catalogue search is the binge-specific index the web app uses (the startup
        # ServiceDictionary's SearchV2.bingev1 path), and it answers without any login, so
        # search runs anonymously. One page only: the index returns its full ranked list in
        # a single response and silently ignores paging parameters. Only Show/Movie entries
        # map to assets get_titles can list — catch-ups, highlights and collections are
        # skipped — and a genuine no-hit query returns an empty "all" list.
        response = self._request_json(
            "GET",
            self._endpoint("search"),
            params={"searchTerm": self.title, "langCode": "en", "country": "au", "brand": "binge"},
        )
        categories = require_object(response.get("categories", {}), "search categories")
        ordered_ids = require_list(categories.get("all", []), "search results")
        metadata = require_object(response.get("metadata", {}), "search metadata")
        seen: set[str] = set()
        for raw_id in ordered_ids:
            if not isinstance(raw_id, str) or not raw_id or raw_id in seen:
                continue
            seen.add(raw_id)
            result = self._search_result(raw_id, metadata.get(raw_id))
            if result is not None:
                yield result

    def _search_result(self, asset_id: str, item: object) -> SearchResult | None:
        if not isinstance(item, dict):
            return None
        item_type = item.get("Type")
        if item_type not in ("Show", "Movie"):
            return None
        title = item.get("Title")
        if not isinstance(title, str) or not title:
            return None
        if item.get("Id") != asset_id or not self.TITLE_ID_RE.fullmatch(asset_id):
            return None
        url = f"https://binge.com.au/title/ArticleId:{asset_id}"
        try:
            parsed_id, direct_episode = self._parse_title_value(url)
        except ValueError:
            return None
        if direct_episode or parsed_id != asset_id:
            return None
        description = item.get("Synopsis")
        if not isinstance(description, str) or not description:
            description = item.get("Description") if isinstance(item.get("Description"), str) else None
        return SearchResult(
            id_=asset_id,
            title=title,
            label="Movie" if item_type == "Movie" else "TV Show",
            url=url,
            description=description,
        )

    def get_titles(self) -> Titles_T:
        asset_id, direct_episode = self._parse_title()
        if direct_episode:
            item = self._request_json(
                "GET",
                self._endpoint("event"),
                params={
                    "id": f"ArticleId:{asset_id}",
                    "country": "au",
                    "languageCode": "en",
                    "brand": "binge",
                },
            )
        else:
            hero = self._tiles(self._rail("Hero", f"PageType:ShowDetail;ContentType:undefined;ContentId:{asset_id}"))
            if not hero:
                raise ValueError("Binge returned no title")
            item = hero[0]

        if item.get("Type") in ("Movie", "Episode"):
            title = self._title_from(item)
            return Movies([title]) if isinstance(title, Movie) else Series([title])
        if item.get("Type") != "Show":
            raise ValueError("Binge asset is not a supported show or movie")

        seasons = self._tiles(self._rail("Seasons", f"PageType:ShowDetail;ContentType:undefined;ContentId:{asset_id}"))
        episodes: list[Episode] = []
        for season in seasons:
            season_id = require_string(season.get("AssetId"), "season asset ID")
            if not isinstance(season.get("SeasonNumber"), int):
                raise ValueError("Binge returned invalid season numbering")
            season_episodes = self._tiles(
                self._rail(
                    "Episodes",
                    f"PageType:ShowDetail;ContentType:Season;ContentId:{season_id}:Season:{season_id}",
                )
            )
            for episode in season_episodes:
                if episode.get("Type") == "Episode":
                    episodes.append(cast(Episode, self._title_from(episode)))
        if not episodes:
            raise ValueError("Binge returned no available episodes")
        return Series(episodes)

    def get_tracks(self, title: Title_T) -> Tracks:
        self.close()
        client = require_object(self.config.get("client"), "client configuration")
        self.session.headers["User-Agent"] = require_string(client.get("user_agent"), "user agent")
        response = self._request_json(
            "POST",
            self._endpoint("playback"),
            params={
                "AppVersion": require_string(client.get("app_version"), "app version"),
                "DrmType": "WIDEVINE",
                "Format": "MPEG-DASH",
                "PlayerId": require_string(client.get("player_id"), "player ID"),
                "Platform": "androidtv",
                "Model": "SHIELD Android TV",
                "Secure": "true",
                "Manufacturer": "NVIDIA",
                "PlayReadyInitiator": "false",
                "Capabilities": "mta",
                "AssetId": str(title.id),
                "MtaLanguageCode": "",
                "LanguageCode": "en",
                "SessionId": str(uuid.uuid4()),
            },
            payload={},
            authorized=True,
        )
        details = require_list(response.get("PlaybackDetails"), "playback details")
        if not details:
            raise ValueError("Binge returned no playable manifest")
        playback = require_object(details[0], "playback details")
        manifest_url = require_string(playback.get("ManifestUrl"), "manifest URL")
        parsed_manifest = urlsplit(manifest_url)
        if parsed_manifest.scheme != "https" or not parsed_manifest.hostname or parsed_manifest.username:
            raise ValueError("Binge manifest URL must use HTTPS")
        cdn_token = playback.get("CdnToken")
        if cdn_token is not None:
            cdn = require_object(cdn_token, "CDN token")
            query = parse_qsl(parsed_manifest.query, keep_blank_values=True)
            query.append(
                (require_string(cdn.get("Name"), "CDN token name"), require_string(cdn.get("Value"), "CDN token value"))
            )
            manifest_url = urlunsplit(parsed_manifest._replace(query=urlencode(query)))

        title_data = require_object(title.data, "title data")
        title_data["playback"] = playback
        lock = response.get("PlaybackLock")
        if lock is not None:
            # Heartbeats outlive the authenticate-time token, so the lease asks
            # the provider for the current token on every beat. Seed with the
            # token that allocated the lock: refreshing again here could fail
            # and strand the brand-new lock.
            lease = PlaybackLease(
                self._endpoint("concurrency"),
                _weak_token_provider(self._session_token),
                require_object(lock, "playback lock"),
                self.session,
                initial_token=self.access_token,
            )
            self._playback_lease = lease
            self._playback_finalizer = weakref.finalize(self, lease.request_close)

        try:
            manifest = DASH.from_url(manifest_url, session=self.session, timeout=30)
            parsed_url = urlsplit(manifest.url)
            query = [
                (name, value)
                for name, value in parse_qsl(parsed_url.query, keep_blank_values=True)
                if name != "aws.manifestfilter"
            ]
            manifest.url = urlunsplit(parsed_url._replace(query=urlencode(query)))
            title.language = self._manifest_language(manifest)
            # An ambiguous manifest keeps explicit language selection working, and marks no track as original.
            tracks = manifest.to_tracks(language=title.language or "en")
            if title.language is None:
                for track in tracks:
                    track.is_original_lang = False
            return tracks
        except Exception:
            self.close()
            raise

    @staticmethod
    def _manifest_language(manifest: DASH) -> Language | None:
        period = next(
            (candidate for candidate in manifest.manifest.findall("Period") if DASH.is_content_period(candidate, [])),
            None,
        )
        if period is None:
            return None

        audio_languages: list[Language] = []
        main_languages: list[Language] = []
        for adaptation_set in period.findall("AdaptationSet"):
            if DASH.is_trick_mode(adaptation_set) or DASH.is_descriptive(adaptation_set):
                continue
            is_main = any(
                role.get("schemeIdUri") == "urn:mpeg:dash:role:2011" and role.get("value") == "main"
                for role in adaptation_set.findall("Role")
            )
            for representation in adaptation_set.findall("Representation"):
                content_type = DASH.get_attr("contentType", adaptation_set, representation)
                mime_type = DASH.get_attr("mimeType", adaptation_set, representation) or ""
                if content_type == "audio" or str(mime_type).startswith("audio/"):
                    language = DASH.get_language(adaptation_set, representation)
                    if language is not None and language not in audio_languages:
                        audio_languages.append(language)
                    if language is not None and is_main and language not in main_languages:
                        main_languages.append(language)

        if len(main_languages) == 1:
            return main_languages[0]
        if len(audio_languages) == 1:
            return audio_languages[0]
        return None

    def get_chapters(self, title: Title_T) -> Chapters:
        return Chapters()

    def get_widevine_license(self, *, challenge: bytes, title: Title_T, track: AnyTrack) -> bytes:
        title_data = require_object(title.data, "title data")
        playback = require_object(title_data.get("playback"), "playback details")
        licence_url = require_string(playback.get("LaUrl"), "licence endpoint")
        parsed = urlsplit(licence_url)
        hostname = parsed.hostname
        if (
            parsed.scheme != "https"
            or not hostname
            or parsed.username
            or (hostname != "indazn.com" and not hostname.endswith(".indazn.com"))
        ):
            raise ValueError("Binge returned an unsupported licence endpoint")
        try:
            response = self.session.post(
                licence_url,
                data=challenge,
                headers={
                    "X-BRAND": "binge",
                    "X-DAZNID": require_string(self.dazn_id, "session user"),
                },
                timeout=30,
            )
        except (requests.RequestException, MaxRetriesError):
            raise ValueError("Binge licence request failed") from None
        if response.status_code != 200:
            raise ValueError("Binge licence request was denied")
        return response.content

    def close(self) -> None:
        if self._playback_finalizer is not None and self._playback_finalizer.alive:
            self._playback_finalizer.detach()
        self._playback_finalizer = None
        # Clear the lease before joining it: when the join times out and
        # raises, every later close() would otherwise join the same hung lease
        # and stall again.
        lease, self._playback_lease = self._playback_lease, None
        if lease is not None:
            lease.close()
