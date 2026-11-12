"""ABC iview service for show and individual video URLs."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import stat
import tempfile
import time
from collections.abc import Generator
from contextlib import contextmanager
from html import unescape
from http.cookiejar import CookieJar
from pathlib import Path
from typing import cast
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
import uuid

import fcntl

import click
from langcodes import Language

from unshackle.core.manifests import HLS
from unshackle.core.credential import Credential
from unshackle.core.search_result import SearchResult
from unshackle.core.service import Service
from unshackle.core.titles import Episode, Movie, Movies, Series, Title_T, Titles_T
from unshackle.core.tracks import Chapters, Subtitle, Tracks

from AUBC.pairing import DevicePairing, LinkedAccount


JsonObject = dict[str, object]
SESSION_LOCK_TIMEOUT = 60.0


def require_object(value: object, name: str) -> JsonObject:
    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        raise ValueError(f"ABC iview returned invalid {name}")
    return cast(JsonObject, value)


def require_list(value: object, name: str) -> list[object]:
    if not isinstance(value, list):
        raise ValueError(f"ABC iview returned invalid {name}")
    return value


def optional_object(value: object, name: str) -> JsonObject:
    """Read an optional object the provider may send as null instead of omitting."""
    return require_object({} if value is None else value, name)


def require_string(value: object, name: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"ABC iview returned invalid {name}")
    return value


def require_positive_int(value: object, name: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise ValueError(f"ABC iview returned invalid {name}")
    return value


class AUBC(Service):
    """Fetch ABC iview metadata, HLS tracks, and captions."""

    AUTH_METHODS = ("pairing",)
    ANONYMOUS_SEARCH = True
    GEOFENCE = ("AU",)
    SIGNING_KEY = b"android.content.res.Resources"
    EPISODE_TITLE_RE = re.compile(
        r"^(?:Series\s+|S)(?P<season>\d+)(?:\s+(?:Ep(?:isode)?|E)\s*(?P<number>\d+))?(?:\s+(?P<name>.+))?$",
        re.IGNORECASE,
    )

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
        super().__init__(ctx)

    def authenticate(
        self,
        cookies: CookieJar | None = None,
        credential: Credential | None = None,
    ) -> None:
        super().authenticate(cookies, credential)
        session_path = self._session_path()
        with self._session_file_lock(session_path):
            state = self._read_session_state(session_path) if session_path.exists() else None
            device_id = require_string(state.get("device_id"), "session device ID") if state else str(uuid.uuid4())
            pairing = self._device_pairing(device_id)
            if state is not None:
                linked_account = pairing.poll()
                if linked_account is not None:
                    saved_uid = require_string(state.get("uid"), "session account ID")
                    if linked_account.uid != saved_uid:
                        raise ValueError("ABC iview linked account does not match the saved session")
                    return
            linked_account = self._pair_interactively(pairing)
            self._write_session_state(
                session_path,
                {"device_id": device_id, "uid": linked_account.uid},
            )

    def _pair_interactively(self, pairing: DevicePairing) -> LinkedAccount:
        pairing.start()
        return self.wait_for_approval(
            f"Open {pairing.approval_url}, sign in, and enter ABC iview code {pairing.code}",
            pairing.poll,
            timeout=pairing.expires_in,
            interval=5,
        )

    def _device_pairing(self, device_id: str) -> DevicePairing:
        return DevicePairing(
            self.session,
            profile_url=require_string(self.config.get("profile_url"), "profile URL"),
            api_key=require_string(self.config.get("profile_api_key"), "profile API key"),
            device_id=device_id,
        )

    def _session_path(self) -> Path:
        configured_path = self.config.get("session_file")
        if not isinstance(configured_path, str) or not configured_path:
            raise ValueError("Configure services.AUBC.session_file before pairing ABC iview")
        return Path(configured_path).expanduser()

    @staticmethod
    @contextmanager
    def _session_file_lock(path: Path) -> Generator[None, None, None]:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        lock_path = path.with_name(f"{path.name}.lock")
        descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            os.fchmod(descriptor, 0o600)
            deadline = time.monotonic() + SESSION_LOCK_TIMEOUT
            while True:
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise ValueError("Timed out waiting for the ABC iview session lock") from None
                    time.sleep(0.05)
            yield
        finally:
            os.close(descriptor)

    @staticmethod
    def _read_session_state(path: Path) -> JsonObject:
        try:
            descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
            with os.fdopen(descriptor, encoding="utf-8") as session_file:
                file_stat = os.fstat(session_file.fileno())
                if not stat.S_ISREG(file_stat.st_mode) or stat.S_IMODE(file_stat.st_mode) != 0o600:
                    raise ValueError
                return require_object(json.load(session_file), "session file")
        except (OSError, TypeError, ValueError, json.JSONDecodeError):
            raise ValueError("ABC iview session_file must be valid JSON in a private 0600 file") from None

    @staticmethod
    def _write_session_state(path: Path, state: JsonObject) -> None:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
        try:
            os.fchmod(descriptor, 0o600)
            with os.fdopen(descriptor, "w", encoding="utf-8") as session_file:
                json.dump(state, session_file, separators=(",", ":"), sort_keys=True)
                session_file.write("\n")
                session_file.flush()
                os.fsync(session_file.fileno())
            os.replace(temporary_name, path)
        except BaseException:
            try:
                os.close(descriptor)
            except OSError:
                pass
            try:
                os.unlink(temporary_name)
            except FileNotFoundError:
                pass
            raise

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
        url = require_string(value, f"{name} URL")
        parsed = urlsplit(url)
        if parsed.scheme != "https" or not parsed.hostname:
            raise ValueError(f"ABC iview {name} URL must use HTTPS")
        return url

    @staticmethod
    def program(payload: JsonObject) -> JsonObject:
        for raw_entry in require_list(payload.get("playlist"), "playlist"):
            entry = require_object(raw_entry, "playlist entry")
            if entry.get("type") == "program":
                return entry
        raise ValueError("ABC iview returned no program stream")

    def search(self) -> Generator[SearchResult, None, None]:
        # Unshacklarr's "Find it on ABC iview" button: the public v2 keyword index (the same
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
            yield SearchResult(
                id_=url,
                title=unescape(raw_title),
                description=unescape(description) if isinstance(description, str) else None,
                label=label,
                url=url,
            )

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
                        data=title_data,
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
                    data=title_data,
                    description=description,
                )
            ]
        )

    def get_show_titles(self) -> Series:
        endpoints = require_object(self.config.get("endpoints"), "endpoint configuration")
        show_template = require_string(endpoints.get("show"), "show endpoint")
        season_template = require_string(endpoints.get("season"), "season endpoint")
        show_url = self.https_url(show_template.format(id=self.title_id), "show")
        response = self.session.get(
            show_url,
            params={"embed": "seriesList,selectedSeries", "include": "episodeNumber,seriesNumber"},
        )
        response.raise_for_status()
        payload = require_object(response.json(), "show catalogue")
        show_title = require_string(payload.get("title"), "show title")
        embedded = require_object(payload.get("_embedded"), "show catalogue")
        season_refs = require_list(embedded.get("seriesList"), "season list")
        selected = require_object(embedded.get("selectedSeries"), "selected season")
        selected_id = require_string(selected.get("id"), "selected season identity")
        if not season_refs:
            raise ValueError("ABC iview returned no seasons")

        episodes: list[Episode] = []
        seen_episode_ids: set[str] = set()
        for raw_ref in season_refs:
            ref = require_object(raw_ref, "season reference")
            season_id = require_string(ref.get("id"), "season identity")
            if season_id == selected_id:
                season = selected
            else:
                season = self.get_season(ref, season_template)
            for raw_episode in self.iter_season_episodes(season, season_template):
                episode = self.catalogue_episode(require_object(raw_episode, "episode"), show_title)
                if episode.id not in seen_episode_ids:
                    seen_episode_ids.add(episode.id)
                    episodes.append(episode)
        if not episodes:
            raise ValueError("ABC iview returned no episodes")
        return Series(episodes)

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

    def iter_season_episodes(self, season: JsonObject, season_template: str) -> list[object]:
        episodes: list[object] = []
        seen_pages: set[str] = set()
        page = season
        while True:
            embedded = require_object(page.get("_embedded"), "season catalogue")
            episode_block = require_object(embedded.get("videoEpisodes"), "episode catalogue")
            episodes.extend(require_list(episode_block.get("items"), "episode list"))
            raw_links = episode_block.get("_links")
            if raw_links is None:
                return episodes
            links = require_object(raw_links, "episode links")
            raw_next = links.get("next")
            if raw_next is None:
                return episodes
            next_link = require_object(raw_next, "next episode link")
            href = require_string(next_link.get("href"), "next episode link")
            if href in seen_pages:
                raise ValueError("ABC iview returned a repeated episode continuation")
            seen_pages.add(href)
            page = self.get_season_page(href, season_template)

    def catalogue_episode(self, item: JsonObject, show_title: str) -> Episode:
        video_id = require_string(item.get("id") or item.get("houseNumber"), "episode identity")
        season = require_positive_int(item.get("seriesNumber"), "season number")
        number = require_positive_int(item.get("episodeNumber"), "episode number")
        raw_title = require_string(item.get("title"), "episode title")
        match = self.EPISODE_TITLE_RE.fullmatch(raw_title)
        name = match.group("name") if match else item.get("displaySubtitle")
        if not isinstance(name, str) or not name:
            name = raw_title
        description = item.get("description")
        if description is not None and not isinstance(description, str):
            raise ValueError("ABC iview returned invalid description")
        return Episode(
            id_=video_id,
            service=self.__class__,
            title=unescape(show_title),
            season=season,
            number=number,
            name=unescape(name),
            language=Language.get("en-AU"),
            data={},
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
                for quality in ("1080", "720", "sd", "sd-low")
                if quality in hls_streams and isinstance(hls_streams[quality], str)
            ),
            None,
        )
        if manifest_url is None:
            raise ValueError("ABC iview returned no HLS manifest")

        signed_manifest_url = self.sign_manifest_url(manifest_url, title.id)
        language = Language.get(title.language or "en-AU")
        tracks = HLS.from_url(signed_manifest_url, session=self.session).to_tracks(language=language)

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

    def sign_manifest_url(self, manifest_url: str, house_number: str) -> str:
        endpoints = require_object(self.config.get("endpoints"), "endpoint configuration")
        signer_url = self.https_url(endpoints.get("signer"), "signer")
        device = require_string(self.config.get("device"), "device")
        timestamp = int(time.time())
        signer_path = urlsplit(signer_url).path
        unsigned_query = urlencode({"ts": timestamp, "hn": house_number, "d": device})
        signature = hmac.new(self.SIGNING_KEY, f"{signer_path}?{unsigned_query}".encode(), hashlib.sha256).hexdigest()
        response = self.session.get(
            signer_url,
            params={"ts": timestamp, "hn": house_number, "d": device, "sig": signature},
        )
        response.raise_for_status()
        token = require_string(response.text.strip(), "playback token")

        parsed_manifest = urlsplit(manifest_url)
        manifest_query = parse_qsl(parsed_manifest.query, keep_blank_values=True)
        manifest_query.append(("hdnea", token))
        return urlunsplit((*parsed_manifest[:3], urlencode(manifest_query), parsed_manifest.fragment))

    def get_chapters(self, title: Title_T) -> Chapters:
        return Chapters()
