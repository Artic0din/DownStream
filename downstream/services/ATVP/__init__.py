"""Apple TV+ service for show, movie, and episode IDs or URLs."""

from __future__ import annotations

import base64
import json
import math
import re
import threading
from collections.abc import Callable, Generator
from datetime import datetime
from http.cookiejar import CookieJar
from typing import NoReturn, TypedDict, cast
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

import click
import m3u8
import requests
from langcodes import Language

from downstream.downloader.core.constants import AnyTrack
from downstream.downloader.core.authentication import AuthenticationObservation, AuthenticationState
from downstream.downloader.core.credential import Credential
from downstream.downloader.core.manifests import HLS
from downstream.downloader.core.search_result import SearchResult
from downstream.downloader.core.service import Service
from downstream.downloader.core.title_source import CacheIdentity
from downstream.downloader.core.titles import Episode, Movie, Movies, Series, Title_T, Titles_T
from downstream.downloader.core.tracks import Audio, Chapters, Subtitle, Tracks, Video

from downstream.services._common.availability import record_episode_access
from downstream.services._common.payloads import (
    JsonObject,
    PayloadValidator,
    optional_https_url,
    service_default,
    optional_int,
    parse_secure_url,
    make_search_result,
    with_artwork,
)
from downstream.services._common.provider_http import load_manifest_tracks, request as provider_request
from downstream.services._common import retry_log_filter  # noqa: F401


MELBOURNE = ZoneInfo("Australia/Melbourne")
_PAYLOAD = PayloadValidator("Apple TV+")
require_object = _PAYLOAD.object
require_list = _PAYLOAD.list
require_string = _PAYLOAD.string
# Apple's per-key licence status codes, as the iTunes store path reports them; others are named by number only.
LICENCE_STATUS_REASONS = {
    -1001: "the {system} PSSH is not valid",
    -1002: "the title is not owned in this quality",
    -1021: "L1 security is required, or the key used is revoked",
}


class PlaybackData(TypedDict):
    licence_url: str
    key_parameters: JsonObject
    # Apple TV+ subscriptions licence externally; iTunes purchases must send isExternal=false.
    is_external: bool


class ATVP(Service):
    """Fetch Apple TV+ metadata, HLS tracks, and PlayReady or Widevine licences."""

    AUTH_METHODS = ("cookies",)
    # Search needs the media-user-token to check each result's entitlement and list purchases.
    ANONYMOUS_SEARCH = False
    PAGE_SIZE = 10
    # Web search (pfm=web) only indexes Apple TV+ subscriptions; appletv searches the store-wide catalogue.
    SEARCH_PLATFORM = "appletv"
    # A search for this term lists the account's iTunes library instead of searching the index.
    PURCHASES_QUERY = "purchases"
    PURCHASE_PAGE_SIZE = 100
    MAX_PURCHASE_PAGES = 100
    LOOKUP_BATCH = 50
    APPLE_TV_CHANNEL = "tvs.sbd.4000"
    TITLE_RE = re.compile(r"umc\.cmc\.[a-z0-9-]+", re.IGNORECASE)
    SERVER_DATA_RE = re.compile(
        r'<script[^>]*id=["\']serialized-server-data["\'][^>]*>(.*?)</script>',
        re.DOTALL,
    )
    # A strict pattern, because urlsplit and requests disagree on the host of a URL containing a backslash.
    APPLE_HOST_RE = re.compile(r"(?:[a-z0-9-]+\.)*apple\.com")
    PLAYREADY_FORMATS = (
        "com.microsoft.playready",
        "urn:uuid:9a04f079-9840-4286-ab92-e65be0885f95",
    )
    WIDEVINE_FORMATS = ("urn:uuid:edef8ba9-79d6-4ace-a3c8-27dcd51d21ed",)

    @staticmethod
    @click.command(name="ATVP", short_help="https://tv.apple.com", help=__doc__)
    @click.argument("title", type=str)
    @click.option(
        "--catalog",
        type=click.Choice(["subscription", "itunes"], case_sensitive=False),
        default=None,
        help="Limit titles and playback to Apple TV+ subscriptions or purchased iTunes offers.",
    )
    @click.pass_context
    def cli(ctx: click.Context, title: str, catalog: str | None = None) -> ATVP:
        return ATVP(ctx, title, catalog)

    def __init__(self, ctx: click.Context, title: str, catalog: str | None = None) -> None:
        self.title = title
        self.catalog = catalog.lower() if catalog else None
        try:
            self.title_id = self.parse_title(title)
        except ValueError:
            parsed = urlsplit(title)
            if parsed.netloc or title.lower().startswith(("http://", "https://")):
                raise
            # Bare free text is kept for search(); get_titles fails closed on it.
            self.title_id = title
        self.api_base = ""
        self.api_params: dict[str, str] = {}
        self._developer_token = ""
        self._user_token = ""
        self._held_account_headers_local = threading.local()
        self._playback: dict[str, PlaybackData] = {}
        super().__init__(ctx)

    @property
    def _held_account_headers(self) -> dict[str, str] | None:
        local = self.__dict__.get("_held_account_headers_local")
        if local is None:
            local = self.__dict__.setdefault("_held_account_headers_local", threading.local())
        return cast(dict[str, str] | None, getattr(local, "headers", None))

    @_held_account_headers.setter
    def _held_account_headers(self, value: dict[str, str] | None) -> None:
        local = self.__dict__.get("_held_account_headers_local")
        if local is None:
            local = self.__dict__.setdefault("_held_account_headers_local", threading.local())
        local.headers = value

    @classmethod
    def parse_title(cls, title: str) -> str:
        if cls.TITLE_RE.fullmatch(title):
            return title

        parsed = urlsplit(title)
        match = cls.TITLE_RE.fullmatch(parsed.path.rstrip("/").rsplit("/", 1)[-1])
        if (
            parsed.scheme != "https"
            or parsed.hostname != "tv.apple.com"
            or not re.fullmatch(r"/(?:[a-z]{2}/)?(?:show|movie|episode)/[^/]+/[^/]+/?", parsed.path, re.IGNORECASE)
            or not match
        ):
            raise ValueError("Expected an Apple TV+ show, movie, or episode ID or URL")
        return match.group(0)

    @staticmethod
    def https_url(value: object, name: str) -> str:
        return _PAYLOAD.https_url(value, name)

    def _credentials(self, url: str) -> dict[str, str]:
        if parse_secure_url(url, domains=("apple.com",)) is None:
            raise ValueError("Apple TV+ credentials are only sent over HTTPS to apple.com hosts")
        return {"Authorization": f"Bearer {self._developer_token}", "media-user-token": self._user_token}

    def _endpoint(self, name: str, **values: str) -> str:
        endpoints = require_object(self.config.get("endpoints"), "endpoint configuration")
        template = require_string(endpoints.get(name), f"{name} endpoint")
        return self.https_url(template.format(**values), name)

    def _cookie(self, name: str) -> str:
        values = [
            cookie.value
            for cookie in self.session.cookies
            if cookie.name == name and self.APPLE_HOST_RE.fullmatch(cookie.domain.lower().lstrip("."))
        ]
        if not values:
            raise ValueError(f"Apple TV+ authentication cookies must include {name}")
        return values[0]

    def _apple_https(self, url: str) -> bool:
        return parse_secure_url(url, domains=("apple.com",)) is not None

    def _hold_account_header(self, headers: object, name: str, expected: str) -> str | None:
        """Remove one ATVP credential from a request that is not HTTPS to apple.com."""
        if not expected:
            return None
        value = headers.get(name) if hasattr(headers, "get") else None
        if value != expected:
            return None
        del headers[name]
        return value

    def _apply_account_token(self, request: object, *, redirect_hop: bool) -> None:
        """Keep ATVP credentials on HTTPS apple.com requests, including a redirect that returns there.

        `requests` drops `Authorization` when the host changes and leaves `media-user-token`.
        It also sends that header, and the account cookie, to an `http://` URL on an Apple
        host. Credentials that are not this account's are left alone. A redirect back to
        HTTPS apple.com gets the held values again; `requests` rebuilds the cookie itself.
        """
        headers = getattr(request, "headers", None)
        url = getattr(request, "url", "") or ""
        if headers is None:
            return
        if self._apple_https(url):
            held = self._held_account_headers if redirect_hop else None
            if held:
                for name, value in held.items():
                    if name not in headers:
                        headers[name] = value
                self._held_account_headers = None
            return

        held_now: dict[str, str] = {}
        authorization = self._hold_account_header(headers, "Authorization", f"Bearer {self._developer_token}")
        token = self._hold_account_header(headers, "media-user-token", self._user_token)
        if authorization is not None:
            held_now["Authorization"] = authorization
        if token is not None:
            held_now["media-user-token"] = token
        cookie = headers.get("Cookie") if hasattr(headers, "get") else None
        if isinstance(cookie, str) and "media-user-token=" in cookie:
            kept = [
                part.strip()
                for part in cookie.split(";")
                if part.strip() and not part.strip().startswith("media-user-token=")
            ]
            if kept:
                headers["Cookie"] = "; ".join(kept)
            else:
                del headers["Cookie"]
        if held_now:
            self._held_account_headers = held_now

    def _guard_account_token(self) -> None:
        send = getattr(self.session, "send", None)
        if not callable(send) or getattr(self.session, "_atvp_token_guard", False):
            return
        guarded_send: Callable[..., object] = send

        def guarded(request: object, **kwargs: object) -> object:
            # Redirect follow-ups send with allow_redirects false; so does the licence POST, which already carries
            # both credentials, so treating it as a hop restores nothing.
            redirect_hop = kwargs.get("allow_redirects", True) is False
            if not redirect_hop:
                self._held_account_headers = None
            self._apply_account_token(request, redirect_hop=redirect_hop)
            return guarded_send(request, **kwargs)

        self._held_account_headers = None
        self.session.send = guarded  # type: ignore[method-assign]
        self.session._atvp_token_guard = True  # type: ignore[attr-defined]

    def authenticate(self, cookies: CookieJar | None = None, credential: Credential | None = None) -> None:
        super().authenticate(cookies, credential)
        self.observe_authentication(
            AuthenticationObservation(AuthenticationState.READY, available_methods=self.AUTH_METHODS)
        )
        country = (service_default(self, "default_country") or self._cookie("itua")).lower()
        self._user_token = self._cookie("media-user-token")
        self.observe_authentication(AuthenticationObservation(AuthenticationState.SESSION_PRESENT, method="cookies"))
        self._guard_account_token()
        self._load_web_config(country, cookie_session=True)

    def _load_web_config(self, country: str, *, cookie_session: bool = False) -> None:
        """Fetch the public web configuration: API base, request parameters, developer token."""
        home_url = self._endpoint("home", country=country)
        response = self.session.get(home_url)
        # Anonymous search shares this loader, so only the cookie-authenticated call can mean a rejected session.
        if cookie_session and response.status_code == 401:
            self._reject_session()
        response.raise_for_status()

        match = self.SERVER_DATA_RE.search(response.text)
        if not match:
            raise ValueError("Apple TV+ page did not include web configuration")
        try:
            server_data = require_object(json.loads(match.group(1)), "web configuration")
        except json.JSONDecodeError as error:
            raise ValueError("Apple TV+ returned invalid web configuration JSON") from error

        entries = require_list(server_data.get("data"), "web configuration entries")
        if not entries:
            raise ValueError("Apple TV+ returned no web configuration entries")
        data = require_object(require_object(entries[0], "web configuration entry").get("data"), "web configuration")
        configure = require_object(data.get("configureParams"), "configure parameters")
        configuration = require_object(data.get("configuration"), "application configuration")
        application = require_object(configuration.get("applicationProps"), "application properties")
        parameter_maps = require_object(application.get("requiredParamsMap"), "required parameter maps")
        default_parameters = require_object(parameter_maps.get("Default"), "default parameters")
        if not all(isinstance(key, str) and isinstance(value, str) for key, value in default_parameters.items()):
            raise ValueError("Apple TV+ returned invalid default parameters")

        self.api_base = self.https_url(configure.get("baseUrl"), "API base")
        self.api_params = cast(dict[str, str], default_parameters)
        language = service_default(self, "default_language")
        if language:
            self.api_params["locale"] = language
        self._developer_token = require_string(configure.get("developerToken"), "developer token")
        self.session.headers.update(
            {
                "Origin": "https://tv.apple.com",
                "Referer": f"{home_url}/",
            }
        )

    def search(self) -> Generator[SearchResult, None, None]:
        if self.title.strip().lower() == self.PURCHASES_QUERY:
            yield from self._purchases()
            return
        url = self._endpoint("search", api=self.api_base)
        headers = {name: value for name, value in self._credentials(url).items() if value}
        response = self.session.get(
            url,
            headers=headers,
            params={
                **self.api_params,
                "pfm": self.SEARCH_PLATFORM,
                "searchTerm": self.title,
                "topResultsOnly": "true",
            },
        )
        if response.status_code == 401:
            self._reject_session()
        response.raise_for_status()
        canvas = require_object(
            require_object(require_object(response.json(), "search response").get("data"), "search data").get("canvas"),
            "search canvas",
        )

        seen: set[str] = set()
        for raw_shelf in require_list(canvas.get("shelves") or [], "search shelves"):
            shelf = require_object(raw_shelf, "search shelf")
            for raw_item in require_list(shelf.get("items") or [], "search shelf items"):
                item = require_object(raw_item, "search result")
                if item.get("type") not in ("Show", "Movie"):
                    continue
                title_id = require_string(item.get("id"), "search result ID")
                if not self.TITLE_RE.fullmatch(title_id) or title_id in seen:
                    continue
                result_url = item.get("url")
                if not isinstance(result_url, str):
                    continue
                try:
                    if self.parse_title(result_url) != title_id:
                        continue
                except ValueError:
                    continue
                seen.add(title_id)
                # The store-wide index returns rent/buy and channel titles too; keep
                # whatever the account can actually play (subscription, channel, or purchase).
                show = item.get("type") == "Show"
                for playable in self._entitled_playables(title_id, container=show):
                    purchase = self._is_itunes_purchase(playable)
                    channel = None if purchase else self._channel_name(playable)
                    year = self._year(item)
                    source = "Purchase" if purchase else channel
                    yield make_search_result(
                        SearchResult,
                        id_=title_id,
                        title=require_string(item.get("title"), "search result title"),
                        label=" · ".join(filter(None, (str(year) if year is not None else None, source))) or None,
                        url=result_url,
                        image=self._image_url(
                            item,
                            ("shelfItemImage", "posterArt", "contentImage", "contentImage16X9", "shelfImageBackground"),
                        ),
                        entitlement="Episodes available" if show and purchase else "Available",
                        channel=channel,
                        catalog="itunes" if purchase else None,
                    )

    @staticmethod
    def _image_url(container: object, preferred_keys: tuple[str, ...]) -> str | None:
        if not isinstance(container, dict):
            return None
        images = container.get("images")
        if not isinstance(images, dict):
            return None
        max_width = 800
        for key in preferred_keys:
            entry = images.get(key)
            if not isinstance(entry, dict):
                continue
            template = entry.get("url")
            if not isinstance(template, str) or not template:
                continue
            width = optional_int(entry.get("width"), minimum=1)
            height = optional_int(entry.get("height"), minimum=1)
            if width is not None and height is not None:
                if width > max_width:
                    target_w = max_width
                    target_h = max(1, round(height * max_width / width))
                else:
                    target_w, target_h = width, height
            else:
                target_w, target_h = max_width, 450
            resolved = template.replace("{w}", str(target_w)).replace("{h}", str(target_h)).replace("{f}", "jpg")
            if "{" in resolved or "}" in resolved:
                continue
            if (url := optional_https_url(resolved)) is not None:
                return url
        return None

    @staticmethod
    def _parse_playables(data: JsonObject, *, allow_missing: bool = False) -> list[JsonObject]:
        raw_playables = data.get("playables")
        if raw_playables is None and allow_missing:
            return []
        if isinstance(raw_playables, dict):
            return [require_object(value, "playable") for value in raw_playables.values()]
        return [require_object(value, "playable") for value in require_list(raw_playables, "playables")]

    def _playables(self, title_id: str, *, endpoint: str = "playables") -> list[JsonObject]:
        url = self._endpoint(endpoint, api=self.api_base, id=title_id)
        response = self.session.get(url, headers=self._credentials(url), params=self.api_params)
        if response.status_code == 401:
            self._reject_session()
        response.raise_for_status()
        data = require_object(require_object(response.json(), f"{endpoint} response").get("data"), f"{endpoint} data")
        return self._parse_playables(data, allow_missing=endpoint == "show")

    @staticmethod
    def _has_hls_assets(playable: JsonObject) -> bool:
        assets = playable.get("assets")
        return isinstance(assets, dict) and isinstance(assets.get("hlsUrl"), str) and bool(assets["hlsUrl"].strip())

    @classmethod
    def _is_streamable(cls, playable: JsonObject) -> bool:
        """Whether ATVP can stream this playable (iTunes purchase or Apple-hosted HLS).

        Apple TV also sets `isEntitledToPlay` on linked third-party apps (Binge,
        Paramount+, SBS, etc.) that only carry punchout URLs with no stream assets.
        """
        if playable.get("isEntitledToPlay") is not True:
            return False
        return playable.get("isItunes") is True or cls._has_hls_assets(playable)

    def _matches_catalog(self, playable: JsonObject) -> bool:
        catalog = getattr(self, "catalog", None)
        if catalog == "itunes":
            return self._is_itunes_purchase(playable)
        if catalog == "subscription":
            return self._is_subscription_stream(playable)
        return self._is_streamable(playable)

    @classmethod
    def _entitled_show_ids(cls, playables: list[JsonObject], *, catalog: str | None = None) -> set[str] | None:
        """Entitled season or episode IDs for a show, or None when all episodes apply.

        Apple TV+ and subscribed channels expose an Apple-hosted HLS playable for
        the whole show. Store shows expose per-season (and smart-episode) iTunes
        playables whose `canonicalId` matches an episode's `seasonId` or `id`;
        filtering to those keeps unowned seasons out of `get_titles()`.
        """
        if catalog == "subscription":
            return None if any(cls._is_subscription_stream(p) for p in playables) else set()
        if catalog is None and any(p.get("isEntitledToPlay") is True and cls._has_hls_assets(p) for p in playables):
            return None
        eligible = cls._is_itunes_purchase if catalog == "itunes" else cls._is_streamable
        return {
            canonical_id for p in playables if eligible(p) and isinstance(canonical_id := p.get("canonicalId"), str)
        }

    @staticmethod
    def _is_itunes_purchase(playable: JsonObject) -> bool:
        return playable.get("isEntitledToPlay") is True and (
            playable.get("isItunes") is True or playable.get("entitlementReason") == "Purchase"
        )

    @classmethod
    def _is_subscription_stream(cls, playable: JsonObject) -> bool:
        return (
            playable.get("isEntitledToPlay") is True
            and not cls._is_itunes_purchase(playable)
            and cls._has_hls_assets(playable)
        )

    def _entitled_playables(self, title_id: str, *, container: bool) -> list[JsonObject]:
        """Return one stream per catalog, preferring the subscription in search order."""
        try:
            playables = self._playables(title_id, endpoint="show" if container else "playables")
        except requests.HTTPError:
            return []
        # A show can be owned by season or episode. A movie must match its own ID.
        candidates = playables if container else [p for p in playables if p.get("canonicalId") == title_id]
        subscription = next((p for p in candidates if self._is_subscription_stream(p)), None)
        purchase = next((p for p in candidates if self._is_itunes_purchase(p) and self._is_streamable(p)), None)
        return [p for p in (subscription, purchase) if p is not None]

    def _channel_name(self, playable: JsonObject) -> str | None:
        """Partner channel display name for subscribed non-Apple-TV+ channels."""
        channel = playable.get("channelId")
        service_name = playable.get("serviceName")
        if channel and channel != self.APPLE_TV_CHANNEL and isinstance(service_name, str) and service_name.strip():
            return service_name.strip()
        return None

    def _purchases(self) -> Generator[SearchResult, None, None]:
        """List the account's owned iTunes movies and TV shows as searchable titles."""
        if not self._user_token:
            raise ValueError("Listing Apple TV+ purchases needs an authenticated signed-in session")
        url = self._endpoint("purchases")
        headers = {
            **{name: value for name, value in self._credentials(url).items() if value},
            "X-Apple-Store-Front": f"{self.api_params['sf']}-1,42",
        }
        rows: list[tuple[JsonObject, str]] = []
        for types, sort, kind in (("movies", "name", "movie"), ("tv-shows", "artistName", "show")):
            offset = 0
            seen_ids: set[str] = set()
            for _ in range(self.MAX_PURCHASE_PAGES):
                response = self.session.get(
                    url,
                    headers=headers,
                    params={
                        "filter": "owned",
                        "types": types,
                        "sort": sort,
                        "limit": str(self.PURCHASE_PAGE_SIZE),
                        "offset": str(offset),
                    },
                )
                if response.status_code == 401:
                    self._reject_session()
                response.raise_for_status()
                data = require_object(response.json(), "purchases response")
                page = require_list(data.get("data"), "purchases")
                if not page:
                    break
                added = 0
                for raw_row in page:
                    row = require_object(raw_row, "purchase")
                    purchase_id = require_string(row.get("id"), "purchase ID")
                    if purchase_id in seen_ids:
                        continue
                    seen_ids.add(purchase_id)
                    rows.append((row, kind))
                    added += 1
                if added == 0:
                    break
                meta = data.get("meta") if isinstance(data.get("meta"), dict) else {}
                total = optional_int(meta.get("total"), minimum=0)
                offset += len(page)
                if total is not None and offset >= total:
                    break
            else:
                if getattr(self, "log", None) is not None:
                    self.log.warning(
                        "Apple TV+ purchases listing for %s reached the %d-page limit", types, self.MAX_PURCHASE_PAGES
                    )

        mapped = self._lookup_purchase_ids([require_string(row.get("id"), "purchase ID") for row, _ in rows])
        for row, kind in rows:
            content = mapped.get(require_string(row.get("id"), "purchase ID"))
            if not isinstance(content, dict):
                continue  # delisted titles have no tv.apple.com catalogue entry
            title_id = require_string(content.get("id"), "purchase title ID")
            if not self.TITLE_RE.fullmatch(title_id):
                continue  # get_titles opens only umc.cmc IDs, as regular search requires
            attributes = row.get("attributes") if isinstance(row.get("attributes"), dict) else {}
            yield make_search_result(
                SearchResult,
                id_=title_id,
                title=require_string(attributes.get("name"), "purchase title"),
                label=f"Purchased {kind}",
                catalog="itunes",
                url=content.get("url") if isinstance(content.get("url"), str) else None,
                image=self._image_url(content, ("posterArt", "shelfItemImage", "contentImage", "contentImage16X9")),
                entitlement="Episodes available" if kind == "show" else "Available",
            )

    def _lookup_purchase_ids(self, adam_ids: list[str]) -> dict[str, JsonObject]:
        """Map iTunes adam IDs to tv.apple.com catalogue IDs via contents/lookup."""
        url = self._endpoint("lookup", api=self.api_base)
        headers = self._credentials(url)
        mapped: dict[str, JsonObject] = {}
        for index in range(0, len(adam_ids), self.LOOKUP_BATCH):
            batch = adam_ids[index : index + self.LOOKUP_BATCH]
            response = self.session.get(url, headers=headers, params={**self.api_params, "ids": ",".join(batch)})
            if response.status_code == 401:
                self._reject_session()
            response.raise_for_status()
            content = require_object(require_object(response.json(), "lookup response").get("data"), "lookup data").get(
                "content"
            )
            if isinstance(content, dict):
                mapped.update(content)
        return mapped

    def _reject_session(self) -> NoReturn:
        self.observe_authentication(AuthenticationObservation(AuthenticationState.SESSION_REJECTED, method="cookies"))
        raise RuntimeError("ATVP: Apple TV+ authentication rejected the session; export Apple TV+ cookies again")

    def _content(self, kind: str) -> tuple[JsonObject, list[JsonObject]] | None:
        url = self._endpoint(kind, api=self.api_base, id=self.title_id)
        response = self.session.get(url, headers=self._credentials(url), params=self.api_params)
        if response.status_code == 404:
            return None
        if response.status_code == 401:
            self._reject_session()
        response.raise_for_status()
        data = require_object(require_object(response.json(), f"{kind} response").get("data"), f"{kind} data")
        content = require_object(data.get("content"), f"{kind} content")
        returned_id = require_string(content.get("id"), f"{kind} identity")
        if returned_id != self.title_id:
            raise ValueError(f"Apple TV+ returned {returned_id} instead of {self.title_id}")
        self.observe_authentication(AuthenticationObservation(AuthenticationState.AUTHENTICATED, method="cookies"))
        return content, self._parse_playables(data, allow_missing=True)

    @staticmethod
    def _language(content: JsonObject) -> Language:
        languages = require_list(content.get("originalSpokenLanguages"), "spoken languages")
        if not languages:
            raise ValueError("Apple TV+ returned no spoken language")
        locale = require_string(require_object(languages[0], "spoken language").get("locale"), "spoken language locale")
        return Language.get(locale)

    @staticmethod
    def _year(content: JsonObject) -> int | None:
        release_date = content.get("releaseDate")
        if release_date is None:
            return None
        if isinstance(release_date, bool) or not isinstance(release_date, (int, float)):
            raise ValueError("Apple TV+ returned invalid release date")
        try:
            timestamp_s = float(release_date) / 1000
        except OverflowError:
            raise ValueError("Apple TV+ returned invalid release date") from None
        if not math.isfinite(timestamp_s):
            raise ValueError("Apple TV+ returned invalid release date")
        try:
            return datetime.fromtimestamp(timestamp_s, tz=MELBOURNE).year
        except (OverflowError, OSError, ValueError):
            raise ValueError("Apple TV+ returned invalid release date") from None

    @staticmethod
    def _description(content: JsonObject) -> str | None:
        description = content.get("description")
        if description is not None and not isinstance(description, str):
            raise ValueError("Apple TV+ returned invalid description")
        return description

    def cache_identity(self) -> CacheIdentity:
        identity = super().cache_identity()
        if catalog := getattr(self, "catalog", None):
            return identity._replace(title_id=f"{catalog}:{identity.title_id}")
        return identity

    def get_titles(self) -> Titles_T:
        if not self.TITLE_RE.fullmatch(self.title_id):
            raise ValueError(
                f"Apple TV+ titles must be a show, movie, or episode ID or URL, not a search query: {self.title_id!r}"
            )
        show_result = self._content("show")
        if show_result is not None:
            show, playables = show_result
            entitled_ids = self._entitled_show_ids(playables, catalog=getattr(self, "catalog", None))
            return Series(self._episodes(show, entitled_ids=entitled_ids))

        movie_result = self._content("movie")
        if movie_result is not None:
            movie, playables = movie_result
            if movie.get("type") != "Movie":
                raise ValueError("Apple TV+ returned invalid movie type")
            if not any(p.get("canonicalId") == self.title_id and self._matches_catalog(p) for p in playables):
                return Movies([])
            return Movies(
                [
                    Movie(
                        id_=self.title_id,
                        service=self.__class__,
                        name=require_string(movie.get("title"), "movie title"),
                        year=self._year(movie),
                        language=self._language(movie),
                        data=with_artwork(
                            movie,
                            cover_url=self._image_url(
                                movie, ("posterArt", "contentImage", "contentImage16X9", "contentImageTall")
                            ),
                        ),
                        description=self._description(movie),
                    )
                ]
            )

        episode_result = self._content("episode")
        if episode_result is None:
            raise ValueError(f"Apple TV+ title {self.title_id!r} was not found")
        episode, playables = episode_result
        if episode.get("type") != "Episode":
            raise ValueError("Apple TV+ returned invalid episode type")
        allowed_ids = {self.title_id}
        if isinstance(season_id := episode.get("seasonId"), str):
            allowed_ids.add(season_id)
        if not any(p.get("canonicalId") in allowed_ids and self._matches_catalog(p) for p in playables):
            return Series([])
        return Series([self._episode(episode)])

    def _episodes(self, show: JsonObject, *, entitled_ids: set[str] | None = None) -> list[Episode]:
        if show.get("type") != "Show":
            raise ValueError("Apple TV+ returned invalid show type")
        if entitled_ids is not None and not entitled_ids:
            return []
        series_cover_url = self._image_url(
            show, ("posterArt", "showPosterArt", "contentImage", "contentImage16X9", "contentImageTall")
        )
        url = self._endpoint("episodes", api=self.api_base, id=self.title_id)
        episodes: list[Episode] = []
        fetched = 0
        total = self.PAGE_SIZE
        offset = 0
        while offset < total:
            params = {
                **self.api_params,
                "nextToken": f"{offset}:{self.PAGE_SIZE}",
                "includeSeasonSummary": "false",
                "selectedSeasonEpisodesOnly": "false",
            }
            response = self.session.get(url, headers=self._credentials(url), params=params)
            if response.status_code == 401:
                self._reject_session()
            response.raise_for_status()
            data = require_object(require_object(response.json(), "episodes response").get("data"), "episodes data")
            returned_total = optional_int(data.get("totalEpisodeCount"), minimum=1)
            if returned_total is None:
                raise ValueError("Apple TV+ returned invalid episode count")
            total = returned_total
            page = require_list(data.get("episodes"), "episodes")
            if not page:
                break
            for raw_episode in page:
                episode = require_object(raw_episode, "episode")
                if require_string(episode.get("showId"), "episode show identity") != self.title_id:
                    raise ValueError("Apple TV+ returned an episode from another show")
                fetched += 1
                if entitled_ids is None or episode.get("seasonId") in entitled_ids or episode.get("id") in entitled_ids:
                    episodes.append(self._episode(episode, series_cover_url=series_cover_url))
            offset += self.PAGE_SIZE
        if fetched != total:
            raise ValueError(f"Apple TV+ returned {fetched} of {total} episodes")
        return episodes

    def _episode(self, payload: JsonObject, *, series_cover_url: str | None = None) -> Episode:
        season = payload.get("seasonNumber")
        number = payload.get("episodeNumber")
        if (
            isinstance(season, bool)
            or not isinstance(season, int)
            or isinstance(number, bool)
            or not isinstance(number, int)
        ):
            raise ValueError("Apple TV+ returned invalid episode numbering")
        resolved_series_cover = series_cover_url or self._image_url(payload, ("showPosterArt",))
        return Episode(
            id_=require_string(payload.get("id"), "episode identity"),
            service=self.__class__,
            title=require_string(payload.get("showTitle"), "show title"),
            season=season,
            number=number,
            name=require_string(payload.get("title"), "episode title"),
            year=self._year(payload),
            language=self._language(payload),
            data=with_artwork(
                payload,
                cover_url=self._image_url(payload, ("posterArt", "contentImage16X9", "contentImage")),
                series_cover_url=resolved_series_cover,
            ),
            description=self._description(payload),
        )

    def get_tracks(self, title: Title_T) -> Tracks:
        title_id = str(title.id)
        playables = [p for p in self._playables(title_id) if p.get("canonicalId") == title_id]
        if not playables:
            raise ValueError(f"Apple TV+ returned no playable for {title_id}")
        playable = next((p for p in playables if self._matches_catalog(p)), None)
        if playable is None:
            if getattr(self, "catalog", None):
                raise RuntimeError("Apple TV+ title is unavailable in the selected catalog")
            if any(p.get("isEntitledToPlay") is True for p in playables):
                raise RuntimeError("Apple TV+ title is only available through a linked third-party app")
            raise RuntimeError("Apple TV+ account is not entitled to play this title")
        self.observe_authentication(AuthenticationObservation(AuthenticationState.AUTHENTICATED, method="cookies"))

        if playable.get("isItunes") is True or not self._has_hls_assets(playable):
            manifest_url, self._playback[title_id] = self._itunes_playback(playable)
        else:
            assets = require_object(playable.get("assets"), "playable assets")
            manifest_url = self.https_url(assets.get("hlsUrl"), "HLS manifest")
            self._playback[title_id] = {
                "licence_url": self.https_url(assets.get("fpsKeyServerUrl"), "PlayReady licence"),
                "key_parameters": require_object(assets.get("fpsKeyServerQueryParameters"), "licence parameters"),
                "is_external": True,
            }
        if isinstance(title, Episode):
            # A competing offer in the other catalogue says nothing about the selected offer.
            purchase = self._is_itunes_purchase(playable)
            reason = playable.get("entitlementReason")
            same_offer = [
                p
                for p in playables
                if (p.get("isItunes") is True or p.get("entitlementReason") == "Purchase") == purchase
                and p.get("channelId") == playable.get("channelId")
            ]
            record_episode_access(
                title,
                playable,
                granted=bool(self._user_token)
                and playable.get("isPlayable", True) is True
                and reason in (None, "Purchase" if purchase else "Subscription")
                and len(same_offer) == 1
                and sum(self._matches_catalog(p) for p in playables) == 1,
                denied=any(p.get("isEntitledToPlay") is False for p in same_offer),
            )
        tracks = load_manifest_tracks(
            HLS, manifest_url, session=self.session, service="Apple TV+", language=title.language
        )
        for audio in tracks.audio:
            # Before CDN grouping: rate-less stereo groups would otherwise collapse into one alternate set.
            audio.bitrate = audio.bitrate or self._group_bitrate(audio)
            if self._is_alternate_mix(audio):
                # Core selection keeps the best variant per name beside the main mix and leaves it non-default.
                audio.data["audio_variant"] = True
                audio.name = audio.name or self._rendition_name(audio)
        return Tracks(self._prefer_apple_cdn(tracks), manifest_url=tracks.manifest_url)

    def _itunes_playback(self, playable: JsonObject) -> tuple[str, PlaybackData]:
        """Resolve an owned iTunes title's stream and licence parameters.

        Store playables carry no `assets`; the HLS stream is in the account's
        redownload offer, and its key server is the manifest host's fpsRequest,
        keyed by the playable's own adam ID and service ID.
        """
        media = require_object(playable.get("itunesMediaApiData"), "iTunes media data")
        offers = [
            offer
            for offer in require_list(media.get("personalizedOffers") or [], "iTunes offers")
            if isinstance(offer, dict) and offer.get("kind") == "redownload"
        ]
        if not offers:
            raise RuntimeError("Apple TV+ returned no redownload offer for this iTunes title")
        offer = next((o for o in offers if o.get("variant") == "HD"), offers[0])
        manifest_url = self.https_url(offer.get("hlsUrl"), "HLS manifest")
        adam_id = media.get("id") or playable.get("externalId")
        if isinstance(adam_id, bool) or not isinstance(adam_id, (str, int)):
            raise ValueError("Apple TV+ returned no iTunes adam id")
        return manifest_url, {
            "licence_url": self.https_url(
                f"https://{urlsplit(manifest_url).hostname}/WebObjects/MZPlayLocal.woa/wa/fpsRequest",
                "PlayReady licence",
            ),
            "key_parameters": {
                "adamId": adam_id,
                "svcId": require_string(playable.get("serviceId"), "iTunes service id"),
            },
            # iTunes purchases are refused (-1020) when the licence request sends isExternal=true.
            "is_external": False,
        }

    @classmethod
    def _prefer_apple_cdn(cls, tracks: Tracks) -> list[AnyTrack]:
        """Keep the Apple-CDN members of each set of interchangeable alternates.

        Apple's manifests repeat some renditions with `cdn=vod-ap-*` and
        `cdn=vod-ak-*` URLs. The preference applies only within a group of
        alternates of the same type and identity; a track with no Apple-CDN
        counterpart (an untagged subtitle or audio track, a unique variant)
        is always kept.
        """
        groups: dict[tuple[object, ...], list[AnyTrack]] = {}
        for track in tracks:
            groups.setdefault(cls._alternate_key(track), []).append(track)
        kept: list[AnyTrack] = []
        for group in groups.values():
            apple = [track for track in group if cls._uses_apple_cdn(track)]
            chosen = set(map(id, apple or group))
            kept.extend(track for track in group if id(track) in chosen)
        return kept

    @classmethod
    def _alternate_key(cls, track: AnyTrack) -> tuple[object, ...]:
        """Identity shared by CDN alternates of one rendition."""
        if isinstance(track, Video):
            return (Video, track.codec, track.range, track.bitrate, track.width, track.height, track.fps, track.name)
        if isinstance(track, Audio):
            return (
                Audio,
                track.language,
                track.codec,
                track.bitrate,
                track.channels,
                track.joc,
                track.descriptive,
                track.name,
                # Include HLS NAME so commentary tracks sharing language, codec, and bitrate are not collapsed as CDN copies.
                cls._rendition_name(track),
                # CDN copies share a GROUP-ID; distinct renditions without a known bitrate differ only here.
                getattr(track.data.get("hls", {}).get("media"), "group_id", None),
            )
        if isinstance(track, Subtitle):
            return (
                Subtitle,
                track.language,
                track.codec,
                track.cc,
                track.sdh,
                track.forced,
                track.name,
                cls._rendition_name(track),
            )
        raise TypeError(f"Apple TV+ returned an unexpected track type: {type(track).__name__}")

    @staticmethod
    def _group_bitrate(track: Audio) -> int | None:
        """Apple's EXT-X-MEDIA has no BANDWIDTH; stereo GROUP-IDs end in the kb/s rate (`audio-stereo-160`)."""
        media = track.data.get("hls", {}).get("media")
        match = re.search(r"-stereo-(\d+)$", getattr(media, "group_id", None) or "")
        return int(match[1]) * 1000 if match else None

    @classmethod
    def _is_alternate_mix(cls, track: Audio) -> bool:
        """A commentary or other mix beside the main audio: HLS marks it `public.auxiliary-content`, or names it commentary.

        Audio Description stays a descriptive track, never a variant.
        """
        if track.descriptive:
            return False
        media = track.data.get("hls", {}).get("media")
        characteristics = getattr(media, "characteristics", None) or ""
        return (
            "public.auxiliary-content" in characteristics
            or "commentary" in (cls._rendition_name(track) or "").casefold()
        )

    @staticmethod
    def _rendition_name(track: AnyTrack) -> str | None:
        """The rendition's NAME in the HLS master, which the parser keeps in track.data."""
        media = track.data.get("hls", {}).get("media")
        return getattr(media, "name", None)

    @staticmethod
    def _track_url(track: AnyTrack) -> str:
        value = track.url
        if isinstance(value, list):
            if not value:
                raise ValueError("Apple TV+ returned an empty track URL list")
            value = value[0]
        return require_string(value, "track URL")

    @classmethod
    def _uses_apple_cdn(cls, track: AnyTrack) -> bool:
        values = parse_qs(urlsplit(cls._track_url(track)).query).get("cdn", [])
        return bool(values and values[0].startswith("vod-ap-"))

    # Fetch the media playlist here because Apple omits PlayReady and Widevine key tags from master playlists.
    def _pssh_uri(self, track: AnyTrack, system: str, formats: tuple[str, ...]) -> str:
        response = provider_request(
            self.session,
            "GET",
            self._track_url(track),
            service="Apple TV+",
            operation="media playlist request",
            raise_on_outage=True,
        )
        if response.status_code >= 400:
            # Name the status only: the playlist URL can carry a signed query.
            raise RuntimeError(f"Apple TV+ media playlist request failed (HTTP {response.status_code})")
        playlist = m3u8.loads(response.text, uri=response.url)
        for key in [*(playlist.session_keys or []), *(playlist.keys or [])]:
            if key and key.keyformat and key.keyformat.lower() in formats:
                uri = require_string(key.uri, f"{system} PSSH")
                if not uri.startswith("data:text/plain") or ";base64," not in uri:
                    raise ValueError(f"Apple TV+ returned an invalid {system} PSSH URI")
                return uri
        raise ValueError(f"Apple TV+ media playlist did not contain {system} data")

    def get_playready_license(self, *, challenge: bytes | str, title: Title_T, track: AnyTrack) -> str:
        return self._licence("PlayReady", "com.microsoft.playready", self.PLAYREADY_FORMATS, challenge, title, track)

    def get_widevine_license(self, *, challenge: bytes, title: Title_T, track: AnyTrack) -> str:
        return self._licence("Widevine", "com.widevine.alpha", self.WIDEVINE_FORMATS, challenge, title, track)

    def _licence(
        self,
        system: str,
        key_system: str,
        formats: tuple[str, ...],
        challenge: bytes | str,
        title: Title_T,
        track: AnyTrack,
    ) -> str:
        """Request one key through Apple's streaming-keys endpoint, which serves every DRM system."""
        playback = self._playback.get(str(title.id))
        if playback is None:
            raise RuntimeError("Apple TV+ playback data is unavailable for this title")
        parameters = playback["key_parameters"]
        adam_id = parameters.get("adamId")
        service_id = parameters.get("svcId")
        if (
            isinstance(adam_id, bool)
            or not isinstance(adam_id, (str, int))
            or isinstance(service_id, bool)
            or not isinstance(service_id, (str, int))
        ):
            raise ValueError(f"Apple TV+ returned invalid {system} licence parameters")
        challenge_bytes = challenge.encode() if isinstance(challenge, str) else challenge
        response = self.session.post(
            playback["licence_url"],
            headers=self._credentials(playback["licence_url"]),
            json={
                "streaming-request": {
                    "version": 1,
                    "streaming-keys": [
                        {
                            "challenge": base64.b64encode(challenge_bytes).decode("ascii"),
                            "key-system": key_system,
                            "uri": self._pssh_uri(track, system, formats),
                            "id": 0,
                            "lease-action": "start",
                            "adamId": adam_id,
                            "isExternal": playback["is_external"],
                            "svcId": service_id,
                        }
                    ],
                }
            },
            # A 307 or 308 would resend this body, and a Widevine challenge without privacy mode identifies the device.
            allow_redirects=False,
        )
        if response.status_code == 401:
            self._reject_session()
        if 300 <= response.status_code < 400:
            raise ValueError(f"Apple TV+ redirected the {system} licence request (HTTP {response.status_code})")
        response.raise_for_status()
        payload = require_object(response.json(), f"{system} licence response")
        streaming_response = require_object(payload.get("streaming-response"), "streaming response")
        keys = require_list(streaming_response.get("streaming-keys"), "streaming keys")
        if not keys:
            raise ValueError(f"Apple TV+ returned no {system} licence")
        key = require_object(keys[0], "streaming key")
        status = _PAYLOAD.integer(key.get("status", 0), f"{system} licence status")
        if status != 0:
            reason = LICENCE_STATUS_REASONS.get(status)
            refusal = f"Apple TV+ refused the {system} licence (status {status})"
            raise ValueError(f"{refusal}: {reason.format(system=system)}" if reason else refusal)
        return require_string(key.get("license"), f"{system} licence")

    def get_chapters(self, title: Title_T) -> Chapters:
        return Chapters()
