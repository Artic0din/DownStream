"""Amazon Prime Video service for title IDs and detail URLs."""

from __future__ import annotations

import base64
import hashlib
import json
import re
import secrets
import string
from collections.abc import Generator
from html.parser import HTMLParser
from http.cookiejar import CookieJar
from pathlib import PurePosixPath
from typing import cast
from urllib.parse import urljoin, urlsplit

import click
from langcodes import Language
from langcodes.tag_parser import LanguageTagError

from unshackle.core.cdm.detect import is_playready_cdm
from unshackle.core.constants import AnyTrack
from unshackle.core.credential import Credential
from unshackle.core.manifests import DASH
from unshackle.core.search_result import SearchResult
from unshackle.core.service import Service
from unshackle.core.titles import Episode, Movie, Movies, Series, Title_T, Titles_T
from unshackle.core.tracks import Chapter, Chapters, Subtitle, Tracks, Video


JsonObject = dict[str, object]


class SearchCardParser(HTMLParser):
    """Collect the server-rendered result cards of the Prime Video /search page.

    Each card is an <article data-card-title=… data-card-entity-type=…> whose first
    /detail/<title ID> anchor names the title. Cards never nest, so no depth tracking.
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.cards: list[dict[str, str]] = []
        self._current: dict[str, str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = {name: value or "" for name, value in attrs}
        if tag == "article" and "data-card-title" in attributes:
            self._current = {
                "title": attributes["data-card-title"],
                "entity_type": attributes.get("data-card-entity-type", ""),
                "href": "",
            }
        elif self._current is not None and tag == "a" and not self._current["href"]:
            href = attributes.get("href", "")
            # Cards can carry unrelated anchors (badges, actor links) before the detail
            # link, so keep the first /detail/ anchor rather than the first anchor.
            if "/detail/" in href:
                self._current["href"] = href

    def handle_endtag(self, tag: str) -> None:
        if tag == "article" and self._current is not None:
            self.cards.append(self._current)
            self._current = None


def require_object(value: object, label: str) -> JsonObject:
    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        raise ValueError(f"Amazon returned invalid {label}")
    return cast(JsonObject, value)


def require_list(value: object, label: str) -> list[object]:
    if not isinstance(value, list):
        raise ValueError(f"Amazon returned invalid {label}")
    return value


def optional_object(value: object, label: str) -> JsonObject:
    """Read an optional object the provider may send as null instead of omitting."""
    return require_object({} if value is None else value, label)


def require_string(value: object, label: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"Amazon returned invalid {label}")
    return value


class AMZN(Service):
    """Amazon Prime Video (https://www.primevideo.com).

    Accepts a Prime Video title ID or a full Amazon/Prime Video detail URL.
    Authentication uses browser cookies. This web-player integration supports
    DASH SDR playback; registered-device UHD and HDR flows are not included.
    """

    ALIASES = ("Amazon", "PrimeVideo")
    AUTH_METHODS = ("cookies",)
    ID_RE = re.compile(r"(?:[A-Z0-9]{10,32}|amzn1\.dv\.gti\.[a-z0-9-]{8,})", re.IGNORECASE)
    SEASON_SUFFIX_RE = re.compile(r"[\s:\-–—]+(?:Season|Series)\s+\d+\s*$", re.IGNORECASE)

    @staticmethod
    @click.command(name="AMZN", short_help="https://www.primevideo.com", help=__doc__)
    @click.argument("title", type=str)
    @click.pass_context
    def cli(ctx: click.Context, title: str) -> AMZN:
        return AMZN(ctx, title)

    def __init__(self, ctx: click.Context, title: str) -> None:
        try:
            self.title = self.parse_title(title)
        except ValueError:
            parsed = urlsplit(title)
            if parsed.netloc or title.lower().startswith(("http://", "https://")):
                raise
            # Bare free text is kept for search(); get_titles fails closed on it.
            self.title = title
        self.endpoints: dict[str, str] = {}
        self.marketplace_id = ""
        self.device_id = ""
        self.drm_type = "Widevine"
        super().__init__(ctx)
        headers = require_object(self.config.get("headers"), "header configuration")
        self.session.headers.update({name: require_string(value, f"{name} header") for name, value in headers.items()})
        self.drm_type = "PlayReady" if is_playready_cdm(ctx.obj.cdm) else "Widevine"

    @classmethod
    def parse_title(cls, value: str) -> str:
        if cls.ID_RE.fullmatch(value):
            return value

        parsed = urlsplit(value)
        hostname = (parsed.hostname or "").lower()
        valid_host = hostname == "primevideo.com" or hostname.endswith(".primevideo.com")
        amazon_domains = (
            "amazon.com",
            "amazon.com.au",
            "amazon.co.uk",
            "amazon.de",
            "amazon.fr",
            "amazon.es",
            "amazon.it",
            "amazon.co.jp",
            "amazon.com.br",
            "amazon.com.mx",
            "amazon.com.tr",
        )
        valid_host = valid_host or any(
            hostname == domain or hostname.endswith(f".{domain}") for domain in amazon_domains
        )
        match = re.search(r"/(?:detail|dp)/(?P<id>[^/?#]+)", parsed.path, re.IGNORECASE)
        if parsed.scheme != "https" or not valid_host or not match or not cls.ID_RE.fullmatch(match.group("id")):
            raise ValueError("Expected an Amazon Prime Video title ID or URL")
        return match.group("id")

    @staticmethod
    def _default_audio_language(playback_urls: JsonObject) -> Language | None:
        # None when Amazon names no single usable default; DASH.to_tracks then needs a language per stream.
        default_track_id = playback_urls.get("defaultAudioTrackId")
        audio_tracks = playback_urls.get("audioTracks")
        if not isinstance(default_track_id, str) or not isinstance(audio_tracks, list):
            return None
        languages: dict[str, Language] = {}
        for track in audio_tracks:
            if not isinstance(track, dict) or track.get("audioTrackId") != default_track_id:
                continue
            tag = track.get("languageCode")
            if not isinstance(tag, str):
                continue
            try:
                language = Language.get(tag.replace("_", "-"))
            except LanguageTagError:
                continue
            if language.is_valid() and language.language not in (None, "mul", "und", "zxx"):
                languages[str(language)] = language

        return next(iter(languages.values())) if len(languages) == 1 else None

    @staticmethod
    def _manifest_audio_language(dash: DASH) -> Language | None:
        # None unless every audio stream states the same language; an unlabelled stream must not inherit a guess.
        languages = {
            DASH.get_language(adaptation_set, representation)
            for adaptation_set in dash.manifest.iterfind("Period/AdaptationSet")
            for representation in adaptation_set.findall("Representation")
            if DASH.get_attr("contentType", adaptation_set, representation) == "audio"
            or str(DASH.get_attr("mimeType", adaptation_set, representation) or "").startswith("audio/")
        }
        return languages.pop() if len(languages) == 1 else None

    def authenticate(
        self,
        cookies: CookieJar | None = None,
        credential: Credential | None = None,
    ) -> None:
        super().authenticate(cookies, credential)
        if not cookies:
            raise EnvironmentError("Amazon Prime Video requires browser cookies")
        self.session.cookies.update(cookies)

        configured_endpoints = require_object(self.config.get("endpoints"), "endpoint configuration")
        home_url = self._https_url(configured_endpoints.get("home"), "home")
        home = self.session.get(home_url)
        home.raise_for_status()
        stack_matches = set(re.findall(r"\batv-ps(?:-(na|eu|fe))?\.primevideo\.com\b", home.text))
        if len(stack_matches) != 1:
            raise ValueError("Amazon Prime Video did not expose one playback region")
        stack = next(iter(stack_matches)) or "na"
        stacks = require_object(self.config.get("stacks"), "playback stack configuration")
        playback_host = require_string(stacks.get(stack), f"{stack} playback stack")

        self.endpoints = {
            "home": home_url,
            "details": self._https_url(configured_endpoints.get("details"), "details"),
            "search": self._https_url(configured_endpoints.get("search"), "search"),
            "widgets": self._https_url(configured_endpoints.get("widgets"), "widgets"),
            "metadata": self._https_url(configured_endpoints.get("metadata"), "metadata"),
            "playback": self._https_url(
                f"https://{playback_host}{configured_endpoints.get('playback', '')}", "playback"
            ),
            "widevine_license": self._https_url(
                f"https://{playback_host}{configured_endpoints.get('widevine_license', '')}",
                "Widevine licence",
            ),
            "playready_license": self._https_url(
                f"https://{playback_host}{configured_endpoints.get('playready_license', '')}",
                "PlayReady licence",
            ),
        }
        device_type = require_string(self.config.get("device_type"), "browser device type")
        configuration_path = require_string(configured_endpoints.get("configuration"), "configuration endpoint")
        configuration_url = self._https_url(f"https://{playback_host}{configuration_path}", "configuration")
        response = self.session.get(configuration_url, params={"deviceTypeID": device_type, "deviceID": "Web"})
        response.raise_for_status()
        request_context = require_object(
            require_object(response.json(), "configuration").get("requestContext"), "request context"
        )
        self.marketplace_id = require_string(request_context.get("marketplaceID"), "marketplace ID")
        user_agent = self.session.headers.get("User-Agent", "")
        self.device_id = hashlib.sha224(f"CustomerID{user_agent}".encode()).hexdigest()

    @staticmethod
    def _https_url(value: object, label: str) -> str:
        url = require_string(value, f"{label} URL")
        parsed = urlsplit(url)
        if parsed.scheme != "https" or not parsed.hostname:
            raise ValueError(f"Amazon {label} URL must use HTTPS")
        return url

    def _details(self, title_id: str, sections: tuple[str, ...]) -> JsonObject:
        response = self.session.get(
            self.endpoints["details"],
            params=[("titleID", title_id), ("isElcano", "1"), *(("sections", section) for section in sections)],
            headers={"Accept": "application/json"},
        )
        response.raise_for_status()
        payload = require_object(response.json(), "title response")
        widgets = require_object(payload.get("widgets"), "title widgets")
        if not require_object(widgets.get("productDetails"), "product details").get("detail"):
            degradations = payload.get("degradations")
            message = "title details are unavailable"
            if isinstance(degradations, list) and degradations and isinstance(degradations[0], dict):
                message = str(degradations[0].get("message") or message)
            raise ValueError(f"Amazon {message}")
        return widgets

    def search(self) -> Generator[SearchResult, None, None]:
        # Unshacklarr's "Find it on Prime Video" button: the signed-in /search page
        # server-renders the first grid of result cards as HTML (further pages only exist
        # as client-side RPC pagination), so the cards are the contract: data-card-title,
        # data-card-entity-type, and the /detail/<title ID> anchor.
        response = self.session.get(self.endpoints["search"], params={"phrase": self.title})
        response.raise_for_status()
        parser = SearchCardParser()
        parser.feed(response.text)
        parser.close()
        if not parser.cards:
            # Expired cookies redirect to the sign-in/challenge flow; an empty parse of
            # that page must not masquerade as "no results". Match URL paths only — the
            # query string can carry the searched phrase ("the signing" contains signin).
            final_url = getattr(response, "url", "") or ""
            history = getattr(response, "history", None) or []
            urls = [final_url, *(str(getattr(r, "url", "") or "") for r in history)]
            paths = [urlsplit(url).path.lower() for url in urls if url]
            if any("signin" in path or path.startswith("/ap/") or "captcha" in path for path in paths):
                raise ValueError(
                    "Amazon returned the sign-in/challenge flow instead of the search page — "
                    "refresh the Prime Video cookies"
                )

        seen: set[str] = set()
        for card in parser.cards:
            if card["entity_type"].strip().lower() in ("episode", "episodes"):
                # Episode detail pages have no season structure get_titles can list;
                # the show itself appears as its own card.
                continue
            href = card["href"]
            if href.startswith("//"):
                # Protocol-relative hrefs would smuggle a foreign host past validation:
                # prefixed with the primevideo.com origin, //evil.example/detail/<id> still
                # parses as a primevideo /detail link.
                continue
            try:
                # urljoin, not a "://" sniff: a relative href can carry :// inside its
                # own query string without being an absolute URL.
                title_id = self.parse_title(urljoin("https://www.primevideo.com", href))
            except ValueError:
                continue
            if title_id in seen:
                continue
            seen.add(title_id)
            yield SearchResult(
                id_=title_id,
                title=card["title"],
                label=card["entity_type"] or None,
                url=f"https://www.primevideo.com/detail/{title_id}",
            )

    def get_titles(self) -> Titles_T:
        if not self.ID_RE.fullmatch(self.title):
            raise ValueError(f"Amazon Prime Video titles must be a title ID or URL, not a search query: {self.title!r}")
        widgets = self._details(self.title, ("Atf", "Btf"))
        page_context = require_object(widgets.get("pageContext"), "page context")
        detail = require_object(
            require_object(widgets.get("productDetails"), "product details").get("detail"), "title detail"
        )
        page_type = require_string(page_context.get("subPageType"), "title type")

        if page_type in ("Movie", "Event"):
            year = detail.get("releaseYear")
            return Movies(
                [
                    Movie(
                        id_=require_string(detail.get("catalogId"), "catalog ID"),
                        service=self.__class__,
                        name=require_string(detail.get("title"), "title"),
                        year=year if isinstance(year, int) and not isinstance(year, bool) else None,
                        language=None,
                        data=detail,
                        description=detail.get("synopsis") if isinstance(detail.get("synopsis"), str) else None,
                    )
                ]
            )

        season_ids = [
            season.get("titleID")
            for raw_season in widgets.get("seasonSelector") or []
            if isinstance(raw_season, dict)
            for season in [cast(JsonObject, raw_season)]
            if isinstance(season.get("titleID"), str)
        ]
        if not season_ids:
            season_ids = [self.title]

        episodes: list[Episode] = []
        seen_ids: set[str] = set()
        for season_id in season_ids:
            season_widgets = widgets if season_id == self.title else self._details(season_id, ("Btf",))
            season_detail = require_object(
                require_object(season_widgets.get("productDetails"), "season product details").get("detail"),
                "season detail",
            )
            season_number = season_detail.get("seasonNumber")
            if not isinstance(season_number, int) or isinstance(season_number, bool):
                raise ValueError("Amazon returned invalid season number")
            show_name = require_string(
                season_detail.get("parentTitle")
                or self.SEASON_SUFFIX_RE.sub("", require_string(season_detail.get("title"), "season title")),
                "show title",
            )
            episode_list = require_object(season_widgets.get("episodeList"), "episode list")
            seen_page_tokens: set[str] = set()
            while True:
                for raw_episode in require_list(episode_list.get("episodes"), "episodes"):
                    episode = require_object(raw_episode, "episode")
                    episode_detail = require_object(episode.get("detail"), "episode detail")
                    episode_id = require_string(episode_detail.get("catalogId"), "episode catalog ID")
                    if episode_id in seen_ids:
                        continue
                    sequence = require_object(episode.get("self"), "episode identity").get("sequenceNumber")
                    if not isinstance(sequence, int) or isinstance(sequence, bool):
                        raise ValueError("Amazon returned invalid episode number")
                    year = episode_detail.get("releaseYear")
                    episodes.append(
                        Episode(
                            id_=episode_id,
                            service=self.__class__,
                            title=show_name,
                            season=season_number,
                            number=sequence,
                            name=require_string(episode_detail.get("title"), "episode title"),
                            year=year if isinstance(year, int) and not isinstance(year, bool) else None,
                            language=None,
                            data=episode,
                            description=(
                                episode_detail.get("synopsis")
                                if isinstance(episode_detail.get("synopsis"), str)
                                else None
                            ),
                        )
                    )
                    seen_ids.add(episode_id)

                pagination = require_list(
                    optional_object(episode_list.get("actions"), "episode actions").get("pagination", []),
                    "episode pagination",
                )
                next_page_token = next(
                    (
                        require_string(action.get("token"), "episode pagination token")
                        for raw_action in pagination
                        for action in [require_object(raw_action, "episode pagination action")]
                        if action.get("tokenType") == "NextPage"
                    ),
                    None,
                )
                if next_page_token is None:
                    break
                if next_page_token in seen_page_tokens:
                    raise ValueError("Amazon repeated an episode pagination token")
                seen_page_tokens.add(next_page_token)
                episode_list = self._episode_page(season_id, next_page_token)
        if not episodes:
            raise ValueError("Amazon returned no episodes")
        return Series(episodes)

    def _episode_page(self, title_id: str, page_token: str) -> JsonObject:
        response = self.session.get(
            self.endpoints["widgets"],
            params={
                "titleID": title_id,
                "isTvodOnRow": "1",
                "widgets": json.dumps([{"widgetType": "EpisodeList", "widgetToken": page_token}]),
            },
            headers={"Accept": "application/json"},
        )
        response.raise_for_status()
        widgets = require_object(require_object(response.json(), "episode page").get("widgets"), "episode widgets")
        return require_object(widgets.get("episodeList"), "episode list")

    def _playback_envelope(self, title: Title_T) -> str:
        request_id = "".join(secrets.choice(string.ascii_uppercase + string.digits) for _ in range(20))
        response = self.session.get(
            self.endpoints["metadata"],
            params={
                "metadataToEnrich": json.dumps(
                    {
                        "placement": "HOVER",
                        "playback": "true",
                        "preroll": "true",
                        "trailer": "true",
                        "watchlist": "true",
                    }
                ),
                "titleIDsToEnrich": json.dumps([title.id]),
                "currentUrl": self.endpoints["home"],
            },
            headers={"device-memory": "8", "x-amzn-requestid": request_id, "x-requested-with": "XMLHttpRequest"},
        )
        response.raise_for_status()
        enrichments = require_object(
            require_object(response.json(), "metadata response").get("enrichments"), "enrichments"
        )
        enrichment = require_object(enrichments.get(title.id), "title enrichment")
        actions = require_list(enrichment.get("playbackActions", []), "playback actions")
        for raw_action in actions:
            action = require_object(raw_action, "playback action")
            metadata = require_object(action.get("playbackExperienceMetadata", {}), "playback experience")
            envelope = metadata.get("playbackEnvelope")
            if isinstance(envelope, str) and envelope:
                return envelope

        cues = enrichment.get("entitlementCues")
        message = "the account is not entitled to this title"
        if isinstance(cues, dict):
            focus = cues.get("focusMessage")
            if isinstance(focus, dict) and isinstance(focus.get("message"), str):
                message = focus["message"]
            elif isinstance(focus, str) and focus:
                message = focus
        raise click.ClickException(f"Amazon did not provide full-title playback: {message}")

    def _playback_body(self, title: Title_T, envelope: str) -> JsonObject:
        codec = "H264"
        requested_codecs = getattr(getattr(self, "track_request", None), "codecs", [])
        if requested_codecs and requested_codecs != [Video.Codec.AVC]:
            raise ValueError("Amazon web playback currently supports AVC video only")
        requested_ranges = getattr(getattr(self, "track_request", None), "ranges", [Video.Range.SDR])
        if requested_ranges != [Video.Range.SDR]:
            raise ValueError("Amazon web playback currently supports SDR video only")
        technology = {
            "bitrateAdaptations": ["CVBR", "CBR"],
            "codecs": [codec],
            "drmKeyScheme": "SingleKey" if self.drm_type == "PlayReady" else "DualKey",
            "drmType": self.drm_type,
            "dynamicRangeFormats": "None",
            "fragmentRepresentations": ["ByteOffsetRange", "SeparateFile"],
            "frameRates": ["Standard"],
            "stitchType": "MultiPeriod",
            "segmentInfoType": "Base",
            "timedTextRepresentations": ["NotInManifestNorStream", "SeparateStreamInManifest"],
            "trickplayRepresentations": ["NotInManifestNorStream"],
            "variableAspectRatio": "supported",
        }
        return {
            "globalParameters": {
                "deviceCapabilityFamily": "WebPlayer",
                "playbackEnvelope": envelope,
                "capabilityDiscriminators": {
                    "operatingSystem": {"name": "Windows", "version": "10.0"},
                    "middleware": {"name": "EdgeNext", "version": "136.0.0.0"},
                    "nativeApplication": {"name": "EdgeNext", "version": "136.0.0.0"},
                    "hfrControlMode": "Legacy",
                    "displayResolution": {"height": 2304, "width": 4096},
                },
            },
            "auditPingsRequest": {},
            "playbackDataRequest": {},
            "timedTextUrlsRequest": {"supportedTimedTextFormats": ["TTMLv2", "DFXP"]},
            "trickplayUrlsRequest": {},
            "transitionTimecodesRequest": {},
            "vodPlaybackUrlsRequest": {
                "device": {
                    "hdcpLevel": "1.4",
                    "maxVideoResolution": "1080p",
                    "supportedStreamingTechnologies": ["DASH"],
                    "streamingTechnologies": {"DASH": technology},
                    "displayWidth": 4096,
                    "displayHeight": 2304,
                },
                "ads": {"sitePageUrl": "", "gdpr": {"enabled": "false", "consentMap": {}}},
                "playbackCustomizations": {},
                "playbackSettingsRequest": {
                    "firmware": "UNKNOWN",
                    "playerType": "html5",
                    "responseFormatVersion": "1.0.0",
                    "titleId": title.id,
                },
            },
            "vodXrayMetadataRequest": {"xrayDeviceClass": "normal", "xrayPlaybackMode": "playback"},
        }

    def get_tracks(self, title: Title_T) -> Tracks:
        envelope = self._playback_envelope(title)
        device_type = require_string(self.config.get("device_type"), "browser device type")
        params = {
            "deviceID": self.device_id,
            "deviceTypeID": device_type,
            "gascEnabled": "true",
            "marketplaceID": self.marketplace_id,
            "uxLocale": "en_EN",
            "firmware": 1,
            "titleId": title.id,
            "nerid": "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(24)),
        }
        response = self.session.post(
            self.endpoints["playback"],
            params=params,
            data=json.dumps(self._playback_body(title, envelope)),
        )
        response.raise_for_status()
        playback = require_object(response.json(), "playback response")
        if playback.get("globalError"):
            raise RuntimeError(f"Amazon playback failed: {playback['globalError']}")
        errors = playback.get("errorsByResource")
        if errors:
            raise RuntimeError(f"Amazon playback failed: {errors}")
        session_handoff_token = require_string(
            require_object(playback.get("sessionization"), "playback session").get("sessionHandoffToken"),
            "session handoff token",
        )
        playback_urls = require_object(
            require_object(
                require_object(playback.get("vodPlaybackUrls"), "playback URLs").get("result"), "playback result"
            ).get("playbackUrls"),
            "playback URL result",
        )
        metadata = require_object(playback_urls.get("urlMetadata"), "playback URL metadata")
        if metadata.get("streamingProtocol") != "DASH":
            raise ValueError("Amazon returned an unsupported playback protocol")
        candidates = [
            require_object(item, "manifest") for item in require_list(playback_urls.get("urlSets"), "manifest URLs")
        ]
        manifest = next(
            (candidate for candidate in candidates if "akamai" in str(candidate.get("cdn", "")).lower()),
            candidates[0] if candidates else None,
        )
        if manifest is None:
            raise ValueError("Amazon returned no DASH manifest")
        manifest_url = self._https_url(manifest.get("url"), "manifest")
        dash = DASH.from_url(url=manifest_url, session=self.session)
        title.language = (
            title.language or self._default_audio_language(playback_urls) or self._manifest_audio_language(dash)
        )
        tracks = dash.to_tracks(language=title.language)
        for track in tracks:
            track_data = require_object(track.data, "track data")
            amzn_data = require_object(track_data.setdefault("amzn", {}), "Amazon track data")
            amzn_data["playback_envelope"] = envelope
            amzn_data["session_handoff_token"] = session_handoff_token

        timed_text = require_object(
            optional_object(playback.get("timedTextUrls"), "timed text").get("result", {}), "timed text result"
        )
        subtitle_entries = require_list(timed_text.get("subtitleUrls", []), "subtitles") + require_list(
            timed_text.get("forcedNarrativeUrls", []), "forced subtitles"
        )
        for raw_subtitle in subtitle_entries:
            subtitle = require_object(raw_subtitle, "subtitle")
            subtitle_url = self._https_url(subtitle.get("url"), "subtitle")
            if any(existing.url == subtitle_url for existing in tracks.subtitles):
                continue
            suffix = PurePosixPath(urlsplit(subtitle_url).path).suffix.lower()
            codec = (
                Subtitle.Codec.WebVTT
                if suffix == ".vtt"
                else Subtitle.Codec.SubRip
                if suffix == ".srt"
                else Subtitle.Codec.TimedTextMarkupLang
            )
            subtitle_type = require_string(subtitle.get("type"), "subtitle type")
            tracks.add(
                Subtitle(
                    id_=f"{subtitle.get('trackGroupId', '')}_{subtitle.get('languageCode', '')}_{subtitle_type}_{subtitle.get('subtype', '')}",
                    url=subtitle_url,
                    language=require_string(subtitle.get("languageCode"), "subtitle language"),
                    codec=codec,
                    forced="ForcedNarrative" in subtitle_type,
                    sdh=subtitle_type.lower() == "sdh",
                    session=self.session,
                ),
                warn_only=True,
            )
        title_data = require_object(title.data, "title data")
        transition_result = require_object(
            optional_object(playback.get("transitionTimecodes"), "transition timecodes").get("result", {}),
            "transition result",
        )
        title_data["amzn_transitions"] = require_list(transition_result.get("events", []), "transition events")
        return tracks

    def get_widevine_service_certificate(self, **_: object) -> str | None:
        certificate = self.config.get("certificate")
        return certificate if isinstance(certificate, str) and certificate else None

    def _licence_error_detail(self, response: object) -> str:
        """Surface Amazon's rejection reason without logging challenges, tokens, or keys."""
        try:
            payload = response.json()  # type: ignore[attr-defined]
        except Exception:
            text = getattr(response, "text", "")
            return f": {text[:300]}" if isinstance(text, str) and text.strip() else ""
        if not isinstance(payload, dict):
            return ""
        for key in ("message", "errorMessage", "errorCode", "error"):
            value = payload.get(key)
            if isinstance(value, str) and value.strip():
                return f": {value.strip()}"
            if isinstance(value, dict):
                nested = value.get("message") or value.get("code")
                if isinstance(nested, str) and nested.strip():
                    return f": {nested.strip()}"
        errors = payload.get("errorsByResource")
        if isinstance(errors, dict) and errors:
            first = next(iter(errors.values()))
            if isinstance(first, str) and first.strip():
                return f": {first.strip()}"
            if isinstance(first, dict):
                nested = first.get("message") or first.get("code")
                if isinstance(nested, str) and nested.strip():
                    return f": {nested.strip()}"
        return ""

    def _license(self, system: str, challenge: bytes | str, title: Title_T, track: AnyTrack) -> str:
        track_data = require_object(track.data, "track data")
        amzn_data = require_object(track_data.get("amzn"), "track licence data")
        envelope = require_string(amzn_data.get("playback_envelope"), "playback envelope")
        session_handoff_token = require_string(amzn_data.get("session_handoff_token"), "session handoff token")
        device_type = require_string(self.config.get("device_type"), "browser device type")
        challenge_bytes = challenge.encode() if isinstance(challenge, str) else challenge
        # Amazon's web GetWidevineLicense body expects sessionHandoff (value still comes from
        # sessionization.sessionHandoffToken). sessionHandoffToken as a body key is rejected.
        body: JsonObject = {
            "playbackEnvelope": envelope,
            "licenseChallenge": base64.b64encode(challenge_bytes).decode(),
            "deviceCapabilityFamily": "WebPlayer",
            "sessionHandoff": session_handoff_token,
        }
        if system == "widevine":
            body["includeHdcpTestKey"] = True
        response = self.session.post(
            self.endpoints[f"{system}_license"],
            params={
                "deviceID": self.device_id,
                "deviceTypeID": device_type,
                "gascEnabled": "true",
                "marketplaceID": self.marketplace_id,
                "uxLocale": "en_EN",
                "firmware": 1,
                "titleId": title.id,
            },
            json=body,
            headers={
                "Accept": "application/json",
                "Content-Type": "application/json; charset=utf-8",
                "x-gasc-enabled": "true",
                "x-request-priority": "CRITICAL",
            },
        )
        status = getattr(response, "status_code", 200)
        if isinstance(status, int) and status >= 400:
            raise RuntimeError(f"Amazon {system} licence HTTP {status}{self._licence_error_detail(response)}")
        response.raise_for_status()
        payload = require_object(response.json(), "licence response")
        if payload.get("errorsByResource") or payload.get("error"):
            raise RuntimeError(f"Amazon rejected the {system} licence request{self._licence_error_detail(response)}")
        key = "widevineLicense" if system == "widevine" else "playReadyLicense"
        licence = require_object(payload.get(key), f"{system} licence").get("license")
        return require_string(licence, f"{system} licence")

    def get_widevine_license(self, *, challenge: bytes, title: Title_T, track: AnyTrack) -> str:
        return self._license("widevine", challenge, title, track)

    def get_playready_license(self, *, challenge: bytes | str, title: Title_T, track: AnyTrack) -> str:
        return self._license("playready", challenge, title, track)

    def get_chapters(self, title: Title_T) -> Chapters:
        title_data = require_object(title.data, "title data")
        events = require_list(title_data.get("amzn_transitions", []), "transition events")

        def timestamp_ms(value: object) -> int | None:
            if not isinstance(value, (int, float)) or isinstance(value, bool):
                return None
            try:
                return int(value)
            except (OverflowError, ValueError):
                return None

        timed_events: list[tuple[int, JsonObject]] = []
        for raw_event in events:
            event = require_object(raw_event, "transition event")
            start = timestamp_ms(event.get("startTimeMs"))
            if start is None:
                continue
            timed_events.append((start, event))
        markers: list[tuple[int, str]] = []
        for start, event in sorted(timed_events, key=lambda item: item[0]):
            event_type = event.get("eventType")
            if event_type == "SKIP_INTRO":
                markers.append((start, "Intro"))
                end = timestamp_ms(event.get("endTimeMs"))
                if end is not None:
                    markers.append((end, "Main Content"))
            elif event_type == "SKIP_RECAP":
                markers.append((start, "Recap"))
            elif event_type == "END_CREDITS":
                markers.append((start, "Credits"))
        unique_markers: dict[int, str] = {}
        for timestamp, name in markers:
            existing = unique_markers.get(timestamp)
            if existing is None or (existing == "Main Content" and name != "Main Content"):
                unique_markers[timestamp] = name
        return Chapters([Chapter(timestamp=timestamp, name=name) for timestamp, name in unique_markers.items()])
