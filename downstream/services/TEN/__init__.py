from __future__ import annotations

import json
import re
import time
import uuid
from collections.abc import Generator
from functools import partial
from http.cookiejar import CookieJar
from typing import Any

import click
from requests import HTTPError, RequestException

from downstream.services._common.availability import record_episode_access
from downstream.services._common.payloads import (
    PayloadValidator,
    make_search_result,
    optional_https_url,
    optional_int,
    with_artwork,
)
from downstream.services._common.provider_http import (
    ProviderUnavailableError,
    load_manifest_tracks,
    request as provider_request,
)
from downstream.services._common import retry_log_filter  # noqa: F401
from downstream.services._common.dai import DAI_HLS_STREAM_URL, is_dai_ad_segment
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

from downstream.downloader.core.credential import Credential
from downstream.downloader.core.manifests import HLS
from downstream.downloader.core.search_result import SearchResult
from downstream.downloader.core.service import Service
from downstream.downloader.core.titles import Episode, Movie, Movies, Series, Title_T, Titles_T
from downstream.downloader.core.tracks import Chapters, Tracks

from .pairing import DevicePairing, _positive_int, auth_header

ORIGINAL_LANGUAGE = "en"
AD_HOST = "redirector.googlevideo.com"
WEB_API_URL = "https://10.com.au/api/v3/web"
SEARCH_API_URL = f"{WEB_API_URL}/search"
SEARCH_CONTENT_TYPES = frozenset({"show", "shows", "movie", "movies"})
MAX_SEARCH_PAGES = 5
MAX_SEASON_PAGES = 100
SEASON_PAGE_SIZE = 100
_RESERVED_SLUG = r"(?!show(?:/|$)|movie(?:/|$)|live(?:/|$)|sport(?:/|$)|news(?:/|$)|search(?:/|$))"
SEASON_TITLE_RE = re.compile(r"^(?:(?:season|series)\s+)?(?P<number>\d+)\b", re.IGNORECASE)
EPISODE_TITLE_RE = re.compile(r"\bEp\.\s*(?P<number>\d+)")
VIDEO_LINK_RE = re.compile(r"/video/(?P<id>[a-z0-9]+)/?$")
NEXT_BASE_PATH_RE = re.compile(
    r'"basePath"\s*:\s*"/(?P<kind>show|movie)/(?P<slug>[a-z0-9-]+)/(?P<code>(?:sh|mv)[a-z0-9]+)"'
)
NEXT_HERO_CODE_RE = re.compile(r'"heroUrlCode"\s*:\s*"(?P<code>(?:sh|mv)[a-z0-9]+)"')
REQUEST_TIMEOUT = 30
PAIRING_REQUEST_TIMEOUT = 10
TOKEN_EXPIRY_MARGIN = 60
_PAYLOAD = PayloadValidator("TEN")


class TEN(Service):
    GEOFENCE = ("au",)
    AUTH_METHODS = ("pairing",)
    ANONYMOUS_SEARCH = True

    TITLE_RE = re.compile(
        r"^https://(?:www\.)?10\.com\.au/(?:"
        r"show/(?P<show_slug>[a-z0-9-]+)(?:/(?P<show_code>sh[a-z0-9]+))?"
        r"|movie/(?P<movie_slug>[a-z0-9-]+)(?:/(?P<movie_code>mv[a-z0-9]+))?"
        r"|show/[a-z0-9-]+/[a-z0-9-]+/[a-z0-9-]+/video/(?P<show_video_id>[a-z0-9]+)"
        r"|movie/[a-z0-9-]+/video/(?P<movie_video_id>[a-z0-9]+)"
        rf"|{_RESERVED_SLUG}[a-z0-9-]+/(?P<v3_parent_code>(?:sh|mv)[a-z0-9]+)/video/(?P<v3_video_id>[a-z0-9]+)"
        rf"|{_RESERVED_SLUG}[a-z0-9-]+/episodes/(?:season-)?[a-z0-9-]+/(?:episode-)?[a-z0-9-]+/(?P<id>[a-z0-9]+)"
        rf"|(?P<legacy_slug>{_RESERVED_SLUG}[a-z0-9-]+)"
        r")/?$"
    )

    @staticmethod
    @click.command(name="TEN", short_help="https://10.com.au")
    @click.argument("title", type=str)
    @click.pass_context
    def cli(ctx: click.Context, **kwargs: Any) -> TEN:
        return TEN(ctx, **kwargs)

    _sessions = SessionStore.from_config("TEN")
    _auth_lifecycle = AuthLifecycle.descriptor()

    def __init__(self, ctx: click.Context, title: str) -> None:
        self.title = title
        self.access_token: str | None = None
        self._access_token_expires_at = 0
        super().__init__(ctx)
        headers = self.config.get("headers")
        if not isinstance(headers, dict) or not all(
            isinstance(key, str) and isinstance(value, str) for key, value in headers.items()
        ):
            raise ValueError("TEN headers must be configured as strings")
        self.session.headers.update(headers)

    def authenticate(
        self,
        cookies: CookieJar | None = None,
        credential: Credential | None = None,
    ) -> None:
        super().authenticate(cookies, credential)
        self._auth_lifecycle.ready()
        self._ensure_fresh_access_token()
        self._auth_lifecycle.authenticated("pairing")

    def _paired_coordinator(self) -> PairedSessionCoordinator[dict[str, object]]:
        coordinator = getattr(self, "_paired_auth_coordinator", None)
        if coordinator is not None:
            return coordinator

        def inspect_saved(state: dict[str, object]) -> SavedSession[dict[str, object]]:
            access_token, expires_at = self._session_identity(state)
            now = time.time()
            if expires_at > now + TOKEN_EXPIRY_MARGIN:
                return SavedSession(SavedSessionStatus.USABLE, identity=access_token, session=state)
            return SavedSession(
                SavedSessionStatus.EXPIRED,
                identity=access_token,
                session=state,
                grace_expires_at=expires_at,
            )

        def install(state: dict[str, object]) -> bool:
            self._install_session(state)
            return True

        def refresh(state: dict[str, object]) -> PairedResult[dict[str, object]] | None:
            refreshed = self._refresh_session(state)
            if refreshed is None:
                return None
            return PairedResult(session=refreshed, state=refreshed)

        def pair(_prior: dict[str, object] | None) -> PairedResult[dict[str, object]]:
            paired_state = self._normalize_session(self._pair_interactively())
            return PairedResult(session=paired_state, state=paired_state)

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
            ),
            input_bridge=lambda: getattr(self, "_input_bridge", None),
        )
        self._paired_auth_coordinator = coordinator
        return coordinator

    def _ensure_fresh_access_token(self, *, force: bool = False) -> None:
        self._paired_coordinator().ensure_session(
            force=force,
            rejected_identity=self.access_token if force else None,
        )

    def _pair_interactively(self) -> dict[str, object]:
        def start() -> PairingPrompt[dict[str, object]]:
            pairing_config = self.config.get("pairing")
            if not isinstance(pairing_config, dict):
                raise ValueError("TEN pairing settings must be configured")
            app_version = pairing_config.get("app_version")
            if not isinstance(app_version, str) or not app_version:
                raise ValueError("TEN pairing app version must be configured")
            endpoints = self.config["endpoints"]
            pairing = DevicePairing(
                self.session,
                generate_url=endpoints["pair"],
                status_url=endpoints["pair_status"],
                device_identifier=str(uuid.uuid4()),
                app_version=app_version,
            )
            pairing.start()
            return PairingPrompt(
                message=f"Open {pairing.approval_url}, sign in, and enter 10 code {pairing.code}",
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

    def _refresh_session(self, state: dict[str, object]) -> dict[str, object] | None:
        access_token, _ = self._session_identity(state)
        refresh_url = self._provider_url(self.config["endpoints"]["refresh"], "refresh")
        # The raw text names the refresh URL, whose "token" the API reads as a sign-in failure.
        response = provider_request(
            self.session,
            "POST",
            refresh_url,
            service="TEN",
            operation="pairing renewal",
            headers={"X-Network-Ten-Auth": auth_header()},
            json={
                "accessToken": access_token,
                "refreshToken": state["refreshToken"],
            },
            timeout=PAIRING_REQUEST_TIMEOUT,
        )
        if response.status_code in {400, 401, 403}:
            self.log.warning(
                "TEN refused the saved session renewal (HTTP %d); pairing a new device",
                response.status_code,
            )
            return None
        if response.status_code in {408, 425, 429} or response.status_code >= 500:
            raise ProviderUnavailableError(
                f"TEN pairing renewal is temporarily unavailable (HTTP {response.status_code})"
            )
        if response.status_code != 200:
            raise ValueError(f"TEN session refresh failed with HTTP {response.status_code}")
        try:
            payload = response.json()
        except ValueError:
            raise ValueError("TEN returned invalid session refresh") from None
        if not isinstance(payload, dict):
            raise ValueError("TEN returned invalid session refresh")
        new_access_token = payload.get("accessToken")
        try:
            expires_in = _positive_int(payload.get("expiresIn"), "session refresh")
        except ValueError:
            raise ValueError("TEN returned invalid session refresh") from None
        if not isinstance(new_access_token, str) or not new_access_token:
            raise ValueError("TEN returned invalid session refresh")
        payload["expiresIn"] = expires_in
        return self._normalize_session({**state, **payload})

    @staticmethod
    def _session_identity(state: dict[str, object]) -> tuple[str, int]:
        access_token = state.get("accessToken")
        refresh_token = state.get("refreshToken")
        expires_at = state.get("expiresAt")
        if (
            not isinstance(access_token, str)
            or not access_token
            or not isinstance(refresh_token, str)
            or not refresh_token
            or isinstance(expires_at, bool)
            or not isinstance(expires_at, int)
        ):
            raise ValueError("TEN saved session is invalid")
        return access_token, expires_at

    @staticmethod
    def _normalize_session(state: object) -> dict[str, object]:
        if not isinstance(state, dict) or not all(isinstance(key, str) for key in state):
            raise ValueError("TEN returned invalid renewable session")
        normalized = dict(state)
        access_token = normalized.get("accessToken")
        refresh_token = normalized.get("refreshToken")
        try:
            expires_in = _positive_int(normalized.get("expiresIn"), "access token expiry")
        except ValueError:
            raise ValueError("TEN returned invalid access token expiry") from None
        if not isinstance(access_token, str) or not access_token:
            raise ValueError("TEN returned invalid access token")
        if not isinstance(refresh_token, str) or not refresh_token:
            raise ValueError("TEN returned invalid refresh token")
        normalized["expiresIn"] = expires_in
        normalized["expiresAt"] = int(time.time()) + expires_in
        return normalized

    def _install_session(self, state: dict[str, object]) -> None:
        self.access_token, self._access_token_expires_at = self._session_identity(state)

    def get_titles(self) -> Titles_T:
        match = self.TITLE_RE.fullmatch(self.title)
        if not match:
            raise ValueError("TEN title must be a 10.com.au show, movie, or episode URL")

        movie_video_id = match.group("movie_video_id")
        v3_video_id = match.group("v3_video_id")
        v3_parent_code = match.group("v3_parent_code")
        if movie_video_id or (v3_video_id and v3_parent_code and v3_parent_code.startswith("mv")):
            video_id = movie_video_id or v3_video_id
            return Movies([self._movie_from_video(self._video(video_id), fallback_id=video_id)])

        episode_video_id = match.group("id") or match.group("show_video_id") or v3_video_id
        if episode_video_id:
            return Series([self._episode(episode_video_id)])

        show_code = match.group("show_code")
        if show_code:
            return Series(self._series(show_code))

        movie_code = match.group("movie_code")
        if movie_code:
            return Movies([self._movie(movie_code)])

        kind, url_code = self._resolve_page_target(self.title)
        if kind == "movie":
            return Movies([self._movie(url_code)])
        return Series(self._series(url_code))

    @staticmethod
    def _v3_image_url(
        images: object,
        *,
        preferred: tuple[str, ...] = ("Vertical", "Poster", "HeroLarge", "HeroSmall", "Landscape"),
    ) -> str | None:
        if isinstance(images, dict):
            return optional_https_url(images.get("src"))
        if not isinstance(images, list):
            return None
        by_type: dict[str, str] = {}
        fallback: str | None = None
        for entry in images:
            if not isinstance(entry, dict):
                continue
            url = optional_https_url(entry.get("src"))
            if url is None:
                continue
            if fallback is None:
                fallback = url
            image_type = entry.get("type")
            if isinstance(image_type, str) and image_type not in by_type:
                by_type[image_type] = url
        for image_type in preferred:
            if image_type in by_type:
                return by_type[image_type]
        return fallback

    @staticmethod
    def _is_video_url_match(match: re.Match[str]) -> bool:
        return bool(
            match.group("id")
            or match.group("show_video_id")
            or match.group("movie_video_id")
            or match.group("v3_video_id")
        )

    @staticmethod
    def _next_page(
        pagination: object,
        page: int,
        *,
        max_pages: int,
        saw_new_signature: bool,
    ) -> int | None:
        if not isinstance(pagination, dict) or not pagination.get("hasMore") or page >= max_pages:
            return None
        page_number = optional_int(pagination.get("pageNumber"), minimum=1)
        if page_number is not None and page_number != page:
            return None
        total_pages = optional_int(pagination.get("totalPages"), minimum=1)
        if total_pages is not None:
            return page + 1 if page < total_pages else None
        if page_number is not None:
            return page + 1
        return page + 1 if saw_new_signature else None

    def search(self) -> Generator[SearchResult, None, None]:
        search_query = re.sub(r"[^a-z0-9]+", " ", self.title.lower()).strip()
        if len(search_query) < 2:
            return

        seen_urls: set[str] = set()
        seen_pages: set[tuple[str, ...]] = set()
        page = 1
        while True:
            try:
                response = self.session.get(
                    SEARCH_API_URL,
                    params={"term": search_query, "page": page},
                    headers={"Accept": "application/json"},
                    timeout=REQUEST_TIMEOUT,
                )
                if not response.ok:
                    raise HTTPError(
                        f"TEN search request failed with HTTP {response.status_code}",
                        response=response,
                    )
                try:
                    search_data = response.json()
                except ValueError as error:
                    raise ValueError("TEN search response was not valid JSON") from error
                if not isinstance(search_data, dict):
                    raise ValueError("TEN search response was not an object")
                items = search_data.get("items")
                if not isinstance(items, list):
                    raise ValueError("TEN search response did not include items")
            except (RequestException, ValueError) as error:
                if page > 1 and seen_urls:
                    self.log.warning(
                        "TEN search stopped after page %d (%s); returning partial results",
                        page - 1,
                        type(error).__name__,
                    )
                    return
                raise

            page_signature: list[str] = []
            for entry in items:
                if not isinstance(entry, dict):
                    continue
                title = entry.get("title")
                link = entry.get("link")
                path = link.get("href") if isinstance(link, dict) else None
                if not isinstance(title, str) or not title or not isinstance(path, str) or not path.startswith("/"):
                    continue
                url = f"https://10.com.au{path}".rstrip("/")
                page_signature.append(url)
                content_type = entry.get("contentType")
                if not isinstance(content_type, str) or content_type.strip().lower() not in SEARCH_CONTENT_TYPES:
                    continue
                url_match = self.TITLE_RE.fullmatch(url)
                if not url_match or self._is_video_url_match(url_match) or url in seen_urls:
                    continue
                seen_urls.add(url)
                synopsis = entry.get("synopsis")
                yield make_search_result(
                    SearchResult,
                    id_=url,
                    title=title,
                    description=synopsis if isinstance(synopsis, str) and synopsis else None,
                    label=content_type,
                    url=url,
                    image=self._v3_image_url(entry.get("image")),
                )

            signature_key = tuple(page_signature)
            saw_new_signature = bool(signature_key) and signature_key not in seen_pages
            if signature_key:
                seen_pages.add(signature_key)
            next_page = self._next_page(
                search_data.get("pagination"),
                page,
                max_pages=MAX_SEARCH_PAGES,
                saw_new_signature=saw_new_signature,
            )
            if next_page is None:
                break
            page = next_page

    def get_tracks(self, title: Title_T) -> Tracks:
        playback_url = title.data.get("playbackApiEndpoint")
        if not isinstance(playback_url, str) or not playback_url:
            raise ValueError("TEN title did not provide a playback URL")
        playback_url = self._provider_url(playback_url, "playback")

        response = self._authenticated_get(
            playback_url,
            params={"device": "Tv", "platform": "vidaa", "appVersion": "v1"},
        )
        if not response.ok:
            raise HTTPError(
                f"TEN playback request failed with HTTP {response.status_code}",
                response=response,
            )
        try:
            playback = response.json()
        except ValueError as error:
            raise ValueError("TEN playback response was not valid JSON") from error
        if not isinstance(playback, dict):
            raise ValueError("TEN playback response was not an object")

        dai = playback.get("dai")
        if not isinstance(dai, dict):
            raise ValueError("TEN playback response did not include DAI data")
        source_id = dai.get("contentSourceId")
        video_id = dai.get("videoId")
        if not isinstance(source_id, str) or not source_id or not isinstance(video_id, str) or not video_id:
            raise ValueError("TEN playback response did not include DAI identifiers")
        source_id = _PAYLOAD.path_segment(source_id, "DAI content source")
        video_id = _PAYLOAD.path_segment(video_id, "DAI video ID")

        dai_auth = response.headers.get("X-DAI-AUTH")
        record_episode_access(title, playback, dai, granted=isinstance(dai_auth, str) and bool(dai_auth.strip()))
        payload = {"auth-token": dai_auth} if dai_auth else {}
        stream = self._request(
            "POST",
            DAI_HLS_STREAM_URL.format(content_source=source_id, video=video_id),
            include_credentials=False,
            data=payload,
        )
        if not isinstance(stream, dict):
            raise ValueError("TEN DAI response was not an object")
        manifest_url = stream.get("stream_manifest")
        if not isinstance(manifest_url, str) or not manifest_url:
            raise ValueError("TEN DAI response did not include an HLS manifest")
        manifest_url = _PAYLOAD.https_url(manifest_url, "HLS manifest")

        tracks = load_manifest_tracks(
            HLS, manifest_url, session=self.session, service="10 Play", language=ORIGINAL_LANGUAGE
        )
        # 10 Play muxes audio inside its HLS video variants, so each video track carries the audio language.
        for video in tracks.videos:
            video.data["audio_language"] = ORIGINAL_LANGUAGE
        ad_filter = partial(is_dai_ad_segment, exact_host=AD_HOST)
        for track in tracks:
            track.OnSegmentFilter = ad_filter
        return tracks

    def get_chapters(self, title: Title_T) -> Chapters:
        return Chapters()

    def _resolve_page_target(self, url: str) -> tuple[str, str]:
        response = self.session.get(url, timeout=REQUEST_TIMEOUT)
        if not response.ok:
            raise HTTPError(
                f"TEN title request failed with HTTP {response.status_code}",
                response=response,
            )
        final_url = getattr(response, "url", None)
        expected_kind: str | None = None
        expected_slug: str | None = None
        for candidate_url in (final_url, url):
            if not isinstance(candidate_url, str) or not candidate_url:
                continue
            clean_url = candidate_url.split("?", 1)[0].split("#", 1)[0]
            route_match = self.TITLE_RE.fullmatch(clean_url)
            if not route_match:
                continue
            if show_code := route_match.group("show_code"):
                return "show", show_code
            if movie_code := route_match.group("movie_code"):
                return "movie", movie_code
            if show_slug := route_match.group("show_slug"):
                expected_kind = expected_kind or "show"
                expected_slug = expected_slug or show_slug
            elif movie_slug := route_match.group("movie_slug"):
                expected_kind = expected_kind or "movie"
                expected_slug = expected_slug or movie_slug
            elif legacy_slug := route_match.group("legacy_slug"):
                expected_slug = expected_slug or legacy_slug

        flight = self._next_flight_text(response.text)
        candidates = [
            (match.group("kind"), match.group("slug"), match.group("code"))
            for match in NEXT_BASE_PATH_RE.finditer(flight)
            if (match.group("kind") == "show" and match.group("code").startswith("sh"))
            or (match.group("kind") == "movie" and match.group("code").startswith("mv"))
        ]
        if expected_kind is not None:
            candidates = [candidate for candidate in candidates if candidate[0] == expected_kind]
        if expected_slug:
            for kind, slug, code in candidates:
                if slug == expected_slug:
                    return kind, code
        for hero_match in NEXT_HERO_CODE_RE.finditer(flight):
            code = hero_match.group("code")
            kind = "movie" if code.startswith("mv") else "show"
            if expected_kind is None or kind == expected_kind:
                return kind, code
        if candidates:
            return candidates[0][0], candidates[0][2]
        raise ValueError("TEN title page did not include catalogue metadata")

    @staticmethod
    def _next_flight_text(html: str) -> str:
        decoder = json.JSONDecoder()
        marker = "self.__next_f.push([1,"
        chunks: list[str] = []
        pos = 0
        while True:
            start = html.find(marker, pos)
            if start < 0:
                break
            value_start = start + len(marker)
            try:
                value, end = decoder.raw_decode(html, value_start)
            except json.JSONDecodeError:
                pos = value_start
                continue
            if isinstance(value, str):
                chunks.append(value)
            pos = end
        return "".join(chunks)

    def _series(self, show_code: str) -> list[Episode]:
        show = self._request(
            "GET",
            f"{WEB_API_URL}/show/{show_code}",
            headers={"Accept": "application/json"},
            timeout=REQUEST_TIMEOUT,
        )
        if not isinstance(show, dict):
            raise ValueError("TEN show response was not an object")
        show_title = show.get("title")
        if not isinstance(show_title, str) or not show_title:
            raise ValueError("TEN show response did not include a title")
        series_cover_url = self._v3_image_url(
            show.get("image"),
            preferred=("Vertical", "Poster", "HeroLarge", "HeroSmall"),
        )

        episodes_endpoint = self._episodes_endpoint(show)
        seasons = self._request(
            "GET",
            episodes_endpoint,
            headers={"Accept": "application/json"},
            timeout=REQUEST_TIMEOUT,
        )
        if not isinstance(seasons, list):
            raise ValueError("TEN seasons response was not a list")

        episodes: dict[str, Episode] = {}
        unnumbered_video_ids: set[str] = set()
        for season in seasons:
            if not isinstance(season, dict):
                continue
            season_endpoint = season.get("apiEndpoint")
            if not isinstance(season_endpoint, str) or not season_endpoint:
                continue
            season_title = season.get("title")
            season_match = SEASON_TITLE_RE.match(season_title.strip()) if isinstance(season_title, str) else None
            season_number = season_match["number"] if season_match else None
            self._collect_season_episodes(
                season_endpoint,
                show_title,
                season_number,
                series_cover_url=series_cover_url,
                episodes=episodes,
                unnumbered_video_ids=unnumbered_video_ids,
            )

        if not episodes:
            raise ValueError("TEN show did not include episodes")
        return list(episodes.values())

    @staticmethod
    def _episodes_endpoint(show: dict[str, Any]) -> str:
        sub_navs = show.get("subNavs")
        if not isinstance(sub_navs, list):
            raise ValueError("TEN show did not include an episodes endpoint")
        for nav in sub_navs:
            if not isinstance(nav, dict):
                continue
            nav_type = str(nav.get("type", "")).lower()
            nav_title = str(nav.get("title", "")).lower()
            endpoint = nav.get("apiEndpoint")
            if (nav_type == "episodes" or nav_title == "episodes") and isinstance(endpoint, str) and endpoint:
                return endpoint
        raise ValueError("TEN show did not include an episodes endpoint")

    def _collect_season_episodes(
        self,
        season_endpoint: str,
        show_title: str,
        season_number: str | None,
        *,
        series_cover_url: str | None,
        episodes: dict[str, Episode],
        unnumbered_video_ids: set[str],
    ) -> None:
        seen_pages: set[tuple[str, ...]] = set()
        page = 1
        while True:
            catalogue = self._request(
                "GET",
                season_endpoint,
                params={"page": page, "pageSize": SEASON_PAGE_SIZE},
                headers={"Accept": "application/json"},
                timeout=REQUEST_TIMEOUT,
            )
            if not isinstance(catalogue, dict):
                raise ValueError("TEN season catalogue was not an object")
            items = catalogue.get("items")
            if not isinstance(items, list):
                raise ValueError("TEN season catalogue did not include items")

            page_signature: list[str] = []
            for item in items:
                if not isinstance(item, dict) or item.get("contentType") != "video":
                    continue
                raw_video_id = item.get("urlCode")
                if not isinstance(raw_video_id, str) or not raw_video_id:
                    continue
                page_signature.append(raw_video_id)
                try:
                    video_id = _PAYLOAD.path_segment(raw_video_id, "video ID")
                except ValueError:
                    continue
                if video_id in episodes:
                    continue
                episode = self._episode_from_v3_item(
                    item,
                    video_id,
                    show_title,
                    season_number,
                    series_cover_url=series_cover_url,
                    unnumbered_video_ids=unnumbered_video_ids,
                )
                if episode is not None:
                    episodes[video_id] = episode

            signature_key = tuple(page_signature)
            saw_new_signature = bool(signature_key) and signature_key not in seen_pages
            if signature_key:
                seen_pages.add(signature_key)
            next_page = self._next_page(
                catalogue.get("pagination"),
                page,
                max_pages=MAX_SEASON_PAGES,
                saw_new_signature=saw_new_signature,
            )
            if next_page is None:
                break
            page = next_page

    def _episode_from_v3_item(
        self,
        item: dict[str, Any],
        video_id: str,
        show_title: str,
        season_number: str | None,
        *,
        series_cover_url: str | None = None,
        unnumbered_video_ids: set[str] | None = None,
    ) -> Episode | None:
        raw_title = item.get("title")
        cleaned_title = (
            raw_title.removeprefix(f"{show_title} - ").strip() if isinstance(raw_title, str) else ""
        ) or None
        cover_url = self._v3_image_url(
            item.get("image"),
            preferred=("Landscape", "HeroLarge", "HeroSmall"),
        )
        ep_match = EPISODE_TITLE_RE.search(raw_title) if isinstance(raw_title, str) else None
        if season_number is not None and ep_match is not None:
            return Episode(
                id_=video_id,
                service=self.__class__,
                title=show_title,
                season=self._number(season_number, "season number"),
                number=self._number(ep_match["number"], "episode number"),
                name=cleaned_title,
                language=ORIGINAL_LANGUAGE,
                data=with_artwork(
                    {
                        "id": video_id,
                        "playbackApiEndpoint": f"{self.config['endpoints']['videos']}/playback/{video_id}",
                    },
                    cover_url=cover_url,
                    series_cover_url=series_cover_url,
                ),
            )

        if unnumbered_video_ids is not None and video_id in unnumbered_video_ids:
            return None
        video = self._video(video_id)
        raw_episode = video.get("episode")
        if raw_episode is None or raw_episode == "":
            if unnumbered_video_ids is not None:
                unnumbered_video_ids.add(video_id)
            return None
        raw_season = video.get("season")
        if raw_season is None or raw_season == "":
            raw_season = season_number
        vod_title = video.get("vodTitle")
        fallback_name = (
            vod_title.removeprefix(f"{show_title} - ").strip() if isinstance(vod_title, str) else ""
        ) or None
        playback_endpoint = video.get("playbackApiEndpoint")
        if not isinstance(playback_endpoint, str) or not playback_endpoint:
            playback_endpoint = f"{self.config['endpoints']['videos']}/playback/{video_id}"
        return Episode(
            id_=video.get("id") or video_id,
            service=self.__class__,
            title=show_title,
            season=self._number(raw_season, "season number"),
            number=self._number(raw_episode, "episode number"),
            name=cleaned_title or fallback_name,
            language=ORIGINAL_LANGUAGE,
            data=with_artwork(
                {**video, "id": video.get("id") or video_id, "playbackApiEndpoint": playback_endpoint},
                cover_url=cover_url or optional_https_url(video.get("imageUrl")),
                series_cover_url=optional_https_url(video.get("posterImageUrl")) or series_cover_url,
            ),
        )

    def _movie(self, movie_code: str) -> Movie:
        movie_page = self._request(
            "GET",
            f"{WEB_API_URL}/movie/{movie_code}",
            headers={"Accept": "application/json"},
            timeout=REQUEST_TIMEOUT,
        )
        if not isinstance(movie_page, dict):
            raise ValueError("TEN movie response was not an object")
        video_id = self._marquee_video_id(movie_page)
        if not video_id:
            raise ValueError("TEN movie did not include a video")
        page_title = movie_page.get("title")
        fallback_title = page_title if isinstance(page_title, str) and page_title else None
        fallback_cover = self._v3_image_url(
            movie_page.get("image"),
            preferred=("Vertical", "Poster", "HeroLarge", "HeroSmall"),
        )
        return self._movie_from_video(
            self._video(video_id),
            fallback_id=video_id,
            fallback_title=fallback_title,
            fallback_cover_url=fallback_cover,
        )

    @staticmethod
    def _marquee_video_id(movie: dict[str, Any]) -> str | None:
        buttons = movie.get("marqueeButtons")
        if not isinstance(buttons, list):
            return None
        preferred = [button for button in buttons if isinstance(button, dict) and button.get("type") == "VideoPost"]
        others = [button for button in buttons if isinstance(button, dict) and button.get("type") != "VideoPost"]
        for button in (*preferred, *others):
            link = button.get("link")
            href = link.get("href") if isinstance(link, dict) else None
            if isinstance(href, str) and (match := VIDEO_LINK_RE.search(href)):
                return match.group("id")
        return None

    def _movie_from_video(
        self,
        video: dict[str, Any],
        *,
        fallback_id: str,
        fallback_title: str | None = None,
        fallback_cover_url: str | None = None,
    ) -> Movie:
        movie_id = video.get("id") or fallback_id
        raw_title = fallback_title or video.get("title")
        if not isinstance(raw_title, str) or not raw_title:
            raise ValueError("TEN movie response did not include a title")
        cover_url = (
            optional_https_url(video.get("posterImageUrl"))
            or fallback_cover_url
            or optional_https_url(video.get("imageUrl"))
        )
        playback_endpoint = video.get("playbackApiEndpoint")
        if not isinstance(playback_endpoint, str) or not playback_endpoint:
            playback_endpoint = f"{self.config['endpoints']['videos']}/playback/{fallback_id}"
        return Movie(
            id_=movie_id,
            service=self.__class__,
            name=raw_title,
            year=self._movie_year(video.get("season")),
            language=ORIGINAL_LANGUAGE,
            data=with_artwork(
                {**video, "id": movie_id, "playbackApiEndpoint": playback_endpoint},
                cover_url=cover_url,
            ),
        )

    @staticmethod
    def _movie_year(value: object) -> int | None:
        normalized = value.strip() if isinstance(value, str) else value
        return optional_int(normalized, minimum=1888, allow_str=True)

    def _video(self, video_id: str) -> dict[str, Any]:
        video_id = _PAYLOAD.path_segment(video_id, "video ID")
        response = self._request(
            "GET",
            f"{self.config['endpoints']['videos']}/{video_id}",
            timeout=REQUEST_TIMEOUT,
        )
        if not isinstance(response, dict):
            raise ValueError("TEN video response was not an object")
        return response

    def _episode(self, video_id: str) -> Episode:
        response = self._request(
            "GET",
            f"{self.config['endpoints']['videos']}/{video_id}",
            timeout=REQUEST_TIMEOUT,
        )
        if not isinstance(response, dict):
            raise ValueError("TEN episode response was not an object")
        return self._episode_from_data(response)

    def _episode_from_data(self, episode: dict[str, Any], *, fallback_series_cover_url: str | None = None) -> Episode:
        vod_title = episode.get("vodTitle")
        name = (vod_title.removeprefix(f"{episode.get('tvShow')} - ") if isinstance(vod_title, str) else "") or None
        return Episode(
            id_=episode.get("id"),
            service=self.__class__,
            title=episode.get("tvShow"),
            season=self._number(episode.get("season"), "season number"),
            number=self._number(episode.get("episode"), "episode number"),
            name=name,
            language=ORIGINAL_LANGUAGE,
            data=with_artwork(
                episode,
                cover_url=episode.get("imageUrl"),
                series_cover_url=optional_https_url(episode.get("posterImageUrl")) or fallback_series_cover_url,
            ),
        )

    @staticmethod
    def _number(value: object, name: str) -> int:
        # Bad catalogue data must fail loudly here, not silently become S00/E00.
        return _PAYLOAD.integer(value, name, minimum=0, allow_str=True)

    @staticmethod
    def _provider_url(url: str, name: str) -> str:
        return _PAYLOAD.https_url(
            url,
            name,
            hosts=("10.com.au",),
            message=f"TEN {name} URL must use HTTPS on 10.com.au",
        )

    def _request(
        self,
        method: str,
        url: str,
        *,
        include_credentials: bool = True,
        **kwargs: Any,
    ) -> Any:
        method = method.upper()
        if include_credentials and method == "GET":
            response = self._authenticated_get(url, **kwargs)
        else:
            response = self.session.request(
                method,
                url,
                headers=kwargs.pop("headers", {}),
                **kwargs,
            )
        if response.status_code not in (200, 201):
            raise HTTPError(
                f"TEN request failed with HTTP {response.status_code}",
                response=response,
            )
        return response.json()

    def _authenticated_get(self, url: str, **kwargs: Any) -> Any:
        url = self._provider_url(url, "provider request")
        base_headers = dict(kwargs.pop("headers", {}))

        def send() -> Any:
            headers = dict(base_headers)
            if self.access_token:
                headers["Authorization"] = f"Bearer {self.access_token}"
            return self.session.request("GET", url, headers=headers, **kwargs)

        return execute_with_auth_retry(
            self._auth_lifecycle,
            send,
            is_rejected=lambda response: response.status_code == 401,
            is_success=lambda response: 200 <= response.status_code < 300,
            recover=lambda _response: (self._ensure_fresh_access_token(force=True), "pairing")[1],
            observe_retry_rejection=True,
        )
