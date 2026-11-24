"""Amazon Prime Video Android TV device pairing."""

from __future__ import annotations

from typing import cast

import requests

from provider_http import poll_request, request


JsonObject = dict[str, object]
API_BASE = "https://api.amazon.com"
APPROVAL_URL = "https://www.amazon.com/code"


def _object(value: object, label: str) -> JsonObject:
    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        raise ValueError(f"Amazon returned invalid {label}")
    return cast(JsonObject, value)


def _string(value: object, label: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"Amazon returned invalid {label}")
    return value


def positive_int(value: object, label: str) -> int:
    if isinstance(value, str) and value.isdecimal():
        value = int(value)
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"Amazon returned invalid {label}")
    return value


class DevicePairing:
    def __init__(self, session: requests.Session, *, device: JsonObject) -> None:
        self._session = session
        self._device = _object(device, "pairing device")
        self.code = ""
        self.private_code = ""
        self.approval_url = APPROVAL_URL
        self.interval = 0
        self.expires_in = 0

    def start(self) -> None:
        user_agent = _string(self._device.get("user_agent"), "pairing user agent")
        response = request(
            self._session,
            "POST",
            f"{API_BASE}/auth/create/codepair",
            service="Amazon",
            operation="pairing request",
            raise_on_outage=True,
            headers={"Accept-Language": "en-US", "User-Agent": user_agent},
            json={
                "code_data": self._device,
                "code_properties": {"code_duration": "600", "code_length": "5"},
            },
            timeout=30,
        )
        if response.status_code != 200:
            raise ValueError(f"Amazon pairing request failed with HTTP {response.status_code}")
        try:
            payload = _object(response.json(), "pairing response")
        except (ValueError, TypeError):
            raise ValueError("Amazon returned invalid pairing response") from None
        self.code = _string(payload.get("public_code"), "pairing code")
        self.private_code = _string(payload.get("private_code"), "private pairing code")
        self.expires_in = positive_int(payload.get("expires_in"), "pairing expiry")
        self.interval = positive_int(payload.get("polling_interval_in_seconds"), "polling interval")

    def poll(self) -> JsonObject | None:
        user_agent = _string(self._device.get("user_agent"), "pairing user agent")
        response = poll_request(
            self._session,
            "POST",
            f"{API_BASE}/auth/register",
            service="Amazon",
            operation="pairing status",
            headers={
                "Accept-Language": "en-US",
                "Content-Type": "application/json",
                "User-Agent": user_agent,
            },
            json={
                "auth_data": {
                    "code_pair": {"public_code": self.code, "private_code": self.private_code},
                    "use_global_authentication": "true",
                },
                "registration_data": self._device,
                "requested_token_type": ["bearer", "website_cookies"],
                "requested_extensions": ["device_info", "customer_info"],
                "cookies": {"domain": ".amazon.com", "website_cookies": []},
            },
            timeout=30,
        )
        if response is None:
            return None
        try:
            payload = _object(response.json(), "pairing status")
            result = _object(payload.get("response"), "pairing status")
        except (ValueError, TypeError):
            raise ValueError("Amazon returned invalid pairing status") from None
        success = result.get("success")
        if success is not None:
            return _object(success, "paired session")
        error = _object(result.get("error"), "pairing error")
        code = _string(error.get("code"), "pairing error code")
        if code == "Unauthorized":
            return None
        raise ValueError(f"Amazon pairing failed: {code}")
