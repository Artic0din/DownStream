"""HBO Max service for current show and movie URLs."""

from __future__ import annotations

import base64
import json
import math
import re
import threading
import time
import uuid
from collections.abc import Callable, Generator
from datetime import date, datetime, timezone
from http.client import responses
from http.cookiejar import CookieJar
from typing import cast
from urllib.parse import urlsplit

import click
from langcodes import Language
from requests import HTTPError, Response

from downstream.services._common.availability import record_episode_access
from downstream.services._common.payloads import (
    JsonObject,
    PayloadValidator,
    cookie_value,
    optional_https_url,
    make_search_result,
    service_default,
    with_artwork,
)
from downstream.services._common.provider_http import load_manifest_tracks, raise_if_outage, request as provider_request
from downstream.services._common import retry_log_filter  # noqa: F401
from downstream.services._common.paired_auth import (
    AuthLifecycle,
    FallbackOutcome,
    FallbackReason,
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
from downstream.downloader.core.service import Service
from downstream.downloader.core.titles import Episode, Movie, Movies, Series, Title_T, Titles_T
from downstream.downloader.core.tracks import Chapter, Chapters, Tracks

from .pairing import DevicePairing, REQUEST_TIMEOUT


TOKEN_EXPIRY_MARGIN = 60
POSTER_IMAGE_KINDS = (
    "poster-with-logo",
    "cover-artwork",
    "cover-artwork-square",
    "cover-artwork-horizontal",
    "default",
)
STILL_IMAGE_KINDS = ("default", "cover-artwork-horizontal", "cover-artwork", "poster-with-logo")
_PAYLOAD = PayloadValidator("HBO Max")
require_object = _PAYLOAD.object
require_list = _PAYLOAD.list
require_string = _PAYLOAD.string


def require_integer(value: object, name: str) -> int:
    return _PAYLOAD.integer(value, name, minimum=0)


def raise_for_status(response: Response, operation: str) -> None:
    """Raise for a failed response like Response.raise_for_status(), without the URL and its licence auth token."""
    raise_if_outage(response, service="HBO Max", operation=operation)
    if response.status_code >= 400:
        # The reason phrase ("Unauthorized", "Forbidden") is what the core classifies as a sign-in failure,
        # and HTTP/2 responses carry none, so fall back to the standard phrase for the status.
        reason = response.reason or responses.get(response.status_code, "")
        raise HTTPError(f"HBO Max {operation} failed (HTTP {response.status_code} {reason})", response=response)


def playready_max_security_level(cdm: object) -> str:
    """Return the highest PlayReady security level the CDM can decrypt.

    The HBO Max playback request advertises this value, so it must not exceed
    the selected CDM's level or licences may arrive that it cannot decrypt.
    Declared tiers map exactly (3000/2000/150), and levels in an intermediate
    band step down to the highest tier they support. Undeclared values —
    including the Widevine-style default of 3 that downstream's CustomRemoteCDM
    uses when no PlayReady tier is declared — stay at the conservative sl2000,
    the most common PlayReady device tier.
    """
    try:
        level = int(getattr(cdm, "security_level", None) or 0)
    except (TypeError, ValueError):
        level = 0
    if 150 <= level < 2000:
        # Intermediate levels support sl150 but not sl2000.
        return "sl150"
    # Declared tiers only: an unrecognized number (a future 3001, a stray 149)
    # must not advertise a tier the CDM never declared.
    return {3000: "sl3000", 2000: "sl2000"}.get(level, "sl2000")


class HMAX(Service):
    """Fetch HBO Max metadata, DASH tracks, chapters, and DRM licences."""

    _sessions = SessionStore.from_config("HMAX")
    _auth_lifecycle = AuthLifecycle.descriptor()

    ALIASES = ("MAX", "HBOMAX")
    AUTH_METHODS = ("pairing", "cookies")
    CONTENT_TYPES = ("show", "movie", "standalone")
    # Limited series (e.g. Chernobyl) use /mini-series/ links; the show route serves the same ID.
    CONTENT_TYPE_ALIASES = {"mini-series": "show"}
    HOSTS = ("hbomax.com", "www.hbomax.com", "play.hbomax.com", "max.com", "www.max.com", "play.max.com")
    COOKIE_DOMAINS = ("hbomax.com", "max.com", "discomax.com")
    LICENSE_DOMAINS = ("discomax.com", "hbomax.com", "max.com", "wbd.com")

    @staticmethod
    @click.command(name="HMAX", short_help="https://www.hbomax.com", help=__doc__)
    @click.argument("title", type=str)
    @click.pass_context
    def cli(ctx: click.Context, title: str) -> HMAX:
        return HMAX(ctx, title)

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
        self.device_id = str(uuid.uuid4())
        self._cdm_owner = ctx.obj
        cdm = getattr(ctx.obj, "cdm", None)
        self.drm_system = "playready" if is_playready_cdm(cdm) else "widevine"
        self.playready_security_level = playready_max_security_level(cdm)
        self._license_url_lock = threading.Lock()
        self._auth_lock = threading.RLock()
        self._api_headers: dict[str, str] = {}
        self._paired = False
        self._paired_token: str | None = None
        self._paired_expires_at = 0
        self._rejected_paired_tokens: set[str] = set()
        super().__init__(ctx)

    @classmethod
    def parse_title(cls, title: str) -> tuple[str, str]:
        parsed = urlsplit(title)
        if parsed.scheme or parsed.netloc:
            if parsed.scheme != "https" or parsed.hostname not in cls.HOSTS:
                raise ValueError("Expected an HBO Max show or movie URL")
        parts = [part for part in parsed.path.split("/") if part]
        content_type = cls.CONTENT_TYPE_ALIASES.get(parts[-2], parts[-2]) if len(parts) >= 2 else ""
        if content_type not in cls.CONTENT_TYPES or not re.fullmatch(r"[A-Za-z0-9-]{4,}", parts[-1]):
            raise ValueError("Expected an HBO Max show or movie URL or type/ID")
        return content_type, parts[-1]

    @staticmethod
    def https_url(value: object, name: str) -> str:
        return _PAYLOAD.https_url(value, name)

    @classmethod
    def _license_url(cls, value: object) -> str:
        return _PAYLOAD.https_url(
            value,
            "licence",
            domains=cls.LICENSE_DOMAINS,
            message="HBO Max licence URL is not on an allowed host",
        )

    def _get_auth_lock(self) -> threading.RLock:
        lock = self.__dict__.get("_auth_lock")
        if lock is None:
            lock = self.__dict__.setdefault("_auth_lock", threading.RLock())
        return lock

    def endpoint(self, name: str, **values: str) -> str:
        endpoints = require_object(self.config.get("endpoints"), "endpoint configuration")
        template = require_string(endpoints.get(name), f"{name} endpoint")
        return self.https_url(template.format(**values), name)

    def authenticate(self, cookies: CookieJar | None = None, credential: Credential | None = None) -> None:
        with self._get_auth_lock():
            super().authenticate(cookies, credential)
            self._auth_lifecycle.ready()
            if self.config.get("session_file"):
                self._ensure_fresh_paired_session()
                method = "pairing" if self._paired else "cookies"
                self._auth_lifecycle.authenticated(method)
                return

            if not self._authenticate_cookies(cookies, raise_if_rejected=True):
                raise ValueError("HBO Max authentication cookies must include the st cookie")
            self._auth_lifecycle.session_present("cookies")
            self._auth_lifecycle.authenticated("cookies")

    def _authenticate_cookies(self, cookies: CookieJar | None = None, *, raise_if_rejected: bool = False) -> bool:
        source = cookies or self.session.cookies
        session_token = cookie_value(source, "st", domains=self.COOKIE_DOMAINS)
        if not session_token:
            return False
        session_value = cookie_value(source, "session", domains=self.COOKIE_DOMAINS)
        device_id = self._session_device_id(session_value) or self.device_id
        if not self._install_authentication(session_token, device_id):
            if raise_if_rejected:
                raise ValueError("HBO Max rejected the browser authentication session")
            return False
        return True

    def _install_authentication(
        self,
        token: str,
        device_id: str,
        *,
        expires_at: int = 0,
        paired: bool = False,
    ) -> bool:
        api_headers = self._authentication_headers(token, device_id)
        response = self.session.post(
            self.endpoint("bootstrap"),
            headers=api_headers.copy(),
            timeout=REQUEST_TIMEOUT,
        )
        if self._authentication_rejected(response):
            return False
        raise_for_status(response, "bootstrap request")
        api_headers["x-wbd-session-state"] = require_string(
            response.headers.get("x-wbd-session-state"), "bootstrap session state"
        )
        with self._get_auth_lock():
            self.device_id = device_id
            self._api_headers = api_headers
            self._paired = paired
            self._paired_token = token if paired else None
            self._paired_expires_at = expires_at if paired else 0
        return True

    @staticmethod
    def _authentication_rejected(response: Response) -> bool:
        if getattr(response, "status_code", 200) == 401:
            return True
        if getattr(response, "status_code", 200) not in {400, 403}:
            return False
        try:
            payload = response.json()
        except (TypeError, ValueError):
            return False
        if not isinstance(payload, dict) or not isinstance(payload.get("errors"), list):
            return False
        return any(isinstance(error, dict) and error.get("code") == "invalid.token" for error in payload["errors"])

    def _authentication_headers(self, token: str, device_id: str) -> dict[str, str]:
        if not token or not device_id:
            raise ValueError("HBO Max returned an invalid authentication session")

        headers = require_object(self.config.get("headers"), "header configuration")
        if not all(isinstance(key, str) and isinstance(value, str) for key, value in headers.items()):
            raise ValueError("HBO Max returned invalid header configuration")
        device = require_object(self.config.get("device"), "device configuration")
        device_headers = require_object(device.get("headers"), "device header configuration")
        if not all(isinstance(key, str) and isinstance(value, str) for key, value in device_headers.items()):
            raise ValueError("HBO Max returned invalid device header configuration")

        api_headers = dict(cast(dict[str, str], headers))
        api_headers.update(
            {key: value.format(device_id=device_id) for key, value in cast(dict[str, str], device_headers).items()}
        )
        language = service_default(self, "default_language")
        if language:
            api_headers["x-wbd-preferred-language"] = language
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        ace = "|".join(
            (
                stamp,
                require_string(self.config.get("ace_region"), "ACE region"),
                require_string(self.config.get("ace_tier"), "ACE tier"),
                str(self.config.get("ace_flags", "")),
            )
        )
        api_headers.update(
            {
                "Authorization": f"Bearer {token}",
                "traceparent": f"00-{uuid.uuid4().hex}-{uuid.uuid4().hex[:16]}-01",
                "tracestate": f"wbd=session:{device_id}",
                "x-wbd-ace": base64.b64encode(ace.encode()).decode(),
                "x-wbd-time-zone": require_string(self.config.get("time_zone"), "time zone"),
            }
        )
        return api_headers

    @staticmethod
    def _session_device_id(value: str | None) -> str | None:
        if not value:
            return None
        try:
            payload = json.loads(value)
        except json.JSONDecodeError:
            return value.strip() or None
        if not isinstance(payload, dict):
            return None
        device_id = payload.get("uuid") or payload.get("deviceId") or payload.get("id")
        return device_id if isinstance(device_id, str) and device_id else None

    def _paired_coordinator(self) -> PairedSessionCoordinator[tuple[str, str, int]]:
        coordinator = getattr(self, "_paired_auth_coordinator", None)
        if coordinator is not None:
            return coordinator

        def inspect_saved(state: JsonObject) -> SavedSession[tuple[str, str, int]]:
            try:
                token, device_id, expires_at = self._session_identity(state)
            except ValueError:
                # An expiry that disagrees with its token cannot be trusted: reject it like a revoked session.
                return SavedSession(SavedSessionStatus.REJECTED)
            if expires_at > time.time() + TOKEN_EXPIRY_MARGIN:
                return SavedSession(
                    SavedSessionStatus.USABLE,
                    identity=token,
                    session=(token, device_id, expires_at),
                )
            return SavedSession(SavedSessionStatus.EXPIRED, identity=token)

        def install(session: tuple[str, str, int]) -> bool:
            token, device_id, expires_at = session
            return self._install_authentication(token, device_id, expires_at=expires_at, paired=True)

        def try_fallback(reason: FallbackReason) -> FallbackOutcome | None:
            if reason is FallbackReason.NO_SAVED_SESSION:
                return None
            if not self._authenticate_cookies():
                return None
            return FallbackOutcome(
                "cookies",
                AuthenticationFailure.AUTHENTICATION_REJECTED,
                emit_authenticated=reason is FallbackReason.NEW_PAIRING_REJECTED,
            )

        def try_no_user_fallback() -> FallbackOutcome | None:
            return try_fallback(FallbackReason.NO_USER)

        def pair(_prior: JsonObject | None) -> PairedResult[tuple[str, str, int]]:
            # HBO Max has no refresh endpoint for paired bearers, so an expired one needs a fresh pairing.
            paired = self._paired_state(self._pair_interactively())
            return PairedResult(session=self._session_identity(paired), state=paired)

        coordinator = PairedSessionCoordinator(
            self._sessions,
            self._auth_lifecycle,
            PairedSessionAdapter(
                inspect_saved=inspect_saved,
                install=install,
                verify_paired=install,
                pair=pair,
                is_memory_fresh=lambda: (
                    bool(self._paired_token) and self._paired_expires_at > time.time() + TOKEN_EXPIRY_MARGIN
                ),
                current_identity=lambda: self._paired_token,
                read_state=lambda: self._sessions.read(from_disk=True),
                try_fallback=try_fallback,
                try_no_user_fallback=try_no_user_fallback,
                rejected_pairing_error="HBO Max rejected the newly paired authentication session",
            ),
            input_bridge=lambda: getattr(self, "_input_bridge", None),
        )
        self._paired_auth_coordinator = coordinator
        return coordinator

    def _ensure_fresh_paired_session(
        self,
        *,
        force: bool = False,
        rejected_token: str | None = None,
    ) -> bool:
        was_paired = self._paired
        coordinator = self._paired_coordinator()
        if force and rejected_token is not None:
            # A failed save can leave a rejected token in the file; it must not come back as a peer's repair.
            self._rejected_paired_tokens.add(rejected_token)
        for token in getattr(self, "_rejected_paired_tokens", ()):
            coordinator.record_rejected_identity(token)
        outcome = coordinator.ensure_session(force=force, rejected_identity=rejected_token)
        if not outcome.changed:
            return False
        if outcome.method == "cookies" and outcome.fallback_reason in {
            FallbackReason.FORCED_RECOVERY,
            FallbackReason.NO_USER,
            FallbackReason.NEW_PAIRING_REJECTED,
        }:
            return False
        return was_paired

    def _pair_interactively(self) -> JsonObject:
        def start() -> PairingPrompt[JsonObject]:
            config = require_object(self.config.get("pairing"), "pairing configuration")
            raw_headers = require_object(config.get("headers"), "pairing header configuration")
            if not all(isinstance(key, str) and isinstance(value, str) for key, value in raw_headers.items()):
                raise ValueError("HBO Max returned invalid pairing header configuration")
            headers = {
                key: value.format(device_id=self.device_id) for key, value in cast(dict[str, str], raw_headers).items()
            }
            pairing = DevicePairing(
                self.session,
                base_url=require_string(config.get("base_url"), "pairing API URL"),
                realm=require_string(config.get("realm"), "pairing realm"),
                headers=headers,
            )
            pairing.start()
            return PairingPrompt(
                message=f"Open {pairing.approval_url}, sign in, and enter HBO Max code {pairing.code}",
                check=pairing.poll,
                timeout=pairing.expires_in,
                interval=pairing.interval,
                url=pairing.approval_url,
                code=pairing.code,
            )

        return run_device_pairing(
            input_bridge=getattr(self, "_input_bridge", None),
            wait_for_approval=self.wait_for_approval,
            start=start,
        )

    def _paired_state(self, payload: JsonObject) -> JsonObject:
        data = require_object(payload.get("data"), "paired session data")
        attributes = require_object(data.get("attributes"), "paired session attributes")
        token = require_string(attributes.get("token"), "paired session token")
        return {"device_id": self.device_id, "expires_at": self._token_expiry(token), "token": token}

    @staticmethod
    def _token_expiry(token: str) -> int:
        claims = _PAYLOAD.jwt_claims(
            token,
            "paired session token",
            message="HBO Max returned an invalid paired session token",
        )
        try:
            return _PAYLOAD.positive_int(claims.get("exp"), "paired session token", allow_whole_float=True)
        except ValueError:
            raise ValueError("HBO Max returned an invalid paired session token") from None

    @classmethod
    def _session_identity(cls, state: JsonObject) -> tuple[str, str, int]:
        token = require_string(state.get("token"), "saved paired session token")
        device_id = require_string(state.get("device_id"), "saved paired device ID")
        expires_at = require_integer(state.get("expires_at"), "saved paired session expiry")
        if expires_at != cls._token_expiry(token):
            raise ValueError("HBO Max saved paired session expiry does not match its token")
        return token, device_id, expires_at

    def _authenticated_request(
        self,
        method: str,
        url: str,
        *,
        json_factory: Callable[[], object] | None = None,
        **kwargs: object,
    ) -> Response:
        auth_lock = self._get_auth_lock()
        with auth_lock:
            paired = getattr(self, "_paired", False)
            if paired:
                repaired = self._ensure_fresh_paired_session()
                authentication_method = "pairing" if self._paired else "cookies"
                if self._auth_lifecycle.pending_recovery_method is not None:
                    self._auth_lifecycle.mark_recovery_pending(authentication_method)
                if repaired:
                    self._auth_lifecycle.authenticated(authentication_method)
                paired = self._paired
        extra_headers = kwargs.pop("headers", {})
        if not isinstance(extra_headers, dict):
            raise TypeError("HBO Max request headers must be a dictionary")
        sent_token: str | None = None
        sent_paired = paired

        def send() -> Response:
            nonlocal sent_token, sent_paired
            call_kwargs = dict(kwargs)
            with auth_lock:
                sent_paired = getattr(self, "_paired", False)
                sent_token = getattr(self, "_paired_token", None) if sent_paired else None
                headers = {**self._api_headers, **extra_headers}
                if json_factory is not None:
                    call_kwargs["json"] = json_factory()
            return provider_request(
                self.session, method, url, service="HBO Max", operation="request", headers=headers, **call_kwargs
            )

        def recover(_response: Response) -> str:
            with auth_lock:
                current_token = getattr(self, "_paired_token", None)
                if getattr(self, "_paired", False) and (sent_token is None or current_token == sent_token):
                    self._ensure_fresh_paired_session(force=True, rejected_token=sent_token)
                return "pairing" if getattr(self, "_paired", False) else "cookies"

        return execute_with_auth_retry(
            self._auth_lifecycle,
            send,
            is_rejected=lambda response: sent_paired and self._authentication_rejected(response),
            is_success=lambda response: 200 <= response.status_code < 300,
            recover=recover,  # type: ignore[arg-type]
        )

    def search(self) -> Generator[SearchResult, None, None]:
        # DownStream's "Find it on HBO Max" button: the app's own search-results collection.
        # The /search route's warm-start page names the results rail ("search-page-rail-results");
        # filling it with pf[query] returns one page of 25 results — the endpoint silently
        # ignores every page/offset parameter (verified live 2026-11-10), so a single page it is.
        collection_id = self._search_collection_id()
        response = self._authenticated_request(
            "GET",
            self.endpoint("search", collection_id=collection_id),
            params={"pf[query]": self.title},
        )
        raise_for_status(response, "search request")
        payload = require_object(response.json(), "search response")
        included = self._search_included(payload)
        data = require_object(payload.get("data"), "search collection")
        # A no-hit query returns the collection without any relationships at all.
        relationships = require_object(data.get("relationships") or {}, "search collection relationships")
        items = require_object(relationships.get("items") or {}, "search collection items")
        seen: set[str] = set()
        for raw_ref in require_list(items.get("data", []), "search collection item refs"):
            ref = require_object(raw_ref, "search item ref")
            collection_item = included.get(("collectionItem", ref.get("id")))
            if collection_item is None:
                continue
            result = self._search_result(collection_item, included)
            if result is None or result.url is None or result.url in seen:
                continue
            seen.add(result.url)
            yield result

    def _search_collection_id(self) -> str:
        response = self._authenticated_request("GET", self.endpoint("search_page"))
        raise_for_status(response, "search page request")
        payload = require_object(response.json(), "search page response")
        for raw_item in require_list(payload.get("included", []), "search page included"):
            item = require_object(raw_item, "search page entry")
            if item.get("type") != "collection":
                continue
            attributes = require_object(item.get("attributes", {}), "collection attributes")
            if attributes.get("alias") == "search-page-rail-results":
                return require_string(item.get("id"), "search results collection ID")
        raise ValueError("HBO Max search page did not include a results collection")

    @staticmethod
    def _search_included(payload: JsonObject) -> dict[tuple[object, object], JsonObject]:
        included: dict[tuple[object, object], JsonObject] = {}
        for raw_entry in require_list(payload.get("included", []), "search included"):
            entry = require_object(raw_entry, "search included entry")
            included[(entry.get("type"), entry.get("id"))] = entry
        return included

    def _search_result(
        self, collection_item: JsonObject, included: dict[tuple[object, object], JsonObject]
    ) -> SearchResult | None:
        relationships = require_object(collection_item.get("relationships"), "search item relationships")
        target = None
        for kind in ("show", "video"):
            reference = relationships.get(kind)
            if isinstance(reference, dict):
                ref_data = require_object(reference, "search target").get("data")
                if isinstance(ref_data, dict):
                    target = included.get((ref_data.get("type"), ref_data.get("id")))
                break
        if target is None:
            return None
        attributes = require_object(target.get("attributes", {}), "search result attributes")
        target_relationships = require_object(target.get("relationships", {}), "search result relationships")

        route_url = None
        routes = target_relationships.get("routes")
        if isinstance(routes, dict):
            for raw_route in require_list(routes.get("data", []), "search result routes"):
                route = included.get(("route", require_object(raw_route, "route ref").get("id")))
                if route is None:
                    continue
                candidate = require_object(route.get("attributes", {}), "route attributes").get("url")
                if isinstance(candidate, str) and candidate:
                    route_url = candidate
                    break
        if route_url is None:
            # Episodes and other route-less items can't be listed or downloaded by this service.
            return None
        url = f"https://www.hbomax.com{route_url}" if route_url.startswith("/") else route_url
        try:
            content_type, content_id = self.parse_title(url)
        except ValueError:
            return None
        if content_type not in self.CONTENT_TYPES or content_id != target.get("id"):
            return None

        name = attributes.get("name")
        if not isinstance(name, str) or not name:
            return None
        description = attributes.get("longDescription") or attributes.get("description")
        seasons = target_relationships.get("seasons")
        season_count = len(seasons.get("data", [])) if isinstance(seasons, dict) else 0
        label = None
        if season_count:
            label = f"{season_count} season" if season_count == 1 else f"{season_count} seasons"
        else:
            premiere = attributes.get("premiereDate")
            if isinstance(premiere, str) and re.match(r"\d{4}-", premiere):
                label = premiere[:4]
        return make_search_result(
            SearchResult,
            id_=url,
            title=name,
            description=description if isinstance(description, str) else None,
            label=label,
            url=url,
            image=self._image_url(target, included, POSTER_IMAGE_KINDS),
        )

    @staticmethod
    def _image_url(
        item: JsonObject | None,
        included: dict[tuple[object, object], JsonObject],
        preferred_kinds: tuple[str, ...],
    ) -> str | None:
        if item is None:
            return None
        relationships = item.get("relationships")
        if not isinstance(relationships, dict):
            return None
        images = relationships.get("images")
        if not isinstance(images, dict):
            return None
        refs = images.get("data")
        if not isinstance(refs, list):
            return None
        by_kind: dict[str, str] = {}
        fallback: str | None = None
        for raw_ref in refs:
            if not isinstance(raw_ref, dict):
                continue
            ref_id = raw_ref.get("id")
            if not isinstance(ref_id, str):
                continue
            image = included.get(("image", ref_id))
            if image is None:
                continue
            attributes = image.get("attributes")
            if not isinstance(attributes, dict):
                continue
            src = optional_https_url(attributes.get("src"))
            if src is None:
                continue
            kind = attributes.get("kind")
            if isinstance(kind, str) and kind not in by_kind:
                by_kind[kind] = src
            if fallback is None and not (isinstance(kind, str) and "logo" in kind):
                fallback = src
        for kind in preferred_kinds:
            if kind in by_kind:
                return by_kind[kind]
        return fallback

    def get_titles(self) -> Titles_T:
        if self.content_type == "query":
            raise ValueError(
                f"HBO Max titles must be a show or movie URL or type/ID, not a search query: {self.content_id!r}"
            )
        response = self._authenticated_request(
            "GET",
            self.endpoint("content", content_type=self.content_type, content_id=self.content_id),
        )
        raise_for_status(response, "title request")
        payload = require_object(response.json(), "content response")
        included = [require_object(item, "included item") for item in require_list(payload.get("included"), "included")]
        title_name = self._title_name(included)

        if self.content_type == "show":
            season_replies = self._other_seasons(included)
            included_map = {(item.get("type"), item.get("id")): item for item in included}
            series_cover_url = self._image_url(
                included_map.get(("show", self.content_id)),
                included_map,
                POSTER_IMAGE_KINDS,
            )
            # Image IDs such as i:0 restart in every reply, so each video
            # resolves its images against the reply it came from.
            videos_by_id: dict[str, tuple[JsonObject, dict[tuple[object, object], JsonObject]]] = {}
            for reply in [included, *season_replies]:
                reply_map = {(item.get("type"), item.get("id")): item for item in reply}
                for item in reply:
                    if self._belongs_to_content(item):
                        videos_by_id[require_string(item.get("id"), "video ID")] = (item, reply_map)
            # A season-filtered collection fetch is the episodes rail, so
            # every video it returns is an episode by provenance — extras
            # carry no seasonNumber and never appear there. An
            # unclassifiable but playable item from a season fetch is a
            # broken episode: abort rather than silently shorten the
            # season. The default include mixes episodes with show-level
            # extras, which share the same shape, so unclassifiable items
            # there are skipped instead of aborting a complete series
            # (Kody review on #217).
            episode_ids = {item.get("id") for reply in season_replies for item in reply}
            episodes: list[Episode] = []
            for item, reply_map in videos_by_id.values():
                video_type = self._video_type(item)
                if video_type == "EPISODE":
                    episodes.append(
                        self._episode(
                            item,
                            title_name,
                            cover_url=self._image_url(item, reply_map, STILL_IMAGE_KINDS),
                            series_cover_url=series_cover_url,
                        )
                    )
                elif not video_type and item.get("id") in episode_ids and self._edit_id(item):
                    require_object(item.get("attributes"), "video attributes")
                    raise ValueError(f"HBO Max returned season episode {item.get('id')} with no video type")
            if not episodes:
                raise ValueError(f"HBO Max returned no episodes for {self.content_id}")
            return Series(episodes)

        included_map = {(item.get("type"), item.get("id")): item for item in included}
        videos = [item for item in included if self._belongs_to_content(item)]
        playable = next(
            (
                item
                for item in videos
                # A trailer or bonus extra can carry its own playable edit;
                # only the feature itself may be selected as the movie. The
                # type check runs first so a trailer's empty edit relation
                # is never inspected; both helpers tolerate stub items (no
                # attributes, a null edit) by returning None instead of
                # raising, so a broken stub cannot abort the listing while
                # a playable feature follows.
                if self._video_type(item) not in ("TRAILER", "EXTRA") and self._edit_id(item)
            ),
            None,
        )
        if not playable:
            raise ValueError(f"HBO Max returned no playable movie for {self.content_id}")
        attributes = require_object(playable.get("attributes"), "movie attributes")
        movie_cover_url = self._image_url(
            included_map.get(("show", self.content_id)),
            included_map,
            POSTER_IMAGE_KINDS,
        ) or self._image_url(playable, included_map, POSTER_IMAGE_KINDS)
        return Movies(
            [
                Movie(
                    id_=self.content_id,
                    service=self.__class__,
                    name=title_name,
                    year=self._year(attributes),
                    language=Language.get("en"),
                    data=with_artwork({"edit_id": self._edit_id(playable)}, cover_url=movie_cover_url),
                )
            ]
        )

    def _title_name(self, included: list[JsonObject]) -> str:
        content_name = self.content_type.replace("standalone", "movie")
        item_name = None
        for item in included:
            attributes = require_object(item.get("attributes", {}), "included attributes")
            alias = attributes.get("alias")
            if isinstance(alias, str) and f"{content_name}-blueprint-page" in alias:
                return require_string(attributes.get("title"), "title")
            # HBO Max types a movie's item "show", the same as a series item.
            name = attributes.get("name")
            if (item.get("type"), item.get("id")) == ("show", self.content_id) and isinstance(name, str) and name:
                item_name = name
        if item_name:
            return item_name
        raise ValueError(f"HBO Max returned no title for {self.content_id}")

    def _other_seasons(self, included: list[JsonObject]) -> list[list[JsonObject]]:
        for item in included:
            if item.get("type") != "collection":
                continue
            attributes = require_object(item.get("attributes", {}), "collection attributes")
            component = require_object(attributes.get("component", {}), "collection component")
            filters = [
                require_object(value, "collection filter")
                for value in require_list(component.get("filters", []), "collection filters")
            ]
            season_filter = next((value for value in filters if value.get("id") == "seasonNumber"), None)
            if not season_filter:
                continue

            selected = set(require_list(season_filter.get("initiallySelectedOptionIds", []), "selected seasons"))
            collection_id = require_string(item.get("id"), "episode collection ID")
            opening_pages: list[list[JsonObject]] = []
            seasons: list[list[JsonObject]] = []
            # The opening season's first page is already in `included`; its
            # collection item carries the paging counters. Without them (no
            # meta) there is nothing more to fetch.
            opening_meta = item.get("meta")
            for value in require_list(season_filter.get("options"), "season options"):
                option = require_object(value, "season option")
                opening = option.get("id") in selected
                if opening and opening_meta is None:
                    continue
                parameter = require_string(option.get("parameter"), "season parameter")
                if not re.fullmatch(r"pf\[seasonNumber\]=\d+", parameter):
                    raise ValueError("HBO Max returned invalid season parameter")
                url = self.endpoint(
                    "collection",
                    collection_id=collection_id,
                    content_id=self.content_id,
                    parameter=parameter,
                )
                target = opening_pages if opening else seasons
                if opening:
                    meta = require_object(opening_meta, "season meta")
                else:
                    response = self._authenticated_request("GET", url)
                    raise_for_status(response, "season request")
                    payload = require_object(response.json(), "season response")
                    target.append(
                        [
                            require_object(entry, "season item")
                            for entry in require_list(payload.get("included"), "season included")
                        ]
                    )
                    # Pages past the end return 200 with no meta, so the page
                    # count read from page 1 is the only reliable stop.
                    meta = require_object(require_object(payload.get("data"), "season data").get("meta"), "season meta")
                total_pages = require_integer(meta.get("itemsTotalPages"), "season page count")
                if total_pages < 1:
                    raise ValueError("HBO Max returned invalid season page count")
                for page in range(2, total_pages + 1):
                    response = self._authenticated_request("GET", f"{url}&page[items.number]={page}")
                    raise_for_status(response, "season request")
                    page_payload = require_object(response.json(), "season page response")
                    target.append(
                        [
                            require_object(entry, "season item")
                            for entry in require_list(page_payload.get("included"), "season page included")
                        ]
                    )
            return [*opening_pages, *seasons]
        return []

    def _belongs_to_content(self, item: JsonObject) -> bool:
        if item.get("type") != "video":
            return False
        relationships = require_object(item.get("relationships") or {}, "video relationships")
        show = require_object(relationships.get("show") or {}, "show relationship")
        data = require_object(show.get("data") or {}, "show relationship data")
        return data.get("id") == self.content_id

    @staticmethod
    def _video_type(item: JsonObject) -> str | None:
        attributes = item.get("attributes")
        if not isinstance(attributes, dict):
            # An unplayable stub may carry no attributes at all; treat it
            # as untyped rather than aborting the listing.
            return None
        value = attributes.get("videoType")
        return value if isinstance(value, str) else None

    @staticmethod
    def _edit_id(item: JsonObject) -> str | None:
        relationships = require_object(item.get("relationships") or {}, "video relationships")
        edit = relationships.get("edit")
        if not isinstance(edit, dict):
            # JSON:API can send the whole empty to-one relation as
            # "edit": null; a trailer or bonus item like that has no
            # playable edit.
            return None
        data = edit.get("data")
        if not isinstance(data, dict):
            # The equally common empty shape is "edit": {"data": null}.
            return None
        value = data.get("id")
        return value if isinstance(value, str) and value else None

    def _episode(
        self,
        item: JsonObject,
        title_name: str,
        *,
        cover_url: str | None = None,
        series_cover_url: str | None = None,
    ) -> Episode:
        attributes = require_object(item.get("attributes"), "episode attributes")
        episode_id = require_string(item.get("id"), "episode ID")
        return Episode(
            id_=episode_id,
            service=self.__class__,
            title=title_name,
            season=require_integer(attributes.get("seasonNumber"), "season number"),
            number=require_integer(attributes.get("episodeNumber"), "episode number"),
            name=attributes.get("name") if isinstance(attributes.get("name"), str) else None,
            language=Language.get("en"),
            data=with_artwork(
                {"edit_id": require_string(self._edit_id(item), "edit ID")},
                cover_url=cover_url,
                series_cover_url=series_cover_url,
            ),
        )

    @staticmethod
    def _air_date(attributes: JsonObject) -> date | None:
        value = attributes.get("airDate") or attributes.get("firstAvailableDate")
        if not isinstance(value, str):
            return None
        try:
            return date.fromisoformat(value[:10])
        except ValueError:
            return None

    @classmethod
    def _year(cls, attributes: JsonObject) -> int | None:
        air_date = cls._air_date(attributes)
        return air_date.year if air_date else None

    def get_tracks(self, title: Title_T) -> Tracks:
        title_data = require_object(title.data, "title data")
        edit_id = require_string(title_data.get("edit_id"), "edit ID")
        response = self._authenticated_request(
            "POST",
            self.endpoint("playback"),
            json_factory=lambda: self._playback_body(edit_id),
        )
        raise_for_status(response, "playback request")
        playback = require_object(response.json(), "playback response")
        main_videos = [
            video
            for item in require_list(playback.get("videos"), "playback videos")
            if (video := require_object(item, "playback video")).get("type") == "main"
        ]
        if not main_videos:
            raise ValueError("HBO Max returned no main playback video")
        main_video = main_videos[0]

        audio = require_object(main_video.get("defaultAudioSelection"), "default audio selection")
        title.language = Language.get(require_string(audio.get("language"), "default audio language"))
        annotations = require_list(main_video.get("annotations", []), "playback annotations")
        title_data["annotations"] = annotations

        schemes = require_object(require_object(playback.get("drm"), "DRM response").get("schemes"), "DRM schemes")
        scheme = require_object(schemes.get(self.drm_system), f"{self.drm_system} DRM scheme")
        license_url = self._license_url(scheme.get("licenseUrl"))
        license_urls: dict[str, str] = {self.drm_system: license_url}
        if self.drm_system == "playready":
            license_urls[f"playready:{self.playready_security_level}"] = license_url
        title_data["hmax_license_urls"] = license_urls
        # The primary manifest, because HBO Max's fallback manifest caps streams at 720p AVC.
        manifest = require_object(playback.get("manifest"), "playback manifest")
        manifest_url = self.https_url(manifest.get("url"), "manifest")
        # Playback is scoped to the requested edit. A trailer or an unrelated edit cannot qualify.
        record_episode_access(
            title,
            playback,
            main_video,
            granted=len(main_videos) == 1 and ("editId" not in main_video or main_video["editId"] == edit_id),
        )

        tracks = load_manifest_tracks(
            DASH, manifest_url, session=self.session, service="HBO Max", language=title.language
        )
        for track in tracks:
            track.data["hmax_license_url"] = license_url
            track.data["hmax_license_urls"] = license_urls
            track.data["hmax_edit_id"] = edit_id
        return tracks

    def _playback_license_url(
        self, edit_id: str, drm_system: str, *, playready_security_level: str | None = None
    ) -> str:
        # Live verification showed HBO Max returns only one DRM scheme per playback
        # response even when both are listed, so --all-drm fetches the second system separately.
        response = self._authenticated_request(
            "POST",
            self.endpoint("playback"),
            json_factory=lambda: self._playback_body(
                edit_id, drm_system=drm_system, playready_security_level=playready_security_level
            ),
        )
        raise_for_status(response, "playback request")
        playback = require_object(response.json(), "playback response")
        schemes = require_object(require_object(playback.get("drm"), "DRM response").get("schemes"), "DRM schemes")
        scheme = require_object(schemes.get(drm_system), f"{drm_system} DRM scheme")
        return self._license_url(scheme.get("licenseUrl"))

    def _playback_body(
        self, edit_id: str, *, drm_system: str | None = None, playready_security_level: str | None = None
    ) -> JsonObject:
        device = require_object(
            require_object(self.config.get("device"), "device configuration").get("playback"), "playback device"
        )
        width = require_integer(device.get("width"), "device width")
        height = require_integer(device.get("height"), "device height")
        target_drm = drm_system or self.drm_system
        drm_module: JsonObject = {"drmKeySystem": target_drm}
        if target_drm == "playready":
            drm_module["maxSecurityLevel"] = playready_security_level or self.playready_security_level

        return {
            "appBundle": require_string(device.get("app_bundle"), "application bundle"),
            "consumptionType": "streaming",
            "deviceInfo": {
                "deviceId": self.device_id,
                "browser": {
                    "name": require_string(device.get("browser"), "browser name"),
                    "version": require_string(device.get("browser_version"), "browser version"),
                },
                "make": require_string(device.get("make"), "device make"),
                "model": require_string(device.get("model"), "device model"),
                "os": {
                    "name": require_string(device.get("os_name"), "OS name"),
                    "version": require_string(device.get("os_version"), "OS version"),
                },
                "platform": require_string(device.get("platform"), "device platform"),
                "deviceType": require_string(device.get("device_type"), "device type"),
                "player": {
                    "sdk": {
                        "name": require_string(device.get("player_sdk"), "player SDK"),
                        "version": require_string(device.get("player_version"), "player version"),
                    },
                    "mediaEngine": {
                        "name": require_string(device.get("media_engine"), "media engine"),
                        "version": require_string(device.get("media_engine_version"), "media engine version"),
                    },
                    "playerView": {"height": height, "width": width},
                },
            },
            "editId": edit_id,
            "capabilities": self._capabilities(width, height, drm_module),
            "gdpr": False,
            "firstPlay": False,
            "playbackContext": "watch",
            "playbackSessionId": str(uuid.uuid4()),
            "applicationSessionId": str(uuid.uuid4()),
            "userPreferences": {"videoQuality": "best"},
            "features": ["mlp"],
        }

    @staticmethod
    def _capabilities(width: int, height: int, drm_module: JsonObject) -> JsonObject:
        return {
            "manifests": {"formats": {"dash": {}}},
            "codecs": {
                "video": {
                    "hdrFormats": ["dolbyvision8", "hdr10plus", "hdr10", "hlg"],
                    "decoders": [
                        {
                            "codec": "h265",
                            "maxLevel": "6.2",
                            "profiles": ["main", "main10"],
                            "levelConstraints": {
                                "width": {"min": 1920, "max": 3840},
                                "height": {"min": 1080, "max": 2160},
                                "framerate": {"min": 15, "max": 60},
                            },
                        },
                        {
                            "codec": "h264",
                            "maxLevel": "4.2",
                            "profiles": ["high", "main", "baseline"],
                            "levelConstraints": {
                                "width": {"min": 640, "max": 3840},
                                "height": {"min": 480, "max": 2160},
                                "framerate": {"min": 15, "max": 60},
                            },
                        },
                    ],
                },
                "audio": {"decoders": [{"codec": "aac", "profiles": ["lc", "he", "hev2", "xhe"]}]},
            },
            "contentProtection": {"contentDecryptionModules": [drm_module]},
            "devicePlatform": {
                "network": {
                    "lastKnownStatus": {"networkTransportType": "unknown"},
                    "capabilities": {"protocols": {"http": {"byteRangeRequests": True}}},
                },
                "videoSink": {
                    "lastKnownStatus": {"width": width, "height": height},
                    "capabilities": {
                        "colorGamuts": ["standard", "wide"],
                        "hdrFormats": ["dolbyvision8", "hdr10plus", "hdr10", "hlg"],
                    },
                },
            },
        }

    def get_widevine_license(self, *, challenge: bytes, title: Title_T, track: AnyTrack) -> bytes:
        return self._license(challenge, track, "application/octet-stream", title=title, drm_system="widevine")

    def get_playready_license(self, *, challenge: bytes, title: Title_T, track: AnyTrack) -> bytes:
        return self._license(challenge, track, "text/xml; charset=utf-8", title=title, drm_system="playready")

    def _playready_security_level_for(self, track: AnyTrack) -> str:
        cdm_owner = getattr(self, "_cdm_owner", None)
        cdm_for = getattr(cdm_owner, "cdm_for", None)
        selected_cdm: object | None = None
        if callable(cdm_for):
            track_height = getattr(track, "height", None)
            quality = track_height if isinstance(track_height, int) and not isinstance(track_height, bool) else None
            selected_cdm = cdm_for("playready", quality)
        if selected_cdm is None:
            current_cdm = getattr(cdm_owner, "cdm", None)
            if is_playready_cdm(current_cdm):
                selected_cdm = current_cdm
        if selected_cdm is not None:
            return playready_max_security_level(selected_cdm)
        return self.playready_security_level

    def _resolve_license_url(
        self, title: Title_T | None, track: AnyTrack, track_data: JsonObject, drm_system: str | None
    ) -> str:
        raw_urls = track_data.get("hmax_license_urls")
        if drm_system is not None and isinstance(raw_urls, dict):
            playready_level = self._playready_security_level_for(track) if drm_system == "playready" else None
            cache_key = f"playready:{playready_level}" if playready_level is not None else drm_system
            lookup_keys = (
                (cache_key, drm_system)
                if cache_key != drm_system
                and self.drm_system == "playready"
                and playready_level == self.playready_security_level
                else (cache_key,)
            )
            lock = self.__dict__.setdefault("_license_url_lock", threading.Lock())
            with lock:
                for key in lookup_keys:
                    cached = raw_urls.get(key)
                    if cached is not None:
                        return self._license_url(cached)
                title_data = getattr(title, "data", None)
                if isinstance(title_data, dict):
                    title_urls = title_data.get("hmax_license_urls")
                    if isinstance(title_urls, dict):
                        for key in lookup_keys:
                            if title_urls.get(key) is not None:
                                url = self._license_url(title_urls[key])
                                raw_urls[cache_key] = url
                                return url
                edit_id = track_data.get("hmax_edit_id")
                if edit_id is None and isinstance(title_data, dict):
                    edit_id = title_data.get("edit_id")
                url = self._playback_license_url(
                    require_string(edit_id, "edit ID"),
                    drm_system,
                    playready_security_level=playready_level,
                )
                raw_urls[cache_key] = url
                if isinstance(title_data, dict):
                    title_urls = title_data.setdefault("hmax_license_urls", {})
                    if isinstance(title_urls, dict):
                        title_urls[cache_key] = url
                return url
        return self._license_url(track_data.get("hmax_license_url"))

    def _license(
        self,
        challenge: bytes,
        track: AnyTrack,
        content_type: str,
        *,
        title: Title_T | None = None,
        drm_system: str | None = None,
    ) -> bytes:
        track_data = require_object(track.data, "track data")
        license_url = self._resolve_license_url(title, track, track_data, drm_system)
        response = self._authenticated_request(
            "POST",
            license_url,
            data=challenge,
            headers={"Content-Type": content_type},
            allow_redirects=False,
        )
        if 300 <= response.status_code < 400:
            raise ValueError(f"HBO Max refused the licence request redirect (HTTP {response.status_code})")
        raise_for_status(response, "licence request")
        return response.content

    def get_chapters(self, title: Title_T) -> Chapters:
        title_data = require_object(title.data, "title data")
        annotations = require_list(title_data.get("annotations", []), "playback annotations")
        # Keyed by the core's rounded timestamp: it rejects two chapters in the same millisecond.
        markers: dict[str, str | None] = {}
        for value in annotations:
            annotation = require_object(value, "playback annotation")
            start = annotation.get("start")
            end = annotation.get("end")
            if (
                isinstance(start, bool)
                or isinstance(end, bool)
                or not isinstance(start, (int, float))
                or not isinstance(end, (int, float))
            ):
                continue
            try:
                start_s = float(start)
                end_s = float(end)
            except OverflowError:
                continue
            if not (math.isfinite(start_s) and math.isfinite(end_s) and 0 <= start_s < end_s):
                continue
            try:
                start_ts = Chapter(start_s).timestamp
                end_ts = Chapter(end_s).timestamp
            except (OverflowError, ValueError):
                continue
            if annotation.get("secondaryType") == "intro":
                markers[start_ts] = "Intro"
            elif annotation.get("type") == "end-credits":
                markers[start_ts] = "Credits"
            else:
                continue
            markers.setdefault(end_ts, None)
        return Chapters(Chapter(timestamp, name) for timestamp, name in sorted(markers.items()))
