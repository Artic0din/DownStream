"""9Now service for show and episode URLs."""

from __future__ import annotations

import json
import math
import re
import time
from collections.abc import Generator
from datetime import datetime, timezone
from http.cookiejar import CookieJar
from typing import Any
from urllib.parse import urlsplit, urlunsplit
from zoneinfo import ZoneInfo

import click
import requests
from langcodes import Language

from downstream.downloader.core.constants import AnyTrack
from downstream.downloader.core.credential import Credential
from downstream.downloader.core.manifests import DASH
from downstream.downloader.core.search_result import SearchResult
from downstream.downloader.core.service import Service
from downstream.downloader.core.titles import Episode, Series, Title_T, Titles_T
from downstream.downloader.core.tracks import Chapter, Chapters, Subtitle, Tracks

from downstream.services._common.payloads import (
    JsonObject,
    PayloadValidator,
    optional_https_url,
    parse_secure_url,
    make_search_result,
    with_artwork,
)
from downstream.services._common import retry_log_filter  # noqa: F401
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
from downstream.services._common.provider_http import clone_session, load_manifest_tracks
from downstream.services._common.session_files import SessionStore

from .pairing import DevicePairing, PairedSession, RefreshDeniedError


ACCESS_TOKEN_GUARD = 60
AIR_DATE_ZONE = ZoneInfo("Australia/Melbourne")
IMAGE_SIZE_PREFERENCE = ("w1280", "w768", "w1920", "w480", "w384", "w362", "w320")
_PAYLOAD = PayloadValidator("9Now")


class NINE(Service):
    """9Now Australia (https://www.9now.com.au).

    Accepts a show URL such as https://www.9now.com.au/chances, which lists every
    available season, or a full episode URL such as
    https://www.9now.com.au/chances/season-1/episode-1, which lists that season.
    """

    ALIASES = ("9NOW",)
    AUTH_METHODS = ("pairing",)
    ANONYMOUS_SEARCH = True
    ANONYMOUS_LIST_TITLES = True
    GEOFENCE = ("AU",)
    TITLE_RE = re.compile(
        r"^https://(?:www\.)?9now\.com\.au/(?P<path>[^/?#]+/[^/?#]+/episode-[^/?#]+)/?$",
        re.IGNORECASE,
    )
    SHOW_RE = re.compile(r"^https://(?:www\.)?9now\.com\.au/(?P<show>[^/?#]+)/?$", re.IGNORECASE)
    FLIGHT_RE = re.compile(r"<script\b[^>]*>self\.__next_f\.push\((\[.+?\])\)</script>", re.DOTALL)

    @staticmethod
    @click.command(name="NINE", short_help="https://www.9now.com.au", help=__doc__)
    @click.argument("title", type=str)
    @click.pass_context
    def cli(ctx: click.Context, **kwargs: Any) -> NINE:
        return NINE(ctx, **kwargs)

    _sessions = SessionStore.from_config("NINE")
    _auth_lifecycle = AuthLifecycle.descriptor()

    def __init__(self, ctx: click.Context, title: str) -> None:
        self.title = title
        self._chapters: dict[str, Chapters] = {}
        self._license_urls: dict[str, str] = {}
        self._title_license_urls: dict[str, dict[str, str]] = {}
        self._policy_key: str | None = None
        self._access_token: str | None = None
        super().__init__(ctx)

    def authenticate(
        self,
        cookies: CookieJar | None = None,
        credential: Credential | None = None,
    ) -> None:
        super().authenticate(cookies, credential)
        PairedSessionCoordinator(
            self._sessions,
            self._auth_lifecycle,
            PairedSessionAdapter(
                inspect_saved=self._inspect_saved_session,
                install=self._install_session,
                refresh=self._refresh_saved_session,
                pair=self._pair_session,
            ),
            input_bridge=lambda: getattr(self, "_input_bridge", None),
        ).authenticate()

    def _inspect_saved_session(self, state: JsonObject) -> SavedSession[str]:
        expires_at = state.get("expires_at")
        if not isinstance(expires_at, int) or isinstance(expires_at, bool):
            raise ValueError("9Now session expiry is missing or invalid")
        if expires_at <= time.time() + ACCESS_TOKEN_GUARD:
            return SavedSession(SavedSessionStatus.EXPIRED, identity=state.get("access_token"))
        access_token = self._text(state.get("access_token"), "saved access token")
        return SavedSession(SavedSessionStatus.USABLE, identity=access_token, session=access_token)

    def _install_session(self, access_token: str) -> bool:
        self._access_token = access_token
        return True

    def _refresh_saved_session(self, state: JsonObject) -> PairedResult[str] | None:
        pairing_session = clone_session(self.session)
        try:
            pairing = self._device_pairing(pairing_session)
            try:
                paired_session = pairing.refresh(self._text(state.get("refresh_token"), "saved refresh token"))
            except RefreshDeniedError:
                return None
        finally:
            pairing_session.close()
        return PairedResult(session=paired_session.access_token, state=self._paired_state(paired_session))

    def _pair_session(self, _prior: JsonObject | None) -> PairedResult[str]:
        pairing_session = clone_session(self.session)
        try:
            pairing = self._device_pairing(pairing_session)
            paired_session = self._pair_interactively(pairing)
        finally:
            pairing_session.close()
        return PairedResult(session=paired_session.access_token, state=self._paired_state(paired_session))

    @staticmethod
    def _paired_state(paired_session: PairedSession) -> JsonObject:
        return {
            "access_token": paired_session.access_token,
            "expires_at": int(time.time()) + paired_session.expires_in,
            "refresh_token": paired_session.refresh_token,
        }

    def _renew_session(self, state: JsonObject | None) -> None:
        pairing_session = clone_session(self.session)
        try:
            pairing = self._device_pairing(pairing_session)
            if state is not None:
                try:
                    self._auth_lifecycle.renewing("pairing")
                    paired_session = pairing.refresh(self._text(state.get("refresh_token"), "saved refresh token"))
                except RefreshDeniedError:
                    self._auth_lifecycle.session_rejected("pairing")
                    self._auth_lifecycle.repairing("pairing")
                    paired_session = self._pair_interactively(pairing)
            else:
                paired_session = self._pair_interactively(pairing)
        finally:
            pairing_session.close()
        self._install_paired_session(paired_session)
        self._sessions.write(self._paired_state(paired_session))

    def _pair_interactively(self, pairing: DevicePairing) -> PairedSession:
        def start() -> PairingPrompt[PairedSession]:
            pairing.start()
            return PairingPrompt(
                message=f"Open {pairing.approval_url}, sign in, and enter 9Now code {pairing.code}",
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

    def _device_pairing(self, pairing_session: requests.Session) -> DevicePairing:
        pairing_session.proxies.update(self.session.proxies)
        pairing_session.trust_env = bool(getattr(self.session, "trust_env", False))
        return DevicePairing(
            pairing_session,
            login_url=self._text(self.config.get("login_url"), "login URL"),
            client_id=self._text(self.config.get("client_id"), "client ID"),
            approval_url=self._text(self.config.get("approval_url"), "approval URL"),
        )

    def _install_saved_session(self, state: JsonObject) -> bool:
        expires_at = state.get("expires_at")
        if not isinstance(expires_at, int) or isinstance(expires_at, bool):
            raise ValueError("9Now session expiry is missing or invalid")
        if expires_at <= time.time() + ACCESS_TOKEN_GUARD:
            return False
        self._access_token = self._text(state.get("access_token"), "saved access token")
        return True

    def _install_paired_session(self, paired_session: PairedSession) -> None:
        self._access_token = paired_session.access_token

    def _provider_get(self, url: str, **kwargs: object) -> requests.Response:
        access_token = getattr(self, "_access_token", None)
        parsed_url = urlsplit(url)
        authenticated_request = (
            bool(access_token)
            and parsed_url.scheme == "https"
            and parsed_url.hostname == "tv-api.9now.com.au"
            and parsed_url.path.rstrip("/") != "/v2/pages/search"
        )
        base_headers: dict[str, object] | None = None
        if access_token:
            if parse_secure_url(url, hosts=("www.9now.com.au", "tv-api.9now.com.au")) is None:
                raise ValueError("Refusing to send 9Now authentication to an untrusted host")
            supplied_headers = kwargs.pop("headers", {})
            if not isinstance(supplied_headers, dict):
                raise TypeError("9Now request headers must be a dictionary")
            base_headers = supplied_headers

        def send() -> requests.Response:
            call_kwargs = dict(kwargs)
            if base_headers is not None:
                call_kwargs["headers"] = {**base_headers, "Authorization": f"Bearer {self._access_token}"}
            return self.session.get(url, **call_kwargs)

        def recover(_response: requests.Response) -> str:
            with self._sessions.lock():
                state = self._sessions.read()
                another_run_refreshed = (
                    state is not None
                    and state.get("access_token") != access_token
                    and self._install_saved_session(state)
                )
                if not another_run_refreshed:
                    self._renew_session(state)
            return "pairing"

        return execute_with_auth_retry(
            self._auth_lifecycle,
            send,
            is_rejected=lambda response: response.status_code == 401 and bool(access_token),
            is_success=lambda response: authenticated_request and 200 <= response.status_code < 300,
            recover=recover,  # type: ignore[arg-type]
            observe_rejection=False,
        )

    @staticmethod
    def _mapping(value: object, label: str) -> dict[str, Any]:
        if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
            raise ValueError(f"9Now {label} is missing or invalid")
        return value

    @staticmethod
    def _text(value: object, label: str) -> str:
        if not isinstance(value, str) or not value:
            raise ValueError(f"9Now {label} is missing or invalid")
        return value

    @staticmethod
    def _list(value: object, label: str) -> list[Any]:
        if not isinstance(value, list):
            raise ValueError(f"9Now {label} is missing or invalid")
        return value

    @classmethod
    def _find_payload(cls, value: object) -> dict[str, Any] | None:
        if isinstance(value, dict):
            payload = value.get("payload")
            if isinstance(payload, dict):
                return payload
            values = value.values()
        elif isinstance(value, list):
            values = value
        else:
            return None

        for nested in values:
            if payload := cls._find_payload(nested):
                return payload
        return None

    @classmethod
    def _extract_payload(cls, page: str) -> dict[str, Any]:
        flight_text = ""
        for raw_segment in cls.FLIGHT_RE.findall(page):
            try:
                segment = json.loads(raw_segment)
            except json.JSONDecodeError:
                continue
            if isinstance(segment, list) and len(segment) == 2 and segment[0] == 1 and isinstance(segment[1], str):
                flight_text += segment[1]

        for line in flight_text.splitlines():
            prefix, separator, body = line.lstrip().partition(":")
            if not separator or not re.fullmatch(r"[0-9a-f]+", prefix):
                continue
            try:
                value = json.loads(body)
            except json.JSONDecodeError:
                continue
            if payload := cls._find_payload(value):
                return payload

        raise ValueError("9Now page did not contain episode data")

    @staticmethod
    def _https_url(value: object, label: str) -> str:
        return _PAYLOAD.https_url(value, label)

    def _brightcove_config(self) -> tuple[str, str, dict[str, Any]]:
        brightcove = self._mapping(self.config.get("brightcove"), "Brightcove configuration")
        endpoints = self._mapping(self.config.get("endpoints"), "endpoint configuration")
        account_id = _PAYLOAD.path_segment(brightcove.get("account_id"), "Brightcove account ID")
        player_id = _PAYLOAD.path_segment(brightcove.get("player_id"), "Brightcove player ID")
        return account_id, player_id, endpoints

    def search(self) -> Generator[SearchResult, None, None]:
        # DownStream's "Find it on 9Now" button: the tv-api search page with the q parameter,
        # whose "Search results" rail only appears when there are genuine matches — a no-hit
        # query returns curated browse rails instead, which must not be mistaken for results.
        endpoints = self._mapping(self.config.get("endpoints"), "endpoint configuration")
        search_url = self._text(endpoints.get("search"), "search endpoint")
        response = self._provider_get(search_url, params={"q": self.title})
        response.raise_for_status()
        payload = self._mapping(response.json(), "search response")
        seen: set[str] = set()
        for raw_rail in self._list(payload.get("results"), "search rails"):
            rail = self._mapping(raw_rail, "search rail")
            if rail.get("title") != "Search results":
                continue
            for raw_item in self._list(rail.get("items"), "search items"):
                item = self._mapping(raw_item, "search item")
                if item.get("type") != "tv-series":
                    continue
                name = item.get("name")
                slug = item.get("slug")
                if not isinstance(name, str) or not name or not isinstance(slug, str):
                    continue
                url = f"https://www.9now.com.au/{slug}"
                if not self.SHOW_RE.fullmatch(url):
                    continue
                if url in seen:
                    continue
                seen.add(url)
                description = item.get("description")
                seasons = item.get("seasonCount")
                label = None
                if isinstance(seasons, int) and not isinstance(seasons, bool) and seasons > 0:
                    label = f"{seasons} season" if seasons == 1 else f"{seasons} seasons"
                yield make_search_result(
                    SearchResult,
                    id_=url,
                    title=name,
                    description=description if isinstance(description, str) else None,
                    label=label,
                    url=url,
                    image=self._image_url(item.get("image")),
                )

    @staticmethod
    def _image_url(image: object) -> str | None:
        if not isinstance(image, dict):
            return None
        for bucket_key in ("sizes", "webpSizes"):
            sizes = image.get(bucket_key)
            if not isinstance(sizes, dict):
                continue
            for size_key in IMAGE_SIZE_PREFERENCE:
                if (url := optional_https_url(sizes.get(size_key))) is not None:
                    return url
            for value in sizes.values():
                if (url := optional_https_url(value)) is not None:
                    return url
        return None

    def get_titles(self) -> Titles_T:
        # Episode URLs match on scheme/host/path only: a browser-copied player
        # URL carries ?autoplay=1 or a #fragment, and neither changes which
        # episode the path names. Show URLs keep matching the full string: a
        # query there (?tab=clips) selects different page content.
        parsed = urlsplit(self.title)
        episode_match = self.TITLE_RE.fullmatch(urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", "")))
        show_match = self.SHOW_RE.fullmatch(self.title)
        if not episode_match and not show_match:
            raise ValueError("Expected a 9Now show URL or a full 9Now episode URL")

        _, _, endpoints = self._brightcove_config()
        if show_match:
            return Series(self._show_episodes(show_match.group("show"), endpoints))

        episode_path = "/".join(
            _PAYLOAD.path_segment(segment, "episode path") for segment in episode_match.group("path").split("/")
        )
        page_template = self._text(endpoints.get("page"), "page endpoint")
        page_url = self._https_url(page_template.format(path=episode_path), "page")
        response = self._provider_get(page_url)
        response.raise_for_status()
        return Series(self._season_episodes(self._extract_payload(response.text)))

    def _show_episodes(self, show: str, endpoints: dict[str, Any]) -> list[Episode]:
        show = _PAYLOAD.path_segment(show, "show slug")
        show_template = self._text(endpoints.get("show"), "show endpoint")
        season_template = self._text(endpoints.get("season_episodes"), "season episodes endpoint")
        show_url = self._https_url(show_template.format(show=show), "show")
        response = self._provider_get(show_url)
        if response.status_code == 404:
            raise ValueError(f"9Now show not found: {show}")
        response.raise_for_status()

        show_payload = self._mapping(response.json(), "show data")
        show_tv_series = show_payload.get("tvSeries")
        show_cover_url = self._image_url(show_tv_series.get("image")) if isinstance(show_tv_series, dict) else None
        seasons = show_payload.get("seasons") or []
        if not isinstance(seasons, list):
            raise ValueError("9Now season list is invalid")

        titles: list[Episode] = []
        for raw_season in seasons:
            season = self._mapping(raw_season, "season data")
            if season.get("episodeCount") == 0:
                continue
            season_slug = _PAYLOAD.path_segment(season.get("slug"), "season slug")
            # shortcut: reads one page of 500 episodes per season (the API cap; largest seen is 68),
            # paginate with `skip` if a season ever exceeds it.
            season_url = self._https_url(season_template.format(show=show, season=season_slug), "season episodes")
            season_response = self._provider_get(season_url)
            season_response.raise_for_status()
            titles += self._season_episodes(
                self._mapping(season_response.json(), "season episodes"),
                fallback_series_cover_url=show_cover_url,
            )

        if not titles:
            raise ValueError("9Now show has no available episodes")
        return titles

    @staticmethod
    def _melbourne_date(air_date: str) -> str:
        # airDate is a UTC instant; early-morning and overnight shows air on the next local day.
        try:
            instant = datetime.fromisoformat(air_date)
        except ValueError:
            # An unparseable time keeps the first ten characters, as DownStream did before.
            return air_date[:10]
        if instant.tzinfo is None:
            instant = instant.replace(tzinfo=timezone.utc)
        return instant.astimezone(AIR_DATE_ZONE).date().isoformat()

    def _season_episodes(
        self, payload: dict[str, Any], *, fallback_series_cover_url: str | None = None
    ) -> list[Episode]:
        series = self._mapping(payload.get("tvSeries"), "series data")
        season = self._mapping(payload.get("season"), "season data")
        episode_list = self._mapping(payload.get("episodes"), "episode list").get("items")
        series_name = self._text(series.get("name"), "series name")
        series_cover_url = (
            self._image_url(series.get("image")) or self._image_url(season.get("image")) or fallback_series_cover_url
        )
        season_number = season.get("seasonNumber")
        if isinstance(season_number, bool) or not isinstance(season_number, int):
            raise ValueError("9Now season number is missing or invalid")
        if not isinstance(episode_list, list) or not episode_list:
            raise ValueError("9Now episode list is missing or empty")

        titles = []
        for raw_episode in episode_list:
            episode = self._mapping(raw_episode, "episode data")
            video = self._mapping(episode.get("video"), "video data")
            episode_id = episode.get("id")
            episode_number = episode.get("episodeNumber")
            brightcove_id = video.get("brightcoveId")
            if isinstance(episode_id, bool) or not isinstance(episode_id, (int, str)) or not str(episode_id):
                raise ValueError("9Now episode ID is missing or invalid")
            if isinstance(episode_number, bool) or not isinstance(episode_number, int):
                raise ValueError("9Now episode number is missing or invalid")
            if not isinstance(brightcove_id, str) or not brightcove_id:
                raise ValueError("9Now Brightcove video ID is missing or invalid")

            air_date = episode.get("airDate")
            if air_date is not None and not isinstance(air_date, str):
                raise ValueError("9Now air date is invalid")
            # DownStream names by air date whenever air_date is set. That is right for a
            # year-numbered daily season (2017) and wrong for a numbered season (S01),
            # which Sonarr expects as SxxExx. Leave year unset there too: it is the
            # episode's air year, so one show would otherwise be "2026 S09" and "2025 S08".
            dated_season = season_number >= 1900
            # Only dated seasons use the date, so a malformed one in a numbered season stays harmless.
            air_day = self._melbourne_date(air_date) if air_date and dated_season else None
            name = episode.get("displayName") or episode.get("name")
            if name is not None and not isinstance(name, str):
                raise ValueError("9Now episode name is invalid")
            description = episode.get("description")
            if description is not None and not isinstance(description, str):
                raise ValueError("9Now episode description is invalid")

            titles.append(
                Episode(
                    # DownStream rejects IDs under four characters; older 9Now seasons use IDs as low as 1.
                    id_=str(episode_id).zfill(4),
                    service=self.__class__,
                    title=series_name,
                    season=season_number,
                    number=episode_number,
                    name=name,
                    year=int(air_day[:4]) if air_day and re.match(r"^\d{4}", air_day) else None,
                    language=Language.get("en-AU"),
                    data=with_artwork(
                        {"brightcove_id": brightcove_id},
                        cover_url=self._image_url(episode.get("image")),
                        series_cover_url=series_cover_url,
                    ),
                    description=description,
                    air_date=air_day,
                )
            )

        return titles

    def get_tracks(self, title: Title_T) -> Tracks:
        account_id, player_id, endpoints = self._brightcove_config()
        policy_key = self._policy_key
        if policy_key is None:
            # The policy key is account/player-scoped, not per video: fetch it
            # once and reuse it for every episode in the run.
            player_template = self._text(endpoints.get("player_config"), "player configuration endpoint")
            player_url = self._https_url(
                player_template.format(account_id=account_id, player_id=player_id),
                "player configuration",
            )
            player_response = self.session.get(player_url)
            player_response.raise_for_status()
            player_config = self._mapping(player_response.json(), "player configuration")
            video_cloud = self._mapping(player_config.get("video_cloud"), "player video cloud configuration")
            policy_key = self._text(video_cloud.get("policy_key"), "player policy key")
            self._policy_key = policy_key

        title_data = self._mapping(title.data, "title data")
        video_id = _PAYLOAD.path_segment(title_data.get("brightcove_id"), "Brightcove video ID")
        playback_template = self._text(endpoints.get("playback"), "playback endpoint")
        playback_url = self._https_url(
            playback_template.format(account_id=account_id, video_id=video_id),
            "playback",
        )
        playback_response = self.session.get(
            playback_url,
            headers={"Accept": f"application/json;pk={policy_key}"},
        )
        playback_response.raise_for_status()
        playback = self._mapping(playback_response.json(), "playback response")
        chapters = self._playback_chapters(playback)

        sources = playback.get("sources")
        if not isinstance(sources, list):
            raise ValueError("9Now playback sources are missing or invalid")
        dash_sources = [
            raw_source
            for raw_source in sources
            if isinstance(raw_source, dict) and raw_source.get("type") == "application/dash+xml"
        ]
        if not dash_sources:
            raise ValueError("9Now playback response did not contain a DASH manifest")
        https_sources = [source for source in dash_sources if str(source.get("src", "")).startswith("https://")]
        source = max(
            https_sources or dash_sources,
            key=lambda item: len(item.get("key_systems")) if isinstance(item.get("key_systems"), dict) else 0,
        )
        manifest_url = self._https_url(source.get("src"), "manifest")

        license_urls: dict[str, str] = {}
        key_systems = source.get("key_systems")
        if key_systems is not None:
            for system, raw_details in self._mapping(key_systems, "DRM key systems").items():
                details = self._mapping(raw_details, f"{system} DRM data")
                license_urls[system] = self._https_url(details.get("license_url"), f"{system} licence")

        tracks = load_manifest_tracks(DASH, manifest_url, session=self.session, service="9Now", language=title.language)
        text_tracks = playback.get("text_tracks", [])
        if not isinstance(text_tracks, list):
            raise ValueError("9Now text tracks are invalid")
        for raw_text_track in text_tracks:
            text_track = self._mapping(raw_text_track, "text track")
            kind = text_track.get("kind")
            if kind not in ("captions", "subtitles"):
                continue
            mime_type = text_track.get("mime_type")
            if mime_type not in ("text/vtt", "text/webvtt"):
                raise ValueError(f"9Now caption type is unsupported: {mime_type!r}")
            language = text_track.get("srclang") or title.language
            if not isinstance(language, (str, Language)):
                raise ValueError("9Now caption language is invalid")
            track_id = text_track.get("id")
            caption_url = self._text(text_track.get("src"), "caption URL")
            if caption_url.startswith("http://"):
                caption_url = f"https://{caption_url.removeprefix('http://')}"
            caption_url = self._https_url(caption_url, "caption")
            caption_language = Language.get(language)
            existing = next(
                (
                    subtitle
                    for subtitle in tracks.subtitles
                    if subtitle.url == caption_url
                    or (subtitle.codec == Subtitle.Codec.WebVTT and subtitle.language == caption_language)
                ),
                None,
            )
            if existing:
                existing.cc = kind == "captions"
                continue
            tracks.add(
                Subtitle(
                    url=caption_url,
                    language=caption_language,
                    codec=Subtitle.Codec.WebVTT,
                    cc=kind == "captions",
                    session=self.session,
                    id_=str(track_id) if track_id is not None else None,
                ),
                warn_only=True,
            )
        self._chapters[video_id] = chapters
        title_license_urls = self.__dict__.setdefault("_title_license_urls", {})
        title_license_urls[video_id] = dict(license_urls)
        self._license_urls = dict(license_urls)
        return tracks

    def _resolve_license_urls(self, title: Title_T | None) -> dict[str, str]:
        if title is None:
            return self._license_urls
        title_data = getattr(title, "data", None)
        if isinstance(title_data, dict):
            video_id = title_data.get("brightcove_id")
            if isinstance(video_id, str):
                title_license_urls = self.__dict__.get("_title_license_urls")
                if isinstance(title_license_urls, dict) and video_id in title_license_urls:
                    return title_license_urls[video_id]
        return {}

    def _request_license(
        self,
        system: str,
        challenge: bytes,
        content_type: str,
        *,
        title: Title_T | None = None,
    ) -> bytes:
        license_url = self._resolve_license_urls(title).get(system)
        if not license_url:
            raise RuntimeError(f"9Now did not provide a {system} licence URL")
        response = self.session.post(
            license_url,
            data=challenge,
            headers={"Content-Type": content_type},
        )
        response.raise_for_status()
        return response.content

    def get_widevine_license(self, *, challenge: bytes, title: Title_T, track: AnyTrack) -> bytes:
        del track
        return self._request_license(
            "com.widevine.alpha",
            challenge,
            "application/octet-stream",
            title=title,
        )

    def get_playready_license(self, *, challenge: bytes, title: Title_T, track: AnyTrack) -> bytes:
        del track
        return self._request_license(
            "com.microsoft.playready",
            challenge,
            "text/xml; charset=utf-8",
            title=title,
        )

    def get_chapters(self, title: Title_T) -> Chapters:
        title_data = getattr(title, "data", None)
        if not isinstance(title_data, dict):
            return Chapters()
        video_id = title_data.get("brightcove_id")
        if not isinstance(video_id, str):
            return Chapters()
        return self._chapters.get(video_id, Chapters())

    @staticmethod
    def _playback_chapters(playback: JsonObject) -> Chapters:
        raw_duration = playback.get("duration")
        duration_ms = 0.0
        if isinstance(raw_duration, (int, float)) and not isinstance(raw_duration, bool):
            try:
                parsed_duration = float(raw_duration)
            except OverflowError:
                pass
            else:
                if math.isfinite(parsed_duration) and parsed_duration > 0:
                    duration_ms = parsed_duration
        raw_cues = playback.get("cue_points")
        if not isinstance(raw_cues, list):
            return Chapters()

        names = {
            "intro": "Intro",
            "introstart": "Intro",
            "recap": "Recap",
            "recapstart": "Recap",
            "credits": "Credits",
            "creditsstart": "Credits",
            "endcredits": "Credits",
        }
        chapters: list[Chapter] = []
        timestamps: set[int] = set()
        for raw_cue in raw_cues:
            if not isinstance(raw_cue, dict) or str(raw_cue.get("type", "")).upper() != "CODE":
                continue
            raw_name = raw_cue.get("name")
            if not isinstance(raw_name, str):
                continue
            name = raw_name.strip()
            marker = re.sub(r"[^a-z]", "", name.casefold())
            chapter_name = names.get(marker)
            if chapter_name is None:
                chapter_match = re.fullmatch(
                    r"chapter[ \t]+([0-9]+)([ \t]*[:–—-][ \t]*\S[^\r\n]*)?",
                    name,
                    re.IGNORECASE,
                )
                if chapter_match is None:
                    continue
                chapter_name = name if chapter_match.group(2) else f"Chapter {chapter_match.group(1)}"
            try:
                chapter_name.encode("utf-8")
            except UnicodeEncodeError:
                continue

            raw_time = raw_cue.get("time")
            if not isinstance(raw_time, (int, float)) or isinstance(raw_time, bool):
                continue
            try:
                seconds = float(raw_time)
            except OverflowError:
                continue
            if not math.isfinite(seconds) or seconds < 0:
                continue
            milliseconds = seconds * 1000
            if not math.isfinite(milliseconds):
                continue
            timestamp_ms = round(milliseconds)
            if (duration_ms and timestamp_ms >= duration_ms) or timestamp_ms in timestamps:
                continue
            timestamps.add(timestamp_ms)
            chapters.append(Chapter(timestamp_ms, chapter_name))

        return Chapters(sorted(chapters, key=lambda chapter: chapter.timestamp))
