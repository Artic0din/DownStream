from __future__ import annotations

import base64
import gzip
import json
from collections.abc import Mapping

import pytest
from Cryptodome.Cipher import AES, PKCS1_OAEP
from Cryptodome.Hash import HMAC, SHA256
from Cryptodome.PublicKey import RSA
from Cryptodome.Util.Padding import pad, unpad

from downstream.services.NF.msl import MslClient, MslError


ENCRYPTION_KEY = b"0123456789ABCDEF"
SIGNING_KEY = b"0123456789ABCDEF0123456789ABCDEF"


def json_bytes(value: object) -> bytes:
    return json.dumps(value, separators=(",", ":")).encode()


def decode_objects(value: str) -> list[dict[str, object]]:
    decoder = json.JSONDecoder()
    objects: list[dict[str, object]] = []
    offset = 0
    while offset < len(value):
        item, offset = decoder.raw_decode(value, offset)
        assert isinstance(item, dict)
        objects.append(item)
    return objects


@pytest.mark.parametrize("response_code", [4, 7, 10])
def test_msl_error_preserves_response_classification_without_dumping_payload(response_code: int) -> None:
    error_data = {
        "errorcode": response_code,
        "internalcode": 2019,
        "errormsg": "User reauthentication required",
        "private_detail": "not-for-errors",
    }
    header = {"errordata": base64.b64encode(json_bytes(error_data)).decode()}

    with pytest.raises(ValueError) as caught:
        MslClient._raise_error(header)

    assert getattr(caught.value, "response_code", None) == response_code
    assert "not-for-errors" not in str(caught.value)


def b64url(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).decode().rstrip("=")


def envelope(plaintext: Mapping[str, object], key_id: str) -> str:
    iv = b"0123456789ABCDEF"
    ciphertext = AES.new(ENCRYPTION_KEY, AES.MODE_CBC, iv).encrypt(pad(json_bytes(dict(plaintext)), 16))
    return json.dumps(
        {
            "ciphertext": base64.b64encode(ciphertext).decode(),
            "keyid": key_id,
            "sha256": "AA==",
            "iv": base64.b64encode(iv).decode(),
        },
        separators=(",", ":"),
    )


def signature(value: str) -> str:
    return base64.b64encode(HMAC.new(SIGNING_KEY, value.encode(), SHA256).digest()).decode()


def signed_header(header_envelope: str | None = None, **extra: object) -> str:
    if header_envelope is None:
        header_envelope = envelope({"messageid": 1}, "NFCDIE-03-TEST_7")
    return json.dumps(
        {
            "headerdata": base64.b64encode(header_envelope.encode()).decode(),
            "signature": signature(header_envelope),
            **extra,
        }
    )


class FakeResponse:
    def __init__(self, text: str) -> None:
        self.text = text

    def raise_for_status(self) -> None:
        return None


class FakeMslSession:
    def __init__(self) -> None:
        self.application_data: dict[str, object] | None = None
        self.user_auth: dict[str, object] | None = None
        self.posts = 0

    def post(
        self,
        url: str,
        *,
        data: str,
        params: dict[str, object] | None = None,
        headers: dict[str, str] | None = None,
    ) -> FakeResponse:
        del url, params, headers
        self.posts += 1
        objects = decode_objects(data)
        if self.posts == 1:
            return self._handshake_response(objects)
        return self._application_response(objects)

    def _handshake_response(self, objects: list[dict[str, object]]) -> FakeResponse:
        header = objects[0]
        header_data = json.loads(base64.b64decode(str(header["headerdata"])))
        key_requests = header_data["keyrequestdata"]
        assert isinstance(key_requests, list)
        key_request = key_requests[0]
        assert isinstance(key_request, dict)
        key_data = key_request["keydata"]
        assert isinstance(key_data, dict)
        public_key = RSA.import_key(base64.b64decode(str(key_data["publickey"])))
        cipher = PKCS1_OAEP.new(public_key)
        response_header = {
            "keyresponsedata": {
                "scheme": "ASYMMETRIC_WRAPPED",
                "keydata": {
                    "encryptionkey": base64.b64encode(
                        cipher.encrypt(json_bytes({"k": b64url(ENCRYPTION_KEY)}))
                    ).decode(),
                    "hmackey": base64.b64encode(cipher.encrypt(json_bytes({"k": b64url(SIGNING_KEY)}))).decode(),
                },
                "mastertoken": {
                    "tokendata": base64.b64encode(json_bytes({"sequencenumber": 7})).decode(),
                    "signature": "server-signature",
                },
            }
        }
        return FakeResponse(json.dumps({"headerdata": base64.b64encode(json_bytes(response_header)).decode()}))

    def _application_response(self, objects: list[dict[str, object]]) -> FakeResponse:
        header = objects[0]
        header_envelope = base64.b64decode(str(header["headerdata"])).decode()
        assert signature(header_envelope) == header["signature"]
        header_plaintext = self._decrypt(header_envelope)
        self.user_auth = header_plaintext["userauthdata"]

        payload = objects[1]
        payload_envelope = base64.b64decode(str(payload["payload"])).decode()
        assert signature(payload_envelope) == payload["signature"]
        payload_plaintext = self._decrypt(payload_envelope)
        compressed = base64.b64decode(str(payload_plaintext["data"]))
        self.application_data = json.loads(gzip.decompress(compressed))

        response_data = base64.b64encode(gzip.compress(json_bytes({"result": {"ok": True}}))).decode()
        response_envelope = envelope(
            {
                "messageid": header_plaintext["messageid"],
                "data": response_data,
                "compressionalgo": "GZIP",
                "sequencenumber": 1,
                "endofmsg": True,
            },
            "NFCDIE-03-TEST_7",
        )
        response_payload = {
            "payload": base64.b64encode(response_envelope.encode()).decode(),
            "signature": signature(response_envelope),
        }
        terminal_envelope = envelope(
            {
                "messageid": header_plaintext["messageid"],
                "data": "",
                "sequencenumber": 2,
                "endofmsg": True,
            },
            "NFCDIE-03-TEST_7",
        )
        terminal_payload = {
            "payload": base64.b64encode(terminal_envelope.encode()).decode(),
            "signature": signature(terminal_envelope),
        }
        return FakeResponse(
            signed_header(mastertoken=header["mastertoken"])
            + json.dumps(response_payload)
            + json.dumps(terminal_payload)
        )

    @staticmethod
    def _decrypt(value: str) -> dict[str, object]:
        parsed = json.loads(value)
        plaintext = AES.new(
            ENCRYPTION_KEY,
            AES.MODE_CBC,
            base64.b64decode(parsed["iv"]),
        ).decrypt(base64.b64decode(parsed["ciphertext"]))
        decoded = json.loads(unpad(plaintext, 16))
        assert isinstance(decoded, dict)
        return decoded


def test_msl_handshake_and_authenticated_request() -> None:
    session = FakeMslSession()
    client = MslClient.handshake(session, "https://netflix.test/manifest", "NFCDIE-03-TEST")

    result = client.request(
        "https://netflix.test/manifest",
        params={"reqName": "manifest"},
        application_data={"viewableId": 80057281},
        user_auth={
            "scheme": "NETFLIXID",
            "authdata": {"netflixid": "cookie-one", "securenetflixid": "cookie-two"},
        },
    )

    assert result == {"ok": True}
    assert session.posts == 2
    assert session.application_data == {"viewableId": 80057281}
    assert session.user_auth == {
        "scheme": "NETFLIXID",
        "authdata": {"netflixid": "cookie-one", "securenetflixid": "cookie-two"},
    }


def test_msl_rejects_tampered_payload_signature() -> None:
    session = FakeMslSession()
    client = MslClient.handshake(session, "https://netflix.test/manifest", "NFCDIE-03-TEST")
    payload_envelope = envelope(
        {
            "messageid": 1,
            "data": base64.b64encode(gzip.compress(json_bytes({"result": {}}))).decode(),
            "compressionalgo": "GZIP",
            "sequencenumber": 1,
            "endofmsg": True,
        },
        "NFCDIE-03-TEST_7",
    )
    tampered = json.dumps({"payload": base64.b64encode(payload_envelope.encode()).decode(), "signature": "invalid"})

    try:
        client.parse_response_with_header(signed_header() + tampered)
    except ValueError as error:
        assert str(error) == "Netflix MSL payload signature is invalid"
    else:
        raise AssertionError("tampered MSL response was accepted")


def test_msl_joins_payload_bytes_before_decoding_utf8() -> None:
    session = FakeMslSession()
    client = MslClient.handshake(session, "https://netflix.test/manifest", "NFCDIE-03-TEST")
    body = '{"result":{"title":"Café"}}'.encode()
    split = body.index("é".encode()) + 1
    payloads: list[str] = []
    for sequence, data in enumerate((body[:split], body[split:]), start=1):
        payload_envelope = envelope(
            {
                "messageid": 1,
                "data": base64.b64encode(data).decode(),
                "sequencenumber": sequence,
                "endofmsg": sequence == 2,
            },
            "NFCDIE-03-TEST_7",
        )
        payloads.append(
            json.dumps(
                {
                    "payload": base64.b64encode(payload_envelope.encode()).decode(),
                    "signature": signature(payload_envelope),
                }
            )
        )

    assert client.parse_response_with_header(signed_header() + "".join(payloads))[1] == {"title": "Café"}


def test_msl_header_with_only_an_empty_final_payload_returns_no_data() -> None:
    session = FakeMslSession()
    client = MslClient.handshake(session, "https://netflix.test/manifest", "NFCDIE-03-TEST")
    payload_envelope = envelope(
        {"messageid": 1, "data": "", "sequencenumber": 1, "endofmsg": True},
        "NFCDIE-03-TEST_7",
    )
    payload = json.dumps(
        {"payload": base64.b64encode(payload_envelope.encode()).decode(), "signature": signature(payload_envelope)}
    )

    assert client.parse_response_with_header(signed_header() + payload) == (json.loads(signed_header()), {})


def flip_first_byte(value: str) -> str:
    return chr(ord(value[0]) ^ 1) + value[1:]


def test_msl_rejects_header_with_tampered_headerdata() -> None:
    client = MslClient.handshake(FakeMslSession(), "https://netflix.test/manifest", "NFCDIE-03-TEST")
    header_envelope = envelope({"messageid": 1}, "NFCDIE-03-TEST_7")
    header = {
        "headerdata": base64.b64encode(flip_first_byte(header_envelope).encode()).decode(),
        "signature": signature(header_envelope),
    }

    with pytest.raises(ValueError, match="Netflix MSL header signature is invalid"):
        client.parse_response_with_header(json.dumps(header))


@pytest.mark.parametrize("bad_signature", [None, "", "not base64!", "AAAA"])
def test_msl_rejects_header_with_missing_or_wrong_signature(bad_signature: str | None) -> None:
    client = MslClient.handshake(FakeMslSession(), "https://netflix.test/manifest", "NFCDIE-03-TEST")
    header_envelope = envelope({"messageid": 1}, "NFCDIE-03-TEST_7")
    header: dict[str, object] = {"headerdata": base64.b64encode(header_envelope.encode()).decode()}
    if bad_signature is not None:
        header["signature"] = bad_signature

    with pytest.raises(ValueError, match="Netflix MSL header signature is invalid"):
        client.parse_response_with_header(json.dumps(header))


def test_msl_rejects_header_signed_over_the_base64_text() -> None:
    client = MslClient.handshake(FakeMslSession(), "https://netflix.test/manifest", "NFCDIE-03-TEST")
    header_envelope = envelope({"messageid": 1}, "NFCDIE-03-TEST_7")
    encoded = base64.b64encode(header_envelope.encode()).decode()
    header = {"headerdata": encoded, "signature": signature(encoded)}

    with pytest.raises(ValueError, match="Netflix MSL header signature is invalid"):
        client.parse_response_with_header(json.dumps(header))


def test_msl_error_response_is_raised_before_the_header_signature_check() -> None:
    client = MslClient.handshake(FakeMslSession(), "https://netflix.test/manifest", "NFCDIE-03-TEST")
    error_data = base64.b64encode(json_bytes({"errorcode": 4, "errormsg": "rejected"})).decode()

    with pytest.raises(MslError, match="rejected"):
        client.parse_response_with_header(json.dumps({"errordata": error_data, "signature": "unchecked"}))
