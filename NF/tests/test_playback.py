"""Focused unit tests for NF.playback adapters and shared MSL envelope decryption."""

from __future__ import annotations

import base64
import json
import logging
import struct
import time
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID

import pytest
import requests
from Cryptodome.Cipher import AES
from Cryptodome.Util.Padding import pad
from pyplayready.system.pssh import PSSH as PlayReadyPssh
from pywidevine.pssh import PSSH

from NF.android import AndroidSession
from NF.msl import MslError, decrypt_envelope
from NF.playback import (
    AndroidPlayback,
    WebPlayback,
    extract_license_response,
    merge_android_manifests,
    playready_manifest_init_data,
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


def test_playready_manifest_init_data_boxes_a_wrm_header() -> None:
    """The PlayReady challenge needs a pssh box around a WRM header, not raw bytes."""
    raw = base64.b64decode(playready_manifest_init_data())
    declared = struct.unpack(">I", raw[0:4])[0]
    assert declared == len(raw), "declared pssh box size must match the real length"
    assert raw[4:8] == b"pssh"

    pssh = PlayReadyPssh(playready_manifest_init_data())
    assert len(pssh.wrm_headers) == 1
    assert str(pssh.wrm_headers[0].key_ids[0].value) == "00000000-0000-0000-0000-000000000000"


def test_playready_manifest_request_includes_the_uhd_profiles() -> None:
    """HEVC/UHD profiles live in video_uhd; the PlayReady request must ask for them."""
    config = sample_config()
    config["profiles"]["video"] = ["playready-h264hpl40-dash"]
    config["profiles"]["video_uhd"] = ["hevc-main10-L51-dash-cenc"]
    msl = FakeMsl({"links": {"license": {"href": "https://netflix.test/lic"}}}, [])
    playback = WebPlayback(
        msl=msl,  # type: ignore[arg-type]
        esn="NFCDIE-03-TEST",
        manifest_challenge="widevine-b64",
        playready_challenge="playready-b64",
        user_auth={"scheme": "NETFLIXID", "authdata": {"netflixid": "a", "securenetflixid": "b"}},
        config=config,
    )

    playback.request_manifest(SimpleNamespace(id=80057281, data={"id": 80057281}))

    profiles = msl.calls[0][2]["params"]["profiles"]
    assert "hevc-main10-L51-dash-cenc" in profiles


def test_widevine_manifest_request_does_not_include_uhd_profiles() -> None:
    """The capped Widevine path keeps its original profile set."""
    config = sample_config()
    config["profiles"]["video"] = ["playready-h264hpl40-dash"]
    config["profiles"]["video_uhd"] = ["hevc-main10-L51-dash-cenc"]
    msl = FakeMsl({"links": {"license": {"href": "https://netflix.test/lic"}}}, [])
    playback = WebPlayback(
        msl=msl,  # type: ignore[arg-type]
        esn="NFCDIE-03-TEST",
        manifest_challenge="widevine-b64",
        user_auth={"scheme": "NETFLIXID", "authdata": {"netflixid": "a", "securenetflixid": "b"}},
        config=config,
    )

    playback.request_manifest(SimpleNamespace(id=80057281, data={"id": 80057281}))

    profiles = msl.calls[0][2]["params"]["profiles"]
    assert "hevc-main10-L51-dash-cenc" not in profiles


def test_web_playback_create_builds_only_the_playready_challenge_for_a_playready_cdm() -> None:
    """A PlayReady CDM cannot build a Widevine challenge, so create() must not try."""
    cdm = SimpleNamespace(is_playready=True)

    with (
        patch("NF.playback.MslClient.handshake") as handshake,
        patch("NF.playback.create_manifest_challenge") as widevine,
        patch("NF.playback.create_playready_manifest_challenge", return_value="pr-b64"),
    ):
        handshake.return_value = FakeMsl({})
        playback = WebPlayback.create(
            session=SimpleNamespace(),  # type: ignore[arg-type]
            cdm=cdm,
            config=sample_config(),
            netflix_id="a",
            secure_netflix_id="b",
            certificate=None,
        )

    widevine.assert_not_called()
    assert playback.playready_challenge == "pr-b64"
    assert playback.manifest_challenge == ""


def test_web_playback_uses_playready_challenge_and_drm_type() -> None:
    """A PlayReady CDM must send a PlayReady challenge and drmType, or Netflix caps at 540p."""
    msl = FakeMsl({"links": {"license": {"href": "https://netflix.test/lic"}}}, [])
    playback = WebPlayback(
        msl=msl,  # type: ignore[arg-type]
        esn="NFCDIE-03-TEST",
        manifest_challenge="widevine-b64",
        playready_challenge="playready-b64",
        user_auth={"scheme": "NETFLIXID", "authdata": {"netflixid": "a", "securenetflixid": "b"}},
        config=sample_config(),
    )
    playback.request_manifest(SimpleNamespace(id=80057281, data={"id": 80057281}))

    params = msl.calls[0][2]["params"]
    assert params["challenge"] == "playready-b64"
    assert params["drmType"] == "playready"
    assert params["drmVersion"] == 30


def test_web_playback_keeps_widevine_path_without_a_playready_challenge() -> None:
    msl = FakeMsl({"links": {"license": {"href": "https://netflix.test/lic"}}}, [])
    playback = WebPlayback(
        msl=msl,  # type: ignore[arg-type]
        esn="NFCDIE-03-TEST",
        manifest_challenge="widevine-b64",
        user_auth={"scheme": "NETFLIXID", "authdata": {"netflixid": "a", "securenetflixid": "b"}},
        config=sample_config(),
    )
    playback.request_manifest(SimpleNamespace(id=80057281, data={"id": 80057281}))

    params = msl.calls[0][2]["params"]
    assert params["challenge"] == "widevine-b64"
    assert params["drmType"] == "widevine"
    assert params["drmVersion"] == 25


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


def test_web_playback_logs_manifest_summary_with_level_and_hdcp(caplog: pytest.LogCaptureFixture) -> None:
    kid = UUID("11111111-1111-1111-1111-111111111111")
    manifest = sample_manifest(1080, "https://netflix.test/lic", kid)
    manifest["deviceSecurityLevel"] = "2000"
    manifest["video_tracks"][0]["streams"].extend(  # type: ignore[index]
        [
            {"downloadable_id": "v-720", "res_h": 720, "hdcpVersions": ["1.4"]},
            {"downloadable_id": "v-540", "res_h": 540, "hdcpVersions": ["none"]},
        ]
    )
    msl = FakeMsl(manifest)
    playback = WebPlayback(
        msl=msl,  # type: ignore[arg-type]
        esn="NFCDIE-03-TEST",
        manifest_challenge="challenge-b64",
        user_auth={"scheme": "NETFLIXID", "authdata": {"netflixid": "a", "securenetflixid": "b"}},
        config=sample_config(),
    )
    title = SimpleNamespace(id=80057281, data={"id": 80057281})

    with caplog.at_level(logging.INFO):
        playback.request_manifest(title)

    info_messages = [record.getMessage() for record in caplog.records if record.levelno == logging.INFO]
    assert info_messages == [
        "Netflix manifest: requested 3 profiles; offered 3 video streams, maximum height 1080p; level 2000; HDCP 1.4"
    ]


def test_android_playback_logs_one_summary_per_manifest_request(caplog: pytest.LogCaptureFixture) -> None:
    sd_kid = UUID("11111111-1111-1111-1111-111111111111")
    hd_kid = UUID("22222222-2222-2222-2222-222222222222")
    uhd_kid = UUID("33333333-3333-3333-3333-333333333333")
    sd = sample_manifest(540, "https://netflix.test/lic/sd", sd_kid)
    sd["video_tracks"][0]["streams"].append({"downloadable_id": "v-480", "res_h": 480})  # type: ignore[index]
    hd = sample_manifest(1080, "https://netflix.test/lic/hd", hd_kid)
    uhd = sample_manifest(2160, "https://netflix.test/lic/uhd", uhd_kid)
    uhd["hdcpLevel"] = "2.2"
    uhd["securityLevel"] = "L1"

    msl = FakeMsl(sd, hd, uhd)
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

    with caplog.at_level(logging.INFO):
        playback.request_manifest(title)

    info_messages = [record.getMessage() for record in caplog.records if record.levelno == logging.INFO]
    assert info_messages == [
        "Netflix SD manifest: requested 3 profiles; offered 2 video streams, maximum height 540p",
        "Netflix HD manifest: requested 3 profiles; offered 1 video stream, maximum height 1080p",
        "Netflix UHD manifest: requested 3 profiles; offered 1 video stream, maximum height 2160p; level L1; HDCP 2.2",
    ]


def test_android_playback_logs_sd_summary_when_hd_is_capped(caplog: pytest.LogCaptureFixture) -> None:
    sd = sample_manifest(540, "https://netflix.test/lic/sd", UUID("11111111-1111-1111-1111-111111111111"))
    msl = FakeMsl(sd, ValueError("playapi-535 maximum video height exceeded"))
    android = AndroidSession(
        msl=msl,  # type: ignore[arg-type]
        esn="NFANDROID1-TEST",
        user_auth={"scheme": "USER_ID_TOKEN", "authdata": {}},
        expires=time.time() + 3600,
    )
    playback = AndroidPlayback(
        android=android,
        cdm=SimpleNamespace(security_level=3),
        config=sample_config(),
        log=logging.getLogger("test.nf.playback"),
    )
    title = SimpleNamespace(id=80057281, data={"episodeId": 80057281})

    with caplog.at_level(logging.INFO):
        playback.request_manifest(title)

    info_messages = [record.getMessage() for record in caplog.records if record.levelno == logging.INFO]
    assert info_messages == [
        "Netflix SD manifest: requested 3 profiles; offered 1 video stream, maximum height 540p",
    ]


def test_manifest_summary_omits_absent_optional_fields_without_raising(caplog: pytest.LogCaptureFixture) -> None:
    msl = FakeMsl(
        {
            "links": {"license": {"href": "https://netflix.test/lic"}},
            "video_tracks": [{"streams": [{"downloadable_id": "v-1", "hdcpVersions": ["none"]}]}],
        }
    )
    playback = WebPlayback(
        msl=msl,  # type: ignore[arg-type]
        esn="NFCDIE-03-TEST",
        manifest_challenge="challenge-b64",
        user_auth={"scheme": "NETFLIXID", "authdata": {"netflixid": "a", "securenetflixid": "b"}},
        config=sample_config(),
    )
    title = SimpleNamespace(id=80057281, data={"id": 80057281})

    with caplog.at_level(logging.INFO):
        playback.request_manifest(title)

    info_messages = [record.getMessage() for record in caplog.records if record.levelno == logging.INFO]
    assert info_messages == ["Netflix manifest: requested 3 profiles; offered 1 video stream"]
    assert "level" not in info_messages[0]
    assert "HDCP" not in info_messages[0]
    assert "maximum height" not in info_messages[0]


def test_manifest_summary_never_logs_urls_tokens_esns_or_licence_data(caplog: pytest.LogCaptureFixture) -> None:
    kid = UUID("11111111-1111-1111-1111-111111111111")
    manifest = sample_manifest(1080, "https://netflix.test/lic?auth=secret-lic-token", kid)
    manifest["playbackContextId"] = "secret-playback-token"
    manifest["esn"] = "NFCDIE-03-SECRETESN"
    manifest["securityLevel"] = "https://evil.test/secret-level-token"
    manifest["hdcpVersion"] = "NFCDIE-03-SECRETHDCP"
    manifest["video_tracks"][0]["streams"][0]["urls"] = [  # type: ignore[index]
        {"url": "https://cdn.test/video.mp4?token=secret-stream-token"}
    ]
    manifest["video_tracks"][0]["streams"].extend(  # type: ignore[index]
        [
            {"downloadable_id": "v-unicode", "height": "²", "hdcpVersion": 10**400},
            {"downloadable_id": "v-huge", "res_h": "9" * 5000, "height": "9" * 5000},
        ]
    )
    pssh_bytes = manifest["video_tracks"][0]["drmHeader"]["bytes"]  # type: ignore[index]
    msl = FakeMsl(manifest)
    playback = WebPlayback(
        msl=msl,  # type: ignore[arg-type]
        esn="NFCDIE-03-SECRETESN",
        manifest_challenge="secret-challenge-b64",
        user_auth={
            "scheme": "NETFLIXID",
            "authdata": {"netflixid": "secret-nf-cookie", "securenetflixid": "secret-secure-cookie"},
        },
        config=sample_config(),
    )
    title = SimpleNamespace(id=80057281, data={"id": 80057281})

    with caplog.at_level(logging.INFO):
        playback.request_manifest(title)

    info_messages = [record.getMessage() for record in caplog.records if record.levelno == logging.INFO]
    assert len(info_messages) == 1
    logged = info_messages[0]
    assert logged == "Netflix manifest: requested 3 profiles; offered 3 video streams, maximum height 1080p"
    for forbidden in (
        "https://",
        "cdn.test",
        "netflix.test",
        "secret-lic-token",
        "secret-stream-token",
        "secret-playback-token",
        "secret-level-token",
        "secret-challenge-b64",
        "secret-nf-cookie",
        "secret-secure-cookie",
        "NFCDIE-03-SECRETESN",
        "NFCDIE-03-SECRETHDCP",
        kid.hex,
        str(pssh_bytes),
    ):
        assert forbidden not in logged
