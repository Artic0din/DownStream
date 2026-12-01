"""Netflix web and Android playback adapters over MSL."""

from __future__ import annotations

import base64
import re
import secrets
import struct
import time
from dataclasses import dataclass
from itertools import chain
from typing import Any, Protocol

import requests
from pyplayready.system.pssh import PSSH as PlayReadyManifestPssh
from pywidevine.cdm import Cdm
from pywidevine.pssh import PSSH
from unshackle.core.cdm.detect import is_playready_cdm
from unshackle.core.titles import Title_T

from payloads import JsonObject, PayloadValidator

from .android import AndroidSession
from .msl import HttpSession, MslClient, MslError, require_https


MANIFEST_PSSH_DATA = bytes.fromhex("080112100000000003d267490000000000000000")

# Netflix only returns the 1080p and 2160p ladders for a manifest request whose
# challenge is a PlayReady one. A Widevine challenge is accepted but capped at
# playapi-535 "maximum video height exceeded" (540p).
PLAYREADY_SYSTEM_ID = bytes.fromhex("9a04f07998404286ab92e65be0885f95")

_PAYLOAD = PayloadValidator("Netflix")
_require_object = _PAYLOAD.object
_require_list = _PAYLOAD.list
_require_string = _PAYLOAD.string


class PlaybackClient(Protocol):
    """Unified playback contract implemented by both Netflix web and Android adapters."""

    def request_manifest(self, title: Title_T) -> JsonObject: ...

    def request_license(self, *, challenge: bytes, license_url: str) -> object: ...


def endpoint_url(config: JsonObject, name: str) -> str:
    """Resolve and HTTPS-validate a named Netflix endpoint from service config."""
    endpoints = _require_object(config.get("endpoints"), "endpoint configuration")
    return require_https(_require_string(endpoints.get(name), f"{name} endpoint"), name)


def create_manifest_challenge(cdm: Any, certificate: str | None) -> str:
    """Generate the Widevine streaming challenge sent with web manifest requests."""
    pssh = PSSH.new(system_id=Cdm.uuid, init_data=MANIFEST_PSSH_DATA)
    session_id = cdm.open()
    try:
        if certificate is not None:
            cdm.set_service_certificate(session_id, certificate)
        challenge = cdm.get_license_challenge(
            session_id,
            pssh,
            license_type="STREAMING",
            privacy_mode=certificate is not None,
        )
    finally:
        cdm.close(session_id)
    return base64.b64encode(challenge).decode()


def playready_manifest_init_data() -> str:
    """Build a minimal PlayReady WRM header as a base64 ``pssh`` box.

    Netflix does not tie the manifest challenge to a title, so any well-formed
    WRM header with a 16-byte KID works. The box layout is written by hand
    because pyplayready's PSSH has no constructor for it.
    """
    xml = (
        '<WRMHEADER xmlns="http://schemas.microsoft.com/DRM/2007/03/PlayReadyHeader" version="4.0.0.0">'
        f"<DATA><PROTECTINFO><KEYLEN>16</KEYLEN><ALGID>AESCTR</ALGID></PROTECTINFO>"
        f"<KID>{base64.b64encode(bytes(16)).decode()}</KID></DATA></WRMHEADER>"
    ).encode("utf-16-le")
    record = struct.pack("<HH", 1, len(xml)) + xml
    init_data = struct.pack("<IH", 6 + len(record), 1) + record
    # Layout: 8 bytes size+type, 4 version/flags, 16 system ID, 4 data size, data.
    # shortcut: hand-written box, correct only for a 4.0.0.0 WRM header with one
    # record; upgrade to a library builder if a second box shape is ever needed.
    box_size = 8 + 4 + 16 + 4 + len(init_data)
    box = (
        struct.pack(">I", box_size)
        + b"pssh"
        + b"\x00\x00\x00\x00"
        + PLAYREADY_SYSTEM_ID
        + struct.pack(">I", len(init_data))
        + init_data
    )
    return base64.b64encode(box).decode()


def create_playready_manifest_challenge(cdm: Any) -> str:
    """Generate the PlayReady streaming challenge that unlocks the 4K ladder."""
    pssh = PlayReadyManifestPssh(playready_manifest_init_data())
    session_id = cdm.open()
    try:
        # No rev_lists argument: it is pyplayready's default, and the remote
        # PlayReady CDMs unshackle can load do not accept it.
        challenge = cdm.get_license_challenge(session_id, pssh.wrm_headers[0])
    finally:
        cdm.close(session_id)
    return base64.b64encode(challenge.encode() if isinstance(challenge, str) else challenge).decode()


def extract_license_response(result: object) -> str:
    """Validate an MSL licence response list and extract its base64 licence payload."""
    responses = _require_list(result, "licence response")
    if not responses:
        raise ValueError("Netflix returned no licence response")
    response = _require_object(responses[0], "licence response")
    if "error" in response:
        raise ValueError(f"Netflix licence request failed: {response['error']}")
    return _require_string(response.get("licenseResponseBase64"), "licence payload")


def has_usable_subtitle_tracks(value: object, label: str) -> bool:
    if not value:
        return False
    for track_value in _require_list(value, f"{label} tracks"):
        track = _require_object(track_value, f"{label} track")
        if not track.get("isNoneTrack") and track.get("hydrated") is True:
            return True
    return False


def _viewable_id(title: Title_T) -> tuple[JsonObject, int | str]:
    title_data = _require_object(title.data, "title data")
    viewable_id = title_data.get("episodeId", title_data.get("id", title.id))
    if not isinstance(viewable_id, (int, str)):
        raise ValueError("Netflix returned invalid viewable ID")
    return title_data, viewable_id


def merge_android_manifests(
    sd_manifest: JsonObject,
    hd_manifest: JsonObject | None,
    enhancement_manifests: list[JsonObject],
) -> JsonObject:
    """Merge SD, HD, and optional UHD Android manifests while keeping SD DRM/license context.

    Only the SD response's PSSH and license URL accept the Widevine challenge
    (the HD URL fails with playapi-1049 NoKeysInLicenseResponse). Higher-tier
    video track groups keep their own per-stream KIDs but inherit the SD DRM header.
    """
    sd_groups = _require_list(sd_manifest.get("video_tracks"), "SD video tracks")
    merged = dict(enhancement_manifests[-1])
    if not has_usable_subtitle_tracks(merged.get("timedtexttracks"), "UHD subtitle"):
        merged["timedtexttracks"] = []
    if hd_manifest is not None:
        for kind in ("audio_tracks", "timedtexttracks"):
            hd_tracks = hd_manifest.get(kind)
            if merged.get(kind) or not hd_tracks:
                continue
            if kind == "timedtexttracks" and not has_usable_subtitle_tracks(hd_tracks, "HD subtitle"):
                continue
            merged[kind] = hd_tracks
    merged["video_tracks"] = list(sd_groups)
    enhancement_groups = [
        group
        for manifest in enhancement_manifests
        for group in _require_list(manifest.get("video_tracks"), "enhancement video tracks")
    ]
    if enhancement_groups:
        if not sd_groups:
            raise ValueError("Netflix returned no SD video tracks for the DRM header")
        sd_group = _require_object(sd_groups[0], "SD video track group")
        sd_header = _require_object(sd_group.get("drmHeader"), "SD DRM header")
        for group_value in enhancement_groups:
            group = _require_object(group_value, "enhancement video track group")
            enhancement_header = _require_object(group.get("drmHeader"), "enhancement DRM header")
            PSSH(_require_string(enhancement_header.get("bytes"), "enhancement DRM header bytes"))
            merged["video_tracks"].append({**group, "drmHeader": sd_header})
    merged["links"] = _require_object(sd_manifest.get("links"), "SD manifest links")
    if not merged.get("audio_tracks"):
        merged["audio_tracks"] = sd_manifest.get("audio_tracks", [])
    if not merged.get("timedtexttracks"):
        merged["timedtexttracks"] = sd_manifest.get("timedtexttracks", [])
    return merged


@dataclass
class WebPlayback:
    """Cookie-authenticated Netflix web-player MSL playback adapter."""

    msl: MslClient
    esn: str
    manifest_challenge: str
    user_auth: JsonObject
    config: JsonObject
    playready_challenge: str | None = None

    @classmethod
    def create(
        cls,
        *,
        session: HttpSession,
        cdm: Any,
        config: JsonObject,
        netflix_id: str,
        secure_netflix_id: str,
        certificate: str | None,
    ) -> WebPlayback:
        esn = f"NFCDIE-03-{secrets.token_hex(15).upper()}"
        # Pick the challenge for the loaded CDM: only a Widevine CDM can build a
        # Widevine challenge, and only a PlayReady CDM the PlayReady one that
        # unlocks the 1080p/2160p ladders.
        playready = is_playready_cdm(cdm)
        manifest_challenge = "" if playready else create_manifest_challenge(cdm, certificate)
        playready_challenge = create_playready_manifest_challenge(cdm) if playready else None
        msl = MslClient.handshake(session, endpoint_url(config, "manifest"), esn)
        user_auth: JsonObject = {
            "scheme": "NETFLIXID",
            "authdata": {"netflixid": netflix_id, "securenetflixid": secure_netflix_id},
        }
        return cls(
            msl=msl,
            esn=esn,
            manifest_challenge=manifest_challenge,
            playready_challenge=playready_challenge,
            user_auth=user_auth,
            config=config,
        )

    def request_manifest(self, title: Title_T) -> JsonObject:
        profiles_config = _require_object(self.config.get("profiles"), "profile configuration")
        # HEVC and UHD profiles live under video_uhd, so the PlayReady request has
        # to include them or Netflix is never asked for the 2160p ladder.
        kinds = ["video", "audio", "subtitles"]
        if self.playready_challenge is not None:
            kinds.append("video_uhd")
        profile_groups = [
            _require_list(profiles_config.get(kind), f"{kind} profiles")
            for kind in kinds
            if profiles_config.get(kind)
        ]
        profiles = sorted({_require_string(value, "profile") for value in chain.from_iterable(profile_groups)})
        _, viewable_id = _viewable_id(title)
        # PlayReady unlocks the full ladder; Widevine stays on the capped web path.
        if self.playready_challenge is not None:
            challenge, drm_type, drm_version = self.playready_challenge, "playready", 30
        else:
            challenge, drm_type, drm_version = self.manifest_challenge, "widevine", 25
        parameters: JsonObject = {
            "clientVersion": "6.0051.090.911",
            "challenge": challenge,
            "challanges": {"default": challenge},
            "contentPlaygraph": ["v2"],
            "deviceSecurityLevel": "3000",
            "drmType": drm_type,
            "drmVersion": drm_version,
            "flavor": "STANDARD",
            "licenseType": "standard",
            "manifestVersion": "v2",
            "osName": "windows",
            "osVersion": "10.0",
            "platform": "138.0.0.0",
            "profiles": profiles,
            "profilesGroups": [{"name": "default", "profiles": profiles}],
            "supportsPartialHydration": False,
            "titleSpecificData": {str(viewable_id): {"unletterboxed": False}},
            "type": "standard",
            "uiPlatform": "SHAKTI",
            "useBetterTextUrls": True,
            "useHttpsStreams": True,
            "usePsshBox": True,
            "videoOutputInfo": [
                {
                    "type": "DigitalVideoOutputDescriptor",
                    "outputType": "unknown",
                    "supportedHdcpVersions": ["2.2"],
                    "isHdcpEngaged": True,
                }
            ],
            "viewableId": viewable_id,
            "xid": str(int(time.time() * 1000)),
            "showAllSubDubTracks": True,
        }
        return _require_object(
            self.msl.request(
                endpoint_url(self.config, "manifest"),
                params={"reqAttempt": 1, "reqPriority": 10, "reqName": "manifest"},
                application_data={
                    "version": 2,
                    "url": "manifest",
                    "id": int(time.time()),
                    "esn": self.esn,
                    "languages": ["en-US"],
                    "clientVersion": "6.0026.291.011",
                    "params": parameters,
                },
                user_auth=self.user_auth,
            ),
            "manifest",
        )

    def request_license(self, *, challenge: bytes, license_url: str) -> object:
        return self.msl.request(
            endpoint_url(self.config, "license"),
            params={"reqAttempt": 1, "reqName": "license"},
            application_data={
                "version": 2,
                "url": license_url,
                "id": int(time.time() * 10000),
                "esn": self.esn,
                "languages": ["en-US"],
                "clientVersion": "6.0026.291.011",
                "params": [
                    {
                        "sessionId": base64.b64encode(secrets.token_bytes(16)).decode(),
                        "clientTime": int(time.time()),
                        "challengeBase64": base64.b64encode(challenge).decode(),
                        "xid": str(int(time.time() * 1000)),
                    }
                ],
                "echo": "sessionId",
            },
            user_auth=self.user_auth,
        )


@dataclass
class AndroidPlayback:
    """Credential-authenticated Netflix Android Widevine playback adapter (SD + HD + L1 UHD)."""

    android: AndroidSession
    cdm: Any
    config: JsonObject
    log: Any

    def request_manifest(self, title: Title_T) -> JsonObject:
        profiles_config = _require_object(self.config.get("profiles"), "profile configuration")
        base_profiles = sorted(
            {
                _require_string(value, "profile")
                for value in chain.from_iterable(
                    _require_list(profiles_config.get(kind), f"{kind} profiles") for kind in ("audio", "subtitles")
                )
            }
        )
        title_data, viewable_id = _viewable_id(title)
        manifest_endpoint = endpoint_url(self.config, "manifest")

        def application_data(video_kind: str) -> JsonObject:
            profiles = base_profiles + [
                _require_string(value, "profile")
                for value in _require_list(profiles_config.get(video_kind), f"{video_kind} profiles")
            ]
            return {
                "version": 2,
                "url": "/manifest",
                "id": int(time.time() * 1000000),
                "languages": ["en-US"],
                "params": {
                    "type": "standard",
                    "manifestVersion": "v2",
                    "viewableId": viewable_id,
                    "profiles": profiles,
                    "flavor": "STANDARD",
                    "drmType": "widevine",
                    "drmVersion": 25,
                    "usePsshBox": True,
                    "isBranching": False,
                    "useHttpsStreams": True,
                    "imageSubtitleHeight": 1080,
                    "supportsPreReleasePin": True,
                    "showAllSubDubTracks": True,
                    "videoOutputInfo": [
                        {
                            "type": "DigitalVideoOutputDescriptor",
                            "outputType": "unknown",
                            "supportedHdcpVersions": ["2.2"],
                            "isHdcpEngaged": True,
                        }
                    ],
                    "titleSpecificData": {str(viewable_id): {"unletterboxed": True}},
                    "isUIAutoPlay": True,
                    "isNonMember": False,
                    "desiredVmaf": "plus_lts",
                    "desiredSegmentVmaf": "plus_lts",
                    "requestSegmentVmaf": False,
                    "contentPlaygraph": ["v2"],
                    "useBetterTextUrls": True,
                },
            }

        sd_manifest = _require_object(
            self.android.msl.request(
                manifest_endpoint,
                params={},
                application_data=application_data("video_sd"),
                user_auth=self.android.user_auth,
            ),
            "SD manifest",
        )
        hd_manifest: JsonObject | None = None
        try:
            hd_manifest = _require_object(
                self.android.msl.request(
                    manifest_endpoint,
                    params={},
                    application_data=application_data("video_hd"),
                    user_auth=self.android.user_auth,
                ),
                "HD manifest",
            )
        except ValueError as error:
            # Match the stable playapi code with a digit boundary so playapi-5350 stays fatal (#142).
            no_hd = title_data.get("hd") is False and not isinstance(error, MslError)
            if no_hd and re.search(r"playapi-105(?!\d)", str(error)):
                self.log.warning("Netflix has no HD version of this title; continuing with the SD manifest")
                return sd_manifest
            if not re.search(r"playapi-535(?!\d)", str(error)):
                raise
            if getattr(self.cdm, "security_level", None) != 1:
                self.log.warning("Netflix capped this title below the HD ladder; continuing with the SD manifest")
                return sd_manifest
            self.log.warning("Netflix capped the HD ladder; checking the separate UHD ladder")

        enhancement_manifests = [hd_manifest] if hd_manifest is not None else []
        if getattr(self.cdm, "security_level", None) == 1:
            try:
                enhancement_manifests.append(
                    _require_object(
                        self.android.msl.request(
                            manifest_endpoint,
                            params={},
                            application_data=application_data("video_uhd"),
                            user_auth=self.android.user_auth,
                        ),
                        "UHD manifest",
                    )
                )
            except MslError:
                raise
            except (requests.ConnectionError, requests.Timeout):
                if hd_manifest is None:
                    self.log.warning("Netflix UHD request failed in transit; continuing with the SD manifest")
                    return sd_manifest
                self.log.warning("Netflix UHD request failed in transit; continuing with the HD manifest")
            except ValueError as error:
                if not re.search(r"playapi-(?:105|535)(?!\d)", str(error)):
                    raise
                if hd_manifest is None:
                    self.log.warning("Netflix capped both HD and UHD ladders; continuing with the SD manifest")
                    return sd_manifest
                self.log.warning("Netflix did not offer a UHD ladder; continuing with the HD manifest")

        return merge_android_manifests(sd_manifest, hd_manifest, enhancement_manifests)

    def request_license(self, *, challenge: bytes, license_url: str) -> object:
        return self.android.msl.request(
            endpoint_url(self.config, "manifest"),
            params={},
            application_data={
                "version": 2,
                "url": license_url,
                "id": int(time.time() * 10000),
                "esn": self.android.esn,
                "languages": ["en-US"],
                "params": [
                    {
                        "sessionId": str(time.time()).replace(".", "")[:-2],
                        "clientTime": int(time.time()),
                        "challengeBase64": base64.b64encode(challenge).decode(),
                        "xid": str(int((int(time.time()) + 0.1612) * 1000)),
                    }
                ],
                "echo": "drmsessionId",
            },
            user_auth=self.android.user_auth,
        )
