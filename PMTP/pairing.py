"""Paramount+ Android TV device pairing."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import cast
from urllib.parse import urljoin, urlsplit

import requests


JsonObject = dict[str, object]
CookieState = dict[str, object]
PAIRING_PATH = "/apps-api/v3.0/androidtv/ott/auth/code.json"
STATUS_PATH = "/apps-api/v3.0/androidtv/ott/devices/auth/status.json"


def _object(value: object, name: str) -> JsonObject:
    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        raise ValueError(f"Paramount+ returned invalid {name}")
    return cast(JsonObject, value)


def _string(value: object, name: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"Paramount+ returned invalid {name}")
    return value


def _milliseconds(value: object, name: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 1000:
        raise ValueError(f"Paramount+ returned invalid {name}")
    return max(1, value // 1000)


def _service_url(value: str, name: str) -> str:
    parsed = urlsplit(value)
    if (
        parsed.scheme != "https"
        or parsed.hostname not in {"www.paramountplus.com", "www.intl.paramountplus.com"}
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError(f"Paramount+ {name} is invalid")
    return value.rstrip("/")


def is_paramount_domain(domain: str) -> bool:
    normalized = domain.lstrip(".").lower()
    return normalized == "paramountplus.com" or normalized.endswith(".paramountplus.com")


class TransientPairingError(ValueError):
    pass


@dataclass(frozen=True)
class PairedSession:
    cookies: list[CookieState]


class DevicePairing:
    def __init__(
        self,
        session: requests.Session,
        *,
        base_url: str,
        approval_url: str,
        device_name: str,
        at_token: Callable[[], str],
        device_id: str,
    ) -> None:
        self._session = session
        self._base_url = _service_url(base_url, "API URL")
        self.approval_url = _service_url(approval_url, "approval URL")
        self._device_name = _string(device_name, "device name")
        self._at_token = at_token
        self._device_id = _string(device_id, "device ID")
        self.code = ""
        self._device_token = ""
        self.interval = 0
        self.expires_in = 0

    def start(self) -> None:
        payload = self._get(
            PAIRING_PATH,
            {
                "deviceId": self._device_id,
                "partner": "androidtv",
                "deviceName": self._device_name,
                "at": self._at_token(),
            },
            "pairing response",
        )
        if payload.get("success") is not True:
            raise ValueError("Paramount+ pairing request was rejected")
        self.code = _string(payload.get("activationCode"), "approval code")
        self._device_token = _string(payload.get("deviceToken"), "device token")
        self.interval = _milliseconds(payload.get("retryInterval"), "polling interval")
        self.expires_in = _milliseconds(payload.get("retryDuration"), "pairing expiry")

    def poll(self) -> PairedSession | None:
        if not self.code or not self._device_token:
            raise ValueError("Paramount+ pairing has not started")
        try:
            payload = self._get(
                STATUS_PATH,
                {
                    "deviceId": self._device_id,
                    "partner": "androidtv",
                    "deviceToken": self._device_token,
                    "activationCode": self.code,
                    "at": self._at_token(),
                },
                "pairing status",
            )
        except TransientPairingError:
            return None
        if payload.get("success") is not True:
            return None
        cookies = [
            {
                "name": cookie.name,
                "value": cookie.value,
                "domain": cookie.domain,
                "path": cookie.path,
                "expires": cookie.expires,
                "secure": cookie.secure,
                "domain_specified": cookie.domain_specified,
            }
            for cookie in self._session.cookies
            if is_paramount_domain(cookie.domain)
        ]
        if not any(cookie["name"] == "CBS_COM" for cookie in cookies):
            raise ValueError("Paramount+ approved pairing without a session cookie")
        return PairedSession(cookies)

    def _get(self, path: str, params: dict[str, str], name: str) -> JsonObject:
        permanent_failure = False
        try:
            response = self._session.get(
                urljoin(f"{self._base_url}/", path.lstrip("/")),
                params=params,
                headers={"Cache-Control": "max-age=0"},
                timeout=10,
            )
        except (
            requests.exceptions.SSLError,
            requests.exceptions.ProxyError,
            requests.exceptions.InvalidURL,
            requests.exceptions.InvalidSchema,
            requests.exceptions.MissingSchema,
            requests.exceptions.URLRequired,
            requests.exceptions.TooManyRedirects,
        ):
            permanent_failure = True
        except requests.RequestException:
            raise TransientPairingError(f"Paramount+ {name} request failed") from None
        if permanent_failure:
            raise ValueError(f"Paramount+ {name} request failed permanently")
        if response.status_code in {408, 425, 429} or response.status_code >= 500:
            raise TransientPairingError(f"Paramount+ {name} failed with HTTP {response.status_code}")
        if response.status_code != 200:
            raise ValueError(f"Paramount+ {name} failed with HTTP {response.status_code}")
        try:
            return _object(response.json(), name)
        except (TypeError, ValueError):
            raise ValueError(f"Paramount+ returned invalid {name}") from None
