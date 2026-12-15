"""Netflix web and Android playback adapters over MSL."""

from __future__ import annotations

import base64
import logging
import math
import re
import secrets
import struct
import threading
import time
from dataclasses import dataclass, field
from itertools import chain
from typing import Any, Protocol

import requests
from pyplayready.system.pssh import PSSH as PlayReadyManifestPssh
from pywidevine.cdm import Cdm
from pywidevine.pssh import PSSH
from downstream.downloader.core.cdm.detect import is_playready_cdm
from downstream.downloader.core.service import TrackRequest
from downstream.downloader.core.titles import Title_T
from downstream.downloader.core.tracks import Video

from downstream.services._common.payloads import JsonObject, PayloadValidator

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

_SECURITY_LEVEL_KEYS = ("deviceSecurityLevel", "securityLevel", "drmSecurityLevel")
_HDCP_KEYS = ("hdcpLevel", "hdcpVersion", "hdcpVersions", "maxHdcpVersion")
_POSITIVE_INT_RE = re.compile(r"^[0-9]{1,6}$")
_SECURITY_LEVEL_RE = re.compile(r"^[A-Za-z]{0,4}\d{1,5}$")
_HDCP_VERSION_RE = re.compile(r"^(?:HDCP[-_ ]?)?(\d{1,2}(?:[._]\d{1,2})?)$", re.IGNORECASE)


def _positive_int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, float) and math.isfinite(value) and value >= 1:
        return int(value)
    if isinstance(value, str) and _POSITIVE_INT_RE.fullmatch(value):
        parsed = int(value)
        return parsed if parsed > 0 else None
    return None


def _parse_security_level(value: object) -> str | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return str(value) if 0 < value <= 99999 else None
    if isinstance(value, str):
        text = value.strip()
        if _SECURITY_LEVEL_RE.fullmatch(text):
            return text
    return None


def _parse_single_hdcp_version(value: object) -> str | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        if not (0 < value < 100):
            return None
        text = str(value)
    elif isinstance(value, float):
        if not math.isfinite(value) or not (0 < value < 100):
            return None
        text = str(value)
    elif isinstance(value, str):
        text = value.strip()
    else:
        return None
    match = _HDCP_VERSION_RE.fullmatch(text)
    if match is None:
        return None
    version = match.group(1).replace("_", ".")
    if not any(part != "0" for part in version.split(".")):
        return None
    return version


def _parse_hdcp_versions(value: object) -> list[str]:
    if isinstance(value, list):
        versions: list[str] = []
        for item in value:
            if not isinstance(item, list):
                parsed = _parse_single_hdcp_version(item)
                if parsed is not None:
                    versions.append(parsed)
        return versions
    parsed = _parse_single_hdcp_version(value)
    return [parsed] if parsed is not None else []


def _first_security_level(mapping: dict[str, object]) -> str | None:
    for key in _SECURITY_LEVEL_KEYS:
        parsed = _parse_security_level(mapping.get(key))
        if parsed is not None:
            return parsed
    return None


def _hdcp_versions_from(mapping: dict[str, object]) -> list[str]:
    versions: list[str] = []
    for key in _HDCP_KEYS:
        versions.extend(_parse_hdcp_versions(mapping.get(key)))
    return versions


def _summarize_manifest(manifest: JsonObject) -> tuple[int, int | None, str | None, str | None]:
    video_streams = 0
    max_height: int | None = None
    security_level = _first_security_level(manifest)
    hdcp_versions = _hdcp_versions_from(manifest)

    track_groups = manifest.get("video_tracks")
    if isinstance(track_groups, list):
        for group in track_groups:
            if not isinstance(group, dict):
                continue
            if security_level is None:
                security_level = _first_security_level(group)
            if security_level is None and isinstance(group.get("drmHeader"), dict):
                security_level = _first_security_level(group["drmHeader"])
            hdcp_versions.extend(_hdcp_versions_from(group))
            streams = group.get("streams")
            if not isinstance(streams, list):
                continue
            for stream in streams:
                if not isinstance(stream, dict):
                    continue
                video_streams += 1
                height = _positive_int(stream.get("res_h"))
                if height is None:
                    height = _positive_int(stream.get("height"))
                if height is not None and (max_height is None or height > max_height):
                    max_height = height
                if security_level is None:
                    security_level = _first_security_level(stream)
                hdcp_versions.extend(_hdcp_versions_from(stream))

    hdcp_version = (
        max(hdcp_versions, key=lambda version: tuple(int(part) for part in version.split(".")))
        if hdcp_versions
        else None
    )
    return video_streams, max_height, security_level, hdcp_version


def _format_manifest_summary(
    manifest: JsonObject,
    *,
    requested_profiles: int,
    label: str = "manifest",
) -> str:
    video_streams, max_height, security_level, hdcp_version = _summarize_manifest(manifest)
    profile_word = "profile" if requested_profiles == 1 else "profiles"
    stream_word = "video stream" if video_streams == 1 else "video streams"
    offered = f"offered {video_streams} {stream_word}"
    if max_height is not None:
        offered = f"{offered}, maximum height {max_height}p"
    parts = [f"requested {requested_profiles} {profile_word}", offered]
    if security_level is not None:
        parts.append(f"level {security_level}")
    if hdcp_version is not None:
        parts.append(f"HDCP {hdcp_version}")
    return f"Netflix {label}: {'; '.join(parts)}"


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
    """Build the web playercore's canned bootstrap PlayReady header as a base64 ``pssh`` box.

    The v4 cadmium flow fingerprints this constant (playercore 6.0065.492.911 ships it
    to every client): a matching challenge is what makes Netflix issue the cadToken.
    The box layout is written by hand because pyplayready's PSSH has no constructor for it.
    """
    xml = (
        '<WRMHEADER xmlns="http://schemas.microsoft.com/DRM/2007/03/PlayReadyHeader" version="4.2.0.0">'
        '<DATA><PROTECTINFO><KIDS><KID ALGID="AESCTR" VALUE="AAAAAMYExIEAAAAAAAAAAA=="></KID></KIDS>'
        "</PROTECTINFO><LA_URL>http://capprsvr06/silverlight5/rightsmanager.asmx</LA_URL>"
        "<LUI_URL>http://capprsvr06/silverlight5/rightsmanager.asmx</LUI_URL>"
        "<DECRYPTORSETUP>ONDEMAND</DECRYPTORSETUP></DATA></WRMHEADER>"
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
        # PlayReady CDMs downstream can load do not accept it.
        challenge = cdm.get_license_challenge(session_id, pssh.wrm_headers[0])
    finally:
        cdm.close(session_id)
    return base64.b64encode(challenge.encode() if isinstance(challenge, str) else challenge).decode()


# Playercore version the v4 cadmium flow identifies as; shipped publicly on the CDN.
WEB_CLIENT_VERSION = "6.0065.492.911"


def _v2_stream(stream: JsonObject, *, video: bool) -> JsonObject:
    translated = dict(stream)
    translated["content_profile"] = stream.get("contentProfile")
    translated["downloadable_id"] = stream.get("downloadableId")
    if video:
        translated["res_w"] = stream.get("resW")
        translated["res_h"] = stream.get("resH")
        if "framerateValue" in stream:
            translated["framerate_value"] = stream.get("framerateValue")
        if "framerateScale" in stream:
            translated["framerate_scale"] = stream.get("framerateScale")
    return translated


def _v2_manifest(manifest: JsonObject) -> JsonObject:
    """Translate a camelCase cadmium v4 manifest into the v2 shape the service parses."""
    translated = dict(manifest)
    translated["video_tracks"] = [
        {
            **group,
            "streams": [
                _v2_stream(stream, video=True) for stream in _require_list(group.get("streams"), "video streams")
            ],
        }
        for group in _require_list(manifest.get("videoTracks"), "video tracks")
    ]
    translated["audio_tracks"] = [
        {**track, "streams": [_v2_stream(stream, video=False) for stream in track.get("streams") or []]}
        for track in manifest.get("audioTracks") or []
    ]
    translated["timedtexttracks"] = [
        {**track, "ttDownloadables": track.get("downloadables")} for track in manifest.get("textTracks") or []
    ]
    return translated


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
    if isinstance(viewable_id, bool) or not isinstance(viewable_id, (int, str)):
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
    log: Any = field(default_factory=lambda: logging.getLogger("NF"))
    # v4 cadmium flow state: issued by the manifest bootstrap, spent on the license call.
    cad_token: str | None = None
    xid: str | None = None
    _v4_lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)
    _v4_sessions: dict[str, tuple[str, str]] = field(default_factory=dict, init=False, repr=False)
    _v4_sessions_by_xid: dict[str, str] = field(default_factory=dict, init=False, repr=False)
    _last_v4_xid: int = field(default=0, init=False, repr=False)

    def _next_v4_xid(self) -> str:
        candidate = int(str(time.time_ns())[:18])
        with self._v4_lock:
            if candidate <= self._last_v4_xid:
                candidate = self._last_v4_xid + 1
            self._last_v4_xid = candidate
        return str(candidate)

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
        log: Any = None,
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
            log=log if log is not None else logging.getLogger("NF"),
        )

    def request_manifest(self, title: Title_T) -> JsonObject:
        profiles_config = _require_object(self.config.get("profiles"), "profile configuration")
        # HEVC and UHD profiles live under video_uhd, so the PlayReady request has
        # to include them or Netflix is never asked for the 2160p ladder.
        kinds = ["video", "audio", "subtitles"]
        if self.playready_challenge is not None:
            kinds.append("video_uhd")
        profile_groups = [
            _require_list(profiles_config.get(kind), f"{kind} profiles") for kind in kinds if profiles_config.get(kind)
        ]
        profiles = sorted({_require_string(value, "profile") for value in chain.from_iterable(profile_groups)})
        _, viewable_id = _viewable_id(title)
        # PlayReady unlocks the full ladder through the v4 cadmium flow; Widevine
        # stays on the capped v2 web path.
        if self.playready_challenge is not None:
            return self._request_manifest_v4(viewable_id, profiles)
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
        manifest = _require_object(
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
        self.log.info(_format_manifest_summary(manifest, requested_profiles=len(profiles)))
        return manifest

    def _request_manifest_v4(self, viewable_id: int | str, profiles: list[str]) -> JsonObject:
        """Cadmium v4: bootstrap with the canned challenge for a cadToken, then the licensed manifest.

        Netflix stopped trusting publicly-shared PlayReady device certificates on the
        web flow (December 2026); the cadToken binds the session to the CDM's genuine cert,
        which is what lifts the 540p cap.
        """
        xid = self._next_v4_xid()
        parameters: JsonObject = {
            "type": "standard",
            "manifestVersion": "v4",
            "viewableId": viewable_id,
            "profiles": profiles,
            "flavor": "STANDARD",
            "drmType": "playready",
            "drmVersion": 30,
            "usePsshBox": True,
            "isBranching": False,
            "useHttpsStreams": True,
            "supportsUnequalizedDownloadables": True,
            "imageSubtitleHeight": 1080,
            "uiPlatform": "SHAKTI",
            "clientVersion": WEB_CLIENT_VERSION,
            "platform": "143.0.0.0",
            "osName": "windows",
            "osVersion": "10.0",
            "deviceSecurityLevel": "3000",
            "licenseType": "standard",
            "titleSpecificData": {str(viewable_id): {"unletterboxed": False}},
            "preferAssistiveAudio": False,
            "isUIAutoPlay": False,
            "isNonMember": False,
            "liveMetadataFormat": "INDEXED_SEGMENT_TEMPLATE",
            "useBetterTextUrls": True,
            "supportsNetflixMediaEvents": True,
            "scheduleEntryDirectivesCapability": ["STOP_STREAMING"],
            "supportsAdBreakHydration": True,
            "liveAdsCapability": "replace",
            "contentPlaygraph": ["start"],
            "videoOutputInfo": [
                {
                    "type": "DigitalVideoOutputDescriptor",
                    "outputType": "unknown",
                    "supportedHdcpVersions": ["2.2"],
                    "isHdcpEngaged": True,
                }
            ],
            "showAllSubDubTracks": True,
            "xid": xid,
        }
        application_data: JsonObject = {
            "version": 2,
            "url": "manifest",
            "id": int(time.time()),
            "esn": self.esn,
            "languages": ["en-US"],
            "clientVersion": WEB_CLIENT_VERSION,
            "params": parameters,
            "common": {"drmType": "playready", "challenge": self.playready_challenge},
        }
        request_with_common = getattr(self.msl, "request_with_common", None)
        if callable(request_with_common):
            common_raw, _ = request_with_common(
                endpoint_url(self.config, "manifest_bootstrap"),
                params={"reqAttempt": 1, "reqName": "manifest"},
                application_data=application_data,
                user_auth=self.user_auth,
            )
            common = common_raw or {}
        else:
            self.msl.request(
                endpoint_url(self.config, "manifest_bootstrap"),
                params={"reqAttempt": 1, "reqName": "manifest"},
                application_data=application_data,
                user_auth=self.user_auth,
            )
            common = self.msl.last_common or {}
        cad_token = common.get("cadToken")
        if not isinstance(cad_token, str) or not cad_token:
            raise ValueError("Netflix did not issue a cadToken for the PlayReady manifest bootstrap")
        licensed_parameters: JsonObject = {
            **parameters,
            "challenges": {
                "default": [
                    {
                        "drmSessionId": "session",
                        "clientTime": int(time.time()),
                        "challengeBase64": self.playready_challenge,
                    }
                ]
            },
            "profileGroups": [{"name": "default", "profiles": profiles}],
        }
        manifest = _require_object(
            self.msl.request(
                endpoint_url(self.config, "manifest"),
                params={"reqAttempt": 1, "reqName": "licensedManifest"},
                application_data={
                    **application_data,
                    "url": "licensedManifest",
                    "params": licensed_parameters,
                    "common": {"cadToken": cad_token},
                },
                user_auth=self.user_auth,
            ),
            "manifest",
        )
        translated = _v2_manifest(manifest)
        translated["_v4_xid"] = xid
        links = translated.get("links")
        license_link = links.get("license") if isinstance(links, dict) else None
        license_href = license_link.get("href") if isinstance(license_link, dict) else None
        with self._v4_lock:
            self._v4_sessions_by_xid[xid] = cad_token
            if isinstance(license_href, str) and license_href:
                self._v4_sessions[license_href] = (cad_token, xid)
            self.cad_token = cad_token
            self.xid = xid
        self.log.info(_format_manifest_summary(translated, requested_profiles=len(profiles)))
        return translated

    def request_license(
        self,
        *,
        challenge: bytes,
        license_url: str,
        xid: str | None = None,
    ) -> object:
        resolved_cad: str | None = None
        resolved_xid: str | None = None
        with self._v4_lock:
            if xid is not None and xid in self._v4_sessions_by_xid:
                resolved_cad = self._v4_sessions_by_xid[xid]
                resolved_xid = xid
            elif license_url in self._v4_sessions:
                resolved_cad, resolved_xid = self._v4_sessions[license_url]
            else:
                resolved_cad = self.cad_token
                resolved_xid = self.xid
        if self.playready_challenge is not None and resolved_cad is not None and resolved_xid is not None:
            return self.msl.request(
                endpoint_url(self.config, "license"),
                params={"reqAttempt": 1, "reqName": "license"},
                application_data={
                    "version": 2,
                    "url": license_url,
                    "id": int(time.time()),
                    "esn": self.esn,
                    "languages": ["en-US"],
                    "clientVersion": WEB_CLIENT_VERSION,
                    "params": [
                        {
                            "drmSessionId": "session",
                            "clientTime": int(time.time()),
                            "challengeBase64": base64.b64encode(challenge).decode(),
                            "xid": resolved_xid,
                        }
                    ],
                    "echo": "drmSessionId",
                    "common": {"cadToken": resolved_cad},
                },
                user_auth=self.user_auth,
            )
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
    track_request: TrackRequest = field(default_factory=TrackRequest)

    def request_manifest(self, title: Title_T) -> JsonObject:
        profiles_config = _require_object(self.config.get("profiles"), "profile configuration")
        request = self.track_request
        # Every HEVC and DV profile is in the UHD request, so only an SDR, non-H.265 run capped at 1080p can skip it.
        sdr_hd_only = (
            bool(request.qualities)
            and max(request.qualities) <= 1080
            and set(request.ranges) == {Video.Range.SDR}
            and Video.Codec.HEVC not in request.codecs
        )
        is_l1 = getattr(self.cdm, "security_level", None) == 1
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

        def application_data(profiles: list[str]) -> JsonObject:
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

        def fetch_manifest(video_kind: str, label: str) -> JsonObject:
            profiles = base_profiles + [
                _require_string(value, "profile")
                for value in _require_list(profiles_config.get(video_kind), f"{video_kind} profiles")
            ]
            manifest = _require_object(
                self.android.msl.request(
                    manifest_endpoint,
                    params={},
                    application_data=application_data(profiles),
                    user_auth=self.android.user_auth,
                ),
                label,
            )
            self.log.info(_format_manifest_summary(manifest, requested_profiles=len(profiles), label=label))
            return manifest

        sd_manifest = fetch_manifest("video_sd", "SD manifest")
        hd_manifest: JsonObject | None = None
        try:
            hd_manifest = fetch_manifest("video_hd", "HD manifest")
        except ValueError as error:
            # Match the stable playapi code with a digit boundary so playapi-5350 stays fatal (#142).
            no_hd = title_data.get("hd") is False and not isinstance(error, MslError)
            if no_hd and re.search(r"playapi-105(?!\d)", str(error)):
                self.log.warning("Netflix has no HD version of this title; continuing with the SD manifest")
                return sd_manifest
            if not re.search(r"playapi-535(?!\d)", str(error)):
                raise
            if not is_l1:
                self.log.warning("Netflix capped this title below the HD ladder; continuing with the SD manifest")
                return sd_manifest
            self.log.warning("Netflix capped the HD ladder; checking the separate UHD ladder")

        enhancement_manifests = [hd_manifest] if hd_manifest is not None else []
        # A capped H.264 ladder leaves the UHD ladder's HEVC rungs as the only HD, so only a served HD ladder lets UHD go.
        if is_l1 and (hd_manifest is None or not sdr_hd_only):
            try:
                enhancement_manifests.append(fetch_manifest("video_uhd", "UHD manifest"))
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
