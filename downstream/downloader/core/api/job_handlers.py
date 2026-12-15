"""HTTP adapters for download Job lifecycle, SSE events, speed limits, and persisted history."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from aiohttp import web

from downstream.downloader.core.api import auth_policy
from downstream.downloader.core.api.errors import APIError
from downstream.downloader.core.api.http import api_handler, cors_headers_for, json_body, request_engine
from downstream.downloader.core.api.key_policy import KeyPolicy
from downstream.downloader.core.api.sanitize import sanitize_log
from downstream.downloader.core.config import config
from downstream.downloader.core.remote_protocol import APIErrorCode

log = logging.getLogger("api")


def client_job_view(job: dict[str, Any], policy: KeyPolicy | None) -> dict[str, Any]:
    """Drop a job's traceback and stderr for API clients unless the server runs with ``--debug-api``."""
    if policy is not None and policy.debug_api:
        return job
    return {k: v for k, v in job.items() if k not in ("error_traceback", "worker_stderr")}


def requested_speed_limit(data: dict[str, Any]) -> float | None:
    """A request's ``speed_limit`` in bytes/sec: a number, a size such as ``"5M"``, or ``0``/``null`` for no cap."""
    from downstream.downloader.core.downloaders import parse_speed_limit

    if "speed_limit" not in data:
        raise APIError(APIErrorCode.INVALID_INPUT, "Missing required field: speed_limit")
    value = data["speed_limit"]
    if isinstance(value, bool) or not isinstance(value, (int, float, str, type(None))):
        raise APIError(APIErrorCode.INVALID_PARAMETERS, "speed_limit must be a number, a size such as 5M, or null")
    try:
        return parse_speed_limit(value)
    except ValueError as e:
        raise APIError(APIErrorCode.INVALID_PARAMETERS, str(e)) from None


def speed_limits() -> dict[str, float | None]:
    """Serve's global speed limit and the share of it that each job slot gets, in bytes/sec; None for no cap."""
    from downstream.downloader.core.api.download_manager import get_download_manager
    from downstream.downloader.core.downloaders import parse_speed_limit

    return {
        "global_speed_limit": parse_speed_limit(config.serve.get("global_speed_limit")),
        "job_speed_limit": get_download_manager().worker_speed_limit(),
    }


@api_handler
async def download(request: web.Request) -> web.Response:
    """HTTP adapter for ``POST /api/download``."""
    data = await json_body(request)
    if "title_id" in data and data["title_id"] is not None and not isinstance(data["title_id"], str):
        raise APIError(
            APIErrorCode.INVALID_INPUT,
            "title_id must be a string",
            details={"title_id": data["title_id"]},
        )
    started = await request_engine(request).jobs.start(
        data.get("service") or "",
        data.get("title_id") or "",
        options=data,
        policy=auth_policy.request_policy(request),
    )
    return web.json_response(started.to_dict(), status=202)


@api_handler
async def download_jobs(request: web.Request) -> web.Response:
    """HTTP adapter for ``GET /api/download/jobs``."""
    jobs = await request_engine(request).jobs.list(
        status=request.query.get("status"),
        service=request.query.get("service"),
        sort_by=request.query.get("sort_by", "created_time"),
        sort_order=request.query.get("sort_order", "desc"),
        full=str(request.query.get("full") or "").lower() == "true",
        policy=auth_policy.request_policy(request),
    )
    return web.json_response({"jobs": jobs})


@api_handler
async def download_job_detail(request: web.Request) -> web.Response:
    """HTTP adapter for ``GET /api/download/jobs/{job_id}``."""
    job_id = request.match_info["job_id"]
    job = await request_engine(request).jobs.get(job_id, policy=auth_policy.request_policy(request))
    return web.json_response(job)


async def download_job_events_handler(job_id: str, request: web.Request) -> web.StreamResponse:
    """Stream a download job's progress to the caller as Server-Sent Events."""
    from downstream.downloader.core.api.download_manager import TERMINAL_STATUSES, get_download_manager

    policy = auth_policy.request_policy(request)
    manager = get_download_manager()
    job = manager.get_job(job_id)

    if not job or not auth_policy.owns_job(job, policy):
        raise APIError(
            APIErrorCode.JOB_NOT_FOUND,
            "Job not found",
            details={"job_id": job_id},
        )

    response = web.StreamResponse(
        headers={
            "Content-Type": "text/event-stream",
            "Cache-Control": "no-cache, no-transform",
            "X-Accel-Buffering": "no",
            **cors_headers_for(request),
        }
    )
    await response.prepare(request)

    async def send(event: str, data: dict[str, Any]) -> None:
        payload = json.dumps(client_job_view(data, policy), separators=(",", ":"), default=str)
        await response.write(f"event: {event}\ndata: {payload}\n\n".encode())

    queue: asyncio.Queue[Any] | None = None
    get_task: asyncio.Task[Any] | None = None
    try:
        await send("snapshot", job.to_dict(include_full_details=True))

        if job.status not in TERMINAL_STATUSES:
            queue = manager.subscribe(job_id)
        if queue is None or job.status in TERMINAL_STATUSES:
            await send(job.status.value, job.to_dict(include_full_details=True))
            return response

        while True:
            if get_task is None:
                get_task = asyncio.create_task(queue.get())
            done, _ = await asyncio.wait({get_task}, timeout=15)
            if not done:
                await response.write(b": keep-alive\n\n")
                continue
            item = get_task.result()
            get_task = None
            if item is None:
                break
            await send(item["event"], item["data"])
    except (ConnectionResetError, asyncio.CancelledError):
        log.debug(f"SSE client disconnected from job {sanitize_log(job_id)}")
    finally:
        if get_task is not None:
            get_task.cancel()
        if queue is not None:
            manager.unsubscribe(job_id, queue)

    return response


@api_handler
async def download_job_events(request: web.Request) -> web.StreamResponse:
    """HTTP adapter for ``GET /api/download/jobs/{job_id}/events``."""
    return await download_job_events_handler(request.match_info["job_id"], request)


@api_handler
async def cancel_download_job(request: web.Request) -> web.Response:
    """HTTP adapter for ``DELETE /api/download/jobs/{job_id}``."""
    job_id = request.match_info["job_id"]
    outcome = await request_engine(request).jobs.cancel(job_id, policy=auth_policy.request_policy(request))
    if outcome.action == "removed":
        return web.Response(status=204)
    return web.json_response({"status": "success", "message": "Job cancelled"})


@api_handler
async def clear_finished_download_jobs(request: web.Request) -> web.Response:
    """HTTP adapter for ``POST /api/download/jobs/clear-finished``."""
    removed = await request_engine(request).jobs.clear_finished(policy=auth_policy.request_policy(request))
    return web.json_response({"removed": removed})


@api_handler
async def retry_download_job(request: web.Request) -> web.Response:
    """HTTP adapter for ``POST /api/download/jobs/{job_id}/retry``."""
    job_id = request.match_info["job_id"]
    started = await request_engine(request).jobs.retry(
        job_id,
        policy=auth_policy.request_policy(request),
    )
    return web.json_response(started.to_dict(), status=202)


@api_handler
async def prioritize_download_job(request: web.Request) -> web.Response:
    """HTTP adapter for ``POST /api/download/jobs/{job_id}/priority``."""
    payload = await request_engine(request).jobs.prioritize(
        request.match_info["job_id"],
        policy=auth_policy.request_policy(request),
    )
    return web.json_response(payload)


@api_handler
async def download_job_input(request: web.Request) -> web.Response:
    """HTTP adapter for ``POST /api/download/jobs/{job_id}/input``."""
    job_id = request.match_info["job_id"]
    data = await json_body(request)
    raw_response = data.get("response")
    await request_engine(request).jobs.submit_input(
        job_id, None if raw_response is None else str(raw_response), policy=auth_policy.request_policy(request)
    )
    return web.json_response({"status": "accepted"})


@api_handler
async def speed_limit(request: web.Request) -> web.Response:
    """HTTP adapter for ``GET /api/speed-limit``."""
    limits = await request_engine(request).jobs.get_speed_limits(policy=auth_policy.request_policy(request))
    return web.json_response(limits)


@api_handler
async def update_speed_limit(request: web.Request) -> web.Response:
    """HTTP adapter for ``POST /api/speed-limit``."""
    policy = auth_policy.request_policy(request)
    auth_policy.require_admin(policy)
    data = await json_body(request)
    limits = await request_engine(request).jobs.set_speed_limit(data, policy=policy)
    return web.json_response(limits)


@api_handler
async def download_job_speed_limit(request: web.Request) -> web.Response:
    """HTTP adapter for ``POST /api/download/jobs/{job_id}/speed-limit``."""
    policy = auth_policy.request_policy(request)
    auth_policy.require_admin(policy)
    data = await json_body(request)
    payload = await request_engine(request).jobs.set_job_speed_limit(request.match_info["job_id"], data, policy=policy)
    return web.json_response(payload)


@api_handler
async def download_history(request: web.Request) -> web.Response:
    """HTTP adapter for ``GET /api/history``."""
    payload = await request_engine(request).jobs.list_history(
        limit=request.query.get("limit"),
        service=request.query.get("service"),
        policy=auth_policy.request_policy(request),
    )
    return web.json_response(payload)


@api_handler
async def delete_history(request: web.Request) -> web.Response:
    """HTTP adapter for ``DELETE /api/history/{job_id}``."""
    await request_engine(request).jobs.delete_history(
        request.match_info["job_id"],
        policy=auth_policy.request_policy(request),
    )
    return web.Response(status=204)
