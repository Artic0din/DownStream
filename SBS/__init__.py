"""SBS On Demand service for watch and TV series URLs."""

from __future__ import annotations

import re
from collections.abc import Generator
from http.cookiejar import CookieJar
from typing import cast
from urllib.parse import urlsplit

import click

from unshackle.core.credential import Credential
from unshackle.core.manifests import HLS
from unshackle.core.search_result import SearchResult
from unshackle.core.service import Service
from unshackle.core.titles import Episode, Movie, Movies, Series, Title_T, Titles_T
from unshackle.core.tracks import Chapters, Subtitle, Tracks


JsonObject = dict[str, object]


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

    AUTH_METHODS = ("credentials",)
    ANONYMOUS_SEARCH = True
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

    def authenticate(self, cookies: CookieJar | None = None, credential: Credential | None = None) -> None:
        super().authenticate(cookies, credential)
        if credential is None:
            raise click.ClickException("SBS credentials are required")

        endpoints = require_object(self.config.get("endpoints"), "endpoint configuration")
        auth_url = self._https_url(endpoints.get("auth"), "authentication")
        response = self.session.post(
            auth_url,
            json={"email": credential.username, "password": credential.password},
        )
        response.raise_for_status()
        payload = require_object(response.json(), "authentication response")
        self.access_token = require_string(payload.get("accessToken"), "access token")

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
                        language="en",
                    )
                ]
            )

        if entity_type == "MOVIE":
            return Movies([Movie(id_=self.title_id, service=self.__class__, name=title, language="en")])

        raise ValueError(f"SBS returned unsupported entity type {entity_type}")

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
                        language="en",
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
        tracks = HLS.from_url(manifest_url, session=self.session).to_tracks(language=title.language or "und")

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
