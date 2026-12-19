"""Amazon Prime Video service for title IDs and detail URLs."""

from __future__ import annotations

import base64
import copy
import hashlib
import json
import re
import secrets
import string
import threading
import time
import uuid
from collections.abc import Generator
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from http.cookiejar import CookieJar
from pathlib import PurePosixPath
from typing import Any, cast
from urllib.parse import urljoin, urlsplit

import click
from langcodes import Language
from langcodes.tag_parser import LanguageTagError
from requests import Response, Session
from requests.adapters import HTTPAdapter
from requests.cookies import create_cookie

from downstream.services._common.availability import record_episode_access
from downstream.services._common.payloads import (
    JsonObject,
    PayloadValidator,
    optional_https_url,
    optional_int,
    make_search_result,
    service_default,
    with_artwork,
)
from downstream.services._common.provider_http import (
    clone_session,
    load_manifest,
    manifest_tracks,
    request as provider_request,
)
from downstream.services._common import retry_log_filter  # noqa: F401
from downstream.services._common.paired_auth import (
    AuthLifecycle,
    FallbackOutcome,
    PairedResult,
    PairedSessionAdapter,
    PairedSessionCoordinator,
    PairingPrompt,
    SavedSession,
    SavedSessionStatus,
    execute_with_auth_retry,
    run_device_pairing,
)
from downstream.services._common.session_files import SessionStore

from downstream.downloader.core.cdm.detect import is_playready_cdm
from downstream.downloader.core.constants import AnyTrack
from downstream.downloader.core.authentication import AuthenticationFailure
from downstream.downloader.core.credential import Credential
from downstream.downloader.core.manifests import DASH
from downstream.downloader.core.search_result import SearchResult
from downstream.downloader.core.service import FiltersRejected, Service
from downstream.downloader.core.session import TimeoutHTTPAdapter
from downstream.downloader.core.titles import Episode, Movie, Movies, Series, Title_T, Titles_T
from downstream.downloader.core.tracks import Chapter, Chapters, Subtitle, Tracks, Video

from .pairing import API_BASE, DevicePairing, positive_int


PAIRED_HOME_MARKER = 'data-testid="pv-nav-sign-out"'
SIGNED_OUT_HOME_MARKER = 'data-testid="pv-nav-sign-in"'
COOKIE_EXPIRY_MARGIN_SECONDS = 60
TV_REQUEST_TIMEOUT_SECONDS = 30
# OAuth token renewal can report a revoked refresh token as HTTP 400 invalid_grant.
TV_TOKEN_REJECTION_STATUSES = frozenset({400, 401, 403})
# Keep bearer rejection to 401 so 400 or 403 entitlement errors never drop the TV session to web stereo.
TV_BEARER_REJECTION_STATUSES = frozenset({401})
AUTH_COOKIE_PREFIXES = ("at-", "sess-at-")
_PAYLOAD = PayloadValidator("Amazon")
require_object = _PAYLOAD.object
require_list = _PAYLOAD.list
optional_object = _PAYLOAD.optional_object
require_string = _PAYLOAD.string


@dataclass
class TVSession:
    refresh_token: str
    device_type: str
    device_id: str
    access_token: str
    access_expires_at: int
    actor_token: str | None = None
    actor_expires_at: int = 0


class TVAuthenticationRejected(RuntimeError):
    pass


# Amazon Channel brands ("Subscribe to BINGE") and the DownStream service that carries each brand directly.
CHANNEL_SERVICES = {"binge": "BINGE", "paramount+": "PMTP", "hayu": "HAYU", "apple tv+": "ATVP", "stan": "STAN"}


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
                "entitlement": attributes.get("data-card-entitlement", ""),
                "href": "",
                "image": "",
            }
        elif self._current is not None and tag == "a" and not self._current["href"]:
            href = attributes.get("href", "")
            # Cards can carry unrelated anchors (badges, actor links) before the detail
            # link, so keep the first /detail/ anchor rather than the first anchor.
            if "/detail/" in href:
                self._current["href"] = href
        elif self._current is not None and tag == "img" and not self._current["image"]:
            src = optional_https_url(attributes.get("src"))
            if src is not None:
                self._current["image"] = src

    def handle_endtag(self, tag: str) -> None:
        if tag == "article" and self._current is not None:
            self.cards.append(self._current)
            self._current = None


def release_year(value: object) -> int | None:
    # The core raises on a year of 0 or less, so treat it as unknown.
    return optional_int(value, minimum=1)


class AMZN(Service):
    """Amazon Prime Video (https://www.primevideo.com).

    Accepts a Prime Video title ID or a full Amazon/Prime Video detail URL.
    Authentication uses Android TV pairing or browser cookies. Paired playback
    uses Amazon's living-room DASH SDR path; UHD and HDR flows are not included.
    A ``cdm`` entry keyed ``tv`` / ``web`` picks the device of each path.
    """

    _sessions = SessionStore.from_config("AMZN")
    _auth_lifecycle = AuthLifecycle.descriptor()

    ALIASES = ("Amazon", "PrimeVideo")
    AUTH_METHODS = ("pairing", "cookies")
    COOKIE_DOMAINS = ("primevideo.com", "amazon.com.au")
    SIGNIN_DOMAINS = ("primevideo.com", "amazon.com.au", "amazon.com")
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
        self._paired_refresh_token: str | None = None
        self._tv_session: TVSession | None = None
        self._tv_http: object | None = None
        self._tv_auth_lock = threading.Lock()
        self._paired_authentication = False
        self._account_configuration_stale = False
        self._fallback_cookies = CookieJar()
        super().__init__(ctx)
        headers = require_object(self.config.get("headers"), "header configuration")
        self.session.headers.update({name: require_string(value, f"{name} header") for name, value in headers.items()})

    @property
    def drm_type(self) -> str:
        """The DRM system of the run's live CDM, which core swaps when ``cdm_client`` picks another device.

        Amazon gates 1080p licence issuance by DRM system and tier, so playback asks for the loaded device's system.
        """
        return "PlayReady" if is_playready_cdm(self.ctx.obj.cdm) else "Widevine"

    @classmethod
    def parse_title(cls, value: str) -> str:
        if cls.ID_RE.fullmatch(value):
            return value

        parsed = urlsplit(value)
        hostname = (parsed.hostname or "").lower()
        valid_host = hostname == "primevideo.com" or hostname.endswith(".primevideo.com")
        valid_host = valid_host or any(
            hostname == domain or hostname.endswith(f".{domain}") for domain in cls.COOKIE_DOMAINS
        )
        # An optional slug may precede the ID (/detail/<Slug>/<ID>); it can itself look like an ID.
        match = re.search(
            rf"/(?:detail|dp)/(?:[^/?#]+/)?(?P<id>{cls.ID_RE.pattern})(?=[/?#]|$)", parsed.path, re.IGNORECASE
        )
        if parsed.scheme != "https" or not valid_host or not match:
            raise ValueError("Expected an Amazon Prime Video title ID or URL")
        return match.group("id")

    @staticmethod
    def _default_audio_language(playback_urls: JsonObject) -> Language | None:
        # None when Amazon names no single usable default; DASH.to_tracks then needs a language per stream.
        # Amazon exposes only the playback default track here, which can be a dub on localised titles.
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
        self._auth_lifecycle.ready()
        self._retain_cookie_fallback(cookies)
        if self.config.get("session_file"):
            # Reject a malformed profile preference before pairing asks the user for approval.
            self._configured_profile_index()
            self._ensure_fresh_paired_session()
        elif not self._install_cookie_fallback():
            raise EnvironmentError("Amazon Prime Video requires browser cookies or services.AMZN.session_file")

        self._configure_account()
        method = "pairing" if self._paired_authentication else "cookies"
        self._auth_lifecycle.authenticated(method)

    def _configure_account(self) -> None:
        configured_endpoints = require_object(self.config.get("endpoints"), "endpoint configuration")
        home_url = self._https_url(configured_endpoints.get("home"), "home")
        home = self._request_authenticated_home(home_url)
        home.raise_for_status()
        stack_matches = set(re.findall(r"\batv-ps(?:-(na|eu|fe))?\.primevideo\.com\b", home.text))
        if len(stack_matches) != 1:
            raise ValueError("Amazon Prime Video did not expose one playback region")
        stack = next(iter(stack_matches))
        if stack != "fe":
            raise ValueError("Amazon Prime Video account is not on the Australian (fe) playback region")
        stacks = require_object(self.config.get("stacks"), "playback stack configuration")
        playback_host = require_string(stacks.get(stack), f"{stack} playback stack")

        def playback_stack_url(path: object, label: str) -> str:
            return _PAYLOAD.https_url(
                f"https://{playback_host}{path}",
                label,
                domains=("primevideo.com",),
                message=f"Amazon Prime Video has an invalid {label} URL",
            )

        self.endpoints = {
            "home": home_url,
            "details": self._https_url(configured_endpoints.get("details"), "details"),
            "search": self._https_url(configured_endpoints.get("search"), "search"),
            "widgets": self._https_url(configured_endpoints.get("widgets"), "widgets"),
            "metadata": self._https_url(configured_endpoints.get("metadata"), "metadata"),
            "playback": playback_stack_url(configured_endpoints.get("playback", ""), "playback"),
            "widevine_license": playback_stack_url(
                configured_endpoints.get("widevine_license", ""), "Widevine licence"
            ),
            "playready_license": playback_stack_url(
                configured_endpoints.get("playready_license", ""), "PlayReady licence"
            ),
        }
        device_type = require_string(self.config.get("device_type"), "browser device type")
        configuration_path = require_string(configured_endpoints.get("configuration"), "configuration endpoint")
        configuration_url = playback_stack_url(configuration_path, "configuration")
        paired_before_configuration = self._paired_authentication
        response = self._authenticated_request(
            "GET",
            configuration_url,
            params={"deviceTypeID": device_type, "deviceID": "Web"},
            emit_authenticated=False,
        )
        # Restart configuration if this request fell back to browser cookies so stack and marketplace match them.
        if paired_before_configuration and not self._paired_authentication and response.status_code in (200, 403):
            self._configure_account()
            return
        response.raise_for_status()
        request_context = require_object(
            require_object(response.json(), "configuration").get("requestContext"), "request context"
        )
        self.marketplace_id = require_string(request_context.get("marketplaceID"), "marketplace ID")
        user_agent = self.session.headers.get("User-Agent", "")
        self.device_id = hashlib.sha224(f"CustomerID{user_agent}".encode()).hexdigest()
        self._account_configuration_stale = False

    def _ensure_fresh_paired_session(self) -> None:
        def inspect_saved(state: JsonObject) -> SavedSession[JsonObject]:
            if self._paired_session_is_ready(state):
                return SavedSession(SavedSessionStatus.USABLE, identity=state.get("refreshToken"), session=state)
            return SavedSession(SavedSessionStatus.EXPIRED, identity=state.get("refreshToken"))

        def install(state: JsonObject) -> bool:
            self._install_paired_session(state)
            return True

        def try_no_user_fallback() -> FallbackOutcome | None:
            if not self._install_cookie_fallback():
                return None
            return FallbackOutcome("cookies", AuthenticationFailure.APPLICATION)

        def pair(_prior: JsonObject | None) -> PairedResult[JsonObject]:
            paired = self._normalize_paired_session(self._pair_interactively())
            return PairedResult(session=paired, state=paired)

        PairedSessionCoordinator(
            self._sessions,
            self._auth_lifecycle,
            PairedSessionAdapter(
                inspect_saved=inspect_saved,
                install=install,
                pair=pair,
                read_state=lambda: self._sessions.read(from_disk=True),
                try_no_user_fallback=try_no_user_fallback,
                repair_states=frozenset({SavedSessionStatus.REJECTED}),
            ),
            input_bridge=lambda: getattr(self, "_input_bridge", None),
        ).ensure_session(force=False)

    def _request_authenticated_home(self, home_url: str) -> Response:
        response = self.session.get(home_url)
        rejected = self._authentication_rejected(response) or (
            response.status_code == 200 and SIGNED_OUT_HOME_MARKER in response.text
        )
        if not rejected:
            response.raise_for_status()
            return response

        if not self._paired_authentication:
            raise EnvironmentError("Amazon authentication rejected browser cookies")

        self._auth_lifecycle.session_rejected("pairing")
        if self._install_cookie_fallback():
            self._auth_lifecycle.fallback("pairing", "cookies")
            response = self.session.get(home_url)
            response.raise_for_status()
            if PAIRED_HOME_MARKER not in response.text:
                raise EnvironmentError("Amazon authentication rejected browser cookies after paired-session fallback")
            return response

        self._auth_lifecycle.repairing("pairing")
        self._repair_rejected_paired_session(self._paired_refresh_token)
        response = self.session.get(home_url)
        response.raise_for_status()
        if PAIRED_HOME_MARKER not in response.text:
            raise EnvironmentError("Amazon rejected the paired web session after re-pairing")
        return response

    @classmethod
    def _provider_cookie_domain(cls, domain: str) -> bool:
        normalized = domain.lstrip(".").lower()
        return any(normalized == allowed or normalized.endswith(f".{allowed}") for allowed in cls.COOKIE_DOMAINS)

    def _retain_cookie_fallback(self, cookies: CookieJar | None) -> None:
        retained = CookieJar()
        if cookies is not None:
            for cookie in cookies:
                if self._provider_cookie_domain(cookie.domain) and not cookie.is_expired():
                    retained.set_cookie(copy.deepcopy(cookie))
        self._fallback_cookies = retained

    def _clear_provider_cookies(self) -> None:
        for cookie in list(self.session.cookies):
            if self._provider_cookie_domain(cookie.domain):
                self.session.cookies.clear(cookie.domain, cookie.path, cookie.name)

    def _close_tv_http(self) -> None:
        tv_http, self._tv_http = getattr(self, "_tv_http", None), None
        if tv_http is not None and hasattr(tv_http, "close"):
            tv_http.close()

    def close(self) -> None:
        self._close_tv_http()

    def _install_cookie_fallback(self) -> bool:
        expires_after = time.time() + COOKIE_EXPIRY_MARGIN_SECONDS
        retained = [cookie for cookie in self._fallback_cookies if not cookie.is_expired(expires_after)]
        if not any(cookie.name.startswith(AUTH_COOKIE_PREFIXES) for cookie in retained):
            return False
        self._clear_provider_cookies()
        for cookie in retained:
            self.session.cookies.set_cookie(copy.deepcopy(cookie))
        self._tv_session = None
        self._close_tv_http()
        self._paired_authentication = False
        self.cdm_client = "web"
        # A retried playback request reads drm_type, so the web device must be live before it.
        self.follow_cdm_client()
        self._account_configuration_stale = True
        return True

    @classmethod
    def _signin_domain(cls, domain: str) -> bool:
        normalized = domain.lstrip(".").lower()
        return any(normalized == allowed or normalized.endswith(f".{allowed}") for allowed in cls.SIGNIN_DOMAINS)

    @classmethod
    def _authentication_rejected(cls, response: Response) -> bool:
        if response.status_code == 401:
            return True
        if response.status_code != 200:
            return False
        final_url = getattr(response, "url", "") or ""
        history = getattr(response, "history", None) or []
        urls = [final_url, *(str(getattr(item, "url", "") or "") for item in history)]
        parsed = [urlsplit(url) for url in urls if url]
        return any(
            cls._signin_domain(item.hostname or "")
            and (item.path.lower() == "/ap/signin" or item.path.lower().startswith("/ap/signin/"))
            for item in parsed
        )

    def _complete_cookie_recovery(self, request_key: tuple[str, str], response: Response) -> None:
        self._auth_lifecycle.complete_recovery(
            ok=200 <= response.status_code < 300 and not self._authentication_rejected(response),
            method="cookies",
            key=request_key,
        )

    def _authenticated_request(
        self, method: str, url: str, *, emit_authenticated: bool = True, **kwargs: object
    ) -> Response:
        if method == "GET":
            request = self.session.get
        elif method == "POST":
            request = self.session.post
        else:
            raise ValueError(f"Unsupported Amazon request method: {method}")

        def recover(_response: Response) -> str | None:
            if not self._install_cookie_fallback():
                return None
            self._auth_lifecycle.fallback("pairing", "cookies")
            return "cookies"

        return execute_with_auth_retry(
            self._auth_lifecycle,
            lambda: request(url, **kwargs),
            is_rejected=lambda response: (
                getattr(self, "_paired_authentication", False) and self._authentication_rejected(response)
            ),
            is_success=lambda response: (
                emit_authenticated and 200 <= response.status_code < 300 and not self._authentication_rejected(response)
            ),
            recover=recover,  # type: ignore[arg-type]
            recovery_key=(method, url),
        )

    def _repair_rejected_paired_session(self, rejected_refresh_token: str | None) -> None:
        with self._sessions.lock():
            state = self._sessions.read(from_disk=True)
            if state is not None:
                refresh_token = require_string(state.get("refreshToken"), "saved refresh token")
                if refresh_token != rejected_refresh_token and self._paired_session_is_ready(state):
                    self._install_paired_session(state)
                    return

            paired = self._normalize_paired_session(self._pair_interactively())
            self._sessions.write(paired)
            self._install_paired_session(paired)

    def _pair_interactively(self) -> JsonObject:
        device: dict[str, object] = {}

        def start() -> PairingPrompt[JsonObject]:
            nonlocal device
            pairing_config = require_object(self.config.get("pairing"), "pairing configuration")
            configured_device = require_object(pairing_config.get("device"), "pairing device")
            device = dict(configured_device)
            device["device_serial"] = uuid.uuid4().hex
            device["device_name"] = f"DownStream {uuid.uuid4().hex[:8]}"
            pairing = DevicePairing(self.session, device=device)
            pairing.start()
            return PairingPrompt(
                message=f"Open {pairing.approval_url} and enter Amazon code {pairing.code}",
                check=pairing.poll,
                timeout=pairing.expires_in,
                interval=pairing.interval,
                url=pairing.approval_url,
                code=pairing.code,
                expires_at=pairing.expires_at,
            )

        paired = run_device_pairing(
            input_bridge=getattr(self, "_input_bridge", None),
            wait_for_approval=self.wait_for_approval,
            start=start,
        )
        extensions = dict(paired.get("extensions")) if isinstance(paired.get("extensions"), dict) else {}
        device_info = dict(extensions.get("device_info")) if isinstance(extensions.get("device_info"), dict) else {}
        device_info.setdefault("device_type", require_string(device.get("device_type"), "pairing device type"))
        device_info.setdefault(
            "device_serial_number", require_string(device.get("device_serial"), "pairing device serial number")
        )
        extensions["device_info"] = device_info
        return {**paired, "extensions": extensions}

    @staticmethod
    def _normalize_paired_session(value: object) -> JsonObject:
        session = require_object(value, "paired session")
        tokens = require_object(session.get("tokens"), "paired tokens")
        bearer = require_object(tokens.get("bearer"), "paired bearer")
        access_token = require_string(bearer.get("access_token"), "paired access token")
        refresh_token = require_string(bearer.get("refresh_token"), "paired refresh token")
        expires_at = int(time.time()) + positive_int(bearer.get("expires_in"), "paired access token expiry")
        extensions = session.get("extensions")
        if not isinstance(extensions, dict):
            raise ValueError("Amazon returned no paired device information")
        device_info = extensions.get("device_info")
        if not isinstance(device_info, dict):
            raise ValueError("Amazon returned no paired device information")
        device_type = require_string(device_info.get("device_type"), "paired device type")
        device_id = require_string(device_info.get("device_serial_number"), "paired device serial number")
        raw_cookies = require_list(tokens.get("website_cookies"), "paired website cookies")
        cookies: list[JsonObject] = []
        for raw_cookie in raw_cookies:
            cookie = require_object(raw_cookie, "paired website cookie")
            name = require_string(cookie.get("Name"), "paired cookie name")
            domain = require_string(cookie.get("Domain"), "paired cookie domain")
            if domain.lstrip(".").lower() != "amazon.com":
                raise ValueError("Amazon returned a website cookie for an unexpected domain")
            expires = parsedate_to_datetime(require_string(cookie.get("Expires"), "paired cookie expiry"))
            cookies.append(
                {
                    "domain": ".primevideo.com",
                    "expires": int(expires.timestamp()),
                    "name": f"{name}-av" if name.endswith("-main") else name,
                    "path": require_string(cookie.get("Path"), "paired cookie path"),
                    "secure": str(cookie.get("Secure", "")).lower() == "true",
                    "value": require_string(cookie.get("Value"), "paired cookie value"),
                }
            )
        if not cookies:
            raise ValueError("Amazon paired without website cookies")
        return {
            "accessToken": access_token,
            "refreshToken": refresh_token,
            "expiresAt": expires_at,
            "deviceType": device_type,
            "deviceSerialNumber": device_id,
            "cookies": cookies,
        }

    @staticmethod
    def _paired_cookies_are_fresh(state: JsonObject) -> bool:
        cookies = require_list(state.get("cookies"), "saved website cookies")
        cutoff = time.time() + COOKIE_EXPIRY_MARGIN_SECONDS
        return bool(cookies) and all(
            isinstance(cookie, dict) and isinstance(cookie.get("expires"), int) and cookie["expires"] > cutoff
            for cookie in cookies
        )

    @classmethod
    def _paired_session_is_ready(cls, state: JsonObject) -> bool:
        # Skip startup bearer expiry checks because web calls use cookies and TV playback renews tokens lazily.
        expires_at = state.get("expiresAt")
        return (
            cls._paired_cookies_are_fresh(state)
            and isinstance(state.get("accessToken"), str)
            and bool(state["accessToken"])
            and isinstance(expires_at, int)
            and not isinstance(expires_at, bool)
            # Require TV device identity so legacy paired files without it re-pair once.
            and isinstance(state.get("deviceType"), str)
            and bool(state["deviceType"])
            and isinstance(state.get("deviceSerialNumber"), str)
            and bool(state["deviceSerialNumber"])
        )

    def _install_paired_session(self, state: JsonObject) -> None:
        refresh_token = require_string(state.get("refreshToken"), "saved refresh token")
        expires_at = state.get("expiresAt")
        if not isinstance(expires_at, int) or isinstance(expires_at, bool):
            raise ValueError("Amazon saved access token expiry must be an integer")
        tv_session = TVSession(
            refresh_token=refresh_token,
            device_type=require_string(state.get("deviceType"), "saved device type"),
            device_id=require_string(state.get("deviceSerialNumber"), "saved device serial number"),
            access_token=require_string(state.get("accessToken"), "saved access token"),
            access_expires_at=expires_at,
        )
        device = require_object(
            require_object(self.config.get("pairing"), "pairing configuration").get("device"), "pairing device"
        )
        user_agent = require_string(device.get("user_agent"), "pairing user agent")
        cookies = require_list(state.get("cookies"), "saved website cookies")
        parsed_cookies = []
        for raw_cookie in cookies:
            cookie = require_object(raw_cookie, "saved website cookie")
            parsed_cookies.append(
                create_cookie(
                    name=require_string(cookie.get("name"), "saved cookie name"),
                    value=require_string(cookie.get("value"), "saved cookie value"),
                    domain=require_string(cookie.get("domain"), "saved cookie domain"),
                    path=require_string(cookie.get("path"), "saved cookie path"),
                    secure=bool(cookie.get("secure")),
                    expires=positive_int(cookie.get("expires"), "saved cookie expiry"),
                )
            )
        # Isolate living-room bearer and manifest requests onto a cookie-free Android TV session.
        tv_http = clone_session(
            self.session,
            headers={
                "Accept-Language": "en-US",
                "User-Agent": user_agent,
            },
        )
        source_adapter = self.session.get_adapter("https://") if isinstance(self.session, Session) else None
        manifest_adapter = TimeoutHTTPAdapter(
            max_retries=source_adapter.max_retries if isinstance(source_adapter, HTTPAdapter) else 0,
            timeout=TV_REQUEST_TIMEOUT_SECONDS,
        )
        tv_http.mount("https://", manifest_adapter)
        tv_http.mount("http://", manifest_adapter)
        self._paired_refresh_token = refresh_token
        self._tv_session = tv_session
        old_tv_http, self._tv_http = getattr(self, "_tv_http", None), tv_http
        if old_tv_http is not None and hasattr(old_tv_http, "close"):
            old_tv_http.close()
        self._clear_provider_cookies()
        for cookie in parsed_cookies:
            self.session.cookies.set_cookie(cookie)
        self._paired_authentication = True
        self.cdm_client = "tv"
        self.follow_cdm_client()

    @staticmethod
    def _https_url(value: object, label: str) -> str:
        return _PAYLOAD.https_url(value, label)

    def _details(self, title_id: str, sections: tuple[str, ...]) -> JsonObject:
        response = self._authenticated_request(
            "GET",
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
        # DownStream's "Find it on Prime Video" button: the signed-in /search page
        # server-renders the first grid of result cards as HTML (further pages only exist
        # as client-side RPC pagination), so the cards are the contract: data-card-title,
        # data-card-entity-type, and the /detail/<title ID> anchor.
        response = self._authenticated_request("GET", self.endpoints["search"], params={"phrase": self.title})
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
            urls = [final_url, *(str(getattr(item, "url", "") or "") for item in history)]
            paths = [urlsplit(url).path.lower() for url in urls if url]
            if self._authentication_rejected(response) or any(
                "signin" in path or path.startswith("/ap/") or "captcha" in path for path in paths
            ):
                raise ValueError(
                    "Amazon authentication returned the sign-in/challenge flow instead of the search page — "
                    "refresh the Prime Video cookies"
                )

        seen: set[str] = set()
        for card in parser.cards:
            card_entitlement = card["entitlement"].strip().lower()
            if card_entitlement == "unentitled":
                # Not included with Prime: an Amazon Channel (Binge, Paramount+) or a store
                # purchase. A Channel title is downloaded from the brand's own service.
                continue
            if card["entity_type"].strip().lower() in ("episode", "episodes"):
                # Episode detail pages have no season structure get_titles can list;
                # the show itself appears as its own card.
                continue
            href = card["href"]
            try:
                # urljoin, not a "://" sniff: a relative href can carry :// inside its
                # own query string without being an absolute URL.
                title_id = self.parse_title(urljoin("https://www.primevideo.com", href))
            except ValueError:
                continue
            if title_id in seen:
                continue
            seen.add(title_id)
            entitlement = "Available" if card_entitlement == "entitled" else None
            yield make_search_result(
                SearchResult,
                id_=title_id,
                title=card["title"],
                label=card["entity_type"] or None,
                url=f"https://www.primevideo.com/detail/{title_id}",
                image=optional_https_url(card["image"]),
                entitlement=entitlement,
            )

    @staticmethod
    def _detail_image(detail: object, preferred_keys: tuple[str, ...]) -> str | None:
        if not isinstance(detail, dict):
            return None
        images = detail.get("images")
        if not isinstance(images, dict):
            return None
        for key in preferred_keys:
            if (url := optional_https_url(images.get(key))) is not None:
                return url
        return None

    def get_titles(self) -> Titles_T:
        if not self.ID_RE.fullmatch(self.title):
            raise ValueError(f"Amazon Prime Video titles must be a title ID or URL, not a search query: {self.title!r}")
        widgets = self._details(self.title, ("Atf", "Btf"))
        page_context = require_object(widgets.get("pageContext"), "page context")
        detail = require_object(
            require_object(widgets.get("productDetails"), "product details").get("detail"), "title detail"
        )
        page_type = require_string(page_context.get("subPageType"), "title type")
        root_cover_url = self._detail_image(detail, ("packshot", "titleshot", "covershot", "heroshot"))

        if page_type in ("Movie", "Event"):
            return Movies(
                [
                    Movie(
                        id_=require_string(detail.get("catalogId"), "catalog ID"),
                        service=self.__class__,
                        name=require_string(detail.get("title"), "title"),
                        year=release_year(detail.get("releaseYear")),
                        language=None,
                        data=with_artwork(detail, cover_url=root_cover_url),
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
            series_cover_url = (
                self._detail_image(season_detail, ("packshot", "titleshot", "covershot", "heroshot")) or root_cover_url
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
                    episode_cover_url = self._detail_image(
                        episode_detail, ("covershot", "packshot", "titleshot", "heroshot")
                    )
                    episodes.append(
                        Episode(
                            id_=episode_id,
                            service=self.__class__,
                            title=show_name,
                            season=season_number,
                            number=sequence,
                            name=require_string(episode_detail.get("title"), "episode title"),
                            year=release_year(episode_detail.get("releaseYear")),
                            language=None,
                            data=with_artwork(episode, cover_url=episode_cover_url, series_cover_url=series_cover_url),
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
        response = self._authenticated_request(
            "GET",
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

    def _tv_request(self, method: str, url: str, operation: str, **kwargs: object) -> Response:
        if self._tv_http is None:
            raise RuntimeError("Amazon paired TV playback is unavailable")
        return cast(
            Response,
            provider_request(
                self._tv_http,
                method,
                url,
                service="Amazon",
                operation=operation,
                raise_on_outage=True,
                timeout=TV_REQUEST_TIMEOUT_SECONDS,
                **kwargs,
            ),
        )

    @staticmethod
    def _validate_tv_response(
        response: Response, operation: str, *, rejection_statuses: frozenset[int] = frozenset()
    ) -> None:
        if response.status_code in rejection_statuses:
            raise TVAuthenticationRejected(f"Amazon rejected the paired TV authentication ({operation})")
        if response.status_code == 403:
            raise RuntimeError(f"Amazon {operation} was refused")
        if response.status_code >= 400:
            raise RuntimeError(f"Amazon {operation} failed (HTTP {response.status_code})")

    def _tv_access_token(self, *, force_refresh: bool = False) -> str:
        tv = self._tv_session
        if tv is None:
            raise RuntimeError("Amazon paired TV playback is unavailable")
        if not force_refresh and tv.access_expires_at > time.time() + COOKIE_EXPIRY_MARGIN_SECONDS:
            return tv.access_token

        device = require_object(
            require_object(self.config.get("pairing"), "pairing configuration").get("device"), "pairing device"
        )
        response = self._tv_request(
            "POST",
            f"{API_BASE}/auth/token",
            "pairing renewal",
            headers={
                "Content-Type": "application/json",
            },
            json={
                "app_name": require_string(device.get("app_name"), "pairing app name"),
                "app_version": require_string(device.get("app_version"), "pairing app version"),
                "source_token": tv.refresh_token,
                "source_token_type": "refresh_token",
                "requested_token_type": "access_token",
            },
        )
        self._validate_tv_response(response, "access token request", rejection_statuses=TV_TOKEN_REJECTION_STATUSES)
        payload = require_object(response.json(), "access token response")
        access_token = require_string(payload.get("access_token"), "access token")
        access_expires_at = int(time.time()) + positive_int(payload.get("expires_in"), "access token expiry")
        tv.access_token, tv.access_expires_at = access_token, access_expires_at
        return access_token

    def _configured_profile_index(self) -> int | None:
        raw_preferences = self.config.get("preferences")
        if raw_preferences is not None and not isinstance(raw_preferences, dict):
            raise ValueError("Amazon preferences must be an object")
        configured_index = (raw_preferences or {}).get("profile")
        if configured_index is None:
            return None
        if not isinstance(configured_index, int) or isinstance(configured_index, bool) or configured_index < 0:
            raise ValueError("Amazon profile preference must be a non-negative integer")
        return configured_index

    def _configured_cdn_order(self) -> list[str]:
        raw_preferences = self.config.get("preferences")
        if raw_preferences is not None and not isinstance(raw_preferences, dict):
            raise ValueError("Amazon preferences must be an object")
        configured = (raw_preferences or {}).get("cdn")
        if configured is None:
            return []
        names = [configured] if isinstance(configured, str) else configured
        if not isinstance(names, list) or not all(isinstance(name, str) for name in names):
            raise ValueError("Amazon cdn preference must be a string or a list of strings")
        cleaned = [name.strip().lower() for name in names if name.strip()]
        if not cleaned and names:
            raise ValueError("Amazon cdn preference entries must be non-empty strings")
        return cleaned

    def _select_manifest_candidate(
        self, candidates: list[dict[str, Any]], playback_urls: dict[str, Any]
    ) -> dict[str, Any] | None:
        """Pick the manifest CDN: configured preference, then Amazon's failover order, then Akamai, then the first."""
        policy = playback_urls.get("failoverPolicy")
        amazon_order = policy.get("cdnOrder") if isinstance(policy, dict) else None
        if not isinstance(amazon_order, list):
            amazon_order = []
        preferred = self._configured_cdn_order() + [
            name.strip().lower() for name in amazon_order if isinstance(name, str) and name.strip()
        ]
        for name in preferred:
            for candidate in candidates:
                if str(candidate.get("cdn", "")).strip().lower() == name:
                    return candidate
        for candidate in candidates:
            if "akamai" in str(candidate.get("cdn", "")).lower():
                return candidate
        return candidates[0] if candidates else None

    def _tv_profile_id(self, *, refreshed_access: bool = False) -> str:
        tv = self._tv_session
        if tv is None:
            raise RuntimeError("Amazon paired TV playback is unavailable")
        configured_index = self._configured_profile_index()
        host = urlsplit(self.endpoints["playback"]).netloc
        response = self._tv_request(
            "GET",
            f"https://{host}/lrcedge/getDataByJavaTransform/v1/lr/profiles/profileSelection",
            "profile request",
            params={"deviceTypeID": tv.device_type, "deviceID": tv.device_id},
            headers={
                "Authorization": f"Bearer {self._tv_access_token(force_refresh=refreshed_access)}",
                "Accept": "application/json",
            },
        )
        if response.status_code in TV_BEARER_REJECTION_STATUSES and not refreshed_access:
            return self._tv_profile_id(refreshed_access=True)
        self._validate_tv_response(response, "profile request", rejection_statuses=TV_BEARER_REJECTION_STATUSES)
        profiles = require_list(
            require_object(require_object(response.json(), "profile response").get("resource"), "profile resource").get(
                "profiles"
            ),
            "profiles",
        )
        valid_profiles = [require_object(item, "profile") for item in profiles]
        if configured_index is not None:
            if configured_index >= len(valid_profiles):
                raise ValueError(
                    f"Amazon profile preference {configured_index} is outside the {len(valid_profiles)} available profiles"
                )
            return require_string(valid_profiles[configured_index].get("profileId"), "playback profile ID")
        profile = next((item for item in valid_profiles if item.get("isDefaultProfile")), None)
        profile = profile or (valid_profiles[0] if valid_profiles else None)
        if profile is None:
            raise ValueError("Amazon returned no playback profile")
        return require_string(profile.get("profileId"), "playback profile ID")

    def _tv_actor_token(self, *, force_refresh: bool = False, rejected_token: str | None = None) -> str:
        lock = self.__dict__.setdefault("_tv_auth_lock", threading.Lock())
        with lock:
            tv = self._tv_session
            if tv is None:
                raise RuntimeError("Amazon paired TV playback is unavailable")
            unexpired = bool(tv.actor_token) and tv.actor_expires_at > time.time() + COOKIE_EXPIRY_MARGIN_SECONDS
            if unexpired and (not force_refresh or (rejected_token is not None and tv.actor_token != rejected_token)):
                return tv.actor_token

            device = require_object(
                require_object(self.config.get("pairing"), "pairing configuration").get("device"), "pairing device"
            )
            response = self._tv_request(
                "POST",
                f"{API_BASE}/auth/token",
                "actor renewal",
                headers={"Content-Type": "application/json"},
                json={
                    "actor_id": self._tv_profile_id(),
                    "app_name": require_string(device.get("app_name"), "pairing app name"),
                    "requested_token_type": "actor_access_token",
                    "source_token_type": "refresh_token",
                    "source_device_tokens": [
                        {
                            "device_type": tv.device_type,
                            "account_refresh_token": {"token": tv.refresh_token},
                        }
                    ],
                },
            )
            self._validate_tv_response(response, "actor token request", rejection_statuses=TV_TOKEN_REJECTION_STATUSES)
            tokens = require_list(
                require_object(response.json(), "actor token response").get("device_tokens"), "actor tokens"
            )
            if not tokens:
                raise ValueError("Amazon returned no actor token")
            actor = require_object(
                require_object(tokens[0], "actor token entry").get("actor_access_token"), "actor token"
            )
            actor_token = require_string(actor.get("token"), "actor access token")
            actor_expires_at = int(time.time()) + positive_int(actor.get("expires_in"), "actor token expiry")
            tv.actor_token, tv.actor_expires_at = actor_token, actor_expires_at
            return actor_token

    @staticmethod
    def _record_episode_action(title: Title_T, action: JsonObject, details: JsonObject, *, unique: bool) -> None:
        if not isinstance(title, Episode):
            return
        cues = details.get("entitlementCues")
        entitlement = cues.get("entitlementType") if isinstance(cues, dict) else None
        preview = any(
            marker in str(action.get(field, "")).casefold()
            for field in ("type", "label", "title")
            for marker in ("trailer", "preview")
        )
        record_episode_access(
            title,
            details,
            action,
            granted=unique
            and not preview
            and not details.get("promotedAcquisitionGroup")
            and (not cues or entitlement == "Entitled"),
            denied=entitlement == "Unentitled",
        )

    def _living_room_playback_envelope(self, title: Title_T, *, actor_token: str) -> str | None:
        tv = self._tv_session
        if tv is None:
            raise RuntimeError("Amazon paired TV playback is unavailable")
        host = urlsplit(self.endpoints["playback"]).netloc
        response = self._tv_request(
            "GET",
            f"https://{host}/lrcedge/getDataByJavaTransform/v1/lr/detailsPage/detailsPageATF",
            "living-room details request",
            params={
                "itemId": title.id,
                "presentationScheme": "android-tv-react",
                "deviceTypeID": tv.device_type,
                "deviceID": tv.device_id,
                "roles": "playback-envelope-supported",
            },
            headers={
                "Authorization": f"Bearer {actor_token}",
                "Accept": "application/json",
            },
        )
        self._validate_tv_response(
            response, "living-room details request", rejection_statuses=TV_BEARER_REJECTION_STATUSES
        )
        resource = require_object(
            require_object(response.json(), "living-room response").get("resource"), "living-room resource"
        )
        actions = require_list(resource.get("actions"), "living-room actions")
        offers: list[tuple[JsonObject, str]] = []
        for raw_action in actions:
            action = require_object(raw_action, "living-room action")
            if any(
                isinstance(value, str) and "trailer" in value.casefold()
                for value in (action.get("title"), action.get("label"), action.get("type"))
            ):
                continue
            metadata = action.get("metadata")
            if not isinstance(metadata, dict):
                continue
            experience = metadata.get("playbackExperienceMetadata")
            if not isinstance(experience, dict):
                continue
            envelope = experience.get("playbackEnvelope")
            if isinstance(envelope, str) and envelope:
                offers.append((action, envelope))
        if not offers:
            return None
        action, envelope = offers[0]
        self._record_episode_action(title, action, resource, unique=len(offers) == 1)
        return envelope

    def _playback_envelope(self, title: Title_T) -> str:
        request_id = "".join(secrets.choice(string.ascii_uppercase + string.digits) for _ in range(20))
        response = self._authenticated_request(
            "GET",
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
                self._record_episode_action(title, action, enrichment, unique=len(actions) == 1)
                return envelope

        cues = enrichment.get("entitlementCues")
        acquisition = enrichment.get("promotedAcquisitionGroup")
        message = "the account is not entitled to this title"
        label = acquisition.get("label") if isinstance(acquisition, dict) else None
        if isinstance(label, str) and label.startswith("Subscribe to "):
            brand = label.removeprefix("Subscribe to ").strip()
            service = CHANNEL_SERVICES.get(brand.casefold(), f"{brand}'s own service")
            raise click.ClickException(
                f"Amazon did not provide full-title playback: this title is on the {brand} Channel, "
                f"not included with Prime; use {service}"
            )
        if isinstance(cues, dict):
            focus = cues.get("focusMessage")
            if isinstance(focus, dict) and isinstance(focus.get("message"), str):
                message = focus["message"]
            elif isinstance(focus, str) and focus:
                message = focus
        raise click.ClickException(f"Amazon did not provide full-title playback: {message}")

    def _streaming_technology(self) -> JsonObject:
        codec = "H264"
        requested_codecs = getattr(getattr(self, "track_request", None), "codecs", [])
        if requested_codecs and requested_codecs != [Video.Codec.AVC]:
            raise FiltersRejected("Amazon playback currently supports AVC video only")
        requested_ranges = getattr(getattr(self, "track_request", None), "ranges", [Video.Range.SDR])
        if requested_ranges != [Video.Range.SDR]:
            raise FiltersRejected("Amazon playback currently supports SDR video only")
        return {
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

    def _playback_body(self, title: Title_T, envelope: str) -> JsonObject:
        technology = self._streaming_technology()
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

    def _living_room_playback_body(self, title: Title_T, envelope: str) -> JsonObject:
        technology = {
            **self._streaming_technology(),
            "drmStrength": "L40",
            "dynamicRangeFormats": ["None"],
            "edgeDeliveryAuthorizationSchemes": ["PVExchangeV1", "Transparent"],
        }
        return {
            "globalParameters": {
                "deviceCapabilityFamily": "LivingRoomPlayer",
                "playbackEnvelope": envelope,
                "capabilityDiscriminators": {"discriminators": {"software": {}, "version": 1}},
            },
            "timedTextUrlsRequest": {"supportedTimedTextFormats": ["TTMLv2", "DFXP"]},
            "transitionTimecodesRequest": {},
            "vodPlaylistedPlaybackUrlsRequest": {
                "device": {
                    "displayBasedVending": "supported",
                    "displayHeight": 2304,
                    "displayWidth": 4096,
                    "hdcpLevel": "2.2",
                    "maxVideoResolution": "1080p",
                    "category": "Tv",
                    "platform": "Android",
                    "streamingTechnologies": {"DASH": technology},
                    "supportedStreamingTechnologies": ["DASH"],
                },
                "playbackSettingsRequest": {
                    "firmware": "UNKNOWN",
                    "playerType": "xp",
                    "responseFormatVersion": "1.0.0",
                    "titleId": title.id,
                },
            },
        }

    def _ux_locale(self) -> str:
        # Only the language: the playback region stays the account's Australian fe stack (#447).
        language = service_default(self, "default_language")
        return language.replace("-", "_") if language else "en_EN"

    def _living_room_playback_params(self, title: Title_T) -> JsonObject:
        tv = self._tv_session
        if tv is None:
            raise RuntimeError("Amazon paired TV playback is unavailable")
        return {
            "deviceID": tv.device_id,
            "deviceTypeID": tv.device_type,
            "firmware": 1,
            "marketplaceID": self.marketplace_id,
            "titleId": title.id,
            "uxLocale": self._ux_locale(),
        }

    # Prefer living-room DASH manifests on paired sessions to unlock EC-3 5.1 and Atmos audio omitted on web.
    def _request_living_room_playback(self, title: Title_T) -> tuple[Response, str] | None:
        # Re-fetch the playback envelope alongside actor_token on 401 because Amazon binds envelopes to that token.
        rejected_token: str | None = None
        for refresh_actor in (False, True):
            actor_token = self._tv_actor_token(force_refresh=refresh_actor, rejected_token=rejected_token)
            try:
                envelope = self._living_room_playback_envelope(title, actor_token=actor_token)
            except TVAuthenticationRejected:
                if refresh_actor:
                    raise
                rejected_token = actor_token
                continue
            if envelope is None:
                return None
            response = self._tv_request(
                "POST",
                self.endpoints["playback"],
                "living-room playback request",
                params=self._living_room_playback_params(title),
                data=json.dumps(self._living_room_playback_body(title, envelope)),
                headers={
                    "Accept": "application/json",
                    "Authorization": f"Bearer {actor_token}",
                    "Content-Type": "text/plain",
                },
            )
            if response.status_code not in TV_BEARER_REJECTION_STATUSES:
                self._validate_tv_response(response, "living-room playback request")
                return response, envelope
            rejected_token = actor_token
        raise TVAuthenticationRejected("Amazon rejected the paired TV authentication (playback request)")

    def _fallback_from_tv_authentication(self, title: Title_T) -> tuple[Response, str] | None:
        self._auth_lifecycle.session_rejected("pairing")
        if not self._install_cookie_fallback():
            self._auth_lifecycle.repairing("pairing")
            self._repair_rejected_paired_session(self._paired_refresh_token)
            living_room = self._request_living_room_playback(title)
            self._auth_lifecycle.authenticated("pairing")
            return living_room
        self._auth_lifecycle.fallback("pairing", "cookies")
        self._auth_lifecycle.mark_recovery_pending("cookies", key=("POST", "playback"))
        self._configure_account()
        return self._request_playback(title)

    def _request_playback(self, title: Title_T) -> tuple[Response, str]:
        if getattr(self, "_account_configuration_stale", False):
            self._configure_account()
        if getattr(self, "_tv_session", None) is not None:
            try:
                living_room = self._request_living_room_playback(title)
            except TVAuthenticationRejected:
                living_room = self._fallback_from_tv_authentication(title)
            if living_room is not None:
                return living_room

        def request(envelope: str) -> Response:
            device_type = require_string(self.config.get("device_type"), "browser device type")
            params = {
                "deviceID": self.device_id,
                "deviceTypeID": device_type,
                "gascEnabled": "true",
                "marketplaceID": self.marketplace_id,
                "uxLocale": self._ux_locale(),
                "firmware": 1,
                "titleId": title.id,
                "nerid": "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(24)),
            }
            return self.session.post(
                self.endpoints["playback"],
                params=params,
                data=json.dumps(self._playback_body(title, envelope)),
            )

        paired_before_envelope = getattr(self, "_paired_authentication", False)
        envelope = self._playback_envelope(title)
        if paired_before_envelope and not self._paired_authentication:
            self._configure_account()
            envelope = self._playback_envelope(title)
        response = request(envelope)
        if getattr(self, "_paired_authentication", False) and self._authentication_rejected(response):
            self._auth_lifecycle.session_rejected("pairing")
            if self._install_cookie_fallback():
                self._auth_lifecycle.fallback("pairing", "cookies")
                self._auth_lifecycle.mark_recovery_pending("cookies", key=("POST", "playback"))
                self._configure_account()
                envelope = self._playback_envelope(title)
                response = request(envelope)
        return response, envelope

    @staticmethod
    def _playback_urls(playback: JsonObject) -> tuple[JsonObject, str | None]:
        playlisted = playback.get("vodPlaylistedPlaybackUrls")
        if isinstance(playlisted, dict):
            result = require_object(playlisted.get("result"), "playlisted playback result")
            raw_urls = require_object(result.get("playbackUrls"), "playlisted playback URLs")
            playlist = require_list(raw_urls.get("intraTitlePlaylist"), "intra-title playlist")
            main = next(
                (
                    require_object(item, "playlist item")
                    for item in playlist
                    if isinstance(item, dict) and item.get("type") == "Main"
                ),
                None,
            )
            if main is None:
                raise ValueError("Amazon returned no main-title playlist")
            normalized = dict(raw_urls)
            normalized["urlMetadata"] = require_object(main.get("manifestMetadata"), "playback URL metadata")
            normalized["urlSets"] = require_list(main.get("urls"), "manifest URLs")
            for key in ("audioTracks", "defaultAudioTrackId"):
                if main.get(key) is not None:
                    normalized[key] = main[key]
            return normalized, None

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
        return playback_urls, session_handoff_token

    def _living_room_manifest(self, manifest_url: str) -> DASH:
        if self._tv_http is None:
            raise RuntimeError("Amazon paired TV playback is unavailable")
        return load_manifest(
            DASH,
            manifest_url,
            session=self._tv_http,
            service="Amazon",
            timeout=TV_REQUEST_TIMEOUT_SECONDS,
        )

    def get_tracks(self, title: Title_T) -> Tracks:
        response, envelope = self._request_playback(title)
        response.raise_for_status()
        playback = require_object(response.json(), "playback response")
        if playback.get("globalError") or playback.get("errorsByResource"):
            raise RuntimeError("Amazon playback failed")
        self._complete_cookie_recovery(("POST", "playback"), response)
        playback_urls, session_handoff_token = self._playback_urls(playback)
        metadata = require_object(playback_urls.get("urlMetadata"), "playback URL metadata")
        if metadata.get("streamingProtocol") != "DASH":
            raise ValueError("Amazon returned an unsupported playback protocol")
        candidates = [
            require_object(item, "manifest") for item in require_list(playback_urls.get("urlSets"), "manifest URLs")
        ]
        manifest = self._select_manifest_candidate(candidates, playback_urls)
        if manifest is None:
            raise ValueError("Amazon returned no DASH manifest")
        manifest_url = self._https_url(manifest.get("url"), "manifest")
        # _playback_urls requires a handoff for web or the Main playlist for TV.
        if isinstance(title, Episode):
            full_title = title.data.get("availability") == {"access": "granted"}
            record_episode_access(title, playback, playback_urls, granted=full_title and bool(envelope.strip()))
        playback_family = "living_room" if session_handoff_token is None else "web"
        dash = (
            self._living_room_manifest(manifest_url)
            if playback_family == "living_room"
            else load_manifest(DASH, manifest_url, session=self.session, service="Amazon")
        )
        title.language = (
            title.language or self._default_audio_language(playback_urls) or self._manifest_audio_language(dash)
        )
        tracks = manifest_tracks(dash, service="Amazon", language=title.language, kind="DASH")
        for track in tracks:
            track_data = require_object(track.data, "track data")
            amzn_data = require_object(track_data.setdefault("amzn", {}), "Amazon track data")
            amzn_data["playback_envelope"] = envelope
            amzn_data["playback_family"] = playback_family
            if session_handoff_token is not None:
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
        playback_family = amzn_data.get("playback_family", "web")
        if playback_family not in {"living_room", "web"}:
            raise ValueError("Amazon track has an invalid playback family")
        challenge_bytes = challenge.encode() if isinstance(challenge, str) else challenge
        body: JsonObject
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json; charset=utf-8",
            "x-gasc-enabled": "true",
            "x-request-priority": "CRITICAL",
        }
        if playback_family == "living_room":
            if self._tv_session is None:
                raise RuntimeError("Amazon paired TV playback is unavailable for this track")
            body = {
                "playbackEnvelope": envelope,
                "licenseChallenge": base64.b64encode(challenge_bytes).decode(),
                "deviceCapabilityFamily": "LivingRoomPlayer",
                "packagingFormat": "MPEG_DASH",
            }
            params = self._living_room_playback_params(title)
        else:
            session_handoff_token = require_string(amzn_data.get("session_handoff_token"), "session handoff token")
            device_type = require_string(self.config.get("device_type"), "browser device type")
            # The provider names this sessionization value sessionHandoff in the web licence body.
            body = {
                "playbackEnvelope": envelope,
                "licenseChallenge": base64.b64encode(challenge_bytes).decode(),
                "deviceCapabilityFamily": "WebPlayer",
                "sessionHandoff": session_handoff_token,
            }
            params = {
                "deviceID": self.device_id,
                "deviceTypeID": device_type,
                "gascEnabled": "true",
                "marketplaceID": self.marketplace_id,
                "uxLocale": self._ux_locale(),
                "firmware": 1,
                "titleId": title.id,
            }
        if system == "widevine":
            body["includeHdcpTestKey"] = True
        if playback_family == "living_room":

            def request_tv_license(
                *, refresh_actor: bool = False, rejected_token: str | None = None
            ) -> tuple[Response, str]:
                actor_token = self._tv_actor_token(force_refresh=refresh_actor, rejected_token=rejected_token)
                tv_headers = {
                    **headers,
                    "Authorization": f"Bearer {actor_token}",
                }
                return (
                    self._tv_request(
                        "POST",
                        self.endpoints[f"{system}_license"],
                        "licence request",
                        params=params,
                        json=body,
                        headers=tv_headers,
                    ),
                    actor_token,
                )

            # Never fall back to web cookies during licensing because tracks are bound to their manifest family.
            response, used_token = request_tv_license()
            if response.status_code in TV_BEARER_REJECTION_STATUSES:
                response, _ = request_tv_license(refresh_actor=True, rejected_token=used_token)
        else:
            response = self.session.post(
                self.endpoints[f"{system}_license"],
                params=params,
                json=body,
                headers=headers,
            )
        status = getattr(response, "status_code", 200)
        if isinstance(status, int) and status >= 400:
            if playback_family == "living_room":
                self._validate_tv_response(response, f"{system} licence request")
            raise RuntimeError(f"Amazon {system} licence HTTP {status}{self._licence_error_detail(response)}")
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
            if event_type in ("SKIP_INTRO", "SKIP_RECAP"):
                markers.append((start, "Intro" if event_type == "SKIP_INTRO" else "Recap"))
                end = timestamp_ms(event.get("endTimeMs"))
                if end is not None:
                    markers.append((end, "Main Content"))
            elif event_type == "END_CREDITS":
                markers.append((start, "Credits"))
        unique_markers: dict[int, str] = {}
        for timestamp, name in markers:
            existing = unique_markers.get(timestamp)
            if existing is None or (existing == "Main Content" and name != "Main Content"):
                unique_markers[timestamp] = name
        return Chapters([Chapter(timestamp=timestamp, name=name) for timestamp, name in unique_markers.items()])
