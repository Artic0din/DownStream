"""9Now TV device pairing."""

from __future__ import annotations

import logging
import re
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import cast
from urllib.parse import urljoin, urlsplit

import requests


JsonObject = dict[str, object]
DENIED_STATUSES = {400, 401, 403, 422}
TRANSIENT_POLL_STATUSES = {408, 425, 429}
PRIVATE_QUERY_FIELDS = ("auth_code", "device_code", "refresh_token")


class _PrivateQueryFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        for field in PRIVATE_QUERY_FIELDS:
            message = re.sub(rf"({field}=)[^&\s]+", r"\1[redacted]", message)
        record.msg = message
        record.args = ()
        return True


@contextmanager
def _redact_private_query_logs() -> Generator[None, None, None]:
    logger = logging.getLogger("urllib3.connectionpool")
    query_filter = _PrivateQueryFilter()
    logger.addFilter(query_filter)
    try:
        yield
    finally:
        logger.removeFilter(query_filter)


class RefreshDeniedError(ValueError):
    """The saved 9Now device session was revoked or rejected."""


@dataclass(frozen=True)
class PairedSession:
    access_token: str
    refresh_token: str
    expires_in: int


def _object(value: object, name: str) -> JsonObject:
    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        raise ValueError(f"9Now returned invalid {name}")
    return cast(JsonObject, value)


def _string(value: object, name: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"9Now returned invalid {name}")
    return value


def _positive_int(value: object, name: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise ValueError(f"9Now returned invalid {name}")
    return value


def _service_url(value: str, host: str, path: str, name: str) -> str:
    parsed = urlsplit(value)
    if parsed.scheme != "https" or parsed.hostname != host or parsed.username or parsed.password or parsed.path != path:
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
        self.expires_in = 0
        self.interval = 0

    def start(self) -> None:
        try:
            with _redact_private_query_logs():
                response = self._session.post(
                    urljoin(f"{self._login_url}/", "api/device/code"),
                    params={"client_id": self._client_id},
                    timeout=10,
                )
        except requests.RequestException:
            raise ValueError("9Now pairing request failed") from None
        payload = self._response(response, "pairing response")
        self.code = _string(payload.get("auth_code"), "approval code")
        self.device_code = _string(payload.get("device_code"), "device code")
        self.expires_in = _positive_int(payload.get("expires_in"), "pairing expiry")
        self.interval = _positive_int(payload.get("interval"), "polling interval")

    def poll(self) -> PairedSession | None:
        if not self.code or not self.device_code:
            raise ValueError("9Now pairing has not started")
        try:
            with _redact_private_query_logs():
                response = self._session.get(
                    urljoin(f"{self._login_url}/", "api/device/token"),
                    params={
                        "auth_code": self.code,
                        "device_code": self.device_code,
                        "client_id": self._client_id,
                        "response_types": "id_token",
                    },
                    timeout=10,
                )
        except (requests.exceptions.SSLError, requests.exceptions.ProxyError):
            # Not transient: polling again cannot help, and the message carries no URL.
            raise ValueError("9Now pairing status request failed") from None
        except requests.RequestException:
            return None
        if response.status_code in TRANSIENT_POLL_STATUSES or response.status_code >= 500:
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
        try:
            with _redact_private_query_logs():
                response = self._session.post(
                    urljoin(f"{self._login_url}/", "api/device/refresh-token"),
                    params={
                        "refresh_token": saved_refresh_token,
                        "client_id": self._client_id,
                        "response_types": "id_token",
                    },
                    timeout=10,
                )
        except requests.RequestException:
            raise ValueError("9Now refresh request failed") from None
        if response.status_code in DENIED_STATUSES:
            raise RefreshDeniedError("9Now saved pairing was rejected")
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
