"""7plus service for DownStream 7."""

from __future__ import annotations

import copy
import logging
import math
import re
import time
import uuid
from collections.abc import Generator
from http.cookiejar import Cookie, CookieJar
from typing import Literal
from urllib.parse import parse_qsl, quote, unquote, urlencode, urlsplit, urlunsplit

import click
from requests import HTTPError

from downstream.downloader.core.constants import AnyTrack
from downstream.downloader.core.cdm.detect import is_playready_cdm
from downstream.downloader.core.authentication import (
    AuthenticationFailure,
    AuthenticationObservation,
    AuthenticationState,
)
from downstream.downloader.core.credential import Credential
from downstream.downloader.core.manifests import DASH, HLS
from downstream.downloader.core.search_result import SearchResult
from downstream.downloader.core.service import Service
from downstream.downloader.core.titles import Episode, Movie, Movies, Series, Title_T, Titles_T
from downstream.downloader.core.tracks import Chapter, Chapters, Tracks
from downstream.services._common.payloads import (
    JsonObject,
    PayloadValidator,
    optional_https_url,
    optional_string,
    make_search_result,
    with_artwork,
)
from downstream.services._common.provider_http import load_manifest_tracks, request as provider_request
from downstream.services._common import retry_log_filter  # noqa: F401
from downstream.services._common.session_files import SessionStore, ensure_user_present

from .pairing import DevicePairing, PairingDeniedError, refresh_paired_device


RecoveryMethod = Literal["pairing", "cookies"]
JWT_REFRESH_MARGIN_SECONDS = 30
GIGYA_COOKIE_DOMAIN = "7plus.com.au"
# 7plus component responses emit internal imagemap.swm.digital URLs that have no public DNS;
# 7plus serves them publicly through images.swm.digital/image?u=<encoded-url>.
INTERNAL_IMAGE_HOST = "imagemap.swm.digital"
IMAGE_PROXY_URL = "https://images.swm.digital/image"
PLAYREADY_LICENSE_HEADERS = {
    "Content-Type": "text/xml; charset=utf-8",
    "SOAPAction": '"http://schemas.microsoft.com/DRM/2007/03/protocols/AcquireLicense"',
}
_PAYLOAD = PayloadValidator("7plus")
require_object = _PAYLOAD.object
require_list = _PAYLOAD.list
require_string = _PAYLOAD.string


def _is_7plus_cookie_domain(domain: str) -> bool:
    normalized_domain = domain.lstrip(".")
    return normalized_domain == GIGYA_COOKIE_DOMAIN or normalized_domain.endswith(f".{GIGYA_COOKIE_DOMAIN}")


def require_int(value: object, name: str) -> int:
    return _PAYLOAD.integer(value, name, allow_str=True)


class SEVEN(Service):
    """Fetch 7plus title metadata and DASH or HLS tracks."""

    GEOFENCE = ("AU",)
    AUTH_METHODS = ("pairing", "cookies")
    ANONYMOUS_SEARCH = True
    EPISODE_TITLE = re.compile(r"^(?P<number>\d+)\.\s*(?P<name>.+)$")
    GENERIC_EPISODE_TITLE = re.compile(r"^Episode\s+(?P<number>\d+)\s*-\s*.+$")
    ALT_TAG_EPISODE = re.compile(r"\bS\d+\s*E(?P<number>\d+)\b", re.IGNORECASE)
    CATALOGUE_EPISODE_PATTERNS = (
        re.compile(r"S\d{1,4}[-_]?E(?P<number>\d{1,4})(?:$|[^0-9])", re.IGNORECASE),
        re.compile(r"^(?:[A-Za-z0-9]*?[A-Za-z][-_]?)?\d{1,4}[-_](?P<number>\d{1,4})$"),
    )
    LEADING_EPISODE_NUMBER = re.compile(r"^(?P<number>\d+)\.\s*(?P<name>.*)$", re.DOTALL)

    @staticmethod
    @click.command(name="SEVEN", short_help="https://7plus.com.au", help=__doc__)
    @click.argument("title", type=str)
    @click.pass_context
    def cli(ctx: click.Context, title: str) -> SEVEN:
        return SEVEN(ctx, title)

    _sessions = SessionStore.from_config("SEVEN", required=False)

    def __init__(self, ctx: click.Context, title: str) -> None:
        self.title = title
        parsed = urlsplit(title)
        if parsed.scheme in {"http", "https"}:
            self.title_path, self.episode_id = self.parse_title_url(title)
        else:
            self.title_path, self.episode_id = "", None
        self._widevine_license_url: str | None = None
        self._playready_license_url: str | None = None
        self.drm_system = "playready" if is_playready_cdm(getattr(ctx.obj, "cdm", None)) else "widevine"
        self._auth_api_key: str | None = None
        self._auth_token: str | None = None
        self._auth_token_expires_at = 0
        self._paired_state: JsonObject | None = None
        self._cookie_fallback: Cookie | None = None
        super().__init__(ctx)

    def authenticate(self, cookies: CookieJar | None = None, credential: Credential | None = None) -> None:
        super().authenticate(cookies, credential)
        self._authentication_recovery_pending: str | None = None
        self.observe_authentication(
            AuthenticationObservation(AuthenticationState.READY, available_methods=self.AUTH_METHODS)
        )
        self._paired_state = None
        login_cookie = self._login_cookie()
        self._cookie_fallback = copy.copy(login_cookie) if login_cookie is not None else None
        if login_cookie is not None:
            self.observe_authentication(
                AuthenticationObservation(AuthenticationState.SESSION_PRESENT, method="cookies")
            )
        with self._sessions.lock() as session_path:
            paired_state = self._sessions.read()
            if paired_state is not None:
                self.observe_authentication(
                    AuthenticationObservation(AuthenticationState.SESSION_PRESENT, method="pairing")
                )
                try:
                    self._authenticate_paired(paired_state)
                    self.observe_authentication(
                        AuthenticationObservation(AuthenticationState.AUTHENTICATED, method="pairing")
                    )
                    self._authentication_recovery_pending = None
                    return
                except PairingDeniedError:
                    self.observe_authentication(
                        AuthenticationObservation(AuthenticationState.SESSION_REJECTED, method="pairing")
                    )
            if login_cookie is None and self.config.get("api_key") and session_path is not None:
                if paired_state is not None:
                    self.observe_authentication(
                        AuthenticationObservation(AuthenticationState.REPAIRING, method="pairing")
                    )
                self._pair_interactively()
                self.observe_authentication(
                    AuthenticationObservation(AuthenticationState.AUTHENTICATED, method="pairing")
                )
                return
        if login_cookie is None:
            raise ValueError("7plus authentication requires signed-in cookies")

        self._auth_api_key = login_cookie.name.removeprefix("glt_")
        self._refresh_auth_token()
        if paired_state is not None:
            self.observe_authentication(
                AuthenticationObservation(
                    AuthenticationState.FALLBACK,
                    method="pairing",
                    next_method="cookies",
                    failure=AuthenticationFailure.AUTHENTICATION_REJECTED,
                )
            )
        self.observe_authentication(AuthenticationObservation(AuthenticationState.AUTHENTICATED, method="cookies"))

    def _login_cookie(self) -> Cookie | None:
        return next(
            (
                cookie
                for cookie in self.session.cookies
                if _is_7plus_cookie_domain(cookie.domain)
                and cookie.name.startswith("glt_")
                and cookie.value
                and not cookie.is_expired()
            ),
            None,
        )

    def _activate_cookie_fallback(self) -> bool:
        login_cookie = self._cookie_fallback
        if login_cookie is None or login_cookie.is_expired():
            return False
        for cookie in list(self.session.cookies):
            if _is_7plus_cookie_domain(cookie.domain) and cookie.name.startswith("glt_"):
                self.session.cookies.clear(cookie.domain, cookie.path, cookie.name)
        self.session.cookies.set_cookie(copy.copy(login_cookie))
        self._auth_api_key = login_cookie.name.removeprefix("glt_")
        self._refresh_auth_token()
        self._paired_state = None
        self._authentication_recovery_pending = "cookies"
        return True

    def _recover_rejected_pairing(self, rejected_state: JsonObject) -> RecoveryMethod | None:
        with self._sessions.lock():
            if self._paired_state is not rejected_state:
                return "pairing" if self._paired_state is not None else "cookies"
            # An unsaved rotation leaves the spent predecessor in the file: it is not a newer pairing, and an
            # unreadable file must not raise before the cookie fallback.
            saved_state = None if self._sessions.has_unsaved else self._sessions.read(from_disk=True)
            if saved_state is not None and saved_state != rejected_state:
                try:
                    self._authenticate_paired(saved_state)
                except PairingDeniedError:
                    pass
                else:
                    return "pairing"
            return "cookies" if self._activate_cookie_fallback() else None

    def _pairing_config(self) -> tuple[str, JsonObject]:
        api_key = require_string(self.config.get("api_key"), "TV API key configuration")
        return api_key, require_object(self.config.get("endpoints"), "endpoint configuration")

    def _authenticate_paired(self, state: JsonObject) -> None:
        api_key, endpoints = self._pairing_config()
        self.observe_authentication(AuthenticationObservation(AuthenticationState.RENEWING, method="pairing"))
        token, expires_at, rotated_state = refresh_paired_device(
            self.session,
            require_string(endpoints.get("token"), "TV token endpoint"),
            api_key,
            state,
        )
        self._auth_token = token
        self._auth_token_expires_at = expires_at
        self._paired_state = rotated_state
        self._sessions.write(rotated_state)
        self._authentication_recovery_pending = "pairing"

    def _pair_interactively(self) -> None:
        ensure_user_present(self._input_bridge)
        api_key, endpoints = self._pairing_config()
        pairing = DevicePairing.start(
            self.session,
            require_string(endpoints.get("device_authorize"), "TV authorization endpoint"),
            api_key,
            str(uuid.uuid4()),
        )
        token_endpoint = require_string(endpoints.get("token"), "TV token endpoint")
        result = self.wait_for_approval(
            f"Open {pairing.verification_uri} and enter code {pairing.user_code}",
            lambda: pairing.poll(self.session, token_endpoint, api_key),
            timeout=pairing.expires_in,
            interval=pairing.interval,
            url=pairing.verification_uri,
            code=pairing.user_code,
            expires_at=pairing.expires_at,
        )
        self._auth_token, self._auth_token_expires_at, self._paired_state = result
        self._sessions.write(self._paired_state)

    def _refresh_auth_token(self) -> None:
        if not self._auth_api_key:
            raise RuntimeError("7plus authentication is unavailable")
        login_cookie = next(
            (
                cookie
                for cookie in self.session.cookies
                if _is_7plus_cookie_domain(cookie.domain)
                and cookie.name == f"glt_{self._auth_api_key}"
                and cookie.value
                and not cookie.is_expired()
            ),
            None,
        )
        if login_cookie is None:
            raise ValueError("7plus authentication requires signed-in cookies")

        endpoints = require_object(self.config.get("endpoints"), "endpoint configuration")
        response = provider_request(
            self.session,
            "POST",
            require_string(endpoints.get("auth"), "authentication endpoint"),
            service="7plus",
            operation="account service",
            raise_on_outage=True,
            data={
                "apiKey": self._auth_api_key,
                "login_token": unquote(login_cookie.value).split("|", 1)[0],
                "format": "json",
            },
        )
        if response.status_code >= 400:
            # raise_for_status() puts the endpoint URL in its message.
            raise HTTPError(f"7plus authentication failed with HTTP {response.status_code}")
        payload = require_object(response.json(), "authentication response")
        if require_int(payload.get("errorCode"), "authentication error code") != 0:
            raise ValueError("7plus authentication failed")
        self._auth_token = require_string(payload.get("id_token"), "authentication token")
        self._auth_token_expires_at = self._token_expiration(self._auth_token)

    @staticmethod
    def _token_expiration(token: str) -> int:
        claims = _PAYLOAD.jwt_claims(token, "authentication token")
        return require_int(claims.get("exp"), "authentication token expiry")

    def _playback_headers(self) -> dict[str, str]:
        if time.time() >= self._auth_token_expires_at - JWT_REFRESH_MARGIN_SECONDS:
            if self._paired_state is not None:
                with self._sessions.lock():
                    paired_state = self._sessions.read()
                    if paired_state is None:
                        raise ValueError("7plus saved TV pairing is missing")
                    try:
                        self._authenticate_paired(paired_state)
                    except PairingDeniedError:
                        self.observe_authentication(
                            AuthenticationObservation(AuthenticationState.SESSION_REJECTED, method="pairing")
                        )
                        if not self._activate_cookie_fallback():
                            raise
                        self.observe_authentication(
                            AuthenticationObservation(
                                AuthenticationState.FALLBACK,
                                method="pairing",
                                next_method="cookies",
                                failure=AuthenticationFailure.AUTHENTICATION_REJECTED,
                            )
                        )
            else:
                self._refresh_auth_token()
        if not self._auth_token:
            raise RuntimeError("7plus authentication is unavailable")
        return {"Authorization": f"Bearer {self._auth_token}"}

    @staticmethod
    def parse_title_url(title: str) -> tuple[str, str | None]:
        parsed = urlsplit(title)
        episode_ids = [value for name, value in parse_qsl(parsed.query, keep_blank_values=True) if name == "episode-id"]
        title_path = parsed.path.strip("/")
        if parsed.scheme not in {"http", "https"} or parsed.hostname not in {"7plus.com.au", "www.7plus.com.au"}:
            raise ValueError("Expected a 7plus title URL")
        if not title_path or len(episode_ids) > 1 or (episode_ids and not episode_ids[0]):
            raise ValueError("Expected a 7plus title URL with at most one non-empty episode-id")
        return title_path, episode_ids[0] if episode_ids else None

    def search(self) -> Generator[SearchResult, None, None]:
        endpoints = require_object(self.config.get("endpoints"), "endpoint configuration")
        search = require_object(self.config.get("search"), "search configuration")
        response = self.session.get(
            require_string(endpoints.get("search"), "search endpoint"),
            params={
                "searchTerm": self.title,
                "market-id": require_string(self.config.get("market_id"), "market ID"),
                "platform-id": require_string(search.get("platform_id"), "search platform ID"),
                "size": require_int(search.get("results_limit"), "search result limit"),
                "api-version": require_string(search.get("api_version"), "search API version"),
            },
        )
        response.raise_for_status()
        seen_urls: set[str] = set()
        for raw_result in require_list(response.json(), "search response"):
            try:
                result = self.search_result(raw_result)
            except ValueError:
                continue
            if result.url in seen_urls:
                continue
            seen_urls.add(result.url)
            yield result

    def search_result(self, raw_result: object) -> SearchResult:
        result = require_object(raw_result, "search result")
        link = require_object(result.get("contentLink"), "search result link")
        path = require_string(link.get("url"), "search result path").strip("/")
        image = require_object(result.get("image"), "search result image")
        url = f"https://7plus.com.au/{path}"
        self.parse_title_url(url)
        return make_search_result(
            SearchResult,
            id_=url,
            title=require_string(image.get("altTag"), "search result title"),
            label=require_string(result.get("type"), "search result type"),
            url=url,
            image=self._normalize_image_url(image.get("url")),
        )

    @staticmethod
    def _normalize_image_url(value: object) -> str | None:
        url = optional_https_url(value)
        if url is None:
            return None
        if urlsplit(url).hostname == INTERNAL_IMAGE_HOST:
            return f"{IMAGE_PROXY_URL}?u={quote(url, safe='')}"
        return url

    @classmethod
    def _image_url(cls, container: object) -> str | None:
        if not isinstance(container, dict):
            return None
        image = container.get("image")
        if isinstance(image, dict):
            return cls._normalize_image_url(image.get("url"))
        return None

    @classmethod
    def _content_poster(cls, content: JsonObject) -> str | None:
        page_meta = content.get("pageMetaData")
        if isinstance(page_meta, dict):
            og = page_meta.get("objectGraphImage")
            if isinstance(og, dict) and (url := cls._normalize_image_url(og.get("url"))) is not None:
                return url
        try:
            banner = cls.find_component(content, "banner")
        except ValueError:
            banner = None
        if banner is not None:
            thumb = banner.get("thumbnail")
            if isinstance(thumb, dict) and (url := cls._normalize_image_url(thumb.get("url"))) is not None:
                return url
        try:
            player = cls.find_component(content, "mediaPlayer")
        except ValueError:
            player = None
        if player is not None:
            metadata = player.get("videoMetadata")
            if isinstance(metadata, dict):
                meta_image = metadata.get("image")
                if (
                    isinstance(meta_image, dict)
                    and (url := cls._normalize_image_url(meta_image.get("show16x9"))) is not None
                ):
                    return url
        return None

    def get_titles(self) -> Titles_T:
        if not self.title_path:
            raise ValueError("Expected a 7plus title URL")
        endpoints = require_object(self.config.get("endpoints"), "endpoint configuration")
        content_endpoint = require_string(endpoints.get("content"), "content endpoint")
        market_id = require_string(self.config.get("market_id"), "market ID")
        request_kwargs: dict[str, object] = {"headers": {"market-id": market_id}}
        if self.episode_id:
            request_kwargs["params"] = {"episode-id": self.episode_id}
        response = self.session.get(
            content_endpoint.format(path=self.title_path),
            **request_kwargs,
        )
        response.raise_for_status()
        content = require_object(response.json(), "content response")

        if self.episode_id is None:
            try:
                selector = self.find_component(content, "seasonSelector")
            except ValueError:
                selector = None
            if selector is not None:
                return self.series_titles(content, selector)

        player = self.find_component(content, "mediaPlayer")
        returned_id = require_string(player.get("episodePlayerId"), "episode identity")
        self.require_identity(returned_id, self.episode_id or returned_id)

        metadata = require_object(player.get("videoMetadata"), "video metadata")
        information = self.find_component(content, "infoPanel")
        description = information.get("shortSynopsis")
        if description is not None and not isinstance(description, str):
            raise ValueError("7plus returned invalid synopsis")
        video_type = require_string(player.get("videoType"), "video type")
        title_data = {"video_type": video_type}
        player_image = self._image_url(player)
        meta_image = metadata.get("image")
        show_image = (
            self._normalize_image_url(meta_image.get("show16x9")) if isinstance(meta_image, dict) else None
        ) or self._content_poster(content)

        if metadata.get("showType") == "Series":
            return Series(
                [
                    Episode(
                        id_=returned_id,
                        service=self.__class__,
                        title=require_string(metadata.get("showTitle"), "series title"),
                        season=require_int(metadata.get("seasonNumber"), "season number"),
                        number=require_int(metadata.get("episodeNumber"), "episode number"),
                        name=require_string(metadata.get("videoTitle"), "episode title"),
                        language="en",
                        data=with_artwork(title_data, cover_url=player_image, series_cover_url=show_image),
                        description=description,
                    )
                ]
            )

        return Movies(
            [
                Movie(
                    id_=returned_id,
                    service=self.__class__,
                    name=require_string(metadata.get("videoTitle"), "title"),
                    language="en",
                    data=with_artwork(title_data, cover_url=self._content_poster(content) or player_image),
                    description=description,
                )
            ]
        )

    def get_tracks(self, title: Title_T) -> Tracks:
        endpoints = require_object(self.config.get("endpoints"), "endpoint configuration")
        playback_endpoint = require_string(endpoints.get("playback"), "playback endpoint")
        playback_params = self.playback_params(title)
        playback_headers = self._playback_headers()
        rejected_paired_state = self._paired_state
        response = self.session.get(
            playback_endpoint,
            params=playback_params,
            headers=playback_headers,
        )
        proactive_recovery = getattr(self, "_authentication_recovery_pending", None)
        if proactive_recovery is not None and 200 <= response.status_code < 300:
            self.observe_authentication(
                AuthenticationObservation(AuthenticationState.AUTHENTICATED, method=proactive_recovery)
            )
            self._authentication_recovery_pending = None
        recovery_method = None
        if rejected_paired_state is not None and response.status_code == 401:
            self.observe_authentication(
                AuthenticationObservation(AuthenticationState.SESSION_REJECTED, method="pairing")
            )
            recovery_method = self._recover_rejected_pairing(rejected_paired_state)
        if recovery_method is not None:
            if recovery_method == "cookies":
                self.observe_authentication(
                    AuthenticationObservation(
                        AuthenticationState.FALLBACK,
                        method="pairing",
                        next_method="cookies",
                        failure=AuthenticationFailure.AUTHENTICATION_REJECTED,
                    )
                )
            playback_headers = self._playback_headers()
            retried_paired_state = self._paired_state
            response = self.session.get(
                playback_endpoint,
                params=playback_params,
                headers=playback_headers,
            )
            if (
                recovery_method == "pairing"
                and retried_paired_state is not None
                and response.status_code == 401
                and self._recover_rejected_pairing(retried_paired_state) is not None
            ):
                response = self.session.get(
                    playback_endpoint,
                    params=playback_params,
                    headers=self._playback_headers(),
                )
            method = "pairing" if self._paired_state is not None else "cookies"
            if method == "cookies" and recovery_method == "pairing":
                self.observe_authentication(
                    AuthenticationObservation(
                        AuthenticationState.FALLBACK,
                        method="pairing",
                        next_method="cookies",
                        failure=AuthenticationFailure.AUTHENTICATION_REJECTED,
                    )
                )
            if 200 <= response.status_code < 300:
                self.observe_authentication(AuthenticationObservation(AuthenticationState.AUTHENTICATED, method=method))
                self._authentication_recovery_pending = None
        response.raise_for_status()
        playback = require_object(response.json(), "playback response")
        media = require_object(playback.get("media"), "playback media")
        self.require_identity(require_string(media.get("reference_id"), "playback identity"), str(title.id))

        sources = require_list(media.get("sources"), "playback sources")
        dash_sources = [
            source
            for raw_source in sources
            if (source := require_object(raw_source, "playback source")).get("type") == "application/dash+xml"
        ]
        # 7plus lists dual Widevine+PlayReady sources before PlayReady-only ones, so pick the first
        # source that carries the loaded CDM's key system and fall back to the first DASH source.
        dash_source = next(
            (source for source in dash_sources if self._key_system_url(source, self._active_key_system) is not None),
            dash_sources[0] if dash_sources else None,
        )
        hls_url = next(
            (
                require_string(source.get("src"), "HLS source URL")
                for raw_source in sources
                if (source := require_object(raw_source, "playback source")).get("type") == "application/x-mpegURL"
            ),
            None,
        )
        # Prefer DASH: protected 7plus HLS can offer only FairPlay, while DASH carries Widevine.
        if dash_source:
            wv_url = self._key_system_url(dash_source, "com.widevine.alpha")
            pr_url = self._key_system_url(dash_source, "com.microsoft.playready")
            self._widevine_license_url = wv_url
            self._playready_license_url = pr_url
            if dash_source.get("key_systems") is not None and self.drm_system == "widevine" and wv_url is None:
                raise ValueError("7plus returned invalid Widevine key system")
            tracks = load_manifest_tracks(
                DASH,
                require_string(dash_source.get("src"), "DASH source URL"),
                session=self.session,
                service="7plus",
                language=title.language or "en",
            )
            # Keep signed licence URLs on the service instance (never in track.data/title.data)
            # so remote DownStream clients cannot read raw licence tickets from serialized tracks.
            by_title = self.__dict__.setdefault("_license_urls_by_title", {})
            by_title[str(title.id)] = {"widevine": wv_url, "playready": pr_url}
        elif hls_url:
            tracks = load_manifest_tracks(
                HLS,
                self.disable_ad_rule(hls_url),
                session=self.session,
                service="7plus",
                language=title.language or "en",
            )
        else:
            raise ValueError("7plus returned no DASH or HLS source")

        if isinstance(title.data, dict):
            title.data["cue_points"] = media.get("cue_points")
            title.data["duration_ms"] = media.get("duration")
        return tracks

    @property
    def _active_key_system(self) -> str:
        return (
            "com.microsoft.playready"
            if getattr(self, "drm_system", "widevine") == "playready"
            else "com.widevine.alpha"
        )

    @staticmethod
    def _key_system_url(source: JsonObject, key_system: str) -> str | None:
        key_systems = source.get("key_systems")
        if key_systems is None:
            return None
        entry = require_object(key_systems, "DRM key systems").get(key_system)
        if entry is None:
            return None
        return _PAYLOAD.https_url(require_object(entry, "key system").get("license_url"), "licence")

    def _resolve_license_url(self, title: Title_T, system: str, fallback: str | None) -> str | None:
        title_id = getattr(title, "id", None)
        by_title = getattr(self, "_license_urls_by_title", None)
        if title_id is not None and isinstance(by_title, dict):
            entry = by_title.get(str(title_id))
            if isinstance(entry, dict) and isinstance(entry.get(system), str):
                return entry[system]
        return fallback

    def get_widevine_license(self, *, challenge: bytes, title: Title_T, track: AnyTrack) -> bytes:
        url = self._resolve_license_url(title, "widevine", self._widevine_license_url)
        if not url:
            raise RuntimeError("7plus did not provide a Widevine licence URL")
        return self._post_license(url, challenge, {"Content-Type": "application/octet-stream"})

    def get_playready_license(self, *, challenge: bytes, title: Title_T, track: AnyTrack) -> bytes:
        url = self._resolve_license_url(title, "playready", self._playready_license_url)
        if not url:
            raise RuntimeError("7plus did not provide a PlayReady licence URL")
        license_bytes = self._post_license(url, challenge, PLAYREADY_LICENSE_HEADERS)
        if not license_bytes:
            raise HTTPError("7plus returned an empty PlayReady licence")
        return license_bytes

    def _post_license(self, url: str, challenge: bytes, headers: dict[str, str]) -> bytes:
        response = provider_request(
            self.session,
            "POST",
            url,
            service="7plus",
            operation="licence request",
            data=challenge,
            headers=headers,
        )
        if response.status_code >= 400:
            raise HTTPError(f"7plus licence request failed with HTTP {response.status_code}")
        return response.content

    def get_chapters(self, title: Title_T) -> Chapters:
        title_data = getattr(title, "data", None)
        raw_cues = title_data.get("cue_points") if isinstance(title_data, dict) else None
        if not isinstance(raw_cues, list):
            return Chapters()

        # Same Brightcove CODE cue-point names and ordering as NINE; AD cue points are not chapters.
        names = {
            "intro": "Intro",
            "introstart": "Intro",
            "recap": "Recap",
            "recapstart": "Recap",
            "credits": "Credits",
            "creditsstart": "Credits",
            "endcredits": "Credits",
        }
        raw_duration = title_data.get("duration_ms") if isinstance(title_data, dict) else None
        duration_ms = (
            float(raw_duration)
            if isinstance(raw_duration, (int, float))
            and not isinstance(raw_duration, bool)
            and math.isfinite(raw_duration)
            and raw_duration > 0
            else None
        )
        max_timestamp_ms = 100 * 60 * 60 * 1000
        chapters: dict[int, Chapter] = {}
        for raw_cue in raw_cues:
            if not isinstance(raw_cue, dict) or str(raw_cue.get("type", "")).upper() != "CODE":
                continue
            raw_name = raw_cue.get("name")
            raw_time = raw_cue.get("time")
            if not isinstance(raw_name, str) or not isinstance(raw_time, (int, float)) or isinstance(raw_time, bool):
                continue
            name = names.get(re.sub(r"[^a-z]", "", raw_name.casefold()))
            if name is None or not math.isfinite(raw_time) or raw_time < 0:
                continue
            try:
                timestamp_ms = round(float(raw_time) * 1000)
            except (OverflowError, ValueError):
                continue
            # Chapter only accepts timestamps with two-digit hours (< 100h) and within playback duration.
            if not 0 <= timestamp_ms < max_timestamp_ms:
                continue
            if duration_ms is not None and timestamp_ms >= duration_ms:
                continue
            chapters.setdefault(timestamp_ms, Chapter(timestamp_ms, name))
        return Chapters(sorted(chapters.values(), key=lambda chapter: chapter.timestamp))

    def playback_params(self, title: Title_T) -> dict[str, object]:
        playback = require_object(self.config.get("playback"), "playback configuration")
        title_data = require_object(title.data, "title data")
        return {
            "appId": require_string(playback.get("app_id"), "playback app ID"),
            "deviceType": require_string(playback.get("device_type"), "playback device type"),
            "platformType": require_string(playback.get("platform_type"), "playback platform type"),
            "accountId": require_int(playback.get("account_id"), "playback account ID"),
            "referenceId": f"ref:{title.id}",
            "deliveryId": require_string(playback.get("delivery_id"), "playback delivery ID"),
            "videoType": require_string(title_data.get("video_type"), "title video type"),
        }

    @classmethod
    def _alt_tag_episode_number(cls, episode: JsonObject, card: JsonObject) -> int | None:
        for container in (card, episode):
            image = container.get("image")
            if isinstance(image, dict):
                alt_tag = optional_string(image.get("altTag"))
                if alt_tag is not None:
                    match = cls.ALT_TAG_EPISODE.search(alt_tag)
                    if match:
                        return int(match.group("number"))
        return None

    @classmethod
    def _catalogue_episode_number(cls, identifier: str) -> int | None:
        for pattern in cls.CATALOGUE_EPISODE_PATTERNS:
            match = pattern.search(identifier)
            if match:
                return int(match.group("number"))
        return None

    @classmethod
    def _parse_episode_card(
        cls,
        episode: JsonObject,
        card: JsonObject,
        identifier: str,
    ) -> tuple[int, str | None] | None:
        raw_title = card.get("title")
        if raw_title is not None and not isinstance(raw_title, str):
            raise ValueError("7plus returned invalid episode title")
        card_title = raw_title.strip() if raw_title is not None else ""

        title_match = cls.EPISODE_TITLE.fullmatch(card_title)
        if title_match:
            return int(title_match.group("number")), title_match.group("name")

        generic_match = cls.GENERIC_EPISODE_TITLE.fullmatch(card_title)
        if generic_match:
            return int(generic_match.group("number")), None

        leading_match = cls.LEADING_EPISODE_NUMBER.fullmatch(card_title)
        fallback_name = (leading_match.group("name").strip() or None) if leading_match else (card_title or None)

        alt_number = cls._alt_tag_episode_number(episode, card)
        if alt_number is not None:
            return alt_number, fallback_name

        catalogue_number = cls._catalogue_episode_number(identifier)
        if catalogue_number is not None:
            return catalogue_number, fallback_name

        if leading_match:
            return int(leading_match.group("number")), fallback_name

        return None

    @classmethod
    def series_titles(cls, content: JsonObject, selector: JsonObject) -> Series:
        series_title = require_string(content.get("title"), "series title")
        series_cover_url = cls._content_poster(content)
        episodes: list[Episode] = []
        for raw_season in require_list(selector.get("items"), "season list"):
            season = require_object(raw_season, "season")
            season_number = require_int(season.get("seasonTitle"), "season number")
            for raw_episode in require_list(season.get("items"), "episode list"):
                episode = require_object(raw_episode, "episode")
                if episode.get("contentType") != "episode":
                    continue
                identifier = require_string(episode.get("catalogueNumber"), "episode identity")
                player = require_object(episode.get("playerData"), "episode player data")
                cls.require_identity(
                    require_string(player.get("episodePlayerId"), "episode player identity"),
                    identifier,
                )
                card = require_object(episode.get("cardData"), "episode card data")
                parsed = cls._parse_episode_card(episode, card, identifier)
                if parsed is None:
                    logging.getLogger("SEVEN").warning(
                        "Skipped 7plus episode in season %s: could not determine episode number",
                        season_number,
                    )
                    continue
                number, name = parsed
                description = card.get("synopsis")
                if description is not None and not isinstance(description, str):
                    raise ValueError("7plus returned invalid synopsis")
                episode_cover_url = cls._image_url(card) or cls._image_url(episode)
                episodes.append(
                    Episode(
                        id_=identifier,
                        service=cls,
                        title=series_title,
                        season=season_number,
                        number=number,
                        name=name,
                        language="en",
                        data=with_artwork(
                            {"video_type": require_string(player.get("videoType"), "video type")},
                            cover_url=episode_cover_url,
                            series_cover_url=series_cover_url,
                        ),
                        description=description,
                    )
                )
        if not episodes:
            raise ValueError("7plus returned no series episodes")
        episodes.sort(key=lambda episode: (episode.season, episode.number))
        return Series(episodes)

    @staticmethod
    def require_identity(returned_id: str, expected_id: str) -> None:
        if returned_id != expected_id:
            raise ValueError(f"7plus returned {returned_id} instead of {expected_id}")

    @staticmethod
    def find_component(content: JsonObject, component_type: str) -> JsonObject:
        pending = [content]
        while pending:
            item = pending.pop()
            component = item.get("componentData")
            if isinstance(component, dict) and component.get("componentType") == component_type:
                return item
            raw_items = item.get("items")
            if raw_items is not None:
                pending.extend(
                    reversed(
                        [
                            require_object(raw_item, "content item")
                            for raw_item in require_list(raw_items, "content items")
                        ]
                    )
                )
        raise ValueError(f"7plus returned no {component_type} component")

    @staticmethod
    def disable_ad_rule(url: str) -> str:
        # An empty rule parameter turns off 7plus server-side ad stitching.
        parsed = urlsplit(url)
        query = [(name, value) for name, value in parse_qsl(parsed.query, keep_blank_values=True) if name != "rule"]
        query.append(("rule", ""))
        return urlunsplit((*parsed[:3], urlencode(query), parsed.fragment))
