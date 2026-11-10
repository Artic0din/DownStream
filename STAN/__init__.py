"""Stan Australia service for current programme URLs and numeric IDs."""

from __future__ import annotations

import base64
import binascii
import json
import re
import threading
import time
import uuid
import weakref
from collections.abc import Callable, Generator, Mapping
from http.cookiejar import CookieJar
from typing import cast
from urllib.parse import urlsplit

import click
import requests
from langcodes import Language
from lxml.etree import _Element
from pywidevine.pssh import PSSH

from unshackle.core.constants import AnyTrack
from unshackle.core.credential import Credential
from unshackle.core.manifests import DASH
from unshackle.core.search_result import SearchResult
from unshackle.core.service import Service
from unshackle.core.titles import Episode, Movie, Movies, Series, Title_T, Titles_T
from unshackle.core.tracks import Chapter, Chapters, Tracks, Video

from .session import REQUEST_TIMEOUT_SECONDS, StreamLease


JsonObject = dict[str, object]


def _weak_token_provider(method: Callable[[], str]) -> Callable[[], str | None]:
    """Return a token provider that reaches its owner through a weak reference.

    A stream lease outlives normal attribute ownership (its heartbeat thread
    and atexit hook retain the lease), so a strong reference back to the
    service would prevent the service's finalizers from ever running. The
    provider returns None once the owner is gone.
    """
    weak_method = weakref.WeakMethod(method)

    def provider() -> str | None:
        resolved = weak_method()
        return resolved() if resolved is not None else None

    return provider


def _jwt_expiry(token: str) -> float | None:
    """Return the JWT exp claim as a POSIX timestamp, or None when unreadable."""
    try:
        payload_segment = token.split(".")[1]
        payload_segment += "=" * (-len(payload_segment) % 4)
        claims = json.loads(base64.urlsafe_b64decode(payload_segment))
        if not isinstance(claims, dict):
            return None
        expiry = claims.get("exp")
        if isinstance(expiry, bool) or not isinstance(expiry, (int, float)):
            return None
        return float(expiry)
    except (IndexError, TypeError, UnicodeDecodeError, OverflowError, binascii.Error, json.JSONDecodeError):
        return None


def require_object(value: object, name: str) -> JsonObject:
    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        raise ValueError(f"Stan returned invalid {name}")
    return cast(JsonObject, value)


def require_list(value: object, name: str) -> list[object]:
    if not isinstance(value, list):
        raise ValueError(f"Stan returned invalid {name}")
    return value


def require_string(value: object, name: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"Stan returned invalid {name}")
    return value


def require_int(value: object, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"Stan returned invalid {name}")
    return value


class STAN(Service):
    """Fetch Stan Australia metadata and Widevine DASH tracks."""

    ALIASES = ("stan",)
    AUTH_METHODS = ("cookies",)
    GEOFENCE = ("AU",)
    TITLE_RE = re.compile(
        r"(?:https://(?:app|play)\.stan\.com\.au/programs/)?(?P<id>\d+)(?:/play)?/?(?:\?.*)?",
        re.IGNORECASE,
    )

    @staticmethod
    @click.command(name="STAN", short_help="https://www.stan.com.au", help=__doc__)
    @click.argument("title", type=str)
    @click.pass_context
    def cli(ctx: click.Context, title: str) -> STAN:
        return STAN(ctx, title)

    def __init__(self, ctx: click.Context, title: str) -> None:
        self.title = title
        self._session_value = ""
        self._cookie_token = ""
        self._cookie_device_id = ""
        self._cookie_profile_id = ""
        self._device_id = ""
        self._user_id = ""
        self._profile_id = ""
        self._playback_token = ""
        self._playback_token_expiry = 0.0
        self._token_lock = threading.Lock()
        self._endpoints: JsonObject = {}
        self._stream_leases: list[StreamLease] = []
        self._stream_cleanups: list[weakref.finalize] = []
        super().__init__(ctx)

    def authenticate(self, cookies: CookieJar | None = None, credential: Credential | None = None) -> None:
        session_value = next((cookie.value for cookie in cookies or [] if cookie.name == "streamco_token"), "")
        try:
            payload_segment = session_value.split(".")[1]
            payload_segment += "=" * (-len(payload_segment) % 4)
            claims = require_object(json.loads(base64.urlsafe_b64decode(payload_segment)), "session cookie")
            expiry = claims.get("exp")
            if isinstance(expiry, bool) or not isinstance(expiry, (int, float)):
                raise ValueError
        except (IndexError, TypeError, ValueError, binascii.Error, json.JSONDecodeError):
            raise ValueError("Stan requires current app.stan.com.au cookies in STAN.txt") from None
        if expiry <= time.time():
            raise ValueError("Stan session expired; sign in and export STAN.txt again")

        # Read the identity cookies before touching any state: an unchanged
        # session cookie keeps its streams only when the playback identity it
        # carries is unchanged too.
        device_id = next((cookie.value for cookie in cookies or [] if cookie.name == "streamco_device_id"), "")
        profile_id = next((cookie.value for cookie in cookies or [] if cookie.name == "streamco_profileid"), "")
        session_switched = session_value != self._cookie_token
        identity_changed = device_id != self._cookie_device_id or profile_id != self._cookie_profile_id

        # A re-authentication with a different cookie switches sessions:
        # existing stream locks belong to the previous one and cannot be
        # maintained with the new session's playback tokens, so release them
        # before swapping credentials. A re-export that keeps the session but
        # changes the playback device or profile severs its locks the same
        # way: the retained leases keep heartbeating under the old identity.
        if session_switched or (identity_changed and self._stream_leases):
            self.close()
        # The exported web session rides on the HTTP session like a browser:
        # the concurrency service resolves stream allocations against it. It
        # is installed only after the cookie has been validated, so a rejected
        # re-authentication cannot leave the jar paired with the previous
        # session's playback token.
        super().authenticate(cookies, credential)
        with self._token_lock:
            self._cookie_token = session_value
            self._session_value = session_value
            # The web client persists one playback device identity in a
            # ten-year streamco_device_id cookie; a new export may carry a new
            # device, so re-derive on the next stream.
            self._cookie_device_id = device_id
            # The web session names its selected profile in a
            # streamco_profileid cookie; a new export may carry another
            # profile, so re-read the account profiles on the next exchange.
            self._cookie_profile_id = profile_id
            # A re-export without the device cookie keeps the previously
            # pinned fallback id: retained leases keep heartbeating under the
            # id their locks were granted, and the token exchanges refreshing
            # them must mint for the same id. Rotating it here would silently
            # detach those locks, so it is reset only when the exported device
            # cookie appears, changes, or the session itself switches.
            if device_id or identity_changed or session_switched:
                self._device_id = ""
            self._user_id = ""
            self._profile_id = ""
            # A new cookie belongs to a new session: never serve the previous
            # account's cached playback token for it.
            self._playback_token = ""
            self._playback_token_expiry = 0.0
        self.session.headers.update(
            {
                "Content-Type": "application/json",
                "Origin": "https://app.stan.com.au",
                "Referer": "https://app.stan.com.au/",
            }
        )
        config = require_object(self.config, "service configuration")
        endpoints = require_object(config.get("endpoints"), "endpoint configuration")
        self._endpoints = self._request_json("GET", require_string(endpoints.get("config"), "configuration URL"))

        # Exchange while the cookie is fresh so a cookie that expires during
        # browsing cannot strand playback; if the login service is down the
        # exchange stays deferred to the first stream as before.
        try:
            self._playback_session()
        except ValueError:
            pass

    def _playback_device_id(self) -> str:
        """Return the stable playback device identity.

        Stan scopes stream locks to a clientId. The web client persists one id
        in a ten-year streamco_device_id cookie, so prefer the exported value;
        otherwise pin one per session. Minting a fresh id per /streams call
        presents each request as a brand-new device, which the provider flags.
        """
        with self._token_lock:
            if not self._device_id:
                self._device_id = self._cookie_device_id or str(uuid.uuid4())
            return self._device_id

    def _playback_profile(self) -> tuple[str, str]:
        """Return the user and profile identifiers the web client exchanges for.

        The web login mint is bound to an account profile: a bare jwToken
        exchange yields a token the concurrency service cannot resolve, which
        it rejects with Streamco.Concurrency.VideoNotFound. The exported
        streamco_profileid cookie names the profile the web session was
        using; otherwise the account's primary profile is selected. An
        in-flight lookup can cross a re-authentication, so the session
        identity is captured before the request and a lookup that outlives
        its session is discarded rather than cached.
        """
        cookie = self._cookie_token
        with self._token_lock:
            if self._user_id and self._profile_id:
                return self._user_id, self._profile_id
        # The profiles endpoint returns a bare array, so it bypasses the
        # object-typed provider request helper.
        try:
            response = self.session.request(
                "GET",
                f"{self._endpoint('accounts', 'v1')}/accounts/profiles",
                params={"jwToken": cookie},
                timeout=REQUEST_TIMEOUT_SECONDS,
            )
            payload = response.json()
        except (requests.RequestException, ValueError, json.JSONDecodeError):
            raise ValueError("Stan profile request failed or returned invalid JSON") from None
        if response.status_code in {401, 403}:
            raise ValueError("Stan session expired or access was denied; export current Australian account cookies")
        if response.status_code >= 400:
            raise ValueError("Stan profile request failed; check account access")
        parsed_profiles = [require_object(raw_profile, "profile") for raw_profile in require_list(payload, "profile list")]
        selected: JsonObject | None = next(
            (profile for profile in parsed_profiles if self._cookie_profile_id and profile.get("id") == self._cookie_profile_id),
            None,
        )
        if selected is None:
            selected = next((profile for profile in parsed_profiles if profile.get("isPrimary") is True), None)
        if selected is None and parsed_profiles:
            selected = parsed_profiles[0]
        if selected is None:
            raise ValueError("Stan returned no account profiles")
        user_id = require_string(selected.get("userId"), "profile user ID")
        profile_id = require_string(selected.get("id"), "profile ID")
        with self._token_lock:
            if cookie != self._cookie_token:
                # The account changed while the lookup was in flight: the
                # previous account's identifiers must not be cached for it.
                raise ValueError("Stan session changed during profile lookup")
            self._user_id = user_id
            self._profile_id = profile_id
        return user_id, profile_id

    def _playback_session(self) -> str:
        """Return a freshly minted app-session token for playback.

        The cookie token authorizes catalogue reads, but playback requires the
        exchange token; the concurrency service rejects a bare-cookie exchange
        with Streamco.Concurrency.VideoNotFound, so the exchange mirrors the
        web client's device-bound mint (client, profile, browser identity).
        The exchange is deferred until the first stream so catalogue
        operations survive a login-service outage, and the exchanged token is
        refreshed once its JWT expiry (or a conservative fallback TTL) passes.
        """
        if self._playback_token and self._playback_token_expiry > time.time() + 60:
            return self._playback_token
        cookie = self._cookie_token
        user_id, profile_id = self._playback_profile()
        exchange_url = f"{self._endpoint('login', 'v1')}/sessions/web/app"
        try:
            exchange_response = self.session.post(
                exchange_url,
                data={
                    "clientId": self._playback_device_id(),
                    "source": "play",
                    "stanName": "Stan-Web",
                    "appName": "Stan-Web",
                    "userId": user_id,
                    "profileId": profile_id,
                    "jwToken": cookie,
                    "type": "web",
                    "manufacturer": "Google",
                    "os": "MacIntel",
                    "sdk": "Macintosh; Intel Mac OS X 10_15_7",
                    "model": "Chrome/157.0.0.0 Safari/537.36",
                    "stanVersion": "5101f4a",
                    "appVersion": "5101f4a",
                    "audioCodec": "aac",
                    "videoCodec": "h264,av1",
                    "screen": "1440x900",
                    "tz": "Australia/Melbourne",
                },
                headers={"Content-Type": "application/x-www-form-urlencoded; charset=utf-8"},
                timeout=REQUEST_TIMEOUT_SECONDS,
            )
            exchange_payload = exchange_response.json()
        except (requests.RequestException, ValueError, json.JSONDecodeError):
            raise ValueError("Stan session exchange failed or returned invalid JSON") from None
        if exchange_response.status_code in {401, 403}:
            raise ValueError("Stan session exchange was denied; export current Australian account cookies")
        if exchange_response.status_code >= 400:
            raise ValueError("Stan session exchange failed; check account access")
        exchanged = require_object(exchange_payload, "session exchange")
        token = require_string(exchanged.get("jwToken"), "exchanged session token")
        expiry = _jwt_expiry(token)
        if expiry is not None and expiry <= time.time() + 60:
            # An exp of zero lands here too: it is an expired token, not a
            # missing claim, so the fallback TTL must not rescue it.
            raise ValueError("Stan session exchange returned an already expired token")
        with self._token_lock:
            if cookie != self._cookie_token:
                # Re-authentication switched sessions mid-exchange; a stale
                # result must not overwrite the new session's cached token.
                raise ValueError("Stan session changed during token exchange")
            self._playback_token = token
            self._session_value = token
            self._playback_token_expiry = expiry if expiry is not None else time.time() + 30 * 60
        return token

    def search(self) -> Generator[SearchResult, None, None]:
        payload = self._request_json("GET", f"{self._endpoint('search', 'v12')}/search", params={"q": self.title})
        for raw_entry in require_list(payload.get("entries"), "search entries"):
            entry = require_object(raw_entry, "search entry")
            identifier = require_string(entry.get("id"), "search ID")
            yield SearchResult(
                id_=identifier,
                title=require_string(entry.get("title"), "search title"),
                description=entry.get("description") if isinstance(entry.get("description"), str) else None,
                label=entry.get("programType") if isinstance(entry.get("programType"), str) else None,
                url=f"https://app.stan.com.au/programs/{identifier}",
            )

    def get_titles(self) -> Titles_T:
        match = self.TITLE_RE.fullmatch(self.title)
        if not match:
            raise ValueError("Expected a numeric Stan program ID or programme URL")

        root = self._program(match.group("id"))
        kind = require_string(root.get("programType"), "programme type")
        if kind == "movie":
            return Movies([self._movie(root)])
        if kind == "episode":
            root = self._program(require_string(root.get("seriesId"), "episode series ID"))
            kind = require_string(root.get("programType"), "parent programme type")
        if kind != "series":
            raise ValueError(f"Stan returned unsupported programme type {kind}")

        series_title = require_string(root.get("title"), "series title")
        episodes: list[Episode] = []
        seen_pages: set[str] = set()
        for raw_season in require_list(root.get("seasons"), "season list"):
            season = require_object(raw_season, "season")
            if season.get("bonusFeature") is True or season.get("seasonNumber") == 99:
                continue
            next_url: object = season.get("url")
            while next_url:
                page_url = require_string(next_url, "season page URL")
                if page_url in seen_pages:
                    raise ValueError("Stan returned repeated season pagination")
                seen_pages.add(page_url)
                page = self._request_json("GET", page_url)
                for raw_entry in require_list(page.get("entries"), "episode list"):
                    entry = require_object(raw_entry, "episode")
                    if entry.get("programType") == "episode":
                        episodes.append(self._episode(entry, series_title))
                next_url = page.get("next")

        if not episodes:
            raise ValueError("Stan returned no available episodes for this series")
        return Series(episodes)

    def get_tracks(self, title: Title_T) -> Tracks:
        self.close()
        title.data = self._program(str(title.id))
        try:
            return self.get_tracks_for_variants(title, self._get_tracks_variant)
        except Exception:
            self.close()
            raise

    def _get_tracks_variant(self, title: Title_T, codec: Video.Codec | None, range_: Video.Range) -> Tracks:
        if range_ != Video.Range.SDR:
            raise ValueError("Stan web playback currently supports SDR video only")
        if codec is None or codec == Video.Codec.HEVC:
            video_codec = "h265"
        elif codec == Video.Codec.AVC:
            video_codec = "h264"
        else:
            raise ValueError("Stan supports AVC or HEVC for this web client")

        client_id = self._playback_device_id()
        concurrency_url = self._endpoint("concurrency", "v1")
        playback_token = self._playback_session()
        payload = self._request_json(
            "POST",
            f"{concurrency_url}/streams",
            params={
                "programId": str(title.id),
                "jwToken": playback_token,
                "clientId": client_id,
                "cid": str(uuid.uuid4()),
                "format": "dash",
                "capabilities.drm": "widevine",
                "player": "html5",
                "quality": "high",
                "stanName": "Stan-Web",
                "appName": "Stan-Web",
                "encryption": "cenc",
                "mediapackagev2": "true",
                "insertionMode": "STITCHED",
                "dnt": "true",
                "videoCodec": video_codec,
                "position": "0",
                "manifestproxy.audioType": "all",
                "manifestproxy.type": "chrome",
            },
        )
        # The provider reaches the service through a weak reference so the
        # lease cannot keep a discarded service alive (which would defeat the
        # finalizer that stops heartbeats). The lease seeds with the token
        # that allocated the stream: refreshing again at construction could
        # fail and strand the provider's brand-new lock.
        lease = StreamLease(
            concurrency_url,
            _weak_token_provider(self._playback_session),
            client_id,
            require_object(payload.get("concurrency"), "stream session"),
            self.session,
            initial_token=playback_token,
        )
        cleanup = weakref.finalize(self, lease.request_close)
        self._stream_leases.append(lease)
        self._stream_cleanups.append(cleanup)
        try:
            return self._load_tracks(title, payload.get("media"))
        except Exception:
            cleanup.detach()
            self._stream_cleanups.remove(cleanup)
            self._stream_leases.remove(lease)
            lease.close()
            raise

    def get_chapters(self, title: Title_T) -> Chapters:
        data = require_object(title.data, "title data")
        chapters = data.get("chapters")
        if chapters is None:
            return Chapters()
        parsed: list[Chapter] = []
        for raw_chapter in require_list(chapters, "chapter list"):
            chapter = require_object(raw_chapter, "chapter")
            start = chapter.get("start")
            if isinstance(start, bool) or not isinstance(start, (int, float)):
                raise ValueError("Stan returned invalid chapter start")
            name = chapter.get("name")
            parsed.append(Chapter(start, name if isinstance(name, str) else None))
        return Chapters(parsed)

    def get_widevine_license(self, *, challenge: bytes, title: Title_T, track: AnyTrack) -> bytes:
        title_data = require_object(title.data, "title data")
        track_data = require_object(track.data, "track data")
        playback = require_object(track_data.get("stan_playback", title_data.get("playback")), "playback data")
        drm = require_object(playback.get("drm"), "DRM data")
        license_url = self._secure_url(drm.get("licenseServerUrl"), "license")
        custom_data = require_string(drm.get("customData"), "license custom data")
        try:
            response = self.session.post(
                license_url,
                data=challenge,
                headers={"dt-custom-data": custom_data},
            )
            response.raise_for_status()
            if "json" not in response.headers.get("Content-Type", "").lower():
                return response.content
            payload = require_object(response.json(), "license response")
            encoded = require_string(payload.get("license"), "license response")
            return base64.b64decode(encoded, validate=True)
        except (requests.RequestException, ValueError, TypeError, binascii.Error, json.JSONDecodeError):
            raise ValueError("Stan license request failed") from None

    def close(self) -> None:
        for cleanup in self._stream_cleanups:
            cleanup.detach()
        self._stream_cleanups.clear()

        cleanup_error: ValueError | None = None
        leases, self._stream_leases = self._stream_leases, []
        for lease in leases:
            try:
                lease.close()
            except ValueError as error:
                cleanup_error = cleanup_error or error
        if cleanup_error is not None:
            raise cleanup_error

    def _program(self, identifier: str) -> JsonObject:
        return self._request_json("GET", f"{self._endpoint('cat', 'v12')}/programs/{identifier}.json")

    @staticmethod
    def _movie(data: JsonObject) -> Movie:
        identifier = require_string(data.get("id"), "movie ID")
        title = require_string(data.get("title"), "movie title")
        year = data.get("releaseYear")
        if year:
            year = require_int(year, "movie release year")
        else:
            year = None
        return Movie(
            id_=int(identifier),
            service=STAN,
            name=title,
            year=year,
            language=STAN._audio_language(data),
            data=data,
            description=data.get("description") if isinstance(data.get("description"), str) else None,
        )

    @staticmethod
    def _episode(data: JsonObject, series_title: str) -> Episode:
        identifier = require_string(data.get("id"), "episode ID")
        year = data.get("releaseYear")
        if year:
            year = require_int(year, "episode release year")
        else:
            year = None
        return Episode(
            id_=int(identifier),
            service=STAN,
            title=series_title,
            season=require_int(data.get("tvSeasonNumber"), "season number"),
            number=require_int(data.get("tvSeasonEpisodeNumber"), "episode number"),
            name=require_string(data.get("title"), "episode title"),
            year=year,
            language=STAN._audio_language(data),
            data=data,
            description=data.get("description") if isinstance(data.get("description"), str) else None,
        )

    @staticmethod
    def _audio_language(data: JsonObject) -> str | None:
        audio_tracks = data.get("audioTracks")
        if audio_tracks is None:
            return None
        for raw_track in require_list(audio_tracks, "audio track list"):
            track = require_object(raw_track, "audio track")
            if track.get("type") != "main":
                continue
            language = require_object(track.get("language"), "audio language")
            return require_string(language.get("iso"), "audio language code")
        return None

    def _load_tracks(self, title: Title_T, raw_media: object) -> Tracks:
        media = require_object(raw_media, "playback media")
        if media.get("format") != "dash":
            raise ValueError("Stan returned an unsupported manifest format")
        manifest_url = self._secure_url(media.get("videoUrl"), "manifest")
        title_data = require_object(title.data, "title data")
        title_data["playback"] = media

        manifest = DASH.from_url(manifest_url, session=self.session)
        self._unwrap_nested_widevine_pssh(manifest.manifest)
        language = self._audio_language(title_data)
        if title.language is None and language:
            title.language = Language.get(language)
        tracks = manifest.to_tracks(language=title.language or "en")
        for track in tracks:
            track.data["stan_playback"] = media
        if title.language is None:
            for track in tracks:
                track.is_original_lang = False
        return tracks

    @staticmethod
    def _unwrap_nested_widevine_pssh(manifest: _Element) -> None:
        for node in manifest.xpath("//*[local-name()='pssh']"):
            outer = PSSH(require_string(node.text, "manifest DRM metadata"))
            embedded = outer.init_data
            if outer.system_id != PSSH.SystemId.Widevine or embedded[4:8] != b"pssh":
                continue
            inner = PSSH(embedded)
            if inner.system_id != outer.system_id or not inner.key_ids:
                raise ValueError("Stan returned invalid nested DRM metadata")
            node.text = inner.dumps()

    def _endpoint(self, group: str, version: str) -> str:
        endpoints = require_object(self._endpoints.get(group), f"{group} endpoint configuration")
        return self._provider_url(endpoints.get(version), f"{group} endpoint").rstrip("/")

    def _request_json(
        self,
        method: str,
        url: str,
        *,
        params: Mapping[str, str] | None = None,
    ) -> JsonObject:
        provider_url = self._provider_url(url, "provider URL")
        try:
            response = self.session.request(method, provider_url, params=params, timeout=REQUEST_TIMEOUT_SECONDS)
            payload = response.json()
        except (requests.RequestException, ValueError, json.JSONDecodeError):
            raise ValueError("Stan network request failed or returned invalid JSON") from None
        if response.status_code in {401, 403}:
            raise ValueError("Stan session expired or access was denied; export current Australian account cookies")
        if response.status_code >= 400:
            raise ValueError("Stan rejected the request; check account access and title availability")
        parsed = require_object(payload, "provider response")
        errors = parsed.get("errors")
        if isinstance(errors, list) and errors:
            raise ValueError("Stan rejected the request; check account access and title availability")
        return parsed

    @staticmethod
    def _provider_url(value: object, name: str) -> str:
        url = require_string(value, name)
        parsed = urlsplit(url)
        if parsed.scheme != "https" or parsed.hostname != "api.stan.com.au" or parsed.username or parsed.password:
            raise ValueError(f"Stan returned invalid {name}")
        return url

    @staticmethod
    def _secure_url(value: object, name: str) -> str:
        url = require_string(value, f"{name} URL")
        parsed = urlsplit(url)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
            raise ValueError(f"Stan returned invalid {name} URL")
        return url
