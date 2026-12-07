"""Hayu service for show, season, and episode URLs."""

from __future__ import annotations

import json
import logging
import re
import threading
import time
import uuid
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from http.cookiejar import CookieJar
from urllib.parse import quote, unquote, urlsplit
from xml.etree import ElementTree

import click
import requests
from langcodes import Language
from langcodes.tag_parser import LanguageTagError
from requests import RequestException
from requests.adapters import HTTPAdapter

from downstream.downloader.core.authentication import (
    AuthenticationFailure,
    AuthenticationObservation,
    AuthenticationState,
)
from downstream.downloader.core.credential import Credential
from downstream.downloader.core.manifests import DASH
from downstream.downloader.core.search_result import SearchResult
from downstream.downloader.core.service import Service
from downstream.downloader.core.titles import Episode, Series, Title_T, Titles_T
from downstream.downloader.core.tracks import Audio, Chapters, Tracks, Video

from downstream.services._common.payloads import (
    JsonObject,
    PayloadValidator,
    optional_https_url,
    parse_secure_url,
    make_search_result,
    with_artwork,
)
from downstream.services._common.provider_http import load_manifest_tracks
from downstream.services._common import retry_log_filter  # noqa: F401
from downstream.services._common.session_files import SessionStore, ensure_user_present

from .pairing import DevicePairing, PairingDeniedError, authorize_paired_device


APPROVAL_URL = "https://www.hayu.com/pair"
_PAYLOAD = PayloadValidator("Hayu")
require_object = _PAYLOAD.object
require_list = _PAYLOAD.list
require_string = _PAYLOAD.string
_PLAYBACK_AUTH_REJECTIONS = {"invalidauthtoken", "invalidtoken"}
POSTER_IMAGE_KEYS = (
    "showtitle2x3",
    "showtitle3x4",
    "3x4",
    "showtitle4x3",
    "4x3",
    "showtitle16x9",
    "16x9",
    "showtitle1x1",
    "1x1",
    "2x1",
)


class _NoRedirectSession(requests.Session):
    """Avoid requests consuming redirect bodies while building Response.next."""

    def resolve_redirects(self, resp: object, req: object, **_kwargs: object) -> Generator[object, None, None]:
        return
        yield


class _PlaybackAuthRejectedError(ValueError):
    pass


@dataclass(frozen=True)
class _ConcurrencyLock:
    """The MPX stream lock a playback SMIL takes; Hayu allows one, so it must be released."""

    service_url: str
    lock_id: str
    sequence_token: str
    encrypted_lock: str


_CONCURRENCY_LOCK_FIELDS = ("concurrencyServiceUrl", "lockId", "lockSequenceToken", "lock")
_CONCURRENCY_UNLOCK_TIMEOUT = (2.0, 3.0)
_CONCURRENCY_UNLOCK_DEADLINE_SECONDS = 5.0
_CONCURRENCY_UNLOCK_MAX_BYTES = 65_536
_CONCURRENCY_UNLOCK_MAX_WORKERS = 4
_CONCURRENCY_UNLOCK_WORKERS = threading.BoundedSemaphore(_CONCURRENCY_UNLOCK_MAX_WORKERS)
_CONCURRENCY_SERVICE_PATH = re.compile(r"(?:/[A-Za-z0-9._-]+)*")


def require_int(value: object, name: str) -> int:
    return _PAYLOAD.integer(value, name, allow_whole_float=True)


def identifier(value: object, name: str) -> str:
    """Hayu ids are strings in list payloads but numbers in single-item payloads."""
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise ValueError(f"Hayu returned invalid {name}")
    text = str(value)
    if not text:
        raise ValueError(f"Hayu returned invalid {name}")
    return text


def _key_id(track: object) -> str | None:
    """The track's default_KID from its DASH Representation or AdaptationSet, normalised."""
    dash = getattr(track, "data", {}).get("dash") or {}
    for element in (dash.get("representation"), dash.get("adaptation_set")):
        for protection in element.findall("ContentProtection") if element is not None else []:
            key_id = protection.get("default_KID") or protection.get("{urn:mpeg:cenc:2013}default_KID")
            if key_id:
                return key_id.replace("-", "").lower()
    return None


class HAYU(Service):
    """Fetch Hayu title metadata, DASH tracks, and Widevine licences.

    Hayu is NBCUniversal's reality-TV SVOD on the Accedo One CMS, thePlatform
    MPX playback, and Gigya (SAP CDC) authentication. It is not sold in the US,
    so US IPs are refused. Authentication prefers a stored Android TV pairing,
    falls back to an exported browser session, and creates a pairing code when
    neither is available.
    """

    AUTH_METHODS = ("pairing", "cookies")
    GEOBLOCK = ("US",)
    ANONYMOUS_SEARCH = True
    HOSTS = ("hayu.com", "www.hayu.com")

    @staticmethod
    @click.command(name="HAYU", short_help="https://www.hayu.com", help=__doc__)
    @click.argument("title", type=str)
    @click.pass_context
    def cli(ctx: click.Context, title: str) -> HAYU:
        return HAYU(ctx, title)

    _sessions = SessionStore.from_config("HAYU", required=False)

    def __init__(self, ctx: click.Context, title: str) -> None:
        self.title = title
        try:
            self.content_type, self.content_id = self.parse_title(title)
        except ValueError:
            parsed = urlsplit(title)
            if parsed.netloc or title.lower().startswith(("http://", "https://")):
                raise
            # Bare free text is kept for search(); get_titles fails closed on it.
            self.content_type, self.content_id = "query", title
        self._glt: str | None = None
        self._jwt: str | None = None
        self._jwt_exp: int = 0
        self._mpx_token: str | None = None
        self._mpx_exp: float = 0.0
        self._mpx_auth_method: str | None = None
        self._paired_state_denied = False
        super().__init__(ctx)

    @classmethod
    def parse_title(cls, title: str) -> tuple[str, str]:
        parsed = urlsplit(title)
        if parsed.scheme != "https" or parsed.hostname not in cls.HOSTS:
            raise ValueError("Expected a Hayu show, season, or episode URL")
        parts = [part for part in parsed.path.split("/") if part]
        if len(parts) == 2 and parts[0] == "show" and parts[1].isdigit():
            return "show", parts[1]
        if len(parts) == 3 and parts[0] == "show" and parts[2].isdigit() and parts[1] in {"season", "episode"}:
            return parts[1], parts[2]
        # Legacy /watch/episode/{show-slug}/{episode-slug}/{id} redirects to /show/episode/{id}.
        if len(parts) == 5 and parts[0] == "watch" and parts[1] == "episode" and parts[4].isdigit():
            return "episode", parts[4]
        raise ValueError("Expected a Hayu show, season, or episode URL")

    def endpoint(self, name: str, **values: str) -> str:
        endpoints = require_object(self.config.get("endpoints"), "endpoint configuration")
        return require_string(endpoints.get(name), f"{name} endpoint").format(**values)

    def _token_guard_seconds(self) -> int:
        mpx = require_object(self.config.get("mpx"), "MPX configuration")
        return require_int(mpx.get("token_guard_seconds"), "MPX token guard")

    def mpx_template(self, name: str, **values: str) -> str:
        mpx = require_object(self.config.get("mpx"), "MPX configuration")
        return require_string(mpx.get(name), f"MPX {name}").format(**values)

    def authenticate(self, cookies: CookieJar | None = None, credential: Credential | None = None) -> None:
        super().authenticate(cookies, credential)
        self.observe_authentication(
            AuthenticationObservation(AuthenticationState.READY, available_methods=self.AUTH_METHODS)
        )
        gigya = require_object(self.config.get("gigya"), "Gigya configuration")
        cookie_name = f"glt_{require_string(gigya.get('site_id'), 'Gigya site_id')}"
        source = cookies or self.session.cookies
        glt = next((cookie.value for cookie in source if cookie.name == cookie_name), None)
        gmid = next(
            (
                cookie.value
                for cookie in source
                if cookie.name == "gmid" and cookie.domain.lstrip(".") == "idp.hayu.com"
            ),
            None,
        )
        if glt and gmid:
            self.observe_authentication(
                AuthenticationObservation(AuthenticationState.SESSION_PRESENT, method="cookies")
            )
            if glt != self._glt:
                # A new login token means a new account: drop every token the old one minted.
                self._jwt = None
                self._jwt_exp = 0
                self._mpx_token = None
                self._mpx_exp = 0.0
                self._mpx_auth_method = None
            self._glt = glt
        paired = self._sessions.read()
        if paired is not None:
            self.observe_authentication(
                AuthenticationObservation(AuthenticationState.SESSION_PRESENT, method="pairing")
            )
            try:
                self._authenticate_paired(paired)
                self.observe_authentication(
                    AuthenticationObservation(AuthenticationState.AUTHENTICATED, method="pairing")
                )
                return
            except PairingDeniedError:
                self._paired_state_denied = True
                self.observe_authentication(
                    AuthenticationObservation(AuthenticationState.SESSION_REJECTED, method="pairing")
                )
        if not glt:
            if paired is not None:
                self.observe_authentication(AuthenticationObservation(AuthenticationState.REPAIRING, method="pairing"))
            self._pair_interactively()
            self.observe_authentication(AuthenticationObservation(AuthenticationState.AUTHENTICATED, method="pairing"))
            return
        if not gmid:
            raise ValueError("Hayu authentication cookies must include the idp.hayu.com gmid session cookie")
        if paired is not None:
            self.observe_authentication(
                AuthenticationObservation(
                    AuthenticationState.FALLBACK,
                    method="pairing",
                    next_method="cookies",
                    failure=AuthenticationFailure.AUTHENTICATION_REJECTED,
                )
            )
            self._authentication_recovery_method = "cookies"
        self._mpx_token = self.mpx_token()
        if paired is None:
            self.observe_authentication(AuthenticationObservation(AuthenticationState.AUTHENTICATED, method="cookies"))

    def _authenticate_paired(self, state: JsonObject) -> str:
        token, expires_at = authorize_paired_device(self.session, self.endpoint("pair_authorize"), state)
        guard = self._token_guard_seconds()
        self._mpx_token = token
        self._mpx_exp = expires_at - guard
        self._mpx_auth_method = "pairing"
        self._paired_state_denied = False
        return token

    def _pair_interactively(self) -> None:
        with self._sessions.lock() as session_path:
            if session_path is None:
                raise ValueError("Configure services.HAYU.session_file before pairing Hayu")
            saved_state = self._sessions.read(from_disk=True)
            if saved_state is not None:
                try:
                    self._authenticate_paired(saved_state)
                    return
                except PairingDeniedError:
                    self._paired_state_denied = True
            ensure_user_present(self._input_bridge)
            device_id = str(uuid.uuid4())
            pairing = DevicePairing(
                self.session,
                self.endpoint("pair_register", device_id=device_id),
                self.endpoint("pair_poll", did="{did}"),
            )
            pairing.start()
            timeout = pairing.remaining()
            if timeout <= 0:
                self.observe_authentication(AuthenticationObservation(AuthenticationState.TIMED_OUT, method="pairing"))
                raise TimeoutError("No approval within 0s")
            state = self.wait_for_approval(
                f"Open {APPROVAL_URL}, sign in, and enter code {pairing.pin}",
                pairing.poll,
                timeout=timeout,
                interval=5,
                url=APPROVAL_URL,
                code=pairing.pin,
            )
            # Persist the approved device credentials before exchanging tokens so a transient error cannot lose approval.
            self._sessions.write(state)
            self._authenticate_paired(state)

    def mpx_token(self) -> str:
        if self._mpx_token and time.time() < self._mpx_exp:
            self._complete_cookie_recovery()
            return self._mpx_token
        paired_rejected = False
        if not self._paired_state_denied:
            paired = self._sessions.read()
            if paired is not None:
                try:
                    return self._authenticate_paired(paired)
                except PairingDeniedError:
                    self._paired_state_denied = True
                    paired_rejected = True
                    self.observe_authentication(
                        AuthenticationObservation(AuthenticationState.SESSION_REJECTED, method="pairing")
                    )
        if not self._glt:
            raise ValueError("Hayu is not authenticated: no Gigya login token")
        if paired_rejected:
            self.observe_authentication(
                AuthenticationObservation(
                    AuthenticationState.FALLBACK,
                    method="pairing",
                    next_method="cookies",
                    failure=AuthenticationFailure.AUTHENTICATION_REJECTED,
                )
            )
            self._authentication_recovery_method = "cookies"
        response = self.session.post(
            self.endpoint("authorize"),
            headers={"Authorization": f"Bearer {self.gigya_jwt()}"},
            json={},
        )
        response.raise_for_status()
        payload = self.api_payload(response.json(), "authorize")
        self._mpx_token = require_string(payload.get("token"), "MPX token")
        duration = require_int(payload.get("duration"), "MPX token duration")
        self._mpx_exp = time.time() + duration - self._token_guard_seconds()
        self._mpx_auth_method = "cookies"
        self._complete_cookie_recovery()
        return self._mpx_token

    def _complete_cookie_recovery(self) -> None:
        if getattr(self, "_authentication_recovery_method", None) == "cookies" and self._mpx_auth_method == "cookies":
            self.observe_authentication(AuthenticationObservation(AuthenticationState.AUTHENTICATED, method="cookies"))
            self._authentication_recovery_method = None

    def _complete_cookie_playback_recovery(self) -> None:
        if (
            getattr(self, "_authentication_recovery_method", None) == "cookie_playback"
            and self._mpx_auth_method == "cookies"
        ):
            self.observe_authentication(AuthenticationObservation(AuthenticationState.AUTHENTICATED, method="cookies"))
            self._authentication_recovery_method = None

    def gigya_jwt(self) -> str:
        if self._jwt and time.time() < self._jwt_exp:
            return self._jwt
        gigya = require_object(self.config.get("gigya"), "Gigya configuration")
        # The web SDK posts the login token to the idp.hayu.com Gigya endpoint; the
        # browser's idp.hayu.com cookies (gmid, ucid) ride the shared session cookie jar.
        response = self.session.post(
            self.endpoint("jwt"),
            data={
                "APIKey": require_string(gigya.get("site_id"), "Gigya site ID"),
                "login_token": self.login_token(require_string(self._glt, "Gigya login token")),
                "expiration": require_int(gigya.get("jwt_expiration"), "Gigya JWT expiration"),
                "fields": require_string(gigya.get("jwt_fields"), "Gigya JWT fields"),
            },
        )
        response.raise_for_status()
        payload = self.api_payload(response.json(), "Gigya JWT")
        self._jwt = require_string(payload.get("id_token"), "Gigya JWT")
        self._jwt_exp = self.jwt_expiration(self._jwt)
        return self._jwt

    @staticmethod
    def login_token(glt: str) -> str:
        """The glt cookie is percent-encoded and ends with a |UUID= suffix; the web SDK
        percent-decodes the value and strips the suffix before posting it as login_token."""
        return unquote(glt).split("|", 1)[0]

    @staticmethod
    def jwt_expiration(token: str) -> int:
        """Read the exp claim without verifying; the token goes back to its issuer anyway."""
        claims = _PAYLOAD.jwt_claims(token, "Gigya JWT", message="Hayu returned an unreadable Gigya JWT")
        return require_int(claims.get("exp"), "Gigya JWT expiry")

    @staticmethod
    def api_payload(value: object, name: str) -> JsonObject:
        payload = require_object(value, f"{name} response")
        if payload.get("success") is False or require_int(payload.get("statusCode", 200), f"{name} status") >= 400:
            message = payload.get("message") or payload.get("errorMessage") or f"{name} request failed"
            raise ValueError(f"Hayu: {message}")
        return payload

    def search(self) -> Generator[SearchResult, None, None]:
        response = self.session.get(self.endpoint("search", query=quote(self.title, safe="")))
        response.raise_for_status()
        payload = self.api_payload(response.json(), "search")
        if payload.get("shows") is None:
            return
        shows = require_object(payload.get("shows"), "search shows")
        for item in require_list(shows.get("items") or [], "search results"):
            result = require_object(item, "search result")
            show_id = identifier(result.get("id"), "search result ID")
            url = f"https://www.hayu.com/show/{show_id}"
            try:
                parsed = self.parse_title(url)
            except ValueError:
                parsed = None
            if parsed != ("show", show_id):
                logging.getLogger("HAYU").warning(
                    "Hayu search skipped result %r; generated show URL was not accepted",
                    show_id,
                )
                continue
            yield make_search_result(
                SearchResult,
                # Use the full show URL as id_ because parse_title rejects bare numeric IDs.
                id_=url,
                title=require_string(result.get("title"), "search result title"),
                description=result.get("description") if isinstance(result.get("description"), str) else None,
                label="show",
                url=url,
                image=self._show_image(result),
            )

    @staticmethod
    def _show_image(container: object) -> str | None:
        if not isinstance(container, dict):
            return None
        images = container.get("images")
        if not isinstance(images, dict):
            return None
        for key in POSTER_IMAGE_KEYS:
            if (url := optional_https_url(images.get(key))) is not None:
                return url
        return None

    def get_titles(self) -> Titles_T:
        if self.content_type == "query":
            raise ValueError(f"Hayu titles must be a show, season, or episode URL, not a search query: {self.title!r}")
        series_cover_url: str | None = None
        if self.content_type == "show":
            show_title, language, series_cover_url, items = self.show_metadata(self.content_id)
        elif self.content_type == "season":
            items = self.season_items(self.content_id)
            first_episode = next((item for item in items if self.is_episode(item)), None)
            if first_episode is None:
                raise ValueError("Hayu returned a season with no episodes")
            show_title, show_id = self.episode_show(identifier(first_episode.get("id"), "episode ID"))
            try:
                language, series_cover_url = self.show_details(show_id)
            except (RequestException, ValueError):
                # The season and its episodes are already in hand: a failed show-page
                # lookup costs the language and poster, not the listing.
                language = None
                series_cover_url = None
        else:
            episode = self.episode(self.content_id)
            show = require_object(episode.get("show"), "episode show")
            show_title, language, series_cover_url, items = self.show_metadata(
                identifier(show.get("id"), "episode show ID")
            )
        episodes = [
            self.episode_title(item, show_title, language, series_cover_url=series_cover_url)
            for item in items
            if self.is_episode(item)
        ]
        if not episodes:
            # An empty listing reads as "no titles" to the scheduler, which then skips the show without an error.
            raise ValueError(f"Hayu returned no episodes for {show_title}")
        return Series(episodes)

    def show_metadata(self, show_id: str) -> tuple[str, Language | None, str | None, list[JsonObject]]:
        payload = self.show_payload(show_id)
        header = require_object(payload.get("header"), "show header")
        show = require_object(header.get("show"), "show")
        show_title = require_string(show.get("title"), "show title")
        language = self.availability_language(show)
        series_cover_url = self._show_image(show)
        items: list[JsonObject] = []
        for season in require_list(payload.get("seasons"), "show seasons"):
            entry = require_object(season, "show season")
            items.extend(self.season_items(identifier(entry.get("id"), "season ID")))
        return show_title, language, series_cover_url, items

    def show_details(self, show_id: str) -> tuple[Language | None, str | None]:
        header = require_object(self.show_payload(show_id).get("header"), "show header")
        show = require_object(header.get("show"), "show")
        return self.availability_language(show), self._show_image(show)

    @staticmethod
    def availability_language(show: JsonObject) -> Language | None:
        # The DASH manifest labels every track "und", so the availability list (en-AU,
        # en-GB, ...) is the only per-title language Hayu publishes. None when it names
        # no single language: an ambiguous list must not pick one.
        entries = show.get("availability")
        if not isinstance(entries, list):
            return None
        languages: dict[str, Language] = {}
        for entry in entries:
            if not isinstance(entry, str) or "-" not in entry:
                continue
            try:
                language = Language.get(entry.split("-", 1)[0])
            except LanguageTagError:
                continue
            if language.is_valid() and language.language not in (None, "mul", "und", "zxx"):
                languages[str(language)] = language
        return next(iter(languages.values())) if len(languages) == 1 else None

    def show_payload(self, show_id: str) -> JsonObject:
        response = self.session.get(self.endpoint("show", show_id=show_id), timeout=30)
        response.raise_for_status()
        return self.api_payload(response.json(), "show")

    def season_items(self, season_id: str) -> list[JsonObject]:
        response = self.session.get(self.endpoint("season", season_id=season_id))
        response.raise_for_status()
        payload = self.api_payload(response.json(), "season")
        return [
            require_object(item, "season episode") for item in require_list(payload.get("items"), "season episodes")
        ]

    def episode(self, episode_id: str) -> JsonObject:
        response = self.session.get(self.endpoint("episode", episode_id=episode_id))
        response.raise_for_status()
        return self.api_payload(response.json(), "episode")

    def episode_show(self, episode_id: str) -> tuple[str, str]:
        episode = self.episode(episode_id)
        show = require_object(episode.get("show"), "episode show")
        return (
            require_string(show.get("title"), "episode show title"),
            identifier(show.get("id"), "episode show ID"),
        )

    @staticmethod
    def is_episode(item: JsonObject) -> bool:
        # isAvailable is an auth-state flag (false for every item when anonymous), not a filter.
        return item.get("subtype") == "episode" and item.get("isTrailer") is not True

    def episode_title(
        self,
        item: JsonObject,
        show_title: str,
        language: Language | None,
        *,
        series_cover_url: str | None = None,
    ) -> Episode:
        return Episode(
            id_=identifier(item.get("id"), "episode ID"),
            service=self.__class__,
            title=show_title,
            season=require_int(item.get("tvSeasonNumber"), "episode season number"),
            number=require_int(item.get("tvSeasonEpisodeNumber"), "episode number"),
            name=item.get("episodeTitle") if isinstance(item.get("episodeTitle"), str) else None,
            language=language,
            data=with_artwork(
                {
                    "media_url": require_string(item.get("mediaUrl"), "episode media URL"),
                    # The title carries its own provenance so a cache hit, which never
                    # runs get_titles, knows the language was inferred.
                    "language_inferred": language is not None,
                },
                cover_url=item.get("image"),
                series_cover_url=series_cover_url,
            ),
        )

    def get_tracks(self, title: Title_T) -> Tracks:
        title_data = require_object(title.data, "title data")
        media_url = _PAYLOAD.https_url(
            require_string(title_data.get("media_url"), "episode media URL"),
            "episode media",
            hosts=("link.theplatform.eu",),
            message="Hayu episode media URL must use HTTPS on link.theplatform.eu",
        )
        try:
            token = self.mpx_token()
            manifest_url, release_pid = self._playback_smil(media_url, token)
        except _PlaybackAuthRejectedError:
            if self._mpx_auth_method != "pairing":
                raise
            self.observe_authentication(
                AuthenticationObservation(AuthenticationState.SESSION_REJECTED, method="pairing")
            )
            manifest_url, release_pid = self._retry_playback_with_cookies(media_url)
        except RequestException:
            raise ValueError("Hayu playback request failed") from None
        self._complete_cookie_playback_recovery()
        # The parser needs a fallback for unlabelled video; "unk" preserves the absence of evidence.
        tracks = load_manifest_tracks(
            DASH, manifest_url, session=self.session, service="Hayu", language=title.language or "unk"
        )
        inferred = bool(title_data.get("language_inferred"))
        for track in tracks:
            relabelled = (
                title.language is not None
                and isinstance(track, (Audio, Video))
                and str(track.language) in ("unk", "und")
            )
            if relabelled:
                # The manifest states no usable language (it carries "und" or "unk"), which
                # no -l/--v-lang request can match. The show's availability names the
                # language Hayu offers, so label the stream with it. Subtitles keep their
                # own language: it is independent of the spoken one.
                track.language = title.language
            if title.language is None or inferred:
                # The parser marks a stream original when it matches the fallback it was
                # given; an inferred language must clear that flag on every track, whether
                # or not this loop relabelled it.
                track.is_original_lang = False
            elif relabelled and isinstance(track, Audio):
                track.is_original_lang = True
            track.data["hayu_release_pid"] = release_pid
        # Newer episodes key each quality tier separately, and Hayu's licence leaves out the
        # top tier's own key for every device tried (L3 and L1, live 2026-11-18), so selecting
        # it ends in CEKNotFound. Leave out video above 720p whose key no 720p-or-lower video
        # shares; an episode under one key keeps its 1080p.
        # shortcut: assumes no device gets that key; revisit if one is ever issued it.
        videos = [track for track in tracks if isinstance(track, Video)]
        lower_keys = {_key_id(video) for video in videos if (video.height or 0) <= 720}
        unlicensed = [
            video
            for video in videos
            if (video.height or 0) > 720 and (key_id := _key_id(video)) is not None and key_id not in lower_keys
        ]
        if lower_keys and unlicensed:
            for video in unlicensed:
                tracks.videos.remove(video)
            logging.getLogger("HAYU").warning(
                "Hayu keys this episode's video above 720p separately and never licenses it: 720p is the maximum"
            )
        return tracks

    def _playback_smil(self, media_url: str, token: str) -> tuple[str, str]:
        try:
            response = self.session.get(self.mpx_template("release_url", media_url=media_url, auth_token=token))
            response.raise_for_status()
        # Strip RequestException context because release_url and license_url carry the MPX token in the query string.
        except RequestException:
            raise ValueError("Hayu playback request failed") from None
        smil = self._read_smil(response.content)
        lock = self._concurrency_lock(smil)
        try:
            return self._smil_playback(smil)
        finally:
            # The lock blocks the next SMIL request (Concurrency Restriction); the MPD and
            # licence requests still succeed after it is released.
            if lock is not None:
                self._release_concurrency_lock(lock, token)

    @staticmethod
    def _concurrency_lock(smil: ElementTree.Element) -> _ConcurrencyLock | None:
        meta = {
            element.get("name"): element.get("content")
            for head in smil
            if head.tag.rsplit("}", 1)[-1] == "head"
            for element in head
            if element.tag.rsplit("}", 1)[-1] == "meta"
        }
        values = [meta.get(name) or "" for name in _CONCURRENCY_LOCK_FIELDS]
        if not any(values):
            return None
        if not all(values):
            logging.getLogger("HAYU").warning("Hayu returned incomplete playback concurrency lock details")
            return None
        return _ConcurrencyLock(*values)

    @contextmanager
    def _unlock_session(self) -> Generator[_NoRedirectSession, None, None]:
        """Single-attempt HTTPS transport for best-effort lock cleanup (no retry stalls)."""
        transport = _NoRedirectSession()
        transport.mount("https://", HTTPAdapter(max_retries=0))
        transport.headers.update(self.session.headers)
        transport.proxies.update(self.session.proxies)
        transport.trust_env = self.session.trust_env
        transport.verify = self.session.verify
        transport.cert = self.session.cert
        try:
            yield transport
        finally:
            transport.close()

    def _post_concurrency_unlock(
        self,
        unlock_url: str,
        form: dict[str, str],
        *,
        deadline: float,
        cancelled: threading.Event,
    ) -> str | None:
        remaining = max(0.1, deadline - time.monotonic())
        timeout = (
            min(_CONCURRENCY_UNLOCK_TIMEOUT[0], remaining),
            min(_CONCURRENCY_UNLOCK_TIMEOUT[1], remaining),
        )
        try:
            with self._unlock_session() as transport:
                response = transport.post(
                    unlock_url,
                    data=form,
                    allow_redirects=False,
                    stream=True,
                    timeout=timeout,
                )
                with response:
                    if 300 <= response.status_code < 400:
                        return "Hayu playback concurrency lock release was redirected; the stream lock was not released"
                    response.raise_for_status()
                    body = bytearray()
                    for chunk in response.iter_content(chunk_size=4096):
                        if cancelled.is_set() or time.monotonic() >= deadline:
                            return "Hayu playback concurrency lock release timed out; the next playback may be refused"
                        body.extend(chunk)
                        if len(body) > _CONCURRENCY_UNLOCK_MAX_BYTES:
                            return "Hayu playback concurrency lock release failed; the next playback may be refused"
                    payload: object = json.loads(body)
        except (RequestException, ValueError):
            return "Hayu playback concurrency lock release failed; the next playback may be refused"
        if not isinstance(payload, dict) or payload.get("isException") is True:
            return "Hayu refused to release the playback concurrency lock; the next playback may be refused"
        return None

    def _release_concurrency_lock(self, lock: _ConcurrencyLock, token: str) -> None:
        log = logging.getLogger("HAYU")
        url = parse_secure_url(
            lock.service_url,
            domains=("theplatform.eu",),
            allow_port=False,
            allow_query=False,
            allow_fragment=False,
        )
        hostname = (url.hostname or "") if url is not None else ""
        path = url.path.rstrip("/") if url is not None else ""
        if (
            url is None
            or _CONCURRENCY_SERVICE_PATH.fullmatch(path) is None
            or any(part in {".", ".."} for part in path.split("/"))
        ):
            # The unlock carries the MPX token, so it only goes to thePlatform.
            log.warning("Hayu returned an untrusted playback concurrency service; the stream lock was not released")
            return
        unlock_url = f"https://{hostname}{path}/web/Concurrency/unlock"
        form = {
            "schema": "1.0",
            "form": "json",
            "_clientId": str(uuid.uuid4()),
            "_id": lock.lock_id,
            "_sequenceToken": lock.sequence_token,
            "_encryptedLock": lock.encrypted_lock,
            "token": token,
        }
        budget = _CONCURRENCY_UNLOCK_DEADLINE_SECONDS
        deadline = time.monotonic() + budget
        cancelled = threading.Event()
        slot = _CONCURRENCY_UNLOCK_WORKERS
        if not slot.acquire(blocking=False):
            log.warning("Hayu playback concurrency lock release skipped; an earlier unlock is still running")
            return
        result: list[str | None] = []

        def run() -> None:
            try:
                result.append(self._post_concurrency_unlock(unlock_url, form, deadline=deadline, cancelled=cancelled))
            finally:
                slot.release()

        worker = threading.Thread(target=run, daemon=True, name="hayu-concurrency-unlock")
        try:
            worker.start()
        except RuntimeError:
            slot.release()
            log.warning("Hayu playback concurrency lock release failed; the next playback may be refused")
            return
        worker.join(timeout=max(0.0, deadline - time.monotonic()))
        if worker.is_alive():
            cancelled.set()
            log.warning("Hayu playback concurrency lock release timed out; the next playback may be refused")
            return
        if result and result[0]:
            log.warning(result[0])

    def _retry_playback_with_cookies(self, media_url: str) -> tuple[str, str]:
        self._mpx_token = None
        self._mpx_exp = 0.0
        self._mpx_auth_method = None
        self._paired_state_denied = True
        if not self._glt:
            raise ValueError(
                "Hayu paired playback authentication was rejected and cookie fallback is unavailable"
            ) from None
        self.observe_authentication(
            AuthenticationObservation(
                AuthenticationState.FALLBACK,
                method="pairing",
                next_method="cookies",
                failure=AuthenticationFailure.AUTHENTICATION_REJECTED,
            )
        )
        self._authentication_recovery_method = "cookie_playback"
        try:
            token = self.mpx_token()
        except RequestException as error:
            if error.response is not None and error.response.status_code in {400, 401, 403}:
                raise ValueError(
                    "Hayu paired playback authentication was rejected and cookie authentication was rejected"
                ) from None
            raise ValueError("Hayu playback request failed") from None
        try:
            return self._playback_smil(media_url, token)
        except _PlaybackAuthRejectedError:
            raise ValueError("Hayu pairing and cookie playback authentication were rejected") from None

    @staticmethod
    def parse_smil(content: bytes) -> tuple[str, str]:
        return HAYU._smil_playback(HAYU._read_smil(content))

    @staticmethod
    def _read_smil(content: bytes) -> ElementTree.Element:
        try:
            return ElementTree.fromstring(content)
        except ElementTree.ParseError as error:
            raise ValueError("Hayu returned an unreadable playback SMIL") from error

    @staticmethod
    def _smil_playback(smil: ElementTree.Element) -> tuple[str, str]:
        # The web player's own parse: the first <video src> is the manifest, a bare <ref src>
        # is the fallback, and a <ref title> carries the provider's error (e.g. InvalidAuthToken).
        refs = [element for element in smil.iter() if element.tag.rsplit("}", 1)[-1] in {"video", "ref"}]
        media = next(
            (element for element in refs if element.tag.rsplit("}", 1)[-1] == "video" and element.get("src")),
            None,
        )
        if media is None:
            first = refs[0] if refs else None
            if first is not None and first.get("title"):
                title = require_string(first.get("title"), "playback error")
                if re.sub(r"\s+", "", title).casefold() in _PLAYBACK_AUTH_REJECTIONS:
                    raise _PlaybackAuthRejectedError(f"Hayu playback failed: {title}")
                raise ValueError(f"Hayu playback failed: {title}")
            if first is None or not first.get("src"):
                raise ValueError("Hayu returned a playback SMIL with no manifest")
            media = first
        manifest_url = require_string(media.get("src"), "manifest URL")
        tracking = next(
            (
                element.get("value")
                for element in smil.iter()
                if element.tag.rsplit("}", 1)[-1] == "param"
                and element.get("name") == "trackingData"
                and element.get("value")
            ),
            None,
        )
        release_pid = re.search(r"pid=([^|]+)", tracking or "")
        if not release_pid:
            raise ValueError("Hayu returned a playback SMIL with no releasePid")
        return manifest_url, release_pid.group(1)

    def get_chapters(self, title: Title_T) -> Chapters:
        return Chapters()

    def get_widevine_license(self, *, challenge: bytes, title: Title_T, track: object) -> bytes:
        release_pid = require_string(getattr(track, "data", {}).get("hayu_release_pid"), "release PID")
        for retried in (False, True):
            try:
                response = self.session.post(
                    self.mpx_template("license_url", auth_token=self.mpx_token(), release_pid=release_pid),
                    data=challenge,
                )
            except RequestException as error:
                # Only a refused MPX token renewal carries a response here; name its sign-in status.
                status = getattr(error.response, "status_code", None)
                detail = f" (HTTP {status})" if status in {401, 403} else ""
                raise ValueError(f"Hayu licence request failed{detail}") from None
            if response.status_code not in {401, 403}:
                break
            # The cached MPX token is checked for expiry only, so a token revoked mid-run first fails here.
            self._mpx_exp = 0.0
            if retried:
                break
        try:
            response.raise_for_status()
        except RequestException:
            # Preserve the post-retry 401 or 403 status text on the redacted error so callers detect auth rejection.
            status = f" (HTTP {response.status_code})" if retried else ""
            raise ValueError(f"Hayu licence request failed{status}") from None
        return response.content
