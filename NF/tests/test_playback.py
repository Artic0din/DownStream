"""Focused unit tests for NF.playback adapters and shared MSL envelope decryption."""

from __future__ import annotations

import base64
import json
import logging
import time
from types import SimpleNamespace
from uuid import UUID

import pytest
import requests
from Cryptodome.Cipher import AES
from Cryptodome.Util.Padding import pad
from pywidevine.pssh import PSSH

from NF.android import AndroidSession
from NF.msl import MslError, decrypt_envelope
from NF.playback import (
    AndroidPlayback,
    WebPlayback,
    extract_license_response,
    merge_android_manifests,
)


class FakeMsl:
    def __init__(self, *results: object) -> None:
        self.results = list(results)
        self.calls: list[tuple[str, dict[str, object], dict[str, object], dict[str, object]]] = []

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


def sample_config() -> dict[str, object]:
    return {
        "endpoints": {
            "manifest": "https://netflix.test/manifest",
            "license": "https://netflix.test/license",
        },
        "profiles": {
            "video": ["playready-h264hpl40-dash"],
            "video_sd": ["playready-h264bpl30-dash"],
            "video_hd": ["playready-h264hpl40-dash"],
            "video_uhd": ["hevc-main10-L51-dash-cenc"],
            "audio": ["ddplus-5.1-dash"],
            "subtitles": ["webvtt-lssdh-ios8"],
        },
    }


def sample_manifest(height: int, license_href: str, kid: UUID) -> dict[str, object]:
    pssh = PSSH.new(system_id=UUID("edef8ba9-79d6-4ace-a3c8-27dcd51d21ed"), key_ids=[kid])
    return {
        "links": {"license": {"href": license_href}},
        "video_tracks": [
            {
                "drmHeader": {"bytes": pssh.dumps()},
                "streams": [
                    {
                        "downloadable_id": f"v-{height}",
                        "urls": [{"url": "https://cdn.test/v.mp4"}],
                        "content_profile": "hevc-main10-L51-dash-cenc"
                        if height >= 2160
                        else "playready-h264hpl40-dash",
                        "bitrate": 5000,
                        "res_w": height * 16 // 9,
                        "res_h": height,
                        "drmHeaderId": kid.hex,
                    }
                ],
            }
        ],
        "audio_tracks": [{"language": "en", "streams": []}],
        "timedtexttracks": [{"hydrated": True, "language": "en"}],
    }


def test_decrypt_envelope_round_trips_aes_cbc_payload() -> None:
    key = b"0123456789ABCDEF"
    iv = b"FEDCBA9876543210"
    ciphertext = AES.new(key, AES.MODE_CBC, iv).encrypt(pad(b'{"useridtoken":{"tokendata":"t"}}', 16))
    envelope = json.dumps(
        {
            "iv": base64.b64encode(iv).decode(),
            "ciphertext": base64.b64encode(ciphertext).decode(),
        }
    )

    assert json.loads(decrypt_envelope(envelope, key)) == {"useridtoken": {"tokendata": "t"}}


def test_web_playback_requests_manifest_and_license() -> None:
    msl = FakeMsl({"links": {"license": {"href": "https://netflix.test/lic"}}}, [{"licenseResponseBase64": "b64"}])
    playback = WebPlayback(
        msl=msl,  # type: ignore[arg-type]
        esn="NFCDIE-03-TEST",
        manifest_challenge="challenge-b64",
        user_auth={"scheme": "NETFLIXID", "authdata": {"netflixid": "a", "securenetflixid": "b"}},
        config=sample_config(),
    )
    title = SimpleNamespace(id=80057281, data={"id": 80057281})

    manifest = playback.request_manifest(title)
    assert manifest["links"] == {"license": {"href": "https://netflix.test/lic"}}
    assert msl.calls[0][0] == "https://netflix.test/manifest"
    assert msl.calls[0][1]["reqName"] == "manifest"
    assert msl.calls[0][2]["params"]["challenge"] == "challenge-b64"

    raw_license = playback.request_license(challenge=b"raw", license_url="https://netflix.test/lic")
    assert extract_license_response(raw_license) == "b64"
    assert msl.calls[1][0] == "https://netflix.test/license"
    assert msl.calls[1][2]["echo"] == "sessionId"
    assert "clientVersion" in msl.calls[1][2]


def test_android_playback_merges_sd_hd_uhd_and_uses_drmsession_license() -> None:
    sd_kid = UUID("11111111-1111-1111-1111-111111111111")
    hd_kid = UUID("22222222-2222-2222-2222-222222222222")
    uhd_kid = UUID("33333333-3333-3333-3333-333333333333")
    sd = sample_manifest(720, "https://netflix.test/lic/sd", sd_kid)
    hd = sample_manifest(1080, "https://netflix.test/lic/hd", hd_kid)
    uhd = sample_manifest(2160, "https://netflix.test/lic/uhd", uhd_kid)
    uhd["timedtexttracks"] = [{"isNoneTrack": True}]

    msl = FakeMsl(sd, hd, uhd, [{"licenseResponseBase64": "android-b64"}])
    android = AndroidSession(
        msl=msl,  # type: ignore[arg-type]
        esn="NFANDROID1-TEST",
        user_auth={"scheme": "USER_ID_TOKEN", "authdata": {}},
        expires=time.time() + 3600,
    )
    playback = AndroidPlayback(
        android=android,
        cdm=SimpleNamespace(security_level=1),
        config=sample_config(),
        log=logging.getLogger("test.nf.playback"),
    )
    title = SimpleNamespace(id=80057281, data={"episodeId": 80057281})

    merged = playback.request_manifest(title)
    assert merged["links"] == {"license": {"href": "https://netflix.test/lic/sd"}}
    assert len(merged["video_tracks"]) == 3
    assert merged["video_tracks"][2]["drmHeader"] == sd["video_tracks"][0]["drmHeader"]
    assert merged["timedtexttracks"] == hd["timedtexttracks"]

    raw_license = playback.request_license(challenge=b"raw", license_url="https://netflix.test/lic/sd")
    assert extract_license_response(raw_license) == "android-b64"
    assert msl.calls[3][0] == "https://netflix.test/manifest"
    assert msl.calls[3][2]["echo"] == "drmsessionId"
    assert "clientVersion" not in msl.calls[3][2]


def test_merge_android_manifests_pure_fallback_order() -> None:
    sd_kid = UUID("11111111-1111-1111-1111-111111111111")
    uhd_kid = UUID("33333333-3333-3333-3333-333333333333")
    sd = sample_manifest(720, "https://netflix.test/lic/sd", sd_kid)
    uhd = sample_manifest(2160, "https://netflix.test/lic/uhd", uhd_kid)
    uhd["audio_tracks"] = []
    uhd["timedtexttracks"] = []

    merged = merge_android_manifests(sd, None, [uhd])
    assert merged["links"] == sd["links"]
    assert merged["audio_tracks"] == sd["audio_tracks"]
    assert merged["timedtexttracks"] == sd["timedtexttracks"]
    assert merged["video_tracks"][1]["drmHeader"] == sd["video_tracks"][0]["drmHeader"]


def test_android_playback_uhd_timeout_falls_back_to_hd_and_propagates_msl_error() -> None:
    sd_kid = UUID("11111111-1111-1111-1111-111111111111")
    hd_kid = UUID("22222222-2222-2222-2222-222222222222")
    sd = sample_manifest(720, "https://netflix.test/lic/sd", sd_kid)
    hd = sample_manifest(1080, "https://netflix.test/lic/hd", hd_kid)
    msl = FakeMsl(sd, hd, requests.Timeout("timed out"), sd, hd, MslError("rejected", response_code=7))
    android = AndroidSession(
        msl=msl,  # type: ignore[arg-type]
        esn="NFANDROID1-TEST",
        user_auth={"scheme": "USER_ID_TOKEN", "authdata": {}},
        expires=time.time() + 3600,
    )
    playback = AndroidPlayback(
        android=android,
        cdm=SimpleNamespace(security_level=1),
        config=sample_config(),
        log=logging.getLogger("test.nf.playback"),
    )
    title = SimpleNamespace(id=80057281, data={"episodeId": 80057281})

    merged = playback.request_manifest(title)
    assert len(merged["video_tracks"]) == 2

    with pytest.raises(MslError):
        playback.request_manifest(title)


def test_extract_license_response_rejects_empty_and_error_payloads() -> None:
    with pytest.raises(ValueError, match="no licence response"):
        extract_license_response([])
    with pytest.raises(ValueError, match="licence request failed"):
        extract_license_response([{"error": "playapi-1049"}])
    assert extract_license_response([{"licenseResponseBase64": "ok"}]) == "ok"
