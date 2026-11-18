"""10 Android TV device pairing."""

from __future__ import annotations

import base64
import time
from datetime import datetime, timezone
from typing import cast
from urllib.parse import urlsplit

import requests


JsonObject = dict[str, object]
APPROVAL_URL = "https://10.com.au/activate"
POLL_INTERVAL = 5
REQUEST_TIMEOUT = 10


def auth_header() -> str:
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
    return base64.b64encode(timestamp.encode()).decode("ascii")


def _provider_url(value: str, name: str) -> str:
    parsed = urlsplit(value)
    if (
        parsed.scheme != "https"
        or parsed.hostname != "10.com.au"
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError(f"TEN {name} URL is invalid")
    return value


def _object(value: object, name: str) -> JsonObject:
    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        raise ValueError(f"TEN returned invalid {name}")
    return cast(JsonObject, value)


def _string(value: object, name: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"TEN returned invalid {name}")
    return value


def _positive_int(value: object, name: str) -> int:
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"TEN returned invalid {name}")
    return value


class DevicePairing:
    def __init__(
        self,
        session: requests.Session,
        *,
        generate_url: str,
        status_url: str,
        device_identifier: str,
        app_version: str,
    ) -> None:
        self._session = session
        self._generate_url = _provider_url(generate_url, "pairing")
        self._status_url = _provider_url(status_url, "pairing status")
        self._device_identifier = _string(device_identifier, "device identifier")
        self._app_version = _string(app_version, "app version")
        self.code = ""
        self.expiry = 0
        self.expires_in = 0
        self.interval = POLL_INTERVAL
        self.approval_url = APPROVAL_URL

    def start(self) -> None:
        try:
            response = self._session.post(
                self._generate_url,
                headers={"X-Network-Ten-Auth": auth_header()},
                json={
                    "deviceIdentifier": self._device_identifier,
                    "machine": "tv",
                    "system": "Android",
                    "systemVersion": "12",
                    "platform": "android",
                    "appVersion": self._app_version,
                    "ipAddress": "string",
                },
                timeout=REQUEST_TIMEOUT,
            )
        except requests.RequestException:
            raise ValueError("TEN pairing request failed") from None
        payload = self._response(response, "pairing response")
        self.code = _string(payload.get("code"), "approval code")
        self.expiry = _positive_int(payload.get("expiry"), "pairing expiry")
        self.expires_in = self.expiry - int(time.time())
        if self.expires_in < 1:
            raise ValueError("TEN returned an expired pairing code")

    def poll(self) -> JsonObject | None:
        if not self.code or not self.expiry:
            raise ValueError("TEN pairing has not started")
        try:
            response = self._session.post(
                self._status_url,
                headers={"X-Network-Ten-Auth": auth_header()},
                json={
                    "code": self.code,
                    "deviceIdentifier": self._device_identifier,
                    "expiry": self.expiry,
                },
                timeout=REQUEST_TIMEOUT,
            )
        except (requests.exceptions.SSLError, requests.exceptions.ProxyError) as error:
            # Polling again cannot fix a TLS or proxy fault, and the exception text carries the URL.
            raise ValueError(f"TEN pairing request failed ({type(error).__name__})") from None
        except requests.RequestException:
            return None
        if response.status_code in {408, 425, 429} or response.status_code >= 500:
            return None
        payload = self._response(response, "pairing status")
        if payload.get("success") is False:
            return None
        try:
            tokens = _object(payload.get("jwt"), "renewable session")
            _string(tokens.get("accessToken"), "access token")
            _string(tokens.get("refreshToken"), "refresh token")
            tokens["expiresIn"] = _positive_int(tokens.get("expiresIn"), "access token expiry")
        except ValueError:
            raise ValueError("TEN returned invalid renewable session") from None
        return tokens

    @staticmethod
    def _response(response: requests.Response, name: str) -> JsonObject:
        if response.status_code != 200:
            raise ValueError(f"TEN {name} failed with HTTP {response.status_code}")
        try:
            return _object(response.json(), name)
        except (TypeError, ValueError):
            raise ValueError(f"TEN returned invalid {name}") from None
