"""Binge TV device-code authentication."""

from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import urlsplit

import requests


JsonObject = dict[str, object]

AUTH_HOST = "auth.streamotion.com.au"
DEVICE_GRANT_TYPE = "urn:ietf:params:oauth:grant-type:device_code"
REFRESH_GRANT_TYPE = "refresh_token"


@dataclass(frozen=True)
class OAuthTokens:
    access_token: str
    refresh_token: str


class OAuthRenewalDeniedError(ValueError):
    """The saved Auth0 refresh credential is no longer accepted."""


def _object(value: object, name: str) -> JsonObject:
    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        raise ValueError(f"Binge returned invalid {name}")
    return value


def _string(value: object, name: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"Binge returned invalid {name}")
    return value


def _positive_integer(value: object, name: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise ValueError(f"Binge returned invalid {name}")
    return value


def _auth_url(value: object, name: str) -> str:
    url = _string(value, name)
    parsed = urlsplit(url)
    if parsed.scheme != "https" or parsed.hostname != AUTH_HOST or parsed.username or parsed.password:
        raise ValueError(f"Binge returned invalid {name}")
    return url


class DevicePairing:
    """Create and poll Binge's Auth0 device-code flow."""

    def __init__(
        self,
        session: requests.Session,
        *,
        device_code_url: str,
        token_url: str,
        client_id: str,
        audience: str,
        scope: str,
    ) -> None:
        self._session = session
        self._device_code_url = _auth_url(device_code_url, "device-code endpoint")
        self._token_url = _auth_url(token_url, "token endpoint")
        self._client_id = client_id
        self._audience = audience
        self._scope = scope
        self._device_code = ""
        self.code = ""
        self.approval_url = ""
        self.expires_in = 0
        self.interval = 0

    def start(self) -> None:
        response = self._session.post(
            self._device_code_url,
            data={
                "client_id": self._client_id,
                "audience": self._audience,
                "scope": f"{self._scope} email",
            },
            timeout=10,
        )
        if response.status_code != 200:
            raise ValueError("Binge device pairing could not start")
        try:
            payload = _object(response.json(), "device-pairing response")
        except ValueError:
            raise ValueError("Binge returned invalid device-pairing response") from None
        self._device_code = _string(payload.get("device_code"), "device code")
        self.code = _string(payload.get("user_code"), "approval code")
        approval_url = payload.get("verification_uri_complete") or payload.get("verification_uri")
        self.approval_url = _auth_url(approval_url, "approval URL")
        self.expires_in = _positive_integer(payload.get("expires_in"), "device-code expiry")
        self.interval = _positive_integer(payload.get("interval"), "polling interval")

    def poll(self) -> OAuthTokens | None:
        response = self._session.post(
            self._token_url,
            data={
                "client_id": self._client_id,
                "device_code": self._device_code,
                "scope": self._scope,
                "grant_type": DEVICE_GRANT_TYPE,
            },
            timeout=10,
        )
        try:
            payload = _object(response.json(), "device-pairing result")
        except ValueError:
            raise ValueError("Binge returned invalid device-pairing result") from None
        if response.status_code == 403 and payload.get("error") == "authorization_pending":
            return None
        if response.status_code != 200:
            raise ValueError("Binge device pairing was denied or expired")
        return OAuthTokens(
            access_token=_string(payload.get("access_token"), "paired access token"),
            refresh_token=_string(payload.get("refresh_token"), "paired refresh token"),
        )

    def renew(self, refresh_token: str) -> OAuthTokens:
        response = self._session.post(
            self._token_url,
            data={
                "client_id": self._client_id,
                "grant_type": REFRESH_GRANT_TYPE,
                "refresh_token": refresh_token,
                "scope": self._scope,
            },
            timeout=10,
        )
        try:
            payload = _object(response.json(), "session renewal")
        except ValueError:
            raise ValueError("Binge returned invalid session renewal") from None
        if response.status_code != 200:
            if payload.get("error") == "invalid_grant":
                raise OAuthRenewalDeniedError("Binge session renewal was denied")
            raise ValueError("Binge session could not be renewed")
        rotated_refresh_token = payload.get("refresh_token")
        return OAuthTokens(
            access_token=_string(payload.get("access_token"), "renewed access token"),
            refresh_token=(
                _string(rotated_refresh_token, "renewed refresh token")
                if rotated_refresh_token is not None
                else refresh_token
            ),
        )

    def close(self) -> None:
        """The REST device-code flow holds no connection."""
