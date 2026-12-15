from __future__ import annotations

import re
import threading
import time
import uuid
from collections.abc import Generator
from http.cookiejar import CookieJar
from typing import Optional, Union
from urllib.parse import urljoin

import click
import requests
from langcodes import Language

from downstream.downloader.core.authentication import AuthenticationFailure
from downstream.downloader.core.cdm.detect import is_playready_cdm, is_widevine_cdm
from downstream.downloader.core.constants import AnyTrack
from downstream.downloader.core.manifests import DASH, HLS
from downstream.downloader.core.search_result import SearchResult
from downstream.downloader.core.service import Service
from downstream.downloader.core.titles import Episode, Movie, Movies, Series, Title_T, Titles_T
from downstream.downloader.core.tracks import Chapter, Chapters, Tracks
from downstream.downloader.core.utilities import is_close_match

from downstream.services._common import retry_log_filter  # noqa: F401
from downstream.services._common.payloads import (
    jwt_expiry,
    optional_https_url,
    optional_int,
    parse_secure_url,
    make_search_result,
    service_default,
    with_artwork,
)
from downstream.services._common.provider_http import (
    ProviderRequestError,
    ProviderTransportError,
    clone_session,
    load_manifest_tracks,
)
from downstream.services._common.paired_auth import (
    AuthLifecycle,
    FallbackOutcome,
    FallbackReason,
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

from .catalogue import (
    MenuResult,
    extract_configs_from_menu,
    extract_show_id,
    fetch_from_configs,
    fetch_menu,
    fetch_seasons,
    is_clip,
)
from .client import (
    LoginStatusForbiddenError,
    ParamountClient,
    build_single_shot_session,
    cookie_jar_from_state,
    filter_paramount_cookies,
    has_auth_cookie,
    loggable_url,
    redact_at_token,
)
from .pairing import DevicePairing, PairedSession


DEFAULT_IMAGE_BASE = "https://wwwimage-intl.pplusstatic.com/base/"
SHOW_POSTER_KEYS = (
    "filepath_show_poster",
    "filepath_show_browse_poster",
    "filepath_show_poster_orange",
    "filepath_show_poster_sky",
    "filepath_show_hero_portrait",
    "filepath_show_thumbnail_orange",
    "filepath_show_hero_regular",
    "filepath_show_hero_landscape",
)
MOVIE_POSTER_KEYS = (
    "filepath_movie_poster",
    "filepath_movie_poster_orange",
    "filepath_movie_poster_sky",
    "filepath_movie_thumbnail",
    "filepath_movie_hero_regular",
    "filepath_movie_hero",
)
ERROR_DETAIL_LIMIT = 120
IRDETO_SESSION_TTL_SECONDS = 5400
IRDETO_EXPIRY_MARGIN_SECONDS = 60


def _error_detail(value: object) -> str:
    """Return provider text as one short line; replies can carry whole pages or echo the signed request URL."""
    text = " ".join(redact_at_token(value).split())
    return text if len(text) <= ERROR_DETAIL_LIMIT else f"{text[:ERROR_DETAIL_LIMIT]}..."


class PMTP(Service):
    """
    Service code for Paramount+ streaming service (https://paramountplus.com).

    Authorization: Android TV pairing or exported Paramount+ cookies

    Use a web page URL for a movie, TV show, or single episode.
    """

    _sessions = SessionStore.from_config("PMTP")
    _auth_lifecycle = AuthLifecycle.descriptor()

    ALIASES = ("pmtp", "paramountplus", "paramount+")
    AUTH_METHODS = ("pairing", "cookies")
    ANONYMOUS_SEARCH = False

    TITLE_RE = r"https?://(?:[a-z0-9-]+\.)*paramountplus\.com(?:/[a-z]{2})?/(?P<type>movies|shows)/(?:video/)?(?P<p1>[a-zA-Z0-9_-]+)(?:/(?P<p2>[a-zA-Z0-9_-]+))?"

    @staticmethod
    @click.command(name="PMTP", short_help="https://paramountplus.com")
    @click.argument("title", type=str, required=True)
    @click.option("-c", "--clips", is_flag=True, default=False, help="Download clips instead of full episodes")
    @click.pass_context
    def cli(ctx, **kwargs):
        return PMTP(ctx, **kwargs)

    def __init__(self, ctx, title: str, clips: bool = False):
        self.title = title
        self.clips = clips

        # super().__init__ wires up self.config, self.log, self.session (rnet TLS),
        # self.cache, self.title_cache, self.request_input, self.current_region,
        # and builds self.track_request from the global `dl` flags.
        super().__init__(ctx)

        self.cdm = ctx.obj.cdm

        self.is_playready = is_playready_cdm(self.cdm)
        self.is_widevine = is_widevine_cdm(self.cdm)

        if self.is_playready:
            self.log.info(" + PlayReady CDM detected")
        elif self.is_widevine:
            self.log.info(" + Widevine CDM detected")

        if self.config is None:
            raise EnvironmentError("config.yaml is missing for this service.")

        self.app_secret = self.config.get("app_secret_int")
        if not isinstance(self.app_secret, str):
            self._fail(" - app_secret_int must be a string in the configuration file")

        self.client = build_single_shot_session(self.session, user_agent=self.config.get("user_agent_int"))
        self.session.headers.update({"User-Agent": self.client.headers["User-Agent"]})
        self._api = ParamountClient(self.session, self.client, app_secret=self.app_secret, log=self.log)

        # Australia is served by the INTL platform.
        self.region_config = self.config["regions"]["INTL"]
        self.endpoints = self.region_config["endpoints"]

        # P0: irdeto session cache (content_id -> (ls_session, expires_at))
        self._session_cache: dict[str, tuple[str, float]] = {}
        self._session_cache_lock = threading.Lock()

    def close(self) -> None:
        client, self.client = getattr(self, "client", None), None
        if client is not None and hasattr(client, "close"):
            client.close()

    def _fail(self, message: str):
        self.log.error(message)
        raise EnvironmentError(message)

    def _json_object(self, response: requests.Response, operation: str) -> dict:
        try:
            data = response.json()
        except ValueError:
            data = None
        if not isinstance(data, dict):
            self._fail(f" - Paramount+ {operation} returned an unexpected response")
        return data

    def _send(self, method: str, url: str, *, single_shot: bool = False, **kwargs: object) -> requests.Response:
        return self._api.send(method, url, single_shot=single_shot, **kwargs)

    def _get_params(self, extra: dict | None = None) -> dict:
        return self._api.params(extra)

    def _locale(self) -> str:
        # Only the language: the INTL platform stays fixed because playback is Australia-only (#417).
        return (service_default(self, "default_language") or "en-us").lower()

    def search(self) -> Generator[SearchResult, None, None]:
        response = self._authenticated_get(
            url=self.endpoints["search"],
            authenticated_operation=True,
            params=self._get_params(
                {
                    "term": self.title,
                    "showCanVids": "false",
                    "showBadges": "true",
                    "termCount": "10",
                    "locale": self._locale(),
                }
            ),
        )
        if response.status_code != 200:
            self._fail(f" - Paramount+ search failed with HTTP {response.status_code}")
        try:
            results = response.json()
        except ValueError:
            results = None
        terms = results.get("terms") if isinstance(results, dict) else None
        if not isinstance(terms, list):
            self._fail(" - Paramount+ search returned an unexpected response")

        for result in terms:
            if not isinstance(result, dict):
                continue
            term_type = result.get("term_type")
            raw_movie_id = result.get("movie_content_id")
            if (
                term_type == "movie"
                and not isinstance(raw_movie_id, bool)
                and isinstance(raw_movie_id, (str, int))
                and str(raw_movie_id).strip()
            ):
                content_slug = f"/movies/video/{raw_movie_id}/"
                image_url = self._asset_url(result.get("movieAssets"), MOVIE_POSTER_KEYS)
            elif term_type == "show" and isinstance(result.get("path"), str) and result["path"]:
                content_slug = result["path"]
                image_url = self._asset_url(result.get("showAssets"), SHOW_POSTER_KEYS)
            else:
                # Sports, collections, other term types, and terms without an ID or path have no URL.
                continue
            title = result.get("title")
            if not isinstance(title, str) or not title:
                continue
            content_url = urljoin(self.region_config["base_url"], content_slug)
            if not re.match(self.TITLE_RE, content_url):
                # A show path can name a collection, which get_titles cannot open.
                continue
            raw_features = result.get("premiumFeatures")
            available_features = (
                [feature for feature in raw_features if isinstance(feature, str) and feature]
                if isinstance(raw_features, list)
                else []
            )
            # search api usually returns correct premium features but result for some content doesn't have correct info, check tracks of content manually.
            yield make_search_result(
                SearchResult,
                id_=content_url,
                title=title,
                description=f"Available features: {', '.join(available_features)}"
                if available_features
                else "No premium features",
                label="SERIES" if term_type == "show" else term_type.upper(),
                url=content_url,
                image=image_url,
            )

    def _asset_url(self, assets: object, preferred_keys: tuple[str, ...]) -> str | None:
        if not isinstance(assets, dict):
            return None
        endpoints = getattr(self, "endpoints", None)
        configured = endpoints.get("image") if isinstance(endpoints, dict) else None
        base = optional_https_url(configured) or DEFAULT_IMAGE_BASE
        for key in preferred_keys:
            raw = assets.get(key)
            if not isinstance(raw, str) or not raw:
                continue
            if raw.startswith("https://"):
                if (url := optional_https_url(raw)) is not None:
                    return url
                continue
            if raw.startswith(("/", "http://")) or "://" in raw:
                continue
            if ".." in raw.split("/"):
                continue
            if (url := optional_https_url(f"{base.rstrip('/')}/{raw}")) is not None:
                return url
        return None

    @staticmethod
    def _thumbnail_url(item: object) -> str | None:
        if not isinstance(item, dict):
            return None
        if (url := optional_https_url(item.get("thumbnail"))) is not None:
            return url
        thumbnails = item.get("thumbnailSet")
        if not isinstance(thumbnails, list):
            return None
        best_url: str | None = None
        best_width = -1
        for entry in thumbnails:
            if not isinstance(entry, dict) or entry.get("assetType") == "ThumbSheet":
                continue
            url = optional_https_url(entry.get("url"))
            if url is None:
                continue
            width = optional_int(entry.get("width"), minimum=0) or 0
            if width > best_width:
                best_width = width
                best_url = url
        return best_url

    def authenticate(
        self,
        cookies: CookieJar | None = None,
        credential: object | None = None,
    ) -> None:
        del credential
        self._auth_lifecycle.ready()
        self._fallback_cookies = filter_paramount_cookies(cookies)
        self._fallback_attempted = False
        self._using_paired_session = False
        if not self._sessions.is_configured:
            if self._install_retained_cookie_fallback():
                self._auth_lifecycle.session_present("cookies")
                self._auth_lifecycle.authenticated("cookies")
                return
            if has_auth_cookie(self._fallback_cookies):
                # Paramount+ refused the cookies: say so, instead of reporting that pairing is not configured.
                self._auth_lifecycle.session_rejected("cookies")
                raise ValueError(
                    "Paramount+ rejected the login cookies; export them again, "
                    "or configure services.PMTP.session_file to pair a device"
                )

        def inspect_saved(state: dict[str, object]) -> SavedSession[CookieJar | None]:
            saved_cookies = cookie_jar_from_state(state.get("cookies"))
            if not has_auth_cookie(saved_cookies):
                return SavedSession(SavedSessionStatus.INVALID)
            return SavedSession(SavedSessionStatus.USABLE, session=saved_cookies)

        def verify_paired(jar: CookieJar | None) -> bool:
            return jar is not None and self._install_cookie_fallback(jar)

        def install_saved(jar: CookieJar | None) -> bool:
            if not verify_paired(jar):
                return False
            self._using_paired_session = True
            return True

        def commit_paired(_jar: CookieJar | None) -> None:
            self._using_paired_session = True

        def try_fallback(reason: FallbackReason) -> FallbackOutcome | None:
            if reason is FallbackReason.NO_SAVED_SESSION:
                return None
            if not self._install_retained_cookie_fallback():
                return None
            failure = (
                AuthenticationFailure.AUTHENTICATION_REJECTED
                if reason in {FallbackReason.SESSION_REJECTED, FallbackReason.NEW_PAIRING_REJECTED}
                else AuthenticationFailure.APPLICATION
            )
            return FallbackOutcome("cookies", failure)

        def try_no_user_fallback() -> FallbackOutcome | None:
            return try_fallback(FallbackReason.NO_USER)

        def pair(_prior: dict[str, object] | None) -> PairedResult[CookieJar | None]:
            paired = self._pair_interactively()
            # Raises for malformed cookies before anything is saved: a saved bad file would fail every later run.
            paired_jar = cookie_jar_from_state(paired.cookies)
            return PairedResult(session=paired_jar, state={"cookies": paired.cookies})

        def on_post_pair_check_error(paired: PairedResult[CookieJar | None], error: Exception) -> None:
            if isinstance(error, LoginStatusForbiddenError):
                # A region or proxy block says nothing about the approval; never write over the saved session.
                return
            if isinstance(error, (ValueError, ProviderRequestError)) and paired.session is not None and paired.state:
                # The check itself failed (outage, bad reply), not the approval:
                # keep the approval so the next run re-checks it instead of re-pairing.
                self._sessions.write(paired.state)

        PairedSessionCoordinator(
            self._sessions,
            self._auth_lifecycle,
            PairedSessionAdapter(
                inspect_saved=inspect_saved,
                install=install_saved,
                verify_paired=verify_paired,
                commit_paired=commit_paired,
                pair=pair,
                try_fallback=try_fallback,
                try_no_user_fallback=try_no_user_fallback,
                on_post_pair_check_error=on_post_pair_check_error,
                rejected_pairing_error="Paramount+ paired authentication session was not accepted",
            ),
            input_bridge=lambda: getattr(self, "_input_bridge", None),
        ).authenticate(emit_ready=False)

    def _pair_interactively(self) -> PairedSession:
        pairing_session: requests.Session | None = None

        def start() -> PairingPrompt[PairedSession]:
            nonlocal pairing_session
            pairing_session = clone_session(self.session, headers={"User-Agent": self.config["user_agent_tv"]})
            pairing = self._device_pairing(pairing_session)
            pairing.start()
            return PairingPrompt(
                message=f"Open {pairing.approval_url}, sign in, and enter Paramount+ code {pairing.code}",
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
            close=lambda: pairing_session.close() if pairing_session is not None else None,
        )

    def _device_pairing(self, pairing_session: requests.Session) -> DevicePairing:
        pairing_config = self.config.get("pairing")
        if not isinstance(pairing_config, dict):
            raise ValueError("Paramount+ pairing configuration is missing")
        base_url = self.region_config.get("base_url")
        approval_url = pairing_config.get("approval_url")
        device_name = pairing_config.get("device_name")
        if not all(isinstance(value, str) and value for value in (base_url, approval_url, device_name)):
            raise ValueError("Paramount+ pairing configuration is invalid")
        return DevicePairing(
            pairing_session,
            base_url=base_url,
            approval_url=approval_url,
            device_name=device_name,
            at_token=self._api.at_token,
            device_id=str(uuid.uuid4()),
        )

    def _install_cookie_fallback(self, cookies: CookieJar) -> bool:
        return self._api.install_cookies(cookies, status_url=self.endpoints.get("login_status"))

    def _install_retained_cookie_fallback(self) -> bool:
        if getattr(self, "_fallback_attempted", False):
            return False
        fallback = getattr(self, "_fallback_cookies", None)
        accepted = fallback is not None and self._install_cookie_fallback(fallback)
        self._fallback_attempted = True
        if not accepted:
            return False
        self._using_paired_session = False
        return True

    def _authenticated_get(
        self,
        url: str,
        *,
        authenticated_operation: bool = False,
        **kwargs: object,
    ) -> requests.Response:
        def recover(_response: requests.Response) -> str | None:
            if not self._install_retained_cookie_fallback():
                return None
            self._auth_lifecycle.fallback("pairing", "cookies")
            return "cookies"

        return execute_with_auth_retry(
            self._auth_lifecycle,
            lambda: self._send("get", url, **kwargs),
            is_rejected=lambda response: (
                getattr(self, "_using_paired_session", False) and self._authentication_rejected(response)
            ),
            is_success=lambda response: authenticated_operation and self._authenticated_operation_succeeded(response),
            recover=recover,  # type: ignore[arg-type]
        )

    @staticmethod
    def _authenticated_operation_succeeded(response: requests.Response) -> bool:
        if not 200 <= response.status_code < 300:
            return False
        try:
            payload = response.json()
        except (TypeError, ValueError):
            return True
        return not (isinstance(payload, dict) and payload.get("success") is False)

    @staticmethod
    def _authentication_rejected(response: requests.Response) -> bool:
        # Paramount also uses 403 for entitlement and region failures.
        return response.status_code == 401

    def _fetch_menu(self, show_id: str) -> MenuResult:
        return fetch_menu(
            self._authenticated_get,
            self._get_params,
            self.endpoints["menu"].format(show_id=show_id),
            log=self.log,
        )

    def get_titles(self) -> Titles_T:
        """Get title(s) from URL."""
        match = re.match(self.TITLE_RE, self.title.strip())
        if not match:
            raise ValueError(
                "Expected a paramountplus.com /movies/... URL, a /shows/<slug> URL, or a /shows/video/<id> URL"
            )

        p1 = match.group("p1")
        if match.group("type") == "movies":
            return self._get_movie(p1)
        if "/video/" in self.title:
            return self._single_video(p1)
        return self._get_series(p1)

    def _single_video(self, content_id: str) -> Series:
        video_cid_url = self.endpoints["single_video"].format(content_id=content_id)

        response = self._authenticated_get(
            video_cid_url,
            authenticated_operation=True,
            params=self._get_params({"locale": self._locale()}),
            headers={"Cache-Control": "no-cache", "Accept-Encoding": "gzip"},
        )

        if response.status_code == 404:
            self._fail(f" - Show not found with ID: {content_id}")

        ParamountClient.check_status(response, "video request")
        data = self._json_object(response, "video request")

        if not data.get("success"):
            self._fail(f" - Error getting show: {_error_detail(data.get('errors') or 'Unknown error')}")

        episodes = data.get("itemList", [])
        if episodes is None:
            episodes = []
        if not isinstance(episodes, list):
            self._fail(" - Paramount+ video request returned an unexpected response")
        return Series([title for title in (self._build_episode(ep) for ep in episodes) if title is not None])

    def _build_episode(self, ep: dict, *, series_cover_url: str | None = None) -> Optional[Episode]:
        """Build an Episode from a metadata item, or None when required fields are missing."""
        if not isinstance(ep, dict):
            return None
        content_id = ep.get("contentId") or ep.get("content_id")
        if is_clip(ep):
            number = ep.get("positionNum")
        else:
            episode_num = ep.get("episodeNum")
            number = episode_num if episode_num is not None else ep.get("positionNum")
        season_num = ep.get("seasonNum")
        season_number = ep.get("season_number")
        if (
            not content_id
            or isinstance(content_id, bool)
            or number is None
            or isinstance(number, bool)
            or isinstance(season_num, bool)
            or isinstance(season_number, bool)
        ):
            return None
        resolved_series_cover = series_cover_url or self._asset_url(ep.get("showAssets"), SHOW_POSTER_KEYS)
        try:
            return Episode(
                id_=content_id,
                service=self.__class__,
                title=ep.get("seriesTitle") or ep.get("series_title"),
                season=season_num or season_number or 0,
                number=number,
                name=ep.get("label"),
                description=ep.get("shortDescription", "") if ep.get("shortDescription") else "",
                # No year: the episode's own air year would split one season across two year folders.
                language="en",
                data=with_artwork(
                    ep,
                    cover_url=self._thumbnail_url(ep),
                    series_cover_url=resolved_series_cover,
                ),
            )
        except (TypeError, ValueError) as error:
            # Skipped, never silently: a whole season can carry a label the core rejects.
            self.log.warning(f" - Skipped item {content_id}: {type(error).__name__} building its episode")
            return None

    def _get_movie(self, content_id: str) -> Movies:
        url = self.endpoints["movie"].format(title_id=content_id)

        params = self._get_params(
            {
                "locale": self._locale(),
                "includeTrailerInfo": False,
                "packageCode": "CBS_ALL_ACCESS_AD_FREE_PACKAGE",
                "platformType": "androidphone",
                "start": 0,
                "rows": 12,
                "includeContentInfo": True,
            }
        )

        response = self._authenticated_get(url, authenticated_operation=True, params=params)

        if response.status_code == 404:
            self._fail(f" - Movie not found with ID: {content_id}")

        ParamountClient.check_status(response, "movie request")
        metadata = self._json_object(response, "movie request")

        if not metadata.get("success"):
            self._fail(f" - Error getting show: {_error_detail(metadata.get('errors') or 'Unknown error')}")

        movie = metadata.get("movie")
        data = movie.get("movieContent") if isinstance(movie, dict) else None
        movie_id = data.get("contentId") if isinstance(data, dict) else None
        if (
            not isinstance(movie, dict)
            or not isinstance(data, dict)
            or isinstance(movie_id, bool)
            or not isinstance(movie_id, (str, int))
            or not str(movie_id).strip()
        ):
            self._fail(" - Paramount+ movie request returned an unexpected response")
        raw_air_date = data.get("_airDateISO")
        air_year = raw_air_date[:4] if isinstance(raw_air_date, str) else ""
        year = int(air_year) if len(air_year) == 4 and air_year.isdigit() else None
        cover_url = self._asset_url(movie.get("movieAssets"), MOVIE_POSTER_KEYS) or self._thumbnail_url(data)

        return Movies(
            [
                Movie(
                    id_=movie_id,
                    service=self.__class__,
                    name=movie.get("title") or data.get("title"),
                    description=data.get("shortDescription", "") if data.get("shortDescription") else "",
                    year=year,
                    language="en",
                    data=with_artwork(data, cover_url=cover_url),
                )
            ]
        )

    def _get_series(self, content_id: str) -> Series:
        """Get series episodes or clips."""
        url = self.endpoints["shows"].format(title=content_id)

        response = self._authenticated_get(
            url,
            authenticated_operation=True,
            params=self._get_params({"locale": self._locale()}),
        )

        if response.status_code == 404:
            self._fail(f" - Show not found with ID: {content_id}")

        ParamountClient.check_status(response, "show request")
        data = self._json_object(response, "show request")

        if not data.get("success"):
            self._fail(f" - Error getting show: {_error_detail(data.get('message', 'Unknown error'))}")

        show_id = extract_show_id(data)
        if not show_id:
            self._fail(" - Could not find show_id")

        self.log.info(f" + Found show_id: {show_id}")

        device_type = self.config.get("device_type", "androidphone")
        base_url = self.region_config["base_url"]
        seasons = fetch_seasons(
            data,
            show_id,
            authenticated_get=self._authenticated_get,
            make_params=self._get_params,
            base_url=base_url,
            device_type=device_type,
            log=self.log,
        )
        self.log.info(f" + Seasons to fetch: {seasons[:10]}{'...' if len(seasons) > 10 else ''}")

        clips_mode = getattr(self, "clips", False)
        if clips_mode:
            self.log.info(" + Clip mode enabled - searching for clips")

        menu = self._fetch_menu(show_id)
        menu_configs = extract_configs_from_menu(menu.data, clips_mode=clips_mode, log=self.log) if menu.data else []
        if not menu_configs:
            menu_configs = extract_configs_from_menu(data, clips_mode=clips_mode, log=self.log)

        if not menu_configs and menu.failure:
            # An outage must not read as a show with no titles.
            self._fail(f" - Could not load the Paramount+ menu for this show ({menu.failure}); try again later")

        episodes: list[dict] = []
        if menu_configs:
            self.log.debug(f" + Found menu configs: {menu_configs}")
            episodes = fetch_from_configs(
                self._authenticated_get,
                self._get_params,
                base_url=base_url,
                device_type=device_type,
                show_id=show_id,
                configs=menu_configs,
                seasons=seasons,
                rows=self.config.get("streaming", {}).get("rows", 30),
                clips_mode=clips_mode,
                log=self.log,
            )

        if not episodes:
            return Series([])

        # fetch_from_configs already dedupes by item ID, and Series sorts itself.
        series_cover_url = self._asset_url(data.get("showAssets"), SHOW_POSTER_KEYS)
        return Series(
            [
                title
                for title in (self._build_episode(ep, series_cover_url=series_cover_url) for ep in episodes)
                if title is not None
            ]
        )

    def get_tracks(self, title: Title_T) -> Tracks:
        """Get tracks for the title."""
        self.log.info(f" + Getting tracks for: {title.name}")

        raw_url = title.data.get("streamingUrl")
        if not isinstance(raw_url, str) or not raw_url.strip():
            self._fail(" - Title metadata has no usable streamingUrl; cannot fetch tracks.")

        if parse_secure_url(raw_url) is None:
            # Validate before probing or fetching: parse_secure_url rejects non-HTTPS, userinfo,
            # whitespace, backslashes, control characters, empty hosts, and malformed ports
            # without raising, so no raw URL or credentials chain into tracebacks.
            self._fail(" - Manifest URL is malformed; cannot fetch tracks.")

        raw_url = self._replace_asset_type(raw_url)

        # The manifest fetch below still uses the full signed URL; the log shows only scheme/host/path.
        self.log.info(f" Manifest URL: {loggable_url(raw_url)}")

        manifest_error = None
        try:
            if raw_url.endswith(".mpd") or "mpd" in raw_url.lower():
                tracks = load_manifest_tracks(
                    DASH, raw_url, session=self.session, service="Paramount+", language=title.language, kind="DASH"
                )
            elif raw_url.endswith(".m3u8") or "m3u8" in raw_url.lower():
                tracks = load_manifest_tracks(
                    HLS, raw_url, session=self.session, service="Paramount+", language=title.language, kind="HLS"
                )
            else:
                self._fail(" - Unsupported manifest type (not DASH or HLS).")
        except ProviderTransportError as exc:
            if "(InvalidURL)" in str(exc):
                manifest_error = " - Manifest URL is malformed; cannot fetch tracks."
            else:
                manifest_error = f" - Manifest request failed ({exc}); cannot fetch tracks."
        except ProviderRequestError as exc:
            manifest_error = f" - Manifest request failed ({exc}); cannot fetch tracks."
        except ValueError as exc:
            manifest_error = f" - Manifest is invalid ({exc}); cannot fetch tracks."
        if manifest_error:
            # Fail outside the except handler so nothing chains via __context__.
            self._fail(manifest_error)

        if not tracks.videos and not tracks.audio:
            self._fail(" - No tracks could be obtained for this title.")

        self._align_title_language(title, tracks)
        return tracks

    @staticmethod
    def _align_title_language(title: Title_T, tracks: Tracks) -> None:
        """Adopt the one language the manifest states when the title's label disagrees."""
        languages = {str(track.language) for track in tracks.audio} - {"und", "unk"}
        if len(languages) != 1:
            return
        manifest_language = Language.get(languages.pop())
        if title.language is not None and is_close_match(manifest_language, [title.language]):
            return
        previous = title.language
        title.language = manifest_language
        for video in tracks.videos:
            inherited = str(video.language) in {"und", "unk"} or (
                previous is not None and is_close_match(video.language, [previous])
            )
            if inherited:
                video.language = manifest_language
        for track in tracks:
            track.is_original_lang = is_close_match(track.language, [manifest_language])

    def _replace_asset_type(self, url: str) -> str:
        """Normalize manifest URL and probe `cenc_` when a `cenc_precon_` path is offered."""
        # Strip the path caps so the manifest lists every rendition the provider offers.
        url = re.sub(r"/l\([^)]*\)/", "/", url)
        url = re.sub(r"/o\([^)]*\)/", "/", url)
        url = url.replace("r(3840x2160)/", "")
        url = url.replace("r(2560x1440)/", "")
        url = url.replace("r(1920x1080)/", "")
        url = url.replace("bakery.pplus.paramount.tech", "vod.pplus.paramount.tech")

        if "cenc_precon_" in url:
            candidate_url = url.replace("cenc_precon_", "cenc_")
            if self._api.probe_manifest_candidate(candidate_url):
                return candidate_url

        return url

    def get_chapters(self, title: Title_T) -> Chapters:
        events = title.data.get("playbackEvents")
        if not isinstance(events, dict):
            return Chapters()
        duration = optional_int(title.data.get("duration"), minimum=1)

        def marker(key: str) -> int | None:
            # Every marker is integer milliseconds, openCreditStartTime included; duration is seconds.
            value = optional_int(events.get(key), minimum=0)
            return value if value is not None and (duration is None or value < duration * 1000) else None

        # Preview markers are left out: they bracket preview and ad transitions, not programme content.
        markers: dict[int, str | None] = {}
        intro_start, intro_end = marker("openCreditStartTime"), marker("openCreditEndTimeMs")
        if intro_start is not None and intro_end is not None and intro_start < intro_end:
            markers[intro_start] = "Intro"
            markers[intro_end] = None
        credits = marker("endCreditChapterTimeMs")
        if credits is not None and markers.get(credits) is None:
            markers[credits] = "Credits"
        return Chapters(Chapter(milliseconds, markers[milliseconds]) for milliseconds in sorted(markers))

    def _get_irdeto_session(self, content_id: str) -> str:
        lock = self.__dict__.setdefault("_session_cache_lock", threading.Lock())
        with lock:
            now = time.time()
            cached = self._session_cache.get(content_id)
            if isinstance(cached, tuple) and len(cached) == 2:
                token, expires_at = cached
                if isinstance(token, str) and token and now < expires_at:
                    return token

            irdeto_url = self.region_config["endpoints"].get("irdeto_session")
            if not irdeto_url:
                self._fail(" - irdeto_session endpoint not configured in YAML")

            device_cfg = self.config.get("device", {})
            platform = device_cfg.get("platform", "PP_AndroidApp")
            app_version = device_cfg.get("app_version", "17.2.0")

            params = self._get_params(
                {
                    "contentId": content_id,
                    "model": device_cfg.get("model", "SM-S911B"),
                    "firmwareVersion": device_cfg.get("firmware_version", "14"),
                    "version": f"{platform} {app_version}",
                    "platform": platform,
                    "locale": self._locale(),
                }
            )

            response = self._authenticated_get(
                irdeto_url,
                authenticated_operation=True,
                params=params,
                headers={"Cache-Control": "max-age=10", "Accept-Encoding": "gzip"},
            )

            if response.status_code != 200:
                self._fail(f" - Failed to get irdeto session: {response.status_code}")

            data = self._json_object(response, "irdeto session")

            if not data.get("success"):
                self._fail(f" - irdeto session error: {_error_detail(data.get('message', 'Unknown error'))}")
            ls_session = data.get("ls_session")
            if not isinstance(ls_session, str) or not ls_session.strip():
                self._fail(" - irdeto session reply has no ls_session")

            fetched_at = time.time()
            exp = jwt_expiry(ls_session)
            if exp is not None and exp <= fetched_at:
                self._fail(" - irdeto session reply returned an expired ls_session")
            expires_at = (
                exp - IRDETO_EXPIRY_MARGIN_SECONDS if exp is not None else fetched_at + IRDETO_SESSION_TTL_SECONDS
            )
            if expires_at > fetched_at:
                self._session_cache[content_id] = (ls_session, expires_at)
            self.log.debug(f" + irdeto session OK for {content_id} (JWT ~2h TTL)")
            return ls_session

    def _post_license(
        self, title: Title_T, endpoint: str, challenge: bytes, headers: dict[str, str]
    ) -> requests.Response:
        content_id = title.data.get("contentId") or title.data.get("content_id")
        token = self._get_irdeto_session(content_id)
        params = self._get_params(
            {
                "CrmId": "cbsi",
                "AccountId": "cbsi",
                "SubContentType": "Default",
                "ContentId": content_id,
            }
        )
        headers = {
            **headers,
            "Host": "cbsi.live.ott.irdeto.com",
            "User-Agent": "Dalvik/2.1.0 (Linux; U; Android 14; SM-S911B Build/UE1A.230829.050)",
            "Accept-Encoding": "gzip",
            "Authorization": f"Bearer {token}",
            "X-DEVICE-CAPS": "GAAAGA",
        }
        return self._send(
            "post",
            self.endpoints[endpoint],
            single_shot=True,
            params=params,
            headers=headers,
            data=challenge,
            timeout=30,
        )

    def get_widevine_license(self, *, challenge: bytes, title: Title_T, track: AnyTrack) -> Optional[Union[bytes, str]]:
        response = self._post_license(
            title, "wv_license", challenge, {"Content-Type": "application/octet-stream", "Connection": "Keep-Alive"}
        )

        if not response.ok:
            # The request carries the Irdeto session as a bearer token, which the refusal body could echo.
            self._fail(f" - License request failed with HTTP {response.status_code}")

        # Services return the license either as raw bytes or wrapped in JSON.
        try:
            return response.json()["license"]
        except (ValueError, KeyError):
            return response.content

    def get_playready_license(
        self, *, challenge: bytes, title: Title_T, track: AnyTrack
    ) -> Optional[Union[bytes, str]]:
        response = self._post_license(title, "pr_license", challenge, {"Content-Type": "text/xml; charset=utf-8"})
        ParamountClient.check_status(response, "PlayReady licence request")
        return response.content
