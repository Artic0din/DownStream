"""HTTP adapters for remote session lifecycle, titles, tracks, segments, prompts, channels, and tunnels."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import uuid
from contextlib import suppress
from dataclasses import replace
from pathlib import Path
from typing import Any

from aiohttp import web

from downstream.downloader.core import login
from downstream.downloader.core.api import (
    auth_policy,
    http,
    licence_cap,
    relay_pool,
    request_cache,
    server_keys,
    service_catalogue,
    service_launch,
    service_options,
)
from downstream.downloader.core.api.client_presence import ClientState
from downstream.downloader.core.api.errors import APIError, handle_api_exception
from downstream.downloader.core.api.http import (
    _since,
    api_handler,
    categorized,
    heartbeat,
    json_body,
    request_engine,
)
from downstream.downloader.core.api.input_bridge import InputBridge
from downstream.downloader.core.api.key_policy import KeyPolicy
from downstream.downloader.core.api.sanitize import sanitize_log
from downstream.downloader.core.api.session_channel import status_message
from downstream.downloader.core.api.session_log import SessionLogBuffer, SessionLogMirror, capture_service_logs
from downstream.downloader.core.api.session_store import (
    PendingCreate,
    SessionEntry,
    SessionStore,
    holds,
    session_not_found,
)
from downstream.downloader.core.config import config
from downstream.downloader.core.manifests.snapshot import capture
from downstream.downloader.core.remote_protocol import (
    APIErrorCode,
    AuthStatus,
    PromptAnswer,
    PromptReply,
    SegmentFilterReply,
    SegmentFilterRequest,
    SessionClosed,
    SessionCreated,
    SessionInfo,
    TitlesReply,
    TracksReply,
    TracksRequest,
)
from downstream.downloader.core.service import AUTH_ONLY_TITLE
from downstream.downloader.core.services import Services
from downstream.downloader.core.session import RnetSession
from downstream.downloader.core.tunnel import HEARTBEAT, MAX_MESSAGE, MAX_TUNNELS, TUNNELS, Tunnel, tunnel_proxy
from downstream.downloader.core.cdm.choice import reported_client
from downstream.downloader.core.utils.redact import redact_secrets
from downstream.downloader.core.wire import (
    cookie_values,
    serialize_drm,
    serialize_music,
    serialize_title,
    serialize_track_data,
    serialize_tracks_reply,
    served_url,
)

log = logging.getLogger("api")

CLIENT_OUTDATED_MESSAGE = "This client is older than the server accepts: update downstream to the latest dev build"


def new_session_id(data: dict[str, Any]) -> str:
    """The id of the remote session to make: the one its client named, as a canonical UUID version 4, else a new one."""
    if "cdm_relay" in data:
        raise APIError(APIErrorCode.CLIENT_OUTDATED, CLIENT_OUTDATED_MESSAGE)
    if "session_id" not in data:
        return str(uuid.uuid4())
    named = data["session_id"]
    with suppress(ValueError):
        if isinstance(named, str) and str(uuid.UUID(named, version=4)) == named:
            return named
    raise APIError(APIErrorCode.INVALID_INPUT, "session_id must be the canonical text of a version 4 UUID")


def refuse_sign_in_only(session: SessionEntry) -> None:
    """Raise for a title or track lookup on a sign-in-only (``auth_only``) remote session, which has no title."""
    if session.auth_only:
        raise APIError(
            APIErrorCode.INVALID_INPUT, "Auth-only sessions do not support title discovery", details={"auth_only": True}
        )


def require_authenticated(session: SessionEntry) -> None:
    """Raise if the remote session has not finished authenticating."""
    status = session.auth_status
    if status == AuthStatus.FAILED:
        raise APIError(
            APIErrorCode.AUTH_FAILED,
            f"Authentication failed: {session.auth_error or 'unknown error'}",
        )
    if status == AuthStatus.AUTHENTICATING:
        raise APIError(
            APIErrorCode.INVALID_INPUT,
            f"Session authentication not complete (status: {status.value})",
            details={"auth_status": status.value},
        )


async def get_validated_session(
    session_id: str, request: KeyPolicy | web.Request | None, needs_channel: bool = True
) -> Any:
    """Fetch a remote session and make sure that the caller owns it."""
    from downstream.downloader.core.api.session_store import get_session_store

    store = get_session_store()
    session = await store.get(session_id)
    if not session:
        raise session_not_found(session_id)
    if request is not None and not holds(session, auth_policy.caller_key(request), auth_policy.remote_addr_of(request)):
        raise APIError(APIErrorCode.FORBIDDEN, "Session access denied")
    if needs_channel and not session.auth_only and session.presence.state in (ClientState.AWAITED, ClientState.POLLING):
        raise APIError(APIErrorCode.CLIENT_OUTDATED, CLIENT_OUTDATED_MESSAGE)
    session.presence.seen()
    return session


def session_policy(session: Any, request: web.Request | None) -> KeyPolicy:
    """The API key policy a remote session was created with, so a reload cannot change it for that session.

    An API key with no ``cdm`` entry of its own for the service still follows the server's ``cdm`` after a reload,
    at the height pinned in it.
    """
    pinned = getattr(session, "policy", None)
    return pinned if isinstance(pinned, KeyPolicy) else auth_policy.request_policy(request)


def client_owns_login(session: SessionEntry) -> bool:
    """Whether the login state of ``session`` is the client's to take back."""
    return bool(session.client_auth) and not session.licensing.server_device


def client_session_auth(session: Any) -> tuple[dict[str, str], list[dict[str, Any]]]:
    """The service session headers and cookies a remote client may receive."""
    svc_session = session.service_instance.session
    headers = dict(svc_session.headers) if hasattr(svc_session, "headers") and svc_session.headers else {}
    cookies: list[dict[str, Any]] = []
    jar = svc_session.scoped_cookies() if isinstance(svc_session, RnetSession) else getattr(svc_session, "cookies", [])
    for cookie in jar:
        if hasattr(cookie, "name") and hasattr(cookie, "value"):
            cookies.append(
                {
                    "name": cookie.name,
                    "value": cookie.value,
                    "domain": getattr(cookie, "domain", None) or "",
                    "path": getattr(cookie, "path", None) or "/",
                    "secure": bool(getattr(cookie, "secure", False)),
                }
            )
    if not client_owns_login(session):
        headers = {k: v for k, v in headers.items() if not service_catalogue.CONFIG_SECRET_KEY_RE.search(str(k))}
    if not session.client_auth:
        cookies = []
    return headers, cookies


def scrub_track_data(data: dict[str, Any] | None, session: Any) -> dict[str, Any] | None:
    """Drop secret-looking keys, at any depth, from a serialised ``track.data`` when the login is the server's."""
    if not data or client_owns_login(session):
        return data
    return service_catalogue.scrub_secret_keys(data) or None


async def create_session_payload(
    data: dict[str, Any],
    request: KeyPolicy | web.Request | None,
    title_id: str,
    profile: str | None,
    pending: PendingCreate,
) -> SessionCreated:
    """Build the service of a remote session, store the session and start its login, unless its client ends it first."""
    from downstream.downloader.core.api.session_store import get_session_store
    from downstream.downloader.core.api.stats import stats

    normalized_service = pending.service_tag
    auth_only = data.get("auth_only", False)
    policy = auth_policy.request_policy(request)
    if (height := licence_cap.requested_height(data.get("quality"))) is not None:
        policy = replace(policy, quality=height)
    server_account = auth_policy.server_account_for(policy, normalized_service)
    local_server_auth = (
        auth_only
        and not server_account
        and stats.mode != "remote_only"
        and auth_policy.server_account_spec(normalized_service) is None
    )
    if local_server_auth and not policy.allows("server_accounts", normalized_service):
        raise APIError(APIErrorCode.FORBIDDEN, "Server account access is required")
    server_login = server_account or local_server_auth
    proxy_param, proxy_providers = await asyncio.to_thread(
        auth_policy.resolve_handler_proxy, data, normalized_service, request, server_login
    )

    session_id = pending.session_id
    session_cache_dir = f"_sessions/{request_cache.api_key_namespace(request)}/{uuid.uuid4()}/{normalized_service}"
    session_cache_tag = None if server_login else session_cache_dir
    session_cache_root = Path(config.directories.cache)  # a config reload can move the live root before cleanup
    if server_account:
        region = data.get("proxy_region") or data.get("client_region")
        if region is not None and not (isinstance(region, str) and re.fullmatch(r"[A-Za-z]{2}", region)):
            raise APIError(APIErrorCode.INVALID_INPUT, "proxy_region must be a two-letter country code.")
        if region is None and data.get("no_proxy"):
            region = await asyncio.to_thread(auth_policy.server_region)
        profile = auth_policy.next_server_profile(normalized_service, region)
        log.info(f"Using server account '{sanitize_log(profile or 'default')}' for {normalized_service}")

    licensing = service_launch.session_licensing(policy, normalized_service, data)
    listed_plugins = service_launch.client_plugins(data.get("plugins"))
    listed_kinds = service_launch.client_kinds(data.get("cdm_clients"))
    bridge = InputBridge()
    log_buffer = None if server_login else SessionLogBuffer()
    service_class_name = getattr(Services.load(normalized_service), "__name__", normalized_service)

    purpose = service_launch.SessionLaunch(
        (proxy_param, proxy_providers),
        policy,
        server_account,
        licensing,
        bridge,
        session_cache_dir,
        listed_plugins,
        auth_only,
        local_server_auth,
        cdm_clients=listed_kinds,
    )

    def build_service() -> service_launch.Launched:
        with capture_service_logs(service_class_name, log_buffer):
            return service_launch.launch_served(purpose, data, normalized_service, title_id, profile, request)

    cache_data = data.get("cache", {})
    client = data.get("client")
    store = get_session_store()
    service_instance: Any = None
    try:
        pending.require_live()
        service_instance, cookies, credential, launched_licensing = await asyncio.to_thread(build_service)
        # The service's Cacher reads the live root, which a reload during the build can move: the upload goes there
        session_cache_root = Path(config.directories.cache)
        licensing = launched_licensing or licensing
        if log_buffer:
            service_instance.log = SessionLogMirror(service_instance.log, log_buffer)
        if cache_data and session_cache_tag:
            await asyncio.to_thread(
                request_cache.write_client_cache, cache_data, session_cache_tag, cache_root=session_cache_root
            )
        session = await store.create(
            normalized_service,
            service_instance,
            owner_key=pending.owner_key,
            creator_ip=pending.creator_ip,
            server_account=(profile or "default") if server_account else None,
            cache_tag=session_cache_tag,
            cache_root=session_cache_root,
            policy=policy,
            licensing=licensing,
            client_auth=not server_login
            and (cookies is not None or credential is not None or bool(cache_data and session_cache_tag)),
            auth_only=auth_only,
            client=client if isinstance(client, dict) and len(json.dumps(client, default=str)) <= 4096 else {},
            input_bridge=bridge,
            log_buffer=log_buffer,
            pending=pending,
            client_plugins=listed_plugins,
        )
        if store.peek(session_id) is not session:
            pending.refuse()
    except BaseException:
        entry = store.peek(session_id)
        if service_instance is not None and (entry is None or entry.service_instance is not service_instance):
            try:
                await asyncio.to_thread(service_instance.close)
            except (Exception, SystemExit):
                pass
        if entry is None or entry.cache_tag != session_cache_tag:
            await SessionStore.remove_cache_dirs([(session_cache_tag, session_cache_root)])
        raise

    if store.peek(session_id) is not session:
        await asyncio.to_thread(session.close_service)
        return SessionCreated(
            session_id=session.session_id,
            service=normalized_service,
            status=AuthStatus.FAILED,
            **({"auth_only": True} if auth_only else {}),
            server_account=server_account,
            **licensing.created_fields(),
        )

    def _authenticate_and_cleanup() -> None:
        try:
            service_instance.authenticate(cookies, credential)
            service_launch.follow_served_client(service_instance)
        finally:
            if session.retired:
                session.close_service()

    async def run_auth() -> None:
        try:
            baseline = login.snapshot_login_cookies(cookies) if local_server_auth else None
            await asyncio.to_thread(_authenticate_and_cleanup)
            if local_server_auth and store.peek(session_id) is session:
                await asyncio.to_thread(
                    login.save_login_cookies, normalized_service, profile, service_instance.login_cookies, baseline
                )
            if not server_login:
                session.client_auth = True
            bridge.login_status = AuthStatus.AUTHENTICATED
        except (Exception, SystemExit) as e:
            log.exception("Auth failed for session %s", session_id)
            session.auth_error = redact_secrets(str(e))
            bridge.login_status = AuthStatus.FAILED
        finally:
            session.channel.send(status_message(session))
            if store.peek(session_id) is not session:
                SessionStore.cleanup_cache_dir(session_cache_tag, cache_root=session_cache_root)

    session.login = asyncio.create_task(run_auth())
    store.track_login(session.login)

    return SessionCreated(
        session_id=session.session_id,
        service=normalized_service,
        status=AuthStatus.AUTHENTICATING,
        **({"auth_only": True} if auth_only else {}),
        server_account=server_account,
        **licensing.created_fields(),
    )


async def create_session(
    data: dict[str, Any],
    request: KeyPolicy | web.Request | None,
    title_id: str,
    profile: str | None,
    pending: PendingCreate,
) -> web.Response:
    return web.json_response(await create_session_payload(data, request, title_id, profile, pending))


async def session_create_handler(data: dict[str, Any], request: web.Request | None = None) -> web.Response:
    """Direct session-create handler kept for unit tests."""
    from downstream.downloader.core.api.session_store import get_session_store, refuse_while_draining

    refuse_while_draining()
    if not isinstance(data, dict):
        raise APIError(APIErrorCode.INVALID_INPUT, "Missing required parameter: service")
    session_id = new_session_id(data)
    service_tag = data.get("service")
    title_id = data.get("title_id")
    profile = http.client_profile(data)
    auth_only = data.get("auth_only", False)

    if not isinstance(service_tag, str) or not service_tag.strip():
        raise APIError(APIErrorCode.INVALID_INPUT, "Missing required parameter: service")
    if not isinstance(auth_only, bool):
        raise APIError(APIErrorCode.INVALID_INPUT, "auth_only must be a boolean")
    if auth_only:
        if title_id is not None and (not isinstance(title_id, str) or title_id.strip()):
            raise APIError(APIErrorCode.INVALID_INPUT, "auth_only sessions must not provide title_id")
        title_id = AUTH_ONLY_TITLE
    elif not isinstance(title_id, str) or not title_id.strip():
        raise APIError(APIErrorCode.INVALID_INPUT, "Missing required parameter: title_id")

    normalized_service = auth_policy.validate_service(service_tag, request)
    if not normalized_service:
        service_options.request_locale(data)
        raise APIError(
            APIErrorCode.INVALID_SERVICE,
            f"Invalid or unavailable service: {service_tag}",
            details={"service": service_tag},
        )
    service_options.request_locale(data, service_options.loaded_service_locale_option_names(normalized_service, data))

    try:
        address = request.remote if request else None
        pending = PendingCreate(
            session_id, normalized_service, auth_policy.caller_key(request), address, "session_id" in data
        )
        async with get_session_store().creating(pending):
            return await create_session(data, request, title_id, profile, pending)
    except APIError:
        raise
    except (Exception, SystemExit) as e:
        log.exception("Error creating session")
        debug_mode = request.app.get("debug_api", False) if request else False
        return handle_api_exception(
            e,
            context={
                "operation": "session_create",
                "service": service_tag,
                **({"auth_only": True} if auth_only else {"title_id": title_id}),
            },
            debug_mode=debug_mode,
        )


@api_handler
@categorized
async def session_create(request: web.Request) -> web.Response:
    """HTTP adapter for ``POST /api/session/create``."""
    from downstream.downloader.core.api.session_store import refuse_while_draining

    refuse_while_draining()
    data = await json_body(request, http.MAX_LOGIN_BODY_BYTES)
    service = data.get("service")
    auth_only = data.get("auth_only", False)
    title_id = data.get("title_id")
    if not isinstance(service, str) or not service.strip():
        raise APIError(APIErrorCode.INVALID_INPUT, "Missing required parameter: service")
    if not isinstance(auth_only, bool):
        raise APIError(APIErrorCode.INVALID_INPUT, "auth_only must be a boolean")
    if auth_only:
        if title_id is not None and (not isinstance(title_id, str) or title_id.strip()):
            raise APIError(APIErrorCode.INVALID_INPUT, "auth_only sessions must not provide title_id")
        title_id = None
    elif not isinstance(title_id, str) or not title_id.strip():
        raise APIError(APIErrorCode.INVALID_INPUT, "Missing required parameter: title_id")
    created = await request_engine(request).auth.create_session(
        service,
        title_id=title_id,
        auth_only=auth_only,
        options=data,
        policy=auth_policy.request_policy(request),
    )
    return web.json_response(created.to_dict())


async def session_titles_handler(session_id: str, request: web.Request | None = None) -> web.Response:
    """Get titles for the authenticated remote session."""
    session = await get_validated_session(session_id, request)
    refuse_sign_in_only(session)
    require_authenticated(session)

    try:
        service_instance = session.service_instance
        async with session.work():
            try:
                titles = await asyncio.to_thread(service_instance.get_titles)
            finally:
                session.touch()
            session.titles = titles

            titles_list = service_options.listed_titles(titles)
            serialized_titles = []
            for t in titles_list:
                tid = str(t.id) if hasattr(t, "id") else str(id(t))
                session.title_map[tid] = t
                serialized_titles.append(serialize_title(t, service_instance))
        SessionStore.publish_update(session)

        reply = TitlesReply(session_id=session_id, titles=serialized_titles)
        if collection := serialize_music(titles):
            reply["collection"] = collection
        return web.json_response(reply)
    except (Exception, SystemExit) as e:
        log.exception("Error getting titles")
        debug_mode = request.app.get("debug_api", False) if request else False
        return handle_api_exception(
            e,
            context={"operation": "session_titles", "session_id": session_id},
            debug_mode=debug_mode,
        )


@api_handler
@heartbeat
@categorized
async def session_titles(request: web.Request) -> web.Response:
    """HTTP adapter for ``GET /api/session/{session_id}/titles``."""
    return await session_titles_handler(request.match_info["session_id"], request)


async def session_tracks_handler(
    data: TracksRequest, session_id: str, request: web.Request | None = None
) -> web.Response:
    """Get tracks and chapters for a specific title in the remote session."""
    session = await get_validated_session(session_id, request)
    refuse_sign_in_only(session)
    require_authenticated(session)

    title_id = data.get("title_id")
    if not title_id:
        raise APIError(APIErrorCode.INVALID_INPUT, "Missing required parameter: title_id")

    title = session.title_map.get(str(title_id))
    if not title:
        raise APIError(
            APIErrorCode.INVALID_INPUT,
            f"Title not found in session: {title_id}",
            details={"available_titles": list(session.title_map.keys())},
        )

    session.current_title_id = str(title_id)
    SessionStore.publish_update(session)

    try:
        service_instance = session.service_instance
        async with session.work():
            session.mark_title_active(str(title_id), title)
            try:
                tracks = await asyncio.to_thread(service_launch.followed_tracks, service_instance, title)
            finally:
                session.touch()

            service_launch.refuse_missing_plugins(session, tracks)
            session.add_tracks(str(title_id), tracks)
            SessionStore.publish_update(session)

            try:
                chapters = await asyncio.to_thread(service_instance.get_chapters, title)
                session.chapters_by_title[str(title_id)] = chapters if chapters else []
            except (Exception, SystemExit) as e:
                log.debug("get_chapters failed for title %s: %s", title_id, e)
                session.chapters_by_title[str(title_id)] = []

            snapshot = await asyncio.to_thread(capture, tracks, config.serve.get("compression_level", 1))
            session_headers, session_cookies = client_session_auth(session)
            kind = reported_client(service_instance)
            session.title_cdm_clients[str(title_id)] = kind

        policy = session_policy(session, request)
        candidates = await asyncio.to_thread(
            server_keys.server_drm_candidates,
            session.service_tag,
            policy,
            "",
            [*tracks.videos, *tracks.audio],
            server_keys.loaded_cdm_system(session),
            kind,
        )
        server_cdm_type = candidates[0] if candidates else "playready"

        session_fields = TracksReply(
            session_headers=session_headers,
            session_cookies=cookie_values(session_cookies),
            session_cookie_jar=session_cookies,
            server_cdm_type=server_cdm_type,
            sample_decrypt_tracks=[
                str(t.id) for t in [*tracks.videos, *tracks.audio] if service_instance.decrypts_samples(t)
            ],
            fairplay_bridge=service_instance.fairplay_bridge() is not None,
            license_first=service_instance.LICENSE_FIRST,
        )
        if kind:
            session_fields["cdm_client"] = kind

        reply = await asyncio.to_thread(
            serialize_tracks_reply,
            title,
            tracks,
            session.chapters_by_title.get(str(title_id), []),
            service_instance,
            lambda d: scrub_track_data(d, session),
        )
        return web.json_response({**reply, **snapshot, **session_fields})
    except APIError:
        raise
    except (Exception, SystemExit) as e:
        log.exception(f"Error getting tracks for title {sanitize_log(title_id)}")
        debug_mode = request.app.get("debug_api", False) if request else False
        return handle_api_exception(
            e,
            context={"operation": "session_tracks", "session_id": session_id, "title_id": title_id},
            debug_mode=debug_mode,
        )


@api_handler
@heartbeat
@categorized
async def session_tracks(request: web.Request) -> web.Response:
    """HTTP adapter for ``POST /api/session/{session_id}/tracks``."""
    session_id = request.match_info["session_id"]
    data = await json_body(request)
    return await session_tracks_handler(data, session_id, request)


async def session_segments_handler(
    data: dict[str, Any], session_id: str, request: web.Request | None = None
) -> web.Response:
    """Get segment URLs for selected tracks."""
    session = await get_validated_session(session_id, request)
    require_authenticated(session)

    track_ids = data.get("track_ids", [])
    if not track_ids:
        raise APIError(APIErrorCode.INVALID_INPUT, "Missing required parameter: track_ids")
    if not isinstance(track_ids, list) or not all(isinstance(t, str) for t in track_ids):
        raise APIError(APIErrorCode.INVALID_INPUT, "track_ids must be an array of strings")

    try:
        result: dict[str, Any] = {}
        tracks = {}
        for track_id in track_ids:
            track = session.tracks.get(track_id)
            if not track:
                raise APIError(
                    APIErrorCode.TRACK_NOT_FOUND,
                    f"Track not found in session: {track_id}",
                    details={"track_id": track_id, "session_id": session_id},
                )
            tracks[track_id] = track

        async with session.work():
            urls = await asyncio.to_thread(lambda: {track_id: served_url(t) for track_id, t in tracks.items()})
            headers, cookies = client_session_auth(session)

        for track_id, track in tracks.items():
            descriptor_name = track.descriptor.name if hasattr(track.descriptor, "name") else str(track.descriptor)
            track_info: dict[str, Any] = {
                "descriptor": descriptor_name,
                "url": urls[track_id],
                "drm": serialize_drm(track.drm) if hasattr(track, "drm") and track.drm else None,
                "headers": headers,
                "cookies": cookie_values(cookies),
                "cookie_jar": cookies,
                "data": scrub_track_data(serialize_track_data(track), session) or {},
            }
            result[track_id] = track_info

        return web.json_response({"tracks": result})
    except APIError:
        raise
    except (Exception, SystemExit) as e:
        log.exception("Error resolving segments")
        debug_mode = request.app.get("debug_api", False) if request else False
        return handle_api_exception(
            e,
            context={"operation": "session_segments", "session_id": session_id},
            debug_mode=debug_mode,
        )


@api_handler
@heartbeat
@categorized
async def session_segments(request: web.Request) -> web.Response:
    """HTTP adapter for ``POST /api/session/{session_id}/segments``."""
    session_id = request.match_info["session_id"]
    data = await json_body(request)
    return await session_segments_handler(data, session_id, request)


async def session_segment_filter_handler(
    data: SegmentFilterRequest, session_id: str, request: web.Request | None = None
) -> web.Response:
    """Run the service's HLS ``OnSegmentFilter`` for one track and return the unwanted segment URIs."""
    session = await get_validated_session(session_id, request)
    require_authenticated(session)

    track_id = data.get("track_id")
    if not track_id:
        raise APIError(APIErrorCode.INVALID_INPUT, "Missing required parameter: track_id")

    track = session.tracks.get(track_id)
    if not track:
        raise APIError(
            APIErrorCode.TRACK_NOT_FOUND,
            f"Track not found in session: {track_id}",
            details={"track_id": track_id, "session_id": session_id},
        )

    segment_filter = getattr(track, "OnSegmentFilter", None)
    if not callable(segment_filter) or not getattr(track, "url", None):
        return web.json_response(SegmentFilterReply(unwanted=None))

    def unwanted_segments() -> list[str]:
        import m3u8

        playlist = m3u8.loads(track.playlist_text(session.service_instance.session), uri=str(track.url))
        return [segment.absolute_uri for segment in playlist.segments if segment_filter(segment)]

    async with session.work():
        try:
            unwanted = await asyncio.to_thread(unwanted_segments)
        except (Exception, SystemExit):
            log.exception(f"Error running the segment filter for track {sanitize_log(str(track_id))}")
            raise APIError(APIErrorCode.SERVICE_ERROR, "Could not run the segment filter for this track") from None

    return web.json_response(SegmentFilterReply(unwanted=unwanted))


@api_handler
@categorized
async def session_segment_filter(request: web.Request) -> web.Response:
    """HTTP adapter for ``POST /api/session/{session_id}/segment-filter``."""
    session_id = request.match_info["session_id"]
    data = await json_body(request)
    return await session_segment_filter_handler(data, session_id, request)


async def session_prompt_get_handler(session_id: str, request: web.Request | None = None) -> web.Response:
    """Direct prompt-get handler kept for unit tests."""
    session = await get_validated_session(session_id, request, needs_channel=False)
    bridge = session.input_bridge

    def respond(reply: PromptReply) -> web.Response:
        if bridge and (observation := bridge.get_authentication_observation()) is not None:
            reply["authentication"] = observation.to_dict()
        return web.json_response(reply)

    if bridge and (cdm_ask := bridge.get_pending_cdm_ask()) and cdm_ask.cdm_call is not None:
        return respond(
            PromptReply(
                status=AuthStatus.PENDING_INPUT,
                prompt=bridge.get_pending_prompt(),
                cdm_call=cdm_ask.cdm_call,
                ask_id=cdm_ask.id,
            )
        )

    if session.auth_status == AuthStatus.AUTHENTICATED:
        reply = PromptReply(status=AuthStatus.AUTHENTICATED)
        if bridge and (approval := relay_pool.serialize_approval(bridge.get_pending_approval())) is not None:
            reply["approval"] = approval
        return respond(reply)

    if session.auth_status == AuthStatus.FAILED:
        return respond(PromptReply(status=AuthStatus.FAILED, error=session.auth_error or "unknown error"))

    if bridge and (ask := bridge.get_pending_ask()) and ask.prompt:
        reply = PromptReply(status=AuthStatus.PENDING_INPUT, prompt=ask.prompt, ask_id=ask.id)
        if ask.qr:
            reply["qr"] = ask.qr
        return respond(reply)

    reply = PromptReply(status=AuthStatus.AUTHENTICATING)
    if bridge and (approval := relay_pool.serialize_approval(bridge.get_pending_approval())) is not None:
        reply["approval"] = approval
    return respond(reply)


@api_handler
@categorized
async def session_prompt_get(request: web.Request) -> web.Response:
    """HTTP adapter for ``GET /api/session/{session_id}/prompt``."""
    session_id = request.match_info["session_id"]
    prompt = await request_engine(request).auth.get_prompt(session_id, policy=auth_policy.request_policy(request))
    return web.json_response(prompt.to_dict())


async def session_prompt_post_handler(
    data: PromptAnswer, session_id: str, request: web.Request | None = None
) -> web.Response:
    """Direct prompt-post handler kept for unit tests."""
    session = await get_validated_session(session_id, request, needs_channel=False)

    response_text = data.get("response")
    if response_text is None:
        raise APIError(APIErrorCode.INVALID_INPUT, "Missing required field: response")
    ask_id = data.get("ask_id")
    if ask_id is not None and not isinstance(ask_id, str):
        raise APIError(APIErrorCode.INVALID_INPUT, "ask_id must be a string")

    bridge = session.input_bridge
    if bridge is None or bridge.status != AuthStatus.PENDING_INPUT:
        raise APIError(APIErrorCode.INVALID_INPUT, "No prompt pending for this session")

    if not bridge.submit_response(str(response_text), ask_id):
        raise APIError(APIErrorCode.INVALID_INPUT, "No prompt pending for this session")
    return web.json_response({"status": "accepted"})


@api_handler
@categorized
async def session_prompt_submit(request: web.Request) -> web.Response:
    """HTTP adapter for ``POST /api/session/{session_id}/prompt``."""
    session_id = request.match_info["session_id"]
    data = await json_body(request)
    raw_response = data.get("response")
    await request_engine(request).auth.submit_prompt(
        session_id,
        None if raw_response is None else str(raw_response),
        ask_id=data.get("ask_id"),
        policy=auth_policy.request_policy(request),
    )
    return web.json_response({"status": "accepted"})


async def session_info_handler(session_id: str, request: web.Request | None = None) -> web.Response:
    """Make sure that the remote session is valid, and get the remote session info."""
    session = await get_validated_session(session_id, request, needs_channel=False)
    return web.json_response(
        SessionInfo(
            session_id=session.session_id,
            service=session.service_tag,
            **({"auth_only": True} if session.auth_only else {}),
            valid=True,
            track_count=len(session.tracks),
            title_count=len(session.title_map),
        )
    )


@api_handler
async def session_info(request: web.Request) -> web.Response:
    """HTTP adapter for ``GET /api/session/{session_id}``."""
    return await session_info_handler(request.match_info["session_id"], request)


async def session_delete_handler(session_id: str, request: web.Request | None = None) -> web.Response:
    """Direct session-delete handler kept for unit tests."""
    from downstream.downloader.core.api.session_store import get_session_store

    store = get_session_store()
    ended = store.end_pending(session_id, auth_policy.caller_key(request), request.remote if request else None)
    if ended and store.peek(session_id) is None:
        return web.json_response(SessionClosed(status="ok"))
    session = await get_validated_session(session_id, request, needs_channel=False)

    session.end()
    cache_tag = session.cache_tag
    cache_data = (
        request_cache.collect_cache_files(cache_tag, cache_root=session.cache_root)
        if cache_tag and client_owns_login(session)
        else {}
    )

    await store.delete(session_id)

    response = SessionClosed(status="ok")
    if cache_data:
        response["cache"] = cache_data
    return web.json_response(response)


@api_handler
async def session_delete(request: web.Request) -> web.Response:
    """HTTP adapter for ``DELETE /api/session/{session_id}``."""
    session_id = request.match_info["session_id"]
    cache_data = await request_engine(request).auth.close_session(
        session_id, policy=auth_policy.request_policy(request)
    )
    reply: dict[str, Any] = {"status": "ok"}
    if cache_data:
        reply["cache"] = cache_data
    return web.json_response(reply)


async def session_channel_handler(session_id: str, request: web.Request) -> web.StreamResponse:
    """Attach the caller's session channel, which carries the messages the server starts for the remote session."""
    from downstream.downloader.core.api.session_store import get_session_store

    session = await get_validated_session(session_id, request, needs_channel=False)
    ws = web.WebSocketResponse(heartbeat=HEARTBEAT)
    await ws.prepare(request)
    await session.channel.serve(ws, session, _since(request), get_session_store().draining)
    return ws


@api_handler
async def session_channel(request: web.Request) -> web.StreamResponse:
    """HTTP adapter for ``GET /api/session/{session_id}/channel``."""
    return await session_channel_handler(request.match_info["session_id"], request)


async def tunnel_handler(request: web.Request) -> web.StreamResponse:
    """Open a ``--local-proxy`` tunnel, or reattach to the caller's tunnel named by ``?id=``."""
    owner = http.request_secret_key(request)
    client = auth_policy.shared_key_client(request)
    tunnel_id = request.query.get("id")
    active = TUNNELS.get(tunnel_id) if tunnel_id else None
    if tunnel_id and (not active or active.owner != owner or active.client != client):
        raise APIError(APIErrorCode.NOT_FOUND, "No open tunnel has this id.")
    if not active and sum(t.owner == owner and t.client == client for t in TUNNELS.values()) >= MAX_TUNNELS:
        raise APIError(APIErrorCode.RATE_LIMITED, f"An API key can have {MAX_TUNNELS} tunnels open at once.")
    ws = web.WebSocketResponse(heartbeat=HEARTBEAT, max_msg_size=MAX_MESSAGE)
    await ws.prepare(request)
    if not active:
        active = Tunnel(owner, client)
        await active.start()
    await active.serve(ws)
    return ws


@api_handler
async def tunnel(request: web.Request) -> web.StreamResponse:
    """HTTP adapter for ``GET /api/tunnel``."""
    return await tunnel_handler(request)


async def tunnel_check_handler(request: web.Request) -> web.Response:
    """Look up the exit IP through the caller's tunnel ``?id=``."""
    import requests

    from downstream.downloader.core.utils.ip_info import verify_proxy_exit

    proxy = tunnel_proxy(request.query.get("id", ""), http.request_secret_key(request))
    if not proxy:
        raise APIError(APIErrorCode.NOT_FOUND, "No open tunnel has this id.")
    with requests.Session() as session:
        session.proxies = {"all": proxy}
        session.trust_env = False
        started = time.perf_counter()
        try:
            info = await asyncio.to_thread(verify_proxy_exit, session)
        except ConnectionError as e:
            raise APIError(APIErrorCode.INVALID_PROXY, str(e), http_status=424) from e
    if not info:
        raise APIError(
            APIErrorCode.INVALID_PROXY,
            "The server could not look up an IP address through the tunnel.",
            http_status=424,
        )
    ms = round((time.perf_counter() - started) * 1000)
    return web.json_response({"ip": info.get("ip"), "country": info.get("country"), "ms": ms})


@api_handler
async def tunnel_check(request: web.Request) -> web.Response:
    """HTTP adapter for ``GET /api/tunnel/check``."""
    return await tunnel_check_handler(request)
