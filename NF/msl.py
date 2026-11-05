from __future__ import annotations

import base64
import binascii
import gzip
import hmac
import json
import secrets
import time
from dataclasses import dataclass
from typing import Protocol, cast

from Cryptodome.Cipher import AES, PKCS1_OAEP
from Cryptodome.Hash import HMAC, SHA256
from Cryptodome.PublicKey import RSA
from Cryptodome.Random import get_random_bytes
from Cryptodome.Util.Padding import pad, unpad


JsonObject = dict[str, object]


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
    ) -> HttpResponse: ...


def require_object(value: object, label: str) -> JsonObject:
    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        raise ValueError(f"Netflix MSL returned invalid {label}")
    return cast(JsonObject, value)


def require_string(value: object, label: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"Netflix MSL returned invalid {label}")
    return value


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

    @classmethod
    def handshake(cls, session: HttpSession, endpoint: str, sender: str) -> MslClient:
        message_id = secrets.randbelow(2**52)
        rsa_key = RSA.generate(2048)
        key_request = {
            "scheme": "ASYMMETRIC_WRAPPED",
            "keydata": {
                "keypairid": "unshackle",
                "mechanism": "JWK_RSA",
                "publickey": base64.b64encode(rsa_key.publickey().export_key(format="DER")).decode(),
            },
        }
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
        response = session.post(endpoint, data=compact_json(header) + compact_json(payload))
        response.raise_for_status()
        keys = cls._read_handshake(response.text, rsa_key)
        return cls(session, sender, keys, message_id)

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

    def request(
        self,
        endpoint: str,
        *,
        params: dict[str, object],
        application_data: JsonObject,
        user_auth: JsonObject,
    ) -> object:
        message = self._create_message(application_data, user_auth)
        response = self.session.post(endpoint, data=message, params=params)
        response.raise_for_status()
        return self.parse_response(response.text)

    def _create_message(self, application_data: JsonObject, user_auth: JsonObject) -> str:
        self.message_id += 1
        header_envelope = self._encrypt(
            compact_json(self._header_data(self.message_id, self.sender, user_auth=user_auth))
        )
        header = {
            "headerdata": base64.b64encode(header_envelope.encode()).decode(),
            "signature": self._sign(header_envelope),
            "mastertoken": self.keys.master_token,
        }
        compressed = base64.b64encode(gzip.compress(compact_json(application_data).encode())).decode()
        payload_envelope = self._encrypt(
            compact_json(
                {
                    "messageid": self.message_id,
                    "data": compressed,
                    "compressionalgo": "GZIP",
                    "sequencenumber": 1,
                    "endofmsg": True,
                }
            )
        )
        payload = {
            "payload": base64.b64encode(payload_envelope.encode()).decode(),
            "signature": self._sign(payload_envelope),
        }
        return compact_json(header) + compact_json(payload)

    def parse_response(self, message: str) -> object:
        objects = decode_objects(message)
        if not objects:
            raise ValueError("Netflix MSL returned an empty response")
        self._raise_error(objects[0])
        if len(objects) == 1:
            return {}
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
        body = require_object(json.loads(b"".join(chunks).decode()), "response body")
        error = body.get("error")
        if error is not None:
            raise ValueError(f"Netflix MSL request failed: {error}")
        if "result" not in body:
            raise ValueError("Netflix MSL response did not include a result")
        return body["result"]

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
        if not isinstance(sequence, int):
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
        parsed = require_object(json.loads(envelope), "encryption envelope")
        iv = base64.b64decode(require_string(parsed.get("iv"), "encryption IV"))
        ciphertext = base64.b64decode(require_string(parsed.get("ciphertext"), "ciphertext"))
        plaintext = AES.new(self.keys.encryption, AES.MODE_CBC, iv).decrypt(ciphertext)
        return unpad(plaintext, 16).decode()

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
        message = decoded.get("errormsg") or decoded
        raise ValueError(f"Netflix MSL error: {message}")
