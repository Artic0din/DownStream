from __future__ import annotations

import base64
import json
import os
import re
from collections.abc import Generator
from datetime import datetime, timezone
from http.cookiejar import CookieJar
from typing import Any
from urllib.parse import urlsplit

import click
from requests import HTTPError, RequestException

from unshackle.core.credential import Credential
from unshackle.core.manifests import HLS
from unshackle.core.search_result import SearchResult
from unshackle.core.service import Service
from unshackle.core.titles import Episode, Movie, Movies, Series, Title_T, Titles_T
from unshackle.core.tracks import Chapters, Tracks

ORIGINAL_LANGUAGE = "en"
AD_HOST = "redirector.googlevideo.com"
SHOW_CATALOGUE_URL = "https://10.com.au/api/shows"
SEARCH_URL = "https://10.com.au/search"
REQUEST_TIMEOUT = 30


class TEN(Service):
    GEOFENCE = ("au",)
    AUTH_METHODS = ("credentials",)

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

    def __init__(self, ctx: click.Context, title: str) -> None:
        self.title = title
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
        if not credential:
            raise ValueError("TEN requires credentials")

        cache = self.cache.get(f"tokens_{credential.sha1}")
        if cache and not cache.expired:
            tokens = cache.data
        elif cache and cache.expired:
            try:
                refreshed = self._refresh_tokens(cache.data)
                tokens = {**cache.data, **refreshed}
            except (RequestException, PermissionError):
                tokens = self._login(credential)
            self._cache_tokens(cache, tokens)
        else:
            tokens = self._login(credential)
            self._cache_tokens(cache, tokens)

        self.access_token = self._access_token(tokens)

    @staticmethod
    def _cache_tokens(cache: Any, tokens: dict[str, Any]) -> None:
        cache.set(tokens, expiration=tokens.get("expiresIn"))
        # The cached access/refresh tokens are live session secrets; core's
        # Cacher writes 0644, so tighten it to the repo's 0600 secret-file rule.
        # Never leave the secrets behind at the weaker mode: a later run would
        # restore them without noticing.
        try:
            os.chmod(cache.path, 0o600)
        except OSError:
            cache.path.unlink(missing_ok=True)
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
            isinstance(video, dict)
            and isinstance(video.get("showUrlCode"), str)
            and bool(video["showUrlCode"])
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
        if not seen_urls:
            raise ValueError("TEN search metadata did not include any usable results")

    def get_tracks(self, title: Title_T) -> Tracks:
        playback_url = title.data.get("playbackApiEndpoint")
        if not isinstance(playback_url, str) or not playback_url:
            raise ValueError("TEN title did not provide a playback URL")
        playback_url = self._provider_url(playback_url, "playback")

        response = self.session.get(
            playback_url,
            headers={"Authorization": f"Bearer {self.access_token}"},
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

    def _refresh_tokens(self, cached: object) -> dict[str, Any]:
        if not isinstance(cached, dict):
            raise PermissionError("TEN cached authentication data is invalid")
        access_token = cached.get("accessToken")
        refresh_token = cached.get("refreshToken")
        if not isinstance(access_token, str) or not isinstance(refresh_token, str):
            raise PermissionError("TEN cached authentication data cannot be refreshed")

        tokens = self._request(
            "POST",
            self.config["endpoints"]["refresh"],
            json={"accessToken": access_token, "refreshToken": refresh_token},
        )
        self._access_token(tokens)
        return tokens

    def _login(self, credential: Credential) -> dict[str, Any]:
        login = self._request(
            "POST",
            self.config["endpoints"]["auth"],
            headers={"X-Network-Ten-Auth": self._auth_header()},
            json={"email": credential.username, "password": credential.password},
        )
        if not isinstance(login, dict) or not isinstance(login.get("jwt"), dict):
            raise PermissionError("TEN login did not return authentication data")
        tokens = login["jwt"]
        self._access_token(tokens)
        return tokens

    @staticmethod
    def _access_token(tokens: object) -> str:
        if not isinstance(tokens, dict) or not isinstance(tokens.get("accessToken"), str):
            raise PermissionError("TEN authentication did not return an access token")
        return tokens["accessToken"]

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

        video_ids: list[str] = []
        for season in seasons:
            if not isinstance(season, dict) or not isinstance(season.get("slug"), str):
                continue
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
                        if isinstance(video_id, str) and video_id and video_id not in video_ids:
                            video_ids.append(video_id)

        if not video_ids:
            raise ValueError("TEN season catalogues did not include episodes")
        return [self._episode(video_id) for video_id in video_ids]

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
        name = str(episode.get("vodTitle", "")).split(" - ")[-1] or None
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

    @staticmethod
    def _auth_header() -> str:
        timestamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
        return base64.b64encode(timestamp.encode()).decode("ascii")

    def _request(
        self,
        method: str,
        url: str,
        *,
        include_credentials: bool = True,
        **kwargs: Any,
    ) -> Any:
        method = method.upper()
        request_headers: dict[str, str] = {}
        if include_credentials and method == "GET":
            url = self._provider_url(url, "provider request")
            access_token = getattr(self, "access_token", None)
            if isinstance(access_token, str) and access_token:
                request_headers["Authorization"] = f"Bearer {access_token}"
        request_headers.update(kwargs.pop("headers", {}))

        response = self.session.request(method, url, headers=request_headers, **kwargs)
        if response.status_code not in (200, 201):
            raise HTTPError(
                f"TEN request failed with HTTP {response.status_code}",
                response=response,
            )
        try:
            return response.json()
        except ValueError:
            return response.text.strip().lower() == "true"
