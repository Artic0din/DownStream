"""Tests for the Netflix Android-app session path (1080p-capable).

The cookie/web path is capped at 540p by Netflix. The Android path
(appboot + WIDEVINE MSL handshake + VerifyLogin) unlocks hpl40 1080p.
"""

from __future__ import annotations

import base64
import gzip
import hmac
import json
import logging
import time
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from typing import NamedTuple
from unittest.mock import patch
from uuid import UUID

import requests
import yaml

import pytest
from downstream.services._common.retry_log_filter import FILTER_NAME
from Cryptodome.Cipher import AES
from Cryptodome.Util.Padding import pad
from langcodes import Language
from pywidevine.pssh import PSSH
from requests.cookies import RequestsCookieJar

from downstream.services.NF import NF
from downstream.services.NF.android import AndroidSession, build_esn, read_android_cache, write_android_cache
from downstream.services.NF.msl import MslClient, MslError
from downstream.services.NF.playback import AndroidPlayback, WebPlayback
from downstream.downloader.core.authentication import AuthenticationObservation, AuthenticationState
from downstream.downloader.core.cacher import Cacher
from downstream.downloader.core.config import config as downstream_config
from downstream.downloader.core.credential import Credential
from downstream.downloader.core.service import TrackRequest
from downstream.downloader.core.tracks import Audio, Video


def compact_json(value: object) -> str:
    return json.dumps(value, separators=(",", ":"))


class FakePostResponse:
    def __init__(self, text: str = "", status_code: int = 200) -> None:
        self.text = text
        self.status_code = status_code
        self.headers: dict[str, str] = {}

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise ValueError(f"HTTP {self.status_code}")


class FakeKey(NamedTuple):
    type: str
    permissions: list[str]
    kid: bytes
    key: bytes


class FakeAndroidCdm:
    is_playready = False
    device_type = "ANDROID"
    system_id = 12063

    def __init__(self) -> None:
        self.closed_sessions: list[bytes] = []
        self.challenges: list[UUID] = []
        self.parsed_licenses: list[bytes] = []

    def open(self) -> bytes:
        return b"msl-session"

    def get_license_challenge(
        self,
        session_id: bytes,
        pssh: PSSH,
        license_type: str = "STREAMING",
        privacy_mode: bool = True,
    ) -> bytes:
        assert session_id == b"msl-session"
        self.challenges.append(pssh.system_id)
        return b"wv-challenge"

    def parse_license(self, session_id: bytes, license_message: bytes) -> None:
        assert session_id == b"msl-session"
        self.parsed_licenses.append(license_message)

    def get_keys(self, session_id: bytes) -> list[FakeKey]:
        assert session_id == b"msl-session"
        return [
            FakeKey("OPERATOR_SESSION", ["AllowEncrypt", "AllowDecrypt"], b"\x01" * 16, b"E" * 16),
            FakeKey("OPERATOR_SESSION", ["AllowSign", "AllowSignatureVerify"], b"\x02" * 16, b"S" * 32),
            FakeKey("CONTENT", [], b"\x03" * 16, b"C" * 16),
        ]

    def close(self, session_id: bytes) -> None:
        self.closed_sessions.append(session_id)


def mastertoken(renewal_offset: int = 48 * 3600) -> dict[str, object]:
    tokendata = {"sequencenumber": 1, "renewalwindow": int(time.time()) + renewal_offset}
    return {
        "tokendata": base64.b64encode(compact_json(tokendata).encode()).decode(),
        "signature": "signature",
    }


def handshake_response() -> str:
    header = {
        "headerdata": base64.b64encode(
            compact_json(
                {
                    "keyresponsedata": {
                        "scheme": "WIDEVINE",
                        "keydata": {
                            "cdmkeyresponse": base64.b64encode(b"cdm-key-response").decode(),
                            "encryptionkeyid": base64.b64encode(b"\x01" * 16).decode(),
                            "hmackeyid": base64.b64encode(b"\x02" * 16).decode(),
                        },
                        "mastertoken": mastertoken(),
                    }
                }
            ).encode()
        ).decode(),
        "signature": "",
    }
    payload = {
        "payload": base64.b64encode(b"{}").decode(),
        "signature": "",
    }
    return compact_json(header) + compact_json(payload)


class FakeHttpSession:
    def __init__(self) -> None:
        self.cookies = RequestsCookieJar()
        self.headers: dict[str, str] = {}
        self.posts: list[tuple[str, dict[str, object]]] = []
        self.post_responses: list[FakePostResponse] = []

    def post(self, url: str, **kwargs: object) -> FakePostResponse:
        self.posts.append((url, kwargs))
        return self.post_responses.pop(0)


def test_build_esn_uses_android_phone_shape_with_device_system_id() -> None:
    esn = build_esn(12063, "SM-F711N")

    prefix, _, suffix = esn.partition("-12063-")
    assert prefix == "NFANDROID1-PRV-P-SAMSUSM-F711N"
    assert len(suffix) == 64
    assert all(char in "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789" for char in suffix)


def test_widevine_handshake_posts_cdm_challenge_and_extracts_operator_session_keys() -> None:
    session = FakeHttpSession()
    session.post_responses.append(FakePostResponse(handshake_response()))
    cdm = FakeAndroidCdm()

    client = MslClient.widevine_handshake(session, "https://netflix.test/android-handshake", "ESN-TEST", cdm)

    assert client.keys.encryption == b"E" * 16
    assert client.keys.signing == b"S" * 32
    assert client.keys.master_token["tokendata"] == mastertoken()["tokendata"]
    assert cdm.parsed_licenses == [base64.b64encode(b"cdm-key-response").decode()]
    assert cdm.closed_sessions == [b"msl-session"]

    url, kwargs = session.posts[0]
    assert url == "https://netflix.test/android-handshake"
    body = str(kwargs["data"])
    header = json.loads(body[: body.index("}{") + 1])
    header_data = json.loads(base64.b64decode(header["headerdata"]))
    key_request = header_data["keyrequestdata"][0]
    assert key_request["scheme"] == "WIDEVINE"
    assert base64.b64decode(key_request["keydata"]["keyrequest"]) == b"wv-challenge"
    assert header["entityauthdata"] == {"scheme": "NONE", "authdata": {"identity": "ESN-TEST"}}
    # Android handshake challenges use a bare Widevine PSSH, not a manifest PSSH.
    assert cdm.challenges == [PSSH.SystemId.Widevine]


def test_android_session_cache_roundtrip_and_expiry() -> None:
    data = {
        "esn": "NFANDROID1-PRV-P-SAMSUSM-F711N-12063-TEST",
        "keys": {
            "encryption": base64.b64encode(b"E" * 16).decode(),
            "signing": base64.b64encode(b"S" * 32).decode(),
            "master_token": mastertoken(),
        },
        "user_auth": {"scheme": "USER_ID_TOKEN", "authdata": {"useridtoken": {"tokendata": "t", "signature": "s"}}},
        "message_id": 42,
    }

    restored = AndroidSession.from_cache(FakeHttpSession(), data)

    assert restored is not None
    assert restored.esn == data["esn"]
    assert restored.user_auth == data["user_auth"]
    assert restored.msl.keys.encryption == b"E" * 16
    assert restored.msl.keys.signing == b"S" * 32
    assert restored.msl.message_id == 42

    stale = dict(data)
    stale["keys"] = {**data["keys"], "master_token": mastertoken(renewal_offset=3600)}
    assert AndroidSession.from_cache(FakeHttpSession(), stale) is None


def android_config() -> dict[str, object]:
    return {
        "certificate": "public-netflix-certificate",
        "endpoints": {
            "metadata": "https://netflix.test/metadata",
            "manifest": "https://netflix.test/manifest",
            "license": "https://netflix.test/license",
            "android_appboot": "https://appboot.netflix.com/appboot/NFANDROID1-PRV-P-",
            "android_handshake": "https://android.netflix.com/android-handshake",
            "android_verify": "https://android.netflix.com/verify",
        },
        "android": {
            "user_agent": "com.netflix.mediaclient/63988 (Linux; U; Android 15; en_US; SM-F711N)",
            "app_version": "9.60.0",
            "device_model": "SM-F711N",
        },
        "profiles": {
            "video": ["playready-h264bpl30-dash", "playready-h264hpl40-dash"],
            "video_sd": ["playready-h264bpl30-dash", "playready-h264hpl31-dash"],
            "video_hd": ["playready-h264hpl40-dash"],
            "video_uhd": [
                "hevc-main10-L30-dash-cenc",
                "hevc-main10-L31-dash-cenc",
                "hevc-main10-L40-dash-cenc",
                "hevc-main10-L41-dash-cenc",
                "hevc-main10-L50-dash-cenc",
                "hevc-main10-L51-dash-cenc",
                "hevc-main10-L30-dash-cenc-prk",
                "hevc-main10-L31-dash-cenc-prk",
                "hevc-main10-L40-dash-cenc-prk",
                "hevc-main10-L41-dash-cenc-prk",
                "hevc-main10-L50-dash-cenc-prk",
                "hevc-main10-L51-dash-cenc-prk",
                "hevc-main10-L30-dash-cenc-prk-do",
                "hevc-main10-L31-dash-cenc-prk-do",
                "hevc-main10-L40-dash-cenc-prk-do",
                "hevc-main10-L41-dash-cenc-prk-do",
                "hevc-main10-L50-dash-cenc-prk-do",
                "hevc-main10-L51-dash-cenc-prk-do",
            ],
            "audio": ["heaac-2-dash", "ddplus-5.1-dash"],
            "subtitles": ["webvtt-lssdh-ios8"],
        },
    }


class FakeAndroidMsl:
    def __init__(self, *results: object) -> None:
        self.results = list(results)
        self.calls: list[tuple[str, dict[str, object], dict[str, object], dict[str, object]]] = []
        self.keys = type(
            "Keys",
            (),
            {"encryption": b"E" * 16, "signing": b"S" * 32, "master_token": mastertoken()},
        )()
        self.message_id = 1

    def request(
        self,
        endpoint: str,
        *,
        params: dict[str, object],
        application_data: dict[str, object],
        user_auth: dict[str, object],
    ) -> object:
        self.calls.append((endpoint, params, application_data, user_auth))
        result = self.results.pop(0)
        if isinstance(result, BaseException):
            raise result
        return result


def make_android_service(*msl_results: object) -> NF:
    service = object.__new__(NF)
    service.title = "80057281"
    service.session = FakeHttpSession()
    service.config = android_config()
    service.ctx = SimpleNamespace(obj=SimpleNamespace(cdm=FakeAndroidCdm()))
    service.log = logging.getLogger("NF")
    service.cache = type("Cache", (), {"service_tag": "NF"})()
    service._fallback_credential = None
    service.track_request = TrackRequest()
    android = AndroidSession(
        msl=FakeAndroidMsl(*msl_results),
        esn="NFANDROID1-PRV-P-SAMSUSM-F711N-12063-TEST",
        user_auth={"scheme": "USER_ID_TOKEN", "authdata": {"useridtoken": {}, "mastertoken": {}}},
        expires=time.time() + 3600,
    )
    service._playback = AndroidPlayback(
        android=android,
        cdm=service.cdm,
        config=service.config,
        log=service.log,
    )
    return service


def test_authenticate_with_credentials_bootstraps_android_session(
    authentication_observations: list[object],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(downstream_config.directories, "cache", tmp_path)
    service = make_android_service()
    service.observe_authentication = authentication_observations.append
    service._playback = None
    service.cache = Cacher("NF")
    credential = Credential("user@test.com", "secret")
    bootstrapped = AndroidSession(
        msl=FakeAndroidMsl(),
        esn="NFANDROID1-PRV-P-SAMSUSM-F711N-12063-NEW",
        user_auth={"scheme": "USER_ID_TOKEN", "authdata": {"useridtoken": {"tokendata": "t", "signature": "s"}}},
        expires=time.time() + 3600,
    )

    with patch("downstream.services.NF.android.AndroidSession.bootstrap", return_value=bootstrapped) as bootstrap:
        service.authenticate(None, credential)

    assert isinstance(service._playback, AndroidPlayback)
    assert service._playback.android is bootstrapped
    assert service._playback.track_request is service.track_request
    assert service._playback.android.user_auth["scheme"] == "USER_ID_TOKEN"
    bootstrap.assert_called_once()
    assert bootstrap.call_args.kwargs["username"] == "user@test.com"
    assert bootstrap.call_args.kwargs["password"] == "secret"
    assert read_android_cache(Cacher("NF", f"android_session_{credential.sha1}_12063")) == bootstrapped.cache_data()
    assert [item.state.value for item in authentication_observations] == ["ready", "authenticated"]


def test_authenticate_with_credentials_restores_valid_cache(
    authentication_observations: list[object],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(downstream_config.directories, "cache", tmp_path)
    credential = Credential("user@test.com", "secret")
    cache_data = {
        "esn": "NFANDROID1-PRV-P-SAMSUSM-F711N-12063-CACHED",
        "keys": {
            "encryption": base64.b64encode(b"E" * 16).decode(),
            "signing": base64.b64encode(b"S" * 32).decode(),
            "master_token": mastertoken(),
        },
        "user_auth": {"scheme": "USER_ID_TOKEN", "authdata": {"useridtoken": {"tokendata": "t", "signature": "s"}}},
        "message_id": 7,
    }
    service = make_android_service()
    service.observe_authentication = authentication_observations.append
    service._playback = None
    service.cache = Cacher("NF")
    write_android_cache(Cacher("NF", f"android_session_{credential.sha1}_12063"), cache_data, 3600)

    with patch("downstream.services.NF.android.AndroidSession.bootstrap") as bootstrap:
        service.authenticate(None, credential)

    bootstrap.assert_not_called()
    assert [item.state.value for item in authentication_observations] == [
        "ready",
        "session_present",
        "authenticated",
    ]
    assert isinstance(service._playback, AndroidPlayback)
    assert service._playback.android.esn.endswith("-CACHED")
    assert service._playback.android.user_auth["scheme"] == "USER_ID_TOKEN"


DEFAULT_ANDROID_KEY_ID = UUID("00000000-03d2-6749-0000-000000000000")


def android_manifest(
    resolution: tuple[int, int],
    license_href: str,
    downloadable_id: str,
    key_id: UUID = DEFAULT_ANDROID_KEY_ID,
    content_profile: str = "playready-h264hpl40-dash",
) -> dict[str, object]:
    pssh = PSSH.new(system_id=UUID("edef8ba9-79d6-4ace-a3c8-27dcd51d21ed"), key_ids=[key_id])
    return {
        "links": {"license": {"href": license_href}},
        "video_tracks": [
            {
                "drmHeader": {"bytes": pssh.dumps()},
                "streams": [
                    {
                        "downloadable_id": downloadable_id,
                        "urls": [{"url": "https://cdn.test/video.mp4"}],
                        "content_profile": content_profile,
                        "bitrate": 5000,
                        "res_w": resolution[0],
                        "res_h": resolution[1],
                        "drmHeaderId": key_id.hex,
                    }
                ],
            }
        ],
        "audio_tracks": [
            {
                "language": "en",
                "languageDescription": "English [Original]",
                "rawTrackType": "primary",
                "streams": [
                    {
                        "downloadable_id": "audio-1",
                        "urls": [{"url": "https://cdn.test/audio.mp4"}],
                        "content_profile": "ddplus-5.1-dash",
                        "bitrate": 640,
                        "channels": "5.1",
                    }
                ],
            }
        ],
        "timedtexttracks": [],
    }


def restored_then_rejected_service(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fresh_msl: FakeAndroidMsl
) -> tuple[NF, Credential, Cacher, list[bool]]:
    monkeypatch.setattr(downstream_config.directories, "cache", tmp_path)
    credential = Credential("user@test.com", "secret")
    cached = Cacher("NF", f"android_session_{credential.sha1}_12063")
    restored_msl = FakeAndroidMsl(MslError("User session rejected", response_code=4))
    restored_msl.keys.master_token = {"tokendata": "c2F2ZWQ=", "signature": "saved"}
    write_android_cache(cached, {"keys": {"master_token": restored_msl.keys.master_token}}, 3600)
    service = make_android_service()
    service.observe_authentication = lambda _observation: None
    service._playback = None
    service.cache = Cacher("NF")
    restored = AndroidSession(
        msl=restored_msl,
        esn="NFANDROID1-PRV-P-SAMSUSM-F711N-12063-SAVED",
        user_auth={"scheme": "USER_ID_TOKEN", "authdata": {"useridtoken": {}, "mastertoken": {}}},
        expires=time.time() + 3600,
    )
    fresh = AndroidSession(
        msl=fresh_msl,
        esn="NFANDROID1-PRV-P-SAMSUSM-F711N-12063-FRESH",
        user_auth={"scheme": "USER_ID_TOKEN", "authdata": {"useridtoken": {}, "mastertoken": {}}},
        expires=time.time() + 3600,
    )
    saved_file_existed_at_login: list[bool] = []

    def bootstrap(**_kwargs: object) -> AndroidSession:
        saved_file_existed_at_login.append(cached.path.exists())
        return fresh

    monkeypatch.setattr(AndroidSession, "from_cache", lambda *_args: restored)
    monkeypatch.setattr(AndroidSession, "bootstrap", bootstrap)
    service.authenticate(None, credential)
    return service, credential, cached, saved_file_existed_at_login


def test_rejected_saved_android_session_logs_in_again_once(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    sd = android_manifest((1280, 720), "https://netflix.test/license/sd", "video-sd")
    hd = android_manifest((1920, 1080), "https://netflix.test/license/hd", "video-hd")
    service, _credential, cached, saved_file_existed_at_login = restored_then_rejected_service(
        monkeypatch, tmp_path, FakeAndroidMsl(sd, hd)
    )
    observations: list[AuthenticationObservation] = []
    service.observe_authentication = observations.append
    title = type("Title", (), {"data": {"episodeId": 80123456}, "language": None, "id": 80123456})()

    tracks = service.get_tracks(title)

    assert sorted(video.height for video in tracks.videos) == [720, 1080]
    assert [(item.state, item.method) for item in observations] == [
        (AuthenticationState.SESSION_REJECTED, "credentials"),
        (AuthenticationState.REPAIRING, "credentials"),
        (AuthenticationState.AUTHENTICATED, "credentials"),
    ]
    assert saved_file_existed_at_login == [False]
    assert isinstance(service._playback, AndroidPlayback)
    assert service._playback.android.esn.endswith("-FRESH")
    assert read_android_cache(cached)["esn"].endswith("-FRESH")


def test_cookie_fallback_replaces_a_restored_android_session_netflix_rejects(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # #474: the fallback restored the saved session, saw it rejected too, and kept the cache file for the next run.
    sd = android_manifest((1280, 720), "https://netflix.test/license/sd", "video-sd")
    hd = android_manifest((1920, 1080), "https://netflix.test/license/hd", "video-hd")
    service, credential, cached, saved_file_existed_at_login = restored_then_rejected_service(
        monkeypatch, tmp_path, FakeAndroidMsl(sd, hd)
    )
    # Back to a run that signed in with browser cookies and keeps the credential as its fallback.
    service._fallback_credential = credential
    service._playback = WebPlayback(
        msl=FakeAndroidMsl(MslError("Browser session rejected", response_code=4)),
        esn="NFCDIE-03-TEST",
        manifest_challenge="challenge",
        user_auth={"scheme": "NETFLIXID", "authdata": {}},
        config=service.config,
    )
    title = type("Title", (), {"data": {"episodeId": 80123456}, "language": None, "id": 80123456})()

    tracks = service.get_tracks(title)

    assert sorted(video.height for video in tracks.videos) == [720, 1080]
    assert saved_file_existed_at_login == [False]
    assert isinstance(service._playback, AndroidPlayback)
    assert service._playback.android.esn.endswith("-FRESH")
    assert read_android_cache(cached)["esn"].endswith("-FRESH")


def test_rejected_android_session_adopts_the_session_a_peer_job_saved(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    sd = android_manifest((1280, 720), "https://netflix.test/license/sd", "video-sd")
    hd = android_manifest((1920, 1080), "https://netflix.test/license/hd", "video-hd")
    service, _credential, cached, saved_file_existed_at_login = restored_then_rejected_service(
        monkeypatch, tmp_path, FakeAndroidMsl()
    )
    peer = AndroidSession(
        msl=FakeAndroidMsl(sd, hd),
        esn="NFANDROID1-PRV-P-SAMSUSM-F711N-12063-PEER",
        user_auth={"scheme": "USER_ID_TOKEN", "authdata": {"useridtoken": {}, "mastertoken": {}}},
        expires=time.time() + 3600,
    )
    peer_data = {"keys": {"master_token": {"tokendata": "cGVlcg==", "signature": "peer"}}}
    # Another job restored the same session, saw it rejected, and saved its repair first.
    write_android_cache(cached, peer_data, 3600)
    monkeypatch.setattr(AndroidSession, "from_cache", lambda _session, data: peer if data == peer_data else None)
    title = type("Title", (), {"data": {"episodeId": 80123456}, "language": None, "id": 80123456})()

    tracks = service.get_tracks(title)

    assert sorted(video.height for video in tracks.videos) == [720, 1080]
    assert saved_file_existed_at_login == []
    assert isinstance(service._playback, AndroidPlayback)
    assert service._playback.android is peer
    assert read_android_cache(cached) == peer_data


def test_rejected_fresh_android_login_is_not_retried_again(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    retry_error = MslError("User session rejected", response_code=4)
    service, _credential, _cached, saved_file_existed_at_login = restored_then_rejected_service(
        monkeypatch, tmp_path, FakeAndroidMsl(retry_error)
    )
    title = type("Title", (), {"data": {"episodeId": 80123456}, "language": None, "id": 80123456})()

    with pytest.raises(MslError) as caught:
        service.get_tracks(title)

    assert caught.value is retry_error
    assert saved_file_existed_at_login == [False]


def test_android_manifest_merges_sd_and_hd_and_licenses_against_sd_response() -> None:
    sd = android_manifest((1280, 720), "https://netflix.test/license/sd", "video-sd")
    hd = android_manifest((1920, 1080), "https://netflix.test/license/hd", "video-hd")
    service = make_android_service(sd, hd)
    title = type("Title", (), {"data": {"episodeId": 80123456}, "language": None, "id": 80123456})()

    tracks = service.get_tracks(title)

    assert sorted(video.height for video in tracks.videos) == [720, 1080]
    # The license URL and PSSH must come from the SD manifest response: the HD
    # response carries a different license URL that rejects challenges with
    # playapi-1049 NoKeysInLicenseResponse.
    assert all(video.data == {"license_url": "https://netflix.test/license/sd"} for video in tracks.videos)
    assert all(audio.data == {"license_url": "https://netflix.test/license/sd"} for audio in tracks.audio)

    assert isinstance(service._playback, AndroidPlayback)
    assert len(service._playback.android.msl.calls) == 2
    sd_profiles = service._playback.android.msl.calls[0][2]["params"]["profiles"]
    hd_profiles = service._playback.android.msl.calls[1][2]["params"]["profiles"]
    assert "playready-h264hpl40-dash" not in sd_profiles
    assert "playready-h264hpl40-dash" in hd_profiles
    # Android manifest requests must not carry web-player fields.
    for _, _, application_data, user_auth in service._playback.android.msl.calls:
        assert "challenge" not in application_data["params"]
        assert "clientVersion" not in application_data
        assert user_auth["scheme"] == "USER_ID_TOKEN"


def test_android_manifest_requests_and_merges_uhd_for_widevine_l1() -> None:
    shipped_config = yaml.safe_load(
        (Path(__file__).resolve().parents[3] / "downstream" / "services" / "NF" / "config.yaml").read_text(
            encoding="utf8"
        )
    )
    # The SDR HEVC ladder plus the Dolby Vision Profile 5 and HDR10 families; Netflix
    # only returns a DV or HDR10 ladder when those names are requested.
    expected_uhd_profiles = [
        f"hevc-{family}main10-L{level}-dash-cenc{suffix}"
        for family in ("", "dv5-", "hdr-")
        for suffix in ("", "-prk", "-prk-do")
        for level in ("30", "31", "40", "41", "50", "51")
    ]
    assert shipped_config["profiles"]["video_uhd"] == expected_uhd_profiles

    sd_kid = UUID("11111111-1111-1111-1111-111111111111")
    hd_kid = UUID("22222222-2222-2222-2222-222222222222")
    uhd_kid = UUID("33333333-3333-3333-3333-333333333333")
    sd = android_manifest((1280, 720), "https://netflix.test/license/sd", "video-sd", key_id=sd_kid)
    hd = android_manifest((1920, 1080), "https://netflix.test/license/hd", "video-hd", key_id=hd_kid)
    uhd = android_manifest(
        (3840, 2160),
        "https://netflix.test/license/uhd",
        "video-uhd",
        key_id=uhd_kid,
        content_profile="hevc-hdr-main10-L51-dash-cenc",
    )
    service = make_android_service(sd, hd, uhd)
    service.config["profiles"]["video_uhd"] = shipped_config["profiles"]["video_uhd"]
    service.cdm.security_level = 1
    title = type("Title", (), {"data": {"episodeId": 80123456}, "language": None, "id": 80123456})()

    merged = service._playback.request_manifest(title)
    tracks = service._tracks_from_manifest(merged, Language.get("en"))

    assert sorted(video.height for video in tracks.videos) == [720, 1080, 2160]
    assert isinstance(service._playback, AndroidPlayback)
    assert len(service._playback.android.msl.calls) == 3
    uhd_profiles = service._playback.android.msl.calls[2][2]["params"]["profiles"]
    assert [profile for profile in uhd_profiles if profile.startswith("hevc-")] == expected_uhd_profiles
    for call in service._playback.android.msl.calls[:2]:
        assert not [profile for profile in call[2]["params"]["profiles"] if profile.startswith("hevc-")]
    assert {video.height: video.range for video in tracks.videos}[2160] == Video.Range.HDR10
    assert all(video.data == {"license_url": "https://netflix.test/license/sd"} for video in tracks.videos)
    sd_pssh = PSSH.new(system_id=UUID("edef8ba9-79d6-4ace-a3c8-27dcd51d21ed"), key_ids=[sd_kid]).dumps()
    assert merged["video_tracks"][2]["drmHeader"] == {"bytes": sd_pssh}
    assert merged["video_tracks"][2]["streams"][0]["drmHeaderId"] == uhd_kid.hex


def test_widevine_l1_still_requests_uhd_when_the_hd_ladder_is_capped() -> None:
    sd = android_manifest((1280, 720), "https://netflix.test/license/sd", "video-sd")
    hd_error = ValueError(
        "Netflix MSL request failed: {'code': 'FAIL', 'detail': 'manifest/playapi-535: "
        "All video streams were removed by CUP due to maximum video height exceeded'}"
    )
    uhd = android_manifest(
        (3840, 2160),
        "https://netflix.test/license/uhd",
        "video-uhd",
        content_profile="hevc-main10-L51-dash-cenc",
    )
    service = make_android_service(sd, hd_error, uhd)
    service.cdm.security_level = 1
    title = type("Title", (), {"data": {"episodeId": 80123456}, "language": None, "id": 80123456})()

    tracks = service.get_tracks(title)

    assert sorted(video.height for video in tracks.videos) == [720, 2160]
    assert isinstance(service._playback, AndroidPlayback)
    assert len(service._playback.android.msl.calls) == 3
    assert "hevc-main10-L51-dash-cenc" in service._playback.android.msl.calls[2][2]["params"]["profiles"]


def test_widevine_l1_keeps_the_sd_ladder_when_uhd_is_not_available() -> None:
    sd = android_manifest((1280, 720), "https://netflix.test/license/sd", "video-sd")
    hd_error = ValueError(
        "Netflix MSL request failed: {'detail': 'manifest/playapi-535: maximum video height exceeded'}"
    )
    uhd_error = ValueError("Netflix MSL request failed: {'detail': 'manifest/playapi-105: Viewable not available'}")
    service = make_android_service(sd, hd_error, uhd_error)
    service.cdm.security_level = 1
    title = type("Title", (), {"data": {"episodeId": 80123456}, "language": None, "id": 80123456})()

    merged = service._playback.request_manifest(title)

    assert merged is sd
    assert isinstance(service._playback, AndroidPlayback)
    assert len(service._playback.android.msl.calls) == 3


def test_widevine_l1_keeps_the_hd_ladder_when_uhd_is_not_available() -> None:
    sd = android_manifest((1280, 720), "https://netflix.test/license/sd", "video-sd")
    hd = android_manifest((1920, 1080), "https://netflix.test/license/hd", "video-hd")
    uhd_error = ValueError("Netflix MSL request failed: {'detail': 'manifest/playapi-105: Viewable not available'}")
    service = make_android_service(sd, hd, uhd_error)
    service.cdm.security_level = 1
    title = type("Title", (), {"data": {"episodeId": 80123456}, "language": None, "id": 80123456})()

    tracks = service.get_tracks(title)

    assert sorted(video.height for video in tracks.videos) == [720, 1080]
    assert isinstance(service._playback, AndroidPlayback)
    assert len(service._playback.android.msl.calls) == 3
    assert all(video.data == {"license_url": "https://netflix.test/license/sd"} for video in tracks.videos)


def test_widevine_l1_re_raises_msl_errors_from_the_uhd_probe() -> None:
    sd = android_manifest((1280, 720), "https://netflix.test/license/sd", "video-sd")
    hd = android_manifest((1920, 1080), "https://netflix.test/license/hd", "video-hd")
    rejected = MslError("manifest/playapi-535: session rejected", response_code=7)
    service = make_android_service(sd, hd, rejected)
    service.cdm.security_level = 1
    title = type("Title", (), {"data": {"episodeId": 80123456}, "language": None, "id": 80123456})()

    with pytest.raises(MslError) as caught:
        service._playback.request_manifest(title)

    assert caught.value is rejected


def test_widevine_l1_keeps_lower_ladders_after_a_uhd_transport_failure() -> None:
    sd = android_manifest((1280, 720), "https://netflix.test/license/sd", "video-sd")
    hd = android_manifest((1920, 1080), "https://netflix.test/license/hd", "video-hd")
    service = make_android_service(sd, hd, requests.Timeout("UHD request timed out"))
    service.cdm.security_level = 1
    title = type("Title", (), {"data": {"episodeId": 80123456}, "language": None, "id": 80123456})()

    tracks = service.get_tracks(title)

    assert sorted(video.height for video in tracks.videos) == [720, 1080]
    assert all(video.data == {"license_url": "https://netflix.test/license/sd"} for video in tracks.videos)


def test_widevine_l1_re_raises_http_errors_from_the_uhd_probe() -> None:
    sd = android_manifest((1280, 720), "https://netflix.test/license/sd", "video-sd")
    hd = android_manifest((1920, 1080), "https://netflix.test/license/hd", "video-hd")
    rejected = requests.HTTPError("403 Client Error")
    service = make_android_service(sd, hd, rejected)
    service.cdm.security_level = 1
    title = type("Title", (), {"data": {"episodeId": 80123456}, "language": None, "id": 80123456})()

    with pytest.raises(requests.HTTPError) as caught:
        service._playback.request_manifest(title)

    assert caught.value is rejected


def test_widevine_l1_keeps_sd_after_hd_cap_and_uhd_timeout() -> None:
    sd = android_manifest((1280, 720), "https://netflix.test/license/sd", "video-sd")
    hd_error = ValueError(
        "Netflix MSL request failed: {'detail': 'manifest/playapi-535: maximum video height exceeded'}"
    )
    service = make_android_service(sd, hd_error, requests.Timeout("UHD request timed out"))
    service.cdm.security_level = 1
    title = type("Title", (), {"data": {"episodeId": 80123456}, "language": None, "id": 80123456})()

    merged = service._playback.request_manifest(title)

    assert merged is sd
    assert isinstance(service._playback, AndroidPlayback)
    assert len(service._playback.android.msl.calls) == 3


@pytest.mark.parametrize("qualities", [[1080], [720, 1080]])
def test_widevine_l1_skips_uhd_for_an_sdr_request_at_1080_or_lower(qualities: list[int]) -> None:
    sd = android_manifest((1280, 720), "https://netflix.test/license/sd", "video-sd")
    hd = android_manifest((1920, 1080), "https://netflix.test/license/hd", "video-hd")
    uhd = android_manifest((3840, 2160), "https://netflix.test/license/uhd", "video-uhd")
    service = make_android_service(sd, hd, uhd)
    service.cdm.security_level = 1
    service._playback.track_request = TrackRequest(qualities=qualities)
    title = type("Title", (), {"data": {"episodeId": 80123456}, "language": None, "id": 80123456})()

    tracks = service.get_tracks(title)

    assert sorted(video.height for video in tracks.videos) == [720, 1080]
    assert len(service._playback.android.msl.calls) == 2


@pytest.mark.parametrize(
    "track_request",
    [
        TrackRequest(),
        TrackRequest(qualities=[1080, 2160]),
        TrackRequest(qualities=[1080], ranges=[Video.Range.DV]),
        TrackRequest(qualities=[1080], ranges=[Video.Range.HYBRID]),
        TrackRequest(qualities=[1080], codecs=[Video.Codec.HEVC]),
    ],
    ids=["no-quality", "1080-and-2160", "dv-at-1080", "hybrid-at-1080", "h265-at-1080"],
)
def test_widevine_l1_keeps_the_uhd_request_when_the_run_may_need_it(track_request: TrackRequest) -> None:
    sd = android_manifest((1280, 720), "https://netflix.test/license/sd", "video-sd")
    hd = android_manifest((1920, 1080), "https://netflix.test/license/hd", "video-hd")
    uhd = android_manifest((3840, 2160), "https://netflix.test/license/uhd", "video-uhd")
    service = make_android_service(sd, hd, uhd)
    service.cdm.security_level = 1
    service._playback.track_request = track_request
    title = type("Title", (), {"data": {"episodeId": 80123456}, "language": None, "id": 80123456})()

    tracks = service.get_tracks(title)

    assert sorted(video.height for video in tracks.videos) == [720, 1080, 2160]
    assert len(service._playback.android.msl.calls) == 3


def test_widevine_l1_still_requests_uhd_at_1080_when_the_hd_ladder_is_capped() -> None:
    sd = android_manifest((1280, 720), "https://netflix.test/license/sd", "video-sd")
    hd_error = ValueError(
        "Netflix MSL request failed: {'detail': 'manifest/playapi-535: maximum video height exceeded'}"
    )
    uhd = android_manifest(
        (1920, 1080),
        "https://netflix.test/license/uhd",
        "video-uhd",
        content_profile="hevc-main10-L41-dash-cenc",
    )
    service = make_android_service(sd, hd_error, uhd)
    service.cdm.security_level = 1
    service._playback.track_request = TrackRequest(qualities=[1080])
    title = type("Title", (), {"data": {"episodeId": 80123456}, "language": None, "id": 80123456})()

    tracks = service.get_tracks(title)

    # The UHD ladder's 1080p HEVC rungs are the only HD left once Netflix caps the H.264 ladder.
    assert [(video.height, video.codec) for video in tracks.videos if video.height == 1080] == [
        (1080, Video.Codec.HEVC)
    ]
    assert len(service._playback.android.msl.calls) == 3


def test_uhd_manifest_uses_hd_ancillary_tracks_before_sd_fallbacks() -> None:
    sd = android_manifest((1280, 720), "https://netflix.test/license/sd", "video-sd")
    hd = android_manifest((1920, 1080), "https://netflix.test/license/hd", "video-hd")
    uhd = android_manifest(
        (3840, 2160),
        "https://netflix.test/license/uhd",
        "video-uhd",
        content_profile="hevc-main10-L51-dash-cenc",
    )
    hd["audio_tracks"][0]["language"] = "fr"
    hd["timedtexttracks"] = [{"hydrated": True, "language": "fr"}]
    sd["timedtexttracks"] = [{"hydrated": True, "language": "en"}]
    uhd["audio_tracks"] = []
    uhd["timedtexttracks"] = []
    service = make_android_service(sd, hd, uhd)
    service.cdm.security_level = 1
    title = type("Title", (), {"data": {"episodeId": 80123456}, "language": None, "id": 80123456})()

    merged = service._playback.request_manifest(title)

    assert merged["audio_tracks"] == hd["audio_tracks"]
    assert merged["timedtexttracks"] == hd["timedtexttracks"]


def test_uhd_manifest_ignores_hd_none_subtitle_placeholder() -> None:
    sd = android_manifest((1280, 720), "https://netflix.test/license/sd", "video-sd")
    hd = android_manifest((1920, 1080), "https://netflix.test/license/hd", "video-hd")
    uhd = android_manifest(
        (3840, 2160),
        "https://netflix.test/license/uhd",
        "video-uhd",
        content_profile="hevc-main10-L51-dash-cenc",
    )
    sd["timedtexttracks"] = [{"hydrated": True, "language": "en"}]
    hd["timedtexttracks"] = [{"isNoneTrack": True, "language": "none"}]
    uhd["timedtexttracks"] = []
    service = make_android_service(sd, hd, uhd)
    service.cdm.security_level = 1
    title = type("Title", (), {"data": {"episodeId": 80123456}, "language": None, "id": 80123456})()

    merged = service._playback.request_manifest(title)

    assert merged["timedtexttracks"] == sd["timedtexttracks"]


def test_uhd_manifest_ignores_uhd_none_subtitle_placeholder() -> None:
    sd = android_manifest((1280, 720), "https://netflix.test/license/sd", "video-sd")
    hd = android_manifest((1920, 1080), "https://netflix.test/license/hd", "video-hd")
    uhd = android_manifest(
        (3840, 2160),
        "https://netflix.test/license/uhd",
        "video-uhd",
        content_profile="hevc-main10-L51-dash-cenc",
    )
    sd["timedtexttracks"] = [{"hydrated": True, "language": "en"}]
    hd["timedtexttracks"] = [{"hydrated": True, "language": "fr"}]
    uhd["timedtexttracks"] = [{"isNoneTrack": True, "language": "none"}]
    service = make_android_service(sd, hd, uhd)
    service.cdm.security_level = 1
    title = type("Title", (), {"data": {"episodeId": 80123456}, "language": None, "id": 80123456})()

    merged = service._playback.request_manifest(title)

    assert merged["timedtexttracks"] == hd["timedtexttracks"]


def test_uhd_manifest_ignores_unhydrated_uhd_subtitle() -> None:
    sd = android_manifest((1280, 720), "https://netflix.test/license/sd", "video-sd")
    hd = android_manifest((1920, 1080), "https://netflix.test/license/hd", "video-hd")
    uhd = android_manifest(
        (3840, 2160),
        "https://netflix.test/license/uhd",
        "video-uhd",
        content_profile="hevc-main10-L51-dash-cenc",
    )
    sd["timedtexttracks"] = [{"hydrated": True, "language": "en"}]
    hd["timedtexttracks"] = [{"hydrated": True, "language": "fr"}]
    uhd["timedtexttracks"] = [{"hydrated": False, "language": "de"}]
    service = make_android_service(sd, hd, uhd)
    service.cdm.security_level = 1
    title = type("Title", (), {"data": {"episodeId": 80123456}, "language": None, "id": 80123456})()

    merged = service._playback.request_manifest(title)

    assert merged["timedtexttracks"] == hd["timedtexttracks"]


def test_uhd_manifest_keeps_its_own_ancillary_tracks() -> None:
    sd = android_manifest((1280, 720), "https://netflix.test/license/sd", "video-sd")
    hd = android_manifest((1920, 1080), "https://netflix.test/license/hd", "video-hd")
    uhd = android_manifest(
        (3840, 2160),
        "https://netflix.test/license/uhd",
        "video-uhd",
        content_profile="hevc-main10-L51-dash-cenc",
    )
    hd["audio_tracks"][0]["language"] = "fr"
    hd["timedtexttracks"] = [{"hydrated": True, "language": "fr"}]
    uhd["audio_tracks"][0]["language"] = "de"
    uhd["timedtexttracks"] = [{"hydrated": True, "language": "de"}]
    service = make_android_service(sd, hd, uhd)
    service.cdm.security_level = 1
    title = type("Title", (), {"data": {"episodeId": 80123456}, "language": None, "id": 80123456})()

    merged = service._playback.request_manifest(title)

    assert merged["audio_tracks"] == uhd["audio_tracks"]
    assert merged["timedtexttracks"] == uhd["timedtexttracks"]


def test_hd_tracks_challenge_with_the_sd_pssh_when_pssh_values_differ() -> None:
    # Only the SD response's PSSH + license URL pairing is accepted by the
    # licence server (playapi-1049 otherwise), so HD groups must challenge
    # with the SD DRM header even when the responses carry distinct PSSHs.
    sd_kid = UUID("11111111-1111-1111-1111-111111111111")
    hd_kid = UUID("22222222-2222-2222-2222-222222222222")
    sd = android_manifest((1280, 720), "https://netflix.test/license/sd", "video-sd", key_id=sd_kid)
    hd = android_manifest((1920, 1080), "https://netflix.test/license/hd", "video-hd", key_id=hd_kid)
    service = make_android_service(sd, hd)
    title = type("Title", (), {"data": {"episodeId": 80123456}, "language": None, "id": 80123456})()

    merged = service._playback.request_manifest(title)

    sd_pssh = PSSH.new(system_id=UUID("edef8ba9-79d6-4ace-a3c8-27dcd51d21ed"), key_ids=[sd_kid]).dumps()
    assert len(merged["video_tracks"]) == 2
    # Both groups challenge with the SD DRM header; per-stream KIDs are untouched.
    assert merged["video_tracks"][0]["drmHeader"] == {"bytes": sd_pssh}
    assert merged["video_tracks"][1]["drmHeader"] == {"bytes": sd_pssh}
    assert merged["video_tracks"][0]["streams"][0]["drmHeaderId"] == sd_kid.hex
    assert merged["video_tracks"][1]["streams"][0]["drmHeaderId"] == hd_kid.hex
    assert merged["links"] == {"license": {"href": "https://netflix.test/license/sd"}}


def test_cup_stripped_hd_manifest_falls_back_to_the_sd_ladder() -> None:
    # playapi-535: an account playback cap or an uncertified device strips every stream
    # from the HD-only request (only hpl40 is advertised), so the run must continue with
    # the SD ladder instead of dying before track selection.
    sd = android_manifest((1280, 720), "https://netflix.test/license/sd", "video-sd")
    cup_error = ValueError(
        "Netflix MSL request failed: {'code': 'FAIL', 'detail': 'manifest/playapi-535: "
        "All video streams were removed by CUP due to maximum video height exceeded'}"
    )
    service = make_android_service(sd, cup_error)
    title = type("Title", (), {"data": {"episodeId": 80123456}, "language": None, "id": 80123456})()

    merged = service._playback.request_manifest(title)

    assert merged is sd
    assert isinstance(service._playback, AndroidPlayback)
    assert len(service._playback.android.msl.calls) == 2


def test_cup_stripped_hd_manifest_is_matched_by_the_error_code() -> None:
    # The fallback must key on the stable machine code: Netflix can reword
    # the CUP prose, and a message-sniffing guard would then re-raise the
    # exact fatal run this fallback exists to prevent (#142).
    sd = android_manifest((1280, 720), "https://netflix.test/license/sd", "video-sd")
    cup_error = ValueError(
        "Netflix MSL request failed: {'code': 'FAIL', 'detail': 'manifest/playapi-535: "
        "All video streams were removed by CUP'}"
    )
    service = make_android_service(sd, cup_error)
    title = type("Title", (), {"data": {"episodeId": 80123456}, "language": None, "id": 80123456})()

    merged = service._playback.request_manifest(title)

    assert merged is sd
    assert isinstance(service._playback, AndroidPlayback)
    assert len(service._playback.android.msl.calls) == 2


NOT_AVAILABLE = (
    "Netflix MSL request failed: {'code': 'FAIL', 'detail': 'manifest/playapi-105: Viewable not available - "
    "validation error. (ref)'}"
)


def test_a_title_with_no_hd_version_continues_with_the_sd_manifest() -> None:
    # Live, 2026-11-19: Netflix's metadata marks every Kath and Kim episode hd: false. The SD request returns its
    # streams, and the HD-only request is then refused with playapi-105 "Viewable not available".
    sd = android_manifest((960, 540), "https://netflix.test/license/sd", "video-sd")
    service = make_android_service(sd, ValueError(NOT_AVAILABLE))
    title = type("Title", (), {"data": {"episodeId": 81014649, "hd": False}, "language": None, "id": 81014649})()

    merged = service._playback.request_manifest(title)

    assert merged is sd
    assert isinstance(service._playback, AndroidPlayback)
    assert len(service._playback.android.msl.calls) == 2


@pytest.mark.parametrize("data", [{"episodeId": 80123456, "hd": True}, {"episodeId": 80123456}])
def test_the_same_refusal_still_raises_for_a_title_not_marked_as_without_hd(data: dict[str, object]) -> None:
    # An HD title must not come back as its SD ladder without a word.
    sd = android_manifest((1280, 720), "https://netflix.test/license/sd", "video-sd")
    service = make_android_service(sd, ValueError(NOT_AVAILABLE))
    title = type("Title", (), {"data": data, "language": None, "id": 80123456})()

    with pytest.raises(ValueError, match="playapi-105"):
        service._playback.request_manifest(title)


def test_a_longer_code_than_not_available_still_raises_for_a_title_with_no_hd() -> None:
    sd = android_manifest((960, 540), "https://netflix.test/license/sd", "video-sd")
    service = make_android_service(sd, ValueError(NOT_AVAILABLE.replace("playapi-105", "playapi-1050")))
    title = type("Title", (), {"data": {"episodeId": 81014649, "hd": False}, "language": None, "id": 81014649})()

    with pytest.raises(ValueError, match="playapi-1050"):
        service._playback.request_manifest(title)


def test_a_session_error_is_not_taken_for_a_title_with_no_hd() -> None:
    # An MSL error (the session, not the title) goes on to the caller, which signs in again, whatever its text holds.
    sd = android_manifest((960, 540), "https://netflix.test/license/sd", "video-sd")
    service = make_android_service(sd, MslError("user authentication data rejected (playapi-105)", response_code=7))
    title = type("Title", (), {"data": {"episodeId": 81014649, "hd": False}, "language": None, "id": 81014649})()

    with pytest.raises(MslError):
        service._playback.request_manifest(title)


def test_a_longer_playapi_code_does_not_trigger_the_hd_fallback() -> None:
    # Kody review on #221: a substring guard for playapi-535 would also
    # swallow a different code such as playapi-5350, silently returning the
    # lower-quality SD manifest for an unrelated HD failure.
    sd = android_manifest((1280, 720), "https://netflix.test/license/sd", "video-sd")
    other_error = ValueError(
        "Netflix MSL request failed: {'code': 'FAIL', 'detail': 'manifest/playapi-5350: Some future CUP code'}"
    )
    service = make_android_service(sd, other_error)
    title = type("Title", (), {"data": {"episodeId": 80123456}, "language": None, "id": 80123456})()

    with pytest.raises(ValueError, match="playapi-5350"):
        service._playback.request_manifest(title)


def test_unrelated_hd_manifest_failures_still_raise() -> None:
    sd = android_manifest((1280, 720), "https://netflix.test/license/sd", "video-sd")
    other_error = ValueError(
        "Netflix MSL request failed: {'code': 'FAIL', 'detail': 'manifest/playapi-1049: NoKeysInLicenseResponse'}"
    )
    service = make_android_service(sd, other_error)
    title = type("Title", (), {"data": {"episodeId": 80123456}, "language": None, "id": 80123456})()

    with pytest.raises(ValueError, match="playapi-1049"):
        service._playback.request_manifest(title)


def msl_client_for(session: object) -> MslClient:
    client = object.__new__(MslClient)
    client.session = session
    client._create_message = lambda application_data, user_auth: "message"
    return client


def verify_login_request(client: MslClient) -> None:
    client.request_with_header(
        "https://android.test/verify",
        params={"userLoginId": "user@example.com", "password": "hunter2"},
        application_data={},
        user_auth=None,
    )


def assert_no_credentials_leaked(error: requests.RequestException) -> None:
    assert "hunter2" not in str(error)
    assert "user%40example.com" not in str(error)
    assert "user@example.com" not in str(error)
    assert error.response is None
    assert error.request is None


def test_msl_http_error_redacts_credentials_from_the_request_query() -> None:
    class FailSession:
        def post(self, endpoint: str, data=None, params=None, headers=None) -> requests.Response:
            prepared = requests.Request("POST", endpoint, params=params).prepare()
            response = requests.Response()
            response.status_code = 400
            response.reason = "Bad Request"
            response.url = prepared.url
            response.request = prepared
            return response

    with pytest.raises(requests.HTTPError) as excinfo:
        verify_login_request(msl_client_for(FailSession()))

    assert_no_credentials_leaked(excinfo.value)
    # The replacement error must not attach the response: response.url and
    # response.request.url both still carry the credential query.
    assert "https://android.test/verify" in str(excinfo.value)


def test_msl_http_error_tolerates_a_response_without_url_or_status_code() -> None:
    class BareResponse:
        text = ""

        def raise_for_status(self) -> None:
            raise requests.HTTPError("500 Server Error")

    class BareSession:
        def post(self, endpoint: str, data=None, params=None, headers=None) -> BareResponse:
            return BareResponse()

    with pytest.raises(requests.HTTPError) as excinfo:
        verify_login_request(msl_client_for(BareSession()))

    assert_no_credentials_leaked(excinfo.value)
    # Without a response URL the query-less endpoint is the fallback.
    assert "https://android.test/verify" in str(excinfo.value)


def test_msl_transport_error_redacts_credentials_and_drops_metadata() -> None:
    class DownSession:
        def post(self, endpoint: str, data=None, params=None, headers=None) -> object:
            prepared = requests.Request("POST", endpoint, params=params).prepare()
            raise requests.ConnectionError(
                f"HTTPSConnectionPool: Max retries exceeded with url: {prepared.url} "
                "(Caused by NewConnectionError('connection refused'))",
                request=prepared,
            )

    with pytest.raises(requests.ConnectionError) as excinfo:
        verify_login_request(msl_client_for(DownSession()))

    assert_no_credentials_leaked(excinfo.value)
    # The cause detail survives; only the query string is stripped.
    assert "Max retries exceeded with url: https://android.test/verify" in str(excinfo.value)
    assert "connection refused" in str(excinfo.value)


def test_hd_license_challenge_pairs_the_sd_pssh_with_every_stream_kid() -> None:
    # The licence server only answers the SD response's PSSH + license URL pairing
    # (playapi-1049 otherwise), so HD groups carry the SD DRM header with their own
    # per-stream drmHeaderId. DownStream's Widevine constructor folds any stream KID
    # missing from the PSSH into the challenge, so the HD KID is challenged too.
    sd_kid = UUID("11111111-1111-1111-1111-111111111111")
    hd_kid = UUID("22222222-2222-2222-2222-222222222222")
    sd = android_manifest((1280, 720), "https://netflix.test/license/sd", "video-sd", key_id=sd_kid)
    hd = android_manifest((1920, 1080), "https://netflix.test/license/hd", "video-hd", key_id=hd_kid)
    service = make_android_service(sd, hd)
    title = type("Title", (), {"data": {"episodeId": 80123456}, "language": None, "id": 80123456})()

    tracks = service.get_tracks(title)

    challenges = {video.height: video.drm[0].pssh for video in tracks.videos}
    assert challenges[720].key_ids == [sd_kid]
    # The actual challenge, not just the merged manifest: the HD track challenges
    # with the SD PSSH plus its own KID, so the licence can return both keys.
    assert set(challenges[1080].key_ids) == {sd_kid, hd_kid}
    assert all(video.data == {"license_url": "https://netflix.test/license/sd"} for video in tracks.videos)


def test_android_license_request_uses_manifest_endpoint_and_drmsession_echo() -> None:
    service = make_android_service([{"licenseResponseBase64": "license-response"}])
    title = type("Title", (), {"data": {"id": 80057281}})()
    track = Audio(
        id_="audio-1",
        url="https://cdn.test/audio.mp4",
        language="en",
        codec=Audio.Codec.EC3,
        data={"license_url": "https://netflix.test/license/sd"},
    )

    response = service.get_widevine_license(challenge=b"challenge", title=title, track=track)

    assert response == "license-response"
    assert isinstance(service._playback, AndroidPlayback)
    endpoint, _, application_data, user_auth = service._playback.android.msl.calls[0]
    assert endpoint == "https://netflix.test/manifest"
    assert application_data["url"] == "https://netflix.test/license/sd"
    assert application_data["esn"] == "NFANDROID1-PRV-P-SAMSUSM-F711N-12063-TEST"
    assert application_data["echo"] == "drmsessionId"
    assert "clientVersion" not in application_data
    parameters = application_data["params"][0]
    assert parameters["challengeBase64"] == base64.b64encode(b"challenge").decode()
    assert user_auth["scheme"] == "USER_ID_TOKEN"


def test_bootstrap_runs_appboot_handshake_login_verify_chain() -> None:
    session = FakeHttpSession()
    cdm = FakeAndroidCdm()
    useridtoken = {"tokendata": base64.b64encode(b"token-data").decode(), "signature": "sig"}

    def encrypt_header(payload: dict[str, object]) -> str:
        iv = b"\x00" * 16
        ciphertext = AES.new(b"E" * 16, AES.MODE_CBC, iv).encrypt(pad(compact_json(payload).encode(), 16))
        return base64.b64encode(
            compact_json(
                {"ciphertext": base64.b64encode(ciphertext).decode(), "iv": base64.b64encode(iv).decode()}
            ).encode()
        ).decode()

    verify_headerdata = encrypt_header({"useridtoken": useridtoken})
    verify_header = {
        "headerdata": verify_headerdata,
        "signature": base64.b64encode(
            hmac.new(b"S" * 32, base64.b64decode(verify_headerdata), sha256).digest()
        ).decode(),
    }
    # VerifyLogin returns its jsonGraph payload unwrapped (no "result" key).
    verify_payload_data = base64.b64encode(gzip.compress(compact_json({"jsonGraph": {}}).encode())).decode()
    envelope_str = compact_json(
        {
            "ciphertext": base64.b64encode(
                AES.new(b"E" * 16, AES.MODE_CBC, b"\x00" * 16).encrypt(
                    pad(
                        compact_json(
                            {
                                "messageid": 1,
                                "data": verify_payload_data,
                                "compressionalgo": "GZIP",
                                "sequencenumber": 1,
                                "endofmsg": True,
                            }
                        ).encode(),
                        16,
                    )
                )
            ).decode(),
            "iv": base64.b64encode(b"\x00" * 16).decode(),
        }
    )
    encrypted_payload = base64.b64encode(envelope_str.encode()).decode()
    payload_signature = base64.b64encode(hmac.new(b"S" * 32, envelope_str.encode(), sha256).digest()).decode()
    verify_body = compact_json(verify_header) + compact_json(
        {"payload": encrypted_payload, "signature": payload_signature}
    )

    session.post_responses.extend(
        [
            FakePostResponse("", status_code=400),  # appboot (400 MSL_PARSE_ERROR is expected)
            FakePostResponse(handshake_response()),
            FakePostResponse(verify_body),
        ]
    )
    session.cookies.set("nfvdid", "nfvdid-value", domain=".netflix.com")

    class GetSession(FakeHttpSession):
        def get(self, url: str, **kwargs: object) -> FakePostResponse:
            self.cookies.set("flwssn", "flwssn-value", domain=".netflix.com")
            return FakePostResponse("")

    get_session = GetSession()
    get_session.cookies.set("nfvdid", "nfvdid-value", domain=".netflix.com")
    get_session.post_responses.extend(session.post_responses)

    android_session = AndroidSession.bootstrap(
        session=get_session,
        cdm=cdm,
        config=android_config(),
        username="user@test.com",
        password="secret",
    )

    assert android_session.user_auth["scheme"] == "USER_ID_TOKEN"
    authdata = android_session.user_auth["authdata"]
    assert authdata["useridtoken"] == useridtoken
    assert "mastertoken" in authdata
    assert android_session.esn.startswith("NFANDROID1-PRV-P-SAMSUSM-F711N-12063-")

    urls = [url for url, _ in get_session.posts]
    assert urls[0].startswith("https://appboot.netflix.com/appboot/NFANDROID1-PRV-P-")
    assert urls[1] == "https://android.netflix.com/android-handshake"
    assert urls[2] == "https://android.netflix.com/verify"
    _, verify_kwargs = get_session.posts[2]
    verify_params = verify_kwargs.get("params") or {}
    assert verify_params["userLoginId"] == "user@test.com"
    assert verify_params["password"] == "secret"
    assert verify_params["flwssn"] == "flwssn-value"
    assert verify_params["path"] == '["signInVerify"]'


@pytest.mark.parametrize(
    ("endpoint", "error"),
    [
        ("http://android.netflix.com/plain", "must use HTTPS"),
        ("https://login.example.test/collect", "must be on netflix.com"),
        ("https://netflix.com.example.test/collect", "must be on netflix.com"),
    ],
)
@pytest.mark.parametrize("name", ["android_appboot", "android_handshake", "android_verify"])
def test_bootstrap_refuses_an_unsafe_android_endpoint_before_any_request(name: str, endpoint: str, error: str) -> None:
    class RecordingSession(FakeHttpSession):
        def get(self, url: str, **kwargs: object) -> FakePostResponse:
            self.posts.append((url, kwargs))
            return FakePostResponse("")

    session = RecordingSession()
    session.post_responses.extend([FakePostResponse(""), FakePostResponse(handshake_response())])
    session.cookies.set("nfvdid", "nfvdid-value", domain=".netflix.com")
    session.cookies.set("flwssn", "flwssn-value", domain=".netflix.com")
    config = android_config()
    endpoints = config["endpoints"]
    assert isinstance(endpoints, dict)
    endpoints[name] = endpoint

    with pytest.raises(ValueError, match=f"Netflix {name} endpoint {error}") as caught:
        AndroidSession.bootstrap(
            session=session, cdm=FakeAndroidCdm(), config=config, username="user@test.com", password="secret"
        )

    assert endpoint not in str(caught.value)
    assert session.posts == []


def test_cookie_path_still_requires_cookies_without_credentials() -> None:
    service = make_android_service()
    service._playback = None

    with pytest.raises(EnvironmentError, match="NetflixId and SecureNetflixId"):
        service.authenticate(RequestsCookieJar(), None)

    with pytest.raises((EnvironmentError, ValueError), match="credentials|NetflixId"):
        service.authenticate(None, None)


def test_android_path_requires_android_cdm() -> None:
    service = make_android_service()
    service._playback = None
    service.cdm.device_type = "CHROME"

    with pytest.raises(ValueError, match="Android"):
        service.authenticate(None, Credential("user@test.com", "secret"))


def test_login_retry_logs_do_not_carry_the_password(retry_log_messages) -> None:
    messages = retry_log_messages(
        FILTER_NAME,
        "POST",
        "https://android.example.test/verify",
        params={
            "userLoginId": "fake-user@example.test",
            "password": "fake-nf-password",
            "netflixId": "fake-netflix-id",
        },
        data="message",
    )

    assert any("/verify" in message for message in messages)
    assert not any(
        "fake-nf-password" in message or "fake-user" in message or "fake-netflix-id" in message for message in messages
    )


def test_android_cookie_dict_filters_by_netflix_domain_and_expiry() -> None:
    from requests.cookies import create_cookie

    from downstream.services.NF.android import _cookie_dict

    session = FakeHttpSession()
    session.cookies.set_cookie(create_cookie("nfvdid", "evil", domain=".evil.example"))
    session.cookies.set_cookie(create_cookie("flwssn", "expired", domain=".netflix.com", expires=1))
    session.cookies.set_cookie(create_cookie("nfvdid", "good-nfvdid", domain=".netflix.com", expires=4_102_444_800))

    assert _cookie_dict(session) == {"nfvdid": "good-nfvdid"}

    class UnscopedCookies:
        def get_dict(self) -> dict[str, str]:
            return {"nfvdid": "leaked"}

    unscoped_session = type("Session", (), {"cookies": UnscopedCookies()})()
    assert _cookie_dict(unscoped_session) == {}
