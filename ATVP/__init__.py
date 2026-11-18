"""Apple TV+ service for show, movie, and episode IDs or URLs."""

from __future__ import annotations

import base64
import json
import re
from collections.abc import Callable, Generator
from datetime import datetime
from http.cookiejar import CookieJar
from typing import NoReturn, TypedDict, cast
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

import click
import m3u8
from langcodes import Language

from unshackle.core.constants import AnyTrack
from unshackle.core.authentication import AuthenticationObservation, AuthenticationState
from unshackle.core.credential import Credential
from unshackle.core.manifests import HLS
from unshackle.core.search_result import SearchResult
from unshackle.core.service import Service
from unshackle.core.titles import Episode, Movie, Movies, Series, Title_T, Titles_T
from unshackle.core.tracks import Audio, Chapters, Subtitle, Tracks, Video

import retry_log_filter  # noqa: F401
from session_files import publish_observation_unless_logged_in


JsonObject = dict[str, object]
MELBOURNE = ZoneInfo("Australia/Melbourne")


class PlaybackData(TypedDict):
    licence_url: str
    key_parameters: JsonObject


def require_object(value: object, name: str) -> JsonObject:
    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        raise ValueError(f"Apple TV+ returned invalid {name}")
    return cast(JsonObject, value)


def require_list(value: object, name: str) -> list[object]:
    if not isinstance(value, list):
        raise ValueError(f"Apple TV+ returned invalid {name}")
    return value


def require_string(value: object, name: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"Apple TV+ returned invalid {name}")
    return value


class ATVP(Service):
    """Fetch Apple TV+ metadata, HLS tracks, and PlayReady licences."""

    AUTH_METHODS = ("cookies",)
    ANONYMOUS_SEARCH = True
    PAGE_SIZE = 10
    TITLE_RE = re.compile(r"umc\.cmc\.[a-z0-9-]+", re.IGNORECASE)
    SERVER_DATA_RE = re.compile(
        r'<script[^>]*id=["\']serialized-server-data["\'][^>]*>(.*?)</script>',
        re.DOTALL,
    )
    # A strict pattern, because urlsplit and requests disagree on the host of a URL containing a backslash.
    APPLE_HOST_RE = re.compile(r"(?:[a-z0-9-]+\.)*apple\.com")
    PLAYREADY_FORMATS = (
        "com.microsoft.playready",
        "urn:uuid:9a04f079-9840-4286-ab92-e65be0885f95",
    )

    @staticmethod
    @click.command(name="ATVP", short_help="https://tv.apple.com", help=__doc__)
    @click.argument("title", type=str)
    @click.pass_context
    def cli(ctx: click.Context, title: str) -> ATVP:
        return ATVP(ctx, title)

    def __init__(self, ctx: click.Context, title: str) -> None:
        self.title = title
        try:
            self.title_id = self.parse_title(title)
        except ValueError:
            parsed = urlsplit(title)
            if parsed.netloc or title.lower().startswith(("http://", "https://")):
                raise
            # Bare free text is kept for search(); get_titles fails closed on it.
            self.title_id = title
        self.api_base = ""
        self.api_params: dict[str, str] = {}
        self._developer_token = ""
        self._user_token = ""
        self._held_account_headers: dict[str, str] | None = None
        self._playback: dict[str, PlaybackData] = {}
        super().__init__(ctx)

    @classmethod
    def parse_title(cls, title: str) -> str:
        if cls.TITLE_RE.fullmatch(title):
            return title

        parsed = urlsplit(title)
        match = cls.TITLE_RE.fullmatch(parsed.path.rstrip("/").rsplit("/", 1)[-1])
        if (
            parsed.scheme != "https"
            or parsed.hostname != "tv.apple.com"
            or not re.fullmatch(r"/(?:[a-z]{2}/)?(?:show|movie|episode)/[^/]+/[^/]+/?", parsed.path, re.IGNORECASE)
            or not match
        ):
            raise ValueError("Expected an Apple TV+ show, movie, or episode ID or URL")
        return match.group(0)

    @staticmethod
    def https_url(value: object, name: str) -> str:
        url = require_string(value, f"{name} URL")
        parsed = urlsplit(url)
        if parsed.scheme != "https" or not parsed.hostname:
            raise ValueError(f"Apple TV+ {name} URL must use HTTPS")
        return url

    def _credentials(self, url: str) -> dict[str, str]:
        parsed = urlsplit(url)
        if (
            parsed.scheme != "https"
            or parsed.username
            or parsed.password
            or not self.APPLE_HOST_RE.fullmatch(parsed.hostname or "")
        ):
            raise ValueError("Apple TV+ credentials are only sent over HTTPS to apple.com hosts")
        return {"Authorization": f"Bearer {self._developer_token}", "media-user-token": self._user_token}

    def _endpoint(self, name: str, **values: str) -> str:
        endpoints = require_object(self.config.get("endpoints"), "endpoint configuration")
        template = require_string(endpoints.get(name), f"{name} endpoint")
        return self.https_url(template.format(**values), name)

    def _cookie(self, name: str) -> str:
        values = [
            cookie.value
            for cookie in self.session.cookies
            if cookie.name == name and self.APPLE_HOST_RE.fullmatch(cookie.domain.lower().lstrip("."))
        ]
        if not values:
            raise ValueError(f"Apple TV+ cookies must include {name}")
        return values[0]

    def _apple_https(self, url: str) -> bool:
        parsed = urlsplit(url)
        return parsed.scheme == "https" and bool(self.APPLE_HOST_RE.fullmatch(parsed.hostname or ""))

    def _hold_account_header(self, headers: object, name: str, expected: str) -> str | None:
        """Remove one ATVP credential from a request that is not HTTPS to apple.com."""
        if not expected:
            return None
        value = headers.get(name) if hasattr(headers, "get") else None
        if value != expected:
            return None
        del headers[name]
        return value

    def _apply_account_token(self, request: object, *, redirect_hop: bool) -> None:
        """Keep ATVP credentials on HTTPS apple.com requests, including a redirect that returns there.

        `requests` drops `Authorization` when the host changes and leaves `media-user-token`.
        It also sends that header, and the account cookie, to an `http://` URL on an Apple
        host. Credentials that are not this account's are left alone. A redirect back to
        HTTPS apple.com gets the held values again; `requests` rebuilds the cookie itself.
        """
        headers = getattr(request, "headers", None)
        url = getattr(request, "url", "") or ""
        if headers is None:
            return
        if self._apple_https(url):
            held = self._held_account_headers if redirect_hop else None
            if held:
                for name, value in held.items():
                    if name not in headers:
                        headers[name] = value
                self._held_account_headers = None
            return

        held_now: dict[str, str] = {}
        authorization = self._hold_account_header(headers, "Authorization", f"Bearer {self._developer_token}")
        token = self._hold_account_header(headers, "media-user-token", self._user_token)
        if authorization is not None:
            held_now["Authorization"] = authorization
        if token is not None:
            held_now["media-user-token"] = token
        cookie = headers.get("Cookie") if hasattr(headers, "get") else None
        if isinstance(cookie, str) and "media-user-token=" in cookie:
            kept = [
                part.strip()
                for part in cookie.split(";")
                if part.strip() and not part.strip().startswith("media-user-token=")
            ]
            if kept:
                headers["Cookie"] = "; ".join(kept)
            else:
                del headers["Cookie"]
        if held_now:
            self._held_account_headers = held_now

    def _guard_account_token(self) -> None:
        send = getattr(self.session, "send", None)
        if not callable(send) or getattr(self.session, "_atvp_token_guard", False):
            return
        guarded_send: Callable[..., object] = send

        def guarded(request: object, **kwargs: object) -> object:
            # A redirect follow-up is the only send() with allow_redirects left false.
            redirect_hop = kwargs.get("allow_redirects", True) is False
            if not redirect_hop:
                self._held_account_headers = None
            self._apply_account_token(request, redirect_hop=redirect_hop)
            return guarded_send(request, **kwargs)

        self._held_account_headers = None
        self.session.send = guarded  # type: ignore[method-assign]
        self.session._atvp_token_guard = True  # type: ignore[attr-defined]

    def observe_authentication(self, observation: AuthenticationObservation) -> None:
        publish_observation_unless_logged_in(super().observe_authentication, self._input_bridge, observation)

    def authenticate(self, cookies: CookieJar | None = None, credential: Credential | None = None) -> None:
        super().authenticate(cookies, credential)
        self.observe_authentication(
            AuthenticationObservation(AuthenticationState.READY, available_methods=self.AUTH_METHODS)
        )
        country = self._cookie("itua").lower()
        self._user_token = self._cookie("media-user-token")
        self.observe_authentication(AuthenticationObservation(AuthenticationState.SESSION_PRESENT, method="cookies"))
        self._guard_account_token()
        self._load_web_config(country, cookie_session=True)

    def _load_web_config(self, country: str, *, cookie_session: bool = False) -> None:
        """Fetch the public web configuration: API base, request parameters, developer token."""
        home_url = self._endpoint("home", country=country)
        response = self.session.get(home_url)
        # Anonymous search shares this loader, so only the cookie-authenticated call can mean a rejected session.
        if cookie_session and response.status_code == 401:
            self._reject_session()
        response.raise_for_status()

        match = self.SERVER_DATA_RE.search(response.text)
        if not match:
            raise ValueError("Apple TV+ page did not include web configuration")
        try:
            server_data = require_object(json.loads(match.group(1)), "web configuration")
        except json.JSONDecodeError as error:
            raise ValueError("Apple TV+ returned invalid web configuration JSON") from error

        entries = require_list(server_data.get("data"), "web configuration entries")
        if not entries:
            raise ValueError("Apple TV+ returned no web configuration entries")
        data = require_object(require_object(entries[0], "web configuration entry").get("data"), "web configuration")
        configure = require_object(data.get("configureParams"), "configure parameters")
        configuration = require_object(data.get("configuration"), "application configuration")
        application = require_object(configuration.get("applicationProps"), "application properties")
        parameter_maps = require_object(application.get("requiredParamsMap"), "required parameter maps")
        default_parameters = require_object(parameter_maps.get("Default"), "default parameters")
        if not all(isinstance(key, str) and isinstance(value, str) for key, value in default_parameters.items()):
            raise ValueError("Apple TV+ returned invalid default parameters")

        self.api_base = self.https_url(configure.get("baseUrl"), "API base")
        self.api_params = cast(dict[str, str], default_parameters)
        self._developer_token = require_string(configure.get("developerToken"), "developer token")
        self.session.headers.update(
            {
                "Origin": "https://tv.apple.com",
                "Referer": f"{home_url}/",
            }
        )

    def search(self) -> Generator[SearchResult, None, None]:
        if not self.api_base:
            # ANONYMOUS_SEARCH means the core loads no cookies, so there is no account storefront.
            self._load_web_config("au")
        url = self._endpoint("search", api=self.api_base)
        headers = {name: value for name, value in self._credentials(url).items() if value}
        response = self.session.get(
            url,
            headers=headers,
            params={**self.api_params, "searchTerm": self.title, "topResultsOnly": "true"},
        )
        response.raise_for_status()
        canvas = require_object(
            require_object(require_object(response.json(), "search response").get("data"), "search data").get("canvas"),
            "search canvas",
        )

        seen: set[str] = set()
        for raw_shelf in require_list(canvas.get("shelves") or [], "search shelves"):
            shelf = require_object(raw_shelf, "search shelf")
            for raw_item in require_list(shelf.get("items") or [], "search shelf items"):
                item = require_object(raw_item, "search result")
                if item.get("type") not in ("Show", "Movie"):
                    continue
                # The store-wide index also returns rent/buy titles (no subscription
                # entitlement, so get_tracks would refuse them); Apple TV+ titles are
                # the only ones flagged as Apple originals.
                if item.get("isAppleOriginal") is not True:
                    continue
                title_id = require_string(item.get("id"), "search result ID")
                if not self.TITLE_RE.fullmatch(title_id) or title_id in seen:
                    continue
                result_url = item.get("url")
                if not isinstance(result_url, str):
                    continue
                try:
                    if self.parse_title(result_url) != title_id:
                        continue
                except ValueError:
                    continue
                seen.add(title_id)
                year = self._year(item)
                yield SearchResult(
                    id_=title_id,
                    title=require_string(item.get("title"), "search result title"),
                    label=str(year) if year is not None else None,
                    url=result_url,
                )

    def _reject_session(self) -> NoReturn:
        self.observe_authentication(AuthenticationObservation(AuthenticationState.SESSION_REJECTED, method="cookies"))
        raise RuntimeError("ATVP: Apple TV+ rejected the session; export Apple TV+ cookies again")

    def _content(self, kind: str) -> JsonObject | None:
        url = self._endpoint(kind, api=self.api_base, id=self.title_id)
        response = self.session.get(url, headers=self._credentials(url), params=self.api_params)
        if response.status_code == 404:
            return None
        if response.status_code == 401:
            self._reject_session()
        response.raise_for_status()
        data = require_object(require_object(response.json(), f"{kind} response").get("data"), f"{kind} data")
        content = require_object(data.get("content"), f"{kind} content")
        returned_id = require_string(content.get("id"), f"{kind} identity")
        if returned_id != self.title_id:
            raise ValueError(f"Apple TV+ returned {returned_id} instead of {self.title_id}")
        self.observe_authentication(AuthenticationObservation(AuthenticationState.AUTHENTICATED, method="cookies"))
        return content

    @staticmethod
    def _language(content: JsonObject) -> Language:
        languages = require_list(content.get("originalSpokenLanguages"), "spoken languages")
        if not languages:
            raise ValueError("Apple TV+ returned no spoken language")
        locale = require_string(require_object(languages[0], "spoken language").get("locale"), "spoken language locale")
        return Language.get(locale)

    @staticmethod
    def _year(content: JsonObject) -> int | None:
        release_date = content.get("releaseDate")
        if release_date is None:
            return None
        if not isinstance(release_date, (int, float)):
            raise ValueError("Apple TV+ returned invalid release date")
        return datetime.fromtimestamp(release_date / 1000, tz=MELBOURNE).year

    @staticmethod
    def _description(content: JsonObject) -> str | None:
        description = content.get("description")
        if description is not None and not isinstance(description, str):
            raise ValueError("Apple TV+ returned invalid description")
        return description

    def get_titles(self) -> Titles_T:
        if not self.TITLE_RE.fullmatch(self.title_id):
            raise ValueError(
                f"Apple TV+ titles must be a show, movie, or episode ID or URL, not a search query: {self.title_id!r}"
            )
        show = self._content("show")
        if show is not None:
            return Series(self._episodes(show))

        movie = self._content("movie")
        if movie is not None:
            if movie.get("type") != "Movie":
                raise ValueError("Apple TV+ returned invalid movie type")
            return Movies(
                [
                    Movie(
                        id_=self.title_id,
                        service=self.__class__,
                        name=require_string(movie.get("title"), "movie title"),
                        year=self._year(movie),
                        language=self._language(movie),
                        data=movie,
                        description=self._description(movie),
                    )
                ]
            )

        episode = self._content("episode")
        if episode is None:
            raise ValueError(f"Apple TV+ title {self.title_id!r} was not found")
        if episode.get("type") != "Episode":
            raise ValueError("Apple TV+ returned invalid episode type")
        return Series([self._episode(episode)])

    def _episodes(self, show: JsonObject) -> list[Episode]:
        if show.get("type") != "Show":
            raise ValueError("Apple TV+ returned invalid show type")
        url = self._endpoint("episodes", api=self.api_base, id=self.title_id)
        episodes: list[Episode] = []
        total = self.PAGE_SIZE
        offset = 0
        while offset < total:
            params = {
                **self.api_params,
                "nextToken": f"{offset}:{self.PAGE_SIZE}",
                "includeSeasonSummary": "false",
                "selectedSeasonEpisodesOnly": "false",
            }
            response = self.session.get(url, headers=self._credentials(url), params=params)
            if response.status_code == 401:
                self._reject_session()
            response.raise_for_status()
            data = require_object(require_object(response.json(), "episodes response").get("data"), "episodes data")
            returned_total = data.get("totalEpisodeCount")
            if not isinstance(returned_total, int) or returned_total < 1:
                raise ValueError("Apple TV+ returned invalid episode count")
            total = returned_total
            page = require_list(data.get("episodes"), "episodes")
            if not page:
                break
            for raw_episode in page:
                episode = require_object(raw_episode, "episode")
                if require_string(episode.get("showId"), "episode show identity") != self.title_id:
                    raise ValueError("Apple TV+ returned an episode from another show")
                episodes.append(self._episode(episode))
            offset += self.PAGE_SIZE
        if len(episodes) != total:
            raise ValueError(f"Apple TV+ returned {len(episodes)} of {total} episodes")
        return episodes

    def _episode(self, payload: JsonObject) -> Episode:
        season = payload.get("seasonNumber")
        number = payload.get("episodeNumber")
        if not isinstance(season, int) or not isinstance(number, int):
            raise ValueError("Apple TV+ returned invalid episode numbering")
        return Episode(
            id_=require_string(payload.get("id"), "episode identity"),
            service=self.__class__,
            title=require_string(payload.get("showTitle"), "show title"),
            season=season,
            number=number,
            name=require_string(payload.get("title"), "episode title"),
            year=self._year(payload),
            language=self._language(payload),
            data=payload,
            description=self._description(payload),
        )

    def get_tracks(self, title: Title_T) -> Tracks:
        title_id = str(title.id)
        url = self._endpoint("playables", api=self.api_base, id=title_id)
        response = self.session.get(url, headers=self._credentials(url), params=self.api_params)
        if response.status_code == 401:
            self._reject_session()
        response.raise_for_status()
        data = require_object(require_object(response.json(), "playables response").get("data"), "playables data")
        playables = [require_object(value, "playable") for value in require_list(data.get("playables"), "playables")]
        playable = next((value for value in playables if value.get("canonicalId") == title_id), None)
        if playable is None:
            raise ValueError(f"Apple TV+ returned no playable for {title_id}")
        if playable.get("isEntitledToPlay") is not True:
            raise RuntimeError("Apple TV+ account is not entitled to play this title")
        self.observe_authentication(AuthenticationObservation(AuthenticationState.AUTHENTICATED, method="cookies"))

        assets = require_object(playable.get("assets"), "playable assets")
        manifest_url = self.https_url(assets.get("hlsUrl"), "HLS manifest")
        self._playback[title_id] = {
            "licence_url": self.https_url(assets.get("fpsKeyServerUrl"), "PlayReady licence"),
            "key_parameters": require_object(assets.get("fpsKeyServerQueryParameters"), "licence parameters"),
        }
        tracks = HLS.from_url(url=manifest_url, session=self.session).to_tracks(language=title.language)
        return Tracks(self._prefer_apple_cdn(tracks), manifest_url=tracks.manifest_url)

    @classmethod
    def _prefer_apple_cdn(cls, tracks: Tracks) -> list[AnyTrack]:
        """Keep the Apple-CDN members of each set of interchangeable alternates.

        Apple's manifests repeat some renditions with `cdn=vod-ap-*` and
        `cdn=vod-ak-*` URLs. The preference applies only within a group of
        alternates of the same type and identity; a track with no Apple-CDN
        counterpart (an untagged subtitle or audio track, a unique variant)
        is always kept.
        """
        groups: dict[tuple[object, ...], list[AnyTrack]] = {}
        for track in tracks:
            groups.setdefault(cls._alternate_key(track), []).append(track)
        kept: list[AnyTrack] = []
        for group in groups.values():
            apple = [track for track in group if cls._uses_apple_cdn(track)]
            chosen = set(map(id, apple or group))
            kept.extend(track for track in group if id(track) in chosen)
        return kept

    @classmethod
    def _alternate_key(cls, track: AnyTrack) -> tuple[object, ...]:
        """Identity shared by CDN alternates of one rendition."""
        if isinstance(track, Video):
            return (Video, track.codec, track.range, track.bitrate, track.width, track.height, track.fps, track.name)
        if isinstance(track, Audio):
            return (
                Audio,
                track.language,
                track.codec,
                track.bitrate,
                track.channels,
                track.joc,
                track.descriptive,
                track.name,
                cls._rendition_name(track),
            )
        if isinstance(track, Subtitle):
            return (
                Subtitle,
                track.language,
                track.codec,
                track.cc,
                track.sdh,
                track.forced,
                track.name,
                cls._rendition_name(track),
            )
        raise TypeError(f"Apple TV+ returned an unexpected track type: {type(track).__name__}")

    @staticmethod
    def _rendition_name(track: AnyTrack) -> str | None:
        """The rendition's NAME in the HLS master, which the parser keeps in track.data."""
        media = track.data.get("hls", {}).get("media")
        return getattr(media, "name", None)

    @staticmethod
    def _track_url(track: AnyTrack) -> str:
        value = track.url
        if isinstance(value, list):
            if not value:
                raise ValueError("Apple TV+ returned an empty track URL list")
            value = value[0]
        return require_string(value, "track URL")

    @classmethod
    def _uses_apple_cdn(cls, track: AnyTrack) -> bool:
        values = parse_qs(urlsplit(cls._track_url(track)).query).get("cdn", [])
        return bool(values and values[0].startswith("vod-ap-"))

    def _playready_uri(self, track: AnyTrack) -> str:
        response = self.session.get(self._track_url(track))
        response.raise_for_status()
        playlist = m3u8.loads(response.text, uri=response.url)
        for key in [*(playlist.session_keys or []), *(playlist.keys or [])]:
            if key and key.keyformat and key.keyformat.lower() in self.PLAYREADY_FORMATS:
                uri = require_string(key.uri, "PlayReady PSSH")
                if not uri.startswith("data:text/plain") or ";base64," not in uri:
                    raise ValueError("Apple TV+ returned an invalid PlayReady PSSH URI")
                return uri
        raise ValueError("Apple TV+ media playlist did not contain PlayReady data")

    def get_playready_license(self, *, challenge: bytes | str, title: Title_T, track: AnyTrack) -> str:
        playback = self._playback.get(str(title.id))
        if playback is None:
            raise RuntimeError("Apple TV+ playback data is unavailable for this title")
        parameters = playback["key_parameters"]
        adam_id = parameters.get("adamId")
        service_id = parameters.get("svcId")
        if not isinstance(adam_id, (str, int)) or not isinstance(service_id, (str, int)):
            raise ValueError("Apple TV+ returned invalid PlayReady licence parameters")
        challenge_bytes = challenge.encode() if isinstance(challenge, str) else challenge
        response = self.session.post(
            playback["licence_url"],
            headers=self._credentials(playback["licence_url"]),
            json={
                "streaming-request": {
                    "version": 1,
                    "streaming-keys": [
                        {
                            "challenge": base64.b64encode(challenge_bytes).decode("ascii"),
                            "key-system": "com.microsoft.playready",
                            "uri": self._playready_uri(track),
                            "id": 0,
                            "lease-action": "start",
                            "adamId": adam_id,
                            "isExternal": True,
                            "svcId": service_id,
                        }
                    ],
                }
            },
        )
        response.raise_for_status()
        payload = require_object(response.json(), "PlayReady licence response")
        streaming_response = require_object(payload.get("streaming-response"), "streaming response")
        keys = require_list(streaming_response.get("streaming-keys"), "streaming keys")
        if not keys:
            raise ValueError("Apple TV+ returned no PlayReady licence")
        return require_string(require_object(keys[0], "streaming key").get("license"), "PlayReady licence")

    def get_chapters(self, title: Title_T) -> Chapters:
        return Chapters()
