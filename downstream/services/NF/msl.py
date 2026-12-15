from __future__ import annotations

import base64
import binascii
import gzip
import hmac
import json
import re
import secrets
import threading
import time
from dataclasses import dataclass
from typing import Protocol

from Cryptodome.Cipher import AES, PKCS1_OAEP
from Cryptodome.Hash import HMAC, SHA256
from Cryptodome.PublicKey import RSA
from Cryptodome.Random import get_random_bytes
from Cryptodome.Util.Padding import pad, unpad
from pywidevine.pssh import PSSH
import requests

from downstream.services._common.payloads import JsonObject, PayloadValidator


_PAYLOAD = PayloadValidator("Netflix MSL")


class MslError(ValueError):
    def __init__(self, message: str, *, response_code: int | None = None) -> None:
        super().__init__(f"Netflix MSL error: {message}")
        self.response_code = response_code


class HttpResponse(Protocol):
    text: str

    def raise_for_status(self) -> None: ...


class HttpSession(Protocol):
    def post(
        self,
        url: str,
        *,
        data: str,
        params: dict[str, object] | None = None,
        headers: dict[str, str] | None = None,
    ) -> HttpResponse: ...


class WidevineCdm(Protocol):
    def open(self) -> bytes: ...

    def get_license_challenge(self, session_id: bytes, pssh: PSSH) -> bytes: ...

    def parse_license(self, session_id: bytes, license_message: object) -> None: ...

    def get_keys(self, session_id: bytes) -> list[object]: ...

    def close(self, session_id: bytes) -> None: ...


require_object = _PAYLOAD.object
require_string = _PAYLOAD.string


def require_https(endpoint: str, name: str) -> str:
    return _PAYLOAD.https_url(endpoint, name, message=f"Netflix {name} endpoint must use HTTPS")


def compact_json(value: object) -> str:
    return json.dumps(value, separators=(",", ":"))


def decode_objects(value: str) -> list[JsonObject]:
    decoder = json.JSONDecoder()
    objects: list[JsonObject] = []
    offset = 0
    while offset < len(value):
        while offset < len(value) and value[offset].isspace():
            offset += 1
        if offset == len(value):
            break
        item, offset = decoder.raw_decode(value, offset)
        objects.append(require_object(item, "message object"))
    return objects


def decode_urlsafe(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def redact_url_queries(message: str) -> str:
    """Strip the query string from every URL embedded in an error message."""
    return re.sub(r"([^\s()'\"]+)\?[^\s()'\"]*", r"\1", message)


def decrypt_envelope(envelope: str, encryption_key: bytes) -> str:
    """Decrypt a JSON AES-CBC MSL encryption envelope using the session encryption key."""
    parsed = require_object(json.loads(envelope), "encryption envelope")
    iv = base64.b64decode(require_string(parsed.get("iv"), "encryption IV"))
    ciphertext = base64.b64decode(require_string(parsed.get("ciphertext"), "ciphertext"))
    plaintext = AES.new(encryption_key, AES.MODE_CBC, iv).decrypt(ciphertext)
    return unpad(plaintext, 16).decode()


@dataclass(frozen=True)
class MslKeys:
    encryption: bytes
    signing: bytes
    master_token: JsonObject


class MslClient:
    def __init__(self, session: HttpSession, sender: str, keys: MslKeys, message_id: int) -> None:
        self.session = session
        self.sender = sender
        self.keys = keys
        self.message_id = message_id
        self._lock = threading.RLock()
        # The cadmium v4 flow returns session state (cadToken) in a "common" key
        # alongside the result body; surfaced here for the playback adapter.
        self.last_common: JsonObject | None = None

    @classmethod
    def handshake(cls, session: HttpSession, endpoint: str, sender: str) -> MslClient:
        message_id = secrets.randbelow(2**52)
        rsa_key = RSA.generate(2048)
        key_request = {
            "scheme": "ASYMMETRIC_WRAPPED",
            "keydata": {
                "keypairid": "downstream",
                "mechanism": "JWK_RSA",
                "publickey": base64.b64encode(rsa_key.publickey().export_key(format="DER")).decode(),
            },
        }
        response = session.post(endpoint, data=cls._handshake_message(message_id, sender, key_request))
        response.raise_for_status()
        keys = cls._read_handshake(response.text, rsa_key)
        return cls(session, sender, keys, message_id)

    @classmethod
    def widevine_handshake(
        cls,
        session: HttpSession,
        endpoint: str,
        sender: str,
        cdm: WidevineCdm,
        *,
        headers: dict[str, str] | None = None,
    ) -> MslClient:
        """Android-app MSL handshake using the WIDEVINE key-exchange scheme.

        The web path uses ASYMMETRIC_WRAPPED RSA; the Android app instead sends a
        Widevine CDM challenge and receives the MSL session keys wrapped in a
        CDM license response (OPERATOR_SESSION keys). This is what unlocks the
        1080p hpl40 manifest profiles.
        """
        message_id = secrets.randbelow(2**52)
        cdm_session = cdm.open()
        try:
            challenge = cdm.get_license_challenge(cdm_session, PSSH.new(system_id=PSSH.SystemId.Widevine))
            key_request = {
                "scheme": "WIDEVINE",
                "keydata": {"keyrequest": base64.b64encode(challenge).decode()},
            }
            response = session.post(
                endpoint, data=cls._handshake_message(message_id, sender, key_request), headers=headers
            )
            response.raise_for_status()
            keys = cls._read_widevine_handshake(response.text, cdm, cdm_session)
        finally:
            cdm.close(cdm_session)
        return cls(session, sender, keys, message_id)

    @classmethod
    def _handshake_message(cls, message_id: int, sender: str, key_request: JsonObject) -> str:
        header_data = cls._header_data(message_id, sender, handshake=True, key_request=key_request)
        header = {
            "entityauthdata": {"scheme": "NONE", "authdata": {"identity": sender}},
            "headerdata": base64.b64encode(compact_json(header_data).encode()).decode(),
            "signature": "",
        }
        payload = {
            "payload": base64.b64encode(
                compact_json({"messageid": message_id, "data": "", "sequencenumber": 1, "endofmsg": True}).encode()
            ).decode(),
            "signature": "",
        }
        return compact_json(header) + compact_json(payload)

    @staticmethod
    def _read_widevine_handshake(message: str, cdm: WidevineCdm, cdm_session: bytes) -> MslKeys:
        objects = decode_objects(message)
        if not objects:
            raise ValueError("Netflix MSL returned an empty handshake")
        header = objects[0]
        MslClient._raise_error(header)
        decoded_header = require_object(
            json.loads(base64.b64decode(require_string(header.get("headerdata"), "handshake header"))),
            "handshake header",
        )
        response = require_object(decoded_header.get("keyresponsedata"), "key response")
        if response.get("scheme") != "WIDEVINE":
            raise ValueError("Netflix MSL returned an unexpected key exchange scheme")
        key_data = require_object(response.get("keydata"), "key data")
        cdm.parse_license(cdm_session, require_string(key_data.get("cdmkeyresponse"), "CDM key response"))
        session_keys = [key for key in cdm.get_keys(cdm_session) if getattr(key, "type", None) == "OPERATOR_SESSION"]
        encryption = MslClient._operator_key(session_keys, {"allow_encrypt", "allow_decrypt"})
        signing = MslClient._operator_key(session_keys, {"allow_sign", "allow_signature_verify"})
        master_token = require_object(response.get("mastertoken"), "master token")
        return MslKeys(encryption=encryption, signing=signing, master_token=master_token)

    @staticmethod
    def _operator_key(keys: list[object], required: set[str]) -> bytes:
        for key in keys:
            permissions = {
                re.sub(r"(?<!^)(?=[A-Z])", "_", p).lower() for p in (getattr(key, "permissions", None) or [])
            }
            if required <= permissions:
                value = getattr(key, "key", None)
                if isinstance(value, bytes) and value:
                    return value
        raise ValueError(f"Netflix MSL handshake did not return an operator session key for {sorted(required)}")

    @staticmethod
    def _read_handshake(message: str, rsa_key: RSA.RsaKey) -> MslKeys:
        objects = decode_objects(message)
        if not objects:
            raise ValueError("Netflix MSL returned an empty handshake")
        header = objects[0]
        MslClient._raise_error(header)
        decoded_header = require_object(
            json.loads(base64.b64decode(require_string(header.get("headerdata"), "handshake header"))),
            "handshake header",
        )
        response = require_object(decoded_header.get("keyresponsedata"), "key response")
        if response.get("scheme") != "ASYMMETRIC_WRAPPED":
            raise ValueError("Netflix MSL returned an unexpected key exchange scheme")
        key_data = require_object(response.get("keydata"), "key data")
        cipher = PKCS1_OAEP.new(rsa_key)
        encryption = MslClient._unwrap_key(cipher, key_data.get("encryptionkey"), "encryption key")
        signing = MslClient._unwrap_key(cipher, key_data.get("hmackey"), "signing key")
        master_token = require_object(response.get("mastertoken"), "master token")
        return MslKeys(encryption=encryption, signing=signing, master_token=master_token)

    @staticmethod
    def _unwrap_key(cipher: PKCS1_OAEP.PKCS1OAEP_Cipher, value: object, label: str) -> bytes:
        encrypted = base64.b64decode(require_string(value, label))
        key = require_object(json.loads(cipher.decrypt(encrypted)), label)
        return decode_urlsafe(require_string(key.get("k"), label))

    def _get_lock(self) -> threading.RLock:
        lock = self.__dict__.get("_lock")
        if lock is None:
            lock = self.__dict__.setdefault("_lock", threading.RLock())
        return lock

    def request(
        self,
        endpoint: str,
        *,
        params: dict[str, object],
        application_data: JsonObject,
        user_auth: JsonObject | None,
        headers: dict[str, str] | None = None,
    ) -> object:
        return self.request_with_header(
            endpoint, params=params, application_data=application_data, user_auth=user_auth, headers=headers
        )[1]

    def request_with_common(
        self,
        endpoint: str,
        *,
        params: dict[str, object],
        application_data: JsonObject,
        user_auth: JsonObject | None,
        headers: dict[str, str] | None = None,
    ) -> tuple[JsonObject | None, object]:
        _, common, result = self._send_and_parse(
            endpoint,
            params=params,
            application_data=application_data,
            user_auth=user_auth,
            headers=headers,
        )
        return common, result

    def request_with_header(
        self,
        endpoint: str,
        *,
        params: dict[str, object],
        application_data: JsonObject,
        user_auth: JsonObject | None,
        headers: dict[str, str] | None = None,
    ) -> tuple[JsonObject, object]:
        header, _, result = self._send_and_parse(
            endpoint,
            params=params,
            application_data=application_data,
            user_auth=user_auth,
            headers=headers,
        )
        return header, result

    def _send_and_parse(
        self,
        endpoint: str,
        *,
        params: dict[str, object],
        application_data: JsonObject,
        user_auth: JsonObject | None,
        headers: dict[str, str] | None = None,
    ) -> tuple[JsonObject, JsonObject | None, object]:
        message = self._create_message(application_data, user_auth)
        # VerifyLogin puts account credentials in the query string. Nothing that
        # leaves this method — transport errors, HTTP errors, or their attached
        # request/response metadata — may carry that query.
        try:
            response = self.session.post(endpoint, data=message, params=params, headers=headers)
        except requests.RequestException as error:
            # Connection/timeout errors embed the failing URL ("Max retries
            # exceeded with url: ...") and carry request/response metadata.
            # Re-raise the same type with the queries stripped and no metadata.
            raise type(error)(redact_url_queries(str(error))) from None
        try:
            response.raise_for_status()
        except requests.HTTPError:
            # The stock HTTPError message includes the full URL, and attaching the
            # response would expose it again through response.url/request.url.
            # Custom sessions need not provide url/status_code, so read both
            # defensively and fall back to the (query-less) endpoint.
            status = getattr(response, "status_code", None)
            url = getattr(response, "url", None)
            redacted = redact_url_queries(url) if isinstance(url, str) and url else endpoint
            label = f"{status} Error" if status is not None else "HTTP error"
            raise requests.HTTPError(f"{label} for url: {redacted}") from None
        return self._parse_response_parts(response.text)

    def _create_message(self, application_data: JsonObject, user_auth: JsonObject | None) -> str:
        with self._get_lock():
            self.message_id += 1
            message_id = self.message_id
            header_envelope = self._encrypt(
                compact_json(self._header_data(message_id, self.sender, user_auth=user_auth))
            )
            header = {
                "headerdata": base64.b64encode(header_envelope.encode()).decode(),
                "signature": self._sign(header_envelope),
                "mastertoken": self.keys.master_token,
            }
            return compact_json(header) + "".join(self._payload_segments(application_data, message_id))

    def _payload_segments(self, application_data: JsonObject, message_id: int | None = None) -> list[str]:
        target_message_id = self.message_id if message_id is None else message_id
        compressed = base64.b64encode(gzip.compress(compact_json(application_data).encode())).decode()
        payload_envelope = self._encrypt(
            compact_json(
                {
                    "messageid": target_message_id,
                    "data": compressed,
                    "compressionalgo": "GZIP",
                    "sequencenumber": 1,
                    "endofmsg": True,
                }
            )
        )
        return [
            compact_json(
                {
                    "payload": base64.b64encode(payload_envelope.encode()).decode(),
                    "signature": self._sign(payload_envelope),
                }
            )
        ]

    def parse_response_with_header(self, message: str) -> tuple[JsonObject, object]:
        header, _, result = self._parse_response_parts(message)
        return header, result

    def _parse_response_parts(self, message: str) -> tuple[JsonObject, JsonObject | None, object]:
        with self._get_lock():
            self.last_common = None
        objects = decode_objects(message)
        if not objects:
            raise ValueError("Netflix MSL returned an empty response")
        self._raise_error(objects[0])
        header = objects[0]
        self._verify_header_signature(header)
        if len(objects) == 1:
            return header, None, {}
        chunks: list[bytes] = []
        for payload in objects[1:]:
            envelope = base64.b64decode(require_string(payload.get("payload"), "payload")).decode()
            try:
                actual = base64.b64decode(require_string(payload.get("signature"), "payload signature"), validate=True)
            except binascii.Error as error:
                raise ValueError("Netflix MSL payload signature is invalid") from error
            expected = HMAC.new(self.keys.signing, envelope.encode(), SHA256).digest()
            if not hmac.compare_digest(actual, expected):
                raise ValueError("Netflix MSL payload signature is invalid")
            plaintext = require_object(json.loads(self._decrypt(envelope)), "payload data")
            encoded_data = plaintext.get("data")
            if not isinstance(encoded_data, str):
                raise ValueError("Netflix MSL returned invalid payload data")
            if not encoded_data:
                if plaintext.get("endofmsg") is not True:
                    raise ValueError("Netflix MSL returned empty non-terminal payload data")
                continue
            data = base64.b64decode(encoded_data)
            if plaintext.get("compressionalgo") == "GZIP":
                data = gzip.decompress(data)
            chunks.append(data)
        if not chunks:
            return header, None, {}
        body = require_object(json.loads(b"".join(chunks).decode()), "response body")
        error = body.get("error")
        if error is not None:
            raise ValueError(f"Netflix MSL request failed: {error}")
        raw_common = body.get("common")
        common = raw_common if isinstance(raw_common, dict) else None
        if common is not None:
            with self._get_lock():
                self.last_common = common
        # Android-app endpoints (e.g. VerifyLogin) return their payload
        # unwrapped; web/cadmium endpoints wrap it in a "result" key.
        if "result" not in body:
            return header, common, body
        return header, common, body["result"]

    @staticmethod
    def _header_data(
        message_id: int,
        sender: str,
        *,
        handshake: bool = False,
        user_auth: JsonObject | None = None,
        key_request: JsonObject | None = None,
    ) -> JsonObject:
        header: JsonObject = {
            "messageid": message_id,
            "renewable": True,
            "handshake": handshake,
            "capabilities": {
                "compressionalgos": ["GZIP"],
                "languages": ["en-US"],
                "encoderformats": ["JSON"],
            },
            "timestamp": int(time.time()),
            "sender": sender,
            "nonreplayable": False,
            "recipient": "Netflix",
        }
        if user_auth is not None:
            header["userauthdata"] = user_auth
        if key_request is not None:
            header["keyrequestdata"] = [key_request]
        return header

    def _encrypt(self, plaintext: str) -> str:
        iv = get_random_bytes(16)
        ciphertext = AES.new(self.keys.encryption, AES.MODE_CBC, iv).encrypt(pad(plaintext.encode(), 16))
        token_data = require_object(
            json.loads(base64.b64decode(require_string(self.keys.master_token.get("tokendata"), "token data"))),
            "token data",
        )
        sequence = token_data.get("sequencenumber")
        if isinstance(sequence, bool) or not isinstance(sequence, int):
            raise ValueError("Netflix MSL returned an invalid token sequence")
        return compact_json(
            {
                "ciphertext": base64.b64encode(ciphertext).decode(),
                "keyid": f"{self.sender}_{sequence}",
                "sha256": "AA==",
                "iv": base64.b64encode(iv).decode(),
            }
        )

    def _decrypt(self, envelope: str) -> str:
        return decrypt_envelope(envelope, self.keys.encryption)

    def _verify_header_signature(self, header: JsonObject) -> None:
        # Post-handshake replies sign the decoded headerdata with the session HMAC key
        # (handshake replies are RSA-signed by Netflix and are read elsewhere).
        try:
            headerdata = base64.b64decode(require_string(header.get("headerdata"), "header data"), validate=True)
            actual = base64.b64decode(require_string(header.get("signature"), "header signature"), validate=True)
        except (binascii.Error, ValueError) as error:
            raise ValueError("Netflix MSL header signature is invalid") from error
        if not hmac.compare_digest(actual, HMAC.new(self.keys.signing, headerdata, SHA256).digest()):
            raise ValueError("Netflix MSL header signature is invalid")

    def _sign(self, value: str) -> str:
        return base64.b64encode(HMAC.new(self.keys.signing, value.encode(), SHA256).digest()).decode()

    @staticmethod
    def _raise_error(header: JsonObject) -> None:
        error_data = header.get("errordata")
        if error_data is None:
            return
        decoded = require_object(
            json.loads(base64.b64decode(require_string(error_data, "error data"))),
            "error data",
        )
        message = decoded.get("errormsg")
        response_code = decoded.get("errorcode")
        raise MslError(
            message if isinstance(message, str) and message else "request rejected",
            response_code=response_code
            if isinstance(response_code, int) and not isinstance(response_code, bool)
            else None,
        )
