"""10 Android TV device pairing."""

from __future__ import annotations

import base64
import time
from datetime import datetime, timezone

import requests

from downstream.services._common.payloads import JsonObject, PayloadValidator
from downstream.services._common.provider_http import poll_request, request


APPROVAL_URL = "https://10.com.au/activate"
POLL_INTERVAL = 5
REQUEST_TIMEOUT = 10
_PAYLOAD = PayloadValidator("TEN")
_object = _PAYLOAD.object
_string = _PAYLOAD.string


def auth_header() -> str:
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
    return base64.b64encode(timestamp.encode()).decode("ascii")


def _provider_url(value: str, name: str) -> str:
    return _PAYLOAD.https_url(
        value,
        name,
        hosts=("10.com.au",),
        allow_query=False,
        allow_fragment=False,
        message=f"TEN {name} URL is invalid",
    )


def _positive_int(value: object, name: str) -> int:
    return _PAYLOAD.positive_int(value, name, allow_whole_float=True)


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
        self.expires_at: datetime | None = None
        self.expires_in = 0
        self.interval = POLL_INTERVAL
        self.approval_url = APPROVAL_URL

    def start(self) -> None:
        response = request(
            self._session,
            "POST",
            self._generate_url,
            service="TEN",
            operation="pairing request",
            raise_on_outage=True,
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
        payload = self._response(response, "pairing response")
        self.code = _string(payload.get("code"), "approval code")
        self.expiry = _positive_int(payload.get("expiry"), "pairing expiry")
        self.expires_in = self.expiry - int(time.time())
        if self.expires_in < 1:
            raise ValueError("TEN returned an expired pairing code")
        try:
            self.expires_at = datetime.fromtimestamp(self.expiry, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            raise ValueError("TEN returned invalid pairing expiry") from None

    def poll(self) -> JsonObject | None:
        if not self.code or not self.expiry:
            raise ValueError("TEN pairing has not started")
        response = poll_request(
            self._session,
            "POST",
            self._status_url,
            service="TEN",
            operation="pairing request",
            headers={"X-Network-Ten-Auth": auth_header()},
            json={
                "code": self.code,
                "deviceIdentifier": self._device_identifier,
                "expiry": self.expiry,
            },
            timeout=REQUEST_TIMEOUT,
        )
        if response is None:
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
