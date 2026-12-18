"""Disney+ service for entity IDs, browse URLs, and series or movie page URLs."""

from __future__ import annotations

import re
from collections.abc import Generator
from http.cookiejar import CookieJar
from urllib.parse import SplitResult, quote, urlsplit

import click
from langcodes import Language

from .auth import DsnpAuth, endpoint_url
from downstream.downloader.core.cdm.detect import is_playready_cdm
from downstream.downloader.core.constants import AnyTrack
from downstream.downloader.core.credential import Credential
from downstream.downloader.core.manifests import HLS
from downstream.downloader.core.search_result import SearchResult
from downstream.downloader.core.service import Service
from downstream.downloader.core.titles import Episode, Movie, Movies, Series, Title_T, Titles_T
from downstream.downloader.core.tracks import Chapter, Chapters, Tracks
from downstream.downloader.core.utilities import is_close_match
from downstream.services._common.availability import record_episode_access
from downstream.services._common.payloads import (
    JsonObject,
    PayloadValidator,
    optional_https_url,
    service_default,
    optional_int as _optional_int,
    optional_string,
    parse_secure_url,
    make_search_result,
    with_artwork,
)
from downstream.services._common.provider_http import load_manifest_tracks
from downstream.services._common import retry_log_filter  # noqa: F401
from downstream.services._common.session_files import SessionStore


_PAYLOAD = PayloadValidator("Disney+")
require_object = _PAYLOAD.object
require_list = _PAYLOAD.list
require_string = _PAYLOAD.string
DEFAULT_IMAGE_ENDPOINT = (
    "https://disney.images.edge.bamgrid.com/ripcut-delivery/v2/variant/disney/"
    "{id}/compose?aspectRatio={aspect_ratio}&format=jpeg&width={width}"
)
IMAGE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")
POSTER_ARTWORK_PATHS = (
    ("standard", "tile", ("0.67", "0.71", "0.75", "1.00", "1.33", "1.78")),
    ("standard", "background", ("1.78", "1.33")),
    ("partner", "tile", ("0.71", "1.78")),
    ("hero", "background", ("0.67", "1.78")),
)
STILL_ARTWORK_PATHS = (
    ("standard", "thumbnail", ("1.78", "1.33")),
    ("standard", "tile", ("1.78", "1.33", "0.67")),
    ("up_next", "background", ("1.78",)),
)


def optional_int(value: object) -> int | None:
    return _optional_int(value, allow_str=True)


def _is_dub_card_segment(segment: object) -> bool:
    # Dubbed titles end every media playlist with the dubbing-studio credit card.
    # DownStream fetches EXT-X-MAP only for kept segments, so dropping the segment drops its init map too.
    return "-DUB_CARD/" in str(getattr(segment, "uri", ""))


def _supports_uhd_tv_scenario(cdm: object) -> bool:
    """Whether Disney+ accepted this CDM family for its licensable UHD TV path."""

    try:
        level = int(getattr(cdm, "security_level", None) or 0)
    except (TypeError, ValueError):
        return False
    # Widevine (including L1) and PlayReady below SL3000 get HTTP 403 when licensing higher scenarios.
    return is_playready_cdm(cdm) and level >= 3000


def require_int(value: object, label: str) -> int:
    return _PAYLOAD.integer(value, label, allow_str=True)


class DSNP(Service):
    """Disney+ (https://www.disneyplus.com).

    Accepts a Disney+ entity ID, browse URL, or series or movie page URL.
    Authentication uses a saved
    account, an emailed code when Disney requires one, or Disney's browser-based
    device pairing. Playback is HLS with Widevine or PlayReady licences: the
    regular 720p ladder for Widevine and lower-security PlayReady devices, and
    the UHD TV ladder for PlayReady SL3000 CDMs.
    """

    ALIASES = ("DisneyPlus", "Disney+")
    # Core setup reports both stages of the saved-pairing-to-credential fallback.
    AUTH_METHODS = ("pairing", "credentials")
    ID_PATTERN = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
    ID_RE = re.compile(ID_PATTERN, re.IGNORECASE)
    ENTITY_RE = re.compile(rf"entity-(?P<id>{ID_PATTERN})", re.IGNORECASE)
    REDIRECT_RETRIES = 2
    TITLE_PATH_RE = re.compile(
        r"(?:/[a-z]{2}(?:-[a-z0-9]+)*)?/(?P<kind>series|movies)/(?P<slug>[^/]+)(?:/(?P<encoded_id>[^/]+))?/?",
        re.IGNORECASE,
    )

    @staticmethod
    @click.command(name="DSNP", short_help="https://www.disneyplus.com", help=__doc__)
    @click.argument("title", type=str)
    @click.pass_context
    def cli(ctx: click.Context, title: str) -> DSNP:
        return DSNP(ctx, title)

    _sessions = SessionStore.from_config("DSNP", required=False, recover_corrupt=True)

    def __init__(self, ctx: click.Context, title: str) -> None:
        try:
            self.title_id = self.parse_title(title)
        except ValueError:
            parsed = urlsplit(title)
            if parsed.netloc or title.lower().startswith(("http://", "https://")):
                raise
            # Serve's search route passes the user's free-text query; keep it for search() and
            # let get_titles keep failing closed on it via _resolve_title_url. Colon titles like
            # "Alien: Romulus" parse with a scheme-shaped prefix and are still free text.
            self.title_id = title
        self._playback: dict[str, JsonObject] = {}
        self._auth: DsnpAuth | None = None
        self._cdm = getattr(ctx.obj, "cdm", None)
        super().__init__(ctx)

    @classmethod
    def parse_title(cls, value: str) -> str:
        if cls.ID_RE.fullmatch(value):
            return value.lower()
        entity = cls.ENTITY_RE.fullmatch(value)
        if entity:
            return entity.group("id").lower()

        parsed = cls._disney_url(value)
        if parsed is not None:
            entity = cls.ENTITY_RE.search(parsed.path)
            if entity:
                return entity.group("id").lower()
            if cls.TITLE_PATH_RE.fullmatch(parsed.path):
                return value
        raise ValueError("Expected a Disney+ entity ID, browse URL, or series or movie page URL")

    @staticmethod
    def _disney_url(value: str) -> SplitResult | None:
        return parse_secure_url(value, domains=("disneyplus.com",))

    def _build_auth(self) -> DsnpAuth:
        return DsnpAuth(
            self.session,
            self.config,
            self._sessions,
            wait_for_approval=self.wait_for_approval,
            request_input=self.request_input,
            observe_authentication=self.observe_authentication,
            input_bridge=getattr(self, "_input_bridge", None),
        )

    def authenticate(
        self,
        cookies: CookieJar | None = None,
        credential: Credential | None = None,
    ) -> None:
        super().authenticate(cookies, credential)
        self._auth = self._build_auth()
        self._auth.authenticate(credential=credential)

    def _resolve_title_url(self, url: str) -> str:
        parsed = self._disney_url(url)
        path = self.TITLE_PATH_RE.fullmatch(parsed.path) if parsed is not None else None
        # Free text kept for search can carry a title path without a Disney+ host; never resolve it.
        if parsed is None or path is None:
            raise ValueError(f"Disney+ URL did not resolve to a title: {url}")
        if path.group("encoded_id"):
            return self._redirect_entity(url)

        slug = path.group("slug")
        kind = path.group("kind").lower()
        device_authorization = self._auth.device_authorization if self._auth is not None else ""
        encoded_ids = self._legacy_search(kind, slug, device_authorization) if device_authorization else set()
        if len(encoded_ids) == 1:
            page = f"{parsed.path.rstrip('/')}/{encoded_ids.pop()}"
            return self._redirect_entity(parsed._replace(path=page, query="", fragment="").geturl())
        entity_ids = set() if encoded_ids else self._explore_search(slug, kind)
        # A near-match could download the wrong show, so anything but one exact title is an error.
        if len(entity_ids) != 1:
            raise ValueError(f"Disney+ search did not find one title for {slug!r}; use its entity browse URL")
        return entity_ids.pop()

    def _redirect_entity(self, url: str) -> str:
        # Disney+ redirects /series/<slug>/<encoded ID> pages to the entity browse URL without signing in.
        # It intermittently answers 404 for valid IDs, so retry before treating the ID as unknown.
        response = self.session.get(url)
        for _ in range(self.REDIRECT_RETRIES):
            if response.status_code != 404:
                break
            response = self.session.get(url)
        response.raise_for_status()
        final = self._disney_url(response.url)
        entity = self.ENTITY_RE.search(final.path) if final is not None else None
        if final is None or not entity:
            raise ValueError(f"Disney+ URL did not resolve to a title: {url}")
        return entity.group("id").lower()

    def _legacy_search(self, kind: str, slug: str, device_authorization: str) -> set[str]:
        # This index accepts the device token but reflects the US catalogue, so Australia-only titles are absent.
        response = self.session.get(
            self._endpoint(
                "legacy_search",
                region=service_default(self, "default_country") or "AU",
                language=service_default(self, "default_language") or "en",
                query=quote(slug.replace("-", " "), safe=""),
            ),
            headers={"Authorization": device_authorization},
        )
        response.raise_for_status()
        data = require_object(require_object(response.json(), "search response").get("data"), "search data")
        search = require_object(data.get("search"), "search results")
        wanted = self._title_slug(slug)
        encoded_ids: set[str] = set()
        for value in require_list(search.get("hits"), "search hits"):
            hit = require_object(require_object(value, "search hit").get("hit"), "search hit")
            if kind == "series" and hit.get("type") == "DmcSeries":
                encoded_id, source = hit.get("encodedSeriesId"), "series"
            elif kind == "movies" and hit.get("type") == "DmcVideo" and hit.get("programType") == "movie":
                encoded_id, source = (
                    require_object(hit.get("family"), "search hit family").get("encodedFamilyId"),
                    "program",
                )
            else:
                continue
            title: JsonObject = hit
            for key in ("text", "title", "full", source, "default"):
                title = require_object(title.get(key), "search hit title")
            if wanted and self._title_slug(require_string(title.get("content"), "search hit title")) == wanted:
                encoded_ids.add(require_string(encoded_id, "search hit ID"))
        return encoded_ids

    def _explore_search(self, slug: str, kind: str) -> set[str]:
        # Signed-in Explore search returns data.page.containers[].items[] with visuals.title and entity actions.
        response = self.session.get(
            self._endpoint("search"),
            params={"query": slug.replace("-", " "), "queryType": "ge"},
            headers=self._auth_headers(),
        )
        response.raise_for_status()
        data = require_object(require_object(response.json(), "search response").get("data"), "search data")
        page = require_object(data.get("page"), "search page")
        wanted = self._title_slug(slug)
        entity_ids: set[str] = set()
        for value in require_list(page.get("containers"), "search containers"):
            container = require_object(value, "search container")
            for item in require_list(container.get("items", []), "search results"):
                result = require_object(item, "search result")
                visuals = result.get("visuals")
                title = optional_string(visuals.get("title")) if isinstance(visuals, dict) else None
                if wanted and title and self._title_slug(title) == wanted:
                    entity_ids.update(
                        entity_id
                        for entity_id in self._result_entity_ids(result)
                        if self._entity_matches_kind(entity_id, kind)
                    )
        return entity_ids

    def _entity_matches_kind(self, entity_id: str, kind: str) -> bool:
        response = self.session.get(
            self._endpoint("page", id=entity_id),
            params={"disableSmartFocus": "true", "limit": 999, "limitEnhanced": 0},
            headers=self._auth_headers(),
        )
        response.raise_for_status()
        data = require_object(require_object(response.json(), "page response").get("data"), "page data")
        page = require_object(data.get("page"), "page")
        containers = [
            require_object(value, "page container") for value in require_list(page.get("containers"), "page containers")
        ]
        is_series = any(container.get("type") == "episodes" for container in containers)
        return is_series == (kind == "series")

    @classmethod
    def _result_entity_ids(cls, result: JsonObject) -> set[str]:
        entity_ids: set[str] = set()
        for value in require_list(result.get("actions", []), "search result actions"):
            action = require_object(value, "search result action")
            for key in ("pageId", "deeplinkId"):
                entity = cls.ENTITY_RE.fullmatch(optional_string(action.get(key)) or "")
                if entity:
                    entity_ids.add(entity.group("id").lower())
        return entity_ids

    @staticmethod
    def _title_slug(value: str) -> str:
        # shortcut: non-ASCII letters do not match and fail with a clear error; transliterate if a real title needs it
        return re.sub(r"[^a-z0-9]+", "-", re.sub(r"['\u2019]", "", value.lower())).strip("-")

    def search(self) -> Generator[SearchResult, None, None]:
        # DownStream's "Find it on Disney+" button: the signed-in Explore endpoint is the one
        # the Disney+ app's own search box uses, so free text yields title pages directly.
        response = self.session.get(
            self._endpoint("search"),
            params={"query": self.title_id, "queryType": "ge"},
            headers=self._auth_headers(),
        )
        response.raise_for_status()
        data = require_object(require_object(response.json(), "search response").get("data"), "search data")
        page = require_object(data.get("page"), "search page")
        seen: set[str] = set()
        for value in require_list(page.get("containers"), "search containers"):
            container = require_object(value, "search container")
            for item in require_list(container.get("items", []), "search results"):
                result = require_object(item, "search result")
                visuals = result.get("visuals")
                visuals = visuals if isinstance(visuals, dict) else {}
                title = optional_string(visuals.get("title"))
                entity_ids = self._result_entity_ids(result)
                # An item whose actions name different entities has no safe pick for the
                # displayed title — drop it rather than link the wrong browse page.
                if not title or len(entity_ids) != 1:
                    continue
                entity_id = next(iter(entity_ids))
                if entity_id in seen:
                    continue
                seen.add(entity_id)
                year = self._year(visuals)
                yield make_search_result(
                    SearchResult,
                    id_=entity_id,
                    title=title,
                    description=self._description(visuals),
                    label=str(year) if year is not None else None,
                    url=f"https://www.disneyplus.com/browse/entity-{entity_id}",
                    image=self._artwork_url(visuals, POSTER_ARTWORK_PATHS),
                )

    def _artwork_url(
        self,
        visuals: object,
        preferred_paths: tuple[tuple[str, str, tuple[str, ...]], ...],
    ) -> str | None:
        if not isinstance(visuals, dict):
            return None
        artwork = visuals.get("artwork")
        if not isinstance(artwork, dict):
            return None
        endpoints = self.config.get("endpoints") if isinstance(self.config, dict) else None
        template = endpoints.get("image") if isinstance(endpoints, dict) else None
        if not isinstance(template, str) or "{id}" not in template:
            template = DEFAULT_IMAGE_ENDPOINT
        for group_key, kind_key, ratios in preferred_paths:
            group = artwork.get(group_key)
            if not isinstance(group, dict):
                continue
            kind = group.get(kind_key)
            if not isinstance(kind, dict):
                continue
            for ratio in ratios:
                entry = kind.get(ratio)
                if not isinstance(entry, dict):
                    continue
                image_id = entry.get("imageId")
                if not isinstance(image_id, str) or not IMAGE_ID_RE.fullmatch(image_id):
                    continue
                width = 600 if float(ratio) <= 1.0 else 1280
                url = optional_https_url(template.format(id=image_id, aspect_ratio=ratio, width=width))
                if url is not None:
                    return url
        return None

    def get_titles(self) -> Titles_T:
        if not self.ID_RE.fullmatch(self.title_id):
            self.title_id = self._resolve_title_url(self.title_id)
        response = self.session.get(
            self._endpoint("page", id=self.title_id),
            params={"disableSmartFocus": "true", "limit": 999, "limitEnhanced": 0},
            headers=self._auth_headers(),
        )
        response.raise_for_status()
        data = require_object(require_object(response.json(), "page response").get("data"), "page data")
        page = require_object(data.get("page"), "page")
        containers = [
            require_object(value, "page container") for value in require_list(page.get("containers"), "page containers")
        ]
        details = next((value for value in containers if value.get("type") == "details"), None)
        if details is None:
            raise ValueError("Disney+ page did not contain title details")

        visuals = require_object(details.get("visuals"), "title visuals")
        page_artwork_url = self._artwork_url(page.get("visuals"), POSTER_ARTWORK_PATHS) or self._artwork_url(
            visuals, POSTER_ARTWORK_PATHS
        )
        name = require_string(visuals.get("title") or visuals.get("name"), "title name")
        episodes = next((value for value in containers if value.get("type") == "episodes"), None)
        if episodes:
            return Series(self._episodes(name, episodes, series_cover_url=page_artwork_url))

        # A film's playback action is on the page; its details container's actions list is empty.
        action = self._playback_actions(page)[0]
        language, language_inferred = self._language(action)
        return Movies(
            [
                Movie(
                    id_=self.title_id,
                    service=type(self),
                    name=name,
                    year=self._year(visuals) or self._year(page.get("visuals")),
                    language=language,
                    data=with_artwork(
                        {
                            "resource_id": require_string(action.get("resourceId"), "movie resource ID"),
                            "language_inferred": language_inferred,
                        },
                        cover_url=page_artwork_url,
                    ),
                    description=self._description(visuals),
                )
            ]
        )

    def _episodes(self, show_name: str, container: JsonObject, *, series_cover_url: str | None = None) -> list[Episode]:
        seasons = [require_object(value, "season") for value in require_list(container.get("seasons"), "seasons")]
        episodes: list[Episode] = []
        language: Language | None = None
        language_inferred = False
        for season in seasons:
            season_id = require_string(season.get("id"), "season ID")
            for item in self._season_items(season_id):
                visuals = require_object(item.get("visuals"), "episode visuals")
                actions = self._playback_actions(item)
                action = actions[0]
                if language is None:
                    # shortcut: one language per series, from the first episode; upgrade if per-episode originals appear
                    language, language_inferred = self._language(action)
                episodes.append(
                    Episode(
                        id_=require_string(item.get("id"), "episode ID"),
                        service=type(self),
                        title=show_name,
                        season=require_int(visuals.get("seasonNumber"), "season number"),
                        number=require_int(visuals.get("episodeNumber"), "episode number"),
                        name=optional_string(visuals.get("episodeTitle")),
                        year=self._year(visuals),
                        language=language,
                        data=with_artwork(
                            {
                                "resource_id": require_string(action.get("resourceId"), "episode resource ID"),
                                "single_playback": len(actions) == 1,
                                "language_inferred": language_inferred,
                            },
                            cover_url=self._artwork_url(visuals, STILL_ARTWORK_PATHS),
                            series_cover_url=series_cover_url,
                        ),
                        description=self._description(visuals),
                    )
                )
        return episodes

    def _season_items(self, season_id: str) -> list[JsonObject]:
        items: list[JsonObject] = []
        episode_ids: set[str] = set()
        offset = 0
        while True:
            response = self.session.get(
                self._endpoint("season", id=season_id),
                params={"limit": 200, "offset": offset},
                headers=self._auth_headers(),
            )
            response.raise_for_status()
            data = require_object(require_object(response.json(), "season response").get("data"), "season data")
            season = require_object(data.get("season"), "season")
            page = [require_object(value, "episode") for value in require_list(season.get("items"), "episodes")]
            pagination = require_object(season.get("pagination"), "season pagination")
            has_more = pagination.get("hasMore")
            current_offset = optional_int(pagination.get("currentOffset"))
            if not isinstance(has_more, bool) or current_offset != offset:
                raise ValueError("Disney+ returned invalid season pagination")
            page_ids = [require_string(item.get("id"), "episode ID") for item in page]
            if len(page_ids) != len(set(page_ids)) or episode_ids.intersection(page_ids):
                raise ValueError("Disney+ returned repeated episodes in season pagination")
            episode_ids.update(page_ids)
            items.extend(page)
            next_offset = offset + len(page)
            total = optional_int(pagination.get("totalCount"))
            if has_more and total is None:
                raise ValueError("Disney+ returned invalid season pagination")
            if not has_more or (total is not None and next_offset >= total):
                return items
            if not page:
                raise ValueError("Disney+ returned an empty non-terminal season page")
            offset = next_offset

    def _language(self, action: JsonObject) -> tuple[Language, bool]:
        availability_id = require_string(action.get("availId"), "availability ID")
        response = self.session.get(
            self._endpoint("player_experience", id=availability_id),
            headers=self._auth_headers(),
        )
        response.raise_for_status()
        data = require_object(
            require_object(response.json(), "player experience response").get("data"), "player experience data"
        )
        experience = require_object(data.get("playerExperience"), "player experience")
        # Live responses carry the language at the top level; the older
        # audioSelection shape still appears in some catalogues. audioSelection
        # describes the content's default audio, while targetLanguage is the
        # viewer's playback locale, so targetLanguage is only a last resort.
        language = optional_string(experience.get("originalLanguage"))
        inferred = False
        if language is None:
            audio = experience.get("audioSelection")
            if isinstance(audio, dict):
                language = optional_string(audio.get("default"))
        if language is None:
            language = optional_string(experience.get("targetLanguage"))
            inferred = True
        if language is None:
            raise ValueError("Disney+ returned no original language")
        return Language.get(language), inferred

    @staticmethod
    def _playback_actions(value: JsonObject) -> list[JsonObject]:
        actions = [require_object(item, "title action") for item in require_list(value.get("actions"), "title actions")]
        playback = [item for item in actions if item.get("type") == "playback"]
        if not playback:
            raise ValueError("Disney+ title is not playable")
        return playback

    @staticmethod
    def _description(visuals: JsonObject) -> str | None:
        value = visuals.get("description")
        if not isinstance(value, dict):
            return None
        description = require_object(value, "description")
        return next(
            (text for key in ("full", "medium", "brief") if (text := optional_string(description.get(key)))),
            None,
        )

    @staticmethod
    def _year(visuals: object) -> int | None:
        if not isinstance(visuals, dict):
            return None
        parts = visuals.get("metastringParts")
        nested = parts.get("releaseYearRange") if isinstance(parts, dict) else None
        # Live film details carry a bare year string; metastringParts nests it as startYear.
        for years in (visuals.get("releaseYearRange"), nested):
            if isinstance(years, dict):
                years = years.get("startYear")
            if (year := _optional_int(years, allow_str=True, minimum=1)) is not None:
                return year
        return None

    def get_tracks(self, title: Title_T) -> Tracks:
        title_data = require_object(title.data, "title data")
        resource_id = require_string(title_data.get("resource_id"), "playback resource ID")
        attributes: JsonObject = {
            "codecs": {"supportsMultiCodecMaster": False},
            "protocol": "HTTPS",
            "frameRates": [60],
            "assetInsertionStrategy": "SGAI",
            "playbackInitializationContext": "ONLINE",
            "resolution": {"max": ["1280x720"]},
        }
        scenario = "ctr-regular"
        if _supports_uhd_tv_scenario(self._cdm):
            scenario = "tv-drm-ctr-h265-hdr10-atmos"
            attributes["resolution"] = {"max": ["3840x2160"]}
            attributes["codecs"] = {"supportsMultiCodecMaster": True, "video": ["h.264", "h.265"]}
            attributes["audioTypes"] = ["ATMOS", "DTS_X"]
        payload = {
            "playbackId": resource_id,
            "playback": {
                "attributes": attributes,
            },
        }
        response = self.session.post(
            self._endpoint("playback", scenario=scenario),
            json=payload,
            headers=self._auth_headers(Accept="application/vnd.media-service+json"),
        )
        response.raise_for_status()
        playback = require_object(response.json(), "playback response")
        stream = require_object(playback.get("stream"), "playback stream")
        source = require_object(
            next(iter(require_list(stream.get("sources"), "playback sources")), None), "playback source"
        )
        complete = require_object(source.get("complete"), "complete playback source")
        manifest_url = _PAYLOAD.https_url(
            require_string(complete.get("url"), "manifest URL"),
            "manifest",
            message="Disney+ returned invalid manifest URL",
        )
        # The signed-in playback request for this episode's resource must issue a complete stream.
        record_episode_access(
            title,
            playback,
            stream,
            source,
            complete,
            granted=title_data.get("single_playback") is True
            and ("playbackId" not in playback or playback["playbackId"] == resource_id),
        )
        self._playback[str(title.id)] = playback
        tracks = load_manifest_tracks(
            HLS, manifest_url, session=self.session, service="Disney+", language=title.language
        )
        for track in tracks:
            track.OnSegmentFilter = _is_dub_card_segment
        self._align_title_language(title, tracks)
        return tracks

    @staticmethod
    def _align_title_language(title: Title_T, tracks: Tracks) -> None:
        """Adopt the one language the manifest states when the title's label disagrees.

        `targetLanguage` is the viewer's playback locale, so a manifest naming a
        single audio language is better evidence of what the title carries — but
        only where the catalogue gave no explicit language of its own.
        """
        languages = {str(track.language) for track in tracks.audio} - {"und", "unk"}
        if len(languages) != 1:
            return
        manifest_language = Language.get(languages.pop())
        if title.language is not None:
            if is_close_match(manifest_language, [title.language]):
                return
            data = title.data if isinstance(title.data, dict) else {}
            if not data.get("language_inferred"):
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

    def get_chapters(self, title: Title_T) -> Chapters:
        playback = self._playback.get(str(title.id))
        if not playback:
            return Chapters()
        stream = require_object(playback.get("stream"), "playback stream")
        editorial = stream.get("editorial", [])
        # An end marker has no name: it closes the named chapter before it.
        # Each chapter uses its first label present: FFEC (first frame of end
        # credits) comes before up_next, and FFEI/LFEI mirror the intro labels.
        chapters: tuple[tuple[str | None, tuple[str, ...]], ...] = (
            ("Recap", ("recap_start",)),
            (None, ("recap_end",)),
            ("Intro", ("intro_start", "FFEI")),
            (None, ("intro_end", "LFEI")),
            ("Credits", ("FFEC", "up_next")),
            ("Tag", ("tag_start",)),
        )
        offsets: dict[str, list[int]] = {}
        for value in require_list(editorial, "editorial markers"):
            marker = require_object(value, "editorial marker")
            label = optional_string(marker.get("label"))
            milliseconds = _optional_int(marker.get("offsetMillis"), allow_str=True, minimum=0)
            if label is not None and milliseconds is not None:
                offsets.setdefault(label, []).append(milliseconds)
        markers: dict[int, str | None] = {}
        for name, labels in chapters:
            label = next((label for label in labels if label in offsets), None)
            if label is None:
                continue
            for milliseconds in offsets[label]:
                if markers.get(milliseconds) is None:
                    markers[milliseconds] = name
        return Chapters(Chapter(milliseconds, markers[milliseconds]) for milliseconds in sorted(markers))

    def get_widevine_license(
        self,
        *,
        challenge: bytes,
        title: Title_T,
        track: AnyTrack,
    ) -> bytes:
        del title, track
        response = self.session.post(
            self._endpoint("license"),
            data=challenge,
            headers=self._auth_headers(**{"Content-Type": "application/octet-stream"}),
        )
        response.raise_for_status()
        return response.content

    def get_playready_license(
        self,
        *,
        challenge: bytes,
        title: Title_T,
        track: AnyTrack,
    ) -> bytes:
        del title, track
        response = self.session.post(
            self._endpoint("license_playready"),
            data=challenge,
            headers=self._auth_headers(
                Accept="application/xml, application/vnd.media-service+json; version=2",
                SOAPAction="http://schemas.microsoft.com/DRM/2007/03/protocols/AcquireLicense",
                **{"Content-Type": "text/xml; charset=utf-8"},
            ),
        )
        response.raise_for_status()
        return response.content

    # Attach Authorization per API call rather than on self.session so CDN requests never receive account tokens.
    def _auth_headers(self, **headers: str) -> dict[str, str]:
        if self._auth is None:
            raise EnvironmentError("Disney+ authentication is not initialized")
        return self._auth.headers(**headers)

    def _endpoint(self, name: str, **values: str) -> str:
        return endpoint_url(self.config, name, **values)
