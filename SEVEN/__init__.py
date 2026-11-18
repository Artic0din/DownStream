"""7plus service for Unshackle 6."""

from __future__ import annotations

import base64
import binascii
import copy
import json
import re
import time
import uuid
from collections.abc import Generator
from contextlib import contextmanager
from http.cookiejar import Cookie, CookieJar
from pathlib import Path
from typing import Literal, cast
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit, urlunsplit

import click
from requests import HTTPError, RequestException

from unshackle.core.constants import AnyTrack
from unshackle.core.authentication import AuthenticationFailure, AuthenticationObservation, AuthenticationState
from unshackle.core.credential import Credential
from unshackle.core.manifests import DASH, HLS
from unshackle.core.search_result import SearchResult
from unshackle.core.service import Service
from unshackle.core.titles import Episode, Movie, Movies, Series, Title_T, Titles_T
from unshackle.core.tracks import Chapters, Tracks
import retry_log_filter  # noqa: F401
from session_files import (
    SESSION_LOCK_TIMEOUT_SECONDS,
    SessionFileBusyError,
    ensure_outside_repository,
    ensure_user_active,
    ensure_user_present,
    exclusive_session_lock,
    publish_observation_unless_logged_in,
    read_private_json,
    write_private_json_or_warn,
)

from .pairing import DevicePairing, PairingDeniedError, _post, refresh_paired_device


JsonObject = dict[str, object]
RecoveryMethod = Literal["pairing", "cookies"]
JWT_REFRESH_MARGIN_SECONDS = 30
GIGYA_COOKIE_DOMAIN = "7plus.com.au"
PAIRING_LOCK_WAIT_SECONDS = SESSION_LOCK_TIMEOUT_SECONDS


def _is_7plus_cookie_domain(domain: str) -> bool:
    normalized_domain = domain.lstrip(".")
    return normalized_domain == GIGYA_COOKIE_DOMAIN or normalized_domain.endswith(f".{GIGYA_COOKIE_DOMAIN}")


def require_object(value: object, name: str) -> JsonObject:
    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        raise ValueError(f"7plus returned invalid {name}")
    return cast(JsonObject, value)


def require_list(value: object, name: str) -> list[object]:
    if not isinstance(value, list):
        raise ValueError(f"7plus returned invalid {name}")
    return value


def require_string(value: object, name: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"7plus returned invalid {name}")
    return value


def require_int(value: object, name: str) -> int:
    if isinstance(value, bool):
        raise ValueError(f"7plus returned invalid {name}")
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.isdigit():
        return int(value)
    raise ValueError(f"7plus returned invalid {name}")


class SEVEN(Service):
    """Fetch 7plus title metadata and DASH or HLS tracks."""

    GEOFENCE = ("AU",)
    AUTH_METHODS = ("pairing", "cookies")
    ANONYMOUS_SEARCH = True
    EPISODE_TITLE = re.compile(r"^(?P<number>\d+)\.\s*(?P<name>.+)$")
    GENERIC_EPISODE_TITLE = re.compile(r"^Episode\s+(?P<number>\d+)\s*-\s*.+$")

    @staticmethod
    @click.command(name="SEVEN", short_help="https://7plus.com.au", help=__doc__)
    @click.argument("title", type=str)
    @click.pass_context
    def cli(ctx: click.Context, title: str) -> SEVEN:
        return SEVEN(ctx, title)

    # The state of a save that failed this run; it is newer than the file, so playback refreshes from it.
    _unsaved_paired_state: JsonObject | None = None

    def __init__(self, ctx: click.Context, title: str) -> None:
        self.title = title
        parsed = urlsplit(title)
        if parsed.scheme in {"http", "https"}:
            self.title_path, self.episode_id = self.parse_title_url(title)
        else:
            self.title_path, self.episode_id = "", None
        self._widevine_license_url: str | None = None
        self._auth_api_key: str | None = None
        self._auth_token: str | None = None
        self._auth_token_expires_at = 0
        self._paired_state: JsonObject | None = None
        self._cookie_fallback: Cookie | None = None
        super().__init__(ctx)

    def observe_authentication(self, observation: AuthenticationObservation) -> None:
        publish_observation_unless_logged_in(super().observe_authentication, self._input_bridge, observation)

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
        with self._pairing_lock():
            paired_state = self._read_paired_state()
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
            if login_cookie is None and self.config.get("api_key") and self._session_path() is not None:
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
            raise ValueError("7plus requires signed-in cookies")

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

    def _session_path(self) -> Path | None:
        value = self.config.get("session_file")
        if not isinstance(value, str) or not value:
            return None
        path = Path(value).expanduser()
        ensure_outside_repository(path, "SEVEN session_file must be outside this repository")
        return path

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
        with self._pairing_lock():
            if self._paired_state is not rejected_state:
                return "pairing" if self._paired_state is not None else "cookies"
            # An unsaved rotation leaves the spent predecessor in the file: it is not a newer pairing, and an
            # unreadable file must not raise before the cookie fallback.
            saved_state = self._read_paired_state() if self._unsaved_paired_state is None else None
            if saved_state is not None and saved_state != rejected_state:
                try:
                    self._authenticate_paired(saved_state)
                except PairingDeniedError:
                    pass
                else:
                    return "pairing"
            return "cookies" if self._activate_cookie_fallback() else None

    @contextmanager
    def _pairing_lock(self) -> Generator[None, None, None]:
        path = self._session_path()
        if path is None:
            yield
            return
        try:
            with exclusive_session_lock(
                path,
                timeout=PAIRING_LOCK_WAIT_SECONDS,
                check_active=self._check_session_wait_active,
            ):
                yield
        except SessionFileBusyError:
            raise TimeoutError(f"Another 7plus process is using {path.name}; retry when it finishes") from None

    def _check_session_wait_active(self) -> None:
        bridge = getattr(self, "_input_bridge", None)
        if bridge is not None:
            ensure_user_active(bridge)

    def _read_paired_state(self) -> JsonObject | None:
        path = self._session_path()
        if path is None:
            return None
        state = read_private_json(path)
        return require_object(state, "paired session file") if state is not None else None

    def _store_paired_state(self, state: JsonObject) -> None:
        path = self._session_path()
        if path is None:
            raise ValueError("Configure services.SEVEN.session_file before pairing 7plus")
        stored = write_private_json_or_warn(path, state, service="SEVEN")
        self._unsaved_paired_state = None if stored else state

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
        self._store_paired_state(rotated_state)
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
        )
        self._auth_token, self._auth_token_expires_at, self._paired_state = result
        self._store_paired_state(self._paired_state)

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
            raise ValueError("7plus requires signed-in cookies")

        endpoints = require_object(self.config.get("endpoints"), "endpoint configuration")
        response = _post(
            self.session,
            require_string(endpoints.get("auth"), "authentication endpoint"),
            "authentication",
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
        parts = token.split(".")
        if len(parts) != 3:
            raise ValueError("7plus returned invalid authentication token")
        try:
            encoded_payload = parts[1] + "=" * (-len(parts[1]) % 4)
            payload = require_object(
                json.loads(base64.urlsafe_b64decode(encoded_payload)),
                "authentication token",
            )
            return require_int(payload.get("exp"), "authentication token expiry")
        except (binascii.Error, json.JSONDecodeError, UnicodeDecodeError) as error:
            raise ValueError("7plus returned invalid authentication token") from error

    def _playback_headers(self) -> dict[str, str]:
        if time.time() >= self._auth_token_expires_at - JWT_REFRESH_MARGIN_SECONDS:
            if self._paired_state is not None:
                with self._pairing_lock():
                    paired_state = self._unsaved_paired_state or self._read_paired_state()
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
        return SearchResult(
            id_=require_string(result.get("id"), "search result ID"),
            title=require_string(image.get("altTag"), "search result title"),
            label=require_string(result.get("type"), "search result type"),
            url=url,
        )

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
                        data=title_data,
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
                    data=title_data,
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
        dash_source = next(
            (
                source
                for raw_source in sources
                if (source := require_object(raw_source, "playback source")).get("type") == "application/dash+xml"
            ),
            None,
        )
        hls_url = next(
            (
                require_string(source.get("src"), "HLS source URL")
                for raw_source in sources
                if (source := require_object(raw_source, "playback source")).get("type") == "application/x-mpegURL"
            ),
            None,
        )
        if dash_source:
            key_systems = dash_source.get("key_systems")
            if key_systems is not None:
                widevine = require_object(
                    require_object(key_systems, "DRM key systems").get("com.widevine.alpha"),
                    "Widevine key system",
                )
                self._widevine_license_url = require_string(widevine.get("license_url"), "Widevine licence URL")
            return DASH.from_url(
                require_string(dash_source.get("src"), "DASH source URL"),
                session=self.session,
            ).to_tracks(language=title.language or "en")
        if hls_url:
            return HLS.from_url(self.disable_ad_rule(hls_url), session=self.session).to_tracks(
                language=title.language or "en"
            )

        raise ValueError("7plus returned no DASH or HLS source")

    def get_widevine_license(self, *, challenge: bytes, title: Title_T, track: AnyTrack) -> bytes:
        if not self._widevine_license_url:
            raise RuntimeError("7plus did not provide a Widevine licence URL")
        try:
            response = self.session.post(
                self._widevine_license_url,
                data=challenge,
                headers={"Content-Type": "application/octet-stream"},
            )
        except RequestException:
            raise HTTPError("7plus licence request failed") from None
        if response.status_code >= 400:
            raise HTTPError(f"7plus licence request failed with HTTP {response.status_code}")
        return response.content

    def get_chapters(self, title: Title_T) -> Chapters:
        return Chapters()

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
    def series_titles(cls, content: JsonObject, selector: JsonObject) -> Series:
        series_title = require_string(content.get("title"), "series title")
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
                card_title = require_string(card.get("title"), "episode title").strip()
                title_match = cls.EPISODE_TITLE.fullmatch(card_title)
                if title_match:
                    number = int(title_match.group("number"))
                    name = title_match.group("name")
                else:
                    generic_match = cls.GENERIC_EPISODE_TITLE.fullmatch(card_title)
                    if not generic_match:
                        raise ValueError("7plus returned invalid episode title")
                    number = int(generic_match.group("number"))
                    name = None
                description = card.get("synopsis")
                if description is not None and not isinstance(description, str):
                    raise ValueError("7plus returned invalid synopsis")
                episodes.append(
                    Episode(
                        id_=identifier,
                        service=cls,
                        title=series_title,
                        season=season_number,
                        number=number,
                        name=name,
                        language="en",
                        data={"video_type": require_string(player.get("videoType"), "video type")},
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
        parsed = urlsplit(url)
        query = [(name, value) for name, value in parse_qsl(parsed.query, keep_blank_values=True) if name != "rule"]
        query.append(("rule", ""))
        return urlunsplit((*parsed[:3], urlencode(query), parsed.fragment))
