"""HTTP adapters for remote session DRM licensing, sample decryption, key reporting, and playback release."""

from __future__ import annotations

import asyncio
import base64
import logging
import re
import uuid
from functools import partial
from typing import Any, get_args

from aiohttp import web

from downstream.downloader.core.api import auth_policy, server_keys, session_handlers
from downstream.downloader.core.api.errors import APIError, handle_api_exception
from downstream.downloader.core.api.http import api_handler, categorized, heartbeat, json_body
from downstream.downloader.core.api.key_policy import KeyPolicy
from downstream.downloader.core.api.progress import track_log_label
from downstream.downloader.core.api.sanitize import sanitize_log
from downstream.downloader.core.drm import (
    cbcs,
    custom_drm,
    device_licensed,
    real_kids,
    track_needs_decode_check,
    whole_file_cipher,
)
from downstream.downloader.core.drm.discovery import ensure_track_drm
from downstream.downloader.core.remote_protocol import (
    APIErrorCode,
    BadKeyReport,
    LicenseReply,
    LicenseRequest,
    PlaybackRelease,
    TrackKeys,
)
from downstream.downloader.core.title_source import PlaybackOutcome, service_licence
from downstream.downloader.core.utilities import call_licence, declared_kwargs
from downstream.downloader.core.utils.redact import redact_all

log = logging.getLogger("api")
_pending_vault_pushes: set[asyncio.Future[Any]] = set()


def handle_proxy_license(
    service: Any,
    title: Any,
    track: Any,
    challenge_b64: str | None,
    drm_type: str,
    certificate: bool = False,
    pssh_b64: str | None = None,
) -> web.Response:
    """Forward a client CDM challenge to the service license endpoint, or to its certificate hook with ``certificate``."""
    if not challenge_b64:
        raise APIError(APIErrorCode.INVALID_INPUT, "Missing required parameter: challenge")
    try:
        challenge_bytes = base64.b64decode(challenge_b64)
    except (TypeError, ValueError):
        raise APIError(APIErrorCode.INVALID_INPUT, "challenge is not base64") from None

    if drm_type not in ("widevine", "playready"):
        raise APIError(
            APIErrorCode.INVALID_PARAMETERS,
            f"Unsupported DRM type: {drm_type}",
            details={"drm_type": drm_type, "supported": ["widevine", "playready"]},
        )

    try:
        if drm_type == "widevine" and certificate:
            license_blob = service.get_widevine_service_certificate(
                **declared_kwargs(
                    service.get_widevine_service_certificate,
                    {"challenge": challenge_bytes, "title": title, "track": track},
                )
            )
        else:
            challenge: bytes | str
            relayed: dict[str, Any]
            if drm_type == "widevine":
                from pywidevine.pssh import PSSH

                challenge = challenge_bytes
                relayed = {"pssh": PSSH(pssh_b64)} if pssh_b64 else {}
            else:
                challenge = challenge_bytes.decode("utf-8", errors="replace")
                relayed = {"pssh_b64": pssh_b64} if pssh_b64 else {}
            licence = partial(service_licence, service, drm_type, title=title, track=track)
            license_blob = call_licence(licence, challenge, **relayed)
    except APIError:
        raise
    except (Exception, SystemExit) as exc:
        log.exception(f"{sanitize_log(drm_type)} licence request failed for the proxied challenge")
        raise APIError(APIErrorCode.SERVICE_ERROR, f"Licence request failed: {exc}") from None

    if license_blob is None:
        return web.json_response(LicenseReply(license=None))
    if isinstance(license_blob, str):
        license_blob = base64.b64decode(license_blob) if drm_type == "widevine" else license_blob.encode("utf-8")

    return web.json_response(LicenseReply(license=base64.b64encode(license_blob).decode("ascii")))


async def session_samples_handler(
    session_id: str, track_id: str, entry: str, frame: bytes, policy: KeyPolicy | None = None
) -> web.Response:
    """Run the service's sample decrypter for one `stsd` entry of a track that `decrypts_samples` names."""
    session = await session_handlers.get_validated_session(session_id, policy)
    session_handlers.require_authenticated(session)

    index = int(entry) if entry.isascii() and entry.isdigit() else 0
    if not track_id or index < 1:
        raise APIError(APIErrorCode.INVALID_INPUT, "Required: track_id, and entry as a 1-based stsd index")
    track = session.tracks.get(track_id)
    if not track:
        raise APIError(
            APIErrorCode.TRACK_NOT_FOUND,
            f"Track not found in session: {track_id}",
            details={"track_id": track_id, "session_id": session_id},
        )
    service = session.service_instance
    eff_policy = policy if policy is not None else KeyPolicy.of(None)
    if not eff_policy.allows("server_cdm", session.service_tag):
        raise APIError(
            APIErrorCode.FORBIDDEN, f"This API key may not decrypt {session.service_tag} samples on the server"
        )

    def run() -> web.Response:
        if not service.decrypts_samples(track):
            raise APIError(APIErrorCode.INVALID_INPUT, f"The service does not decrypt the samples of track {track_id}")
        decrypter = service.get_sample_decrypter(track, index)
        if isinstance(decrypter, (bytes, bytearray)):
            return web.json_response({"key": bytes(decrypter).hex()})
        if not frame:
            return web.json_response({"decrypter": True})
        try:
            samples = cbcs.unpack_samples(frame)
        except ValueError as e:
            raise APIError(APIErrorCode.INVALID_INPUT, str(e)) from None
        return web.Response(body=cbcs.pack_samples(decrypter(samples)), content_type="application/octet-stream")

    try:
        async with session.work():
            return await asyncio.to_thread(run)
    except APIError:
        raise
    except (Exception, SystemExit):
        log.exception(f"Error decrypting samples for track {sanitize_log(str(track_id))}")
        raise APIError(APIErrorCode.SERVICE_ERROR, "Could not decrypt the samples of this track") from None


@api_handler
async def session_samples(request: web.Request) -> web.Response:
    """HTTP adapter for ``POST /api/session/{session_id}/samples``."""
    frame = await request.clone(client_max_size=2 * cbcs.SAMPLE_BATCH_BYTES).read()
    return await session_samples_handler(
        request.match_info["session_id"],
        request.query.get("track_id", ""),
        request.query.get("entry", ""),
        frame,
        auth_policy.request_policy(request),
    )


def license_response(data: LicenseRequest, session: Any, session_id: str, policy: KeyPolicy | None) -> web.Response:
    """The licence response for :func:`session_license_handler`, made on a worker thread."""
    track_id = data.get("track_id")
    track_ids = data.get("track_ids")
    challenge_b64 = data.get("challenge")
    drm_type = data.get("drm_type", "widevine")
    mode = data.get("mode", "proxy")

    licensing = session.licensing
    vault_only = licensing.vault_only
    eff_policy = policy if policy is not None else KeyPolicy.of(None)
    if mode == "server_cdm" and not (
        licensing.server_vault if vault_only else eff_policy.allows("server_cdm", session.service_tag)
    ):
        raise APIError(
            APIErrorCode.FORBIDDEN,
            "Server CDM licensing is not enabled for this API key on this service",
        )

    if mode == "server_cdm" and track_ids:
        for tid in track_ids:
            if tid in session.tracks:
                session.mark_track_active(tid)
        batch = server_keys.resolve_batch(
            session, track_ids, drm_type, session_handlers.session_policy(session, policy)
        )
        response = LicenseReply(keys=batch.keys)
        if batch.clear_tracks:
            response["clear_tracks"] = batch.clear_tracks
        if batch.file_keys:
            response["file_keys"] = batch.file_keys
        if batch.vault_keys:
            response["vault_keys"] = batch.vault_keys
        if batch.drm_type:
            response["drm_type"] = batch.drm_type
        if batch.drm_types:
            response["drm_types"] = batch.drm_types
        if batch.capped_tracks:
            response["capped_tracks"] = batch.capped_tracks
        if batch.bridge_kids:
            response["bridge_kids"] = batch.bridge_kids
        return web.json_response(response)

    if not track_id:
        raise APIError(APIErrorCode.INVALID_INPUT, "Missing required parameter: track_id")

    track = session.tracks.get(track_id)
    if not track:
        raise APIError(
            APIErrorCode.TRACK_NOT_FOUND,
            f"Track not found in session: {track_id}",
            details={"track_id": track_id, "session_id": session_id},
        )

    try:
        session.mark_track_active(track_id)
        title = server_keys.find_title_for_track(track_id, session)
        service = session.service_instance

        custom = custom_drm(track)
        if device_licensed(custom) and mode == "server_cdm":
            plugin_sources: dict[str, str] = {}
            keys = server_keys.plugin_keys(session, track, custom, plugin_sources)
            return web.json_response(LicenseReply(keys=keys, vault_keys=list(plugin_sources)))

        cipher = whole_file_cipher(track)
        if cipher is not None and (mode == "server_cdm" or cipher.key is not None):
            if vault_only and cipher.key is None:
                raise APIError(
                    APIErrorCode.FORBIDDEN, "Server licensing is not enabled for this session on this service"
                )
            try:
                key = cipher.content_key().hex()
            except Exception as e:
                raise APIError(
                    APIErrorCode.SERVICE_ERROR, redact_all(str(e)) or "Could not license the track"
                ) from None
            return web.json_response(LicenseReply(file_keys={track_id: key}))

        pssh_b64 = data.get("pssh")
        if pssh_b64 or mode == "server_cdm":
            ensure_track_drm(track, getattr(service, "session", None), bridge=service.fairplay_bridge() is not None)

        if mode == "server_cdm":
            pinned_policy = session_handlers.session_policy(session, policy)
            track_client = server_keys._session_track_cdm_client(session, track)
            candidates = server_keys.licence_candidates(
                session, pinned_policy, drm_type, track, cdm_client=track_client
            )
            picked = server_keys.pick_server_pssh(track, candidates)
            if not picked:
                raise APIError(
                    APIErrorCode.INVALID_INPUT,
                    f"No PSSH on track {track_log_label(track)} for {', '.join(candidates) or 'any CDM'}",
                )
            server_drm_type, server_pssh = picked
            asked_kid = server_keys.client_track_kid(data.get("kid"), track)
            if pssh_b64 and server_drm_type != drm_type:
                log.info(
                    f"Client asked for {sanitize_log(drm_type)} on track {track_log_label(track)}, "
                    f"licensing with the server's {server_drm_type} CDM"
                )
                pssh_b64 = None
            if pssh_b64:
                server_keys.require_track_pssh(track, pssh_b64, drm_type)
                if drm_type == "playready":
                    track.pr_pssh = pssh_b64
            key_sources: dict[str, str] = {}
            keys = server_keys.handle_single_server_cdm(
                service,
                title,
                track,
                pssh_b64 or server_pssh,
                server_drm_type,
                pinned_policy,
                key_sources,
                server_keys.live_licence_refusal(session, track),
                vault_only=vault_only,
                track_kid=asked_kid,
                cdm_client=track_client,
            )
            log.info(f"Server CDM resolved {len(keys)} key(s) for track {track_log_label(track)}")
            server_keys.note_served_keys(session, keys, key_sources)
            return web.json_response(LicenseReply(keys=keys, vault_keys=list(key_sources), drm_type=server_drm_type))

        if pssh_b64 and not track.drm and service.fairplay_bridge():
            raise APIError(
                APIErrorCode.DRM_ERROR,
                f"The server read no key ID of track {track_log_label(track)} for the FairPlay bridge",
            )
        if pssh_b64:
            try:
                server_keys.require_track_pssh(track, pssh_b64, drm_type)
                if drm_type == "playready":
                    track.pr_pssh = pssh_b64
            except APIError as e:
                log.debug(f"Relaying track {track_log_label(track)} without the client PSSH: {e.message}")
                pssh_b64 = None

        certificate = data.get("is_certificate") is True

        def refuse_lent_device() -> None:
            if session.licensing.server_device and not certificate:
                denied = server_keys.live_licence_refusal(session, track)
                if denied:
                    raise denied

        refuse_lent_device()
        try:
            return handle_proxy_license(
                service, title, track, challenge_b64, drm_type, certificate=certificate, pssh_b64=pssh_b64
            )
        finally:
            refuse_lent_device()  # the service can take the server's device while it makes the licence
    except APIError:
        raise
    except SystemExit:
        raise APIError(APIErrorCode.SERVICE_ERROR, "Service exited during license request") from None
    except Exception as e:
        log.exception(f"Error proxying license for track {sanitize_log(track_id)}")
        debug_mode = policy.debug_api if policy is not None else False
        return handle_api_exception(
            e,
            context={
                "operation": "session_license",
                "session_id": session_id,
                "track_id": track_id,
                "drm_type": drm_type,
            },
            debug_mode=debug_mode,
        )


async def session_license_handler(
    data: LicenseRequest, session_id: str, policy: KeyPolicy | None = None
) -> web.Response:
    """Do the DRM licensing in proxy or server_cdm mode."""
    session = await session_handlers.get_validated_session(session_id, policy)
    session_handlers.require_authenticated(session)

    async with session.work():
        return await asyncio.to_thread(license_response, data, session, session_id, policy)


@api_handler
@heartbeat
@categorized
async def session_license(request: web.Request) -> web.Response:
    """HTTP adapter for ``POST /api/session/{session_id}/license``."""
    session_id = request.match_info["session_id"]
    data = await json_body(request)
    return await session_license_handler(data, session_id, auth_policy.request_policy(request))


async def session_bad_key_handler(data: BadKeyReport, session_id: str, policy: KeyPolicy | None = None) -> web.Response:
    """Flag a server-vault content key the client proved wrong, so the next licence reaches the CDM."""
    session = await session_handlers.get_validated_session(session_id, policy)
    session_handlers.require_authenticated(session)

    kid = str(data.get("kid") or "").replace("-", "").lower()
    key = str(data.get("key") or "").lower()
    async with session.work():
        served = session.served_keys.get(kid)
    served_key, source = served if served is not None else ("", "")
    if not key or served_key.lower() != key:
        log.warning(f"Session {sanitize_log(session_id[:12])} reported a bad content key it was never served: {kid}")
        raise APIError(APIErrorCode.INVALID_INPUT, "This session was not served that KID:KEY pair")
    if source == "cdm":
        log.warning(f"Session {sanitize_log(session_id[:12])} reported a CDM key as bad, not flagged: {kid}")
        return web.json_response({"flagged": False})

    service_name = session.service_instance.__class__.__name__
    vaults = server_keys.load_server_vaults(service_name)
    kid_uuid = uuid.UUID(hex=kid)

    def _flag_and_close() -> None:
        try:
            vaults.flag_served(kid_uuid, served_key, source)
        finally:
            vaults.close()

    await asyncio.to_thread(_flag_and_close)
    server_keys.CACHED_PAIRS.discard((service_name, kid, served_key))
    async with session.lock:
        if session.served_keys.get(kid) is served:
            session.served_keys.pop(kid, None)
    log.warning(
        f"Client proved {kid}:{served_key} from vault {sanitize_log(source)} wrong, flagged in the server vaults"
    )
    return web.json_response({"flagged": True})


@api_handler
async def session_bad_key(request: web.Request) -> web.Response:
    """HTTP adapter for ``POST /api/session/{session_id}/bad-key``."""
    session_id = request.match_info["session_id"]
    data = await json_body(request)
    return await session_bad_key_handler(data, session_id, auth_policy.request_policy(request))


async def session_release_handler(
    data: PlaybackRelease, session_id: str, policy: KeyPolicy | None = None
) -> web.Response:
    """Have the service of a remote session release the playback of a title the client ended."""
    session = await session_handlers.get_validated_session(session_id, policy)
    session_handlers.require_authenticated(session)

    outcome = data.get("outcome")
    if outcome not in get_args(PlaybackOutcome):
        raise APIError(APIErrorCode.INVALID_INPUT, "outcome must be completed, cancelled or failed")
    title_id = str(data.get("title_id") or "")
    title = session.title_map.get(title_id)
    if not title:
        raise APIError(APIErrorCode.INVALID_INPUT, f"Title not found in session: {title_id}")

    async with session.work():
        try:
            await asyncio.to_thread(session.service_instance.release_playback, title, outcome)
        except (Exception, SystemExit) as e:
            log.warning(f"The service could not release the playback of {sanitize_log(title_id)}: {redact_all(str(e))}")
            return web.json_response({"released": False})
        else:
            session.clear_active_title(title_id)
        finally:
            session.touch()
    return web.json_response({"released": True})


@api_handler
async def session_release(request: web.Request) -> web.Response:
    """HTTP adapter for ``POST /api/session/{session_id}/release``."""
    session_id = request.match_info["session_id"]
    data = await json_body(request)
    return await session_release_handler(data, session_id, auth_policy.request_policy(request))


async def session_keys_handler(data: TrackKeys, session_id: str, policy: KeyPolicy | None = None) -> web.Response:
    """Store the content keys a client proved on a track of this remote session in the server vaults."""
    session = await session_handlers.get_validated_session(session_id, policy)
    session_handlers.require_authenticated(session)

    track_id, posted = data.get("track_id"), data.get("keys")
    pairs = {
        str(kid).replace("-", "").lower(): key.lower()
        for kid, key in (posted.items() if isinstance(posted, dict) else ())
        if isinstance(key, str) and re.fullmatch(r"[0-9a-fA-F]{32}", key)
    }
    if not pairs:
        return web.json_response({})
    service = session.service_instance
    track = session.tracks.get(track_id) if isinstance(track_id, str) else None

    def named_kids() -> set[str]:
        if track is not None:
            ensure_track_drm(track, getattr(service, "session", None), bridge=service.fairplay_bridge() is not None)
        return {kid.hex for t in list(session.tracks.values()) for drm in t.drm or [] for kid in real_kids(drm)}

    def store(named: set[str], served_keys: dict[str, tuple[str, str]]) -> tuple[Any, dict[Any, str]]:
        vaults = server_keys.load_server_vaults(service.__class__.__name__)
        try:
            uncached_licence = track_needs_decode_check(track)
            new: dict[Any, str] = {}
            for kid_hex, key in pairs.items():
                served, source = served_keys.get(kid_hex, ("", ""))
                uncached = uncached_licence and source == "cdm"
                if kid_hex not in named or (served.lower() == key and not uncached):
                    continue
                kid = uuid.UUID(hex=kid_hex)
                if not vaults.is_flagged(kid, key) and not vaults.holds(kid):
                    new[kid] = key
            if new and vaults.add_keys(new, local=True):
                log.info(
                    f"Session {sanitize_log(session_id[:12])} sent {len(new)} client content key(s) to the server vaults"
                )
            return vaults, new
        except BaseException:
            vaults.close()
            raise

    try:
        async with session.work():
            named = await asyncio.to_thread(named_kids)
            served_keys = dict(session.served_keys)
        vaults, new = await asyncio.to_thread(store, named, served_keys)
        if new:

            def _push_remote_and_close() -> None:
                try:
                    vaults.add_keys(new, local=False)
                finally:
                    vaults.close()

            future = asyncio.get_running_loop().run_in_executor(None, _push_remote_and_close)
            _pending_vault_pushes.add(future)

            def _on_push_done(done_fut: asyncio.Future[Any]) -> None:
                _pending_vault_pushes.discard(done_fut)
                if done_fut.cancelled():
                    return
                exc = done_fut.exception()
                if exc is not None:
                    log.debug(f"Session {sanitize_log(session_id[:12])} remote vault push failed: {exc!r}")

            future.add_done_callback(_on_push_done)
        else:
            await asyncio.to_thread(vaults.close)
    except (Exception, SystemExit) as e:
        log.debug(f"Session {sanitize_log(session_id[:12])} content keys not stored: {e!r}")
    return web.json_response({})


@api_handler
async def session_keys(request: web.Request) -> web.Response:
    """HTTP adapter for ``POST /api/session/{session_id}/keys``."""
    session_id = request.match_info["session_id"]
    data = await json_body(request)
    return await session_keys_handler(data, session_id, auth_policy.request_policy(request))
