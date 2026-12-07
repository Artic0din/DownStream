"""Stan's stan.com.au/activate device-pairing bootstrap.

Mirrors the Android TV app: mint a guest session with a TV device profile,
generate an activation code the account approves at stan.com.au/activate,
then poll the code URL until approval returns a paired session token. The
contract was mined from the official 5.24.0 APKM (see
reference/stan-androidtv-contract.md) and verified live.
"""

from __future__ import annotations

from collections.abc import Mapping
import re

import requests

from downstream.services._common.payloads import JsonObject, PayloadValidator
from downstream.services._common.provider_http import poll_request, raise_if_outage, request

ACTIVATION_APPROVAL_URL = "https://stan.com.au/activate"
FORM_CONTENT_TYPE = "application/x-www-form-urlencoded; charset=utf-8"
REQUEST_TIMEOUT_SECONDS = 10
PROVIDER_ERROR_CODE = re.compile(r"Streamco(?:\.[A-Za-z][A-Za-z0-9_-]{0,31}){1,4}\Z")
_PAYLOAD = PayloadValidator("Stan")
_object = _PAYLOAD.object
_string = _PAYLOAD.string


class SessionDeniedError(ValueError):
    """The login service denied the session (HTTP 401 or a ``Streamco.Login.*``
    400/403): a permanent auth failure that retrying cannot fix — the account
    must re-pair or re-export cookies. A distinct type so heartbeat leases,
    cookie fallback, and rejection persistence can tell it apart from transient
    failures (network errors, 5xx, bare/region 403s), which are worth retrying
    (Kody review on #219)."""


def _form_post(
    session: requests.Session,
    url: str,
    fields: Mapping[str, object],
    *,
    operation: str = "network request",
    raise_on_outage: bool = False,
) -> requests.Response:
    return request(
        session,
        "POST",
        url,
        service="Stan",
        operation=operation,
        raise_on_outage=raise_on_outage,
        data=fields,
        headers={"Content-Type": FORM_CONTENT_TYPE},
        timeout=REQUEST_TIMEOUT_SECONDS,
    )


def _provider_error_code(response: requests.Response) -> str | None:
    try:
        payload = response.json()
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    errors = payload.get("errors")
    if not isinstance(errors, list) or not errors or not isinstance(errors[0], dict):
        return None
    code = errors[0].get("code")
    return code if isinstance(code, str) and PROVIDER_ERROR_CODE.fullmatch(code) else None


def _is_login_denial(response: requests.Response, error_code: str | None = None) -> bool:
    """Report whether Stan explicitly denied the session (HTTP 401 or Streamco.Login.* on 400/403)."""
    if response.status_code == 401:
        return True
    code = _provider_error_code(response) if error_code is None else error_code
    return (
        response.status_code in {400, 403}
        and code is not None
        and code.startswith("Streamco.Login.")
        and code != "Streamco.Login.UNAVAILABLE"
    )


def _provider_url(value: object, name: str) -> str:
    return _PAYLOAD.https_url(value, name, hosts=("api.stan.com.au",), message=f"Stan returned invalid {name}")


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
        guest_response = _form_post(
            self._session,
            f"{self._login_url}/sessions/guest",
            self._device,
            operation="pairing request",
            raise_on_outage=True,
        )
        if guest_response.status_code >= 400:
            raise ValueError(f"Stan pairing request failed with HTTP {guest_response.status_code}")
        guest = _object(guest_response.json(), "guest session")
        guest_token = _string(guest.get("jwToken"), "guest session token")
        activation_response = _form_post(
            self._session,
            f"{self._login_url}/activation-codes/",
            {
                "generate": "true",
                "jwToken": guest_token,
                "appName": _string(self._device.get("appName"), "device app name"),
            },
            operation="pairing request",
            raise_on_outage=True,
        )
        if activation_response.status_code >= 400:
            raise ValueError(f"Stan pairing request failed with HTTP {activation_response.status_code}")
        activation = _object(activation_response.json(), "activation code response")
        self.code = _string(activation.get("code"), "activation code")
        # The activation URL doubles as the poll target: it answers 204 (and
        # 403/404 in some pending phases, matching the TV client's retry
        # loop) until approval returns the paired session. The response is
        # provider-supplied, so it must resolve to the provider host.
        self._poll_url = _provider_url(activation.get("url"), "activation URL")

    def poll(self) -> JsonObject | None:
        """Return the paired session once approved, or None while pending."""
        response = poll_request(
            self._session,
            "GET",
            self._poll_url,
            service="Stan",
            operation="network request",
            allow_redirects=False,
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
        if response is None or response.status_code in {204, 403, 404}:
            return None
        if response.status_code != 200:
            raise ValueError("Stan activation request failed; check account access")
        try:
            payload = response.json()
        except ValueError:
            raise ValueError("Stan activation returned invalid JSON") from None
        paired = _object(payload, "paired session")
        _string(paired.get("jwToken"), "paired session token")
        profile_id = paired.get("profileId")
        if profile_id is None:
            paired["profileId"] = ""
        elif not isinstance(profile_id, str):
            raise ValueError("Stan returned invalid paired session profile")
        return paired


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
    response = _form_post(session, url, fields, operation="account renewal")
    error_code = _provider_error_code(response)
    error_detail = f"HTTP {response.status_code}" + (f", {error_code}" if error_code else "")
    if _is_login_denial(response, error_code):
        raise SessionDeniedError(f"Stan paired authentication session was denied ({error_detail}); re-pair the account")
    raise_if_outage(response, service="Stan", operation="account renewal")
    if response.status_code >= 400:
        raise ValueError(f"Stan session renewal failed ({error_detail}); check account access")
    try:
        payload = response.json()
    except ValueError:
        raise ValueError("Stan session renewal returned invalid JSON") from None
    renewed = _object(payload, "renewed session")
    return _string(renewed.get("jwToken"), "renewed session token")
