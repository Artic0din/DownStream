"""Netflix service for title IDs and netflix.com title or watch URLs."""

from __future__ import annotations

import math
import re
import secrets
from collections.abc import Generator, MutableMapping
from copy import copy
from http.cookiejar import CookieJar
from typing import Any
from urllib.parse import parse_qs, urlsplit

import click
import requests
import yaml
from langcodes import Language
from pyplayready.system.pssh import PSSH as PlayReadyPssh
from pywidevine.exceptions import PyWidevineException
from pywidevine.pssh import PSSH

from downstream.downloader.core.authentication import (
    AuthenticationFailure,
    AuthenticationObservation,
    AuthenticationState,
)
from downstream.downloader.core.cdm.detect import is_playready_cdm, is_widevine_cdm
from downstream.downloader.core.config import config as downstream_config
from downstream.downloader.core.constants import AnyTrack
from downstream.downloader.core.credential import Credential
from downstream.downloader.core.drm import PlayReady, Widevine
from downstream.downloader.core.search_result import SearchResult
from downstream.downloader.core.service import Service
from downstream.downloader.core.title_cacher import get_account_hash
from downstream.downloader.core.titles import Episode, Movie, Movies, Series, Title_T, Titles_T
from downstream.downloader.core.tracks import Audio, Chapter, Chapters, Subtitle, Tracks, Video

from downstream.services._common import retry_log_filter  # noqa: F401
from downstream.services._common.payloads import (
    JsonObject,
    PayloadValidator,
    cookie_dict,
    optional_https_url,
    service_default,
    optional_string,
    parse_secure_url,
    make_search_result,
    with_artwork,
)
from downstream.services._common.session_files import SessionStore

from .android import has_android_cdm, load_or_bootstrap_android_session
from .msl import MslError
from .playback import (
    AndroidPlayback,
    PlaybackClient,
    WebPlayback,
    _summarize_manifest,
    endpoint_url,
    extract_license_response,
)

_PAYLOAD = PayloadValidator("Netflix")
require_object = _PAYLOAD.object
require_list = _PAYLOAD.list
require_string = _PAYLOAD.string

Number = int | float

# The website's search page runs the pre-persisted GraphQL document SearchPageQueryResults
# against the shakti gateway. The gateway only accepts registered query IDs, and the ID
# rotates with the akira web bundle, so a fresh ID is recovered from the bundle when the
# pinned one goes stale. This ID is from akiraClient.8e5102af0e27a1fbe1d1.js (2026-11).
GRAPHQL_PERSISTED_QUERY_ID = "a55510de-dd9d-4698-929b-05d6579e6496"
GRAPHQL_PERSISTED_QUERY_VERSION = 102
GRAPHQL_QUERY_ID_CACHE_KEY = "graphql_search_query_id"
NETFLIX_COOKIE_DOMAINS = ("netflix.com",)
AKIRA_BUNDLE_DOMAINS = ("nflxext.com", "netflix.com")
SEARCH_VIDEO_ENTITY_KINDS = ["MOVIE", "SHOW", "EPISODE", "SEASON", "SUPPLEMENTAL", "SPORT_EVENT"]
SEARCH_ARTWORK_PARAMS: JsonObject = {
    "artworkType": "SDP",
    "dimension": {"width": 342, "height": 192},
    "features": {"enableLockBadgeChecks": True, "fallbackStrategy": "STILL"},
}
USER_REAUTH_RESPONSE_CODES = frozenset({4, 7, 10})
WEB_CAP_MAX_HEIGHT = 540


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


def require_non_empty_list(value: object, label: str) -> list[object]:
    items = require_list(value, label)
    if not items:
        raise ValueError(f"Netflix returned no {label}")
    return items


def require_number(value: object, label: str) -> Number:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"Netflix returned invalid {label}")
    try:
        numeric = float(value)
    except OverflowError:
        raise ValueError(f"Netflix returned invalid {label}") from None
    if not math.isfinite(numeric):
        raise ValueError(f"Netflix returned invalid {label}")
    return value


def _require_bitrate_bps(value: object, label: str) -> Number:
    raw = require_number(value, label)
    try:
        bps = raw * 1000
        bps_float = float(bps)
    except OverflowError:
        raise ValueError(f"Netflix returned invalid {label}") from None
    if not math.isfinite(bps_float) or bps_float < 0:
        raise ValueError(f"Netflix returned invalid {label}")
    return bps


def _optional_chapter(timestamp: int | float, name: str | None) -> Chapter | None:
    try:
        return Chapter(timestamp=timestamp, name=name)
    except (OverflowError, ValueError):
        return None


def require_channels(value: object) -> str | Number:
    if isinstance(value, str) and value:
        return value
    return require_number(value, "audio channels")


def _video_codec(profile: str) -> Video.Codec:
    profile = profile.lower().strip()
    if profile.startswith(("h264", "playready-h264")):
        return Video.Codec.AVC
    if profile.startswith("hevc"):
        return Video.Codec.HEVC
    raise ValueError(f"Netflix returned unsupported video profile {profile!r}")


def _playready_pssh(drm_header_bytes: str) -> object:
    """Parse Netflix's ``drmHeader.bytes`` into a PlayReady PSSH.

    Netflix sends the header already in PlayReady Header form (length, record
    count, then the UTF-16 WRMHEADER record), not a bare WRMHEADER, so
    pyplayready parses it as-is.
    """
    pssh = PlayReadyPssh(drm_header_bytes)
    if not pssh.wrm_headers:
        raise ValueError("Netflix returned a PlayReady header with no WRM header")
    return pssh


def _video_range(profile: str) -> Video.Range:
    """Map a Netflix content profile to its dynamic range.

    Netflix marks Dolby Vision as dv5 and HDR10 as hdr in the profile name; every SDR
    profile (including the plain hevc-main10 ladder) has neither.
    """
    profile = profile.lower().strip()
    if "dv5" in profile:
        return Video.Range.DV
    if "hdr10" in profile or "-hdr-" in profile:
        return Video.Range.HDR10
    return Video.Range.SDR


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
        if isinstance(candidate, str) and parse_secure_url(candidate) is not None:
            return candidate
    raise ValueError("Netflix returned invalid subtitle URLs")


_ANDROID_FALLBACK_ERRORS = (
    MslError,
    PyWidevineException,
    ValueError,
    OSError,
    RuntimeError,
    click.ClickException,
    requests.RequestException,
)


def _snapshot_cookies(jar: object) -> list[Any] | None:
    if not isinstance(jar, CookieJar):
        return None
    return [copy(cookie) for cookie in jar]


def _restore_cookies(jar: object, snapshot: list[Any] | None) -> None:
    if snapshot is None or not isinstance(jar, CookieJar):
        return
    jar.clear()
    for cookie in snapshot:
        jar.set_cookie(copy(cookie))


def _snapshot_headers(session: object) -> dict[str, Any] | None:
    headers = getattr(session, "headers", None)
    return dict(headers) if isinstance(headers, MutableMapping) else None


def _restore_headers(session: object, snapshot: dict[str, Any] | None) -> None:
    headers = getattr(session, "headers", None)
    if snapshot is not None and isinstance(headers, MutableMapping):
        headers.clear()
        headers.update(snapshot)


class NF(Service):
    """Netflix (https://www.netflix.com).

    Accepts a Netflix title ID or URL. Browser cookies use the web-player path.
    Account credentials use the Android Widevine path, which requests the UHD
    HEVC ladder when a Widevine L1 CDM is selected.
    A ``cdm`` entry keyed ``android`` / ``web`` picks the device of each path.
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
        self._playback: PlaybackClient | None = None
        self._fallback_credential: Credential | None = None

    @property
    def cdm(self) -> Any:
        """The run's CDM, read live: core loads the device of ``cdm_client`` into ``ctx.obj.cdm``."""
        return self.ctx.obj.cdm

    def get_titles_cached(self, title_id: str | None = None) -> Titles_T:
        no_cache = bool(self.ctx and self.ctx.parent and self.ctx.parent.params.get("no_cache", False))
        if not downstream_config.title_cache_enabled or no_cache:
            return super().get_titles_cached(title_id)
        cache_title_id = str(title_id or self.title)
        has_locale_cache = hasattr(type(self), "title_cache_region")
        if has_locale_cache:
            try:
                cache_region = self.title_cache_region
            except AttributeError:
                cache_region = self.current_region
            super_title_id = title_id
        else:
            cache_region = self.current_region
            language = service_default(self, "default_language")
            if language:
                cache_title_id = f"{cache_title_id}:l-{language.lower()}"
                super_title_id = cache_title_id
            else:
                super_title_id = title_id
        cache_key = self.title_cache.generate_cache_key(
            cache_title_id,
            cache_region,
            get_account_hash(self.credential),
        )
        cache_path = (self.cache_dir / cache_key).with_suffix(".json")
        store = SessionStore.for_path(cache_path, provider="NF", bridge=getattr(self, "_input_bridge", None))
        with store.lock():
            try:
                self.title_cache.cacher.get(cache_key, version=1)
            except (AttributeError, KeyError, TypeError, ValueError, yaml.YAMLError):
                self.log.warning("Discarding unreadable Netflix title cache")
                cache_path.unlink(missing_ok=True)
            return super().get_titles_cached(super_title_id)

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
        jbv = parse_qs(parsed.query).get("jbv", [""])[0]
        if cls.ID_RE.fullmatch(jbv):
            return jbv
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
        cookie_values = cookie_dict(self.session.cookies, domains=NETFLIX_COOKIE_DOMAINS)
        netflix_id = cookie_values.get("NetflixId")
        secure_netflix_id = cookie_values.get("SecureNetflixId")
        has_cookies = bool(netflix_id and secure_netflix_id)
        # Cookies win, unless the cdm entry names an android device and no web device.
        android = bool(credential) and (
            not has_cookies or ("android" in self.cdm_clients and "web" not in self.cdm_clients)
        )
        self.cdm_client = "android" if android else "web"
        # The sign-in below runs on the device, so core loads this client's device first.
        self.follow_cdm_client()
        if self.cdm is None:
            # #398: the core search command loads no CDM. Search needs only the
            # browser cookies; get_tracks still refuses to run without a CDM.
            if not netflix_id or not secure_netflix_id:
                raise ValueError(
                    "Netflix currently requires a Widevine or PlayReady CDM; "
                    "search without one needs NetflixId and SecureNetflixId browser cookies"
                )
            self._playback = None
            return
        if not (is_widevine_cdm(self.cdm) or is_playready_cdm(self.cdm)):
            raise ValueError("Netflix currently requires a Widevine or PlayReady CDM")
        auto_android = (
            not android
            and credential is not None
            and not self.cdm_clients
            and is_widevine_cdm(self.cdm)
            and has_android_cdm(self.cdm)
        )
        if auto_android:
            # Netflix caps web Widevine manifests at 540p, whereas Android Widevine unlocks 1080p+.
            android = True
            self.cdm_client = "android"
        self._fallback_credential = None
        if android and credential:
            prior_headers = _snapshot_headers(self.session) if auto_android else None
            prior_cookies = _snapshot_cookies(self.session.cookies) if auto_android else None
            try:
                restored = self._authenticate_android(credential)
            except _ANDROID_FALLBACK_ERRORS as error:
                if not auto_android or not has_cookies:
                    raise
                self.log.warning(
                    "Netflix Android login failed (%s); falling back to browser-cookie authentication",
                    error,
                )
                self._playback = None
                self.cdm_client = "web"
                _restore_headers(self.session, prior_headers)
                _restore_cookies(self.session.cookies, prior_cookies)
            else:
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

        self._fallback_credential = None if auto_android else credential
        self._playback = WebPlayback.create(
            session=self.session,
            cdm=self.cdm,
            config=self.config,
            netflix_id=netflix_id,
            secure_netflix_id=secure_netflix_id,
            certificate=self.get_widevine_service_certificate(),
            log=self.log,
        )
        self.observe_authentication(AuthenticationObservation(AuthenticationState.SESSION_PRESENT, method="cookies"))
        self.observe_authentication(AuthenticationObservation(AuthenticationState.AUTHENTICATED, method="cookies"))

    def _authenticate_android(self, credential: Credential, rejected: JsonObject | None = None) -> bool:
        if isinstance(self._playback, AndroidPlayback):
            self._playback = None
        android_session, restored = load_or_bootstrap_android_session(
            session=self.session,
            cdm=self.cdm,
            config=self.config,
            service_tag=self.cache.service_tag,
            credential=credential,
            bridge=getattr(self, "_input_bridge", None),
            rejected=rejected,
        )
        self._playback = AndroidPlayback(
            android=android_session,
            cdm=self.cdm,
            config=self.config,
            log=self.log,
            track_request=self.track_request,
        )
        return restored

    def get_titles(self) -> Titles_T:
        if not self.ID_RE.fullmatch(self.title):
            raise ValueError(
                f"Expected a Netflix title ID, not the search query {self.title!r}; use search() to find title IDs"
            )
        response = self.session.get(
            endpoint_url(self.config, "metadata"),
            params={
                "movieid": self.title,
                "drmSystem": "widevine",
                "isWatchlistEnabled": False,
                "isShortformEnabled": False,
                "languages": service_default(self, "default_language") or "en-US",
            },
        )
        if response.status_code == 401:
            raise ValueError("Netflix cookie session rejected (HTTP 401 Unauthorized); export fresh Netflix cookies")
        response.raise_for_status()
        try:
            body = response.json()
        except ValueError:
            # Netflix answers a region-blocked or unknown title ID with an HTML page, not JSON.
            body = None
        if body is None:
            # Raised outside the except so the decoder error, which holds the body, is not chained.
            raise ValueError(
                "Netflix returned no title metadata: the title is not available in this region, or the title ID is wrong"
            )
        payload = require_object(body, "metadata")
        if payload.get("status") == "error":
            raise ValueError(f"Netflix metadata request failed: {payload.get('message', 'unknown error')}")
        video = require_object(payload.get("video"), "video metadata")
        if video.get("type") == "movie":
            return Movies([self._movie(video)])
        return self._series(video)

    @staticmethod
    def _best_image_url(entries: object) -> str | None:
        if not isinstance(entries, list):
            return None
        best_url: str | None = None
        best_area = -1
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            url = optional_https_url(entry.get("url"))
            if url is None:
                continue
            width = entry.get("w")
            height = entry.get("h")
            area = (
                width * height
                if isinstance(width, int)
                and not isinstance(width, bool)
                and isinstance(height, int)
                and not isinstance(height, bool)
                else 0
            )
            if area > best_area:
                best_area = area
                best_url = url
        return best_url

    @classmethod
    def _video_poster(cls, video: JsonObject) -> str | None:
        for field in ("boxart", "artwork", "storyart"):
            if (url := cls._best_image_url(video.get(field))) is not None:
                return url
        return None

    def _movie(self, video: JsonObject) -> Movie:
        raw_year = video.get("year")
        return Movie(
            id_=video.get("id", int(self.title)),
            service=self.__class__,
            name=require_string(video.get("title"), "movie title"),
            year=raw_year if not isinstance(raw_year, bool) and isinstance(raw_year, (int, str)) else None,
            data=with_artwork(
                video,
                cover_url=self._video_poster(video) or self._best_image_url(video.get("stills")),
            ),
            description=optional_string(video.get("synopsis")),
        )

    def _series(self, video: JsonObject) -> Series:
        episodes: list[Episode] = []
        series_title = require_string(video.get("title"), "series title")
        series_cover_url = self._video_poster(video)
        # One year for the whole show: a per-season year puts "2019" and "2022" in the file names of one series.
        raw_year = video.get("year")
        year = raw_year if not isinstance(raw_year, bool) and isinstance(raw_year, (int, str)) else None
        for season_value in require_list(video.get("seasons"), "seasons"):
            season = require_object(season_value, "season")
            season_number = season.get("seq")
            if isinstance(season_number, bool) or not isinstance(season_number, (int, str)):
                raise ValueError("Netflix returned invalid season number")
            for episode_value in require_list(season.get("episodes"), "episodes"):
                episode = require_object(episode_value, "episode")
                episode_number = episode.get("seq")
                if isinstance(episode_number, bool) or not isinstance(episode_number, (int, str)):
                    raise ValueError("Netflix returned invalid episode number")
                episode_cover_url = self._best_image_url(episode.get("stills")) or self._best_image_url(
                    episode.get("thumbs")
                )
                episodes.append(
                    Episode(
                        id_=episode.get("episodeId", episode.get("id")),
                        service=self.__class__,
                        title=series_title,
                        season=season_number,
                        number=episode_number,
                        name=optional_string(episode.get("title")),
                        year=year,
                        data=with_artwork(
                            episode,
                            cover_url=episode_cover_url,
                            series_cover_url=series_cover_url,
                        ),
                        description=optional_string(episode.get("synopsis")),
                    )
                )
        if not episodes:
            raise ValueError("Netflix returned no series episodes")
        return Series(episodes)

    def search(self) -> Generator[SearchResult, None, None]:
        # DownStream's "Find it on Netflix": the website's own Pinot search page over the
        # shakti GraphQL gateway, using the web client's pre-persisted SearchPageQueryResults
        # document. The gateway safelists registered query IDs only, so the pinned ID is
        # refreshed from the deployed akira bundle when Netflix rotates it. Pinot is a fuzzy
        # related-titles engine that always fills the gallery, so queries with no exact match
        # return Netflix's own related rows — exactly what the website shows for that query.
        # Only the first gallery page (48 titles) is read; deeper pages are client-side
        # fetch-more calls and add nothing for an exact-title auto-match.
        cookie_names = set(cookie_dict(self.session.cookies, domains=NETFLIX_COOKIE_DOMAINS))
        if isinstance(self._playback, AndroidPlayback) or not {"NetflixId", "SecureNetflixId"} <= cookie_names:
            # The member GraphQL gateway needs both web cookies and does not accept the
            # Android session, whose login can leave cookies behind — fail loudly instead
            # of an opaque gateway 401.
            raise ValueError(
                "Netflix search uses the website's GraphQL gateway and needs browser cookies "
                "(Cookies/NF.txt); a credential-only Android session cannot authenticate it"
            )
        graphql = endpoint_url(self.config, "graphql")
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
        contextual = node.get("contextualArtwork")
        artwork = contextual.get("artwork") if isinstance(contextual, dict) else None
        image = optional_https_url(artwork.get("url")) if isinstance(artwork, dict) else None
        return make_search_result(
            SearchResult,
            id_=id_,
            title=display,
            label="Movie" if kind == "Movie" else "TV Show",
            url=url,
            image=image,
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
        browse = endpoint_url(self.config, "browse")
        html = self._fetch_text(browse)
        matches = list(re.finditer(r"https://[^\"\s]+/akiraClient\.[a-f0-9]+\.js", html))
        if not matches:
            raise ValueError("Netflix browse page did not reference the web client bundle")
        bundle_url = next(
            (
                match.group(0)
                for match in matches
                if parse_secure_url(match.group(0), domains=AKIRA_BUNDLE_DOMAINS) is not None
            ),
            None,
        )
        if bundle_url is None:
            raise ValueError("Netflix browse page referenced an untrusted web client bundle host")
        bundle = self._fetch_text(bundle_url, allow_redirects=False, allowed_domains=AKIRA_BUNDLE_DOMAINS)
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

    def _fetch_text(
        self,
        url: str,
        *,
        allow_redirects: bool = True,
        allowed_domains: tuple[str, ...] | None = None,
    ) -> str:
        kwargs: dict[str, object] = {} if allow_redirects else {"allow_redirects": False}
        response = self.session.get(url, **kwargs)
        if not allow_redirects and 300 <= getattr(response, "status_code", 200) < 400:
            raise ValueError(f"Netflix refused redirect while fetching web client bundle (HTTP {response.status_code})")
        final_url = getattr(response, "url", None)
        if (
            allowed_domains is not None
            and isinstance(final_url, str)
            and final_url
            and parse_secure_url(final_url, domains=allowed_domains) is None
        ):
            raise ValueError("Netflix web client bundle resolved to an untrusted host")
        response.raise_for_status()
        return response.text

    def get_tracks(self, title: Title_T) -> Tracks:
        if not (is_widevine_cdm(self.cdm) or is_playready_cdm(self.cdm)):
            raise ValueError("Netflix currently requires a Widevine or PlayReady CDM")
        manifest = require_object(self._request_manifest(title), "manifest")
        original_language = self._original_language(manifest)
        title.language = original_language
        return self._tracks_from_manifest(manifest, original_language)

    def _request_manifest(self, title: Title_T) -> JsonObject:
        playback = self._playback_client()
        try:
            manifest = playback.request_manifest(title)
        except MslError as error:
            credential = self._fallback_credential
            if error.response_code not in USER_REAUTH_RESPONSE_CODES:
                raise
            if isinstance(playback, AndroidPlayback):
                if credential is None:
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
                rejected = playback.android.cache_data()
                self._authenticate_android(credential, rejected)
                self.observe_authentication(
                    AuthenticationObservation(AuthenticationState.AUTHENTICATED, method="credentials")
                )
                return self._playback_client().request_manifest(title)

            self.observe_authentication(
                AuthenticationObservation(AuthenticationState.SESSION_REJECTED, method="cookies")
            )
            if credential is not None and "android" in self.cdm_clients:
                # The credential login runs on the android client's device, which the cdm entry names.
                self.cdm_client = "android"
                self.follow_cdm_client()
            if credential is None or not has_android_cdm(self.cdm):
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
            return self._playback_client().request_manifest(title)

        if isinstance(playback, WebPlayback):
            return self._upgrade_capped_web_manifest(title, manifest)
        return manifest

    def _resolve_android_fallback_cdm(self) -> Any:
        if "android" in self.cdm_clients:
            self.cdm_client = "android"
            self.follow_cdm_client()
            candidate = self.cdm
        elif self.cdm_clients:
            # Explicit client-key config without "android" (e.g. web-only): do not override it.
            return None
        elif callable(cdm_for := getattr(getattr(self.ctx, "obj", None), "cdm_for", None)):
            candidate = cdm_for("widevine")
        else:
            candidate = self.cdm
        if (
            candidate is not None
            and is_widevine_cdm(candidate)
            and has_android_cdm(candidate)
            and callable(getattr(candidate, "open", None))
        ):
            return candidate
        return None

    def _upgrade_capped_web_manifest(self, title: Title_T, manifest: JsonObject) -> JsonObject:
        credential = self._fallback_credential
        if credential is None:
            return manifest
        _, web_max_height, _, _ = _summarize_manifest(manifest)
        if web_max_height is None or web_max_height > WEB_CAP_MAX_HEIGHT:
            return manifest
        if isinstance(title.data, dict) and title.data.get("hd") is False:
            return manifest
        if self.track_request.qualities and max(self.track_request.qualities) <= WEB_CAP_MAX_HEIGHT:
            return manifest

        prior_playback = self._playback
        prior_cdm = self.cdm
        prior_client = self.cdm_client
        prior_headers = _snapshot_headers(self.session)
        prior_cookies = _snapshot_cookies(self.session.cookies)

        def restore() -> None:
            self._playback = prior_playback
            self.cdm_client = prior_client
            if "android" in self.cdm_clients and prior_client is not None:
                try:
                    self.follow_cdm_client()
                except (click.ClickException, ValueError, RuntimeError, OSError):
                    pass
            self.ctx.obj.cdm = prior_cdm
            _restore_headers(self.session, prior_headers)
            _restore_cookies(self.session.cookies, prior_cookies)

        committed = False
        try:
            try:
                candidate = self._resolve_android_fallback_cdm()
            except _ANDROID_FALLBACK_ERRORS as error:
                self.log.warning(
                    "Netflix Android CDM resolution failed (%s); keeping %dp web manifest",
                    error,
                    web_max_height,
                )
                return manifest
            if candidate is None:
                return manifest

            self.ctx.obj.cdm = candidate
            self.cdm_client = "android"
            self.log.warning(
                "Netflix web manifest was capped at %dp; retrying with Android credentials playback",
                web_max_height,
            )
            try:
                restored = self._authenticate_android(credential)
                try:
                    android_manifest = self._playback_client().request_manifest(title)
                except MslError as error:
                    if not restored or error.response_code not in USER_REAUTH_RESPONSE_CODES:
                        raise
                    stale_playback = self._playback_client()
                    rejected = stale_playback.android.cache_data() if hasattr(stale_playback, "android") else None
                    self._authenticate_android(credential, rejected)
                    android_manifest = self._playback_client().request_manifest(title)
            except _ANDROID_FALLBACK_ERRORS as error:
                self.log.warning(
                    "Netflix Android fallback failed (%s); keeping %dp web manifest", error, web_max_height
                )
                return manifest

            _, android_max_height, _, _ = _summarize_manifest(android_manifest)
            if android_max_height is None or android_max_height <= web_max_height:
                return manifest

            self._fallback_credential = credential
            committed = True
            return android_manifest
        finally:
            if not committed:
                restore()

    def _playback_client(self) -> PlaybackClient:
        if self._playback is None:
            raise RuntimeError("Netflix playback client is not authenticated")
        return self._playback

    def _tracks_from_manifest(self, manifest: JsonObject, original_language: Language) -> Tracks:
        tracks = Tracks()
        links = require_object(manifest.get("links"), "manifest links")
        license_link = require_object(links.get("license"), "licence link")
        license_url = require_string(license_link.get("href"), "licence URL")
        v4_xid = optional_string(manifest.get("_v4_xid"))
        license_data: JsonObject = {"license_url": license_url}
        if v4_xid is not None:
            license_data["v4_xid"] = v4_xid
        self._add_video_tracks(tracks, manifest, original_language, license_data)
        self._add_audio_tracks(tracks, manifest, original_language, license_data)
        self._add_subtitle_tracks(tracks, manifest, original_language)
        return tracks

    def _add_video_tracks(
        self,
        tracks: Tracks,
        manifest: JsonObject,
        original_language: Language,
        license_data: JsonObject,
    ) -> None:
        video_groups = require_list(manifest.get("video_tracks"), "video tracks")
        if not video_groups:
            raise ValueError("Netflix returned no video tracks")
        for group_value in video_groups:
            group = require_object(group_value, "video track group")
            drm_header = require_object(group.get("drmHeader"), "DRM header")
            drm_bytes = require_string(drm_header.get("bytes"), "DRM header bytes")
            pssh = PSSH(drm_bytes)
            playready_pssh = _playready_pssh(drm_bytes) if is_playready_cdm(self.cdm) else None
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
                    try:
                        fps = require_number(stream.get("framerate_value"), "frame rate") / framerate_scale
                    except OverflowError:
                        raise ValueError("Netflix returned invalid frame rate") from None
                    if not math.isfinite(fps):
                        raise ValueError("Netflix returned invalid frame rate")
                tracks.add(
                    Video(
                        id_=require_string(stream.get("downloadable_id"), "video ID"),
                        url=url,
                        codec=_video_codec(profile),
                        range_=_video_range(profile),
                        bitrate=_require_bitrate_bps(stream.get("bitrate"), "video bitrate"),
                        width=int(require_number(stream.get("res_w"), "video width")),
                        height=int(require_number(stream.get("res_h"), "video height")),
                        fps=fps,
                        language=original_language,
                        edition=profile,
                        drm=(
                            [
                                PlayReady(
                                    pssh=playready_pssh,
                                    kid=require_string(stream.get("drmHeaderId"), "DRM key ID"),
                                )
                            ]
                            if playready_pssh is not None
                            else [Widevine(pssh=pssh, kid=require_string(stream.get("drmHeaderId"), "DRM key ID"))]
                        ),
                        data=dict(license_data),
                        needs_repack=True,
                        session=self.session,
                    )
                )

    def _add_audio_tracks(
        self,
        tracks: Tracks,
        manifest: JsonObject,
        original_language: Language,
        license_data: JsonObject,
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
                        bitrate=_require_bitrate_bps(stream.get("bitrate"), "audio bitrate"),
                        channels=require_channels(stream.get("channels")),
                        descriptive=str(audio.get("rawTrackType", "")).lower() == "assistive",
                        name="Original" if language.language == original_language.language else None,
                        joc=6 if "atmos" in profile else None,
                        data=dict(license_data),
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
        audio_tracks = [
            require_object(audio_value, "audio track")
            for audio_value in require_list(manifest.get("audio_tracks"), "audio tracks")
        ]
        for audio in audio_tracks:
            description = optional_string(audio.get("languageDescription")) or ""
            if description.endswith(" [Original]"):
                return Language.get(require_string(audio.get("language"), "original language"))
        for audio in audio_tracks:
            if audio.get("trackType") == "PRIMARY" and audio.get("isNative") is True:
                return Language.get(require_string(audio.get("language"), "original language"))
        if audio_tracks:
            return Language.get(require_string(audio_tracks[0].get("language"), "audio language"))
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
                if not (
                    isinstance(start, int)
                    and not isinstance(start, bool)
                    and isinstance(end, int)
                    and not isinstance(end, bool)
                    and 0 <= start < end
                ):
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
        chapters = [
            chapter
            for timestamp in sorted(names)
            if (chapter := _optional_chapter(timestamp, names[timestamp])) is not None
        ]
        credits = data.get("creditsOffset")
        if isinstance(credits, (int, float)) and not isinstance(credits, bool):
            try:
                credits_seconds = float(credits)
            except OverflowError:
                credits_seconds = -1.0
            if math.isfinite(credits_seconds) and credits_seconds > 0:
                credits_chapter = _optional_chapter(credits_seconds, "Credits")
                # A chapter already at that time keeps its name: Chapters rejects a repeat.
                if credits_chapter is not None and all(
                    chapter.timestamp != credits_chapter.timestamp for chapter in chapters
                ):
                    chapters.append(credits_chapter)
        return Chapters(chapters)

    def get_widevine_service_certificate(self, **_: object) -> str | None:
        certificate = self.config.get("certificate")
        return certificate if isinstance(certificate, str) and certificate else None

    def _request_track_license(self, *, challenge: bytes, track: AnyTrack) -> str:
        track_data = require_object(track.data, "track data")
        license_url = require_string(track_data.get("license_url"), "licence URL")
        playback = self._playback_client()
        v4_xid = optional_string(track_data.get("v4_xid"))
        if isinstance(playback, WebPlayback) and v4_xid is not None:
            result = playback.request_license(
                challenge=challenge,
                license_url=license_url,
                xid=v4_xid,
            )
        else:
            result = playback.request_license(challenge=challenge, license_url=license_url)
        return extract_license_response(result)

    def get_widevine_license(self, *, challenge: bytes, title: Title_T, track: AnyTrack) -> str:
        del title
        return self._request_track_license(challenge=challenge, track=track)

    def get_playready_license(self, *, challenge: bytes | str, title: Title_T, track: AnyTrack) -> str:
        del title
        # pyplayready hands back a str challenge; MSL only accepts bytes.
        challenge_bytes = challenge.encode() if isinstance(challenge, str) else challenge
        return self._request_track_license(challenge=challenge_bytes, track=track)
