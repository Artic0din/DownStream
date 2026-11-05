from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import time
import uuid
from datetime import datetime, timezone
from http.cookiejar import CookieJar
from typing import Any

import click
from requests import HTTPError

from unshackle.core.credential import Credential
from unshackle.core.manifests import HLS
from unshackle.core.service import Service
from unshackle.core.titles import Episode, Movie, Movies, Series, Title_T, Titles_T
from unshackle.core.tracks import Chapters, Tracks

ORIGINAL_LANGUAGE = "en"
AD_HOST = "redirector.googlevideo.com"
SHOW_CATALOGUE_URL = "https://10.com.au/api/shows"


class TEN(Service):
    GEOFENCE = ("au",)
    AUTH_METHODS = ("credentials",)

    TITLE_RE = re.compile(
        r"^https://10\.com\.au/[a-z0-9-]+"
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

        endpoints = self._request(
            "GET",
            self.config["endpoints"]["config"],
            params={"SystemName": "tvos"},
        )
        if not isinstance(endpoints, dict):
            raise ValueError("TEN configuration response was not an object")
        self.endpoints = endpoints

        cache = self.cache.get(f"tokens_{credential.sha1}")
        if cache and not cache.expired:
            tokens = cache.data
        elif cache and cache.expired:
            tokens = {**cache.data, **self._refresh_tokens(cache.data)}
            cache.set(tokens, expiration=tokens.get("expiresIn"))
        else:
            tokens = self._login(credential)
            cache.set(tokens, expiration=tokens.get("expiresIn"))

        self.access_token = self._access_token(tokens)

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

        show_id = page_data.get("video", {}).get("showUrlCode")
        if not isinstance(show_id, str) or not show_id:
            raise ValueError("TEN title page did not include catalogue metadata")
        show = self._show(show_id)
        if "movie" in str(show.get("subtitle", "")).lower():
            return Movies([self._movie(show)])
        return Series(self._series(show))

    def get_tracks(self, title: Title_T) -> Tracks:
        playback_url = title.data.get("playbackApiEndpoint")
        if not isinstance(playback_url, str) or not playback_url:
            raise ValueError("TEN title did not provide a playback URL")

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
        alternative_token = cached.get("alternativeToken")
        refresh_token = cached.get("refreshToken")
        if not isinstance(alternative_token, str) or not isinstance(refresh_token, str):
            raise PermissionError("TEN cached authentication data cannot be refreshed")

        tokens = self._request(
            "POST",
            self.endpoints["authConfig"]["refreshToken"],
            json={"alternativeToken": alternative_token, "refreshToken": refresh_token},
        )
        self._access_token(tokens)
        return tokens

    def _login(self, credential: Credential) -> dict[str, Any]:
        login = self._request(
            "POST",
            self.config["endpoints"]["auth"],
            headers={
                "Accept": "application/json, text/plain, */*",
                "Content-Type": "application/json",
                "Origin": "https://10.com.au",
                "Referer": "https://10.com.au/",
                "User-Agent": self.config["headers"]["User-Agent"],
            },
            json={"email": credential.username, "password": credential.password},
        )
        if not isinstance(login, dict) or not isinstance(login.get("jwt"), dict):
            raise PermissionError("TEN login did not return authentication data")
        activation_token = self._access_token(login["jwt"])

        identifier = str(uuid.uuid4())
        device = self._request(
            "POST",
            self.endpoints["authConfig"]["generateCode"],
            json={
                "deviceIdentifier": identifier,
                "machine": "Hisense",
                "system": "vidaa",
                "systemVersion": "U6",
                "platform": "vidaa",
                "appVersion": "v1",
                "ipAddress": "string",
            },
        )
        if not isinstance(device, dict):
            raise PermissionError("TEN device registration did not return authentication data")
        code = device.get("code")
        expiry = device.get("expiry")
        if not isinstance(code, str) or not code or expiry is None:
            raise PermissionError("TEN device registration did not return a code and expiry")

        activated = self._request(
            "POST",
            self.endpoints["activateApiEndpoint"],
            headers={
                "Accept": "application/json, text/plain, */*",
                "Authorization": f"Bearer {activation_token}",
                "Content-Type": "application/json",
                "Origin": "https://10.com.au",
                "Referer": "https://10.com.au/activate",
                "User-Agent": self.config["headers"]["User-Agent"],
            },
            json={"code": code},
        )
        if not activated:
            raise PermissionError("TEN device activation failed")

        response = self._request(
            "POST",
            self.endpoints["authConfig"]["validateCode"],
            json={"code": code, "deviceIdentifier": identifier, "expiry": expiry},
        )
        if not isinstance(response, dict) or not isinstance(response.get("jwt"), dict):
            raise PermissionError("TEN device activation did not return authentication data")
        tokens = response["jwt"]
        self._access_token(tokens)
        tokens["identifier"] = identifier
        return tokens

    @staticmethod
    def _access_token(tokens: object) -> str:
        if not isinstance(tokens, dict) or not isinstance(tokens.get("accessToken"), str):
            raise PermissionError("TEN authentication did not return an access token")
        return tokens["accessToken"]

    def _page_data(self, url: str) -> dict[str, Any]:
        response = self.session.get(url)
        if not response.ok:
            raise HTTPError(
                f"TEN title request failed with HTTP {response.status_code}",
                response=response,
            )
        match = re.search(r"const showPageData = ({.*?});", response.text, re.DOTALL)
        if not match:
            raise ValueError("TEN title page did not include show metadata")
        try:
            page_data = json.loads(match.group(1))
        except json.JSONDecodeError as error:
            raise ValueError("TEN title page metadata was not valid JSON") from error
        if not isinstance(page_data, dict):
            raise ValueError("TEN title page metadata was not an object")
        return page_data

    def _show(self, show_id: str) -> dict[str, Any]:
        response = self._request("GET", f"{self.endpoints['showsApiEndpoint']}/{show_id}")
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
        response = self._request("GET", f"{self.endpoints['videosApiEndpoint']}/{video_id}")
        if not isinstance(response, dict):
            raise ValueError("TEN episode response was not an object")
        return self._episode_from_data(response)

    def _episode_from_data(self, episode: dict[str, Any]) -> Episode:
        name = str(episode.get("vodTitle", "")).split(" - ")[-1] or None
        return Episode(
            id_=episode.get("id"),
            service=self.__class__,
            title=episode.get("tvShow"),
            season=self._number(episode.get("season")),
            number=self._number(episode.get("episode")),
            name=name,
            language=ORIGINAL_LANGUAGE,
            data=episode,
        )

    @staticmethod
    def _number(value: object) -> int:
        return int(value) if isinstance(value, (int, str)) and str(value).isdigit() else 0

    @staticmethod
    def _is_ad_segment(segment: Any) -> bool:
        return AD_HOST in (getattr(segment, "uri", None) or "")

    def _signature_header(self, url: str) -> str:
        api_key = self.config.get("api_key")
        if not isinstance(api_key, str):
            raise ValueError("TEN requires services.TEN.api_key in private configuration")
        timestamp = int(time.time())
        message = f"{timestamp}:{url}".encode()
        signature = hmac.new(api_key.encode(), message, hashlib.sha256).hexdigest()
        return f"{timestamp}_{signature}"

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
            request_headers.update(
                {
                    "X-N10-SIG": self._signature_header(url),
                    "tp-acceptfeature": "v1/fw;v1/drm;v2/live",
                    "tp-platform": "UAP",
                }
            )
            access_token = getattr(self, "access_token", None)
            if isinstance(access_token, str) and access_token:
                request_headers["Authorization"] = f"Bearer {access_token}"
                request_headers["X-Network-Ten-Auth"] = self._auth_header()
        elif include_credentials and method == "POST":
            request_headers["X-Network-Ten-Auth"] = self._auth_header()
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
