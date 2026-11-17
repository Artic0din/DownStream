"""SBS On Demand service for watch and TV series URLs."""

from __future__ import annotations

import re
import time
from collections.abc import Generator
from contextlib import contextmanager
from http.cookiejar import Cookie
from http.cookiejar import CookieJar
from pathlib import Path
from typing import cast
from urllib.parse import urlsplit

import click
import requests
from langcodes import Language

from session_files import (
    SessionFileBusyError,
    ensure_outside_repository,
    ensure_user_active,
    ensure_user_present,
    exclusive_session_lock,
    publish_observation_unless_logged_in,
    read_private_json,
    write_private_json,
)

from unshackle.core.authentication import AuthenticationObservation, AuthenticationState
from unshackle.core.credential import Credential
from unshackle.core.manifests import HLS
from unshackle.core.search_result import SearchResult
from unshackle.core.service import Service
from unshackle.core.titles import Episode, Movie, Movies, Series, Title_T, Titles_T
from unshackle.core.tracks import Chapters, Subtitle, Tracks

from .pairing import (
    AUTH_HOST,
    REFRESH_COOKIE,
    REFRESH_COOKIE_DOMAINS,
    CookieState,
    DevicePairing,
    PairedSession,
)


JsonObject = dict[str, object]
TOKEN_EXPIRY_MARGIN = 60
SESSION_LOCK_TIMEOUT = 60.0
DEVICE_NAME = "Unshackle"


class TransientSessionError(ValueError):
    """The saved session could not be refreshed because SBS is temporarily unavailable."""


def require_object(value: object, name: str) -> JsonObject:
    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        raise ValueError(f"SBS returned invalid {name}")
    return cast(JsonObject, value)


def require_list(value: object, name: str) -> list[object]:
    if not isinstance(value, list):
        raise ValueError(f"SBS returned invalid {name}")
    return value


def require_string(value: object, name: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"SBS returned invalid {name}")
    return value


def require_int(value: object, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"SBS returned invalid {name}")
    return value


class SBS(Service):
    """Fetch SBS On Demand metadata and direct HLS tracks."""

    AUTH_METHODS = ("pairing",)
    ANONYMOUS_SEARCH = False
    GEOFENCE = ("AU",)
    WATCH_PATH = re.compile(r"^/ondemand/watch/(?P<id>\d+)/?$")
    SERIES_PATH = re.compile(r"^/ondemand/tv-series/(?P<slug>[a-z0-9]+(?:-[a-z0-9]+)*)/?$")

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
        self.access_token: str | None = None
        self._access_token_expires_at = 0
        super().__init__(ctx)

    @classmethod
    def parse_title_url(cls, title: str) -> tuple[str, str]:
        parsed = urlsplit(title)
        if parsed.scheme == "https" and parsed.hostname in {"sbs.com.au", "www.sbs.com.au"}:
            if match := cls.WATCH_PATH.fullmatch(parsed.path):
                return "watch", match.group("id")
            if match := cls.SERIES_PATH.fullmatch(parsed.path):
                return "series", match.group("slug")
        raise ValueError("Expected an SBS On Demand watch or TV series URL")

    def observe_authentication(self, observation: AuthenticationObservation) -> None:
        publish_observation_unless_logged_in(super().observe_authentication, self._input_bridge, observation)

    def authenticate(self, cookies: CookieJar | None = None, credential: Credential | None = None) -> None:
        super().authenticate(cookies, credential)
        self.observe_authentication(
            AuthenticationObservation(AuthenticationState.READY, available_methods=self.AUTH_METHODS)
        )
        self._ensure_fresh_access_token()
        self.observe_authentication(AuthenticationObservation(AuthenticationState.AUTHENTICATED, method="pairing"))

    def _ensure_fresh_access_token(self, *, force: bool = False) -> bool:
        had_access_token = self.access_token is not None
        if (
            not force
            and self.access_token is not None
            and self._access_token_expires_at > time.time() + TOKEN_EXPIRY_MARGIN
        ):
            return False
        session_path = self._session_path()
        with self._session_file_lock(session_path):
            state = self._read_session_state(session_path) if session_path.exists() else None
            if state is not None:
                self.observe_authentication(
                    AuthenticationObservation(AuthenticationState.SESSION_PRESENT, method="pairing")
                )
                self._install_cookies(require_list(state.get("cookies"), "session cookies"))
                access_token = require_string(state.get("access_token"), "session access token")
                expires_at = require_int(state.get("expires_at"), "session access token expiry")
                another_job_refreshed = force and self.access_token is not None and access_token != self.access_token
                if (not force or another_job_refreshed) and expires_at > time.time() + TOKEN_EXPIRY_MARGIN:
                    self.access_token = access_token
                    self._access_token_expires_at = expires_at
                    return had_access_token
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
                    refreshed = self._refresh_paired_session()
                except TransientSessionError:
                    if not force and expires_at > time.time():
                        self.access_token = access_token
                        self._access_token_expires_at = expires_at
                        return had_access_token
                    raise
                if refreshed is not None:
                    self._install_paired_session(refreshed)
                    write_private_json(session_path, self._paired_state(refreshed))
                    return had_access_token
                self.observe_authentication(
                    AuthenticationObservation(AuthenticationState.SESSION_REJECTED, method="pairing")
                )
            self._install_cookies([])
            if state is not None:
                self.observe_authentication(AuthenticationObservation(AuthenticationState.REPAIRING, method="pairing"))
            paired = self._pair_interactively()
            self._install_paired_session(paired)
            write_private_json(session_path, self._paired_state(paired))
            return had_access_token

    def _pair_interactively(self) -> PairedSession:
        ensure_user_present(self._input_bridge)
        pairing = DevicePairing(
            self.session,
            base_url=self._auth_base_url(),
            api_key=require_string(self.config.get("auth_api_key"), "TV API key"),
            device_name=DEVICE_NAME,
        )
        pairing.start()
        return self.wait_for_approval(
            f"Open {pairing.approval_url}, sign in, and enter SBS code {pairing.code}",
            pairing.poll,
            timeout=pairing.expires_in,
            interval=pairing.interval,
        )

    def _refresh_paired_session(self) -> PairedSession | None:
        previous_cookies = self._refresh_cookie_states()
        headers = {
            "accept-language": "en",
            "Content-Type": "application/json",
            "x-api-key": require_string(self.config.get("auth_api_key"), "TV API key"),
        }
        try:
            response = self.session.post(
                f"{self._auth_base_url()}refresh",
                headers=headers,
                json={"deviceName": DEVICE_NAME, "refreshTokenInBody": False},
                timeout=10,
            )
        except requests.RequestException:
            raise TransientSessionError("SBS session refresh request failed") from None
        if response.status_code in {400, 401, 403}:
            return None
        if response.status_code in {408, 425, 429} or response.status_code >= 500:
            raise TransientSessionError(f"SBS session refresh temporarily failed with HTTP {response.status_code}")
        if response.status_code != 200:
            raise ValueError(f"SBS session refresh failed with HTTP {response.status_code}")
        payload = require_object(response.json(), "session refresh")
        expires_in = require_int(payload.get("expiresIn"), "access token expiry")
        if expires_in < 1:
            raise ValueError("SBS returned invalid access token expiry")
        return PairedSession(
            access_token=require_string(payload.get("accessToken"), "access token"),
            id_token=require_string(payload.get("idToken"), "ID token"),
            expires_in=expires_in,
            cookies=self._refresh_cookie_states(previous_cookies),
        )

    def _auth_base_url(self) -> str:
        endpoints = require_object(self.config.get("endpoints"), "endpoint configuration")
        auth_url = self._https_url(endpoints.get("auth"), "authentication")
        parsed = urlsplit(auth_url)
        if parsed.hostname != AUTH_HOST or parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError("SBS authentication URL is invalid")
        return f"https://{AUTH_HOST}/"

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
            raise ValueError("Timed out waiting for the SBS session lock") from None

    def _check_session_wait_active(self) -> None:
        bridge = getattr(self, "_input_bridge", None)
        if bridge is not None:
            ensure_user_active(bridge)

    def _session_path(self) -> Path:
        configured_path = self.config.get("session_file")
        if not isinstance(configured_path, str) or not configured_path:
            raise ValueError("Configure services.SBS.session_file before pairing SBS")
        path = Path(configured_path).expanduser()
        ensure_outside_repository(path, "SBS session_file must be outside this repository")
        return path

    @staticmethod
    def _read_session_state(path: Path) -> JsonObject:
        try:
            state = read_private_json(path)
            if state is None:
                raise ValueError
            return require_object(state, "session file")
        except (OSError, TypeError, ValueError):
            raise ValueError("SBS session_file must be valid JSON in a private 0600 file") from None

    def _install_paired_session(self, paired: PairedSession) -> None:
        self._install_cookies(cast(list[object], paired.cookies))
        self.access_token = paired.access_token
        self._access_token_expires_at = int(time.time()) + paired.expires_in

    def _paired_state(self, paired: PairedSession) -> JsonObject:
        return {
            "access_token": paired.access_token,
            "cookies": paired.cookies,
            "expires_at": self._access_token_expires_at,
            "id_token": paired.id_token,
        }

    def _refresh_cookie_states(self, previous: list[CookieState] | None = None) -> list[CookieState]:
        cookies = [
            {
                "domain": cookie.domain,
                "domain_specified": cookie.domain_specified,
                "expires": cookie.expires,
                "name": cookie.name,
                "path": cookie.path,
                "secure": cookie.secure,
                "value": cookie.value,
            }
            for cookie in self.session.cookies
            if cookie.name == REFRESH_COOKIE and cookie.domain.lstrip(".").lower() in REFRESH_COOKIE_DOMAINS
        ]
        if len(cookies) == 1:
            return cookies
        rotated = [cookie for cookie in cookies if previous is not None and cookie not in previous]
        if len(rotated) == 1:
            return rotated
        raise ValueError("SBS refresh did not return one domain-scoped refresh cookie")

    def _install_cookies(self, values: list[object]) -> None:
        for cookie in tuple(self.session.cookies):
            if cookie.name == REFRESH_COOKIE and cookie.domain.lstrip(".").lower() in REFRESH_COOKIE_DOMAINS:
                self.session.cookies.clear(cookie.domain, cookie.path, cookie.name)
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
            self.session.cookies.set_cookie(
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

    def search(self) -> Generator[SearchResult, None, None]:
        # Unshacklarr's "Find it on SBS" button: the SBS On Demand web app's own content-search
        # index (its public x-api-key ships in the site's JS, so no login is needed). Only
        # TV_SERIES items map to URLs this service can list titles for today — movies, one-off
        # programs and news series live on paths the constructor does not support yet.
        endpoints = require_object(self.config.get("endpoints"), "endpoint configuration")
        search_url = require_string(endpoints.get("search"), "search endpoint")
        api_key = require_string(self.config.get("search_api_key"), "search API key")
        seen: set[str] = set()
        seen_cursors: set[str] = set()
        cursor: str | None = None
        while True:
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
            for raw_item in require_list(payload.get("items", []), "search items"):
                result = self._search_result(require_object(raw_item, "search item"))
                if result is None or result.url is None or result.url in seen:
                    continue
                seen.add(result.url)
                yield result
            meta = require_object(payload.get("meta", {}), "search metadata")
            next_cursor = meta.get("nextCursor")
            # Any repeated cursor ends pagination, not just a consecutive repeat:
            # an upstream cycle (A → B → A) would otherwise page forever.
            if not isinstance(next_cursor, str) or not next_cursor or next_cursor in seen_cursors:
                break
            seen_cursors.add(next_cursor)
            cursor = next_cursor

    def _search_result(self, item: JsonObject) -> SearchResult | None:
        # Only TV_SERIES items map to URLs this service can list titles for today — movies,
        # one-off programs and news series live on paths the constructor does not support yet.
        if item.get("entityType") != "TV_SERIES":
            return None
        title = item.get("title")
        slug = item.get("slug")
        if not isinstance(title, str) or not title or not isinstance(slug, str) or not slug:
            return None
        url = f"https://www.sbs.com.au/ondemand/tv-series/{slug}"
        try:
            self.parse_title_url(url)
        except ValueError:
            return None
        description = item.get("description")
        seasons = item.get("seasonCount")
        label = None
        if isinstance(seasons, int) and not isinstance(seasons, bool) and seasons > 0:
            label = f"{seasons} season" if seasons == 1 else f"{seasons} seasons"
        return SearchResult(
            id_=url,
            title=title,
            description=description if isinstance(description, str) else None,
            label=label,
            url=url,
        )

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
                    )
                ]
            )

        if entity_type == "MOVIE":
            return Movies([Movie(id_=self.title_id, service=self.__class__, name=title, language=language)])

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
        response.raise_for_status()
        catalogue = require_object(response.json(), "series catalogue")
        if require_string(catalogue.get("entityType"), "entity type") != "TV_SERIES":
            raise ValueError("SBS returned an invalid TV series catalogue")

        series_title = require_string(catalogue.get("title"), "series title")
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
                    )
                )

        if not episodes:
            raise ValueError("SBS returned no episodes")
        return Series(episodes)

    def get_tracks(self, title: Title_T) -> Tracks:
        stream = self._request_stream(str(title.id))
        providers = require_list(stream.get("streamProviders"), "stream providers")
        provider = next(
            (
                parsed
                for raw_provider in providers
                if (parsed := require_object(raw_provider, "stream provider")).get("type") == "AES_HLS"
            ),
            None,
        )
        if provider is None:
            raise ValueError("SBS returned no direct HLS stream")

        manifest_url = self._https_url(provider.get("url"), "manifest")
        tracks = HLS.from_url(manifest_url, session=self.session).to_tracks(language=title.language or "unk")

        for raw_track in require_list(provider.get("textTracks"), "text tracks"):
            text_track = require_object(raw_track, "text track")
            url = self._https_url(text_track.get("url"), "text track")
            track_format = require_string(text_track.get("format"), "text track format").lower()
            codec_name = track_format.removeprefix("text/").replace("webvtt", "vtt")
            tracks.add(
                Subtitle(
                    url=url,
                    language=require_string(text_track.get("lang"), "text track language"),
                    codec=Subtitle.Codec.from_mime(codec_name),
                    cc=text_track.get("type") == "CAPTION",
                ),
                warn_only=True,
            )

        return tracks

    def get_chapters(self, title: Title_T) -> Chapters:
        return Chapters()

    def _request_stream(self, mpx_media_id: str) -> JsonObject:
        if stream := self._streams.get(mpx_media_id):
            return stream

        endpoints = require_object(self.config.get("endpoints"), "endpoint configuration")
        playback_url = self._https_url(endpoints.get("playback"), "playback").format(id=mpx_media_id)
        authentication_rejected = False
        recovery_pending = getattr(self, "_authentication_recovery_pending", False)
        for force_refresh in (False, True):
            session_recovered = self._ensure_fresh_access_token(force=force_refresh)
            recovery_pending = recovery_pending or session_recovered
            self._authentication_recovery_pending = recovery_pending
            response = self.session.post(
                playback_url,
                headers={"Accept-Language": "en", "Authorization": f"Bearer {self.access_token}"},
                json={
                    "deviceClass": "web",
                    "advertising": {"headerBidding": True, "sbsTargetingOptOut": True},
                    "streamOptions": {"audio": "demuxed"},
                    "streamProviders": ["AES_HLS"],
                },
            )
            if response.status_code == 401:
                authentication_rejected = True
                self.observe_authentication(
                    AuthenticationObservation(AuthenticationState.SESSION_REJECTED, method="pairing")
                )
            if response.status_code != 401:
                if (authentication_rejected or recovery_pending) and 200 <= response.status_code < 300:
                    self.observe_authentication(
                        AuthenticationObservation(AuthenticationState.AUTHENTICATED, method="pairing")
                    )
                    self._authentication_recovery_pending = False
                break
        response.raise_for_status()
        stream = require_object(response.json(), "playback response")
        self._streams[mpx_media_id] = stream
        return stream

    @staticmethod
    def _https_url(value: object, name: str) -> str:
        url = require_string(value, f"{name} URL")
        if urlsplit(url).scheme != "https":
            raise ValueError(f"SBS {name} URL must use HTTPS")
        return url
