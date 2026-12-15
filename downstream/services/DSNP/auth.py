"""Service- and Click-context-free Disney+ authentication, pairing, renewal, and session persistence."""

from __future__ import annotations

import logging
import re
import threading
import time
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TypeVar

import requests
from requests import Response

from downstream.services._common.paired_auth import (
    ApprovalWaiter,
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
from downstream.services._common.payloads import (
    JsonObject,
    PayloadValidator,
    optional_int,
    optional_string,
)
from downstream.services._common.provider_http import classify_error
from downstream.services._common.session_files import (
    ActivityBridge,
    SessionStore,
    UnsafeSessionFileError,
    ensure_user_present,
)
from downstream.downloader.core.authentication import (
    AuthMethod,
    AuthenticationFailure,
    AuthenticationObservation,
)
from downstream.downloader.core.credential import Credential

from .pairing import DevicePairing

T = TypeVar("T")

APPROVAL_URL = "https://www.disneyplus.com/begin"
_PAYLOAD = PayloadValidator("Disney+")
_LOG = logging.getLogger("DSNP")

# Disney+ account tokens live `expiresIn` seconds (14400 in live captures); renew this long
# before expiry so a request already in flight never carries a token that lapses mid-way.
TOKEN_RENEWAL_MARGIN_SECONDS = 300
# Saving a renewed session is optional, so a run that is pairing (it holds the lock for minutes)
# must not stall the request that triggered the renewal.
RENEWED_SESSION_SAVE_WAIT_SECONDS = 5.0
# GraphQL `extensions.code` values Disney+ returns when it refuses a refresh token or its client.
REJECTED_SESSION_CODES = frozenset(
    {"token.service.invalid.grant", "token.service.unauthorized.client", "idp.error.identity.bad-credentials"}
)

REGISTER_DEVICE_QUERY = (
    "mutation registerDevice($input: RegisterDeviceInput!) { "
    "registerDevice(registerDevice: $input) { grant { grantType assertion } } }"
)
LOGIN_QUERY = (
    "mutation login($input: LoginInput!) { login(login: $input) { account { profiles { id attributes { "
    "isDefault kidsModeEnabled parentalControls { isPinProtected } } } } } }"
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
    "isDefault kidsModeEnabled parentalControls { isPinProtected } } } } } }"
)
REQUEST_LICENSE_PLATE_QUERY = "mutation requestLicensePlate { requestLicensePlate { licensePlate expiresInSeconds } }"
REFRESH_TOKEN_QUERY = (
    "mutation refreshToken($input: RefreshTokenInput!) { "
    "refreshToken(refreshToken: $input) { activeSession { sessionId } } }"
)
SWITCH_PROFILE_QUERY = (
    "mutation switchProfile($input: SwitchProfileInput!) { switchProfile(switchProfile: $input) { account { id } } }"
)


class DsnpApiError(ValueError):
    def __init__(self, message: str, code: str | None) -> None:
        super().__init__(message)
        self.code = code


def endpoint_url(config: Mapping[str, object], name: str, **values: str) -> str:
    """Resolve and validate a configured Disney+ HTTPS endpoint."""
    endpoints = _PAYLOAD.object(config.get("endpoints"), "endpoint configuration")
    endpoint = _PAYLOAD.string(endpoints.get(name), f"{name} endpoint").format(**values)
    return _PAYLOAD.https_url(endpoint, name, message=f"Disney+ returned invalid {name} endpoint")


class DsnpAuth:
    """Own Disney+ authentication, pairing, proactive token renewal, and session persistence."""

    AUTH_METHODS = ("pairing", "credentials")

    def __init__(
        self,
        session: requests.Session,
        config: Mapping[str, object],
        sessions: SessionStore,
        *,
        wait_for_approval: ApprovalWaiter | None = None,
        request_input: Callable[[str], str] | None = None,
        observe_authentication: Callable[[AuthenticationObservation], None] | None = None,
        input_bridge: ActivityBridge | None = None,
        authorization: str = "",
        device_authorization: str = "",
    ) -> None:
        self.session = session
        self.config = config
        self.sessions = sessions
        self._wait_for_approval = wait_for_approval
        self._request_input = request_input
        self._observe = observe_authentication
        self._lifecycle = AuthLifecycle(observe_authentication, self.AUTH_METHODS)  # type: ignore[arg-type]
        self._input_bridge = input_bridge
        self._authorization = authorization
        self._device_authorization = device_authorization
        self._client_key = ""
        self._session_refresh_token: str | None = None
        self._token_expires_at: float | None = None
        self._saved_refresh_token: str | None = None
        self._session_method = "pairing"
        self._session_profile_index: int | None = None
        self._rejected_session_method: str | None = None
        self._token_lock = threading.RLock()

    @property
    def authorization(self) -> str:
        return self._authorization

    @property
    def device_authorization(self) -> str:
        return self._device_authorization

    def _observe_authentication(self, observation: AuthenticationObservation) -> None:
        if self._observe is not None:
            self._observe(observation)

    def authenticate(self, *, credential: Credential | None = None) -> None:
        account_label = credential.username if credential else None
        session_path_box: list[Path | None] = [None]
        client_key_box: list[str] = [""]
        parsed_saved: dict[str, object] = {}

        @contextmanager
        def lock_and_prepare() -> Generator[None, None, None]:
            with self.sessions.lock() as session_path:
                session_path_box[0] = session_path
                # Reset mutable state inside the session lock so a waiting login cannot clear _session_profile_index mid-save.
                with self._token_lock:
                    self._authorization = ""
                    self._device_authorization = ""
                    self._client_key = ""
                    self._session_refresh_token = None
                    self._token_expires_at = None
                    self._saved_refresh_token = None
                    self._session_method = "pairing"
                    self._session_profile_index = None
                    self._rejected_session_method = None
                self._lifecycle.ready()
                client_id, client_key = self._web_client()
                self._client_key = client_key
                client_key_box[0] = client_key
                self._set_bamsdk_headers(client_id)
                yield

        def inspect_saved(stored: JsonObject) -> SavedSession[tuple[JsonObject, AuthMethod, bool, bool]]:
            parsed = self._parse_stored_session(stored, account=account_label)
            if parsed is None:
                return SavedSession(SavedSessionStatus.INVALID)
            method, refresh_token, stored_profile_index = parsed
            parsed_saved["refresh_token"] = refresh_token
            parsed_saved["profile_index"] = stored_profile_index
            parsed_saved["method"] = method
            return SavedSession(SavedSessionStatus.NEEDS_RENEWAL, identity=refresh_token, method=method)

        def refresh(_stored: JsonObject) -> PairedResult[tuple[JsonObject, AuthMethod, bool, bool]] | None:
            method = parsed_saved["method"]
            assert method in ("pairing", "credentials")
            refreshed = self._refresh_stored_token(
                str(parsed_saved["refresh_token"]),
                client_key_box[0],
                method=method,
                stored_profile_index=parsed_saved["profile_index"],  # type: ignore[arg-type]
            )
            if refreshed is None:
                return None
            _LOG.info("DSNP authentication path: saved_refresh")
            return PairedResult(session=(refreshed, method, True, False), method=method)

        def register_device() -> tuple[JsonObject, str]:
            device, region = self._graphql_response(
                endpoint_url(self.config, "register"),
                "registerDevice",
                REGISTER_DEVICE_QUERY,
                {"input": self._device_input()},
                client_key_box[0],
            )
            self._device_authorization = f"Bearer {self._access_token(device)}"
            return device, region

        def finish_session(payload: JsonObject, method: AuthMethod, *, restored: bool, fresh_cred: bool) -> None:
            with self._token_lock:
                self._use_token(payload)
                self._session_method = method
                self._store_session(
                    payload,
                    method=method,
                    account=account_label if method == "credentials" else None,
                    keep_label=restored,
                    evict_on_failure=fresh_cred,
                    session_path=session_path_box[0],
                )
                self._saved_refresh_token = self._file_refresh_token()

        def install(result: tuple[JsonObject, AuthMethod, bool, bool]) -> bool:
            payload, method, restored, fresh_cred = result
            finish_session(payload, method, restored=restored, fresh_cred=fresh_cred)
            return True

        def try_fallback(reason: FallbackReason) -> FallbackOutcome | None:
            if not credential or reason not in {
                FallbackReason.NO_SAVED_SESSION,
                FallbackReason.SESSION_INVALID,
                FallbackReason.SESSION_REJECTED,
            }:
                return None
            device, _region = register_device()
            if self._rejected_session_method == "pairing":
                self._lifecycle.fallback(
                    "pairing", "credentials", failure=AuthenticationFailure.AUTHENTICATION_REJECTED
                )
            elif self._rejected_session_method == "credentials":
                self._lifecycle.repairing("credentials")
            _LOG.info("DSNP authentication path: credential_fallback")
            profile_index = self._configured_profile_index()
            account, operation = self._credential_login(credential, self._access_token(device))
            self._session_profile_index = profile_index
            profile_id = self._default_profile(account, operation, configured_index=profile_index)
            authenticated = self._graphql(
                endpoint_url(self.config, "graphql"),
                "switchProfile",
                SWITCH_PROFILE_QUERY,
                {"input": {"profileId": profile_id}},
                self._access_token(account),
            )
            finish_session(authenticated, "credentials", restored=False, fresh_cred=True)
            return FallbackOutcome("credentials", failure=None)

        def pair(_prior: JsonObject | None) -> PairedResult[tuple[JsonObject, AuthMethod, bool, bool]]:
            # Only pairing is left, so fail before registering a device nobody can approve.
            ensure_user_present(self._input_bridge)
            device, region = register_device()
            if self._rejected_session_method == "pairing":
                self._lifecycle.repairing("pairing")
            elif self._rejected_session_method == "credentials":
                self._lifecycle.fallback(
                    "credentials", "pairing", failure=AuthenticationFailure.AUTHENTICATION_REJECTED
                )
            _LOG.info("DSNP authentication path: pairing_fallback")
            authenticated = self._device_login(device, region, client_key_box[0])
            return PairedResult(session=(authenticated, "pairing", False, False), method="pairing")

        PairedSessionCoordinator(
            self.sessions,
            self._lifecycle,
            PairedSessionAdapter(
                inspect_saved=inspect_saved,
                install=install,
                refresh=refresh,
                pair=pair,
                read_state=lambda: self.sessions.read(from_disk=True),
                lock_context=lock_and_prepare,
                try_fallback=try_fallback,
                repair_states=frozenset(),
            ),
            input_bridge=lambda: self._input_bridge,
        ).authenticate(emit_ready=False)

    def headers(self, **extra: str) -> dict[str, str]:
        pending_save: tuple[JsonObject, str, str | None] | None = None
        with self._token_lock:
            if not self._authorization:
                raise EnvironmentError("Disney+ authentication is not initialized")
            if (
                self._token_expires_at is not None
                and time.time() >= self._token_expires_at - TOKEN_RENEWAL_MARGIN_SECONDS
            ):
                pending_save = self._renew_token_locked()
            result = {"Authorization": self._authorization, **extra}
        if pending_save is not None:
            self._persist_renewed_session(*pending_save)
        return result

    def _use_token(self, payload: JsonObject) -> None:
        with self._token_lock:
            self._authorization = f"Bearer {self._access_token(payload)}"
            try:
                token = _PAYLOAD.object(self._sdk_data(payload).get("token"), "authentication token")
            except ValueError:
                token = {}  # No token details means no renewal data; the run keeps the token it has.
            expires_in = optional_int(token.get("expiresIn"), allow_str=True)
            self._token_expires_at = time.time() + expires_in if expires_in is not None and expires_in > 0 else None
            self._session_refresh_token = optional_string(token.get("refreshToken"))

    def _renew_token(self) -> None:
        with self._token_lock:
            pending_save = self._renew_token_locked()
        if pending_save is not None:
            self._persist_renewed_session(*pending_save)

    def _renew_token_locked(self) -> tuple[JsonObject, str, str | None] | None:
        if not self._session_refresh_token:
            return None
        classified: BaseException | None = None
        try:
            renewed = self._graphql(
                endpoint_url(self.config, "register"),
                "refreshToken",
                REFRESH_TOKEN_QUERY,
                {"input": {"refreshToken": self._session_refresh_token}},
                self._client_key,
            )
            self._use_token(renewed)
        except requests.JSONDecodeError as error:
            raise ValueError("Disney+ could not renew the access token; retry the run") from error
        except requests.RequestException as error:
            response = getattr(error, "response", None)
            if response is None or response.status_code in (408, 425, 429) or response.status_code >= 500:
                # Worded without "token": the API reads that word as a sign-in failure and stops retrying.
                # Raise outside except so __context__ does not retain the raw request URL.
                classified = classify_error(error, service="Disney+", operation="account renewal")
            else:
                raise ValueError("Disney+ could not renew the access token; retry the run") from error
        except ValueError as error:
            raise ValueError("Disney+ could not renew the access token; retry the run") from error
        if classified is not None:
            raise classified
        return renewed, self._session_method, self._saved_refresh_token

    def _persist_renewed_session(
        self,
        renewed: JsonObject,
        session_method: str,
        expected_saved_refresh: str | None,
    ) -> None:
        # Disney issues a new refresh token on every refresh; keep the file on the newest one.
        # The renewed token already works, so a busy or unwritable file only costs a warning.
        # Acquire sessions.lock() outside _token_lock so lock order matches authenticate().
        try:
            with self.sessions.lock(timeout=RENEWED_SESSION_SAVE_WAIT_SECONDS) as path:
                # Another run may have signed in to a different account on this file since this run
                # last saved it; its label and refresh token must not be overwritten.
                if path is not None and self._file_refresh_token() != expected_saved_refresh:
                    _LOG.warning(
                        "DSNP kept the renewed session in memory: the session file was replaced by another run"
                    )
                    return
                with self._token_lock:
                    if self._saved_refresh_token != expected_saved_refresh:
                        return
                    self._store_session(renewed, method=session_method, keep_label=True, session_path=path)
                    # A failed write leaves the earlier token on disk; track that, not the renewed one.
                    self._saved_refresh_token = self._file_refresh_token()
        except UnsafeSessionFileError:
            raise
        except (OSError, ValueError) as error:
            _LOG.warning("DSNP could not save the renewed session: %s", error)

    def _parse_stored_session(
        self,
        stored: JsonObject,
        *,
        account: str | None = None,
    ) -> tuple[AuthMethod, str, int | None] | None:
        try:
            state = _PAYLOAD.object(stored, "stored session")
            method = _PAYLOAD.string(state.get("method", "pairing"), "stored authentication method")
            if method not in self.AUTH_METHODS:
                raise ValueError("invalid stored authentication method")
            refresh_token = _PAYLOAD.string(state.get("refresh_token"), "stored session")
            stored_account = state.get("account")
            if stored_account is not None and not isinstance(stored_account, str):
                raise ValueError("invalid stored account")
            stored_profile_index = state.get("profile_index")
            if stored_profile_index is not None and (
                not isinstance(stored_profile_index, int)
                or isinstance(stored_profile_index, bool)
                or stored_profile_index < 0
            ):
                raise ValueError("invalid stored profile index")
        except (TypeError, ValueError) as error:
            _LOG.warning("DSNP ignored the stored session file: %s", error)
            return None
        if account is not None and (
            (method == "credentials" and stored_account is None)
            or (stored_account is not None and stored_account.lower() != account.lower())
        ):
            # Credential sessions require a matching account label. Pairing
            # predates labels, but a known mismatch must still be rejected.
            return None
        if account is not None and method == "credentials" and stored_profile_index != self._configured_profile_index():
            return None
        return method, refresh_token, stored_profile_index  # type: ignore[return-value]

    def _refresh_stored_token(
        self,
        refresh_token: str,
        client_key: str,
        *,
        method: AuthMethod,
        stored_profile_index: int | None,
    ) -> JsonObject | None:
        classified: BaseException | None = None
        try:
            refreshed = self._graphql(
                endpoint_url(self.config, "register"),
                "refreshToken",
                REFRESH_TOKEN_QUERY,
                {"input": {"refreshToken": refresh_token}},
                client_key,
            )
            self._session_profile_index = stored_profile_index if method == "credentials" else None
            return refreshed
        except requests.JSONDecodeError as error:
            raise ValueError("Disney+ could not restore the saved account; retry the run") from error
        except requests.RequestException as error:
            # Worded without "session"/"sign in": outages must retry and dead proxies must rotate.
            # Raise outside except so __context__ does not retain the raw request URL.
            classified = classify_error(error, service="Disney+", operation="account renewal")
        except ValueError as error:
            message = str(error).strip().casefold()
            if (
                (isinstance(error, DsnpApiError) and error.code in REJECTED_SESSION_CODES)
                or message == "invalid refresh token"
                or ("encrypted jwt rejected:" in message and "decryption failed:" in message)
            ):
                self._rejected_session_method = method
                return None
            raise ValueError("Disney+ could not restore the saved account; retry the run") from error
        if classified is not None:
            raise classified
        return None

    def _restore_session(self, client_key: str, *, account: str | None = None) -> tuple[JsonObject, str] | None:
        stored = self.sessions.read(from_disk=True)
        if stored is None:
            return None
        parsed = self._parse_stored_session(stored, account=account)
        if parsed is None:
            return None
        method, refresh_token, stored_profile_index = parsed
        self._lifecycle.session_present(method)
        self._lifecycle.renewing(method)
        refreshed = self._refresh_stored_token(
            refresh_token,
            client_key,
            method=method,
            stored_profile_index=stored_profile_index,
        )
        if refreshed is None:
            self._lifecycle.session_rejected(method)
            return None
        return refreshed, method

    def _store_session(
        self,
        payload: JsonObject,
        *,
        method: str,
        account: str | None = None,
        keep_label: bool = False,
        evict_on_failure: bool = False,
        session_path: Path | None = None,
    ) -> None:
        if session_path is None:
            if not self.sessions.is_configured:
                return
            with self.sessions.lock() as locked_path:
                if locked_path is None:
                    return
                self._store_session(
                    payload,
                    method=method,
                    account=account,
                    keep_label=keep_label,
                    evict_on_failure=evict_on_failure,
                    session_path=locked_path,
                )
            return
        try:
            refresh_token = self._refresh_token(payload)
        except ValueError:
            if evict_on_failure:
                # A successful credential login that cannot be persisted must not
                # leave a previous account's session available for later restores.
                self._evict_session(session_path)
            return
        if account is None and keep_label:
            # Only a session that was actually restored keeps the file's account
            # label; a fresh pairing may be for any account and stores unlabelled.
            account = self._stored_account()
        state: JsonObject = {"refresh_token": refresh_token, "method": method}
        if account is not None:
            state["account"] = account
        if method == "credentials" and self._session_profile_index is not None:
            state["profile_index"] = self._session_profile_index
        if not self.sessions.write(state) and evict_on_failure:
            # The failed write left the previous account's session on disk. Drop it unless the
            # write failed after the replace, when the file already holds this login.
            if self._stored_state() != state:
                self._evict_session(session_path)

    def _file_refresh_token(self) -> str | None:
        state = self._stored_state()
        token = state.get("refresh_token") if state is not None else None
        return token if isinstance(token, str) and token else None

    def _stored_state(self) -> JsonObject | None:
        stored = self.sessions.read(from_disk=True)
        if stored is None:
            return None
        try:
            return _PAYLOAD.object(stored, "stored session")
        except (TypeError, ValueError):
            return None

    def _stored_account(self) -> str | None:
        state = self._stored_state()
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
        bamsdk = _PAYLOAD.object(self.config.get("bamsdk"), "BAMSDK configuration")
        self.session.headers.update(
            {
                "x-bamsdk-client-id": client_id,
                "x-bamsdk-platform": _PAYLOAD.string(bamsdk.get("platform"), "BAMSDK platform"),
                "x-bamsdk-version": _PAYLOAD.string(bamsdk.get("version"), "BAMSDK version"),
                "x-application-version": _PAYLOAD.string(bamsdk.get("application_version"), "application version"),
                "x-dss-edge-accept": "vnd.dss.edge+json; version=2",
                "x-dss-feature-filtering": "true",
            }
        )

    def _credential_login(self, credential: Credential, device_access: str) -> tuple[JsonObject, str]:
        check = self._graphql(
            endpoint_url(self.config, "graphql"),
            "Check",
            CHECK_EMAIL_QUERY,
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
                endpoint_url(self.config, "graphql"),
                "login",
                LOGIN_QUERY,
                {"input": {"email": credential.username, "password": credential.password}},
                device_access,
            ),
            "login",
        )

    def _otp_login(self, email: str, device_access: str) -> JsonObject:
        # A request with no user cannot enter the code, so fail before asking Disney+ to email one.
        ensure_user_present(self._input_bridge)
        if self._request_input is None:
            raise RuntimeError("Disney+ OTP login requires an interactive input handler")
        requested = self._graphql(
            endpoint_url(self.config, "graphql"),
            "requestOtp",
            REQUEST_OTP_QUERY,
            {"input": {"email": email, "reason": "Login"}},
            device_access,
        )
        request_data = _PAYLOAD.object(
            _PAYLOAD.object(requested.get("data"), "OTP data").get("requestOtp"), "OTP request"
        )
        if request_data.get("accepted") is not True:
            raise EnvironmentError("Disney+ did not accept the emailed-code request")

        passcode = self._request_input(f"Enter the six-digit Disney+ code emailed to {email}").strip()
        if not re.fullmatch(r"\d{6}", passcode):
            raise ValueError("Disney+ requires a six-digit emailed code")
        verified = self._graphql(
            endpoint_url(self.config, "graphql"),
            "authenticateWithOtp",
            AUTHENTICATE_OTP_QUERY,
            {"input": {"email": email, "passcode": passcode}},
            device_access,
        )
        verified_data = _PAYLOAD.object(
            _PAYLOAD.object(verified.get("data"), "OTP verification data").get("authenticateWithOtp"),
            "OTP verification",
        )
        action_grant = _PAYLOAD.string(verified_data.get("actionGrant"), "OTP action grant")
        return self._graphql(
            endpoint_url(self.config, "graphql"),
            "loginWithActionGrant",
            LOGIN_ACTION_GRANT_QUERY,
            {"input": {"actionGrant": action_grant}},
            device_access,
        )

    @staticmethod
    def _login_operation(payload: JsonObject) -> str:
        data = _PAYLOAD.object(payload.get("data"), "account check data")
        check = _PAYLOAD.object(data.get("check"), "account check")
        operations = _PAYLOAD.list(check.get("operations"), "account operations")
        if not operations:
            raise ValueError("Disney+ returned no account login operation")
        return _PAYLOAD.string(operations[0], "account login operation")

    def _device_login(self, device: JsonObject, region: str, client_key: str) -> JsonObject:
        config: JsonObject = {}
        pairing: DevicePairing | None = None

        def start() -> PairingPrompt[JsonObject]:
            nonlocal config, pairing
            config = self._bamsdk_config()
            requested_at = datetime.now(UTC)
            license_plate, expires = self._request_license_plate(self._access_token(device))
            timeout = min(expires, 600)
            try:
                provider_expires_at = requested_at + timedelta(seconds=expires)
            except OverflowError:
                raise ValueError("Disney+ returned invalid device-code expiry") from None
            pairing = self._pairing_client(config, region, device)
            pairing.start()
            wait_deadline = datetime.now(UTC) + timedelta(seconds=timeout)
            return PairingPrompt(
                message=f"Open {APPROVAL_URL} and enter code {license_plate}",
                check=pairing.poll,
                timeout=timeout,
                interval=1,
                url=APPROVAL_URL,
                code=license_plate,
                expires_at=min(provider_expires_at, wait_deadline),
            )

        paired = run_device_pairing(
            input_bridge=self._input_bridge,
            wait_for_approval=self._wait_for_approval,
            start=start,
            close=lambda: pairing.close() if pairing is not None else None,
            missing_handler_error="Disney+ device pairing requires an approval handler",
        )

        refresh_token = self._exchange_pairing(config, paired, self._refresh_token(device), client_key)
        return self._graphql(
            endpoint_url(self.config, "register"),
            "refreshToken",
            REFRESH_TOKEN_QUERY,
            {"input": {"refreshToken": refresh_token}},
            client_key,
        )

    def _bamsdk_config(self) -> JsonObject:
        response = self.session.get(endpoint_url(self.config, "bamsdk_config"))
        response.raise_for_status()
        return _PAYLOAD.object(response.json(), "BAMSDK client configuration")

    def _request_license_plate(self, device_access: str) -> tuple[str, int]:
        response = self._graphql(
            endpoint_url(self.config, "graphql"),
            "requestLicensePlate",
            REQUEST_LICENSE_PLATE_QUERY,
            {},
            device_access,
        )
        data = _PAYLOAD.object(response.get("data"), "device-code data")
        plate = _PAYLOAD.object(data.get("requestLicensePlate"), "device code")
        code = _PAYLOAD.string(plate.get("licensePlate"), "device code")
        expires = _PAYLOAD.integer(plate.get("expiresInSeconds"), "device-code expiry", allow_str=True)
        if expires <= 0:
            raise ValueError("Disney+ returned an expired device code")
        return code, expires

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
        pairing = _PAYLOAD.object(payload.get("pairing"), "connection pairing")
        sdk = self._sdk_data(device)
        session = _PAYLOAD.object(sdk.get("session"), "device session")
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
            pairing_id=_PAYLOAD.string(pairing.get("id"), "connection pairing ID"),
            verification=_PAYLOAD.string(pairing.get("verification"), "connection pairing verification"),
            algorithm_parameter=_PAYLOAD.string(payload.get("algorithmParameter"), "connection pairing parameters"),
            session_id=_PAYLOAD.string(session.get("sessionId"), "device session ID"),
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
                "subject_token": _PAYLOAD.string(paired.get("refreshToken"), "paired refresh token"),
                "subject_token_type": "urn:ietf:params:oauth:token-type:refresh_token",
                "actor_token": device_refresh,
                "actor_token_type": "urn:ietf:params:oauth:token-type:refresh_token",
                "platform": "browser",
            },
            headers={"Authorization": f"Bearer {client_key}"},
        )
        response.raise_for_status()
        payload = self._api_payload(response, "device token exchange")
        return _PAYLOAD.string(payload.get("refresh_token"), "account refresh token")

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
        extras = _PAYLOAD.object(client.get("extras"), f"{service} extras")
        regions = _PAYLOAD.object(extras.get(mapping), f"{service} region mapping")
        endpoint = _PAYLOAD.string(regions.get(region), f"{service} endpoint name")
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
        endpoints = _PAYLOAD.object(client.get("endpoints"), f"{service} endpoints")
        value = _PAYLOAD.object(endpoints.get(endpoint), f"{service} endpoint")
        url = _PAYLOAD.string(value.get("href"), f"{service} endpoint URL")
        return _PAYLOAD.https_url(
            url,
            f"{service} endpoint",
            scheme=scheme,
            domains=("bamgrid.com",),
            message=f"Disney+ returned invalid {service} endpoint URL",
        )

    @staticmethod
    def _bamsdk_client(config: JsonObject, service: str) -> JsonObject:
        services = _PAYLOAD.object(config.get("services"), "BAMSDK services")
        selected = _PAYLOAD.object(services.get(service), f"{service} service")
        return _PAYLOAD.object(selected.get("client"), f"{service} client")

    def _web_client(self) -> tuple[str, str]:
        response = self.session.get(endpoint_url(self.config, "home"))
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
            "deviceFamily": "android",
            "applicationRuntime": "google",
            "deviceProfile": "tv",
            "deviceLanguage": "en-AU",
            "devicePlatformId": "android-tv",
            "attributes": {
                "brand": "NVIDIA",
                "manufacturer": "NVIDIA",
                "model": "SHIELD Android TV",
                "operatingSystem": "Android",
                "operatingSystemVersion": "11",
                "osDeviceIds": [],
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
        payload = _PAYLOAD.object(response.json(), f"{operation} response")
        errors = payload.get("errors")
        if errors:
            first = _PAYLOAD.object(_PAYLOAD.list(errors, f"{operation} errors")[0], f"{operation} error")
            message = optional_string(first.get("message")) or optional_string(first.get("description"))
            extensions = first.get("extensions")
            code = optional_string(extensions.get("code")) if isinstance(extensions, dict) else None
            raise DsnpApiError(message or f"Disney+ {operation} failed", code)
        return payload

    @staticmethod
    def _access_token(payload: JsonObject) -> str:
        sdk = DsnpAuth._sdk_data(payload)
        token = _PAYLOAD.object(sdk.get("token"), "authentication token")
        return _PAYLOAD.string(token.get("accessToken"), "access token")

    @staticmethod
    def _refresh_token(payload: JsonObject) -> str:
        token = _PAYLOAD.object(DsnpAuth._sdk_data(payload).get("token"), "authentication token")
        return _PAYLOAD.string(token.get("refreshToken"), "refresh token")

    @staticmethod
    def _sdk_data(payload: JsonObject) -> JsonObject:
        extensions = _PAYLOAD.object(payload.get("extensions"), "authentication extensions")
        return _PAYLOAD.object(extensions.get("sdk"), "authentication SDK data")

    def _configured_profile_index(self) -> int | None:
        raw_preferences = self.config.get("preferences")
        if raw_preferences is not None and not isinstance(raw_preferences, Mapping):
            raise ValueError("Disney+ preferences must be an object")
        preferences = raw_preferences if isinstance(raw_preferences, Mapping) else {}
        configured_index = preferences.get("profile")
        if configured_index is None:
            return None
        if not isinstance(configured_index, int) or isinstance(configured_index, bool) or configured_index < 0:
            raise ValueError("Disney+ profile preference must be a non-negative integer")
        return configured_index

    def _default_profile(
        self,
        payload: JsonObject,
        operation: str = "login",
        *,
        configured_index: int | None,
    ) -> str:
        data = _PAYLOAD.object(payload.get("data"), "login data")
        login = _PAYLOAD.object(data.get(operation), "login account")
        account = _PAYLOAD.object(login.get("account"), "account")
        profiles = [_PAYLOAD.object(value, "profile") for value in _PAYLOAD.list(account.get("profiles"), "profiles")]
        if configured_index is not None:
            if configured_index >= len(profiles):
                raise ValueError("Disney+ profile preference is outside the available profile list")
            profile = profiles[configured_index]
            attributes = _PAYLOAD.object(profile.get("attributes"), "profile attributes")
            parental = _PAYLOAD.object(attributes.get("parentalControls"), "profile parental controls")
            if parental.get("isPinProtected") is not False:
                raise EnvironmentError("The selected Disney+ profile is PIN-protected")
            if attributes.get("kidsModeEnabled") is True:
                _LOG.warning("The configured Disney+ profile is a kids profile, so the catalogue is restricted")
            return _PAYLOAD.string(profile.get("id"), "profile ID")

        unlocked: list[tuple[str, JsonObject]] = []
        for profile in profiles:
            attributes = _PAYLOAD.object(profile.get("attributes"), "profile attributes")
            parental = _PAYLOAD.object(attributes.get("parentalControls"), "profile parental controls")
            if parental.get("isPinProtected") is False:
                profile_id = _PAYLOAD.string(profile.get("id"), "profile ID")
                # Return before reading later profiles, as before kids filtering, so one bad entry cannot block login.
                if attributes.get("isDefault") is True and attributes.get("kidsModeEnabled") is not True:
                    return profile_id
                unlocked.append((profile_id, attributes))
        if not unlocked:
            raise EnvironmentError("Disney+ has no unlocked profile available")
        candidates = [
            (profile_id, attributes)
            for profile_id, attributes in unlocked
            if attributes.get("kidsModeEnabled") is not True
        ]
        if not candidates:
            _LOG.warning("Every unlocked Disney+ profile is a kids profile, so the catalogue is restricted")
            candidates = unlocked
        return next(
            (profile_id for profile_id, attributes in candidates if attributes.get("isDefault") is True),
            candidates[0][0],
        )
