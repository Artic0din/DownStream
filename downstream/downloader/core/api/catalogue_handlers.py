"""HTTP adapters for health, Service catalogue, search, titles, tracks, profiles, config, maintenance, env, and the
shared-storage marker check."""

from __future__ import annotations

import asyncio
import hmac
import logging
import re
from collections.abc import Callable
from functools import partial
from typing import Any

import click
from aiohttp import web

from downstream.downloader.core.api import auth_policy, http, relay_pool, service_launch, service_options
from downstream.downloader.core.api.errors import APIError, handle_api_exception
from downstream.downloader.core.api.http import (
    api_handler,
    categorized,
    json_body,
    request_engine,
)
from downstream.downloader.core.api.request_cache import RequestCache
from downstream.downloader.core.config import config
from downstream.downloader.core.remote_protocol import APIErrorCode
from downstream.downloader.core.titles import Episode, Song
from downstream.downloader.core.utils.click_types import SEASON_RANGE
from downstream.downloader.core.wire import serialize_title, serialize_tracks

log = logging.getLogger("api")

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


async def search_handler(data: dict[str, Any], request: web.Request | None = None) -> web.Response:
    """Direct search handler kept for unit tests exercising the request-cache search path."""
    service_tag = data.get("service")
    query = data.get("query")
    service_options.request_locale(data)

    if not service_tag:
        raise APIError(APIErrorCode.INVALID_INPUT, "Missing required 'service' field")
    if not query:
        raise APIError(APIErrorCode.INVALID_PARAMETERS, "Missing required 'query' field")

    remote = await asyncio.to_thread(relay_pool.remote_server, data, request) if data.get("remote") else None
    if remote:
        data = {**data, "service": remote[1]["tag"]}
        return web.json_response(await asyncio.to_thread(relay_pool.remote_search, data, remote[0], query, request))

    normalized_service = auth_policy.validate_service(service_tag, request)
    if not normalized_service:
        raise APIError(
            APIErrorCode.INVALID_SERVICE,
            f"Service '{service_tag}' not found",
            details={"service": service_tag},
        )

    req_cache = RequestCache()
    try:
        results = await asyncio.to_thread(
            service_launch.run_service_search, data, normalized_service, query, request, req_cache
        )
        return await req_cache.json_response({"results": results, "count": len(results)})
    except APIError:
        raise
    except (Exception, SystemExit) as e:
        log.exception("Error searching")
        debug_mode = request.app.get("debug_api", False) if request else False
        return handle_api_exception(
            e, context={"operation": "search", "service": normalized_service}, debug_mode=debug_mode
        )
    finally:
        await req_cache.cleanup()


async def list_titles_handler(data: dict[str, Any], request: web.Request | None = None) -> web.Response:
    """Direct list-titles handler kept for unit tests exercising the request-cache path."""
    http.require_fields(data, "service", "title_id")
    service_tag = data["service"]
    title_id = data["title_id"]
    profile = http.client_profile(data)

    server, info, data = await relay_pool.relay_target(data, request)
    normalized_service = info["tag"] if info else auth_policy.validate_service(service_tag, request)
    if not normalized_service:
        service_options.request_locale(data)
        raise APIError(
            APIErrorCode.INVALID_SERVICE,
            f"Invalid or unavailable service: {service_tag}",
            details={"service": service_tag},
        )
    service_options.request_locale(
        data,
        service_options.remote_locale_option_names(info, data)
        if server and info
        else service_options.loaded_service_locale_option_names(normalized_service, data),
    )

    req_cache = RequestCache()
    lease = None
    try:
        if server and info:
            lease, titles = await relay_pool.leased_titles(data, server, info, profile, title_id, request, True)
            service_instance = lease.service
        else:
            launched = await asyncio.to_thread(
                service_launch.launch_served,
                service_launch.LIST_TITLES,
                data,
                normalized_service,
                title_id,
                profile,
                request,
                req_cache,
            )
            service_instance = launched.service
            titles = await asyncio.to_thread(service_instance.get_titles)

        title_list = [serialize_title(t, service_instance) for t in service_options.listed_titles(titles)]
        return await req_cache.json_response({"titles": title_list})
    except APIError:
        raise
    except (Exception, SystemExit) as e:
        log.exception("Error listing titles")
        debug_mode = request.app.get("debug_api", False) if request else False
        return handle_api_exception(
            e,
            context={"operation": "list_titles", "service": normalized_service, "title_id": title_id},
            debug_mode=debug_mode,
        )
    finally:
        if lease is not None:
            await relay_pool.release_remote_service(lease)
        await req_cache.cleanup()


async def list_tracks_handler(data: dict[str, Any], request: web.Request | None = None) -> web.Response:
    """Direct list-tracks handler kept for unit tests exercising the request-cache path."""
    http.require_fields(data, "service", "title_id")
    service_tag = data["service"]
    title_id = data["title_id"]
    profile = http.client_profile(data)

    server, info, data = await relay_pool.relay_target(data, request)
    normalized_service = info["tag"] if info else auth_policy.validate_service(service_tag, request)
    if not normalized_service:
        service_options.request_locale(data)
        raise APIError(
            APIErrorCode.INVALID_SERVICE,
            f"Invalid or unavailable service: {service_tag}",
            details={"service": service_tag},
        )
    service_options.request_locale(
        data,
        service_options.remote_locale_option_names(info, data)
        if server and info
        else service_options.loaded_service_locale_option_names(normalized_service, data),
    )

    req_cache = RequestCache()
    lease = None
    try:
        if server and info:
            lease, titles = await relay_pool.leased_titles(data, server, info, profile, title_id, request, False)
            service_instance = lease.service
            call: Callable[..., Any] = partial(relay_pool.remote_call, lease)
        else:
            launched = await asyncio.to_thread(
                service_launch.launch_served,
                service_launch.LIST,
                data,
                normalized_service,
                title_id,
                profile,
                request,
                req_cache,
            )
            service_instance = launched.service
            call = asyncio.to_thread
            titles = await call(service_instance.get_titles)

        wanted_param = data.get("wanted")
        season = data.get("season")
        episode = data.get("episode")
        part = data.get("part")

        if hasattr(titles, "__iter__") and not isinstance(titles, str):
            titles_list = list(titles)

            wanted = None
            if wanted_param:
                try:
                    wanted = SEASON_RANGE.convert(wanted_param)
                except click.BadParameter as e:
                    raise APIError(
                        APIErrorCode.INVALID_PARAMETERS,
                        f"Invalid wanted parameter: {e.message}",
                        details={"wanted": wanted_param, "service": normalized_service},
                    ) from e
            elif season is not None and episode is not None:
                wanted = [service_options.discrete_episode_key(season, episode, part)]

            if wanted:
                matching_titles: list[Any] = []
                for title in titles_list:
                    if isinstance(title, Episode):
                        if title.matches_wanted(wanted):
                            matching_titles.append(title)
                    elif isinstance(title, Song):
                        if title.matches_wanted(wanted):
                            matching_titles.append(title)
                    else:
                        matching_titles.append(title)

                if not matching_titles:
                    raise APIError(
                        APIErrorCode.NO_CONTENT,
                        "No titles found matching wanted criteria",
                        details={
                            "service": normalized_service,
                            "title_id": title_id,
                            "wanted": wanted_param or wanted[0],
                        },
                    )

                if len(matching_titles) > 1 and all(isinstance(t, Episode) for t in matching_titles):
                    episodes_data = []
                    failed_episodes = []
                    sorted_titles = sorted(matching_titles, key=lambda t: (t.season, t.number, t.part or 0))
                    for title in sorted_titles:
                        try:
                            tracks = await call(service_launch.followed_tracks, service_instance, title)
                            episodes_data.append(
                                {"title": serialize_title(title, service_instance), **serialize_tracks(tracks, title)}
                            )
                        except SystemExit:
                            failed_episodes.append(
                                f"S{title.season}E{title.number:02d}{service_options.part_key_suffix(title.part)}"
                            )
                            continue
                        except Exception as e:
                            failed_episodes.append(
                                f"S{title.season}E{title.number:02d}{service_options.part_key_suffix(title.part)}"
                            )
                            log.debug(f"Error getting tracks for {title.season}x{title.number}: {e}")
                            continue

                    if episodes_data:
                        response: dict[str, Any] = {"episodes": episodes_data}
                        if failed_episodes:
                            response["unavailable_episodes"] = failed_episodes
                        return await req_cache.json_response(response)
                    raise APIError(
                        APIErrorCode.NO_CONTENT,
                        f"No available episodes found. Unavailable: {', '.join(failed_episodes)}",
                        details={
                            "service": normalized_service,
                            "title_id": title_id,
                            "unavailable_episodes": failed_episodes,
                        },
                    )
                first_title = matching_titles[0]
            else:
                first_title = titles_list[0]
        else:
            first_title = titles

        tracks = await call(service_launch.followed_tracks, service_instance, first_title)
        response = {"title": serialize_title(first_title, service_instance), **serialize_tracks(tracks, first_title)}
        return await req_cache.json_response(response)
    except APIError:
        raise
    except (Exception, SystemExit) as e:
        log.exception("Error listing tracks")
        debug_mode = request.app.get("debug_api", False) if request else False
        return handle_api_exception(
            e,
            context={"operation": "list_tracks", "service": normalized_service, "title_id": title_id},
            debug_mode=debug_mode,
        )
    finally:
        if lease is not None:
            await relay_pool.release_remote_service(lease)
        await req_cache.cleanup()
