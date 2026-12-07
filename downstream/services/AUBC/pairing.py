"""ABC iview TV device pairing."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from urllib.parse import urljoin

import requests

from downstream.services._common.payloads import JsonObject, PayloadValidator, parse_secure_url
from downstream.services._common.provider_http import ProviderUnavailableError, request


PROFILE_HOST = "mylogin-api.abc.net.au"
APPROVAL_HOSTS = {"abc.net.au", "www.abc.net.au", "account.abc.net.au"}
_PAYLOAD = PayloadValidator("ABC iview")
_object = _PAYLOAD.object
_string = _PAYLOAD.string


def _profile_url(value: str) -> str:
    parsed = parse_secure_url(value, hosts=(PROFILE_HOST,))
    if parsed is None or not parsed.path.endswith("/"):
        raise ValueError("ABC iview profile URL is invalid")
    return value


def _approval_url(value: object) -> str:
    raw_url = _string(value, "approval URL")
    url = raw_url if "://" in raw_url else f"https://{raw_url}"
    return _PAYLOAD.https_url(url, "approval", hosts=APPROVAL_HOSTS, message="ABC iview approval URL is invalid")


class LinkStatusUnavailableError(ProviderUnavailableError):
    """The link status could not be read, so linked or not is unknown."""


@dataclass(frozen=True)
class LinkedAccount:
    uid: str


# ABC disables OIDC linking on its production Android TV app, so pairing must use ctv/link and ctv/status.
class DevicePairing:
    """Create and poll ABC's active legacy TV-link flow."""

    def __init__(
        self,
        session: requests.Session,
        *,
        profile_url: str,
        api_key: str,
        device_id: str,
    ) -> None:
        self._session = session
        self._profile_url = _profile_url(profile_url)
        self._headers = {"x-api-key": _string(api_key, "profile API key")}
        self._device_id = _string(device_id, "device ID")
        self.code = ""
        self.approval_url = ""
        self.expires_at: datetime | None = None
        self.expires_in = 0

    def start(self) -> None:
        response = request(
            self._session,
            "POST",
            urljoin(self._profile_url, "ctv/link"),
            service="ABC iview",
            operation="pairing request",
            raise_on_outage=True,
            headers=self._headers,
            json={"productId": "iview", "deviceId": self._device_id, "deviceName": "DownStream"},
            timeout=10,
        )
        payload = self._response(response, "pairing response")
        self.code = _string(payload.get("code"), "approval code")
        self.approval_url = _approval_url(payload.get("url"))
        issued_at = self._timestamp(payload.get("time"), "pairing time")
        expires_at = self._timestamp(payload.get("expiryAt"), "pairing expiry")
        self.expires_at = expires_at
        self.expires_in = max(1, int((expires_at - issued_at).total_seconds()))

    def poll(self) -> LinkedAccount | None:
        """Return the linked account, or None while unlinked or the status is unavailable."""
        try:
            return self.check()
        except LinkStatusUnavailableError:
            return None

    def check(self) -> LinkedAccount | None:
        """Return the linked account, None when the provider says unlinked, or raise when it cannot say."""
        try:
            response = request(
                self._session,
                "GET",
                urljoin(self._profile_url, "ctv/status"),
                service="ABC iview",
                operation="link status",
                raise_on_outage=True,
                headers=self._headers,
                params={"productId": "iview", "deviceId": self._device_id},
                timeout=10,
            )
        except ProviderUnavailableError as error:
            raise LinkStatusUnavailableError(str(error)) from None
        if response.status_code in {408, 425, 429}:
            raise LinkStatusUnavailableError(
                f"ABC iview link status is temporarily unavailable (HTTP {response.status_code})"
            )
        try:
            payload = _object(response.json(), "link status")
        except ValueError:
            raise ValueError("ABC iview returned invalid link status") from None
        if response.status_code == 404 and payload.get("statusCode") == 404:
            return None
        if response.status_code != 200:
            raise ValueError(f"ABC iview link status failed with HTTP {response.status_code}")
        return LinkedAccount(uid=_string(payload.get("UID"), "linked account ID"))

    @staticmethod
    def _timestamp(value: object, name: str) -> datetime:
        raw_value = _string(value, name)
        try:
            timestamp = datetime.fromisoformat(raw_value)
            if timestamp.utcoffset() is None:
                raise ValueError
            return timestamp.astimezone(UTC)
        except (OverflowError, ValueError):
            raise ValueError(f"ABC iview returned invalid {name}") from None

    @staticmethod
    def _response(response: requests.Response, name: str) -> JsonObject:
        try:
            payload = _object(response.json(), name)
        except ValueError:
            raise ValueError(f"ABC iview returned invalid {name}") from None
        if response.status_code != 200:
            raise ValueError(f"ABC iview {name} failed with HTTP {response.status_code}")
        return payload
