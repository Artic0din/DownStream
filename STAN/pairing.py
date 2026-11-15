"""Stan's stan.com.au/activate device-pairing bootstrap.

Mirrors the Android TV app: mint a guest session with a TV device profile,
generate an activation code the account approves at stan.com.au/activate,
then poll the code URL until approval returns a paired session token. The
contract was mined from the official 5.24.0 APKM (see
reference/stan-androidtv-contract.md) and verified live.
"""

from __future__ import annotations

from collections.abc import Mapping
from urllib.parse import urlsplit

import requests

JsonObject = dict[str, object]

ACTIVATION_APPROVAL_URL = "https://stan.com.au/activate"
FORM_CONTENT_TYPE = "application/x-www-form-urlencoded; charset=utf-8"


class SessionDeniedError(ValueError):
    """The login service denied the paired session (401/403): a permanent
    auth failure that retrying cannot fix — the account must re-pair. A
    distinct type so heartbeat leases can tell it apart from transient
    renewal failures (network errors, 5xx), which are worth retrying
    (Kody review on #219)."""


def _object(value: object, name: str) -> JsonObject:
    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        raise ValueError(f"Stan returned invalid {name}")
    return value


def _string(value: object, name: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"Stan returned invalid {name}")
    return value


def _form_post(session: requests.Session, url: str, fields: Mapping[str, object]) -> requests.Response:
    return session.post(
        url,
        data=fields,
        headers={"Content-Type": FORM_CONTENT_TYPE},
        timeout=10,
    )


def _provider_url(value: object, name: str) -> str:
    url = _string(value, name)
    parsed = urlsplit(url)
    if parsed.scheme != "https" or parsed.hostname != "api.stan.com.au" or parsed.username or parsed.password:
        raise ValueError(f"Stan returned invalid {name}")
    return url


def _login_url(value: object) -> str:
    return _provider_url(value, "login endpoint").rstrip("/")


class DevicePairing:
    """Run the activation-code bootstrap against the login service."""

    def __init__(self, session: requests.Session, login_url: str, device: Mapping[str, str]) -> None:
        self._session = session
        self._login_url = _login_url(login_url)
        self._device = dict(device)
        self.code = ""
        self.approval_url = ACTIVATION_APPROVAL_URL
        self._poll_url = ""

    def start(self) -> None:
        """Mint the guest session and its activation code."""
        guest = _object(
            _form_post(self._session, f"{self._login_url}/sessions/guest", self._device).json(), "guest session"
        )
        guest_token = _string(guest.get("jwToken"), "guest session token")
        activation = _object(
            _form_post(
                self._session,
                f"{self._login_url}/activation-codes/",
                {
                    "generate": "true",
                    "jwToken": guest_token,
                    "appName": _string(self._device.get("appName"), "device app name"),
                },
            ).json(),
            "activation code response",
        )
        self.code = _string(activation.get("code"), "activation code")
        # The activation URL doubles as the poll target: it answers 204 (and
        # 403/404 in some pending phases, matching the TV client's retry
        # loop) until approval returns the paired session. The response is
        # provider-supplied, so it must resolve to the provider host.
        self._poll_url = _provider_url(activation.get("url"), "activation URL")

    def poll(self) -> JsonObject | None:
        """Return the paired session once approved, or None while pending."""
        response = self._session.request("GET", self._poll_url, allow_redirects=False, timeout=10)
        if response.status_code in {204, 403, 404}:
            return None
        if response.status_code != 200:
            raise ValueError("Stan activation request failed; check account access")
        try:
            payload = response.json()
        except ValueError:
            raise ValueError("Stan activation returned invalid JSON") from None
        paired = _object(payload, "paired session")
        _string(paired.get("jwToken"), "paired session token")
        return paired

    def close(self) -> None:
        """Release the bootstrap; the REST flow holds no connection."""


def renew_paired_token(
    session: requests.Session,
    login_url: str,
    device: Mapping[str, str],
    jw_token: str,
    profile_id: str,
) -> str:
    """Renew a paired session token through the login service.

    The paired token carries its own expiry; the TV client refreshes it by
    re-presenting the token and its profile at the app session endpoint.
    """
    url = f"{_login_url(login_url)}/sessions/app"
    fields: dict[str, str] = dict(device)
    fields["tz"] = fields.pop("timezone")
    fields["jwToken"] = jw_token
    fields["profileId"] = profile_id
    response = _form_post(session, url, fields)
    if response.status_code in {401, 403}:
        raise SessionDeniedError("Stan paired session was denied; re-pair the account")
    if response.status_code >= 400:
        raise ValueError("Stan session renewal failed; check account access")
    try:
        payload = response.json()
    except ValueError:
        raise ValueError("Stan session renewal returned invalid JSON") from None
    renewed = _object(payload, "renewed session")
    return _string(renewed.get("jwToken"), "renewed session token")
