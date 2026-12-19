"""Stan Australia service for current programme URLs and numeric IDs."""

from __future__ import annotations

import base64
import binascii
import inspect
import json
import math
import re
import time
import uuid
import weakref
from collections.abc import Generator, Mapping
from http.cookiejar import CookieJar

import click
import requests
from langcodes import Language
from lxml.etree import _Element
from pywidevine.pssh import PSSH

from downstream.downloader.core.cdm.detect import is_playready_cdm
from downstream.downloader.core.constants import AnyTrack
from downstream.downloader.core.credential import Credential
from downstream.downloader.core.drm import Widevine
from downstream.downloader.core.manifests import DASH
from downstream.downloader.core.search_result import SearchResult
from downstream.downloader.core.service import FiltersRejected, Service
from downstream.downloader.core.titles import Episode, Movie, Movies, Series, Title_T, Titles_T
from downstream.downloader.core.tracks import Chapter, Chapters, Tracks, Video

from downstream.services._common.availability import record_episode_access
from downstream.services._common.payloads import (
    JsonObject,
    PayloadValidator,
    optional_https_url,
    make_search_result,
    with_artwork,
)
from downstream.services._common.provider_http import load_manifest, manifest_tracks
from downstream.services._common import retry_log_filter  # noqa: F401
from downstream.services._common.concurrency_lease import weak_token_provider as _weak_token_provider
from downstream.services._common.session_files import SessionStore

from .auth import (
    TV_DEVICE,
    SessionSnapshot,
    StanSession,
)
from .pairing import FORM_CONTENT_TYPE, _is_login_denial, _provider_url
from .session import CLEANUP_TIMEOUT_SECONDS, REQUEST_TIMEOUT_SECONDS, StreamLease


class _PairedStreamRejected(RuntimeError):
    def __init__(self, rejected_token: str) -> None:
        super().__init__(
            "Stan authentication failed: session expired or access was denied; "
            "export current Australian account cookies"
        )
        self.rejected_token = rejected_token


# Stan's PlayReady licence endpoint is a SOAP service and refuses a bare challenge.
PLAYREADY_LICENSE_HEADERS = {
    "Content-Type": "text/xml; charset=UTF-8",
    "SOAPAction": "http://schemas.microsoft.com/DRM/2007/03/protocols/AcquireLicense",
}


_PAYLOAD = PayloadValidator("Stan")
require_object = _PAYLOAD.object
require_list = _PAYLOAD.list
require_string = _PAYLOAD.string
require_int = _PAYLOAD.integer
POSTER_IMAGE_KEYS = (
    "Poster Art",
    "Box Art",
    "Landscape",
    "Banner-L2",
    "Banner-L1",
    "Banner-L0",
    "Cast in Character",
    "Cast Ensemble",
)
STILL_IMAGE_KEYS = ("Scene Still", "Cast in Character", "Landscape", "Banner-L2", "Poster Art")


class STAN(Service):
    """Fetch Stan Australia metadata and Widevine or PlayReady DASH tracks.

    Authenticates with an exported browser cookie, a stored stan.com.au/activate
    paired TV session, or a fresh activation code when neither exists.
    """

    ALIASES = ("stan",)
    AUTH_METHODS = ("pairing", "cookies")
    GEOFENCE = ("AU",)
    LICENSE_DOMAINS = ("drmtoday.com", "stan.com.au")
    TITLE_RE = re.compile(
        r"(?:https://(?:app|play)\.stan\.com\.au/programs/)?(?P<id>\d+)(?:/play)?/?(?:\?.*)?",
        re.IGNORECASE,
    )
    _sessions = SessionStore.from_config("STAN", required=False, recover_corrupt=True)

    @staticmethod
    @click.command(name="STAN", short_help="https://www.stan.com.au", help=__doc__)
    @click.argument("title", type=str)
    @click.pass_context
    def cli(ctx: click.Context, title: str) -> STAN:
        return STAN(ctx, title)

    def __init__(self, ctx: click.Context, title: str) -> None:
        self.title = title
        self._endpoints: JsonObject = {}
        self._stream_leases: list[StreamLease] = []
        self._stream_cleanups: list[weakref.finalize] = []
        self._auth = self._build_auth()
        # Stan packages a stream for the one DRM system the request names,
        # and some titles carry no Widevine packaging at all, so the request
        # must follow the CDM this run loaded.
        self.drm_system = "playready" if is_playready_cdm(getattr(ctx.obj, "cdm", None)) else "widevine"
        super().__init__(ctx)

    def _build_auth(self, initial_state: SessionSnapshot | None = None) -> StanSession:
        owner_ref = weakref.ref(self)

        def owner() -> STAN:
            resolved = owner_ref()
            if resolved is None:
                raise RuntimeError("Stan service was garbage-collected")
            return resolved

        def has_active_leases() -> bool:
            service_owner = owner()
            with service_owner._auth.lock:
                return bool(service_owner._stream_leases)

        return StanSession(
            store=lambda: owner()._sessions,
            http=lambda: owner().session,
            endpoint=lambda group, version: owner()._endpoint(group, version),
            load_endpoints=lambda: owner()._load_endpoints(),
            observe=lambda observation: owner().observe_authentication(observation),
            wait_for_approval=lambda *args, **kwargs: owner().wait_for_approval(*args, **kwargs),
            apply_cookies=lambda cookies, credential: Service.authenticate(owner(), cookies, credential),
            on_identity_change=lambda: owner().close(),
            has_active_leases=has_active_leases,
            input_bridge=lambda: getattr(owner(), "_input_bridge", None),
            auth_methods=self.AUTH_METHODS,
            initial_state=initial_state,
        )

    def _is_auth_only(self) -> bool:
        ctx = getattr(self, "ctx", None)
        parent = getattr(ctx, "parent", None)
        params = getattr(parent, "params", None)
        return bool(isinstance(params, Mapping) and params.get("auth_only"))

    def authenticate(self, cookies: CookieJar | None = None, credential: Credential | None = None) -> None:
        auth_only = self._is_auth_only()
        self._auth.authenticate(
            cookies,
            credential,
            verify_saved_session=auth_only,
            prefer_interactive_pairing=auth_only,
        )

    def _load_endpoints(self) -> None:
        """Fetch the flat service configuration and its endpoint groups."""
        config = require_object(self.config, "service configuration")
        endpoints = require_object(config.get("endpoints"), "endpoint configuration")
        self._endpoints = self._request_json(
            "GET",
            require_string(endpoints.get("config"), "configuration URL"),
            _retry_paired_denial=False,
        )

    def _playback_session(self, lock_wait: float | None = 1.0) -> str:
        return self._auth.playback_session(lock_wait=lock_wait)

    def search(self) -> Generator[SearchResult, None, None]:
        payload = self._request_json("GET", f"{self._endpoint('search', 'v12')}/search", params={"q": self.title})
        for raw_entry in require_list(payload.get("entries"), "search entries"):
            entry = require_object(raw_entry, "search entry")
            match = self.TITLE_RE.fullmatch(require_string(entry.get("id"), "search ID"))
            if not match:
                continue
            identifier = match["id"]
            yield make_search_result(
                SearchResult,
                id_=identifier,
                title=require_string(entry.get("title"), "search title"),
                description=entry.get("description") if isinstance(entry.get("description"), str) else None,
                label=entry.get("programType") if isinstance(entry.get("programType"), str) else None,
                url=f"https://app.stan.com.au/programs/{identifier}",
                image=self._image_url(entry, POSTER_IMAGE_KEYS),
            )

    @staticmethod
    def _image_url(container: object, preferred_keys: tuple[str, ...]) -> str | None:
        if not isinstance(container, dict):
            return None
        images = container.get("images")
        if not isinstance(images, dict):
            return None
        for key in preferred_keys:
            entry = images.get(key)
            if isinstance(entry, dict) and (url := optional_https_url(entry.get("url"))) is not None:
                return url
        return None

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
        series_cover_url = self._image_url(root, POSTER_IMAGE_KEYS)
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
                        episodes.append(self._episode(entry, series_title, series_cover_url=series_cover_url))
                next_url = page.get("next")

        if not episodes:
            raise ValueError("Stan returned no available episodes for this series")
        return Series(episodes)

    def get_tracks(self, title: Title_T) -> Tracks:
        self.close()
        prior = title.data if isinstance(title.data, dict) else {}
        program = self._program(str(title.id))
        title.data = with_artwork(
            program,
            cover_url=optional_https_url(prior.get("cover_url"))
            or self._image_url(program, STILL_IMAGE_KEYS if isinstance(title, Episode) else POSTER_IMAGE_KEYS),
            series_cover_url=prior.get("series_cover_url"),
        )
        if prior.get("availability"):
            # Replacing the programme metadata must not erase a listing veto.
            record_episode_access(title, prior, granted=False)
        try:
            try:
                tracks = self.get_tracks_for_variants(title, self._get_tracks_variant)
                if tracks:
                    self._auth.complete_authentication_recovery("tracks", method="pairing")
                return tracks
            except _PairedStreamRejected as error:
                self.close()
                repaired_pairing = not self._auth.fallback_to_cookies(error.rejected_token)
                if repaired_pairing:
                    self._auth.repair_rejected_paired_session(error.rejected_token)
                    self._auth.mark_recovery_pending("tracks")
                else:
                    self._auth.clear_recovery_pending()
                try:
                    tracks = self.get_tracks_for_variants(title, self._get_tracks_variant)
                except _PairedStreamRejected as retry_error:
                    raise ValueError(str(retry_error)) from None
                if tracks:
                    self._auth.complete_authentication_recovery("tracks", method="pairing")
                return tracks
        except Exception:
            self.close()
            raise

    def _get_tracks_variant(self, title: Title_T, codec: Video.Codec | None, range_: Video.Range) -> Tracks:
        if range_ != Video.Range.SDR:
            raise FiltersRejected("Stan web playback currently supports SDR video only")
        if codec is None or codec == Video.Codec.HEVC:
            video_codec = "h265"
        elif codec == Video.Codec.AVC:
            video_codec = "h264"
        else:
            raise FiltersRejected("Stan supports AVC or HEVC for this web client")

        allocation = self._auth.prepare_stream_allocation()
        concurrency_url = self._endpoint("concurrency", "v1")
        # The TV contract requires the concurrency service's common-access-token
        # response header on every heartbeat and unlock; the web capture shows
        # the web player sends neither, so only the TV path captures it.
        stream_headers: dict[str, str] = {}
        if allocation.paired:
            # Paired sessions speak the Android TV profile: the official TV
            # app sends the stream allocation as a form-encoded POST with its
            # device spec (verified live; the shape is in the TV contract).
            # The session-level JSON content type serves catalogue reads; the
            # stream body is form data and must say so.
            payload = self._request_json(
                "POST",
                f"{concurrency_url}/streams",
                headers={"Content-Type": FORM_CONTENT_TYPE},
                capture_headers=stream_headers,
                _retry_paired_denial=False,
                data={
                    "jwToken": allocation.token,
                    "programId": str(title.id),
                    "appName": TV_DEVICE["appName"],
                    "appVersion": TV_DEVICE["appVersion"],
                    "quality": "high",
                    "format": "dash",
                    "capabilities.audioCodec": TV_DEVICE["audioCodec"],
                    "capabilities.drm": self.drm_system,
                    "capabilities.screenSize": TV_DEVICE["screenSize"],
                    "capabilities.videoCodec": video_codec,
                    "clientId": allocation.client_id,
                    "features": "",
                    "manufacturer": TV_DEVICE["manufacturer"],
                    "model": TV_DEVICE["model"],
                    "os": TV_DEVICE["os"],
                    "sdk": TV_DEVICE["sdk"],
                    "type": TV_DEVICE["type"],
                    "colorSpace": TV_DEVICE["colorSpace"],
                    "mediapackagev2": "true",
                    "encryption": "cenc",
                    "insertionMode": "STITCHED",
                    "rdid": "",
                    "rdidtype": "",
                    "dnt": "true",
                    "position": "0",
                },
            )
        else:
            payload = self._request_json(
                "POST",
                f"{concurrency_url}/streams",
                params={
                    "programId": str(title.id),
                    "jwToken": allocation.token,
                    "clientId": allocation.client_id,
                    "cid": str(uuid.uuid4()),
                    "format": "dash",
                    "capabilities.drm": self.drm_system,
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
            allocation.client_id,
            require_object(payload.get("concurrency"), "stream session"),
            self.session,
            initial_token=allocation.token,
            app_name=TV_DEVICE["appName"] if allocation.paired else None,
            common_access_token=stream_headers.get("common-access-token") if allocation.paired else None,
        )
        cleanup = weakref.finalize(self, lease.request_close)
        # Registration is atomic with close()'s registry snapshot under the
        # token lock, and the generation check catches a re-authentication
        # that landed while the lock response was in flight: such a lease
        # belongs to the previous identity and is released immediately
        # instead of outliving the switch and heartbeating with the new
        # session's token provider.
        with self._auth.lock:
            stale = self._auth.generation != allocation.generation
            if not stale:
                self._stream_leases.append(lease)
                self._stream_cleanups.append(cleanup)
        if stale:
            cleanup.detach()
            lease.close()
            raise ValueError("Stan session changed during the stream allocation")
        try:
            media = payload.get("media")
            if isinstance(title, Episode) and isinstance(media, dict):
                # The lease belongs to this programme and the current account generation.
                record_episode_access(
                    title,
                    payload,
                    media,
                    granted=str(title.data.get("id")) == str(title.id) and title.data.get("programType") == "episode",
                )
            return self._load_tracks(title, media)
        except Exception:
            cleanup.detach()
            with self._auth.lock:
                if cleanup in self._stream_cleanups:
                    self._stream_cleanups.remove(cleanup)
                if lease in self._stream_leases:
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
            try:
                numeric_start = float(start)
            except OverflowError:
                raise ValueError("Stan returned invalid chapter start") from None
            if not math.isfinite(numeric_start) or numeric_start < 0:
                raise ValueError("Stan returned invalid chapter start")
            name = chapter.get("name")
            try:
                parsed.append(Chapter(start, name if isinstance(name, str) else None))
            except (OverflowError, ValueError):
                raise ValueError("Stan returned invalid chapter start") from None
        return Chapters(parsed)

    def get_widevine_license(self, *, challenge: bytes, title: Title_T, track: AnyTrack) -> bytes:
        return self._license(challenge, title, track, "Widevine", {})

    def get_playready_license(self, *, challenge: bytes, title: Title_T, track: AnyTrack) -> bytes:
        return self._license(challenge, title, track, "PlayReady", PLAYREADY_LICENSE_HEADERS)

    def _license(
        self, challenge: bytes, title: Title_T, track: AnyTrack, drm_system: str, headers: Mapping[str, str]
    ) -> bytes:
        title_data = require_object(title.data, "title data")
        track_data = require_object(track.data, "track data")
        playback = require_object(track_data.get("stan_playback", title_data.get("playback")), "playback data")
        drm = require_object(playback.get("drm"), "DRM data")
        license_url = _PAYLOAD.https_url(
            drm.get("licenseServerUrl"),
            "license",
            domains=self.LICENSE_DOMAINS,
            message="Stan license URL is not on an allowed host",
        )
        custom_data = require_string(drm.get("customData"), "license custom data")
        try:
            response = self.session.post(
                license_url,
                data=challenge,
                headers={**headers, "dt-custom-data": custom_data},
                timeout=REQUEST_TIMEOUT_SECONDS,
                allow_redirects=False,
            )
            if 300 <= response.status_code < 400:
                redirected = response.status_code
            else:
                redirected = None
                response.raise_for_status()
                if "json" in response.headers.get("Content-Type", "").lower():
                    payload = require_object(response.json(), "license response")
                    encoded = require_string(payload.get("license"), "license response")
                    return base64.b64decode(encoded, validate=True)
        except requests.HTTPError as error:
            raise ValueError(f"Stan license request failed (HTTP {error.response.status_code})") from None
        except (requests.RequestException, ValueError, TypeError, binascii.Error, json.JSONDecodeError):
            raise ValueError("Stan license request failed") from None
        if redirected is not None:
            raise ValueError(f"Stan refused the {drm_system} license request redirect (HTTP {redirected})")
        # A blank body is no licence for either system; the CDM would only fail later with a vague parse error.
        if not response.content.strip():
            raise ValueError(f"Stan {drm_system} license request failed: empty licence response")
        return response.content

    def close(self) -> None:
        # The lease and finalizer registries swap under the auth lock so a
        # concurrent stream registration either lands before this snapshot
        # (and is released with the rest) or is caught by its own generation
        # check. The network releases run outside the lock: a heartbeat
        # refresh takes the auth lock and close() joins the heartbeat thread.
        with self._auth.lock:
            cleanups, self._stream_cleanups = self._stream_cleanups, []
            leases, self._stream_leases = self._stream_leases, []
        for cleanup in cleanups:
            cleanup.detach()

        for lease in leases:
            request_close = getattr(lease, "request_close", None)
            if callable(request_close):
                request_close()

        deadline = time.monotonic() + CLEANUP_TIMEOUT_SECONDS
        cleanup_error: ValueError | None = None
        for lease in leases:
            try:
                remaining = max(0.0, deadline - time.monotonic())
                if "timeout" in inspect.signature(lease.close).parameters:
                    lease.close(timeout=remaining)
                else:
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
            data=with_artwork(data, cover_url=STAN._image_url(data, POSTER_IMAGE_KEYS)),
            description=data.get("description") if isinstance(data.get("description"), str) else None,
        )

    @staticmethod
    def _episode(data: JsonObject, series_title: str, *, series_cover_url: str | None = None) -> Episode:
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
            data=with_artwork(
                data,
                cover_url=STAN._image_url(data, STILL_IMAGE_KEYS),
                series_cover_url=series_cover_url,
            ),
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

        # videoUrl is already a usable DASH URL, so this path skips the Android TV manifest proxy.
        manifest = load_manifest(DASH, manifest_url, session=self.session, service="Stan")
        self._unwrap_nested_widevine_pssh(manifest.manifest)
        language = self._audio_language(title_data)
        if title.language is None and language:
            title.language = Language.get(language)
        tracks = manifest_tracks(manifest, service="Stan", language=title.language or "en", kind="DASH")
        for track in tracks:
            track.data["stan_playback"] = media
        if self.drm_system == "widevine":
            self._license_by_key_id(tracks, media)
        if title.language is None:
            for track in tracks:
                track.is_original_lang = False
        return tracks

    @staticmethod
    def _license_by_key_id(tracks: Tracks, media: JsonObject) -> None:
        """Give Widevine protection to the video and audio tracks that lack it.

        Stan's manifest names generic CENC and PlayReady protection only, even
        for a stream it authorised for Widevine, so the parsed tracks carry no
        protection and the downloader later finds PlayReady alone. The reply
        names the Widevine licence proxy and the key ID, from which a Widevine
        client builds its init data (verified live). Other protection on
        a track is replaced, not kept: the reply's licence server answers one
        DRM system. A reply without a key ID leaves the tracks as they are.
        """
        drm = media.get("drm")
        bare = [
            track
            for track in (*tracks.videos, *tracks.audio)
            if not any(isinstance(held, Widevine) for held in track.drm or [])
        ]
        if not bare or not isinstance(drm, dict) or "keyId" not in drm:
            return
        try:
            kid = uuid.UUID(hex=require_string(drm["keyId"], "DRM key ID"))
        except ValueError:
            raise ValueError("Stan returned no usable DRM key ID") from None
        for track in bare:
            track.drm = [Widevine(pssh=PSSH.new(PSSH.SystemId.Widevine, key_ids=[kid]), kid=kid)]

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
        return _provider_url(endpoints.get(version), f"{group} endpoint").rstrip("/")

    def _request_json(
        self,
        method: str,
        url: str,
        *,
        params: Mapping[str, str] | None = None,
        data: Mapping[str, str] | None = None,
        headers: Mapping[str, str] | None = None,
        capture_headers: dict[str, str] | None = None,
        _retry_paired_denial: bool = True,
    ) -> JsonObject:
        provider_url = _provider_url(url, "provider URL")
        request_params = dict(params) if params is not None else {}
        has_jw_token = "jwToken" in request_params or (data is not None and "jwToken" in data)
        req_auth = self._auth.begin_request_auth(
            retry_paired_denial=_retry_paired_denial,
            has_jw_token=has_jw_token,
        )
        rejected_token = req_auth.rejected_token
        if rejected_token:
            request_params["jwToken"] = rejected_token
        request_token = request_params.get("jwToken") or (data is not None and data.get("jwToken"))
        try:
            response = self.session.request(
                method,
                provider_url,
                params=request_params or None,
                data=data,
                headers=dict(headers) if headers else None,
                timeout=REQUEST_TIMEOUT_SECONDS,
            )
            if capture_headers is not None:
                # Normalize names to lower case so the caller's lookup does
                # not depend on the transport's header casing.
                capture_headers.update({str(name).lower(): value for name, value in response.headers.items()})
        except requests.RequestException:
            raise ValueError("Stan network request failed or returned invalid JSON") from None
        paired = self._auth.snapshot.paired
        paired_stream = paired and data is not None and "jwToken" in data and provider_url.endswith("/streams")
        login_denial = _is_login_denial(response)
        rejected = False
        if paired:
            rejected = login_denial
            if not rejected:
                try:
                    denial = response.json()
                except (ValueError, json.JSONDecodeError):
                    denial = None
                errors = denial.get("errors") if isinstance(denial, dict) else None
                rejected = isinstance(errors, list) and any(
                    isinstance(error, dict)
                    and (
                        (
                            (200 <= response.status_code < 300 or response.status_code in {400, 403})
                            and isinstance(error.get("code"), str)
                            and error["code"].startswith("Streamco.Login.")
                            and error["code"] != "Streamco.Login.UNAVAILABLE"
                        )
                        or (paired_stream and error.get("code") == "Streamco.Concurrency.InvalidMPXToken")
                    )
                    for error in errors
                )
            if not rejected and response.status_code in {401, 403}:
                raise ValueError(
                    f"Stan request was denied (HTTP {response.status_code}); check account access and title availability"
                )
            if rejected and paired_stream and data is not None:
                # Rebuild the allocation as a web request instead of replaying the TV form.
                raise _PairedStreamRejected(require_string(data.get("jwToken"), "rejected stream session"))
            if rejected and rejected_token and self._auth.fallback_to_cookies(rejected_token):
                return self._request_json(
                    method,
                    provider_url,
                    params=params,
                    data=data,
                    headers=headers,
                    capture_headers=capture_headers,
                    _retry_paired_denial=False,
                )
        if rejected_token and rejected:
            self._auth.repair_rejected_paired_session(rejected_token)
            retry_params = dict(params) if params is not None else {}
            _, fresh_session_value = self._auth.mark_recovery_pending("request", preserve_tracks=True)
            if "jwToken" not in retry_params and (data is None or "jwToken" not in data):
                retry_params["jwToken"] = fresh_session_value
            return self._request_json(
                method,
                provider_url,
                params=retry_params,
                data=data,
                headers=headers,
                capture_headers=capture_headers,
                _retry_paired_denial=False,
            )
        if login_denial:
            raise ValueError(
                "Stan authentication failed: session expired or access was denied; "
                "export current Australian account cookies"
            )
        if response.status_code in {401, 403}:
            raise ValueError(
                f"Stan request was denied (HTTP {response.status_code}); check account access and title availability"
            )
        try:
            payload = response.json()
        except (ValueError, json.JSONDecodeError):
            raise ValueError("Stan network request failed or returned invalid JSON") from None
        if response.status_code >= 400:
            raise ValueError(
                f"Stan rejected the request (HTTP {response.status_code}); check account access and title availability"
            )
        parsed = require_object(payload, "provider response")
        errors = parsed.get("errors")
        if isinstance(errors, list) and errors:
            raise ValueError(
                f"Stan rejected the request (HTTP {response.status_code}); check account access and title availability"
            )
        if isinstance(request_token, str) and request_token:
            self._auth.complete_authentication_recovery(
                "request",
                method=req_auth.method,
                generation=req_auth.generation,
                session_value=request_token,
            )
        return parsed

    @staticmethod
    def _secure_url(value: object, name: str) -> str:
        url = require_string(value, f"{name} URL")
        return _PAYLOAD.https_url(url, name, message=f"Stan returned invalid {name} URL")
