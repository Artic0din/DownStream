from __future__ import annotations

import json
import re
import stat
import time
import uuid
from collections.abc import Generator
from contextlib import contextmanager
from http.cookiejar import CookieJar
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import click
from requests import HTTPError, RequestException

import retry_log_filter  # noqa: F401
from session_files import (
    SessionFileBusyError,
    ensure_outside_repository,
    ensure_user_active,
    ensure_user_present,
    exclusive_session_lock,
    read_private_json,
    write_private_json_or_warn,
)

from unshackle.core.authentication import AuthenticationObservation, AuthenticationState
from unshackle.core.credential import Credential
from unshackle.core.manifests import HLS
from unshackle.core.search_result import SearchResult
from unshackle.core.service import Service
from unshackle.core.titles import Episode, Movie, Movies, Series, Title_T, Titles_T
from unshackle.core.tracks import Chapters, Tracks

from .pairing import DevicePairing, _positive_int, auth_header

ORIGINAL_LANGUAGE = "en"
AD_HOST = "redirector.googlevideo.com"
SHOW_CATALOGUE_URL = "https://10.com.au/api/shows"
SEARCH_URL = "https://10.com.au/search"
SEASON_SLUG_RE = re.compile(r"^(?:season-)?(?P<number>\d+)")
EPISODE_LINK_RE = re.compile(r"/episode-(?P<number>\d+)/")
EPISODE_TITLE_RE = re.compile(r"\bEp\. (?P<number>\d+)")
REQUEST_TIMEOUT = 30
PAIRING_REQUEST_TIMEOUT = 10
TOKEN_EXPIRY_MARGIN = 60
SESSION_LOCK_TIMEOUT = 60.0


class TEN(Service):
    GEOFENCE = ("au",)
    AUTH_METHODS = ("pairing",)
    ANONYMOUS_SEARCH = True

    TITLE_RE = re.compile(
        r"^https://(?:www\.)?10\.com\.au/[a-z0-9-]+"
        r"(?:/episodes/(?:season-)?[a-z0-9-]+/(?:episode-)?[a-z0-9-]+/(?P<id>[a-z0-9]+))?/?$"
    )

    @staticmethod
    @click.command(name="TEN", short_help="https://10.com.au")
    @click.argument("title", type=str)
    @click.pass_context
    def cli(ctx: click.Context, **kwargs: Any) -> TEN:
        return TEN(ctx, **kwargs)

    # The session whose save failed this run; the file still holds an older one, so renewals read this first.
    _unsaved_session_state: dict[str, object] | None = None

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
        self.observe_authentication(
            AuthenticationObservation(AuthenticationState.READY, available_methods=self.AUTH_METHODS)
        )
        self._ensure_fresh_access_token()
        self.observe_authentication(AuthenticationObservation(AuthenticationState.AUTHENTICATED, method="pairing"))

    def _ensure_fresh_access_token(self, *, force: bool = False) -> None:
        now = time.time()
        if not force and self.access_token is not None and self._access_token_expires_at > now + TOKEN_EXPIRY_MARGIN:
            return

        session_path = self._session_path()
        with self._session_file_lock(session_path):
            state = self._unsaved_session_state or self._read_session_state(session_path)
            if state is not None:
                self.observe_authentication(
                    AuthenticationObservation(AuthenticationState.SESSION_PRESENT, method="pairing")
                )
                access_token, expires_at = self._session_identity(state)
                another_job_refreshed = force and self.access_token is not None and access_token != self.access_token
                if (not force or another_job_refreshed) and expires_at > time.time() + TOKEN_EXPIRY_MARGIN:
                    self._install_session(state)
                    return
                state_health = (
                    AuthenticationState.SESSION_EXPIRED
                    if expires_at <= time.time() + TOKEN_EXPIRY_MARGIN
                    else AuthenticationState.SESSION_REJECTED
                )
                self.observe_authentication(AuthenticationObservation(state_health, method="pairing"))
                try:
                    self.observe_authentication(
                        AuthenticationObservation(AuthenticationState.RENEWING, method="pairing")
                    )
                    refreshed = self._refresh_session(state)
                except RequestException:
                    if not force and expires_at > time.time():
                        self._install_session(state)
                        return
                    raise
                if refreshed is not None:
                    self._store_session(session_path, refreshed)
                    self._install_session(refreshed)
                    return
                self.observe_authentication(
                    AuthenticationObservation(AuthenticationState.SESSION_REJECTED, method="pairing")
                )

            if state is not None:
                self.observe_authentication(AuthenticationObservation(AuthenticationState.REPAIRING, method="pairing"))
            paired = self._pair_interactively()
            paired_state = self._normalize_session(paired)
            self._store_session(session_path, paired_state)
            self._install_session(paired_state)

    def _store_session(self, session_path: Path, state: dict[str, object]) -> None:
        stored = write_private_json_or_warn(session_path, state, service="TEN")
        self._unsaved_session_state = None if stored else state

    def _pair_interactively(self) -> dict[str, object]:
        ensure_user_present(self._input_bridge)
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
        return self.wait_for_approval(
            f"Open {pairing.approval_url}, sign in, and enter 10 code {pairing.code}",
            pairing.poll,
            timeout=pairing.expires_in,
            interval=pairing.interval,
        )

    def _refresh_session(self, state: dict[str, object]) -> dict[str, object] | None:
        access_token, _ = self._session_identity(state)
        refresh_url = self._provider_url(self.config["endpoints"]["refresh"], "refresh")
        try:
            response = self.session.post(
                refresh_url,
                headers={"X-Network-Ten-Auth": auth_header()},
                json={
                    "accessToken": access_token,
                    "refreshToken": state["refreshToken"],
                },
                timeout=PAIRING_REQUEST_TIMEOUT,
            )
        except RequestException as error:
            # The raw text names the refresh URL, whose "token" the API reads as a sign-in failure.
            raise type(error)(f"TEN pairing renewal is temporarily unavailable ({type(error).__name__})") from None
        if response.status_code in {400, 401, 403}:
            return None
        if response.status_code in {408, 425, 429} or response.status_code >= 500:
            raise RequestException(f"TEN pairing renewal is temporarily unavailable (HTTP {response.status_code})")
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

    @contextmanager
    def _session_file_lock(self, path: Path) -> Generator[None, None, None]:
        try:
            with exclusive_session_lock(
                path,
                timeout=SESSION_LOCK_TIMEOUT,
                check_active=self._check_session_wait_active,
            ):
                yield
        except SessionFileBusyError:
            raise ValueError("Timed out waiting for the 10 session lock") from None

    def _check_session_wait_active(self) -> None:
        bridge = getattr(self, "_input_bridge", None)
        if bridge is not None:
            ensure_user_active(bridge)

    def _session_path(self) -> Path:
        value = self.config.get("session_file")
        if not isinstance(value, str) or not value:
            raise ValueError("Configure services.TEN.session_file before pairing 10")
        path = Path(value).expanduser()
        if not path.is_absolute():
            raise ValueError("TEN session_file must be an absolute path")
        ensure_outside_repository(path, "TEN session_file must be outside the service repository")
        return path

    @staticmethod
    def _read_session_state(session_path: Path) -> dict[str, object] | None:
        try:
            return read_private_json(session_path)
        except ValueError:
            try:
                file_stat = session_path.lstat()
            except OSError:
                raise ValueError("TEN saved session is invalid") from None
            if stat.S_ISREG(file_stat.st_mode) and stat.S_IMODE(file_stat.st_mode) != 0o600:
                raise PermissionError("TEN session file permissions must be 0600") from None
            raise

    def get_titles(self) -> Titles_T:
        match = self.TITLE_RE.fullmatch(self.title)
        if not match:
            raise ValueError("TEN title must be a 10.com.au show, movie, or episode URL")

        video_id = match.group("id")
        if video_id:
            return Series([self._episode(video_id)])

        page_data = self._page_data(self.title)
        if page_data.get("seasonList"):
            return Series(self._page_series(page_data))

        if not self._has_catalogue_metadata(page_data):
            raise ValueError("TEN title page did not include catalogue metadata")
        show_id = page_data["video"]["showUrlCode"]
        show = self._show(show_id)
        if "movie" in str(show.get("subtitle", "")).lower():
            return Movies([self._movie(show)])
        return Series(self._series(show))

    @staticmethod
    def _has_catalogue_metadata(page_data: dict[str, Any]) -> bool:
        video = page_data.get("video")
        return bool(page_data.get("seasonList")) or (
            isinstance(video, dict) and isinstance(video.get("showUrlCode"), str) and bool(video["showUrlCode"])
        )

    def search(self) -> Generator[SearchResult, None, None]:
        slug = re.sub(r"[^a-z0-9]+", "-", self.title.lower()).strip("-")
        search_query = re.sub(r"[^a-z0-9]+", " ", self.title.lower()).strip()
        direct_url = f"https://10.com.au/{slug}"
        try:
            direct_data = self._page_data(direct_url)
        except (RequestException, ValueError):
            direct_data = {}
        seen_urls: set[str] = set()
        if self._has_catalogue_metadata(direct_data):
            yield SearchResult(
                id_=slug,
                title=self.title,
                label="show",
                url=direct_url,
            )
            seen_urls.add(direct_url)

        try:
            response = self.session.get(
                SEARCH_URL,
                params={"query": search_query},
                timeout=REQUEST_TIMEOUT,
            )
            if not response.ok:
                raise HTTPError(
                    f"TEN search request failed with HTTP {response.status_code}",
                    response=response,
                )
            search_data = self._assigned_json(response.text, "searchLandingPageData")
            if search_data is None:
                raise ValueError("TEN search page did not include result metadata")
            if not isinstance(search_data, dict) or not isinstance(search_data.get("results"), list):
                raise ValueError("TEN search metadata did not include results")
        except json.JSONDecodeError as error:
            if seen_urls:
                return
            raise ValueError("TEN search metadata was not valid JSON") from error
        except (RequestException, ValueError):
            if seen_urls:
                return
            raise

        for entry in search_data["results"]:
            if not isinstance(entry, dict):
                continue
            title = entry.get("headline")
            path = entry.get("link")
            if not isinstance(title, str) or not title or not isinstance(path, str) or not path.startswith("/"):
                continue
            url = f"https://10.com.au{path}".rstrip("/")
            if not self.TITLE_RE.fullmatch(url) or url in seen_urls:
                continue
            seen_urls.add(url)
            yield SearchResult(
                id_=str(entry.get("tpId") or path),
                title=title,
                description=entry.get("description") if isinstance(entry.get("description"), str) else None,
                label=entry.get("contentType") if isinstance(entry.get("contentType"), str) else None,
                url=url,
            )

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

        dai_auth = response.headers.get("X-DAI-AUTH")
        payload = {"auth-token": dai_auth} if dai_auth else {}
        stream = self._request(
            "POST",
            f"https://dai.google.com/ondemand/v1/hls/content/{source_id}/vid/{video_id}/stream",
            include_credentials=False,
            data=payload,
        )
        if not isinstance(stream, dict):
            raise ValueError("TEN DAI response was not an object")
        manifest_url = stream.get("stream_manifest")
        if not isinstance(manifest_url, str) or not manifest_url:
            raise ValueError("TEN DAI response did not include an HLS manifest")

        tracks = HLS.from_url(manifest_url, self.session).to_tracks(language=ORIGINAL_LANGUAGE)
        for video in tracks.videos:
            video.data["audio_language"] = ORIGINAL_LANGUAGE
        for track in tracks:
            track.OnSegmentFilter = self._is_ad_segment
        return tracks

    def get_chapters(self, title: Title_T) -> Chapters:
        return Chapters()

    def _page_data(self, url: str) -> dict[str, Any]:
        response = self.session.get(url, timeout=REQUEST_TIMEOUT)
        if not response.ok:
            raise HTTPError(
                f"TEN title request failed with HTTP {response.status_code}",
                response=response,
            )
        try:
            page_data = self._assigned_json(response.text, "showPageData")
        except json.JSONDecodeError as error:
            raise ValueError("TEN title page metadata was not valid JSON") from error
        if page_data is None:
            raise ValueError("TEN title page did not include show metadata")
        if not isinstance(page_data, dict):
            raise ValueError("TEN title page metadata was not an object")
        return page_data

    @staticmethod
    def _assigned_json(text: str, variable: str) -> object | None:
        marker = f"const {variable} = "
        start = text.find(marker)
        if start < 0:
            return None
        value, _ = json.JSONDecoder().raw_decode(text, start + len(marker))
        return value

    def _show(self, show_id: str) -> dict[str, Any]:
        response = self._request("GET", f"{SHOW_CATALOGUE_URL}/{show_id}")
        if isinstance(response, list):
            response = response[0] if response else None
        if not isinstance(response, dict):
            raise ValueError("TEN show response was not an object")
        return response

    def _page_series(self, page_data: dict[str, Any]) -> list[Episode]:
        show = page_data.get("show")
        seasons = page_data.get("seasonList")
        if not isinstance(show, dict) or not isinstance(show.get("slug"), str) or not isinstance(seasons, list):
            raise ValueError("TEN title page did not include a season list")

        show_title = show.get("title")
        if not isinstance(show_title, str) or not show_title:
            raise ValueError("TEN title page did not include a show title")

        episodes: dict[str, Episode] = {}
        for season in seasons:
            if not isinstance(season, dict) or not isinstance(season.get("slug"), str):
                continue
            season_match = SEASON_SLUG_RE.match(season["slug"])
            season_number = season_match["number"] if season_match else None
            catalogue = self._request(
                "GET",
                f"{SHOW_CATALOGUE_URL}/{show['slug']}/episodes/{season['slug']}",
            )
            if not isinstance(catalogue, dict):
                raise ValueError("TEN season catalogue was not an object")
            for content in catalogue.get("content", []):
                if not isinstance(content, dict):
                    continue
                for component in content.get("components", []):
                    if not isinstance(component, dict) or component.get("title") != "Episodes":
                        continue
                    for slide in component.get("slides", []):
                        if not isinstance(slide, dict) or slide.get("contentType") != "video":
                            continue
                        video_id = slide.get("urlCode")
                        if isinstance(video_id, str) and video_id and video_id not in episodes:
                            episodes[video_id] = self._episode_from_card(slide, video_id, show_title, season_number)

        if not episodes:
            raise ValueError("TEN season catalogues did not include episodes")
        return list(episodes.values())

    def _episode_from_card(
        self, card: dict[str, Any], video_id: str, show_title: str, season_number: str | None
    ) -> Episode:
        link = card.get("cardLink")
        card_title = card.get("cardTitle")
        # A few links omit the "episode-<n>" segment; the card title then carries "Ep. <n>".
        match = EPISODE_LINK_RE.search(link) if isinstance(link, str) else None
        match = match or (EPISODE_TITLE_RE.search(card_title) if isinstance(card_title, str) else None)
        return Episode(
            id_=video_id,
            service=self.__class__,
            title=show_title,
            season=self._number(season_number, "season number"),
            number=self._number(match["number"] if match else None, "episode number"),
            name=(card_title.removeprefix(f"{show_title} - ") if isinstance(card_title, str) else "") or None,
            language=ORIGINAL_LANGUAGE,
            data={"id": video_id, "playbackApiEndpoint": f"{self.config['endpoints']['videos']}/playback/{video_id}"},
        )

    def _series(self, show: dict[str, Any]) -> list[Episode]:
        seasons = show.get("seasons")
        if not isinstance(seasons, list):
            raise ValueError("TEN show did not include seasons")

        episodes: list[Episode] = []
        for season in seasons:
            if not isinstance(season, dict):
                continue
            menu_items = season.get("menuItems")
            if not isinstance(menu_items, list) or not menu_items:
                continue
            menu = menu_items[0]
            if not isinstance(menu, dict) or str(menu.get("menuTitle", "")).lower() != "episodes":
                continue
            endpoint = menu.get("apiEndpoint")
            if not isinstance(endpoint, str) or not endpoint:
                continue
            result = self._request("GET", endpoint)
            if not isinstance(result, list):
                raise ValueError("TEN season response was not a list")
            episodes.extend(self._episode_from_data(item) for item in result if isinstance(item, dict))

        if not episodes:
            raise ValueError("TEN show did not include episodes")
        return episodes

    def _movie(self, show: dict[str, Any]) -> Movie:
        endpoint = next(
            (
                item.get("apiEndpoint")
                for season in show.get("seasons", [])
                if isinstance(season, dict)
                for item in season.get("menuItems", [])[:1]
                if isinstance(item, dict) and isinstance(item.get("apiEndpoint"), str)
            ),
            None,
        )
        if not endpoint:
            raise ValueError("TEN movie did not include a catalogue endpoint")
        response = self._request("GET", endpoint)
        if not isinstance(response, list) or not response or not isinstance(response[0], dict):
            raise ValueError("TEN movie response did not include a title")
        movie = response[0]
        return Movie(
            id_=movie.get("id"),
            service=self.__class__,
            name=movie.get("title"),
            year=movie.get("season"),
            language=ORIGINAL_LANGUAGE,
            data=movie,
        )

    def _episode(self, video_id: str) -> Episode:
        response = self._request("GET", f"{self.config['endpoints']['videos']}/{video_id}")
        if not isinstance(response, dict):
            raise ValueError("TEN episode response was not an object")
        return self._episode_from_data(response)

    def _episode_from_data(self, episode: dict[str, Any]) -> Episode:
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
            data=episode,
        )

    @staticmethod
    def _number(value: object, name: str) -> int:
        # Bad catalogue data must fail loudly here, not silently become S00/E00.
        if isinstance(value, bool):
            raise ValueError(f"TEN returned invalid {name}")
        if isinstance(value, int):
            # Negative ints must fail like the equivalent strings (isdigit
            # rejects "-1"): they produce invalid S-1/E-1 identifiers.
            if value < 0:
                raise ValueError(f"TEN returned invalid {name}")
            return value
        if isinstance(value, str) and value.isdigit():
            return int(value)
        raise ValueError(f"TEN returned invalid {name}")

    @staticmethod
    def _provider_url(url: str, name: str) -> str:
        parsed = urlsplit(url)
        if parsed.scheme != "https" or parsed.hostname != "10.com.au" or parsed.username or parsed.password:
            raise ValueError(f"TEN {name} URL must use HTTPS on 10.com.au")
        return url

    @staticmethod
    def _is_ad_segment(segment: Any) -> bool:
        return AD_HOST in (getattr(segment, "uri", None) or "")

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
        request_headers = dict(kwargs.pop("headers", {}))
        if self.access_token:
            request_headers["Authorization"] = f"Bearer {self.access_token}"
        response = self.session.request("GET", url, headers=request_headers, **kwargs)
        if getattr(self, "_authentication_recovery_pending", False) and 200 <= response.status_code < 300:
            self.observe_authentication(AuthenticationObservation(AuthenticationState.AUTHENTICATED, method="pairing"))
            self._authentication_recovery_pending = False
        if response.status_code == 401:
            self.observe_authentication(
                AuthenticationObservation(AuthenticationState.SESSION_REJECTED, method="pairing")
            )
            self._ensure_fresh_access_token(force=True)
            retry_headers = {
                **request_headers,
                "Authorization": f"Bearer {self.access_token}",
            }
            self._authentication_recovery_pending = True
            response = self.session.request("GET", url, headers=retry_headers, **kwargs)
            if 200 <= response.status_code < 300:
                self.observe_authentication(
                    AuthenticationObservation(AuthenticationState.AUTHENTICATED, method="pairing")
                )
                self._authentication_recovery_pending = False
            elif response.status_code == 401:
                self.observe_authentication(
                    AuthenticationObservation(AuthenticationState.SESSION_REJECTED, method="pairing")
                )
        return response
