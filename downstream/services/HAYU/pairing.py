"""Hayu Android TV device pairing."""

from __future__ import annotations

import base64
import hashlib
import json
import math
import os
import time
from email.utils import parsedate_to_datetime

from Cryptodome.Cipher import AES
from Cryptodome.Util.Padding import pad
from requests import HTTPError, Session

from downstream.services._common.payloads import JsonObject, PayloadValidator, optional_int
from downstream.services._common.provider_http import poll_request, raise_if_outage, request
from downstream.services._common.session_files import SESSION_LOCK_TIMEOUT_SECONDS


POLL_TIMEOUT_SECONDS = 10
DEFAULT_APPROVAL_TIMEOUT_SECONDS = 600
# A Date header further off than this is more likely a stale or proxied response than host clock drift.
MAX_CLOCK_OFFSET_SECONDS = 300
# Hayu's codes last 15 minutes. A later deadline is bad data, and the wait holds the session lock,
# so it must end before a concurrent run's lock wait does, leaving time to register and save.
MAX_APPROVAL_TIMEOUT_SECONDS = SESSION_LOCK_TIMEOUT_SECONDS - 60


class PairingDeniedError(ValueError):
    """Hayu rejected a stored device pairing."""


_PAYLOAD = PayloadValidator("Hayu")
_object = _PAYLOAD.object
_string = _PAYLOAD.string
_PAIRING_DENIED_ERROR_CODES = {
    400: "5003_0000_0003",
    404: "5003_0030_0001",
}


class DevicePairing:
    def __init__(self, session: Session, register_url: str, poll_url: str) -> None:
        self.session = session
        self.register_url = register_url
        self.poll_url = poll_url
        self.did = ""
        self.pin = ""
        self.clock_offset = 0.0
        self.expires_at: float | None = None
        self.deadline = math.inf

    def start(self) -> None:
        response = request(
            self.session,
            "POST",
            self.register_url,
            service="Hayu",
            operation="pairing registration",
            raise_on_outage=True,
            json={"type": "Android TV (DownStream)"},
        )
        if response.status_code >= 400:
            # raise_for_status() puts the request URL in its message.
            raise HTTPError(f"Hayu pairing registration failed with HTTP {response.status_code}")
        payload = _object(response.json(), "pairing registration")
        self.did = _PAYLOAD.path_segment(payload.get("did"), "pairing device id")
        self.pin = _string(payload.get("pin"), "pairing code")
        now = time.time()
        self.clock_offset = _provider_clock_offset(response.headers.get("Date"), now)
        pin_expiry = optional_int(payload.get("pinExpiry"), minimum=1)
        provider_now = now + self.clock_offset
        earliest_expiry_ms = (provider_now - MAX_CLOCK_OFFSET_SECONDS) * 1000
        latest_expiry_ms = (provider_now + MAX_APPROVAL_TIMEOUT_SECONDS) * 1000
        window = DEFAULT_APPROVAL_TIMEOUT_SECONDS
        if pin_expiry is not None and earliest_expiry_ms <= pin_expiry <= latest_expiry_ms:
            self.expires_at = pin_expiry / 1000 - self.clock_offset
            window = self.expires_at - now
        self.deadline = time.monotonic() + window

    def remaining(self) -> float:
        return max(self.deadline - time.monotonic(), 0.0)

    def poll(self) -> JsonObject | None:
        remaining = self.remaining()
        if remaining <= 0:
            return None
        did = _PAYLOAD.path_segment(self.did, "pairing device id")
        response = poll_request(
            self.session,
            "GET",
            self.poll_url.format(did=did),
            service="Hayu",
            operation="pairing status",
            allow_redirects=False,
            timeout=min(POLL_TIMEOUT_SECONDS, remaining),
        )
        if response is None or response.status_code == 404:
            return None
        if response.status_code >= 400:
            raise HTTPError(f"Hayu pairing status failed with HTTP {response.status_code}")
        # Preserve numeric key values as exact raw strings so PBKDF2 derives the matching encryption key.
        payload = _object(json.loads(response.text, parse_float=str, parse_int=str), "pairing status")
        key = payload.get("key")
        if key is None or key == "" or self.remaining() <= 0:
            return None
        return {"did": self.did, "key": _string(key, "pairing key")}


def _provider_clock_offset(date_header: str | None, now: float) -> float:
    try:
        provider_time = parsedate_to_datetime(date_header)
    except (TypeError, ValueError):
        return 0.0
    if provider_time.tzinfo is None:
        return 0.0
    offset = provider_time.timestamp() - now
    return offset if abs(offset) <= MAX_CLOCK_OFFSET_SECONDS else 0.0


def authorize_paired_device(
    session: Session,
    url: str,
    state: JsonObject,
    *,
    now: float | None = None,
    iv: bytes | None = None,
) -> tuple[str, int]:
    """Mint the playback token used by Hayu's Android TV client."""
    did = _string(state.get("did"), "paired device id")
    pairing_key = _string(state.get("key"), "pairing key")
    initialization_vector = iv or os.urandom(16)
    if len(initialization_vector) != AES.block_size:
        raise ValueError("Hayu pairing IV must be 16 bytes")
    encryption_key = hashlib.pbkdf2_hmac("sha256", pairing_key.encode(), b"hayu.2.0", 1000, dklen=32)
    timestamp = int((time.time() if now is None else now) * 1000)
    plaintext = f"{did}|{timestamp}".encode()
    ciphertext = AES.new(encryption_key, AES.MODE_CBC, initialization_vector).encrypt(pad(plaintext, AES.block_size))
    proof = f"{initialization_vector.hex().upper()}|{base64.encodebytes(ciphertext).decode()}"
    response = request(
        session,
        "POST",
        url,
        service="Hayu",
        operation="pairing renewal",
        json={"did": did, "secret": proof, "cipherMode": "cryptojs"},
    )
    expected_error_code = _PAIRING_DENIED_ERROR_CODES.get(response.status_code)
    if expected_error_code is not None:
        try:
            error_payload = _object(response.json(), "paired authorization error")
        except ValueError:
            error_payload = None
        if error_payload is not None and error_payload.get("errorCode") == expected_error_code:
            raise PairingDeniedError("Hayu rejected the stored device pairing")
    raise_if_outage(response, service="Hayu", operation="pairing renewal")
    if response.status_code in {401, 403}:
        raise PairingDeniedError("Hayu rejected the stored device pairing")
    if response.status_code >= 400:
        raise HTTPError(f"Hayu pairing renewal failed with HTTP {response.status_code}")
    payload = _object(response.json(), "paired authorization")
    if payload.get("success") is False:
        raise PairingDeniedError("Hayu rejected the stored device pairing")
    token = _string(payload.get("token"), "paired playback token")
    expires_at = payload.get("expire")
    if isinstance(expires_at, bool) or not isinstance(expires_at, (int, float)) or int(expires_at) != expires_at:
        raise ValueError("Hayu returned invalid paired playback token expiry")
    return token, int(expires_at)
