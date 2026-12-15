"""HTTP adapters for health, Service catalogue, search, titles, tracks, profiles, config, maintenance, env,
CDM devices, and the shared-storage marker check."""

from __future__ import annotations

import asyncio
import hmac
import re

from aiohttp import web

from downstream.downloader.core.api import auth_policy, http
from downstream.downloader.core.api.errors import APIError
from downstream.downloader.core.api.http import (
    api_handler,
    categorized,
    json_body,
    request_engine,
)
from downstream.downloader.core.config import config
from downstream.downloader.core.remote_protocol import APIErrorCode

STORAGE_MARKER_NAME = re.compile(r"\.storage-probe-[0-9a-f]{32}")
STORAGE_MARKER_NONCE = re.compile(r"[0-9a-f]{64}")


def require_no_active_downloads(operation: str) -> None:
    """Raise 409 CONFLICT if any job is currently downloading."""
    from downstream.downloader.core.api.download_manager import JobStatus, get_download_manager

    active = [j.job_id for j in get_download_manager().list_jobs() if j.status == JobStatus.DOWNLOADING]
    if active:
        raise APIError(
            APIErrorCode.CONFLICT,
            f"Cannot {operation} while downloads are active",
            details={"active_jobs": active},
        )


@api_handler
async def health(request: web.Request) -> web.Response:
    """HTTP adapter for ``GET /api/health``."""
    info = await request_engine(request).system.health(policy=auth_policy.request_policy(request))
    return web.json_response(info.to_dict())


@api_handler
async def services(request: web.Request) -> web.Response:
    """HTTP adapter for ``GET /api/services``."""
    catalogue = await request_engine(request).catalogue.list_services(
        remote=request.query.get("remote"),
        policy=auth_policy.request_policy(request),
    )
    return web.json_response(catalogue.to_dict())


@api_handler
@categorized
async def search(request: web.Request) -> web.Response:
    """HTTP adapter for ``POST /api/search``."""
    data = await json_body(request, http.MAX_LOGIN_BODY_BYTES)
    result = await request_engine(request).catalogue.search(
        data.get("service") or "",
        data.get("query") or "",
        options=data,
        policy=auth_policy.request_policy(request),
    )
    return web.json_response(result.to_dict())


@api_handler
async def list_titles(request: web.Request) -> web.Response:
    """HTTP adapter for ``POST /api/list-titles``."""
    data = await json_body(request)
    result = await request_engine(request).catalogue.list_titles(
        data.get("service") or "",
        data.get("title_id") or "",
        options=data,
        policy=auth_policy.request_policy(request),
    )
    return web.json_response(result.to_dict())


@api_handler
async def list_tracks(request: web.Request) -> web.Response:
    """HTTP adapter for ``POST /api/list-tracks``."""
    data = await json_body(request)
    raw_wanted = data.get("wanted")
    if raw_wanted is not None and not (
        isinstance(raw_wanted, str)
        or (isinstance(raw_wanted, list) and all(isinstance(item, str) for item in raw_wanted))
    ):
        raise APIError(
            APIErrorCode.INVALID_PARAMETERS,
            "Invalid wanted parameter: must be a string or list of strings",
        )
    result = await request_engine(request).catalogue.list_tracks(
        data.get("service") or "",
        data.get("title_id") or "",
        wanted=raw_wanted,
        options=data,
        policy=auth_policy.request_policy(request),
    )
    return web.json_response(result.to_dict())


@api_handler
async def profiles(request: web.Request) -> web.Response:
    """HTTP adapter for ``GET /api/profiles``."""
    found = await request_engine(request).auth.list_profiles(policy=auth_policy.request_policy(request))
    return web.json_response({"profiles": found})


@api_handler
async def server_config(request: web.Request) -> web.Response:
    """HTTP adapter for ``GET /api/config``."""
    cfg = await request_engine(request).system.config(policy=auth_policy.request_policy(request))
    return web.json_response({"config": cfg.to_dict()})


@api_handler
async def maintenance_clear_cache(request: web.Request) -> web.Response:
    """HTTP adapter for ``POST /api/maintenance/clear-cache``."""
    cleared = await request_engine(request).system.clear_cache(policy=auth_policy.request_policy(request))
    return web.json_response(cleared.to_dict())


@api_handler
async def maintenance_clear_temp(request: web.Request) -> web.Response:
    """HTTP adapter for ``POST /api/maintenance/clear-temp``."""
    cleared = await request_engine(request).system.clear_temp(policy=auth_policy.request_policy(request))
    return web.json_response(cleared.to_dict())


@api_handler
async def maintenance_refresh_services(request: web.Request) -> web.Response:
    """HTTP adapter for ``POST /api/maintenance/refresh-services``."""
    refreshed = await request_engine(request).catalogue.refresh_services(policy=auth_policy.request_policy(request))
    return web.json_response(refreshed.to_dict())


def read_storage_marker(downloads: str, marker: str) -> str | None:
    """The text of ``<downloads>/.downstream-staging/<marker>`` under the server's downloads directory, or None."""
    root = config.directories.downloads.resolve()
    try:
        # Same containment rule as a job's output_dir: a client may only name a place under downloads.
        target = ((root / downloads).resolve() / ".downstream-staging" / marker).resolve()
    except (OSError, RuntimeError, ValueError):  # RuntimeError: symlink loop before Python 3.13
        return None
    if not target.is_relative_to(root) or not target.is_file():
        return None
    try:
        with target.open("rb") as handle:
            return handle.read(65).decode("ascii")
    except (OSError, UnicodeDecodeError):
        return None


@api_handler
async def storage_marker(request: web.Request) -> web.Response:
    """HTTP adapter for ``POST /api/storage/marker``: whether a client's nonce file is visible under downloads."""
    data = await json_body(request)
    downloads, marker, nonce = (data.get(key, "") for key in ("downloads", "marker", "nonce"))
    if not (isinstance(downloads, str) and isinstance(marker, str) and isinstance(nonce, str)):
        raise APIError(APIErrorCode.INVALID_PARAMETERS, "downloads, marker and nonce must be strings")
    if "\x00" in downloads or not STORAGE_MARKER_NAME.fullmatch(marker) or not STORAGE_MARKER_NONCE.fullmatch(nonce):
        raise APIError(APIErrorCode.INVALID_PARAMETERS, "downloads, marker or nonce is not usable")
    found = await asyncio.to_thread(read_storage_marker, downloads, marker)
    return web.json_response({"verified": found is not None and hmac.compare_digest(found, nonce)})


@api_handler
async def env_check(request: web.Request) -> web.Response:
    """HTTP adapter for ``GET /api/env/check``."""
    checks = await request_engine(request).system.env_check(policy=auth_policy.request_policy(request))
    return web.json_response({"checks": [c.to_dict() for c in checks]})


async def list_cdm_devices(request: web.Request) -> web.Response:
    """
    Describe the CDM devices visible to the caller.
    ---
    summary: List CDM devices
    description: >-
      Every Widevine (.wvd) and PlayReady (.prd) device file in the server's WVDs/PRDs
      directories, with what its certificate says (system id, level, certificate fields) and
      whether it can be reprovisioned. A device whose file will not load is still listed, with
      unreadable set. Needs the server_cdm grant and filters to the key's devices and
      playready_devices allowlists. Private key material is never returned.
    responses:
      '200':
        description: The devices, keyed by kind and name on the client side
      '403':
        description: The API key has no server_cdm grant
    """
    policy = auth_policy.request_policy(request)
    devices = await request_engine(request).cdm.list_devices(policy=policy)
    return web.json_response({"devices": devices})


async def test_cdm_device(request: web.Request) -> web.Response:
    """
    Test a CDM device against its DRM vendor's test server.
    ---
    summary: Test a CDM device
    description: >-
      Request a license from the DRM's own test server (Google's widevine_test endpoint for
      Widevine, Microsoft's Tears of Steel service for PlayReady) using the named device. A
      granted license means the certificate is healthy; revoked is set when the vendor says the
      certificate is burnt. Needs the server_cdm grant.
    requestBody:
      required: true
      content:
        application/json:
          schema:
            type: object
            required: [kind, name]
            properties:
              kind:
                type: string
                enum: [widevine, playready]
              name:
                type: string
                description: Device file name without its extension
    responses:
      '200':
        description: The verdict (ok, revoked and error or a key count)
      '400':
        description: Missing or unusable kind or name
      '403':
        description: >-
          The API key has no server_cdm grant, or its device allowlist does not cover
          the named device
      '404':
        description: No such device
    """
    policy = auth_policy.request_policy(request)
    if not policy.allows("server_cdm"):
        raise APIError(APIErrorCode.FORBIDDEN, "This API key may not test the server's CDM devices")
    try:
        body = await request.json()
    except Exception:
        raise APIError(APIErrorCode.INVALID_INPUT, "Invalid JSON body") from None
    if not isinstance(body, dict):
        raise APIError(APIErrorCode.INVALID_INPUT, "Expected a JSON object body")
    kind, name = str(body.get("kind") or "").lower(), str(body.get("name") or "")
    verdict = await request_engine(request).cdm.test_device(kind, name, policy=policy)
    return web.json_response(verdict.to_dict())


async def reprovision_cdm_device(request: web.Request) -> web.Response:
    """
    Reprovision a PlayReady device from its group key.
    ---
    summary: Reprovision a PlayReady device
    description: >-
      Create a new leaf certificate and fresh encryption/signing keys for the named PlayReady
      device from its group key. The previous file is kept next to it as a
      .backup-<timestamp>.bak copy, whose name is returned; the .bak suffix keeps recovery
      copies out of device discovery. Only devices with a group key (version 3) can be
      reprovisioned. Replaces a device's credentials, so it needs the admin grant, not just
      server_cdm. A named API key must also have this device in its playready_devices allowlist.
    requestBody:
      required: true
      content:
        application/json:
          schema:
            type: object
            required: [name]
            properties:
              name:
                type: string
                description: Device file name without its .prd extension
    responses:
      '200':
        description: The backup file name and the device's new description
      '400':
        description: The device cannot be reprovisioned (no group key, not provisioned)
      '403':
        description: The API key lacks the admin grant or its PlayReady allowlist excludes the device
      '404':
        description: No such PlayReady device
    """
    policy = auth_policy.request_policy(request)
    auth_policy.require_admin(policy)
    try:
        body = await request.json()
    except Exception:
        raise APIError(APIErrorCode.INVALID_INPUT, "Invalid JSON body") from None
    if not isinstance(body, dict):
        raise APIError(APIErrorCode.INVALID_INPUT, "Expected a JSON object body")
    name = str(body.get("name") or "")
    res = await request_engine(request).cdm.reprovision_playready(name, policy=policy)
    return web.json_response(res.to_dict())
