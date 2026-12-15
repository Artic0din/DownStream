"""Netflix Android-app session bootstrap and private session cache (the 1080p/UHD path).

Netflix caps the web/cookie MSL path at 540p. Authenticating like the Android
app — appboot cookie, WIDEVINE-scheme MSL handshake, then a VerifyLogin MSL
request with the account email/password — yields a useridtoken that unlocks
the playready-h264hpl40-dash (1080p) and Widevine L1 UHD HEVC profiles.

Recipe proven end-to-end on 2026-11-10 (manifest -> license -> content keys).
"""

from __future__ import annotations

import base64
import binascii
import gzip
import json
import math
import random
import time
import zlib
from dataclasses import dataclass
from typing import Protocol, cast
from urllib.parse import quote

from downstream.downloader.core.cacher import Cacher
from downstream.downloader.core.credential import Credential

from downstream.services._common.payloads import PayloadValidator, cookie_dict
from downstream.services._common.session_files import ActivityBridge, SessionStore

from .msl import (
    JsonObject,
    MslClient,
    MslKeys,
    WidevineCdm,
    compact_json,
    decrypt_envelope,
    require_https,
    require_object,
    require_string,
)

ANDROID_ESN_PREFIX = "NFANDROID1-PRV-P-"
ESN_RANDOM_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
CACHE_RENEWAL_HEADROOM_SECONDS = 10 * 3600

VERIFY_LOGIN_PARAMS: JsonObject = {
    "api": "33",
    "appType": "samurai",
    "appVer": "62902",
    "appVersion": "9.18.0",
    "chipset": "sm8150",
    "chipsetHardware": "qcom",
    "clientAppState": "FOREGROUND",
    "clientAppVersionState": "NORMAL",
    "countryIsoCode": "US",
    "ctgr": "phone",
    "dbg": "false",
    "deviceLocale": "en-US",
    "ffbc": "phone",
    "installType": "regular",
    "isAutomation": "false",
    "isConsumptionOnly": "true",
    "isNetflixPreloaded": "false",
    "isPlayBillingEnabled": "true",
    "isStubInSystemPartition": "false",
    "lackLocale": "false",
    "landingOrigin": "https://www.netflix.com",
    "memLevel": "HIGH",
    "method": "get",
    "mnf": "samsung",
    "netflixClientPlatform": "androidNative",
    "networkType": "wifi",
    "osBoard": "kona",
    "osDevice": "bloom",
    "osDisplay": "RP1A.200720.012",
    "path": '["signInVerify"]',
    "pathFormat": "hierarchical",
    "platform": "android",
    "preloadSignupRoValue": "",
    "progressive": "false",
    "qlty": "hd",
    "recaptchaResponseTime": 445,
    "recaptchaResponseToken": "",
    "responseFormat": "json",
    "roBspVer": "RP1A.200720.012",
    "sid": "7176",
    "store": "google",
}


class HttpSession(Protocol):
    cookies: object

    def get(self, url: str, **kwargs: object) -> object: ...

    def post(self, url: str, **kwargs: object) -> object: ...


def has_android_cdm(cdm: object) -> bool:
    """Return True when the loaded Widevine CDM identifies as an Android device."""
    return str(getattr(cdm, "device_type", "")).endswith("ANDROID")


def build_esn(system_id: int, device_model: str) -> str:
    """Build an Android phone ESN embedding the CDM's system ID.

    The system ID segment must match the Widevine device used for the MSL
    handshake, or Netflix rejects the key exchange.
    """
    suffix = "".join(random.choice(ESN_RANDOM_ALPHABET) for _ in range(64))
    return f"{ANDROID_ESN_PREFIX}SAMSU{device_model}-{system_id}-{suffix}"


def mastertoken_renewal_window(master_token: JsonObject) -> int:
    tokendata = require_object(
        json.loads(base64.b64decode(require_string(master_token.get("tokendata"), "master token data"))),
        "master token data",
    )
    renewal_window = tokendata.get("renewalwindow")
    if isinstance(renewal_window, bool) or not isinstance(renewal_window, int):
        raise ValueError("Netflix MSL returned an invalid master token renewal window")
    return renewal_window


def _android_cache_checksum(payload: JsonObject) -> int:
    encoded = json.dumps(payload, separators=(",", ":"), sort_keys=True)
    return zlib.crc32(encoded.encode("utf8"))


def _android_master_token(data: object) -> object:
    keys = data.get("keys") if isinstance(data, dict) else None
    return keys.get("master_token") if isinstance(keys, dict) else None


def android_cache_entry(service_tag: str, credential: Credential, cdm: object) -> Cacher:
    """Return the Cacher entry scoped to the account hash and Widevine system ID."""
    system_id = getattr(cdm, "system_id", None)
    if isinstance(system_id, bool) or not isinstance(system_id, int):
        raise ValueError("Netflix Android session caching requires a Widevine system ID")
    return Cacher(service_tag, f"android_session_{credential.sha1}_{system_id}")


def read_android_cache(cached: Cacher) -> object | None:
    """Read and checksum-verify a private Android session file, recovering legacy jsonpickle caches."""
    state = SessionStore.for_path(cached.path, provider="NF", recover_corrupt=True).read(from_disk=True)
    if state is None:
        return None
    version = state.get("version")
    expires_at = state.get("expires_at")
    checksum = state.get("crc32")
    expiration_value = state.get("expiration")
    if (
        version != cached.version
        or isinstance(expires_at, bool)
        or not isinstance(expires_at, (int, float))
        or (isinstance(expires_at, float) and not math.isfinite(expires_at))
        or isinstance(checksum, bool)
        or not isinstance(checksum, int)
        or (expiration_value is not None and not isinstance(expiration_value, dict))
    ):
        return None
    payload: JsonObject = {
        "data": state.get("data"),
        "expiration": expiration_value,
        "expires_at": expires_at,
        "version": version,
    }
    if _android_cache_checksum(payload) != checksum:
        # Legacy Cacher checksummed jsonpickle's spaced JSON, including its reference markers.
        if zlib.crc32(json.dumps(payload).encode("utf8")) != checksum:
            return None
        data = payload["data"]
        if isinstance(data, dict):
            keys = data.get("keys")
            user_auth = data.get("user_auth")
            authdata = user_auth.get("authdata") if isinstance(user_auth, dict) else None
            reference = authdata.get("mastertoken") if isinstance(authdata, dict) else None
            if isinstance(reference, dict) and "py/id" in reference:
                # cache_data aliases this one dictionary; restore only that known reference.
                master_token = keys.get("master_token") if isinstance(keys, dict) else None
                reference_id = reference.get("py/id")
                if (
                    set(reference) != {"py/id"}
                    or isinstance(reference_id, bool)
                    or not isinstance(reference_id, int)
                    or not isinstance(master_token, dict)
                ):
                    return None
                payload["data"] = {
                    **data,
                    "user_auth": {
                        **user_auth,
                        "authdata": {**authdata, "mastertoken": master_token},
                    },
                }
    if expires_at <= time.time():
        return None
    return payload["data"] or None


def write_android_cache(cached: Cacher, data: object, expiration: object) -> None:
    """Persist an Android session file with CRC32 verification and strict 0600 ownership."""
    session_store = SessionStore.for_path(cached.path, provider="NF", recover_corrupt=True)
    expires = cached.resolve_datetime(expiration)
    payload: JsonObject = {
        "data": data,
        "expiration": None,
        "expires_at": expires.timestamp(),
        "version": cached.version,
    }
    payload["crc32"] = _android_cache_checksum(payload)
    session_store.write(payload, strict=True)
    cached.data = data
    cached.expiration = expires


def load_or_bootstrap_android_session(
    *,
    session: HttpSession,
    cdm: WidevineCdm,
    config: JsonObject,
    service_tag: str,
    credential: Credential,
    bridge: ActivityBridge | None = None,
    rejected: JsonObject | None = None,
) -> tuple[AndroidSession, bool]:
    """Restore or bootstrap an Android session under its private file lock.

    Returns ``(android_session, restored)`` where ``restored`` is True when an
    existing cached session was reused (including a replacement saved by a peer).
    """
    if not has_android_cdm(cdm):
        raise ValueError("Netflix credentials login requires an Android Widevine CDM (Android phone L3 WVD)")
    cached = android_cache_entry(service_tag, credential, cdm)
    store = SessionStore.for_path(cached.path, provider="NF", bridge=bridge, recover_corrupt=True)
    with store.lock() as path:
        assert path is not None
        cached_data = read_android_cache(cached)
        # A different master token means a peer job already replaced the rejected session.
        if rejected is not None and _android_master_token(cached_data) == _android_master_token(rejected):
            path.unlink(missing_ok=True)
            cached_data = None
        if cached_data is not None:
            restored_session = AndroidSession.from_cache(session, cached_data)
            if restored_session is not None:
                return restored_session, True
        bootstrapped = AndroidSession.bootstrap(
            session=session,
            cdm=cdm,
            config=config,
            username=credential.username,
            password=credential.password,
        )
        write_android_cache(cached, bootstrapped.cache_data(), bootstrapped.expires)
        return bootstrapped, False


class AndroidMslClient(MslClient):
    """MSL client speaking the Android app's two-chunk payload framing."""

    def _payload_segments(self, application_data: JsonObject, message_id: int | None = None) -> list[str]:
        target_message_id = self.message_id if message_id is None else message_id
        compressed = base64.b64encode(gzip.compress(compact_json(application_data).encode())).decode()
        segments = []
        for sequence, data, end_of_message in (
            (1, compressed, None),
            (2, "", True),
        ):
            chunk: JsonObject = {
                "messageid": target_message_id,
                "data": data,
                "sequencenumber": sequence,
            }
            if data:
                chunk["compressionalgo"] = "GZIP"
            if end_of_message:
                chunk["endofmsg"] = True
            envelope = self._encrypt(compact_json(chunk))
            segments.append(
                compact_json(
                    {
                        "payload": base64.b64encode(envelope.encode()).decode(),
                        "signature": self._sign(envelope),
                    }
                )
            )
        return segments


@dataclass
class AndroidSession:
    msl: MslClient
    esn: str
    user_auth: JsonObject
    expires: float

    @classmethod
    def from_cache(cls, session: HttpSession, data: object) -> AndroidSession | None:
        try:
            state = require_object(data, "stored Android session")
            keys = require_object(state.get("keys"), "stored Android session keys")
            master_token = require_object(keys.get("master_token"), "stored Android master token")
            renewal_window = mastertoken_renewal_window(master_token)
            if renewal_window - time.time() < CACHE_RENEWAL_HEADROOM_SECONDS:
                return None
            msl_keys = MslKeys(
                encryption=base64.b64decode(require_string(keys.get("encryption"), "stored encryption key")),
                signing=base64.b64decode(require_string(keys.get("signing"), "stored signing key")),
                master_token=master_token,
            )
            message_id = state.get("message_id")
            msl = AndroidMslClient(
                session=session,
                sender=require_string(state.get("esn"), "stored Android ESN"),
                keys=msl_keys,
                message_id=(
                    message_id
                    if isinstance(message_id, int) and not isinstance(message_id, bool)
                    else random.randint(0, 2**52)
                ),
            )
            return cls(
                msl=msl,
                esn=require_string(state.get("esn"), "stored Android ESN"),
                user_auth=require_object(state.get("user_auth"), "stored Android user auth"),
                expires=float(renewal_window - CACHE_RENEWAL_HEADROOM_SECONDS),
            )
        except (ValueError, TypeError, KeyError, json.JSONDecodeError, binascii.Error):
            return None

    def cache_data(self) -> JsonObject:
        return {
            "esn": self.esn,
            "keys": {
                "encryption": base64.b64encode(self.msl.keys.encryption).decode(),
                "signing": base64.b64encode(self.msl.keys.signing).decode(),
                "master_token": self.msl.keys.master_token,
            },
            "user_auth": self.user_auth,
            "message_id": self.msl.message_id,
        }

    @classmethod
    def bootstrap(
        cls,
        *,
        session: HttpSession,
        cdm: WidevineCdm,
        config: JsonObject,
        username: str,
        password: str,
    ) -> AndroidSession:
        endpoints = require_object(config.get("endpoints"), "endpoint configuration")
        appboot, handshake, verify = (
            _require_netflix_host(require_https(require_string(endpoints.get(name), label), name), name)
            for name, label in (
                ("android_appboot", "Android appboot endpoint"),
                ("android_handshake", "Android handshake endpoint"),
                ("android_verify", "Android verify endpoint"),
            )
        )
        android = require_object(config.get("android"), "Android configuration")
        user_agent = require_string(android.get("user_agent"), "Android user agent")
        app_version = require_string(android.get("app_version"), "Android app version")
        device_model = require_string(android.get("device_model"), "Android device model")
        system_id = getattr(cdm, "system_id", None)
        if isinstance(system_id, bool) or not isinstance(system_id, int):
            raise ValueError("Netflix Android login requires a Widevine CDM with a system ID")
        esn = build_esn(system_id, device_model)

        session.headers.update({"User-Agent": user_agent, "Accept": "*/*"})
        session.get("https://www.netflix.com/", timeout=30)

        appboot_response = session.post(
            appboot,
            params={"keyVersion": "1"},
            headers={
                "X-Netflix.Request.Client.Context": '{"appView":"unknown","appState":"foreground"}',
                "Content-Type": "application/x-www-form-urlencoded",
                "User-Agent": user_agent,
            },
            timeout=30,
        )
        # appboot always answers 400 MSL_PARSE_ERROR for this request; it only
        # exists to mint the nfvdid cookie the handshake needs.
        if appboot_response.status_code not in (200, 400):
            raise ValueError(f"Netflix appboot failed with HTTP {appboot_response.status_code}")
        nfvdid = _cookie_value(session, "nfvdid")
        if not nfvdid:
            raise ValueError("Netflix appboot did not return the nfvdid cookie")

        handshake_headers = _handshake_headers(esn, user_agent, app_version, device_model)
        msl = AndroidMslClient.widevine_handshake(
            session,
            handshake,
            esn,
            cdm,
            headers=handshake_headers,
        )

        session.get("https://www.netflix.com/login", timeout=30)
        flwssn = _cookie_value(session, "flwssn")
        if not flwssn:
            raise ValueError("Netflix did not return the flwssn cookie")

        cookie_values = _cookie_dict(session)
        verify_params: JsonObject = {
            **VERIFY_LOGIN_PARAMS,
            "devmod": f"samsung_{device_model}",
            "mId": f"SAMSU{device_model}",
            "model": device_model,
            "flwssn": flwssn,
            "netflixId": cookie_values.get("NetflixId", ""),
            "secureNetflixId": cookie_values.get("SecureNetflixId", ""),
            "userLoginId": username,
            "password": password,
        }
        verify_headers = {
            "X-Netflix.Request.NqTracking": "VerifyLoginMslRequest",
            "X-Netflix.Client.Request.Name": "VerifyLoginMslRequest",
            "X-Netflix.Request.Client.Context": '{"appState":"foreground"}',
            "X-Netflix-Esn": esn,
            "X-Netflix.EsnPrefix": ANDROID_ESN_PREFIX,
            "X-Netflix.msl-header-friendly-client": "true",
            "content-encoding": "msl_v1",
        }
        header, payload = msl.request_with_header(
            verify,
            params=verify_params,
            application_data={},
            user_auth=None,
            headers=verify_headers,
        )
        error_code = _verify_error_code(payload)
        if error_code is not None:
            if error_code == "incorrect_password":
                raise PermissionError("Netflix rejected the account password")
            raise ValueError(f"Netflix login failed: {error_code}")
        useridtoken = _decrypt_useridtoken(header, msl.keys.encryption)
        user_auth = {
            "scheme": "USER_ID_TOKEN",
            "authdata": {
                "useridtoken": {
                    "tokendata": require_string(useridtoken.get("tokendata"), "user ID token data"),
                    "signature": require_string(useridtoken.get("signature"), "user ID token signature"),
                },
                "mastertoken": msl.keys.master_token,
            },
        }
        renewal_window = mastertoken_renewal_window(msl.keys.master_token)
        return cls(
            msl=msl,
            esn=esn,
            user_auth=user_auth,
            expires=float(renewal_window - CACHE_RENEWAL_HEADROOM_SECONDS),
        )


_PAYLOAD = PayloadValidator("Netflix")


def _require_netflix_host(endpoint: str, name: str) -> str:
    # These endpoints receive the account password and cookies.
    return _PAYLOAD.https_url(
        endpoint,
        name,
        domains=("netflix.com",),
        message=f"Netflix {name} endpoint must be on netflix.com",
    )


def _cookie_value(session: HttpSession, name: str) -> str:
    value = _cookie_dict(session).get(name)
    return value if isinstance(value, str) else ""


def _cookie_dict(session: HttpSession) -> dict[str, str]:
    cookies = getattr(session, "cookies", None)
    if cookies is None or not hasattr(cookies, "__iter__"):
        return {}
    return cookie_dict(cookies, domains=("netflix.com",))


def _handshake_headers(esn: str, user_agent: str, app_version: str, device_model: str) -> dict[str, str]:
    request_id = "".join(random.choice("0123456789abcdef") for _ in range(32))
    return {
        "Accept": "*/*",
        "Accept-Encoding": "gzip, deflate, br",
        "Accept-Language": "en-US,en",
        "Content-Encoding": "msl_v1",
        "Content-Type": "application/json",
        "User-Agent": user_agent,
        "X-DeviceModel": quote(device_model, safe=""),
        "x-netflix.androidapi": "35",
        "x-netflix.appver": app_version,
        "x-netflix.client.request.name": "getProxyEsn",
        "x-netflix.clienttype": "samurai",
        "x-netflix.context.app-version": app_version,
        "x-netflix.context.form-factor": "phone",
        "x-netflix.context.locales": "en-US",
        "x-netflix.context.os-version": "35",
        "x-netflix.context.ui-flavor": "android",
        "x-netflix.deviceformfactor": "PHONE",
        "x-netflix.devicememorylevel": "HIGH",
        "x-netflix.esnprefix": ANDROID_ESN_PREFIX,
        "x-netflix.request.attempt": "1",
        "x-netflix.request.client.context": '{"appView":"unknown","appState":"foreground"}',
        "x-netflix.request.client.languages": "en-US",
        "x-netflix.request.client.timezoneid": "America/New_York",
        "x-netflix.request.id": request_id,
        "x-netflix.request.routing": '{"path":"\\/nq\\/android\\/playback\\/~1.0.0\\/router"}',
        "x-netflix.request.uuid": "-".join(
            "".join(random.choice("0123456789abcdef") for _ in range(length)) for length in (8, 4, 4, 4, 12)
        ),
        "x-netflix.zuul.brotli.allowed": "true",
    }


def _verify_error_code(payload: object) -> str | None:
    if not isinstance(payload, dict):
        return None
    fields = payload.get("jsonGraph", {})
    if not isinstance(fields, dict):
        return None
    sign_in = fields.get("signInVerify", {})
    if not isinstance(sign_in, dict):
        return None
    value = sign_in.get("value", {})
    if not isinstance(value, dict):
        return None
    field_map = value.get("fields", {})
    if not isinstance(field_map, dict):
        return None
    error = field_map.get("errorCode")
    if isinstance(error, dict) and isinstance(error.get("value"), str):
        return error["value"]
    return None


def _decrypt_useridtoken(header: JsonObject, encryption_key: bytes) -> JsonObject:
    header_data = header.get("headerdata")
    if not isinstance(header_data, str) or not header_data:
        raise ValueError("Netflix login response did not include an encrypted header")
    plaintext = decrypt_envelope(base64.b64decode(header_data).decode(), encryption_key)
    decrypted = require_object(json.loads(plaintext), "login response header")
    useridtoken = decrypted.get("useridtoken")
    if not isinstance(useridtoken, dict) or not useridtoken:
        raise ValueError("Netflix login did not return a user ID token")
    return cast(JsonObject, useridtoken)
