"""ABC iview service for individual video URLs."""

from __future__ import annotations

import hashlib
import hmac
import re
import time
from html import unescape
from typing import cast
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import click
from langcodes import Language

from unshackle.core.manifests import HLS
from unshackle.core.service import Service
from unshackle.core.titles import Episode, Movie, Movies, Series, Title_T, Titles_T
from unshackle.core.tracks import Chapters, Subtitle, Tracks


JsonObject = dict[str, object]


def require_object(value: object, name: str) -> JsonObject:
    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        raise ValueError(f"ABC iview returned invalid {name}")
    return cast(JsonObject, value)


def require_list(value: object, name: str) -> list[object]:
    if not isinstance(value, list):
        raise ValueError(f"ABC iview returned invalid {name}")
    return value


def require_string(value: object, name: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"ABC iview returned invalid {name}")
    return value


class AUBC(Service):
    """Fetch ABC iview metadata, HLS tracks, and captions."""

    AUTH_METHODS = ()
    GEOFENCE = ("AU",)
    SIGNING_KEY = b"android.content.res.Resources"
    EPISODE_TITLE_RE = re.compile(
        r"^Series\s+(?P<season>\d+)(?:\s+Ep\s+(?P<number>\d+))?(?:\s+(?P<name>.+))?$",
        re.IGNORECASE,
    )

    @staticmethod
    @click.command(name="AUBC", short_help="https://iview.abc.net.au", help=__doc__)
    @click.argument("title", type=str)
    @click.pass_context
    def cli(ctx: click.Context, title: str) -> AUBC:
        return AUBC(ctx, title)

    def __init__(self, ctx: click.Context, title: str) -> None:
        self.video_id = self.parse_title_url(title)
        super().__init__(ctx)

    @staticmethod
    def parse_title_url(title: str) -> str:
        parsed = urlsplit(title)
        match = re.fullmatch(r"(?:/[^/]+)*/video/(?P<id>[A-Za-z0-9]{4,})/?", parsed.path)
        if parsed.scheme != "https" or parsed.hostname != "iview.abc.net.au" or not match:
            raise ValueError("Expected an ABC iview video URL")
        return match.group("id")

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

    def get_titles(self) -> Titles_T:
        endpoints = require_object(self.config.get("endpoints"), "endpoint configuration")
        metadata_template = require_string(endpoints.get("metadata"), "metadata endpoint")
        metadata_url = self.https_url(metadata_template.format(id=self.video_id), "metadata")
        response = self.session.get(metadata_url)
        response.raise_for_status()
        payload = require_object(response.json(), "metadata")

        returned_id = require_string(payload.get("episodeHouseNumber"), "video identity")
        if returned_id != self.video_id:
            raise ValueError(f"ABC iview returned {returned_id} instead of {self.video_id}")

        program = self.program(payload)
        title_data = {
            "streams": require_object(program.get("streams"), "stream groups"),
            "captions": require_object(program.get("captions", {}), "captions"),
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

    def get_tracks(self, title: Title_T) -> Tracks:
        title_data = require_object(title.data, "title data")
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

        captions = require_object(title_data.get("captions", {}), "captions")
        raw_caption_url = captions.get("src-vtt")
        if raw_caption_url is not None:
            caption_url = self.https_url(raw_caption_url, "caption")
            existing = next(
                (
                    subtitle
                    for subtitle in tracks.subtitles
                    if subtitle.url == caption_url
                    or (
                        subtitle.codec == Subtitle.Codec.WebVTT
                        and subtitle.language.language == language.language
                    )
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
