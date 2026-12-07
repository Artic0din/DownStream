"""Amazon Prime Video Android TV device pairing."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import requests

from downstream.services._common.payloads import JsonObject, PayloadValidator
from downstream.services._common.provider_http import poll_request, request


API_BASE = "https://api.amazon.com"
APPROVAL_URL = "https://www.amazon.com/code"
_PAYLOAD = PayloadValidator("Amazon")
_object = _PAYLOAD.object
_string = _PAYLOAD.string


def positive_int(value: object, label: str) -> int:
    return _PAYLOAD.positive_int(value, label, allow_str=True)


class DevicePairing:
    def __init__(self, session: requests.Session, *, device: JsonObject) -> None:
        self._session = session
        self._device = _object(device, "pairing device")
        self.code = ""
        self.private_code = ""
        self.approval_url = APPROVAL_URL
        self.interval = 0
        self.expires_at: datetime | None = None
        self.expires_in = 0

    def start(self) -> None:
        requested_at = datetime.now(UTC)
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
        try:
            self.expires_at = requested_at + timedelta(seconds=self.expires_in)
        except OverflowError:
            raise ValueError("Amazon returned invalid pairing expiry") from None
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
