"""Paramount+ Australia service for movie, episode, and show URLs."""

from __future__ import annotations

import json
import re
from http.cookiejar import CookieJar
from typing import cast
from urllib.parse import parse_qs, urlsplit

import click
from langcodes import Language

from unshackle.core.cdm.detect import is_playready_cdm
from unshackle.core.constants import AnyTrack
from unshackle.core.credential import Credential
from unshackle.core.manifests import DASH
from unshackle.core.service import Service
from unshackle.core.titles import Episode, Movie, Movies, Series, Title_T, Titles_T
from unshackle.core.tracks import Chapter, Chapters, Tracks


JsonObject = dict[str, object]

CHAPTER_NAMES = {
    "endCreditChapterTimeMs": "Credits",
    "openCreditStartTime": "Opening Credits",
    "openCreditEndTimeMs": "End of Opening Credits",
    "previewStartTimeMs": "Preview",
    "previewEndTimeMs": "End of Preview",
}


def require_object(value: object, label: str) -> JsonObject:
    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        raise ValueError(f"Paramount+ returned invalid {label}")
    return cast(JsonObject, value)


def require_string(value: object, label: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"Paramount+ returned invalid {label}")
    return value


def require_int(value: object, label: str, *, minimum: int = 0) -> int:
    if isinstance(value, str) and value.isdigit():
        value = int(value)
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ValueError(f"Paramount+ returned invalid {label}")
    return value


class PMTP(Service):
    """Paramount+ Australia (https://www.paramountplus.com/au/).

    Accepts Australian movie, episode, and show catalogue URLs.
    Authentication uses current browser cookies and the web-player Widevine path.
    """

    ALIASES = ("ParamountPlus", "Paramount+")
    AUTH_METHODS = ("cookies",)
    GEOFENCE = ("AU",)
    TITLE_RE = re.compile(
        r"/au/(?P<kind>movies|shows)/(?:[a-z0-9_-]+/)?video/(?P<id>[A-Za-z0-9_-]{4,})/?",
        re.IGNORECASE,
    )
    SHOW_RE = re.compile(r"/(?:au/)?shows/(?P<slug>[a-z0-9_-]+)/?", re.IGNORECASE)

    @staticmethod
    @click.command(name="PMTP", short_help="https://www.paramountplus.com/au/", help=__doc__)
    @click.argument("title", type=str)
    @click.pass_context
    def cli(ctx: click.Context, title: str) -> PMTP:
        return PMTP(ctx, title)

    def __init__(self, ctx: click.Context, title: str) -> None:
        self.content_kind, self.content_id, self.title_path = self.parse_title_url(title)
        super().__init__(ctx)
        self.playready = is_playready_cdm(ctx.obj.cdm)

    @classmethod
    def parse_title_url(cls, value: str) -> tuple[str, str | None, str]:
        parsed = urlsplit(value)
        hostname = (parsed.hostname or "").lower()
        if (
            parsed.scheme != "https"
            or hostname not in ("paramountplus.com", "www.paramountplus.com")
            or parsed.username
            or parsed.port
        ):
            raise ValueError("Expected a Paramount+ Australia movie, episode, or show URL")
        if match := cls.TITLE_RE.fullmatch(parsed.path):
            path = parsed.path.strip("/").split("/", 1)[1]
            return match.group("kind").lower(), match.group("id"), path
        if match := cls.SHOW_RE.fullmatch(parsed.path):
            slug = match.group("slug").lower()
            return "shows", None, f"shows/{slug}"
        raise ValueError("Expected a Paramount+ Australia movie, episode, or show URL")

    def _base_url(self) -> str:
        base_url = require_string(self.config.get("base_url"), "base URL").rstrip("/")
        parsed = urlsplit(base_url)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.port:
            raise ValueError("Paramount+ base URL must use HTTPS")
        return base_url

    def _request_page(self, path: str) -> str:
        url = f"{self._base_url()}/{path.strip('/')}/"
        response = self.session.get(url, allow_redirects=False, timeout=30)
        if response.status_code != 200:
            raise ValueError(f"Paramount+ request failed (HTTP {response.status_code})")
        return response.text

    def _request_json(self, path: str) -> JsonObject:
        try:
            data = json.loads(self._request_page(path))
        except json.JSONDecodeError:
            raise ValueError("Paramount+ returned invalid catalogue metadata") from None
        return require_object(data, "catalogue metadata")

    @staticmethod
    def _assignment(page: str, name: str, *, required: bool = True) -> JsonObject | None:
        result: JsonObject | None = None
        for match in re.finditer(r"(?<![\w.])" + re.escape(name) + r"\s*=\s*", page):
            try:
                value, _ = json.JSONDecoder().raw_decode(page[match.end() :])
            except ValueError:
                raise ValueError("Paramount+ returned invalid page metadata") from None
            if isinstance(value, dict):
                result = require_object(value, f"{name} metadata")
        if result is None and required:
            raise ValueError(f"Paramount+ returned no {name} metadata")
        return result

    def authenticate(
        self,
        cookies: CookieJar | None = None,
        credential: Credential | None = None,
    ) -> None:
        super().authenticate(cookies, credential)
        if cookies is None:
            raise ValueError("Paramount+ requires current signed-in browser cookies")
        client = require_object(self.config.get("client"), "client configuration")
        self.session.headers["User-Agent"] = require_string(client.get("user_agent"), "user agent")
        endpoints = require_object(self.config.get("endpoints"), "endpoint configuration")
        page = self._request_page(require_string(endpoints.get("home"), "home endpoint"))
        checks = (
            (r"CBS\.UserAuthStatus\s*=\s*true\s*;", "signed-in session"),
            (r"CBS\.Registry\.userSubscriptionCountry\s*=\s*['\"]AU['\"]", "Australian subscription"),
            (r"property\s*:\s*['\"]AU['\"]", "Australian region"),
            (r"CBS\.Registry\.user\.sub_status\s*=\s*['\"]SUBSCRIBER['\"]", "active subscription"),
        )
        for pattern, label in checks:
            if not re.search(pattern, page):
                raise ValueError(f"Paramount+ requires an {label}")

    @staticmethod
    def _video_metadata(video: JsonObject, content_id: str) -> tuple[JsonObject, JsonObject]:
        playback = require_object(video.get("apiMetadata"), "playback metadata")
        metadata = require_object(video.get("metaData"), "entitlement metadata")
        if playback.get("contentId") != content_id or metadata.get("contentId") != content_id:
            raise ValueError("Paramount+ playback identity did not match the requested title")
        if playback.get("fullEpisode") is not True or playback.get("isLive") is not False:
            raise ValueError("Paramount+ returned a clip, trailer, or live stream")
        if metadata.get("isServiceAllowed") is not True:
            raise ValueError("Paramount+ account is not entitled to this title")
        return playback, metadata

    def _playback(self, title_path: str, content_id: str) -> tuple[JsonObject, JsonObject | None]:
        page = self._request_page(title_path)
        playback = self._assignment(page, "player.apiMetadata", required=False)
        if playback is None:
            # The lock-slate string is static page furniture, so a missing playback
            # assignment cannot be attributed to the account stream limit.
            raise ValueError("Paramount+ returned no player.apiMetadata metadata")
        drm = self._assignment(page, "player.drm", required=False)
        if playback.get("contentId") != content_id:
            raise ValueError("Paramount+ playback identity did not match the requested title")
        if playback.get("fullEpisode") is not True or playback.get("isLive") is not False:
            raise ValueError("Paramount+ returned a clip, trailer, or live stream")
        if playback.get("status") != "AVAILABLE" or playback.get("expired") is True:
            raise ValueError("Paramount+ account is not entitled to this title")
        return playback, drm

    def _catalogue_entries(self, slug: str) -> list[JsonObject]:
        endpoints = require_object(self.config.get("endpoints"), "endpoint configuration")
        template = require_string(endpoints.get("catalogue"), "catalogue endpoint")
        entries: list[JsonObject] = []
        seen: set[str] = set()
        total: int | None = None
        page = 0
        while True:
            data = self._request_json(template.format(slug=slug, page=page))
            result = require_object(data.get("result"), "catalogue result")
            values = result.get("data")
            if not isinstance(values, list):
                raise ValueError("Paramount+ returned invalid catalogue entries")
            count = require_int(result.get("total"), "catalogue total")
            if total is not None and count != total:
                raise ValueError("Paramount+ changed the catalogue total during pagination")
            total = count
            for value in values:
                entry = require_object(value, "catalogue entry")
                content_id = require_string(entry.get("content_id"), "catalogue content ID")
                if not re.fullmatch(r"[A-Za-z0-9_-]{4,}", content_id):
                    raise ValueError("Paramount+ returned invalid catalogue content ID")
                if content_id in seen:
                    raise ValueError("Paramount+ repeated catalogue entries during pagination")
                seen.add(content_id)
                entries.append(entry)
            if len(entries) == total:
                return entries
            if not values or len(entries) > total:
                raise ValueError("Paramount+ returned an incomplete catalogue")
            page += 1

    def _catalogue_episode(self, entry: JsonObject, slug: str) -> Episode:
        content_id = require_string(entry.get("content_id"), "catalogue content ID")
        playback, metadata = self._video_metadata(entry, content_id)
        if entry.get("type") != "Full Episode" or metadata.get("fullEpisode") is not True:
            raise ValueError("Paramount+ catalogue returned non-episode content")
        expected_show_path = f"shows/{slug}/video"
        if metadata.get("showPageURL") != expected_show_path:
            raise ValueError("Paramount+ catalogue returned a different series")
        series_title = require_string(entry.get("series_title"), "series title")
        if metadata.get("seriesTitle") != series_title:
            raise ValueError("Paramount+ catalogue returned inconsistent series metadata")
        description = entry.get("description")
        if description is not None and not isinstance(description, str):
            raise ValueError("Paramount+ returned invalid description")
        return Episode(
            id_=content_id,
            service=self.__class__,
            title=series_title,
            season=require_int(entry.get("season_number"), "season number"),
            number=require_int(entry.get("episode_number"), "episode number"),
            name=require_string(entry.get("label"), "episode title"),
            language=None,
            data={
                "title_path": f"shows/video/{content_id}",
                "playback_events": self._chapter_metadata(metadata),
            },
            description=description,
        )

    @staticmethod
    def _chapter_metadata(source: JsonObject) -> JsonObject:
        playback_events = source.get("playbackEvents")
        return {} if playback_events is None else require_object(playback_events, "chapter metadata")

    @classmethod
    def _title_data(cls, title_path: str, source: JsonObject) -> JsonObject:
        return {
            "title_path": title_path,
            "playback_events": cls._chapter_metadata(source),
        }

    def get_titles(self) -> Titles_T:
        if self.content_id is None:
            slug = self.title_path.split("/", 1)[1]
            episodes = [self._catalogue_episode(entry, slug) for entry in self._catalogue_entries(slug)]
            if not episodes:
                raise ValueError("Paramount+ has no full episodes available for this series")
            return Series(episodes)

        playback, _ = self._playback(self.title_path, self.content_id)
        title_data = self._title_data(self.title_path, playback)
        description = playback.get("description")
        if description is not None and not isinstance(description, str):
            raise ValueError("Paramount+ returned invalid description")

        if self.content_kind == "movies" and playback.get("mediaType") == "Movie":
            year = playback.get("originalReleaseYear")
            parsed_year = require_int(year, "release year") if year is not None else 0
            return Movies(
                [
                    Movie(
                        id_=self.content_id,
                        service=self.__class__,
                        name=require_string(playback.get("title"), "movie title"),
                        year=parsed_year or None,
                        language=None,
                        data=title_data,
                        description=description,
                    )
                ]
            )

        if self.content_kind == "shows" and playback.get("mediaType") == "Full Episode":
            return Series(
                [
                    Episode(
                        id_=self.content_id,
                        service=self.__class__,
                        title=require_string(playback.get("seriesTitle"), "series title"),
                        season=require_int(playback.get("seasonNum"), "season number"),
                        number=require_int(playback.get("episodeNum"), "episode number"),
                        name=require_string(playback.get("label"), "episode title"),
                        language=None,
                        data=title_data,
                        description=description,
                    )
                ]
            )
        raise ValueError("Paramount+ returned an unsupported content type")

    def _widevine_authorization(self, drm: JsonObject, content_id: str) -> tuple[str, str]:
        widevine = require_object(drm.get("widevine"), "Widevine metadata")
        url = require_string(widevine.get("url"), "Widevine licence URL")
        header = require_object(widevine.get("header"), "Widevine licence header")
        authorization = require_string(header.get("Authorization"), "Widevine licence authorization")
        scheme, _, token = authorization.partition(" ")
        if scheme != "Bearer" or not re.fullmatch(r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+", token):
            raise ValueError("Paramount+ returned no valid Widevine licence authorization")
        expected = require_object(self.config.get("widevine"), "Widevine configuration")
        parsed = urlsplit(url)
        if (
            drm.get("enabled") is not True
            or drm.get("name") != "Widevine"
            or parsed.scheme != "https"
            or parsed.hostname != require_string(expected.get("host"), "Widevine host")
            or parsed.username
            or parsed.port
            or parsed.path != require_string(expected.get("path"), "Widevine path")
            or parse_qs(parsed.query).get("ContentId") != [content_id]
        ):
            raise ValueError("Paramount+ returned no valid Widevine licence authorization")
        return url, token

    @staticmethod
    def _manifest_language(manifest: DASH, title: Title_T) -> Language | None:
        if title.language is not None:
            return title.language
        period = next(
            (candidate for candidate in manifest.manifest.findall("Period") if DASH.is_content_period(candidate, [])),
            None,
        )
        if period is None:
            raise ValueError("Paramount+ manifest supplies no playable content period")

        audio_languages: list[Language] = []
        main_languages: list[Language] = []
        unlabelled_video = False
        for adaptation_set in period.findall("AdaptationSet"):
            if DASH.is_trick_mode(adaptation_set) or DASH.is_descriptive(adaptation_set):
                continue
            is_main = any(
                role.get("schemeIdUri") == "urn:mpeg:dash:role:2011" and role.get("value") == "main"
                for role in adaptation_set.findall("Role")
            )
            for representation in adaptation_set.findall("Representation"):
                content_type = DASH.get_attr("contentType", adaptation_set, representation)
                mime_type = DASH.get_attr("mimeType", adaptation_set, representation) or ""
                language = DASH.get_language(adaptation_set, representation)
                if content_type == "video" or str(mime_type).startswith("video/"):
                    unlabelled_video = unlabelled_video or language is None
                elif content_type == "audio" or str(mime_type).startswith("audio/"):
                    if language is not None and language not in audio_languages:
                        audio_languages.append(language)
                    if language is not None and is_main and language not in main_languages:
                        main_languages.append(language)

        if len(main_languages) == 1:
            return main_languages[0]
        if len(audio_languages) == 1:
            return audio_languages[0]
        if unlabelled_video:
            raise ValueError("Paramount+ manifest has no unambiguous original audio language")
        return None

    def get_tracks(self, title: Title_T) -> Tracks:
        if self.playready:
            raise ValueError("Paramount+ web playback requires a Widevine device")
        title_data = require_object(title.data, "title data")
        title_path = require_string(title_data.get("title_path"), "title path")
        playback, drm = self._playback(title_path, title.id)
        if drm is None:
            raise ValueError("Paramount+ returned no player.drm metadata")
        licence_authorization = self._widevine_authorization(drm, title.id)
        manifest_url = require_string(playback.get("streamingUrl"), "DASH manifest URL")
        parsed = urlsplit(manifest_url)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or not parsed.path.endswith(".mpd"):
            raise ValueError("Paramount+ returned no secure DASH manifest")

        response = self.session.get(manifest_url, allow_redirects=False, timeout=30)
        if response.status_code != 200:
            raise ValueError(f"Paramount+ manifest request failed (HTTP {response.status_code})")
        manifest = DASH.from_text(response.text, manifest_url)
        title.language = self._manifest_language(manifest, title)
        tracks = manifest.to_tracks(language=title.language)
        if not tracks.videos or not tracks.audio:
            raise ValueError("Paramount+ returned no complete video and audio tracks")
        title.data["playback_events"] = self._chapter_metadata(playback)
        title.data["licence_authorization"] = licence_authorization
        return tracks

    def get_chapters(self, title: Title_T) -> Chapters:
        title_data = require_object(title.data, "title data")
        events = require_object(title_data.get("playback_events", {}), "chapter metadata")
        timestamps: dict[int, str] = {}
        for name, value in events.items():
            if name in CHAPTER_NAMES and isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0:
                timestamps.setdefault(int(value), CHAPTER_NAMES[name])
        return Chapters(Chapter(timestamp, name) for timestamp, name in sorted(timestamps.items()))

    def get_widevine_license(self, *, challenge: bytes, title: Title_T, track: AnyTrack) -> bytes:
        del track
        title_data = require_object(title.data, "title data")
        authorization = title_data.get("licence_authorization")
        if authorization is None:
            raise ValueError("Paramount+ has no current licence authorization; request tracks again")
        url, session = authorization
        response = self.session.post(
            url,
            allow_redirects=False,
            data=challenge,
            headers={
                "Authorization": f"Bearer {session}",
                "Content-Type": "application/octet-stream",
            },
            timeout=30,
        )
        content_type = response.headers.get("Content-Type", "").lower()
        if response.status_code == 200 and response.content and "json" not in content_type:
            return response.content
        raise ValueError(f"Paramount+ Widevine licence denied (HTTP {response.status_code})")

    def get_playready_license(self, *, challenge: bytes, title: Title_T, track: AnyTrack) -> bytes:
        del challenge, title, track
        raise ValueError("Paramount+ web playback requires a Widevine device")
