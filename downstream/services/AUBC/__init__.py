"""ABC iview service for show and individual video URLs."""

from __future__ import annotations

import hashlib
import hmac
import re
import time
from collections.abc import Generator, Iterator
from html import unescape
from http.cookiejar import CookieJar
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
import uuid

import click
import requests
from langcodes import Language

from downstream.downloader.core.manifests import DASH, HLS
from downstream.downloader.core.cdm.detect import is_widevine_cdm
from downstream.downloader.core.constants import AnyTrack
from downstream.downloader.core.credential import Credential
from downstream.downloader.core.search_result import SearchResult
from downstream.downloader.core.service import Service
from downstream.downloader.core.titles import Episode, Movie, Movies, Series, Title_T, Titles_T
from downstream.downloader.core.tracks import Chapter, Chapters, Subtitle, Tracks, Video

from .pairing import DevicePairing, LinkedAccount
from downstream.services._common.payloads import (
    JsonObject,
    PayloadValidator,
    optional_https_url,
    make_search_result,
    with_artwork,
)
from downstream.services._common.provider_http import (
    ProviderRequestError,
    classify_error,
    load_manifest,
    load_manifest_tracks,
    manifest_tracks,
    request as provider_request,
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
    run_device_pairing,
)
from downstream.services._common.session_files import SessionStore


_PAYLOAD = PayloadValidator("ABC iview")
require_object = _PAYLOAD.object
require_list = _PAYLOAD.list
optional_object = _PAYLOAD.optional_object
require_string = _PAYLOAD.string
require_positive_int = _PAYLOAD.positive_int


class AUBC(Service):
    """Fetch ABC iview metadata, protected DASH or clear HLS tracks, and captions."""

    AUTH_METHODS = ("pairing",)
    ANONYMOUS_SEARCH = True
    ANONYMOUS_LIST_TITLES = True
    GEOFENCE = ("AU",)
    _sessions = SessionStore.from_config("AUBC")
    _auth_lifecycle = AuthLifecycle.descriptor()
    SIGNING_KEY = b"android.content.res.Resources"
    QUALITIES = ("1080", "720", "sd", "sd-low")
    EPISODE_TITLE_RE = re.compile(
        r"^(?:Series\s+|S)(?P<season>\d+)(?:\s+(?:Ep(?:isode)?|E)\s*(?P<number>\d+))?(?:\s+(?P<name>.+))?$",
        re.IGNORECASE,
    )
    CHAPTER_NAMES = {"recap": "Recap", "opening-credits": "Intro", "end-credits": "Credits"}
    # The core's chapter timestamps stop at 99:59:59.999.
    CHAPTER_LIMIT_SECONDS = 100 * 60 * 60

    @staticmethod
    @click.command(name="AUBC", short_help="https://iview.abc.net.au", help=__doc__)
    @click.argument("title", type=str)
    @click.pass_context
    def cli(ctx: click.Context, title: str) -> AUBC:
        return AUBC(ctx, title)

    def __init__(self, ctx: click.Context, title: str) -> None:
        try:
            self.title_type, self.title_id = self.parse_title_url(title)
        except ValueError:
            parsed = urlsplit(title)
            if parsed.netloc or title.lower().startswith(("http://", "https://")):
                raise
            # Serve's search route passes the user's free-text query; keep it for search() and
            # let get_titles keep failing closed on it. Colon titles like "Bluey: The Sign"
            # parse with a scheme-shaped prefix and are still free text.
            self.title_type, self.title_id = "query", title
        self.cdm = ctx.obj.cdm
        super().__init__(ctx)

    def authenticate(
        self,
        cookies: CookieJar | None = None,
        credential: Credential | None = None,
    ) -> None:
        super().authenticate(cookies, credential)
        checked_pairing: list[tuple[str, DevicePairing]] = []

        def inspect_saved(state: JsonObject) -> SavedSession[tuple[str, JsonObject] | None]:
            if not state:
                return SavedSession(SavedSessionStatus.INVALID)
            device_id = require_string(state.get("device_id"), "session device ID")
            return SavedSession(
                SavedSessionStatus.USABLE,
                identity=device_id,
                session=(device_id, state),
            )

        def install_saved(session: tuple[str, JsonObject] | None) -> bool:
            if session is None:
                return True
            device_id, state = session
            pairing = self._device_pairing(device_id)
            checked_pairing.append((device_id, pairing))
            linked_account = pairing.check()
            if linked_account is None:
                return False
            saved_uid = require_string(state.get("uid"), "session account ID")
            if linked_account.uid != saved_uid:
                raise ValueError("ABC iview linked account does not match the saved session")
            return True

        def pair(_prior: JsonObject | None) -> PairedResult[tuple[str, JsonObject] | None]:
            if checked_pairing:
                device_id, pairing = checked_pairing[-1]
            else:
                device_id = str(uuid.uuid4())
                pairing = self._device_pairing(device_id)
            linked_account = self._pair_interactively(pairing)
            return PairedResult(session=None, state={"device_id": device_id, "uid": linked_account.uid})

        PairedSessionCoordinator(
            self._sessions,
            self._auth_lifecycle,
            PairedSessionAdapter(
                inspect_saved=inspect_saved,
                install=install_saved,
                pair=pair,
            ),
            input_bridge=lambda: getattr(self, "_input_bridge", None),
        ).authenticate()

    def _pair_interactively(self, pairing: DevicePairing) -> LinkedAccount:
        def start() -> PairingPrompt[LinkedAccount]:
            pairing.start()
            return PairingPrompt(
                message=f"Open {pairing.approval_url}, sign in, and enter ABC iview code {pairing.code}",
                check=pairing.poll,
                timeout=pairing.expires_in,
                interval=5,
                url=pairing.approval_url,
                code=pairing.code,
                expires_at=pairing.expires_at,
            )

        return run_device_pairing(
            input_bridge=getattr(self, "_input_bridge", None),
            wait_for_approval=self.wait_for_approval,
            start=start,
        )

    def _device_pairing(self, device_id: str) -> DevicePairing:
        return DevicePairing(
            self.session,
            profile_url=require_string(self.config.get("profile_url"), "profile URL"),
            api_key=require_string(self.config.get("profile_api_key"), "profile API key"),
            device_id=device_id,
        )

    @staticmethod
    def parse_title_url(title: str) -> tuple[str, str]:
        parsed = urlsplit(title)
        if parsed.scheme != "https" or parsed.hostname != "iview.abc.net.au":
            raise ValueError("Expected an ABC iview show or video URL")
        video_match = re.fullmatch(r"(?:/[^/]+)*/video/(?P<id>[A-Za-z0-9]{4,})/?", parsed.path)
        if video_match:
            return "video", video_match.group("id")
        show_match = re.fullmatch(r"/show/(?P<id>[A-Za-z0-9_-]+)(?:/series/\d+)?/?", parsed.path)
        if show_match:
            return "show", show_match.group("id")
        raise ValueError("Expected an ABC iview show or video URL")

    @staticmethod
    def https_url(value: object, name: str) -> str:
        return _PAYLOAD.https_url(value, name)

    @staticmethod
    def program(payload: JsonObject) -> JsonObject:
        for raw_entry in require_list(payload.get("playlist"), "playlist"):
            entry = require_object(raw_entry, "playlist entry")
            if entry.get("type") == "program":
                return entry
        raise ValueError("ABC iview returned no program stream")

    def search(self) -> Generator[SearchResult, None, None]:
        # DownStream's "Find it on ABC iview" button: the public v2 keyword index (the same
        # endpoint the Kodi iView add-on uses), one result per show or one-off video, the id
        # being an iview URL the constructor accepts for list-titles.
        endpoints = require_object(self.config.get("endpoints"), "endpoint configuration")
        search_url = self.https_url(require_string(endpoints.get("search"), "search endpoint"), "search")
        response = self.session.get(search_url, params={"keyword": self.title_id})
        response.raise_for_status()
        results = require_object(require_object(response.json(), "search response").get("results"), "search results")
        seen: set[str] = set()
        for raw_item in require_list(results.get("items", []), "search items"):
            item = require_object(raw_item, "search item")
            entity = item.get("_entity")
            if entity not in ("show", "video"):
                continue
            raw_title = item.get("title") if entity == "show" else item.get("showTitle") or item.get("title")
            href = self._search_item_href(item, ("deeplink", "self") if entity == "show" else ("self",))
            if not isinstance(raw_title, str) or not raw_title or href is None:
                continue
            url = f"https://iview.abc.net.au{href}"
            try:
                self.parse_title_url(url)
            except ValueError:
                continue
            if url in seen:
                continue
            seen.add(url)
            description = item.get("description")
            label = None
            count = item.get("episodeCount")
            if entity == "show" and isinstance(count, int) and not isinstance(count, bool) and count > 0:
                label = f"{count} episode" if count == 1 else f"{count} episodes"
            yield make_search_result(
                SearchResult,
                id_=url,
                title=unescape(raw_title),
                description=unescape(description) if isinstance(description, str) else None,
                label=label,
                url=url,
                image=self._search_image(item),
            )

    @staticmethod
    def _search_image(item: JsonObject) -> str | None:
        thumbnails = item.get("thumbnails")
        if isinstance(thumbnails, dict):
            for key in ("portraitTitled", "portrait", "squareOneThumbnail"):
                if (url := optional_https_url(thumbnails.get(key))) is not None:
                    return url
        return optional_https_url(item.get("thumbnail"))

    @staticmethod
    def _catalogue_image(
        images: object,
        *,
        preferred_types: tuple[str, ...],
        preferred_sources: tuple[str, ...] | None = None,
    ) -> str | None:
        if not isinstance(images, list):
            return None
        entries = [entry for entry in images if isinstance(entry, dict)]
        if preferred_sources is not None:
            scoped = [entry for entry in entries if entry.get("_source") in preferred_sources]
            if scoped:
                entries = scoped
        for image_type in preferred_types:
            for entry in entries:
                if entry.get("type") == image_type and (url := optional_https_url(entry.get("url"))) is not None:
                    return url
        for entry in entries:
            if (url := optional_https_url(entry.get("url"))) is not None:
                return url
        return None

    @staticmethod
    def _search_item_href(item: JsonObject, link_keys: tuple[str, ...]) -> str | None:
        links = item.get("_links")
        if not isinstance(links, dict):
            return None
        for key in link_keys:
            link = links.get(key)
            if isinstance(link, dict):
                href = link.get("href")
                if isinstance(href, str) and href.startswith("/"):
                    return href
        return None

    def get_titles(self) -> Titles_T:
        if self.title_type == "query":
            raise ValueError(f"Expected an ABC iview show or video URL, not the search query {self.title_id!r}")
        if self.title_type == "show":
            return self.get_show_titles()
        return self.titles_from_program(self.get_program(self.title_id))

    def get_program(self, video_id: str) -> JsonObject:
        endpoints = require_object(self.config.get("endpoints"), "endpoint configuration")
        metadata_template = require_string(endpoints.get("metadata"), "metadata endpoint")
        metadata_url = self.https_url(metadata_template.format(id=video_id), "metadata")
        response = self.session.get(metadata_url)
        response.raise_for_status()
        payload = require_object(response.json(), "metadata")

        returned_id = require_string(payload.get("episodeHouseNumber"), "video identity")
        if returned_id != video_id:
            raise ValueError(f"ABC iview returned {returned_id} instead of {video_id}")
        return payload

    def titles_from_program(self, payload: JsonObject) -> Titles_T:
        returned_id = require_string(payload.get("episodeHouseNumber"), "video identity")
        program = self.program(payload)
        # Single-video programme payloads omit cuePoints, so chapters only exist on show-catalogue episodes.
        title_data = {
            "streams": require_object(program.get("streams"), "stream groups"),
            "captions": optional_object(program.get("captions"), "captions"),
        }
        description = payload.get("description")
        if description is not None and not isinstance(description, str):
            raise ValueError("ABC iview returned invalid description")
        language = Language.get("en-AU")

        if payload.get("format") == "MOVIE":
            name = require_string(payload.get("seriesTitle") or payload.get("title"), "movie title")
            return Movies(
                [
                    Movie(
                        id_=returned_id,
                        service=self.__class__,
                        name=unescape(name),
                        language=language,
                        data=with_artwork(title_data, cover_url=payload.get("thumbnail")),
                        description=description,
                    )
                ]
            )

        series_name = require_string(payload.get("seriesTitle"), "series title")
        episode_title = require_string(payload.get("title") or series_name, "episode title")
        match = self.EPISODE_TITLE_RE.fullmatch(episode_title)
        season = int(match.group("season")) if match else 0
        number = int(match.group("number")) if match and match.group("number") else 0
        name = match.group("name") if match else episode_title
        catalogue_entry = self.catalogue_entry(payload, returned_id)
        series_cover_url: object = None
        fallback_cover: object = None
        if catalogue_entry is not None:
            season, number = catalogue_entry.season, catalogue_entry.number
            if isinstance(catalogue_entry.data, dict):
                series_cover_url = catalogue_entry.data.get("series_cover_url")
                fallback_cover = catalogue_entry.data.get("cover_url")
        return Series(
            [
                Episode(
                    id_=returned_id,
                    service=self.__class__,
                    title=unescape(series_name),
                    season=season,
                    number=number,
                    name=unescape(name) if name else None,
                    language=language,
                    data=with_artwork(
                        title_data,
                        cover_url=optional_https_url(payload.get("thumbnail")) or fallback_cover,
                        series_cover_url=series_cover_url,
                    ),
                    description=description,
                )
            ]
        )

    def catalogue_entry(self, payload: JsonObject, house_number: str) -> Episode | None:
        # The program payload has no season or episode number; the show catalogue does. Its href
        # is "programs/<show id>/<house number>". A one-off video has no seasons, so the title
        # rule stays as the fallback.
        href = payload.get("href")
        if not isinstance(href, str):
            return None
        match = re.fullmatch(rf"/?programs/(?P<show>[A-Za-z0-9_-]+)/{re.escape(house_number)}", href)
        if match is None:
            return None
        # Stop at the match so a later season that fails to load cannot discard it.
        classified: BaseException | None = None
        try:
            return next(
                (episode for episode in self.iter_show_episodes(match.group("show")) if episode.id == house_number),
                None,
            )
        except ValueError:
            return None
        except requests.RequestException as error:
            status = getattr(error.response, "status_code", None)
            if status is not None and 400 <= status < 500 and status != 429:
                # A real "no such show" answer: the title rule is the fallback.
                return None
            # An outage must fail the job: the title rule would save the episode under the wrong number.
            # The raw text names the request URL; raise outside except so __context__ drops it too.
            classified = classify_error(error, service="ABC iview", operation="show catalogue")
        if classified is not None:
            raise classified

    def get_show_titles(self) -> Series:
        return Series(self.show_episodes(self.title_id))

    def show_episodes(self, show_id: str) -> list[Episode]:
        episodes = list(self.iter_show_episodes(show_id))
        if not episodes:
            raise ValueError("ABC iview returned no episodes")
        return episodes

    def iter_show_episodes(self, show_id: str) -> Iterator[Episode]:
        endpoints = require_object(self.config.get("endpoints"), "endpoint configuration")
        show_template = require_string(endpoints.get("show"), "show endpoint")
        season_template = require_string(endpoints.get("season"), "season endpoint")
        show_url = self.https_url(show_template.format(id=show_id), "show")
        response = self.session.get(
            show_url,
            params={"embed": "seriesList,selectedSeries", "include": "episodeNumber,seriesNumber"},
        )
        response.raise_for_status()
        payload = require_object(response.json(), "show catalogue")
        show_title = require_string(payload.get("title"), "show title")
        show_cover_url = self._catalogue_image(
            payload.get("images"),
            preferred_types=("portrait-titled", "portrait", "thumb-titled", "thumb"),
        )
        embedded = require_object(payload.get("_embedded"), "show catalogue")
        season_refs = require_list(embedded.get("seriesList"), "season list")
        selected = require_object(embedded.get("selectedSeries"), "selected season")
        selected_id = require_string(selected.get("id"), "selected season identity")
        if not season_refs:
            raise ValueError("ABC iview returned no seasons")

        seen_episode_ids: set[str] = set()
        for raw_ref in season_refs:
            ref = require_object(raw_ref, "season reference")
            season_id = require_string(ref.get("id"), "season identity")
            if season_id == selected_id:
                season = selected
            else:
                season = self.get_season(ref, season_template)
            for raw_episode in self.iter_season_episodes(season, season_template):
                episode = self.catalogue_episode(
                    require_object(raw_episode, "episode"),
                    show_title,
                    series_cover_url=show_cover_url,
                )
                if episode.id not in seen_episode_ids:
                    seen_episode_ids.add(episode.id)
                    yield episode

    def get_season(self, ref: JsonObject, season_template: str) -> JsonObject:
        links = require_object(ref.get("_links"), "season links")
        self_link = require_object(links.get("self"), "season link")
        href = require_string(self_link.get("href"), "season link")
        return self.get_season_page(href, season_template)

    def get_season_page(self, href: str, season_template: str) -> JsonObject:
        parsed = urlsplit(href)
        if parsed.scheme or parsed.netloc or not parsed.path.startswith("/series/"):
            raise ValueError("ABC iview returned invalid season link")
        season_url = self.https_url(season_template.format(path=href), "season")
        response = self.session.get(season_url, params={"include": "episodeNumber,seriesNumber"})
        response.raise_for_status()
        return require_object(response.json(), "season catalogue")

    def iter_season_episodes(self, season: JsonObject, season_template: str) -> Iterator[object]:
        seen_pages: set[str] = set()
        page = season
        while True:
            embedded = require_object(page.get("_embedded"), "season catalogue")
            episode_block = require_object(embedded.get("videoEpisodes"), "episode catalogue")
            yield from require_list(episode_block.get("items"), "episode list")
            raw_links = episode_block.get("_links")
            if raw_links is None:
                return
            links = require_object(raw_links, "episode links")
            raw_next = links.get("next")
            if raw_next is None:
                return
            next_link = require_object(raw_next, "next episode link")
            href = require_string(next_link.get("href"), "next episode link")
            if href in seen_pages:
                raise ValueError("ABC iview returned a repeated episode continuation")
            seen_pages.add(href)
            page = self.get_season_page(href, season_template)

    def catalogue_episode(
        self,
        item: JsonObject,
        show_title: str,
        *,
        series_cover_url: str | None = None,
    ) -> Episode:
        video_id = require_string(item.get("id") or item.get("houseNumber"), "episode identity")
        season = require_positive_int(item.get("seriesNumber"), "season number")
        number = require_positive_int(item.get("episodeNumber"), "episode number")
        raw_title = require_string(item.get("title"), "episode title")
        match = self.EPISODE_TITLE_RE.fullmatch(raw_title)
        name: str | None
        # Leave bare numbered titles unnamed instead of falling back to displaySubtitle so filenames match video URLs.
        if match:
            name = match.group("name")
        else:
            subtitle = item.get("displaySubtitle")
            name = subtitle if isinstance(subtitle, str) and subtitle else raw_title
        description = item.get("description")
        if description is not None and not isinstance(description, str):
            raise ValueError("ABC iview returned invalid description")
        episode_cover_url = self._catalogue_image(
            item.get("images"),
            preferred_types=("thumb", "thumb-titled", "portrait-titled", "portrait"),
            preferred_sources=("video",),
        ) or optional_https_url(item.get("thumbnail"))
        cue_points = item.get("cuePoints")
        resolved_series_cover = series_cover_url or self._catalogue_image(
            item.get("images"),
            preferred_types=("portrait-titled", "portrait", "thumb-titled", "thumb"),
            preferred_sources=("show", "series"),
        )
        return Episode(
            id_=video_id,
            service=self.__class__,
            title=unescape(show_title),
            season=season,
            number=number,
            name=unescape(name) if name else None,
            language=Language.get("en-AU"),
            data=with_artwork(
                {"cue_points": cue_points} if isinstance(cue_points, list) else None,
                cover_url=episode_cover_url,
                series_cover_url=resolved_series_cover,
            ),
            description=description,
        )

    def get_tracks(self, title: Title_T) -> Tracks:
        title_data = require_object(title.data, "title data")
        if "streams" not in title_data:
            program = self.program(self.get_program(title.id))
            title_data = {
                "streams": require_object(program.get("streams"), "stream groups"),
                "captions": optional_object(program.get("captions"), "captions"),
            }
        stream_groups = require_object(title_data.get("streams"), "stream groups")
        language = Language.get(title.language or "en-AU")
        dash_error: BaseException | None = None
        try:
            tracks = self.dash_tracks(stream_groups, title.id, language)
        except (ProviderRequestError, ValueError) as error:
            if not {"hls-latest", "hls"} & stream_groups.keys():
                dash_error = error
            else:
                reason = error if isinstance(error, ProviderRequestError) else type(error).__name__
                self.log.warning(f"ABC iview protected DASH is unavailable, using clear HLS: {reason}")
            tracks = None
        if dash_error is not None:
            raise dash_error from None
        if tracks is None:
            tracks = self.hls_tracks(stream_groups, title.id, language)

        captions = optional_object(title_data.get("captions"), "captions")
        raw_caption_url = captions.get("src-vtt")
        if raw_caption_url is not None:
            caption_url = self.https_url(raw_caption_url, "caption")
            existing = next(
                (
                    subtitle
                    for subtitle in tracks.subtitles
                    if subtitle.url == caption_url
                    or (subtitle.codec == Subtitle.Codec.WebVTT and subtitle.language.language == language.language)
                ),
                None,
            )
            if existing:
                existing.cc = True
            else:
                tracks.add(
                    Subtitle(
                        url=caption_url,
                        language=language,
                        codec=Subtitle.Codec.WebVTT,
                        cc=True,
                        session=self.session,
                    ),
                    warn_only=True,
                )
        return tracks

    def dash_tracks(self, stream_groups: JsonObject, house_number: str, language: Language) -> Tracks | None:
        # Only the Widevine licence is implemented, so another CDM (or none) takes the clear HLS when offered.
        # Keep DASH when no HLS fallback exists so DownStream reports the missing Widevine CDM.
        if not is_widevine_cdm(self.cdm) and {"hls-latest", "hls"} & stream_groups.keys():
            return None
        codecs = self.track_request.codecs
        # An AVC-only request must not pick the HEVC group the core would then reject.
        names = ("mpegdash",) if codecs and Video.Codec.HEVC not in codecs else ("mpegdash-h265-cbcs", "mpegdash")
        groups = [stream_groups[name] for name in names if name in stream_groups]
        if not groups:
            return None
        # A broken group or URL is skipped, so it cannot hide a usable rendition in the other group.
        quality, manifest_url = next(
            (
                (quality, url)
                for streams in groups
                if isinstance(streams, dict)
                for quality in self.QUALITIES
                if (url := optional_https_url(streams.get(quality))) is not None
            ),
            (None, None),
        )
        if manifest_url is None:
            raise ValueError("ABC iview returned no DASH manifest")
        manifest = load_manifest(DASH, manifest_url, session=self.session, service="ABC iview")
        tracks = manifest_tracks(manifest, service="ABC iview", language=language, kind="DASH")
        if quality == "720" and urlsplit(manifest_url).path.endswith("/720.mpd"):
            tracks = self.probe_1080(manifest_url, manifest, language) or tracks
        # Fetched here only so a refused key falls back to HLS; it expires in about a minute.
        self.drm_customdata(house_number)
        return tracks

    def probe_1080(self, url_720: str, manifest_720: DASH, language: Language) -> Tracks | None:
        # Some titles list 720p as their best DASH rendition while a full 1080p sibling exists.
        parsed = urlsplit(url_720)
        url_1080 = urlunsplit(parsed._replace(path=parsed.path.removesuffix("720.mpd") + "1080.mpd"))
        try:
            manifest = load_manifest(DASH, url_1080, session=self.session, service="ABC iview")
            tracks = manifest_tracks(manifest, service="ABC iview", language=language, kind="DASH")
        except (ProviderRequestError, ValueError):
            return None
        duration = manifest.manifest.get("mediaPresentationDuration")
        if duration is None or duration != manifest_720.manifest.get("mediaPresentationDuration"):
            return None
        return tracks if any(video.height == 1080 for video in tracks.videos) else None

    def hls_tracks(self, stream_groups: JsonObject, house_number: str, language: Language) -> Tracks:
        hls_streams = next(
            (
                require_object(stream_groups[name], f"{name} streams")
                for name in ("hls-latest", "hls")
                if name in stream_groups
            ),
            None,
        )
        if hls_streams is None:
            raise ValueError("ABC iview returned no HLS streams")
        manifest_url = next(
            (
                self.https_url(hls_streams[quality], "HLS manifest")
                for quality in self.QUALITIES
                if quality in hls_streams and isinstance(hls_streams[quality], str)
            ),
            None,
        )
        if manifest_url is None:
            raise ValueError("ABC iview returned no HLS manifest")

        signed_manifest_url = self.sign_manifest_url(manifest_url, house_number)
        return load_manifest_tracks(
            HLS, signed_manifest_url, session=self.session, service="ABC iview", language=language
        )

    def drm_customdata(self, house_number: str) -> str:
        # The JWT carries only the client ID: a paired account identifier changes neither it nor the key.
        endpoints = require_object(self.config.get("endpoints"), "endpoint configuration")
        jwt_response = provider_request(
            self.session,
            "POST",
            self.https_url(endpoints.get("drm_jwt"), "DRM JWT"),
            service="ABC iview",
            operation="licence key request",
            raise_on_outage=True,
            data={"clientId": require_string(self.config.get("drm_client_id"), "DRM client ID")},
        )
        # Raise ValueError instead of HTTPError so non-200 anonymous DRM replies are not misread as sign-in failures.
        if jwt_response.status_code != 200:
            raise ValueError("ABC iview refused the DRM key request")
        jwt = require_string(require_object(jwt_response.json(), "DRM JWT").get("token"), "DRM JWT")
        key_template = require_string(endpoints.get("drm_key"), "DRM key endpoint")
        try:
            key_url = key_template.format(id=house_number)
        except (KeyError, ValueError):
            raise ValueError("ABC iview returned an invalid DRM key endpoint") from None
        key_response = provider_request(
            self.session,
            "GET",
            _PAYLOAD.https_url(
                key_url,
                "DRM key",
                hosts=("api.iview.abc.net.au",),
                message="ABC iview DRM key URL is not on the approved ABC host",
            ),
            service="ABC iview",
            operation="licence key request",
            raise_on_outage=True,
            headers={"Authorization": f"Bearer {jwt}"},
        )
        if key_response.status_code != 200:
            raise ValueError("ABC iview refused the DRM key request")
        return require_string(require_object(key_response.json(), "DRM key").get("license"), "DRM key")

    def get_widevine_license(self, *, challenge: bytes, title: Title_T, track: AnyTrack) -> bytes:
        endpoints = require_object(self.config.get("endpoints"), "endpoint configuration")
        response = provider_request(
            self.session,
            "POST",
            _PAYLOAD.https_url(
                endpoints.get("licence"),
                "licence",
                hosts=("widevine.keyos.com",),
                message="ABC iview licence URL is not on the approved KeyOS host",
            ),
            service="ABC iview",
            operation="licence request",
            raise_on_outage=True,
            data=challenge,
            headers={"customdata": self.drm_customdata(title.id)},
            # requests strips only Authorization on a cross-host redirect, so the DRM key would follow.
            allow_redirects=False,
        )
        if response.status_code != 200:
            raise ValueError("ABC iview refused the Widevine licence request")
        return response.content

    def sign_manifest_url(self, manifest_url: str, house_number: str) -> str:
        endpoints = require_object(self.config.get("endpoints"), "endpoint configuration")
        signer_url = self.https_url(endpoints.get("signer"), "signer")
        device = require_string(self.config.get("device"), "device")
        timestamp = int(time.time())
        signer_path = urlsplit(signer_url).path
        unsigned_query = urlencode({"ts": timestamp, "hn": house_number, "d": device})
        signature = hmac.new(self.SIGNING_KEY, f"{signer_path}?{unsigned_query}".encode(), hashlib.sha256).hexdigest()
        # The raw error texts carry the signed URL, whose "auth" path the API reads as a sign-in failure.
        response = provider_request(
            self.session,
            "GET",
            signer_url,
            service="ABC iview",
            operation="playback signing",
            raise_on_outage=True,
            params={"ts": timestamp, "hn": house_number, "d": device, "sig": signature},
        )
        if response.status_code >= 400:
            raise requests.HTTPError(f"ABC iview playback signing failed with HTTP {response.status_code}")
        token = require_string(response.text.strip(), "playback token")

        parsed_manifest = urlsplit(manifest_url)
        manifest_query = parse_qsl(parsed_manifest.query, keep_blank_values=True)
        manifest_query.append(("hdnea", token))
        return urlunsplit((*parsed_manifest[:3], urlencode(manifest_query), parsed_manifest.fragment))

    def get_chapters(self, title: Title_T) -> Chapters:
        cue_points = title.data.get("cue_points") if isinstance(title.data, dict) else None
        if not isinstance(cue_points, list):
            return Chapters()
        names_by_ms: dict[int, str] = {}
        for cue in cue_points:
            if not isinstance(cue, dict) or not isinstance(cue.get("type"), str):
                continue
            name = self.CHAPTER_NAMES.get(cue["type"])
            start = cue.get("start")
            # iview sends whole seconds; bool is an int subclass and is not a time.
            if name is None or type(start) is not int or not 0 <= start < self.CHAPTER_LIMIT_SECONDS:
                continue
            names_by_ms.setdefault(start * 1000, name)
        # Sorted, so a cue at 0 lands before Chapters adds its own unnamed Chapter(0).
        return Chapters(Chapter(ms, name) for ms, name in sorted(names_by_ms.items()))
