"""9Now TV device pairing."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from urllib.parse import urljoin

import requests

from downstream.services._common.payloads import JsonObject, PayloadValidator, parse_secure_url
from downstream.services._common.provider_http import poll_request, raise_if_outage, request


DENIED_STATUSES = {400, 401, 403, 422}
_PAYLOAD = PayloadValidator("9Now")
_object = _PAYLOAD.object
_string = _PAYLOAD.string
_positive_int = _PAYLOAD.positive_int


class RefreshDeniedError(ValueError):
    """The saved 9Now device session was revoked or rejected."""


@dataclass(frozen=True)
class PairedSession:
    access_token: str
    refresh_token: str
    expires_in: int


def _service_url(value: str, host: str, path: str, name: str) -> str:
    parsed = parse_secure_url(value, hosts=(host,))
    if parsed is None or parsed.path != path:
        raise ValueError(f"9Now {name} is invalid")
    return value


class DevicePairing:
    def __init__(
        self,
        session: requests.Session,
        *,
        login_url: str,
        client_id: str,
        approval_url: str,
    ) -> None:
        self._session = session
        self._login_url = _service_url(login_url, "login.nine.com.au", "", "login URL")
        self._client_id = _string(client_id, "client ID")
        self.approval_url = _service_url(
            approval_url,
            "www.9now.com.au",
            "/activate",
            "approval URL",
        )
        self.code = ""
        self.device_code = ""
        self.expires_at: datetime | None = None
        self.expires_in = 0
        self.interval = 0

    def start(self) -> None:
        requested_at = datetime.now(UTC)
        response = request(
            self._session,
            "POST",
            urljoin(f"{self._login_url}/", "api/device/code"),
            service="9Now",
            operation="pairing request",
            raise_on_outage=True,
            params={"client_id": self._client_id},
            timeout=10,
        )
        payload = self._response(response, "pairing response")
        self.code = _string(payload.get("auth_code"), "approval code")
        self.device_code = _string(payload.get("device_code"), "device code")
        self.expires_in = _positive_int(payload.get("expires_in"), "pairing expiry")
        try:
            self.expires_at = requested_at + timedelta(seconds=self.expires_in)
        except OverflowError:
            raise ValueError("9Now returned invalid pairing expiry") from None
        self.interval = _positive_int(payload.get("interval"), "polling interval")

    def poll(self) -> PairedSession | None:
        if not self.code or not self.device_code:
            raise ValueError("9Now pairing has not started")
        response = poll_request(
            self._session,
            "GET",
            urljoin(f"{self._login_url}/", "api/device/token"),
            service="9Now",
            operation="pairing status",
            params={
                "auth_code": self.code,
                "device_code": self.device_code,
                "client_id": self._client_id,
                "response_types": "id_token",
            },
            timeout=10,
        )
        if response is None:
            return None
        if response.status_code in DENIED_STATUSES:
            raise ValueError("9Now pairing was denied or expired")
        if response.status_code != 200:
            raise ValueError(f"9Now pairing status failed with HTTP {response.status_code}")
        payload = self._json(response, "pairing status")
        if payload.get("error") == "Authorization pending":
            return None
        return self._paired_session(payload)

    def refresh(self, refresh_token: str) -> PairedSession:
        saved_refresh_token = _string(refresh_token, "saved refresh token")
        response = request(
            self._session,
            "POST",
            urljoin(f"{self._login_url}/", "api/device/refresh-token"),
            service="9Now",
            operation="pairing renewal",
            params={
                "refresh_token": saved_refresh_token,
                "client_id": self._client_id,
                "response_types": "id_token",
            },
            timeout=10,
        )
        if response.status_code in DENIED_STATUSES:
            raise RefreshDeniedError("9Now saved pairing was rejected")
        raise_if_outage(response, service="9Now", operation="pairing renewal")
        if response.status_code != 200:
            raise ValueError(f"9Now session refresh failed with HTTP {response.status_code}")
        payload = self._json(response, "refresh response")
        return self._paired_session(payload, saved_refresh_token)

    @staticmethod
    def _paired_session(payload: JsonObject, fallback_refresh_token: str | None = None) -> PairedSession:
        refresh_token = payload.get("refresh_token") or fallback_refresh_token
        return PairedSession(
            access_token=_string(payload.get("access_token"), "access token"),
            refresh_token=_string(refresh_token, "refresh token"),
            expires_in=_positive_int(payload.get("expires_in"), "token expiry"),
        )

    @staticmethod
    def _json(response: requests.Response, name: str) -> JsonObject:
        try:
            return _object(response.json(), name)
        except (TypeError, ValueError):
            raise ValueError(f"9Now returned invalid {name}") from None

    @classmethod
    def _response(cls, response: requests.Response, name: str) -> JsonObject:
        if response.status_code != 200:
            raise ValueError(f"9Now {name} failed with HTTP {response.status_code}")
        return cls._json(response, name)
