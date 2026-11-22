"""7plus Android TV device pairing."""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Protocol, cast
from urllib.parse import urlsplit

import requests


JsonObject = dict[str, object]
PLATFORM_ID = "androidtv"
REGISTRATION_SOURCE = "7plus"
REQUEST_TIMEOUT_SECONDS = 30
SIGN_IN_HOST = "7plus.com.au"
PENDING_ERRORS = {"authorization_pending", "slow_down"}
TRANSIENT_STATUSES = {408, 425, 429}


class Response(Protocol):
    status_code: int

    def json(self) -> object: ...


class Session(Protocol):
    def post(self, url: str, **kwargs: object) -> Response: ...


def _post(session: Session, url: str, operation: str, **kwargs: object) -> Response:
    # Transport errors keep their type, but their text carries the request URL.
    # The API and Unshacklarr sort errors by their words: "temporarily unavailable" is retried, while "auth",
    # "login", "token" and "session" read as a sign-in failure. Outage wording must avoid those.
    try:
        return session.post(url, **kwargs)
    except requests.RequestException as error:
        raise type(error)(f"7plus {operation} is temporarily unavailable ({type(error).__name__})") from None


def _check_status(response: Response, operation: str) -> None:
    # raise_for_status() puts the request URL in its message.
    if response.status_code >= 500:
        raise requests.HTTPError(f"7plus {operation} is temporarily unavailable (HTTP {response.status_code})")
    if response.status_code >= 400:
        raise requests.HTTPError(f"7plus {operation} failed with HTTP {response.status_code}")


class PairingDeniedError(ValueError):
    """7plus rejected a stored or pending device pairing."""


def _object(value: object, name: str) -> JsonObject:
    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        raise ValueError(f"7plus returned invalid {name}")
    return cast(JsonObject, value)


def _string(value: object, name: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"7plus returned invalid {name}")
    return value


def _sign_in_url(value: object, name: str) -> str:
    url = _string(value, name)
    parsed = urlsplit(url)
    host = parsed.hostname or ""
    if (
        # Browsers read a backslash as a slash and drop tabs, so the host shown is not the host opened.
        any(character.isspace() or character == "\\" for character in url)
        or parsed.scheme != "https"
        or parsed.username
        or parsed.password
        or not (host == SIGN_IN_HOST or host.endswith(f".{SIGN_IN_HOST}"))
    ):
        raise ValueError(f"7plus returned invalid {name}")
    return url


def _positive_int(value: object, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"7plus returned invalid {name}")
    return value


def _headers(api_key: str) -> dict[str, str]:
    return {"x-swm-apikey": api_key}


def _token_result(payload: object, device_id: str) -> tuple[str, float, JsonObject]:
    token = _object(payload, "TV token")
    expires_at = time.time() + _positive_int(token.get("expires_in"), "TV token expiry")
    state: JsonObject = {
        "device_id": device_id,
        "refresh_token": _string(token.get("refresh_token"), "TV refresh token"),
    }
    return _string(token.get("access_token"), "TV access token"), expires_at, state


@dataclass(frozen=True)
class DevicePairing:
    device_id: str
    device_code: str
    user_code: str
    verification_uri: str
    expires_in: int
    interval: int

    @classmethod
    def start(cls, session: Session, url: str, api_key: str, device_id: str) -> DevicePairing:
        response = _post(
            session,
            url,
            "TV pairing request",
            headers=_headers(api_key),
            data={
                "platformId": PLATFORM_ID,
                "regSource": REGISTRATION_SOURCE,
                "deviceId": device_id,
                "locationVerificationRequired": "false",
            },
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
        _check_status(response, "TV pairing request")
        payload = _object(response.json(), "TV pairing response")
        return cls(
            device_id=device_id,
            device_code=_string(payload.get("device_code"), "TV device code"),
            user_code=_string(payload.get("user_code"), "TV user code"),
            verification_uri=_sign_in_url(payload.get("verification_uri"), "TV verification URL"),
            expires_in=_positive_int(payload.get("expires_in"), "TV pairing expiry"),
            interval=_positive_int(payload.get("interval"), "TV polling interval"),
        )

    def poll(self, session: Session, url: str, api_key: str) -> tuple[str, float, JsonObject] | None:
        try:
            response = session.post(
                url,
                headers=_headers(api_key),
                data={
                    "platformId": PLATFORM_ID,
                    "regSource": REGISTRATION_SOURCE,
                    "deviceCode": self.device_code,
                    "deviceId": self.device_id,
                },
                timeout=REQUEST_TIMEOUT_SECONDS,
            )
        except (requests.exceptions.SSLError, requests.exceptions.ProxyError):
            raise ValueError("7plus TV pairing poll failed") from None
        except (
            requests.Timeout,
            requests.ConnectionError,
            requests.exceptions.RetryError,
            requests.exceptions.ChunkedEncodingError,
        ):
            return None
        if response.status_code in TRANSIENT_STATUSES or response.status_code >= 500:
            return None
        if response.status_code == 400:
            error = _object(response.json(), "TV pairing status")
            code = error.get("error")
            if isinstance(code, str) and code in PENDING_ERRORS:
                return None
            raise PairingDeniedError("7plus rejected the TV pairing")
        if response.status_code >= 400:
            raise ValueError(f"7plus TV pairing poll failed with HTTP {response.status_code}")
        return _token_result(response.json(), self.device_id)


def refresh_paired_device(
    session: Session,
    url: str,
    api_key: str,
    state: JsonObject,
) -> tuple[str, float, JsonObject]:
    device_id = _string(state.get("device_id"), "paired device id")
    response = _post(
        session,
        url,
        "TV pairing renewal",
        headers=_headers(api_key),
        data={
            "platformId": PLATFORM_ID,
            "regSource": REGISTRATION_SOURCE,
            "refreshToken": _string(state.get("refresh_token"), "paired refresh token"),
            "deviceId": device_id,
        },
        timeout=REQUEST_TIMEOUT_SECONDS,
    )
    if response.status_code in {400, 401}:
        raise PairingDeniedError("7plus rejected the stored TV pairing")
    _check_status(response, "TV pairing renewal")
    return _token_result(response.json(), device_id)
