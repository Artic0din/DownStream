"""Hayu Android TV device pairing."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import time
from typing import cast

from Cryptodome.Cipher import AES
from Cryptodome.Util.Padding import pad
from requests import HTTPError, Session

from provider_http import poll_request, raise_if_outage, request


JsonObject = dict[str, object]


class PairingDeniedError(ValueError):
    """Hayu rejected a stored device pairing."""


def _object(value: object, name: str) -> JsonObject:
    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        raise ValueError(f"Hayu returned invalid {name}")
    return cast(JsonObject, value)


def _string(value: object, name: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"Hayu returned invalid {name}")
    return value


class DevicePairing:
    def __init__(self, session: Session, register_url: str, poll_url: str) -> None:
        self.session = session
        self.register_url = register_url
        self.poll_url = poll_url
        self.did = ""
        self.pin = ""

    def start(self) -> None:
        response = request(
            self.session,
            "POST",
            self.register_url,
            service="Hayu",
            operation="pairing registration",
            raise_on_outage=True,
            json={"type": "Android TV (Unshackle)"},
        )
        if response.status_code >= 400:
            # raise_for_status() puts the request URL in its message.
            raise HTTPError(f"Hayu pairing registration failed with HTTP {response.status_code}")
        payload = _object(response.json(), "pairing registration")
        self.did = _string(payload.get("did"), "pairing device id")
        self.pin = _string(payload.get("pin"), "pairing code")

    def poll(self) -> JsonObject | None:
        response = poll_request(
            self.session,
            "GET",
            self.poll_url.format(did=self.did),
            service="Hayu",
            operation="pairing status",
            allow_redirects=False,
        )
        if response is None or response.status_code == 404:
            return None
        if response.status_code >= 400:
            raise HTTPError(f"Hayu pairing status failed with HTTP {response.status_code}")
        payload = _object(json.loads(response.text, parse_float=str, parse_int=str), "pairing status")
        key = payload.get("key")
        if key is None or key == "":
            return None
        return {"did": self.did, "key": _string(key, "pairing key")}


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
    if response.status_code == 400:
        error_payload = _object(response.json(), "paired authorization error")
        if error_payload.get("errorCode") == "5003_0000_0003":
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
