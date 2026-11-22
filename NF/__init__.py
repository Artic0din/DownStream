"""Netflix service for title IDs and netflix.com title or watch URLs."""

from __future__ import annotations

import base64
import fcntl
import json
import os
import re
import secrets
import threading
import time
import zlib
from contextlib import contextmanager
from collections.abc import Generator
from http.cookiejar import CookieJar
from itertools import chain
from pathlib import Path
from typing import cast
from urllib.parse import urlsplit

import click
from langcodes import Language
from pywidevine.cdm import Cdm
from pywidevine.pssh import PSSH
import requests
import yaml

from unshackle.core.cdm.detect import is_widevine_cdm
from unshackle.core.cacher import Cacher
from unshackle.core.config import config as unshackle_config
from unshackle.core.constants import AnyTrack
from unshackle.core.authentication import AuthenticationFailure, AuthenticationObservation, AuthenticationState
from unshackle.core.credential import Credential
from unshackle.core.drm import Widevine
from unshackle.core.search_result import SearchResult
from unshackle.core.service import Service
from unshackle.core.title_cacher import get_account_hash
from unshackle.core.titles import Episode, Movie, Movies, Series, Title_T, Titles_T
from unshackle.core.tracks import Audio, Chapter, Chapters, Subtitle, Tracks, Video
import retry_log_filter  # noqa: F401
from session_files import (
    ensure_user_active,
    exclusive_session_lock,
    read_private_json,
    write_private_json,
    UnsafeSessionFileError,
)

from .android import AndroidSession
from .msl import MslClient, MslError, require_https


JsonObject = dict[str, object]
Number = int | float
MANIFEST_PSSH_DATA = bytes.fromhex("080112100000000003d267490000000000000000")


def _android_cache_checksum(payload: JsonObject) -> int:
    encoded = json.dumps(payload, separators=(",", ":"), sort_keys=True)
    return zlib.crc32(encoded.encode("utf8"))


def _android_master_token(data: object) -> object:
    keys = data.get("keys") if isinstance(data, dict) else None
    return keys.get("master_token") if isinstance(keys, dict) else None


# The website's search page runs the pre-persisted GraphQL document SearchPageQueryResults
# against the shakti gateway. The gateway only accepts registered query IDs, and the ID
# rotates with the akira web bundle, so a fresh ID is recovered from the bundle when the
# pinned one goes stale. This ID is from akiraClient.8e5102af0e27a1fbe1d1.js (2026-11).
GRAPHQL_PERSISTED_QUERY_ID = "a55510de-dd9d-4698-929b-05d6579e6496"
GRAPHQL_PERSISTED_QUERY_VERSION = 102
GRAPHQL_QUERY_ID_CACHE_KEY = "graphql_search_query_id"
SEARCH_VIDEO_ENTITY_KINDS = ["MOVIE", "SHOW", "EPISODE", "SEASON", "SUPPLEMENTAL", "SPORT_EVENT"]
SEARCH_ARTWORK_PARAMS: JsonObject = {
    "artworkType": "SDP",
    "dimension": {"width": 342, "height": 192},
    "features": {"enableLockBadgeChecks": True, "fallbackStrategy": "STILL"},
}
USER_REAUTH_RESPONSE_CODES = frozenset({4, 7, 10})
_TITLE_CACHE_THREAD_LOCKS: dict[str, threading.Lock] = {}
_TITLE_CACHE_THREAD_LOCKS_GUARD = threading.Lock()


def _title_cache_thread_lock(cache_path: Path) -> threading.Lock:
    key = str(cache_path.resolve())
    with _TITLE_CACHE_THREAD_LOCKS_GUARD:
        return _TITLE_CACHE_THREAD_LOCKS.setdefault(key, threading.Lock())


@contextmanager
def _title_cache_lock(cache_path: Path) -> Generator[None, None, None]:
    """Serialize core's non-atomic title-cache reads and writes for NF."""
    with _title_cache_thread_lock(cache_path):
        lock_path = cache_path.with_name(cache_path.name + ".lock")
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            yield
        finally:
            os.close(descriptor)


def _search_variables(term: str, session_id: str) -> JsonObject:
    """The variables the web client sends with SearchPageQueryResults.

    The gateway validates this shape strictly; the pageCapabilities block mirrors the
    akira bundle's builder with games, destination cards and channels switched off.
    """
    gallery_treatment = {
        "pinotStandardBoxshot": {"base": {"canHandleEntityKinds": SEARCH_VIDEO_ENTITY_KINDS}},
        "pinotStandardCloudAppIcon": {"base": {"canHandleEntityKinds": ["GAME"]}},
        "pinotStandardMobileAppIcon": {"base": {"canHandleEntityKinds": ["GAME"]}},
    }
    gallery_section = {"base": {"capabilitiesByEntityTreatment": gallery_treatment, "maxTotalEntities": 300}}
    suggestions = {
        "base": {
            "capabilitiesByEntityTreatment": {
                "pinotSuggestion": {
                    "base": {
                        "canHandleEntityKinds": [
                            "AUTOCOMPLETE",
                            *SEARCH_VIDEO_ENTITY_KINDS,
                            "CHARACTER",
                            "GENERIC_CONTAINER",
                            "GENRE",
                            "PERSON",
                        ]
                    }
                }
            }
        }
    }
    options = {
        "pageCapabilities": {
            "base": {
                "canHandlePlayingCloudGames": False,
                "capabilitiesBySection": {
                    "pinotGallery": {
                        "base": {
                            "capabilitiesBySectionTreatment": {
                                "pinotCreatorHome": gallery_section,
                                "pinotStandard": gallery_section,
                            }
                        }
                    },
                    "pinotList": {"base": {"capabilitiesBySectionTreatment": {"pinotSuggestions": suggestions}}},
                },
                "maxTotalSections": 24,
            },
            "canHandleComplexSectionId": True,
            "canSupportPreLaunchGames": False,
        },
        "session": {"id": session_id},
    }
    return {
        "searchTerm": term,
        "pageSize": 48,
        "options": options,
        "eddEnabled": False,
        "loceEnabled": False,
        "includeSearchDestinationCards": False,
        "channelsCardV2Enabled": False,
        "endCursor": None,
        "galleryVersion": None,
        "selectedSuggestionId": None,
        "carouselPageSize": 12,
        "carouselAfterCursor": None,
        "carouselVersion": None,
        "fetchHighResCards": False,
        "imageParamsForStandardBoxart": SEARCH_ARTWORK_PARAMS,
        "imageParamsForStandardBoxartHighRes": SEARCH_ARTWORK_PARAMS,
        "imageParamsForCloudGameBoxart": SEARCH_ARTWORK_PARAMS,
        "imageParamsForCloudGameBoxartHighRes": SEARCH_ARTWORK_PARAMS,
        "imageParamsForMobileGameBoxart": SEARCH_ARTWORK_PARAMS,
        "imageParamsForPodcastEpisodicStill": SEARCH_ARTWORK_PARAMS,
        "imageParamsForPodcastEpisodicStillHighRes": SEARCH_ARTWORK_PARAMS,
        "imageParamsForPodcastEpisodicLogo": SEARCH_ARTWORK_PARAMS,
        "imageParamsForRankedBoxart": SEARCH_ARTWORK_PARAMS,
        "imageParamsForContinueWatchingBoxart": SEARCH_ARTWORK_PARAMS,
        "imageParamsForContinueWatchingBoxartHighRes": SEARCH_ARTWORK_PARAMS,
        "imageParamsForCharacterCircle": SEARCH_ARTWORK_PARAMS,
        "imageParamsForChannel": SEARCH_ARTWORK_PARAMS,
        "imageParamsForChannelLogo": SEARCH_ARTWORK_PARAMS,
        "imageParamsForEntryPointBackground": SEARCH_ARTWORK_PARAMS,
        "imageParamsForEntryPointLogo": SEARCH_ARTWORK_PARAMS,
    }


def require_object(value: object, label: str) -> JsonObject:
    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        raise ValueError(f"Netflix returned invalid {label}")
    return cast(JsonObject, value)


def require_list(value: object, label: str) -> list[object]:
    if not isinstance(value, list):
        raise ValueError(f"Netflix returned invalid {label}")
    return value


def _has_usable_subtitle_tracks(value: object, label: str) -> bool:
    if not value:
        return False
    for track_value in require_list(value, f"{label} tracks"):
        track = require_object(track_value, f"{label} track")
        if not track.get("isNoneTrack") and track.get("hydrated") is True:
            return True
    return False


def require_non_empty_list(value: object, label: str) -> list[object]:
    items = require_list(value, label)
    if not items:
        raise ValueError(f"Netflix returned no {label}")
    return items


def require_string(value: object, label: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"Netflix returned invalid {label}")
    return value


def require_number(value: object, label: str) -> Number:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        raise ValueError(f"Netflix returned invalid {label}")
    return value


def require_channels(value: object) -> str | Number:
    if isinstance(value, str) and value:
        return value
    return require_number(value, "audio channels")


def optional_string(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _video_codec(profile: str) -> Video.Codec:
    profile = profile.lower().strip()
    if profile.startswith(("h264", "playready-h264")):
        return Video.Codec.AVC
    if profile.startswith("hevc"):
        return Video.Codec.HEVC
    raise ValueError(f"Netflix returned unsupported video profile {profile!r}")


def _audio_codec(profile: str) -> Audio.Codec:
    profile = profile.lower().strip()
    if profile.startswith("heaac"):
        return Audio.Codec.AAC
    if profile.startswith("dd-"):
        return Audio.Codec.AC3
    if profile.startswith("ddplus"):
        return Audio.Codec.EC3
    raise ValueError(f"Netflix returned unsupported audio profile {profile!r}")


def _subtitle_codec(profile: str) -> Subtitle.Codec:
    if profile.lower().strip().startswith("webvtt"):
        return Subtitle.Codec.WebVTT
    raise ValueError(f"Netflix returned unsupported subtitle profile {profile!r}")


def _subtitle_url(download: JsonObject) -> str:
    candidates: list[object] = []
    urls = download.get("urls")
    if isinstance(urls, list):
        candidates.extend(entry.get("url") for entry in urls if isinstance(entry, dict))
    download_urls = download.get("downloadUrls")
    if isinstance(download_urls, dict):
        candidates.extend(download_urls.values())

    for candidate in candidates:
        if isinstance(candidate, str):
            parsed = urlsplit(candidate)
            if parsed.scheme == "https" and parsed.netloc:
                return candidate
    raise ValueError("Netflix returned invalid subtitle URLs")


class NF(Service):
    """Netflix (https://www.netflix.com).

    Accepts a Netflix title ID or URL. Browser cookies use the web-player path.
    Account credentials use the Android Widevine path, which requests the UHD
    HEVC ladder when a Widevine L1 CDM is selected.
    """

    ALIASES = ("Netflix",)
    AUTH_METHODS = ("cookies", "credentials")
    ID_RE = re.compile(r"\d+")
    LANGUAGE_OVERRIDES = {"es": "es-419", "pt": "pt-PT"}

    @staticmethod
    @click.command(name="NF", short_help="https://www.netflix.com", help=__doc__)
    @click.argument("title", type=str)
    @click.pass_context
    def cli(ctx: click.Context, title: str) -> NF:
        return NF(ctx, title)

    def __init__(self, ctx: click.Context, title: str) -> None:
        try:
            self.title = self.parse_title(title)
        except ValueError:
            parsed = urlsplit(title)
            if parsed.netloc or title.lower().startswith(("http://", "https://")):
                raise
            # Serve's search flow passes the raw query text through the constructor.
            self.title = title
        super().__init__(ctx)
        self.cdm = ctx.obj.cdm
        self.esn = ""
        self._manifest_challenge = ""
        self._user_auth: JsonObject = {}
        self._msl: MslClient | None = None
        self._android: AndroidSession | None = None
        self._fallback_credential: Credential | None = None

    def get_titles_cached(self, title_id: str | None = None) -> Titles_T:
        no_cache = bool(self.ctx and self.ctx.parent and self.ctx.parent.params.get("no_cache", False))
        if not unshackle_config.title_cache_enabled or no_cache:
            return super().get_titles_cached(title_id)
        cache_title_id = str(title_id or self.title)
        cache_key = self.title_cache.generate_cache_key(
            cache_title_id,
            self.current_region,
            get_account_hash(self.credential),
        )
        cache_path = (self.cache_dir / cache_key).with_suffix(".json")
        with _title_cache_lock(cache_path):
            try:
                self.title_cache.cacher.get(cache_key, version=1)
            except (AttributeError, KeyError, TypeError, ValueError, yaml.YAMLError):
                self.log.warning("Discarding unreadable Netflix title cache")
                cache_path.unlink(missing_ok=True)
            return super().get_titles_cached(title_id)

    @classmethod
    def parse_title(cls, value: str) -> str:
        if cls.ID_RE.fullmatch(value):
            return value
        parsed = urlsplit(value)
        hostname = (parsed.hostname or "").lower()
        if hostname != "netflix.com" and not hostname.endswith(".netflix.com"):
            raise ValueError("Expected a Netflix title ID or URL")
        parts = [part for part in parsed.path.split("/") if part]
        for marker in ("title", "watch"):
            if marker in parts:
                index = parts.index(marker) + 1
                if index < len(parts) and cls.ID_RE.fullmatch(parts[index]):
                    return parts[index]
        raise ValueError("Expected a Netflix title ID or URL")

    def authenticate(
        self,
        cookies: CookieJar | None = None,
        credential: Credential | None = None,
    ) -> None:
        super().authenticate(cookies, credential)
        self.observe_authentication(
            AuthenticationObservation(AuthenticationState.READY, available_methods=self.AUTH_METHODS)
        )
        cookie_values = self.session.cookies.get_dict()
        netflix_id = cookie_values.get("NetflixId")
        secure_netflix_id = cookie_values.get("SecureNetflixId")
        if self.cdm is None:
            # #398: the core search command loads no CDM. Search needs only the
            # browser cookies; get_tracks still refuses to run without Widevine.
            if not netflix_id or not secure_netflix_id:
                raise ValueError(
                    "Netflix currently requires a Widevine CDM; "
                    "search without one needs NetflixId and SecureNetflixId browser cookies"
                )
            return
        if not is_widevine_cdm(self.cdm):
            raise ValueError("Netflix currently requires a Widevine CDM")
        self._fallback_credential = None
        if not (netflix_id and secure_netflix_id) and credential:
            restored = self._authenticate_android(credential)
            if restored:
                self._fallback_credential = credential
                self.observe_authentication(
                    AuthenticationObservation(AuthenticationState.SESSION_PRESENT, method="credentials")
                )
            self.observe_authentication(
                AuthenticationObservation(AuthenticationState.AUTHENTICATED, method="credentials")
            )
            return
        if not netflix_id or not secure_netflix_id:
            raise EnvironmentError(
                "Netflix requires account credentials or NetflixId and SecureNetflixId browser cookies"
            )

        self._fallback_credential = credential
        self.esn = f"NFCDIE-03-{secrets.token_hex(15).upper()}"
        self._manifest_challenge = self._create_manifest_challenge()
        self._msl = MslClient.handshake(self.session, self._endpoint("manifest"), self.esn)
        self._user_auth = {
            "scheme": "NETFLIXID",
            "authdata": {"netflixid": netflix_id, "securenetflixid": secure_netflix_id},
        }
        self.observe_authentication(AuthenticationObservation(AuthenticationState.SESSION_PRESENT, method="cookies"))
        self.observe_authentication(AuthenticationObservation(AuthenticationState.AUTHENTICATED, method="cookies"))

    def _authenticate_android(self, credential: Credential, rejected: JsonObject | None = None) -> bool:
        if not self._has_android_cdm():
            raise ValueError("Netflix credentials login requires an Android Widevine CDM (Android phone L3 WVD)")
        cached = self._android_cache(credential)
        with exclusive_session_lock(cached.path, check_active=self._check_session_wait_active):
            cached_data = self._read_android_cache(cached)
            # A different master token means a peer job already replaced the rejected session.
            if rejected is not None and _android_master_token(cached_data) == _android_master_token(rejected):
                cached.path.unlink(missing_ok=True)
                cached_data = None
            created = self._restore_or_bootstrap_android(credential, cached_data)
            if created:
                try:
                    self._write_android_cache(cached, self._android.cache_data(), self._android.expires)
                except BaseException:
                    self._android = None
                    raise
        self._user_auth = self._android.user_auth
        return not created

    def _has_android_cdm(self) -> bool:
        return str(getattr(self.cdm, "device_type", "")).endswith("ANDROID")

    def _android_cache(self, credential: Credential) -> Cacher:
        system_id = getattr(self.cdm, "system_id", None)
        if not isinstance(system_id, int):
            raise ValueError("Netflix Android session caching requires a Widevine system ID")
        return Cacher(self.cache.service_tag, f"android_session_{credential.sha1}_{system_id}")

    def _restore_or_bootstrap_android(self, credential: Credential, cached_data: object | None) -> bool:
        if cached_data is not None:
            self._android = AndroidSession.from_cache(self.session, cached_data)
        if self._android is not None:
            return False
        self._android = AndroidSession.bootstrap(
            session=self.session,
            cdm=self.cdm,
            config=self.config,
            username=credential.username,
            password=credential.password,
        )
        return True

    @staticmethod
    def _read_android_cache(cached: Cacher) -> object | None:
        try:
            state = read_private_json(cached.path)
        except UnsafeSessionFileError:
            raise ValueError(
                f"Netflix Android session cache must be a regular owner-only file: {cached.path}"
            ) from None
        except ValueError:
            # Only an unsafe file must stop the run; unreadable contents get a new login.
            return None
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
            or isinstance(checksum, bool)
            or not isinstance(checksum, int)
            or (expiration_value is not None and not isinstance(expiration_value, dict))
        ):
            return None
        payload = {
            "data": state.get("data"),
            "expiration": expiration_value,
            "expires_at": expires_at,
            "version": version,
        }
        legacy = _android_cache_checksum(payload) != checksum
        if legacy:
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

    @staticmethod
    def _write_android_cache(cached: Cacher, data: object, expiration: object) -> None:
        expires = cached.resolve_datetime(expiration)
        payload: JsonObject = {
            "data": data,
            "expiration": None,
            "expires_at": expires.timestamp(),
            "version": cached.version,
        }
        payload["crc32"] = _android_cache_checksum(payload)
        write_private_json(cached.path, payload)
        cached.data = data
        cached.expiration = expires

    def _check_session_wait_active(self) -> None:
        bridge = getattr(self, "_input_bridge", None)
        if bridge is not None:
            ensure_user_active(bridge)

    def _create_manifest_challenge(self) -> str:
        pssh = PSSH.new(system_id=Cdm.uuid, init_data=MANIFEST_PSSH_DATA)
        session_id = self.cdm.open()
        try:
            certificate = self.get_widevine_service_certificate()
            if certificate is not None:
                self.cdm.set_service_certificate(session_id, certificate)
            challenge = self.cdm.get_license_challenge(
                session_id,
                pssh,
                license_type="STREAMING",
                privacy_mode=certificate is not None,
            )
        finally:
            self.cdm.close(session_id)
        return base64.b64encode(challenge).decode()

    def get_titles(self) -> Titles_T:
        if not self.ID_RE.fullmatch(self.title):
            raise ValueError(
                f"Expected a Netflix title ID, not the search query {self.title!r}; use search() to find title IDs"
            )
        response = self.session.get(
            self._endpoint("metadata"),
            params={
                "movieid": self.title,
                "drmSystem": "widevine",
                "isWatchlistEnabled": False,
                "isShortformEnabled": False,
                "languages": "en-US",
            },
        )
        response.raise_for_status()
        payload = require_object(response.json(), "metadata")
        if payload.get("status") == "error":
            raise ValueError(f"Netflix metadata request failed: {payload.get('message', 'unknown error')}")
        video = require_object(payload.get("video"), "video metadata")
        if video.get("type") == "movie":
            return Movies([self._movie(video)])
        return self._series(video)

    def _movie(self, video: JsonObject) -> Movie:
        return Movie(
            id_=video.get("id", int(self.title)),
            service=self.__class__,
            name=require_string(video.get("title"), "movie title"),
            year=video.get("year") if isinstance(video.get("year"), (int, str)) else None,
            data=video,
            description=optional_string(video.get("synopsis")),
        )

    def _series(self, video: JsonObject) -> Series:
        episodes: list[Episode] = []
        series_title = require_string(video.get("title"), "series title")
        # One year for the whole show: a per-season year puts "2019" and "2022" in the file names of one series.
        year = video.get("year") if isinstance(video.get("year"), (int, str)) else None
        for season_value in require_list(video.get("seasons"), "seasons"):
            season = require_object(season_value, "season")
            season_number = season.get("seq")
            if not isinstance(season_number, (int, str)):
                raise ValueError("Netflix returned invalid season number")
            for episode_value in require_list(season.get("episodes"), "episodes"):
                episode = require_object(episode_value, "episode")
                episode_number = episode.get("seq")
                if not isinstance(episode_number, (int, str)):
                    raise ValueError("Netflix returned invalid episode number")
                episodes.append(
                    Episode(
                        id_=episode.get("episodeId", episode.get("id")),
                        service=self.__class__,
                        title=series_title,
                        season=season_number,
                        number=episode_number,
                        name=optional_string(episode.get("title")),
                        year=year,
                        data=episode,
                        description=optional_string(episode.get("synopsis")),
                    )
                )
        if not episodes:
            raise ValueError("Netflix returned no series episodes")
        return Series(episodes)

    def search(self) -> Generator[SearchResult, None, None]:
        # Unshacklarr's "Find it on Netflix": the website's own Pinot search page over the
        # shakti GraphQL gateway, using the web client's pre-persisted SearchPageQueryResults
        # document. The gateway safelists registered query IDs only, so the pinned ID is
        # refreshed from the deployed akira bundle when Netflix rotates it. Pinot is a fuzzy
        # related-titles engine that always fills the gallery, so queries with no exact match
        # return Netflix's own related rows — exactly what the website shows for that query.
        # Only the first gallery page (48 titles) is read; deeper pages are client-side
        # fetch-more calls and add nothing for an exact-title auto-match.
        cookie_names = {cookie.name for cookie in self.session.cookies}
        if self._android is not None or not {"NetflixId", "SecureNetflixId"} <= cookie_names:
            # The member GraphQL gateway needs both web cookies and does not accept the
            # Android session, whose login can leave cookies behind — fail loudly instead
            # of an opaque gateway 401.
            raise ValueError(
                "Netflix search uses the website's GraphQL gateway and needs browser cookies "
                "(Cookies/NF.txt); a credential-only Android session cannot authenticate it"
            )
        graphql = self._endpoint("graphql")
        page = self._search_page(graphql, self._persisted_query_id())
        if page is None:
            page = self._search_page(graphql, self._refresh_persisted_query_id())
        if page is None:
            raise ValueError("Netflix rejected the persisted search query even after a refresh")
        sections = require_object(page.get("sections", {}), "search sections")
        for edge in require_list(sections.get("edges", []), "search sections"):
            node = require_object(edge, "search section").get("node")
            if not isinstance(node, dict) or node.get("__typename") != "PinotGallerySection":
                continue
            entities = node.get("entities")
            if not isinstance(entities, dict):
                continue
            for entity_edge in require_list(entities.get("edges", []), "search results"):
                result = self._search_result(entity_edge)
                if result is not None:
                    yield result

    def _search_page(self, graphql: str, query_id: str) -> JsonObject | None:
        """One SearchPageQueryResults call; None only when the query ID went stale."""
        body = {
            "operationName": "SearchPageQueryResults",
            "variables": _search_variables(self.title, secrets.token_hex(16)),
            "extensions": {"persistedQuery": {"id": query_id, "version": GRAPHQL_PERSISTED_QUERY_VERSION}},
        }
        response = self.session.post(
            graphql,
            json=body,
            headers={"Content-Type": "application/json", "Origin": "https://www.netflix.com"},
        )
        response.raise_for_status()
        payload = require_object(response.json(), "search response")
        errors = payload.get("errors")
        if isinstance(errors, list) and errors:
            stale = False
            for error in errors:
                if not isinstance(error, dict):
                    continue
                extensions = error.get("extensions")
                if error.get("message") == "PersistedQueryNotFound" or (
                    isinstance(extensions, dict) and extensions.get("code") == "PERSISTED_QUERY_NOT_FOUND"
                ):
                    stale = True
            if stale:
                return None
            raise ValueError(f"Netflix search failed: {errors[0]}")
        data = require_object(payload.get("data", {}), "search response data")
        return require_object(data.get("page", {}), "search page")

    def _search_result(self, edge: object) -> SearchResult | None:
        if not isinstance(edge, dict):
            return None
        node = edge.get("node")
        if not isinstance(node, dict):
            return None
        unified = node.get("unifiedEntity")
        if not isinstance(unified, dict):
            return None
        kind = unified.get("__typename")
        if kind not in ("Movie", "Show"):
            return None
        video_id = unified.get("videoId")
        if not isinstance(video_id, int) or isinstance(video_id, bool):
            return None
        display = node.get("displayString")
        if not isinstance(display, str) or not display:
            return None
        id_ = str(video_id)
        url = f"https://www.netflix.com/title/{id_}"
        try:
            if self.parse_title(url) != id_:
                return None
        except ValueError:
            return None
        return SearchResult(
            id_=id_,
            title=display,
            label="Movie" if kind == "Movie" else "TV Show",
            url=url,
        )

    def _persisted_query_id(self) -> str:
        # Core's root Cacher is falsy while empty, so presence — not truthiness — decides.
        cache = getattr(self, "cache", None)
        if cache is None:
            return GRAPHQL_PERSISTED_QUERY_ID
        cached = cache.get(GRAPHQL_QUERY_ID_CACHE_KEY)
        if cached and not cached.expired and cached.data:
            return str(cached.data)
        return GRAPHQL_PERSISTED_QUERY_ID

    def _refresh_persisted_query_id(self) -> str:
        """Recover the live SearchPageQueryResults ID from the deployed web bundle."""
        browse = self._endpoint("browse")
        html = self._fetch_text(browse)
        bundle_match = re.search(r"https://[^\"\s]+/akiraClient\.[a-f0-9]+\.js", html)
        if not bundle_match:
            raise ValueError("Netflix browse page did not reference the web client bundle")
        bundle = self._fetch_text(bundle_match.group(0))
        id_match = re.search(r'SearchPageQueryResultsDocument\s*=\s*\{__meta__:\{q:"([0-9a-f-]{36})"\}', bundle)
        if not id_match:
            raise ValueError("Netflix web client bundle did not contain the search query ID")
        query_id = id_match.group(1)
        cache = getattr(self, "cache", None)
        if cache is not None:
            # Seconds-until-expiration: a datetime mixes naive and aware comparisons in
            # core's Cacher, and set() belongs to the keyed entry, not the root.
            cache.get(GRAPHQL_QUERY_ID_CACHE_KEY).set(query_id, expiration=7 * 24 * 60 * 60)
        return query_id

    def _fetch_text(self, url: str) -> str:
        response = self.session.get(url)
        response.raise_for_status()
        return response.text

    def get_tracks(self, title: Title_T) -> Tracks:
        if not is_widevine_cdm(self.cdm):
            raise ValueError("Netflix currently requires a Widevine CDM")
        manifest = require_object(self._request_manifest(title), "manifest")
        original_language = self._original_language(manifest)
        title.language = original_language
        return self._tracks_from_manifest(manifest, original_language)

    def _request_manifest(self, title: Title_T) -> object:
        if self._android is not None:
            try:
                return self._request_manifest_android(title)
            except MslError as error:
                credential = self._fallback_credential
                if error.response_code not in USER_REAUTH_RESPONSE_CODES or credential is None:
                    raise
                self.observe_authentication(
                    AuthenticationObservation(AuthenticationState.SESSION_REJECTED, method="credentials")
                )
                self.observe_authentication(
                    AuthenticationObservation(AuthenticationState.REPAIRING, method="credentials")
                )
                self._fallback_credential = None
                self.log.warning(
                    "Netflix rejected the saved Android session; signing in again with account credentials"
                )
                rejected = self._android.cache_data()
                self._android = None
                self._authenticate_android(credential, rejected)
                self.observe_authentication(
                    AuthenticationObservation(AuthenticationState.AUTHENTICATED, method="credentials")
                )
                return self._request_manifest_android(title)
        profiles_config = require_object(self.config.get("profiles"), "profile configuration")
        profile_groups = [
            require_list(profiles_config.get(kind), f"{kind} profiles") for kind in ("video", "audio", "subtitles")
        ]
        profiles = sorted({require_string(value, "profile") for value in chain.from_iterable(profile_groups)})
        title_data = require_object(title.data, "title data")
        viewable_id = title_data.get("episodeId", title_data.get("id", title.id))
        if not isinstance(viewable_id, (int, str)):
            raise ValueError("Netflix returned invalid viewable ID")
        parameters: JsonObject = {
            "clientVersion": "6.0051.090.911",
            "challenge": self._manifest_challenge,
            "challanges": {"default": self._manifest_challenge},
            "contentPlaygraph": ["v2"],
            "deviceSecurityLevel": "3000",
            "drmType": "widevine",
            "drmVersion": 25,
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
        try:
            return self._msl_client().request(
                self._endpoint("manifest"),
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
                user_auth=self._user_auth,
            )
        except MslError as error:
            credential = self._fallback_credential
            if error.response_code not in USER_REAUTH_RESPONSE_CODES:
                raise
            self.observe_authentication(
                AuthenticationObservation(AuthenticationState.SESSION_REJECTED, method="cookies")
            )
            if credential is None or not self._has_android_cdm():
                # Without an Android CDM the credential login cannot run: the cookie rejection is the cause to report.
                raise
            self.observe_authentication(
                AuthenticationObservation(
                    AuthenticationState.FALLBACK,
                    method="cookies",
                    next_method="credentials",
                    failure=AuthenticationFailure.AUTHENTICATION_REJECTED,
                )
            )
            self._fallback_credential = None
            self.log.warning("Netflix rejected browser-cookie authentication; retrying with account credentials")
            restored = self._authenticate_android(credential)
            self.observe_authentication(
                AuthenticationObservation(AuthenticationState.AUTHENTICATED, method="credentials")
            )
            if restored:
                # A saved session can be rejected too: keep the credential so the Android path replaces it once.
                self._fallback_credential = credential
                return self._request_manifest(title)
            return self._request_manifest_android(title)

    def _request_manifest_android(self, title: Title_T) -> JsonObject:
        """Android manifests: SD licensing, HD AVC, then UHD HEVC for Widevine L1.

        Netflix returns a different license URL in each response, and only the
        SD response's URL accepts the Widevine challenge (the HD one fails with
        playapi-1049 NoKeysInLicenseResponse), so the merged manifest keeps the
        SD response's links while combining video tracks from both. When the
        account or device class is capped below 1080p, Netflix strips every
        stream from the HD-only request (playapi-535 maximum video height
        exceeded); the run then continues with the SD manifest alone.
        """
        profiles_config = require_object(self.config.get("profiles"), "profile configuration")
        base_profiles = sorted(
            {
                require_string(value, "profile")
                for value in chain.from_iterable(
                    require_list(profiles_config.get(kind), f"{kind} profiles") for kind in ("audio", "subtitles")
                )
            }
        )
        title_data = require_object(title.data, "title data")
        viewable_id = title_data.get("episodeId", title_data.get("id", title.id))
        if not isinstance(viewable_id, (int, str)):
            raise ValueError("Netflix returned invalid viewable ID")

        def application_data(video_kind: str) -> JsonObject:
            profiles = base_profiles + [
                require_string(value, "profile")
                for value in require_list(profiles_config.get(video_kind), f"{video_kind} profiles")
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

        android = self._android_session()
        sd_manifest = require_object(
            android.msl.request(
                self._endpoint("manifest"),
                params={},
                application_data=application_data("video_sd"),
                user_auth=self._user_auth,
            ),
            "SD manifest",
        )
        hd_manifest: JsonObject | None = None
        try:
            hd_manifest = require_object(
                android.msl.request(
                    self._endpoint("manifest"),
                    params={},
                    application_data=application_data("video_hd"),
                    user_auth=self._user_auth,
                ),
                "HD manifest",
            )
        except ValueError as error:
            # Match the stable playapi code, not the CUP prose: a reworded
            # message must not turn the fallback back into a fatal run (#142).
            # The digit boundary keeps a longer code (playapi-5350) fatal
            # instead of silently downgrading it to the SD ladder.
            no_hd = title_data.get("hd") is False and not isinstance(error, MslError)  # the title's refusal, not the session's
            if no_hd and re.search(r"playapi-105(?!\d)", str(error)):
                # Netflix's metadata says the title has no HD version, and it refuses the
                # HD-only request for one as "Viewable not available" (playapi-105, verified
                # live). The SD manifest holds every stream there is. A title not marked so
                # stays fatal: an HD title must not come back as its SD ladder without a word.
                self.log.warning("Netflix has no HD version of this title; continuing with the SD manifest")
                return sd_manifest
            if not re.search(r"playapi-535(?!\d)", str(error)):
                raise
            # The account's playback setting or the device class caps this title below the
            # HD ladder, so Netflix strips every stream from the HD-only request (playapi-535).
            # The SD manifest already carries every track the cap allows; continue with it and
            # leave the quality decision to track selection.
            if getattr(self.cdm, "security_level", None) != 1:
                self.log.warning("Netflix capped this title below the HD ladder; continuing with the SD manifest")
                return sd_manifest
            self.log.warning("Netflix capped the HD ladder; checking the separate UHD ladder")
        enhancement_manifests = [hd_manifest] if hd_manifest is not None else []
        if getattr(self.cdm, "security_level", None) == 1:
            try:
                enhancement_manifests.append(
                    require_object(
                        android.msl.request(
                            self._endpoint("manifest"),
                            params={},
                            application_data=application_data("video_uhd"),
                            user_auth=self._user_auth,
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

        sd_groups = require_list(sd_manifest.get("video_tracks"), "SD video tracks")
        merged = dict(enhancement_manifests[-1])
        if not _has_usable_subtitle_tracks(merged.get("timedtexttracks"), "UHD subtitle"):
            merged["timedtexttracks"] = []
        if hd_manifest is not None:
            for kind in ("audio_tracks", "timedtexttracks"):
                hd_tracks = hd_manifest.get(kind)
                if merged.get(kind) or not hd_tracks:
                    continue
                if kind == "timedtexttracks" and not _has_usable_subtitle_tracks(hd_tracks, "HD subtitle"):
                    continue
                merged[kind] = hd_tracks
        merged["video_tracks"] = list(sd_groups)
        enhancement_groups = [
            group
            for manifest in enhancement_manifests
            for group in require_list(manifest.get("video_tracks"), "enhancement video tracks")
        ]
        if enhancement_groups:
            # Only the SD response's PSSH pairs with the SD license URL we keep below:
            # challenging with the HD PSSH is rejected with playapi-1049. HD tracks keep
            # their own per-stream KID metadata but must challenge with the SD DRM header.
            if not sd_groups:
                raise ValueError("Netflix returned no SD video tracks for the DRM header")
            sd_group = require_object(sd_groups[0], "SD video track group")
            sd_header = require_object(sd_group.get("drmHeader"), "SD DRM header")
            for group_value in enhancement_groups:
                group = require_object(group_value, "enhancement video track group")
                enhancement_header = require_object(group.get("drmHeader"), "enhancement DRM header")
                PSSH(require_string(enhancement_header.get("bytes"), "enhancement DRM header bytes"))
                merged["video_tracks"].append({**group, "drmHeader": sd_header})
        merged["links"] = require_object(sd_manifest.get("links"), "SD manifest links")
        if not merged.get("audio_tracks"):
            merged["audio_tracks"] = sd_manifest.get("audio_tracks", [])
        if not merged.get("timedtexttracks"):
            merged["timedtexttracks"] = sd_manifest.get("timedtexttracks", [])
        return merged

    def _android_session(self) -> AndroidSession:
        if self._android is None:
            raise RuntimeError("Netflix Android session is not authenticated")
        return self._android

    def _tracks_from_manifest(self, manifest: JsonObject, original_language: Language) -> Tracks:
        tracks = Tracks()
        links = require_object(manifest.get("links"), "manifest links")
        license_link = require_object(links.get("license"), "licence link")
        license_url = require_string(license_link.get("href"), "licence URL")
        self._add_video_tracks(tracks, manifest, original_language, license_url)
        self._add_audio_tracks(tracks, manifest, original_language, license_url)
        self._add_subtitle_tracks(tracks, manifest, original_language)
        return tracks

    def _add_video_tracks(
        self,
        tracks: Tracks,
        manifest: JsonObject,
        original_language: Language,
        license_url: str,
    ) -> None:
        video_groups = require_list(manifest.get("video_tracks"), "video tracks")
        if not video_groups:
            raise ValueError("Netflix returned no video tracks")
        for group_value in video_groups:
            group = require_object(group_value, "video track group")
            drm_header = require_object(group.get("drmHeader"), "DRM header")
            pssh = PSSH(require_string(drm_header.get("bytes"), "DRM header bytes"))
            for stream_value in require_list(group.get("streams"), "video streams"):
                stream = require_object(stream_value, "video stream")
                profile = require_string(stream.get("content_profile"), "video profile")
                urls = require_non_empty_list(stream.get("urls"), "video URLs")
                url = require_string(require_object(urls[0], "video URL").get("url"), "video URL")
                fps = None
                if "framerate_value" in stream and "framerate_scale" in stream:
                    framerate_scale = require_number(stream.get("framerate_scale"), "frame-rate scale")
                    if framerate_scale <= 0:
                        raise ValueError("Netflix returned invalid frame-rate scale")
                    fps = require_number(stream.get("framerate_value"), "frame rate") / framerate_scale
                tracks.add(
                    Video(
                        id_=require_string(stream.get("downloadable_id"), "video ID"),
                        url=url,
                        codec=_video_codec(profile),
                        range_=Video.Range.SDR,
                        bitrate=require_number(stream.get("bitrate"), "video bitrate") * 1000,
                        width=int(require_number(stream.get("res_w"), "video width")),
                        height=int(require_number(stream.get("res_h"), "video height")),
                        fps=fps,
                        language=original_language,
                        edition=profile,
                        drm=[Widevine(pssh=pssh, kid=require_string(stream.get("drmHeaderId"), "DRM key ID"))],
                        data={"license_url": license_url},
                        needs_repack=True,
                        session=self.session,
                    )
                )

    def _add_audio_tracks(
        self,
        tracks: Tracks,
        manifest: JsonObject,
        original_language: Language,
        license_url: str,
    ) -> None:
        for audio_value in require_list(manifest.get("audio_tracks"), "audio tracks"):
            audio = require_object(audio_value, "audio track")
            language_code = require_string(audio.get("language"), "audio language")
            language = Language.get(self.LANGUAGE_OVERRIDES.get(language_code, language_code))
            for stream_value in require_list(audio.get("streams"), "audio streams"):
                stream = require_object(stream_value, "audio stream")
                urls = require_non_empty_list(stream.get("urls"), "audio URLs")
                url = require_string(require_object(urls[0], "audio URL").get("url"), "audio URL")
                profile = require_string(stream.get("content_profile"), "audio profile")
                tracks.add(
                    Audio(
                        id_=require_string(stream.get("downloadable_id"), "audio ID"),
                        url=url,
                        codec=_audio_codec(profile),
                        language=language,
                        is_original_lang=language.language == original_language.language,
                        bitrate=require_number(stream.get("bitrate"), "audio bitrate") * 1000,
                        channels=require_channels(stream.get("channels")),
                        descriptive=str(audio.get("rawTrackType", "")).lower() == "assistive",
                        name="Original" if language.language == original_language.language else None,
                        joc=6 if "atmos" in profile else None,
                        data={"license_url": license_url},
                        needs_repack=True,
                        session=self.session,
                    )
                )

    def _add_subtitle_tracks(self, tracks: Tracks, manifest: JsonObject, original_language: Language) -> None:
        for subtitle_value in require_list(manifest.get("timedtexttracks"), "subtitle tracks"):
            subtitle = require_object(subtitle_value, "subtitle track")
            if subtitle.get("isNoneTrack") is True or subtitle.get("hydrated") is not True:
                continue
            language_code = require_string(subtitle.get("language"), "subtitle language")
            downloads = require_object(subtitle.get("ttDownloadables"), "subtitle downloads")
            if not downloads:
                continue
            profile, download_value = next(iter(downloads.items()))
            download = require_object(download_value, "subtitle download")
            url = _subtitle_url(download)
            identifiers = require_object(subtitle.get("downloadableIds"), "subtitle IDs")
            subtitle_id = identifiers.get(profile)
            language = Language.get(self.LANGUAGE_OVERRIDES.get(language_code, language_code))
            is_closed_caption = str(subtitle.get("rawTrackType", "")).lower() == "closedcaptions"
            tracks.add(
                Subtitle(
                    id_=require_string(subtitle_id, "subtitle ID"),
                    url=url,
                    codec=_subtitle_codec(profile),
                    language=language,
                    forced=subtitle.get("isForcedNarrative") is True,
                    cc=is_closed_caption,
                    sdh=subtitle.get("trackVariant") == "STRIPPED_SDH" and not is_closed_caption,
                    is_original_lang=language.language == original_language.language,
                    name="Original" if language.language == original_language.language else None,
                    session=self.session,
                )
            )

    @staticmethod
    def _original_language(manifest: JsonObject) -> Language:
        audio_tracks = require_list(manifest.get("audio_tracks"), "audio tracks")
        for audio_value in audio_tracks:
            audio = require_object(audio_value, "audio track")
            description = optional_string(audio.get("languageDescription")) or ""
            if description.endswith(" [Original]"):
                return Language.get(require_string(audio.get("language"), "original language"))
        if audio_tracks:
            audio = require_object(audio_tracks[0], "audio track")
            return Language.get(require_string(audio.get("language"), "audio language"))
        raise ValueError("Netflix returned no audio language")

    def get_chapters(self, title: Title_T) -> Chapters:
        data = require_object(title.data, "title data")
        starts: dict[int, list[str]] = {}
        ends: set[int] = set()
        markers_value = data.get("skipMarkers", {})
        if isinstance(markers_value, dict):
            markers = require_object(markers_value, "skip markers")
            # Netflix names the opening-titles span "credit"; start and end are integer
            # milliseconds, which is what Chapter reads an int as.
            for key, name in (("recap", "Recap"), ("credit", "Intro")):
                marker = markers.get(key)
                if not isinstance(marker, dict):
                    continue
                start, end = marker.get("start"), marker.get("end")
                if not (isinstance(start, int) and isinstance(end, int) and 0 <= start < end):
                    continue
                starts.setdefault(start, []).append(name)
                ends.add(end)
        # Chapters rejects a repeated timestamp, so a shared start is one chapter named for
        # both markers, and a start outranks another marker's end.
        names = {timestamp: " / ".join(labels) for timestamp, labels in starts.items()}
        for end in ends:
            names.setdefault(end, "Main")
        # Chapters adds its own unnamed zero chapter after the first add, then rejects an
        # explicit one, so chapters go in time order.
        chapters = [Chapter(timestamp=timestamp, name=names[timestamp]) for timestamp in sorted(names)]
        credits = data.get("creditsOffset")
        if isinstance(credits, (int, float)) and credits > 0:
            credits_chapter = Chapter(timestamp=float(credits), name="Credits")
            # A chapter already at that time keeps its name: Chapters rejects a repeat.
            if all(chapter.timestamp != credits_chapter.timestamp for chapter in chapters):
                chapters.append(credits_chapter)
        return Chapters(chapters)

    def get_widevine_service_certificate(self, **_: object) -> str | None:
        certificate = self.config.get("certificate")
        return certificate if isinstance(certificate, str) and certificate else None

    def get_widevine_license(self, *, challenge: bytes, title: Title_T, track: AnyTrack) -> str:
        del title
        track_data = require_object(track.data, "track data")
        license_url = require_string(track_data.get("license_url"), "licence URL")
        if self._android is not None:
            android = self._android_session()
            result = android.msl.request(
                self._endpoint("manifest"),
                params={},
                application_data={
                    "version": 2,
                    "url": license_url,
                    "id": int(time.time() * 10000),
                    "esn": android.esn,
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
                user_auth=self._user_auth,
            )
        else:
            result = self._msl_client().request(
                self._endpoint("license"),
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
                user_auth=self._user_auth,
            )
        responses = require_list(result, "licence response")
        if not responses:
            raise ValueError("Netflix returned no licence response")
        response = require_object(responses[0], "licence response")
        if "error" in response:
            raise ValueError(f"Netflix licence request failed: {response['error']}")
        return require_string(response.get("licenseResponseBase64"), "licence payload")

    def _endpoint(self, name: str) -> str:
        endpoints = require_object(self.config.get("endpoints"), "endpoint configuration")
        return require_https(require_string(endpoints.get(name), f"{name} endpoint"), name)

    def _msl_client(self) -> MslClient:
        if self._msl is None:
            raise RuntimeError("Netflix MSL client is not authenticated")
        return self._msl
