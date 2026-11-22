"""Disney+ service for entity IDs, browse URLs, and series or movie page URLs."""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Generator
from contextlib import AbstractContextManager, nullcontext
from http.cookiejar import CookieJar
from pathlib import Path
from typing import cast
from urllib.parse import SplitResult, quote, urlsplit

import click
import requests
from langcodes import Language
from requests import Response

from .pairing import DevicePairing
from unshackle.core.cdm.detect import is_playready_cdm, is_widevine_cdm
from unshackle.core.constants import AnyTrack
from unshackle.core.authentication import AuthenticationFailure, AuthenticationObservation, AuthenticationState
from unshackle.core.credential import Credential
from unshackle.core.manifests import HLS
from unshackle.core.search_result import SearchResult
from unshackle.core.service import Service
from unshackle.core.titles import Episode, Movie, Movies, Series, Title_T, Titles_T
from unshackle.core.tracks import Chapter, Chapters, Tracks
from unshackle.core.utilities import is_close_match
import retry_log_filter  # noqa: F401
from session_files import (
    SESSION_LOCK_TIMEOUT_SECONDS,
    ensure_outside_repository,
    ensure_user_active,
    ensure_user_present,
    exclusive_session_lock,
    read_private_json,
    write_private_json_or_warn,
)


JsonObject = dict[str, object]

# Seconds a session operation waits for another run's session-file lock before
# failing: the shared default, so a second job queues behind a first-run pairing.
_SESSION_FILE_LOCK_WAIT_SECONDS = SESSION_LOCK_TIMEOUT_SECONDS

# Disney+ account tokens live `expiresIn` seconds (14400 in live captures); renew this long
# before expiry so a request already in flight never carries a token that lapses mid-way.
_TOKEN_RENEWAL_MARGIN_SECONDS = 300
# Saving a renewed session is optional, so a run that is pairing (it holds the lock for minutes)
# must not stall the request that triggered the renewal.
_RENEWED_SESSION_SAVE_WAIT_SECONDS = 5.0


def require_object(value: object, label: str) -> JsonObject:
    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        raise ValueError(f"Disney+ returned invalid {label}")
    return cast(JsonObject, value)


def require_list(value: object, label: str) -> list[object]:
    if not isinstance(value, list):
        raise ValueError(f"Disney+ returned invalid {label}")
    return value


def require_string(value: object, label: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"Disney+ returned invalid {label}")
    return value


def optional_string(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def optional_int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.isdigit():
        return int(value)
    return None


def _is_high_security_cdm(cdm: object) -> bool:
    """Whether the configured CDM qualifies for Disney+'s ``ctr-high`` playback scenario.

    Mirrors the reference client split: PlayReady SL3000 and Widevine L1/L2 devices
    are offered the full ladder; Widevine L3 and PlayReady SL2000/SL150 stay on
    ``ctr-regular``.
    """
    try:
        level = int(getattr(cdm, "security_level", None) or 0)
    except (TypeError, ValueError):
        return False
    if is_playready_cdm(cdm):
        return level >= 3000
    return is_widevine_cdm(cdm) and 0 < level < 3


def require_int(value: object, label: str) -> int:
    parsed = optional_int(value)
    if parsed is None:
        raise ValueError(f"Disney+ returned invalid {label}")
    return parsed


class DSNP(Service):
    """Disney+ (https://www.disneyplus.com).

    Accepts a Disney+ entity ID, browse URL, or series or movie page URL.
    Authentication uses a saved
    account, an emailed code when Disney requires one, or Disney's browser-based
    device pairing. Playback is HLS with Widevine or PlayReady licences: a 720p
    ladder by default, and the full ladder (up to 4K) for Widevine L1/L2 and
    PlayReady SL3000 CDMs.
    """

    ALIASES = ("DisneyPlus", "Disney+")
    # Core setup reports both stages of the saved-pairing-to-credential fallback.
    AUTH_METHODS = ("pairing", "credentials")
    ID_PATTERN = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
    ID_RE = re.compile(ID_PATTERN, re.IGNORECASE)
    ENTITY_RE = re.compile(rf"entity-(?P<id>{ID_PATTERN})", re.IGNORECASE)
    REDIRECT_RETRIES = 2
    TITLE_PATH_RE = re.compile(
        r"(?:/[a-z]{2}(?:-[a-z0-9]+)*)?/(?P<kind>series|movies)/(?P<slug>[^/]+)(?:/(?P<encoded_id>[^/]+))?/?",
        re.IGNORECASE,
    )

    REGISTER_DEVICE_QUERY = (
        "mutation registerDevice($input: RegisterDeviceInput!) { "
        "registerDevice(registerDevice: $input) { grant { grantType assertion } } }"
    )
    LOGIN_QUERY = (
        "mutation login($input: LoginInput!) { login(login: $input) { account { profiles { id attributes { "
        "isDefault parentalControls { isPinProtected } } } } } }"
    )
    CHECK_EMAIL_QUERY = "query Check($email: String!) { check(email: $email) { operations nextOperation } }"
    REQUEST_OTP_QUERY = "mutation requestOtp($input: RequestOtpInput!) { requestOtp(requestOtp: $input) { accepted } }"
    AUTHENTICATE_OTP_QUERY = (
        "mutation authenticateWithOtp($input: AuthenticateWithOtpInput!) { "
        "authenticateWithOtp(authenticateWithOtp: $input) { actionGrant securityAction } }"
    )
    LOGIN_ACTION_GRANT_QUERY = (
        "mutation loginWithActionGrant($input: LoginWithActionGrantInput!) { "
        "loginWithActionGrant(login: $input) { account { profiles { id attributes { "
        "isDefault parentalControls { isPinProtected } } } } } }"
    )
    REQUEST_LICENSE_PLATE_QUERY = (
        "mutation requestLicensePlate { requestLicensePlate { licensePlate expiresInSeconds } }"
    )
    REFRESH_TOKEN_QUERY = (
        "mutation refreshToken($input: RefreshTokenInput!) { "
        "refreshToken(refreshToken: $input) { activeSession { sessionId } } }"
    )
    SWITCH_PROFILE_QUERY = (
        "mutation switchProfile($input: SwitchProfileInput!) { "
        "switchProfile(switchProfile: $input) { account { id } } }"
    )

    @staticmethod
    @click.command(name="DSNP", short_help="https://www.disneyplus.com", help=__doc__)
    @click.argument("title", type=str)
    @click.pass_context
    def cli(ctx: click.Context, title: str) -> DSNP:
        return DSNP(ctx, title)

    _client_key = ""
    _session_refresh_token: str | None = None
    _token_expires_at: float | None = None
    _saved_refresh_token: str | None = None
    _session_method = "pairing"

    def __init__(self, ctx: click.Context, title: str) -> None:
        try:
            self.title_id = self.parse_title(title)
        except ValueError:
            parsed = urlsplit(title)
            if parsed.netloc or title.lower().startswith(("http://", "https://")):
                raise
            # Serve's search route passes the user's free-text query; keep it for search() and
            # let get_titles keep failing closed on it via _resolve_title_url. Colon titles like
            # "Alien: Romulus" parse with a scheme-shaped prefix and are still free text.
            self.title_id = title
        self._playback: dict[str, JsonObject] = {}
        self._authorization = ""
        self._device_authorization = ""
        self._cdm = getattr(ctx.obj, "cdm", None)
        super().__init__(ctx)

    @classmethod
    def parse_title(cls, value: str) -> str:
        if cls.ID_RE.fullmatch(value):
            return value.lower()
        entity = cls.ENTITY_RE.fullmatch(value)
        if entity:
            return entity.group("id").lower()

        parsed = urlsplit(value)
        if cls._is_disney_url(parsed):
            entity = cls.ENTITY_RE.search(parsed.path)
            if entity:
                return entity.group("id").lower()
            if cls.TITLE_PATH_RE.fullmatch(parsed.path):
                return value
        raise ValueError("Expected a Disney+ entity ID, browse URL, or series or movie page URL")

    @staticmethod
    def _is_disney_url(parsed: SplitResult) -> bool:
        hostname = (parsed.hostname or "").lower()
        return parsed.scheme == "https" and (hostname == "disneyplus.com" or hostname.endswith(".disneyplus.com"))

    def authenticate(
        self,
        cookies: CookieJar | None = None,
        credential: Credential | None = None,
    ) -> None:
        super().authenticate(cookies, credential)
        self.observe_authentication(
            AuthenticationObservation(AuthenticationState.READY, available_methods=self.AUTH_METHODS)
        )
        self._rejected_session_method: str | None = None
        client_id, client_key = self._web_client()
        self._client_key = client_key
        self._set_bamsdk_headers(client_id)

        # An explicitly supplied credential identifies the fallback account.
        # Pairing remains first; credential sessions require a matching label.
        account_label = credential.username if credential else None
        lock = self._session_lock()
        # Serialize the restore/login/store sequence per session file so a
        # concurrent refresh of another account cannot overwrite this login.
        with lock:
            restored = self._restore_session(client_key, account=account_label)
            restored_session = restored is not None
            fresh_credential_login = False
            if restored is None:
                if not credential:
                    # Only pairing is left, so fail before registering a device nobody can approve.
                    ensure_user_present(self._input_bridge)
                device, region = self._graphql_response(
                    self._endpoint("register"),
                    "registerDevice",
                    self.REGISTER_DEVICE_QUERY,
                    {"input": self._device_input()},
                    client_key,
                )
                self._device_authorization = f"Bearer {self._access_token(device)}"
                if credential:
                    if self._rejected_session_method == "pairing":
                        self.observe_authentication(
                            AuthenticationObservation(
                                AuthenticationState.FALLBACK,
                                method="pairing",
                                next_method="credentials",
                                failure=AuthenticationFailure.AUTHENTICATION_REJECTED,
                            )
                        )
                    elif self._rejected_session_method == "credentials":
                        self.observe_authentication(
                            AuthenticationObservation(AuthenticationState.REPAIRING, method="credentials")
                        )
                    logging.getLogger("DSNP").info("DSNP authentication path: credential_fallback")
                    account, operation = self._credential_login(credential, self._access_token(device))
                    profile_id = self._default_profile(account, operation)
                    authenticated = self._graphql(
                        self._endpoint("graphql"),
                        "switchProfile",
                        self.SWITCH_PROFILE_QUERY,
                        {"input": {"profileId": profile_id}},
                        self._access_token(account),
                    )
                    fresh_credential_login = True
                    method = "credentials"
                else:
                    if self._rejected_session_method == "pairing":
                        self.observe_authentication(
                            AuthenticationObservation(AuthenticationState.REPAIRING, method="pairing")
                        )
                    elif self._rejected_session_method == "credentials":
                        self.observe_authentication(
                            AuthenticationObservation(
                                AuthenticationState.FALLBACK,
                                method="credentials",
                                next_method="pairing",
                                failure=AuthenticationFailure.AUTHENTICATION_REJECTED,
                            )
                        )
                    logging.getLogger("DSNP").info("DSNP authentication path: pairing_fallback")
                    authenticated = self._device_login(device, region, client_key)
                    method = "pairing"
            else:
                logging.getLogger("DSNP").info("DSNP authentication path: saved_refresh")
                authenticated, method = restored

            self._use_token(authenticated)
            self._session_method = method
            self._store_session(
                authenticated,
                method=method,
                account=account_label if method == "credentials" else None,
                keep_label=restored_session,
                evict_on_failure=fresh_credential_login,
            )
            self._saved_refresh_token = self._file_refresh_token()
            self.observe_authentication(AuthenticationObservation(AuthenticationState.AUTHENTICATED, method=method))

    def _session_lock(self, timeout: float = _SESSION_FILE_LOCK_WAIT_SECONDS) -> AbstractContextManager[None]:
        session_path = self._session_path()
        if session_path is None:
            return nullcontext()
        return exclusive_session_lock(
            session_path,
            timeout=timeout,
            check_active=self._check_session_wait_active,
            lock_suffix=".session-lock",
        )

    def _use_token(self, payload: JsonObject) -> None:
        self._authorization = f"Bearer {self._access_token(payload)}"
        try:
            token = require_object(self._sdk_data(payload).get("token"), "authentication token")
        except ValueError:
            token = {}  # No token details means no renewal data; the run keeps the token it has.
        expires_in = optional_int(token.get("expiresIn"))
        self._token_expires_at = time.time() + expires_in if expires_in is not None and expires_in > 0 else None
        self._session_refresh_token = optional_string(token.get("refreshToken"))

    def _renew_token(self) -> None:
        if not self._session_refresh_token:
            return
        try:
            renewed = self._graphql(
                self._endpoint("register"),
                "refreshToken",
                self.REFRESH_TOKEN_QUERY,
                {"input": {"refreshToken": self._session_refresh_token}},
                self._client_key,
            )
            self._use_token(renewed)
        except (requests.RequestException, ValueError) as error:
            response = getattr(error, "response", None)
            # An unreadable reply body is a requests error too, but it is not an outage.
            transport = isinstance(error, requests.RequestException) and not isinstance(error, requests.JSONDecodeError)
            if transport and (response is None or response.status_code >= 500):
                # Worded without "token": the API reads that word as a sign-in failure and stops retrying.
                reason = type(error).__name__ if response is None else f"HTTP {response.status_code}"
                raise ValueError(
                    f"Disney+ account renewal is temporarily unavailable ({reason}); retry the run"
                ) from None
            raise ValueError("Disney+ could not renew the access token; retry the run") from error
        # Disney issues a new refresh token on every refresh; keep the file on the newest one.
        # The renewed token already works, so a busy or unwritable file only costs a warning.
        try:
            with self._session_lock(_RENEWED_SESSION_SAVE_WAIT_SECONDS):
                path = self._session_path()
                # Another run may have signed in to a different account on this file since this run
                # last saved it; its label and refresh token must not be overwritten.
                if path is not None and self._stored_refresh_token(path) != self._saved_refresh_token:
                    logging.getLogger("DSNP").warning(
                        "DSNP kept the renewed session in memory: the session file was replaced by another run"
                    )
                    return
                self._store_session(renewed, method=self._session_method, keep_label=True)
                # A failed write leaves the earlier token on disk; track that, not the renewed one.
                self._saved_refresh_token = self._file_refresh_token()
        except (OSError, ValueError) as error:
            logging.getLogger("DSNP").warning("DSNP could not save the renewed session: %s", error)

    def _check_session_wait_active(self) -> None:
        bridge = getattr(self, "_input_bridge", None)
        if bridge is not None:
            ensure_user_active(bridge)

    def _session_path(self) -> Path | None:
        configured = self.config.get("session_file")
        if not isinstance(configured, str) or not configured:
            return None
        path = Path(configured).expanduser()
        ensure_outside_repository(path, "DSNP session_file must be outside this repository")
        return path

    def _restore_session(self, client_key: str, *, account: str | None = None) -> tuple[JsonObject, str] | None:
        path = self._session_path()
        if path is None:
            return None
        try:
            stored = read_private_json(path)
            if stored is None:
                return None
            state = require_object(stored, "stored session")
            method = require_string(state.get("method", "pairing"), "stored authentication method")
            if method not in self.AUTH_METHODS:
                raise ValueError("invalid stored authentication method")
            self.observe_authentication(AuthenticationObservation(AuthenticationState.SESSION_PRESENT, method=method))
            refresh_token = require_string(state.get("refresh_token"), "stored session")
            stored_account = state.get("account")
            if stored_account is not None and not isinstance(stored_account, str):
                raise ValueError("invalid stored account")
        except (OSError, TypeError, ValueError) as error:
            # Ignoring the file is intended (a credential login can replace it), but silently
            # starting a new sign-in hides a permission mistake from a run with no terminal.
            # The error text names the full path; keep its reason but only the file name.
            logging.getLogger("DSNP").warning(
                "DSNP ignored the stored session file: %s", str(error).replace(str(path), path.name)
            )
            return None
        if account is not None and (
            (method == "credentials" and stored_account is None)
            or (stored_account is not None and stored_account.lower() != account.lower())
        ):
            # Credential sessions require a matching account label. Pairing
            # predates labels, but a known mismatch must still be rejected.
            return None
        try:
            self.observe_authentication(AuthenticationObservation(AuthenticationState.RENEWING, method=method))
            refreshed = self._graphql(
                self._endpoint("register"),
                "refreshToken",
                self.REFRESH_TOKEN_QUERY,
                {"input": {"refreshToken": refresh_token}},
                client_key,
            )
            return refreshed, method
        except requests.RequestException as error:
            raise ValueError("Disney+ could not refresh saved session; retry before signing in again") from error
        except ValueError as error:
            message = str(error).strip().casefold()
            if message == "invalid refresh token" or (
                "encrypted jwt rejected:" in message and "decryption failed:" in message
            ):
                self._rejected_session_method = method
                self.observe_authentication(
                    AuthenticationObservation(AuthenticationState.SESSION_REJECTED, method=method)
                )
                return None
            raise ValueError("Disney+ could not refresh saved session; retry before signing in again") from error

    def _store_session(
        self,
        payload: JsonObject,
        *,
        method: str,
        account: str | None = None,
        keep_label: bool = False,
        evict_on_failure: bool = False,
    ) -> None:
        path = self._session_path()
        if path is None:
            return
        try:
            refresh_token = self._refresh_token(payload)
        except ValueError:
            if evict_on_failure:
                # A successful credential login that cannot be persisted must not
                # leave a previous account's session available for later restores.
                self._evict_session(path)
            return
        if account is None and keep_label:
            # Only a session that was actually restored keeps the file's account
            # label; a fresh pairing may be for any account and stores unlabelled.
            account = self._stored_account(path)
        state: JsonObject = {"refresh_token": refresh_token, "method": method}
        if account is not None:
            state["account"] = account
        if not write_private_json_or_warn(path, state, service="DSNP") and evict_on_failure:
            # The failed write left the previous account's session on disk. Drop it unless the
            # write failed after the replace, when the file already holds this login.
            if self._stored_state(path) != state:
                self._evict_session(path)

    def _file_refresh_token(self) -> str | None:
        path = self._session_path()
        return None if path is None else self._stored_refresh_token(path)

    @staticmethod
    def _stored_refresh_token(path: Path) -> str | None:
        try:
            stored = read_private_json(path)
            if stored is None:
                return None
            token = require_object(stored, "stored session").get("refresh_token")
        except (OSError, TypeError, ValueError):
            return None
        return token if isinstance(token, str) and token else None

    @staticmethod
    def _stored_state(path: Path) -> JsonObject | None:
        try:
            stored = read_private_json(path)
            return require_object(stored, "stored session") if stored is not None else None
        except (OSError, TypeError, ValueError):
            return None

    @classmethod
    def _stored_account(cls, path: Path) -> str | None:
        state = cls._stored_state(path)
        account = state.get("account") if state is not None else None
        return account if isinstance(account, str) and account else None

    @staticmethod
    def _evict_session(path: Path) -> None:
        try:
            if not path.is_symlink():
                path.unlink(missing_ok=True)
        except OSError as error:
            # Leaving the file would let a later run without credentials restore the previous account.
            raise ValueError(
                "Disney+ could not store this login and could not remove the previous account's session "
                f"from {path.name}; fix the session file permissions and sign in again"
            ) from error

    def _set_bamsdk_headers(self, client_id: str) -> None:
        bamsdk = require_object(self.config.get("bamsdk"), "BAMSDK configuration")
        self.session.headers.update(
            {
                "x-bamsdk-client-id": client_id,
                "x-bamsdk-platform": require_string(bamsdk.get("platform"), "BAMSDK platform"),
                "x-bamsdk-version": require_string(bamsdk.get("version"), "BAMSDK version"),
                "x-application-version": require_string(bamsdk.get("application_version"), "application version"),
                "x-dss-edge-accept": "vnd.dss.edge+json; version=2",
                "x-dss-feature-filtering": "true",
            }
        )

    def _credential_login(self, credential: Credential, device_access: str) -> tuple[JsonObject, str]:
        check = self._graphql(
            self._endpoint("graphql"),
            "Check",
            self.CHECK_EMAIL_QUERY,
            {"email": credential.username},
            device_access,
        )
        operation = self._login_operation(check)
        if operation.lower() == "register":
            raise EnvironmentError("Disney+ did not find that account")
        if operation.lower() == "otp":
            return self._otp_login(credential.username, device_access), "loginWithActionGrant"
        return (
            self._graphql(
                self._endpoint("graphql"),
                "login",
                self.LOGIN_QUERY,
                {"input": {"email": credential.username, "password": credential.password}},
                device_access,
            ),
            "login",
        )

    def _otp_login(self, email: str, device_access: str) -> JsonObject:
        # A request with no user cannot enter the code, so fail before asking Disney+ to email one.
        ensure_user_present(self._input_bridge)
        requested = self._graphql(
            self._endpoint("graphql"),
            "requestOtp",
            self.REQUEST_OTP_QUERY,
            {"input": {"email": email, "reason": "Login"}},
            device_access,
        )
        request_data = require_object(
            require_object(requested.get("data"), "OTP data").get("requestOtp"), "OTP request"
        )
        if request_data.get("accepted") is not True:
            raise EnvironmentError("Disney+ did not accept the emailed-code request")

        passcode = self.request_input(f"Enter the six-digit Disney+ code emailed to {email}").strip()
        if not re.fullmatch(r"\d{6}", passcode):
            raise ValueError("Disney+ requires a six-digit emailed code")
        verified = self._graphql(
            self._endpoint("graphql"),
            "authenticateWithOtp",
            self.AUTHENTICATE_OTP_QUERY,
            {"input": {"email": email, "passcode": passcode}},
            device_access,
        )
        verified_data = require_object(
            require_object(verified.get("data"), "OTP verification data").get("authenticateWithOtp"),
            "OTP verification",
        )
        action_grant = require_string(verified_data.get("actionGrant"), "OTP action grant")
        return self._graphql(
            self._endpoint("graphql"),
            "loginWithActionGrant",
            self.LOGIN_ACTION_GRANT_QUERY,
            {"input": {"actionGrant": action_grant}},
            device_access,
        )

    @staticmethod
    def _login_operation(payload: JsonObject) -> str:
        data = require_object(payload.get("data"), "account check data")
        check = require_object(data.get("check"), "account check")
        operations = require_list(check.get("operations"), "account operations")
        if not operations:
            raise ValueError("Disney+ returned no account login operation")
        return require_string(operations[0], "account login operation")

    def _device_login(self, device: JsonObject, region: str, client_key: str) -> JsonObject:
        ensure_user_present(self._input_bridge)
        config = self._bamsdk_config()
        license_plate, expires = self._request_license_plate(self._access_token(device))
        pairing = self._pairing_client(config, region, device)
        try:
            pairing.start()
            paired = self.wait_for_approval(
                f"Open https://www.disneyplus.com/begin and enter code {license_plate}",
                pairing.poll,
                timeout=expires,
                interval=1,
            )
        finally:
            pairing.close()

        refresh_token = self._exchange_pairing(config, paired, self._refresh_token(device), client_key)
        return self._graphql(
            self._endpoint("register"),
            "refreshToken",
            self.REFRESH_TOKEN_QUERY,
            {"input": {"refreshToken": refresh_token}},
            client_key,
        )

    def _bamsdk_config(self) -> JsonObject:
        response = self.session.get(self._endpoint("bamsdk_config"))
        response.raise_for_status()
        return require_object(response.json(), "BAMSDK client configuration")

    def _request_license_plate(self, device_access: str) -> tuple[str, int]:
        response = self._graphql(
            self._endpoint("graphql"),
            "requestLicensePlate",
            self.REQUEST_LICENSE_PLATE_QUERY,
            {},
            device_access,
        )
        data = require_object(response.get("data"), "device-code data")
        plate = require_object(data.get("requestLicensePlate"), "device code")
        code = require_string(plate.get("licensePlate"), "device code")
        expires = require_int(plate.get("expiresInSeconds"), "device-code expiry")
        if expires <= 0:
            raise ValueError("Disney+ returned an expired device code")
        return code, min(expires, 600)

    def _pairing_client(self, config: JsonObject, region: str, device: JsonObject) -> DevicePairing:
        endpoint = self._mapped_bamsdk_endpoint(
            config,
            service="connectionPairing",
            mapping="regionalEndpointMapping",
            region=region,
            scheme="https",
        )
        response = self.session.post(
            endpoint,
            json={
                "algorithm": "Felix",
                "application": {"id": "com.disney.disneyplus", "name": "Disney+", "version": "1"},
                "device": {
                    "manufacturer": "microsoft",
                    "model": "chrome",
                    "operatingSystem": "windows",
                    "operatingSystemVersion": "1",
                },
            },
            headers={"Authorization": f"Bearer {self._access_token(device)}"},
        )
        response.raise_for_status()
        payload = self._api_payload(response, "connection pairing")
        pairing = require_object(payload.get("pairing"), "connection pairing")
        sdk = self._sdk_data(device)
        session = require_object(sdk.get("session"), "device session")
        headers = {str(name): str(value) for name, value in self.session.headers.items()}
        proxy = self.session.proxies.get("all") or self.session.proxies.get("https") or self.session.proxies.get("http")
        return DevicePairing(
            url=self._mapped_bamsdk_endpoint(
                config,
                service="socket",
                mapping="pairedConnectionEndpointMapping",
                region=region,
                scheme="wss",
            ),
            pairing_id=require_string(pairing.get("id"), "connection pairing ID"),
            verification=require_string(pairing.get("verification"), "connection pairing verification"),
            algorithm_parameter=require_string(payload.get("algorithmParameter"), "connection pairing parameters"),
            session_id=require_string(session.get("sessionId"), "device session ID"),
            headers=headers,
            proxy=optional_string(proxy),
        )

    def _exchange_pairing(
        self,
        config: JsonObject,
        paired: JsonObject,
        device_refresh: str,
        client_key: str,
    ) -> str:
        response = self.session.post(
            self._bamsdk_endpoint(config, service="token", endpoint="exchange", scheme="https"),
            data={
                "grant_type": "urn:ietf:params:oauth:grant-type:token-exchange",
                "subject_token": require_string(paired.get("refreshToken"), "paired refresh token"),
                "subject_token_type": "urn:ietf:params:oauth:token-type:refresh_token",
                "actor_token": device_refresh,
                "actor_token_type": "urn:ietf:params:oauth:token-type:refresh_token",
                "platform": "browser",
            },
            headers={"Authorization": f"Bearer {client_key}"},
        )
        response.raise_for_status()
        payload = self._api_payload(response, "device token exchange")
        return require_string(payload.get("refresh_token"), "account refresh token")

    @classmethod
    def _mapped_bamsdk_endpoint(
        cls,
        config: JsonObject,
        *,
        service: str,
        mapping: str,
        region: str,
        scheme: str,
    ) -> str:
        client = cls._bamsdk_client(config, service)
        extras = require_object(client.get("extras"), f"{service} extras")
        regions = require_object(extras.get(mapping), f"{service} region mapping")
        endpoint = require_string(regions.get(region), f"{service} endpoint name")
        return cls._bamsdk_endpoint(config, service=service, endpoint=endpoint, scheme=scheme)

    @classmethod
    def _bamsdk_endpoint(
        cls,
        config: JsonObject,
        *,
        service: str,
        endpoint: str,
        scheme: str,
    ) -> str:
        client = cls._bamsdk_client(config, service)
        endpoints = require_object(client.get("endpoints"), f"{service} endpoints")
        value = require_object(endpoints.get(endpoint), f"{service} endpoint")
        url = require_string(value.get("href"), f"{service} endpoint URL")
        parsed = urlsplit(url)
        hostname = (parsed.hostname or "").lower()
        if parsed.scheme != scheme or not (hostname == "bamgrid.com" or hostname.endswith(".bamgrid.com")):
            raise ValueError(f"Disney+ returned invalid {service} endpoint URL")
        return url

    @staticmethod
    def _bamsdk_client(config: JsonObject, service: str) -> JsonObject:
        services = require_object(config.get("services"), "BAMSDK services")
        selected = require_object(services.get(service), f"{service} service")
        return require_object(selected.get("client"), f"{service} client")

    def _web_client(self) -> tuple[str, str]:
        response = self.session.get(self._endpoint("home"))
        response.raise_for_status()
        match = re.search(
            r'"clientId"\s*:\s*"([^"]+)"\s*,\s*"clientApiKey"\s*:\s*"([^"]+)"',
            response.text,
        )
        if not match:
            raise ValueError("Disney+ did not expose its web client configuration")
        return match.group(1), match.group(2)

    @staticmethod
    def _device_input() -> JsonObject:
        return {
            "deviceFamily": "browser",
            "applicationRuntime": "chrome",
            "deviceProfile": "windows",
            "deviceLanguage": "en-AU",
            "devicePlatformId": "browser",
            "attributes": {
                "brand": "chrome",
                "browserName": "chrome",
                "browserVersion": "1",
                "manufacturer": "microsoft",
                "operatingSystem": "windows",
                "operatingSystemVersion": "1",
            },
        }

    def _graphql(
        self,
        url: str,
        operation: str,
        query: str,
        variables: JsonObject,
        bearer: str,
    ) -> JsonObject:
        return self._graphql_response(url, operation, query, variables, bearer)[0]

    def _graphql_response(
        self,
        url: str,
        operation: str,
        query: str,
        variables: JsonObject,
        bearer: str,
    ) -> tuple[JsonObject, str]:
        response = self.session.post(
            url,
            json={"operationName": operation, "query": query, "variables": variables},
            headers={"Authorization": f"Bearer {bearer}"},
        )
        response.raise_for_status()
        payload = self._api_payload(response, operation)
        region = optional_string(response.headers.get("x-bamtech-region")) or ""
        return payload, region

    @staticmethod
    def _api_payload(response: Response, operation: str) -> JsonObject:
        payload = require_object(response.json(), f"{operation} response")
        errors = payload.get("errors")
        if errors:
            first = require_object(require_list(errors, f"{operation} errors")[0], f"{operation} error")
            message = optional_string(first.get("message")) or optional_string(first.get("description"))
            raise ValueError(message or f"Disney+ {operation} failed")
        return payload

    @staticmethod
    def _access_token(payload: JsonObject) -> str:
        sdk = DSNP._sdk_data(payload)
        token = require_object(sdk.get("token"), "authentication token")
        return require_string(token.get("accessToken"), "access token")

    @staticmethod
    def _refresh_token(payload: JsonObject) -> str:
        token = require_object(DSNP._sdk_data(payload).get("token"), "authentication token")
        return require_string(token.get("refreshToken"), "refresh token")

    @staticmethod
    def _sdk_data(payload: JsonObject) -> JsonObject:
        extensions = require_object(payload.get("extensions"), "authentication extensions")
        return require_object(extensions.get("sdk"), "authentication SDK data")

    @staticmethod
    def _default_profile(payload: JsonObject, operation: str = "login") -> str:
        data = require_object(payload.get("data"), "login data")
        login = require_object(data.get(operation), "login account")
        account = require_object(login.get("account"), "account")
        profiles = [require_object(value, "profile") for value in require_list(account.get("profiles"), "profiles")]
        unlocked: list[str] = []
        for profile in profiles:
            attributes = require_object(profile.get("attributes"), "profile attributes")
            parental = require_object(attributes.get("parentalControls"), "profile parental controls")
            if parental.get("isPinProtected") is False:
                profile_id = require_string(profile.get("id"), "profile ID")
                if attributes.get("isDefault") is True:
                    return profile_id
                unlocked.append(profile_id)
        if unlocked:
            return unlocked[0]
        raise EnvironmentError("Disney+ has no unlocked profile available")

    def _resolve_title_url(self, url: str) -> str:
        parsed = urlsplit(url)
        path = self.TITLE_PATH_RE.fullmatch(parsed.path)
        # Free text kept for search can carry a title path without a Disney+ host; never resolve it.
        if path is None or not self._is_disney_url(parsed):
            raise ValueError(f"Disney+ URL did not resolve to a title: {url}")
        if path.group("encoded_id"):
            return self._redirect_entity(url)

        slug = path.group("slug")
        kind = path.group("kind").lower()
        encoded_ids = self._legacy_search(kind, slug) if self._device_authorization else set()
        if len(encoded_ids) == 1:
            page = f"{parsed.path.rstrip('/')}/{encoded_ids.pop()}"
            return self._redirect_entity(parsed._replace(path=page, query="", fragment="").geturl())
        entity_ids = set() if encoded_ids else self._explore_search(slug, kind)
        # A near-match could download the wrong show, so anything but one exact title is an error.
        if len(entity_ids) != 1:
            raise ValueError(f"Disney+ search did not find one title for {slug!r}; use its entity browse URL")
        return entity_ids.pop()

    def _redirect_entity(self, url: str) -> str:
        # Disney+ redirects /series/<slug>/<encoded ID> pages to the entity browse URL without signing in.
        # It intermittently answers 404 for valid IDs, so retry before treating the ID as unknown.
        response = self.session.get(url)
        for _ in range(self.REDIRECT_RETRIES):
            if response.status_code != 404:
                break
            response = self.session.get(url)
        response.raise_for_status()
        final = urlsplit(response.url)
        entity = self.ENTITY_RE.search(final.path)
        if not self._is_disney_url(final) or not entity:
            raise ValueError(f"Disney+ URL did not resolve to a title: {url}")
        return entity.group("id").lower()

    def _legacy_search(self, kind: str, slug: str) -> set[str]:
        # This index accepts the device token but reflects the US catalogue, so Australia-only titles are absent.
        response = self.session.get(
            self._endpoint("legacy_search", query=quote(slug.replace("-", " "), safe="")),
            headers={"Authorization": self._device_authorization},
        )
        response.raise_for_status()
        data = require_object(require_object(response.json(), "search response").get("data"), "search data")
        search = require_object(data.get("search"), "search results")
        wanted = self._title_slug(slug)
        encoded_ids: set[str] = set()
        for value in require_list(search.get("hits"), "search hits"):
            hit = require_object(require_object(value, "search hit").get("hit"), "search hit")
            if kind == "series" and hit.get("type") == "DmcSeries":
                encoded_id, source = hit.get("encodedSeriesId"), "series"
            elif kind == "movies" and hit.get("type") == "DmcVideo" and hit.get("programType") == "movie":
                encoded_id, source = (
                    require_object(hit.get("family"), "search hit family").get("encodedFamilyId"),
                    "program",
                )
            else:
                continue
            title: JsonObject = hit
            for key in ("text", "title", "full", source, "default"):
                title = require_object(title.get(key), "search hit title")
            if wanted and self._title_slug(require_string(title.get("content"), "search hit title")) == wanted:
                encoded_ids.add(require_string(encoded_id, "search hit ID"))
        return encoded_ids

    def _explore_search(self, slug: str, kind: str) -> set[str]:
        # Signed-in Explore search (shape confirmed against a live capture under #140): results
        # arrive as data.page.containers[].items[] with visuals.title and entity actions. Explore
        # refuses device tokens, so without a signed-in session the refusal reads as no match.
        response = self.session.get(
            self._endpoint("search"),
            params={"query": slug.replace("-", " "), "queryType": "ge"},
            headers=self._auth_headers(),
        )
        if not response.ok:
            return set()
        data = require_object(require_object(response.json(), "search response").get("data"), "search data")
        page = require_object(data.get("page"), "search page")
        wanted = self._title_slug(slug)
        entity_ids: set[str] = set()
        for value in require_list(page.get("containers"), "search containers"):
            container = require_object(value, "search container")
            for item in require_list(container.get("items", []), "search results"):
                result = require_object(item, "search result")
                visuals = result.get("visuals")
                title = optional_string(visuals.get("title")) if isinstance(visuals, dict) else None
                if wanted and title and self._title_slug(title) == wanted:
                    entity_ids.update(
                        entity_id
                        for entity_id in self._result_entity_ids(result)
                        if self._entity_matches_kind(entity_id, kind)
                    )
        return entity_ids

    def _entity_matches_kind(self, entity_id: str, kind: str) -> bool:
        response = self.session.get(
            self._endpoint("page", id=entity_id),
            params={"disableSmartFocus": "true", "limit": 999, "limitEnhanced": 0},
            headers=self._auth_headers(),
        )
        response.raise_for_status()
        data = require_object(require_object(response.json(), "page response").get("data"), "page data")
        page = require_object(data.get("page"), "page")
        containers = [
            require_object(value, "page container") for value in require_list(page.get("containers"), "page containers")
        ]
        is_series = any(container.get("type") == "episodes" for container in containers)
        return is_series == (kind == "series")

    @classmethod
    def _result_entity_ids(cls, result: JsonObject) -> set[str]:
        entity_ids: set[str] = set()
        for value in require_list(result.get("actions", []), "search result actions"):
            action = require_object(value, "search result action")
            for key in ("pageId", "deeplinkId"):
                entity = cls.ENTITY_RE.fullmatch(optional_string(action.get(key)) or "")
                if entity:
                    entity_ids.add(entity.group("id").lower())
        return entity_ids

    @staticmethod
    def _title_slug(value: str) -> str:
        # shortcut: non-ASCII letters do not match and fail with a clear error; transliterate if a real title needs it
        return re.sub(r"[^a-z0-9]+", "-", re.sub(r"['\u2019]", "", value.lower())).strip("-")

    def search(self) -> Generator[SearchResult, None, None]:
        # Unshacklarr's "Find it on Disney+" button: the signed-in Explore endpoint is the one
        # the Disney+ app's own search box uses, so free text yields title pages directly.
        response = self.session.get(
            self._endpoint("search"),
            params={"query": self.title_id, "queryType": "ge"},
            headers=self._auth_headers(),
        )
        response.raise_for_status()
        data = require_object(require_object(response.json(), "search response").get("data"), "search data")
        page = require_object(data.get("page"), "search page")
        seen: set[str] = set()
        for value in require_list(page.get("containers"), "search containers"):
            container = require_object(value, "search container")
            for item in require_list(container.get("items", []), "search results"):
                result = require_object(item, "search result")
                visuals = result.get("visuals")
                visuals = visuals if isinstance(visuals, dict) else {}
                title = optional_string(visuals.get("title"))
                entity_ids = self._result_entity_ids(result)
                # An item whose actions name different entities has no safe pick for the
                # displayed title — drop it rather than link the wrong browse page.
                if not title or len(entity_ids) != 1:
                    continue
                entity_id = next(iter(entity_ids))
                if entity_id in seen:
                    continue
                seen.add(entity_id)
                year = self._year(visuals)
                yield SearchResult(
                    id_=entity_id,
                    title=title,
                    description=self._description(visuals),
                    label=str(year) if year is not None else None,
                    url=f"https://www.disneyplus.com/browse/entity-{entity_id}",
                )

    def get_titles(self) -> Titles_T:
        if not self.ID_RE.fullmatch(self.title_id):
            self.title_id = self._resolve_title_url(self.title_id)
        response = self.session.get(
            self._endpoint("page", id=self.title_id),
            params={"disableSmartFocus": "true", "limit": 999, "limitEnhanced": 0},
            headers=self._auth_headers(),
        )
        response.raise_for_status()
        data = require_object(require_object(response.json(), "page response").get("data"), "page data")
        page = require_object(data.get("page"), "page")
        containers = [
            require_object(value, "page container") for value in require_list(page.get("containers"), "page containers")
        ]
        details = next((value for value in containers if value.get("type") == "details"), None)
        if details is None:
            raise ValueError("Disney+ page did not contain title details")

        visuals = require_object(details.get("visuals"), "title visuals")
        name = require_string(visuals.get("title") or visuals.get("name"), "title name")
        episodes = next((value for value in containers if value.get("type") == "episodes"), None)
        if episodes:
            return Series(self._episodes(name, episodes))

        action = self._playback_action(details)
        language, language_inferred = self._language(action)
        return Movies(
            [
                Movie(
                    id_=self.title_id,
                    service=type(self),
                    name=name,
                    year=self._year(visuals),
                    language=language,
                    data={
                        "resource_id": require_string(action.get("resourceId"), "movie resource ID"),
                        "language_inferred": language_inferred,
                    },
                    description=self._description(visuals),
                )
            ]
        )

    def _episodes(self, show_name: str, container: JsonObject) -> list[Episode]:
        seasons = [require_object(value, "season") for value in require_list(container.get("seasons"), "seasons")]
        episodes: list[Episode] = []
        language: Language | None = None
        language_inferred = False
        for season in seasons:
            season_id = require_string(season.get("id"), "season ID")
            for item in self._season_items(season_id):
                visuals = require_object(item.get("visuals"), "episode visuals")
                action = self._playback_action(item)
                if language is None:
                    # shortcut: one language per series, from the first episode; upgrade if per-episode originals appear
                    language, language_inferred = self._language(action)
                episodes.append(
                    Episode(
                        id_=require_string(item.get("id"), "episode ID"),
                        service=type(self),
                        title=show_name,
                        season=require_int(visuals.get("seasonNumber"), "season number"),
                        number=require_int(visuals.get("episodeNumber"), "episode number"),
                        name=optional_string(visuals.get("episodeTitle")),
                        year=self._year(visuals),
                        language=language,
                        data={
                            "resource_id": require_string(action.get("resourceId"), "episode resource ID"),
                            "language_inferred": language_inferred,
                        },
                        description=self._description(visuals),
                    )
                )
        return episodes

    def _season_items(self, season_id: str) -> list[JsonObject]:
        items: list[JsonObject] = []
        episode_ids: set[str] = set()
        offset = 0
        while True:
            response = self.session.get(
                self._endpoint("season", id=season_id),
                params={"limit": 200, "offset": offset},
                headers=self._auth_headers(),
            )
            response.raise_for_status()
            data = require_object(require_object(response.json(), "season response").get("data"), "season data")
            season = require_object(data.get("season"), "season")
            page = [require_object(value, "episode") for value in require_list(season.get("items"), "episodes")]
            pagination = require_object(season.get("pagination"), "season pagination")
            has_more = pagination.get("hasMore")
            current_offset = optional_int(pagination.get("currentOffset"))
            if not isinstance(has_more, bool) or current_offset != offset:
                raise ValueError("Disney+ returned invalid season pagination")
            page_ids = [require_string(item.get("id"), "episode ID") for item in page]
            if len(page_ids) != len(set(page_ids)) or episode_ids.intersection(page_ids):
                raise ValueError("Disney+ returned repeated episodes in season pagination")
            episode_ids.update(page_ids)
            items.extend(page)
            next_offset = offset + len(page)
            total = optional_int(pagination.get("totalCount"))
            if has_more and total is None:
                raise ValueError("Disney+ returned invalid season pagination")
            if not has_more or (total is not None and next_offset >= total):
                return items
            if not page:
                raise ValueError("Disney+ returned an empty non-terminal season page")
            offset = next_offset

    def _language(self, action: JsonObject) -> tuple[Language, bool]:
        availability_id = require_string(action.get("availId"), "availability ID")
        response = self.session.get(
            self._endpoint("player_experience", id=availability_id),
            headers=self._auth_headers(),
        )
        response.raise_for_status()
        data = require_object(
            require_object(response.json(), "player experience response").get("data"), "player experience data"
        )
        experience = require_object(data.get("playerExperience"), "player experience")
        # Live responses carry the language at the top level; the older
        # audioSelection shape still appears in some catalogues. audioSelection
        # describes the content's default audio, while targetLanguage is the
        # viewer's playback locale, so targetLanguage is only a last resort.
        language = optional_string(experience.get("originalLanguage"))
        inferred = False
        if language is None:
            audio = experience.get("audioSelection")
            if isinstance(audio, dict):
                language = optional_string(audio.get("default"))
        if language is None:
            language = optional_string(experience.get("targetLanguage"))
            inferred = True
        if language is None:
            raise ValueError("Disney+ returned no original language")
        return Language.get(language), inferred

    @staticmethod
    def _playback_action(value: JsonObject) -> JsonObject:
        actions = [require_object(item, "title action") for item in require_list(value.get("actions"), "title actions")]
        action = next((item for item in actions if item.get("type") == "playback"), None)
        if action is None:
            raise ValueError("Disney+ title is not playable")
        return action

    @staticmethod
    def _description(visuals: JsonObject) -> str | None:
        value = visuals.get("description")
        if not isinstance(value, dict):
            return None
        description = require_object(value, "description")
        return next(
            (text for key in ("full", "medium", "brief") if (text := optional_string(description.get(key)))),
            None,
        )

    @staticmethod
    def _year(visuals: JsonObject) -> int | None:
        parts = visuals.get("metastringParts")
        if not isinstance(parts, dict):
            return None
        years = require_object(parts, "metadata strings").get("releaseYearRange")
        if not isinstance(years, dict):
            return None
        years = require_object(years, "release years")
        return optional_int(years.get("startYear"))

    def get_tracks(self, title: Title_T) -> Tracks:
        title_data = require_object(title.data, "title data")
        resource_id = require_string(title_data.get("resource_id"), "playback resource ID")
        attributes: JsonObject = {
            "codecs": {"supportsMultiCodecMaster": False},
            "protocol": "HTTPS",
            "frameRates": [60],
            "assetInsertionStrategy": "SGAI",
            "playbackInitializationContext": "ONLINE",
            "resolution": {"max": ["1280x720"]},
        }
        scenario = "ctr-regular"
        if _is_high_security_cdm(self._cdm):
            scenario = "ctr-high"
            attributes["resolution"] = {"max": ["3840x2160"]}
            attributes["codecs"] = {"supportsMultiCodecMaster": False, "video": ["h.264", "h.265"]}
            attributes["audioTypes"] = ["ATMOS", "DTS_X"]
        payload = {
            "playbackId": resource_id,
            "playback": {
                "attributes": attributes,
            },
        }
        response = self.session.post(
            self._endpoint("playback", scenario=scenario),
            json=payload,
            headers=self._auth_headers(Accept="application/vnd.media-service+json"),
        )
        response.raise_for_status()
        playback = require_object(response.json(), "playback response")
        stream = require_object(playback.get("stream"), "playback stream")
        source = require_object(
            next(iter(require_list(stream.get("sources"), "playback sources")), None), "playback source"
        )
        complete = require_object(source.get("complete"), "complete playback source")
        manifest_url = require_string(complete.get("url"), "manifest URL")
        manifest = urlsplit(manifest_url)
        if manifest.scheme != "https" or not manifest.hostname:
            raise ValueError("Disney+ returned invalid manifest URL")
        self._playback[str(title.id)] = playback
        tracks = HLS.from_url(manifest_url, session=self.session).to_tracks(language=title.language)
        self._align_title_language(title, tracks)
        return tracks

    @staticmethod
    def _align_title_language(title: Title_T, tracks: Tracks) -> None:
        """Adopt the one language the manifest states when the title's label disagrees.

        `targetLanguage` is the viewer's playback locale, so a manifest naming a
        single audio language is better evidence of what the title carries — but
        only where the catalogue gave no explicit language of its own.
        """
        languages = {str(track.language) for track in tracks.audio} - {"und", "unk"}
        if len(languages) != 1:
            return
        manifest_language = Language.get(languages.pop())
        if title.language is not None:
            if is_close_match(manifest_language, [title.language]):
                return
            data = title.data if isinstance(title.data, dict) else {}
            if not data.get("language_inferred"):
                return
        previous = title.language
        title.language = manifest_language
        for video in tracks.videos:
            inherited = str(video.language) in {"und", "unk"} or (
                previous is not None and is_close_match(video.language, [previous])
            )
            if inherited:
                video.language = manifest_language
        for track in tracks:
            track.is_original_lang = is_close_match(track.language, [manifest_language])

    def get_chapters(self, title: Title_T) -> Chapters:
        playback = self._playback.get(str(title.id))
        if not playback:
            return Chapters()
        stream = require_object(playback.get("stream"), "playback stream")
        editorial = stream.get("editorial", [])
        # An end marker has no name: it closes the named chapter before it.
        names: dict[str, str | None] = {
            "recap_start": "Recap",
            "recap_end": None,
            "intro_start": "Intro",
            "intro_end": None,
            "up_next": "Credits",
            "tag_start": "Tag",
        }
        markers: dict[int, str | None] = {}
        for value in require_list(editorial, "editorial markers"):
            marker = require_object(value, "editorial marker")
            label = optional_string(marker.get("label"))
            milliseconds = optional_int(marker.get("offsetMillis"))
            if label in names and milliseconds is not None:
                if markers.get(milliseconds) is None:
                    markers[milliseconds] = names[label]
        return Chapters(Chapter(milliseconds, markers[milliseconds]) for milliseconds in sorted(markers))

    def get_widevine_license(
        self,
        *,
        challenge: bytes,
        title: Title_T,
        track: AnyTrack,
    ) -> bytes:
        del title, track
        response = self.session.post(
            self._endpoint("license"),
            data=challenge,
            headers=self._auth_headers(**{"Content-Type": "application/octet-stream"}),
        )
        response.raise_for_status()
        return response.content

    def get_playready_license(
        self,
        *,
        challenge: bytes,
        title: Title_T,
        track: AnyTrack,
    ) -> bytes:
        del title, track
        response = self.session.post(
            self._endpoint("license_playready"),
            data=challenge,
            headers=self._auth_headers(
                Accept="application/xml, application/vnd.media-service+json; version=2",
                SOAPAction="http://schemas.microsoft.com/DRM/2007/03/protocols/AcquireLicense",
                **{"Content-Type": "text/xml; charset=utf-8"},
            ),
        )
        response.raise_for_status()
        return response.content

    def _auth_headers(self, **headers: str) -> dict[str, str]:
        if not self._authorization:
            raise EnvironmentError("Disney+ authentication is not initialized")
        if (
            self._token_expires_at is not None
            and time.time() >= self._token_expires_at - _TOKEN_RENEWAL_MARGIN_SECONDS
        ):
            self._renew_token()
        return {"Authorization": self._authorization, **headers}

    def _endpoint(self, name: str, **values: str) -> str:
        endpoints = require_object(self.config.get("endpoints"), "endpoint configuration")
        endpoint = require_string(endpoints.get(name), f"{name} endpoint").format(**values)
        parsed = urlsplit(endpoint)
        if parsed.scheme != "https" or not parsed.hostname:
            raise ValueError(f"Disney+ returned invalid {name} endpoint")
        return endpoint
