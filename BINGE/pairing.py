"""Binge second-screen device pairing."""

from __future__ import annotations

from urllib.parse import urlsplit

import requests

from provider_http import poll_request, request


JsonObject = dict[str, object]

PAIRING_HOST = "second-screen.ar.indazn.com"
APPROVAL_HOST = "binge.com.au"
PAIRING_TIMEOUT_SECONDS = 600
PAIRING_INTERVAL_SECONDS = 5


def _object(value: object, name: str) -> JsonObject:
    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        raise ValueError(f"Binge returned invalid {name}")
    return value


def _string(value: object, name: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"Binge returned invalid {name}")
    return value


def _trusted_url(value: object, host: str, name: str) -> str:
    url = _string(value, name)
    parsed = urlsplit(url.replace("{}", "pairing-id"))
    if parsed.scheme != "https" or parsed.hostname != host or parsed.username or parsed.password:
        raise ValueError(f"Binge returned invalid {name}")
    return url


class DevicePairing:
    """Create and poll Binge's current second-screen pairing flow."""

    def __init__(
        self,
        session: requests.Session,
        *,
        start_url: str,
        status_url: str,
        approval_url: str,
        device_id: str,
    ) -> None:
        self._session = session
        self._start_url = _trusted_url(start_url, PAIRING_HOST, "pairing endpoint")
        self._status_url = _trusted_url(status_url, PAIRING_HOST, "pairing status endpoint")
        self._approval_url = _trusted_url(approval_url, APPROVAL_HOST, "approval URL")
        if "{}" not in self._approval_url:
            raise ValueError("Binge returned invalid approval URL")
        self._device_id = _string(device_id, "pairing device")
        self._session_id = ""
        self.code = ""
        self.approval_url = ""
        self.expires_in = PAIRING_TIMEOUT_SECONDS
        self.interval = PAIRING_INTERVAL_SECONDS

    def start(self) -> None:
        response = request(
            self._session,
            "POST",
            self._start_url,
            service="Binge",
            operation="device pairing",
            raise_on_outage=True,
            json={
                "brand": "binge",
                "signIn": True,
                "country": "AU",
                "language": "en",
                "deviceId": self._device_id,
                "oemTrackingDetails": {
                    "platform": "androidtv",
                    "manufacturer": "NVIDIA",
                    "partnerID": "NVIDIA",
                    "isSignUpDisabled": True,
                    "productGroup": "BINGE",
                    "content": "BINGE",
                    "isFreemium": False,
                    "sourceRef": "landing-page",
                    "store": "GOOGLE_TV",
                },
            },
            timeout=10,
        )
        if response.status_code not in (200, 201):
            raise ValueError("Binge device pairing could not start")
        try:
            payload = _object(response.json(), "device-pairing response")
        except ValueError:
            raise ValueError("Binge returned invalid device-pairing response") from None
        self._session_id = _string(payload.get("secondScreenId"), "pairing session")
        self.code = self._session_id
        self.approval_url = self._approval_url.format(self._session_id)

    def poll(self) -> str | None:
        if not self._session_id:
            raise ValueError("Binge device pairing has not started")
        response = poll_request(
            self._session,
            "GET",
            f"{self._status_url}{self._session_id}",
            service="Binge",
            operation="device pairing polling",
            timeout=10,
        )
        if response is None or response.status_code in (202, 204, 404):
            return None
        if response.status_code != 200:
            raise ValueError("Binge device pairing was denied or expired")
        try:
            payload = _object(response.json(), "device-pairing result")
        except ValueError:
            raise ValueError("Binge returned invalid device-pairing result") from None
        paired_token = payload.get("token") or payload.get("Token")
        nested_token = payload.get("AuthToken")
        if paired_token is None and isinstance(nested_token, dict):
            paired_token = nested_token.get("Token")
        return _string(paired_token, "paired playback token")
