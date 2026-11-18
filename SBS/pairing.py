"""SBS On Demand Android TV device pairing."""

from __future__ import annotations

from dataclasses import dataclass
from typing import cast
from urllib.parse import urljoin, urlsplit

import requests


JsonObject = dict[str, object]
CookieState = dict[str, object]
PAIRING_PATH = "device/link"
POLLING_PATH = "device/poll"
REFRESH_COOKIE = "auth.refresh-token"
AUTH_HOST = "auth.sbs.com.au"
AUTH_BASE_URL = f"https://{AUTH_HOST}/"
REFRESH_COOKIE_DOMAINS = frozenset({AUTH_HOST, "sbs.com.au"})
APPROVAL_HOSTS = {"sbs.com.au", "www.sbs.com.au", "myaccount.sbs.com.au"}
PENDING_STATUSES = {401, 403, 404, 409, 428}
# SBS answers 400 for both an unapproved code and a rejected one; only the body's detail tells them apart.
PENDING_DETAIL = "authorization_pending"


def _object(value: object, name: str) -> JsonObject:
    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        raise ValueError(f"SBS returned invalid {name}")
    return cast(JsonObject, value)


def _string(value: object, name: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"SBS returned invalid {name}")
    return value


def _positive_int(value: object, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"SBS returned invalid {name}")
    return value


def _approval_url(value: object) -> str:
    raw_url = _string(value, "approval URL")
    url = raw_url if "://" in raw_url else f"https://{raw_url}"
    parsed = urlsplit(url)
    if parsed.scheme != "https" or parsed.hostname not in APPROVAL_HOSTS or parsed.username or parsed.password:
        raise ValueError("SBS approval URL is invalid")
    return url


def refresh_cookie_states(session: requests.Session) -> list[CookieState]:
    return [
        {
            "domain": cookie.domain,
            "domain_specified": cookie.domain_specified,
            "expires": cookie.expires,
            "name": cookie.name,
            "path": cookie.path,
            "secure": cookie.secure,
            "value": cookie.value,
        }
        for cookie in session.cookies
        if cookie.name == REFRESH_COOKIE and cookie.domain.lstrip(".").lower() in REFRESH_COOKIE_DOMAINS
    ]


@dataclass(frozen=True)
class PairedSession:
    access_token: str
    expires_in: int
    cookies: list[CookieState]


class DevicePairing:
    def __init__(
        self,
        session: requests.Session,
        *,
        api_key: str,
        device_name: str,
    ) -> None:
        self._session = session
        self._headers = {
            "accept-language": "en",
            "Content-Type": "application/json",
            "x-api-key": _string(api_key, "TV API key"),
        }
        self._device_name = _string(device_name, "device name")
        self.code = ""
        self.device_code = ""
        self.approval_url = ""
        self.interval = 0
        self.expires_in = 0

    def start(self) -> None:
        try:
            response = self._session.post(
                urljoin(AUTH_BASE_URL, PAIRING_PATH),
                headers=self._headers,
                json={"deviceName": self._device_name},
                timeout=10,
            )
        except requests.RequestException:
            raise ValueError("SBS pairing request failed") from None
        payload = self._response(response, "pairing response")
        self.device_code = _string(payload.get("deviceCode"), "device code")
        self.code = _string(payload.get("userCode"), "approval code")
        self.interval = _positive_int(payload.get("interval"), "polling interval")
        self.expires_in = _positive_int(payload.get("expiresIn"), "pairing expiry")
        self.approval_url = _approval_url(payload.get("verifyURI"))

    def poll(self) -> PairedSession | None:
        if not self.device_code:
            raise ValueError("SBS pairing has not started")
        try:
            response = self._session.post(
                urljoin(AUTH_BASE_URL, POLLING_PATH),
                headers=self._headers,
                json={"deviceCode": self.device_code, "refreshTokenInBody": False},
                timeout=10,
            )
        except (requests.exceptions.SSLError, requests.exceptions.ProxyError):
            # Retrying cannot fix a TLS or proxy fault; the exception text carries the URL.
            raise ValueError("SBS pairing request failed") from None
        except requests.RequestException:
            return None
        if (
            response.status_code in PENDING_STATUSES
            or response.status_code in {408, 425, 429}
            or response.status_code >= 500
        ):
            return None
        if response.status_code == 400 and self._pending_detail(response):
            return None
        payload = self._response(response, "pairing status")
        cookies = refresh_cookie_states(self._session)
        if len(cookies) != 1:
            raise ValueError("SBS approved pairing without one domain-scoped refresh cookie")
        return PairedSession(
            access_token=_string(payload.get("accessToken"), "access token"),
            expires_in=_positive_int(payload.get("expiresIn"), "access token expiry"),
            cookies=cookies,
        )

    @staticmethod
    def _pending_detail(response: requests.Response) -> bool:
        try:
            body = response.json()
        except ValueError:
            return False
        return isinstance(body, dict) and body.get("detail") == PENDING_DETAIL

    @staticmethod
    def _response(response: requests.Response, name: str) -> JsonObject:
        if response.status_code != 200:
            raise ValueError(f"SBS {name} failed with HTTP {response.status_code}")
        try:
            return _object(response.json(), name)
        except (TypeError, ValueError):
            raise ValueError(f"SBS returned invalid {name}") from None
