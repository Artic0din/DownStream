"""SBS On Demand service for watch and TV series URLs."""

from __future__ import annotations

import re
import time
from collections.abc import Generator
from http.cookiejar import Cookie
from http.cookiejar import CookieJar
from pathlib import PurePosixPath
from typing import cast
from urllib.parse import urlsplit

import click
from langcodes import Language

from downstream.services._common.availability import record_episode_access
from downstream.services._common.payloads import (
    optional_int,
    JsonObject,
    PayloadValidator,
    optional_https_url,
    make_search_result,
    with_artwork,
)
from downstream.services._common.provider_http import (
    ProviderUnavailableError,
    load_manifest_tracks,
    request as provider_request,
)
from downstream.services._common import retry_log_filter  # noqa: F401
from downstream.services._common.dai import (
    DAI_HLS_STREAM_URL as DAI_STREAM_URL,
    is_dai_ad_segment as _is_dai_ad_segment,
)
from downstream.services._common.paired_auth import (
    AuthLifecycle,
    PairedResult,
    PairedSessionAdapter,
    PairedSessionCoordinator,
    PairingPrompt,
    SavedSession,
    SavedSessionStatus,
    execute_with_auth_retry,
    run_device_pairing,
)
from downstream.services._common.session_files import SessionStore

from downstream.downloader.core.cdm.detect import is_playready_cdm
from downstream.downloader.core.credential import Credential
from downstream.downloader.core.manifests import HLS
from downstream.downloader.core.search_result import SearchResult
from downstream.downloader.core.service import Service
from downstream.downloader.core.titles import Episode, Movie, Movies, Series, Title_T, Titles_T
from downstream.downloader.core.tracks import Chapter, Chapters, Subtitle, Tracks

from .pairing import (
    AUTH_BASE_URL,
    REFRESH_COOKIE,
    REFRESH_COOKIE_DOMAINS,
    CookieState,
    DevicePairing,
    PairedSession,
    refresh_cookie_states,
)


TOKEN_EXPIRY_MARGIN = 60
DEVICE_NAME = "DownStream"
DRM_STREAM = "GoogleDAI_DRM_HLS"
CLEAR_STREAM = "AES_HLS"
LICENCE_HOST_SUFFIX = ".keyos.com"
DEFAULT_IMAGE_ENDPOINT = "https://image.pr.sbsod.com/{id}"
IMAGE_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")
# ISO-8601 durations as the playback reply writes them: PT50M35S, PT40S, and P0D for zero.
MEDIA_TIME_RE = re.compile(r"P(?!$)(?:(\d+)D)?(?:T(?=\d)(?:(\d+)H)?(?:(\d+)M)?(?:(\d+(?:\.\d+)?)S)?)?")
# The core's chapter timestamps stop at 99:59:59.999.
CHAPTER_LIMIT_MS = 100 * 60 * 60 * 1000
# An end marker has no name: it closes the named chapter before it.
CHAPTER_EVENTS = {"openingCreditsBegin": "Intro", "openingCreditsEnd": None, "closingCreditsBegin": "Credits"}
_PAYLOAD = PayloadValidator("SBS")
require_object = _PAYLOAD.object
require_list = _PAYLOAD.list
require_string = _PAYLOAD.string
require_int = _PAYLOAD.integer


class TransientSessionError(ProviderUnavailableError):
    """The saved session could not be refreshed because SBS is temporarily unavailable."""


def _subtitle_codec(track_format: str, url: str) -> Subtitle.Codec | None:
    hint = track_format.lower().removeprefix("text/").replace("webvtt", "vtt")
    suffix = PurePosixPath(urlsplit(url).path).suffix.removeprefix(".")
    for candidate in (hint, suffix):
        try:
            return Subtitle.Codec.from_mime(candidate)
        except ValueError:
            continue
    return None


def _media_time_ms(value: object) -> int | None:
    match = MEDIA_TIME_RE.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        return None
    days, hours, minutes, seconds = (float(group or 0) for group in match.groups())
    milliseconds = (((days * 24 + hours) * 60 + minutes) * 60 + seconds) * 1000
    return round(milliseconds) if milliseconds < CHAPTER_LIMIT_MS else None


class SBS(Service):
    """Fetch SBS On Demand metadata and direct HLS tracks."""

    AUTH_METHODS = ("pairing",)
    ANONYMOUS_SEARCH = False
    GEOFENCE = ("AU",)
    WATCH_PATH = re.compile(r"^/ondemand/watch/(?P<id>\d+)/?$")
    SERIES_PATH = re.compile(r"^/ondemand/tv-series/(?P<slug>[a-z0-9]+(?:-[a-z0-9]+)*)/?$")
    MAX_SEARCH_PAGES = 20
    MAX_SEARCH_RESULTS = 200

    @staticmethod
    @click.command(name="SBS", short_help="https://www.sbs.com.au/ondemand", help=__doc__)
    @click.argument("title", type=str)
    @click.pass_context
    def cli(ctx: click.Context, title: str) -> SBS:
        return SBS(ctx, title)

    def __init__(self, ctx: click.Context, title: str) -> None:
        try:
            self.title_kind, self.title_id = self.parse_title_url(title)
        except ValueError:
            parsed = urlsplit(title)
            if parsed.netloc or title.lower().startswith(("http://", "https://")):
                raise
            # Serve's search route passes the user's free-text query; keep it for search() and
            # let get_titles keep failing closed on it. Colon titles parse with a scheme-shaped
            # prefix and are still free text.
            self.title_kind, self.title_id = "query", title
        self._streams: dict[str, JsonObject] = {}
        self._licences: dict[str, tuple[str, str, str]] = {}
        self.cdm = ctx.obj.cdm
        self.access_token: str | None = None
        self._access_token_expires_at = 0
        super().__init__(ctx)

    _sessions = SessionStore.from_config("SBS")
    _auth_lifecycle = AuthLifecycle.descriptor()

    @classmethod
    def parse_title_url(cls, title: str) -> tuple[str, str]:
        parsed = urlsplit(title)
        if parsed.scheme == "https" and parsed.hostname in {"sbs.com.au", "www.sbs.com.au"}:
            if match := cls.WATCH_PATH.fullmatch(parsed.path):
                return "watch", match.group("id")
            if match := cls.SERIES_PATH.fullmatch(parsed.path):
                return "series", match.group("slug")
        raise ValueError("Expected an SBS On Demand watch or TV series URL")

    def authenticate(self, cookies: CookieJar | None = None, credential: Credential | None = None) -> None:
        super().authenticate(cookies, credential)
        self._auth_lifecycle.ready()
        self._ensure_fresh_access_token()
        self._auth_lifecycle.authenticated("pairing")

    def _paired_coordinator(self) -> PairedSessionCoordinator[tuple[str, int] | tuple[PairedSession, int]]:
        coordinator = getattr(self, "_paired_auth_coordinator", None)
        if coordinator is not None:
            return coordinator

        def inspect_saved(state: JsonObject) -> SavedSession[tuple[str, int] | tuple[PairedSession, int]]:
            self._install_cookies(require_list(state.get("cookies"), "session cookies"))
            access_token = require_string(state.get("access_token"), "session access token")
            expires_at = require_int(state.get("expires_at"), "session access token expiry")
            now = time.time()
            if expires_at > now + TOKEN_EXPIRY_MARGIN:
                return SavedSession(
                    SavedSessionStatus.USABLE,
                    identity=access_token,
                    session=(access_token, expires_at),
                )
            return SavedSession(
                SavedSessionStatus.EXPIRED,
                identity=access_token,
                session=(access_token, expires_at),
                grace_expires_at=expires_at,
            )

        def install(session: tuple[str, int] | tuple[PairedSession, int]) -> bool:
            first, expires_at = session
            if isinstance(first, PairedSession):
                self._install_paired_session(first, expires_at=expires_at)
            else:
                self.access_token = first
                self._access_token_expires_at = expires_at
            return True

        def refresh(_state: JsonObject) -> PairedResult[tuple[str, int] | tuple[PairedSession, int]] | None:
            refreshed = self._refresh_paired_session()
            if refreshed is None:
                return None
            # Validate persisted cookies before writing so an invalid cookie never corrupts the session file.
            self._parse_cookies(cast(list[object], refreshed.cookies))
            expires_at = int(time.time()) + refreshed.expires_in
            return PairedResult(
                session=(refreshed, expires_at),
                state={
                    "access_token": refreshed.access_token,
                    "cookies": refreshed.cookies,
                    "expires_at": expires_at,
                },
            )

        def pair(_prior: JsonObject | None) -> PairedResult[tuple[str, int] | tuple[PairedSession, int]]:
            paired = self._pair_interactively()
            self._parse_cookies(cast(list[object], paired.cookies))
            expires_at = int(time.time()) + paired.expires_in
            return PairedResult(
                session=(paired, expires_at),
                state={
                    "access_token": paired.access_token,
                    "cookies": paired.cookies,
                    "expires_at": expires_at,
                },
            )

        coordinator = PairedSessionCoordinator(
            self._sessions,
            self._auth_lifecycle,
            PairedSessionAdapter(
                inspect_saved=inspect_saved,
                install=install,
                refresh=refresh,
                pair=pair,
                is_memory_fresh=lambda: (
                    self.access_token is not None and self._access_token_expires_at > time.time() + TOKEN_EXPIRY_MARGIN
                ),
                current_identity=lambda: self.access_token,
                on_before_pair=lambda _prior: self._install_cookies([]),
            ),
            input_bridge=lambda: getattr(self, "_input_bridge", None),
        )
        self._paired_auth_coordinator = coordinator
        return coordinator

    def _ensure_fresh_access_token(self, *, force: bool = False) -> bool:
        had_access_token = self.access_token is not None
        outcome = self._paired_coordinator().ensure_session(
            force=force,
            rejected_identity=self.access_token if force else None,
        )
        return had_access_token and outcome.changed

    def _pair_interactively(self) -> PairedSession:
        def start() -> PairingPrompt[PairedSession]:
            pairing = DevicePairing(
                self.session,
                api_key=self._auth_api_key(),
                device_name=DEVICE_NAME,
            )
            pairing.start()
            return PairingPrompt(
                message=f"Open {pairing.approval_url}, sign in, and enter SBS code {pairing.code}",
                check=pairing.poll,
                timeout=pairing.expires_in,
                interval=pairing.interval,
                url=pairing.approval_url,
                code=pairing.code,
                expires_at=pairing.expires_at,
            )

        return run_device_pairing(
            input_bridge=getattr(self, "_input_bridge", None),
            wait_for_approval=self.wait_for_approval,
            start=start,
        )

    def _refresh_paired_session(self) -> PairedSession | None:
        previous_cookies = self._refresh_cookie_states()
        headers = {
            "accept-language": "en",
            "Content-Type": "application/json",
            "x-api-key": self._auth_api_key(),
        }
        try:
            response = provider_request(
                self.session,
                "POST",
                f"{AUTH_BASE_URL}refresh",
                service="SBS",
                operation="account renewal",
                headers=headers,
                json={"deviceName": DEVICE_NAME, "refreshTokenInBody": False},
                timeout=10,
            )
        except ProviderUnavailableError as error:
            raise TransientSessionError(str(error)) from None
        if response.status_code in {400, 401, 403}:
            return None
        if response.status_code in {408, 425, 429} or response.status_code >= 500:
            raise TransientSessionError(f"SBS account renewal is temporarily unavailable (HTTP {response.status_code})")
        if response.status_code != 200:
            raise ValueError(f"SBS session refresh failed with HTTP {response.status_code}")
        payload = require_object(response.json(), "session refresh")
        expires_in = require_int(payload.get("expiresIn"), "access token expiry")
        if expires_in < 1:
            raise ValueError("SBS returned invalid access token expiry")
        return PairedSession(
            access_token=require_string(payload.get("accessToken"), "access token"),
            expires_in=expires_in,
            cookies=self._refresh_cookie_states(previous_cookies),
        )

    def _auth_api_key(self) -> str:
        api_key = self.config.get("auth_api_key")
        if not isinstance(api_key, str) or not api_key:
            raise ValueError("Configure services.SBS.auth_api_key before pairing SBS")
        return api_key

    def _install_paired_session(self, paired: PairedSession, *, expires_at: int | None = None) -> None:
        self._install_cookies(cast(list[object], paired.cookies))
        self.access_token = paired.access_token
        self._access_token_expires_at = int(time.time()) + paired.expires_in if expires_at is None else expires_at

    def _refresh_cookie_states(self, previous: list[CookieState] | None = None) -> list[CookieState]:
        cookies = refresh_cookie_states(self.session)
        if len(cookies) == 1:
            return cookies
        rotated = [cookie for cookie in cookies if previous is not None and cookie not in previous]
        if len(rotated) == 1:
            return rotated
        raise ValueError("SBS refresh did not return one domain-scoped refresh cookie")

    @staticmethod
    def _parse_cookies(values: list[object]) -> list[Cookie]:
        parsed: list[Cookie] = []
        for raw_cookie in values:
            cookie = require_object(raw_cookie, "session cookie")
            domain = require_string(cookie.get("domain"), "session cookie domain")
            if domain.lstrip(".").lower() not in REFRESH_COOKIE_DOMAINS:
                raise ValueError("SBS session cookie has an invalid domain")
            name = require_string(cookie.get("name"), "session cookie name")
            if name != REFRESH_COOKIE:
                raise ValueError("SBS session contains an unexpected cookie")
            path = require_string(cookie.get("path"), "session cookie path")
            value = require_string(cookie.get("value"), "session cookie value")
            secure = cookie.get("secure")
            domain_specified = cookie.get("domain_specified")
            expires = cookie.get("expires")
            if not isinstance(secure, bool) or not isinstance(domain_specified, bool):
                raise ValueError("SBS session cookie flags are invalid")
            if expires is not None and (isinstance(expires, bool) or not isinstance(expires, int)):
                raise ValueError("SBS session cookie expiry is invalid")
            parsed.append(
                Cookie(
                    version=0,
                    name=name,
                    value=value,
                    port=None,
                    port_specified=False,
                    domain=domain,
                    domain_specified=domain_specified,
                    domain_initial_dot=domain.startswith("."),
                    path=path,
                    path_specified=True,
                    secure=secure,
                    expires=expires,
                    discard=expires is None,
                    comment=None,
                    comment_url=None,
                    rest={"HttpOnly": None},
                    rfc2109=False,
                )
            )
        return parsed

    def _install_cookies(self, values: list[object]) -> None:
        parsed = self._parse_cookies(values)
        for cookie in tuple(self.session.cookies):
            if cookie.name == REFRESH_COOKIE and cookie.domain.lstrip(".").lower() in REFRESH_COOKIE_DOMAINS:
                self.session.cookies.clear(cookie.domain, cookie.path, cookie.name)
        for cookie in parsed:
            self.session.cookies.set_cookie(cookie)

    def search(self) -> Generator[SearchResult, None, None]:
        # DownStream's "Find it on SBS" button: the SBS On Demand web app's own content-search
        # index (its public x-api-key ships in the site's JS, so no login is needed).
        endpoints = require_object(self.config.get("endpoints"), "endpoint configuration")
        search_url = require_string(endpoints.get("search"), "search endpoint")
        api_key = require_string(self.config.get("search_api_key"), "search API key")
        seen: set[str] = set()
        seen_cursors: set[str] = set()
        cursor: str | None = None
        for _ in range(self.MAX_SEARCH_PAGES):
            params = {"q": self.title_id}
            if cursor is not None:
                params["cursor"] = cursor
            response = self.session.get(
                search_url,
                params=params,
                headers={"x-api-key": api_key, "Accept-Language": "en"},
            )
            response.raise_for_status()
            payload = require_object(response.json(), "search response")
            items = require_list(payload.get("items"), "search items")
            meta = require_object(payload.get("meta"), "search metadata")
            for raw_item in items:
                result = self._search_result(require_object(raw_item, "search item"))
                if result is None or result.url is None or result.url in seen:
                    continue
                seen.add(result.url)
                yield result
                if len(seen) >= self.MAX_SEARCH_RESULTS:
                    return
            next_cursor = meta.get("nextCursor")
            # Any repeated cursor ends pagination, not just a consecutive repeat:
            # an upstream cycle (A → B → A) would otherwise page forever.
            if not isinstance(next_cursor, str) or not next_cursor or next_cursor in seen_cursors:
                break
            seen_cursors.add(next_cursor)
            cursor = next_cursor
        else:
            if getattr(self, "log", None) is not None:
                self.log.warning("SBS search reached the %d-page limit", self.MAX_SEARCH_PAGES)

    def _search_result(self, item: JsonObject) -> SearchResult | None:
        # Series list through the catalogue by slug; standalone movies and programmes play
        # straight from their watch ID. News series, pages and live streams have no such path.
        entity_type = item.get("entityType")
        title = item.get("title")
        if not isinstance(title, str) or not title:
            return None
        label = None
        if entity_type == "TV_SERIES":
            slug = item.get("slug")
            if not isinstance(slug, str) or not slug:
                return None
            url = f"https://www.sbs.com.au/ondemand/tv-series/{slug}"
            seasons = item.get("seasonCount")
            if isinstance(seasons, int) and not isinstance(seasons, bool) and seasons > 0:
                label = f"{seasons} season" if seasons == 1 else f"{seasons} seasons"
        elif entity_type in ("MOVIE", "TV_PROGRAM") and item.get("liveStream") is not True:
            media_id = item.get("mpxMediaID")
            if not isinstance(media_id, int) or isinstance(media_id, bool):
                return None
            url = f"https://www.sbs.com.au/ondemand/watch/{media_id}"
            year = item.get("releaseYear")
            if isinstance(year, int) and not isinstance(year, bool):
                label = str(year)
        else:
            return None
        try:
            self.parse_title_url(url)
        except ValueError:
            return None
        description = item.get("description")
        return make_search_result(
            SearchResult,
            id_=url,
            title=title,
            description=description if isinstance(description, str) else None,
            label=label,
            url=url,
            image=self._image_url(item.get("images"), prefer_portrait=True),
        )

    def _image_url(self, images: object, *, prefer_portrait: bool) -> str | None:
        if not isinstance(images, list):
            return None
        endpoints = self.config.get("endpoints") if isinstance(self.config, dict) else None
        template = endpoints.get("image") if isinstance(endpoints, dict) else None
        if not isinstance(template, str) or "{id}" not in template:
            template = DEFAULT_IMAGE_ENDPOINT

        preferences = (
            (("2:3", "KEY_ART"), ("2:3", "BANNER"), ("16:9", "KEY_ART"), ("16:9", "BANNER"))
            if prefer_portrait
            else (("16:9", "KEY_ART"), ("16:9", "BANNER"), ("2:3", "KEY_ART"), ("2:3", "BANNER"))
        )
        best_url: str | None = None
        best_rank = len(preferences) + 2
        for entry in images:
            if not isinstance(entry, dict):
                continue
            image_id = entry.get("id")
            if not isinstance(image_id, str) or not IMAGE_ID_RE.fullmatch(image_id):
                continue
            url = optional_https_url(template.format(id=image_id))
            if url is None:
                continue
            category = entry.get("category") if isinstance(entry.get("category"), str) else ""
            parts = category.split("|")
            aspect = parts[0] if parts else ""
            kind = parts[-1] if parts else ""
            try:
                rank = preferences.index((aspect, kind))
            except ValueError:
                rank = len(preferences) + 1 if kind in ("TITLE_TREATMENT", "MASK") else len(preferences)
            if rank < best_rank:
                best_rank = rank
                best_url = url
        return best_url

    def get_titles(self) -> Titles_T:
        if self.title_kind == "query":
            raise ValueError(
                f"Expected an SBS On Demand watch or TV series URL, not the search query {self.title_id!r}"
            )
        if self.title_kind == "series":
            return self._get_series_titles()

        stream = self._request_stream(self.title_id)
        entity_type = require_string(stream.get("entityType"), "entity type")
        title = require_string(stream.get("title"), "title")
        language = self.catalogue_language(stream)

        if entity_type in {"TV_EPISODE", "NEWS_EPISODE", "SPORTS_EPISODE"}:
            return Series(
                [
                    Episode(
                        id_=self.title_id,
                        service=self.__class__,
                        title=require_string(stream.get("seriesTitle"), "series title"),
                        season=require_int(stream.get("seasonNumber"), "season number"),
                        number=require_int(stream.get("episodeNumber"), "episode number"),
                        name=title,
                        language=language,
                        data=with_artwork(
                            cover_url=self._image_url(stream.get("images"), prefer_portrait=False),
                            series_cover_url=self._image_url(stream.get("images"), prefer_portrait=True),
                        ),
                    )
                ]
            )

        if entity_type in {"MOVIE", "TV_PROGRAM"}:
            return Movies(
                [
                    Movie(
                        id_=self.title_id,
                        service=self.__class__,
                        name=title,
                        language=language,
                        data=with_artwork(cover_url=self._image_url(stream.get("images"), prefer_portrait=True)),
                    )
                ]
            )

        raise ValueError(f"SBS returned unsupported entity type {entity_type}")

    @staticmethod
    def catalogue_language(payload: JsonObject) -> Language | None:
        """The one language the catalogue names, else None.

        SBS lists language names ("Italian", "Norwegian"), and `localeID` is the
        page language rather than the content's. A multilingual title names
        several, so it reports no single original.
        """
        entries = payload.get("languages")
        if not isinstance(entries, list):
            return None
        languages: dict[str, Language] = {}
        for entry in entries:
            if not isinstance(entry, str) or not entry.strip():
                continue
            try:
                language = Language.find(entry.strip())
            except LookupError:
                # An unrecognised name is not evidence for any language.
                return None
            if language.is_valid() and language.language not in (None, "mul", "und", "zxx"):
                languages[str(language)] = language
        return next(iter(languages.values())) if len(languages) == 1 else None

    def _get_series_titles(self) -> Series:
        endpoints = require_object(self.config.get("endpoints"), "endpoint configuration")
        catalogue_url = self._https_url(endpoints.get("catalogue"), "catalogue").format(slug=self.title_id)
        response = self.session.get(
            catalogue_url,
            headers={"Accept-Language": "en"},
        )
        if response.status_code == 404:
            raise ValueError(
                f"SBS On Demand series {self.title_id} was not found; it may have been removed or the URL is wrong"
            )
        response.raise_for_status()
        catalogue = require_object(response.json(), "series catalogue")
        if require_string(catalogue.get("entityType"), "entity type") != "TV_SERIES":
            raise ValueError("SBS returned an invalid TV series catalogue")

        series_title = require_string(catalogue.get("title"), "series title")
        series_cover_url = self._image_url(catalogue.get("images"), prefer_portrait=True)
        language = self.catalogue_language(catalogue)
        episodes: list[Episode] = []
        for raw_season in require_list(catalogue.get("seasons"), "seasons"):
            season = require_object(raw_season, "season")
            for raw_episode in require_list(season.get("episodes"), "episodes"):
                episode = require_object(raw_episode, "episode")
                if require_string(episode.get("entityType"), "episode entity type") != "TV_EPISODE":
                    raise ValueError("SBS returned an invalid TV episode")
                episodes.append(
                    Episode(
                        id_=str(require_int(episode.get("mpxMediaID"), "MPX media ID")),
                        service=self.__class__,
                        title=series_title,
                        season=require_int(episode.get("seasonNumber"), "season number"),
                        number=require_int(episode.get("episodeNumber"), "episode number"),
                        name=require_string(episode.get("title"), "episode title"),
                        language=language,
                        data=with_artwork(
                            cover_url=self._image_url(episode.get("images"), prefer_portrait=False),
                            series_cover_url=series_cover_url,
                        ),
                    )
                )

        if not episodes:
            raise ValueError("SBS returned no episodes")
        return Series(episodes)

    def get_tracks(self, title: Title_T) -> Tracks:
        stream = self._request_stream(str(title.id))
        providers = [
            require_object(raw_provider, "stream provider")
            for raw_provider in require_list(stream.get("streamProviders"), "stream providers")
        ]
        if isinstance(title, Episode):
            record_episode_access(
                title,
                stream,
                granted=any(p.get("type") in (DRM_STREAM, CLEAR_STREAM) for p in providers)
                and stream.get("entityType") in ("TV_EPISODE", "NEWS_EPISODE", "SPORTS_EPISODE")
                and optional_int(stream.get("seasonNumber")) == title.season
                and optional_int(stream.get("episodeNumber")) == title.number,
            )
        if drm_provider := next((p for p in providers if p.get("type") == DRM_STREAM), None):
            return self._drm_tracks(title, drm_provider)
        provider = next((p for p in providers if p.get("type") == CLEAR_STREAM), None)
        if provider is None:
            raise ValueError("SBS returned no direct HLS stream")

        manifest_url = self._https_url(provider.get("url"), "manifest")
        # unk, not None: the HLS parser can fail on the und fallback for an unknown language.
        tracks = load_manifest_tracks(
            HLS, manifest_url, session=self.session, service="SBS", language=title.language or "unk"
        )

        for raw_track in require_list(provider.get("textTracks"), "text tracks"):
            text_track = require_object(raw_track, "text track")
            url = self._https_url(text_track.get("url"), "text track")
            language = text_track.get("lang")
            track_format = text_track.get("format")
            codec = _subtitle_codec(track_format if isinstance(track_format, str) else "", url)
            if not (isinstance(language, str) and language.strip()) or codec is None:
                # One unusable entry must not cost the title its other tracks.
                self.log.warning(f"Skipping SBS text track with language {language!r} and format {track_format!r}")
                continue
            tracks.add(
                Subtitle(
                    url=url,
                    language=language,
                    codec=codec,
                    cc=text_track.get("type") == "CAPTION",
                ),
                warn_only=True,
            )

        return tracks

    def _drm_tracks(self, title: Title_T, provider: JsonObject) -> Tracks:
        # #397: SBS serves this title only as a Google DAI stream with KeyOS DRM.
        drm = require_object(provider.get("drm"), "stream DRM")
        system = "playready" if is_playready_cdm(self.cdm) else "widevine"
        licence_url = drm.get(f"{system}LicenseURL")
        if not licence_url:
            raise ValueError(f"SBS returned no {system} licence URL")
        licence_url = self._https_url(licence_url, "licence")
        # The licence request carries the stream's authentication XML; keep it on KeyOS.
        licence_url = _PAYLOAD.https_url(
            licence_url,
            "licence",
            domains=(LICENCE_HOST_SUFFIX,),
            message="SBS licence URL is not a KeyOS licence server",
        )
        self._licences[str(title.id)] = (
            system,
            licence_url,
            require_string(drm.get("authenticationXML"), "licence authentication"),
        )
        response = self.session.post(
            DAI_STREAM_URL.format(
                content_source=_PAYLOAD.path_segment(provider.get("contentSourceID"), "DAI content source"),
                video=_PAYLOAD.path_segment(provider.get("videoID"), "DAI video ID"),
            )
        )
        response.raise_for_status()
        manifest_url = self._https_url(require_object(response.json(), "DAI stream").get("stream_manifest"), "manifest")
        tracks = load_manifest_tracks(
            HLS, manifest_url, session=self.session, service="SBS", language=title.language or "unk"
        )
        for track in tracks:
            track.OnSegmentFilter = _is_dai_ad_segment
        return tracks

    def get_widevine_license(self, *, challenge: bytes, title: Title_T, track: object) -> bytes:
        return self._licence(title, challenge, "widevine")

    def get_playready_license(self, *, challenge: bytes, title: Title_T, track: object) -> bytes:
        return self._licence(title, challenge, "playready")

    def _licence(self, title: Title_T, challenge: bytes, system: str) -> bytes:
        negotiated, licence_url, authentication = self._licences[str(title.id)]
        if system != negotiated:
            raise ValueError(f"SBS returned a {negotiated} licence for this stream, not {system}")
        response = self.session.post(
            licence_url,
            data=challenge,
            headers={"customdata": authentication},
            # requests strips only Authorization on a cross-host redirect, so customdata would follow.
            allow_redirects=False,
        )
        if 300 <= response.status_code < 400:
            raise ValueError(f"SBS refused the {system} licence request with HTTP {response.status_code}")
        response.raise_for_status()
        return response.content

    def _drm_request(self) -> JsonObject | None:
        if self.cdm is None:
            return None
        level = getattr(self.cdm, "security_level", None)
        if is_playready_cdm(self.cdm):
            return {"type": "playready", "level": "SL3000" if level == 3000 else "SL2000"}
        return {"type": "widevine", "level": "L1" if level == 1 else "L3"}

    def get_chapters(self, title: Title_T) -> Chapters:
        stream = self._streams.get(str(title.id), {})
        events = stream.get("playbackEvents")
        if not isinstance(events, list):
            return Chapters()
        duration = _media_time_ms(stream.get("duration"))
        starts: dict[str, int] = {}
        for event in events:
            kind = event.get("type") if isinstance(event, dict) else None
            if isinstance(kind, str) and kind in CHAPTER_EVENTS:
                position = _media_time_ms(event.get("time"))
                if position is not None and (duration is None or position < duration):
                    starts.setdefault(kind, position)
        intro = starts.get("openingCreditsBegin")
        if intro is None or starts.get("openingCreditsEnd", intro) <= intro:
            starts.pop("openingCreditsEnd", None)
        markers: dict[int, str | None] = {}
        for kind, position in starts.items():
            if markers.get(position) is None:
                markers[position] = CHAPTER_EVENTS[kind]
        return Chapters(Chapter(position, markers[position]) for position in sorted(markers))

    def _request_stream(self, mpx_media_id: str) -> JsonObject:
        if stream := self._streams.get(mpx_media_id):
            return stream

        endpoints = require_object(self.config.get("endpoints"), "endpoint configuration")
        playback_url = self._https_url(endpoints.get("playback"), "playback").format(id=mpx_media_id)
        drm_request = self._drm_request()
        body: JsonObject = {
            "deviceClass": "web",
            "advertising": {"headerBidding": True, "sbsTargetingOptOut": True},
            "streamOptions": {"audio": "demuxed"},
            "streamProviders": [DRM_STREAM, CLEAR_STREAM] if drm_request else [CLEAR_STREAM],
        }
        if drm_request:
            body["drm"] = drm_request
        response = execute_with_auth_retry(
            self._auth_lifecycle,
            lambda: self.session.post(
                playback_url,
                headers={"Accept-Language": "en", "Authorization": f"Bearer {self.access_token}"},
                json=body,
            ),
            prepare=lambda: "pairing" if self._ensure_fresh_access_token(force=False) else None,
            is_rejected=lambda reply: reply.status_code == 401,
            is_success=lambda reply: 200 <= reply.status_code < 300,
            recover=lambda _reply: (self._ensure_fresh_access_token(force=True), "pairing")[1],
            observe_retry_rejection=True,
        )
        response.raise_for_status()
        stream = require_object(response.json(), "playback response")
        self._streams[mpx_media_id] = stream
        return stream

    @staticmethod
    def _https_url(value: object, name: str) -> str:
        return _PAYLOAD.https_url(value, name)
