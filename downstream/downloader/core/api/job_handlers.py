"""HTTP adapters for download Job lifecycle, SSE events, speed limits, and persisted history."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from aiohttp import web

from downstream.downloader.core.api import auth_policy
from downstream.downloader.core.api.errors import APIError, handle_api_exception
from downstream.downloader.core.api.http import api_handler, cors_headers_for, json_body, request_engine
from downstream.downloader.core.api.key_policy import KeyPolicy
from downstream.downloader.core.api.sanitize import sanitize_log
from downstream.downloader.core.config import config
from downstream.downloader.core.remote_protocol import APIErrorCode

log = logging.getLogger("api")


def client_job_view(job: dict[str, Any], request: KeyPolicy | web.Request | None) -> dict[str, Any]:
    """Drop a job's traceback and stderr for API clients unless the server runs with ``--debug-api``."""
    if auth_policy.debug_api_of(request):
        return job
    return {k: v for k, v in job.items() if k not in ("error_traceback", "worker_stderr")}


async def enqueue_job(body: dict[str, Any], request: web.Request | None) -> web.Response:
    """Admit the job that the request ``body`` asks for, queue it and answer 202."""
    from downstream.downloader.core.api.download_manager import get_download_manager
    from downstream.downloader.core.api.job_admission import admit_job

    spec = await admit_job(body, request)
    manager = get_download_manager()
    await manager.start_workers()
    job = manager.create_job(spec.service, spec.title_id, owner_key=auth_policy.caller_key(request), **spec.params)
    return web.json_response(
        {"job_id": job.job_id, "status": job.status.value, "created_time": job.created_time.isoformat()}, status=202
    )


async def download_handler(data: dict[str, Any], request: web.Request | None = None) -> web.Response:
    """Direct download handler kept for unit tests exercising enqueue_job directly."""
    try:
        return await enqueue_job(data, request)
    except APIError:
        raise
    except (Exception, SystemExit) as e:
        log.exception("Error creating download job")
        debug_mode = request.app.get("debug_api", False) if request else False
        return handle_api_exception(
            e,
            context={
                "operation": "create_download_job",
                "service": data.get("service"),
                "title_id": data.get("title_id"),
            },
            debug_mode=debug_mode,
        )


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

    manager = get_download_manager()
    job = manager.get_job(job_id)

    if not job or not auth_policy.owns_job(job, request):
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
        payload = json.dumps(client_job_view(data, request), separators=(",", ":"), default=str)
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


async def retry_download_job_handler(job_id: str, request: web.Request | None = None) -> web.Response:
    """Answer the retry download job request: enqueue a new job with the original's parameters."""
    from downstream.downloader.core.api.download_manager import TERMINAL_STATUSES, get_download_manager
    from downstream.downloader.core.api.job_admission import resubmission

    try:
        manager = get_download_manager()
        job = manager.get_job(job_id)
        if not job or not auth_policy.owns_job(job, request):
            raise APIError(
                APIErrorCode.JOB_NOT_FOUND,
                "Job not found",
                details={"job_id": job_id},
            )

        if job.status not in TERMINAL_STATUSES:
            raise APIError(
                APIErrorCode.CONFLICT,
                "Only completed, failed, or cancelled jobs can be retried",
                details={"job_id": job_id, "status": job.status.value},
            )

        return await enqueue_job(resubmission(job.service, job.title_id, job.parameters), request)
    except APIError:
        raise
    except (Exception, SystemExit) as e:
        log.exception(f"Error retrying download job {sanitize_log(job_id)}")
        debug_mode = request.app.get("debug_api", False) if request else False
        return handle_api_exception(
            e,
            context={"operation": "retry_download_job", "job_id": job_id},
            debug_mode=debug_mode,
        )


@api_handler
async def retry_download_job(request: web.Request) -> web.Response:
    """HTTP adapter for ``POST /api/download/jobs/{job_id}/retry``."""
    job_id = request.match_info["job_id"]
    started = await request_engine(request).jobs.retry(
        job_id,
        policy=auth_policy.request_policy(request),
    )
    return web.json_response(started.to_dict(), status=202)


async def prioritize_download_job_handler(job_id: str, request: web.Request | None = None) -> web.Response:
    """Answer the prioritise download job request: move a queued job to the front of the queue."""
    from downstream.downloader.core.api.download_manager import JobStatus, get_download_manager

    try:
        manager = get_download_manager()
        job = manager.get_job(job_id)
        if not job or not auth_policy.owns_job(job, request):
            raise APIError(
                APIErrorCode.JOB_NOT_FOUND,
                "Job not found",
                details={"job_id": job_id},
            )

        if job.status != JobStatus.QUEUED:
            raise APIError(
                APIErrorCode.CONFLICT,
                "Only queued jobs can be prioritized",
                details={"job_id": job_id, "status": job.status.value},
            )

        manager.prioritize_job(job_id)
        return web.json_response({"job_id": job_id, "position": "front"})
    except APIError:
        raise
    except (Exception, SystemExit) as e:
        log.exception(f"Error prioritizing download job {sanitize_log(job_id)}")
        debug_mode = request.app.get("debug_api", False) if request else False
        return handle_api_exception(
            e,
            context={"operation": "prioritize_download_job", "job_id": job_id},
            debug_mode=debug_mode,
        )


@api_handler
async def prioritize_download_job(request: web.Request) -> web.Response:
    """HTTP adapter for ``POST /api/download/jobs/{job_id}/priority``."""
    return await prioritize_download_job_handler(request.match_info["job_id"], request)


async def download_job_input_handler(
    data: dict[str, Any], job_id: str, request: web.Request | None = None
) -> web.Response:
    """Answer the prompt a running job waits on (its ``input_prompt``), to unblock the service."""
    from downstream.downloader.core.api.download_manager import get_download_manager

    manager = get_download_manager()
    job = manager.get_job(job_id)
    if not job or not auth_policy.owns_job(job, request):
        raise APIError(APIErrorCode.JOB_NOT_FOUND, "Job not found", details={"job_id": job_id})

    response_text = data.get("response")
    if response_text is None:
        raise APIError(APIErrorCode.INVALID_INPUT, "Missing required field: response")

    if not manager.submit_input(job, str(response_text)):
        raise APIError(APIErrorCode.CONFLICT, "No prompt pending for this job", details={"job_id": job_id})
    return web.json_response({"status": "accepted"})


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


async def speed_limit_handler(request: web.Request | None = None) -> web.Response:
    """Answer the read of serve's global speed limit."""
    return web.json_response(speed_limits())


@api_handler
async def speed_limit(request: web.Request) -> web.Response:
    """HTTP adapter for ``GET /api/speed-limit``."""
    return await speed_limit_handler(request)


async def set_speed_limit_handler(data: dict[str, Any], request: web.Request | None = None) -> web.Response:
    """Change serve's global speed limit; running jobs without their own limit take their new share at once."""
    from downstream.downloader.core.api.download_manager import get_download_manager

    get_download_manager().set_global_speed_limit(requested_speed_limit(data))
    return web.json_response(speed_limits())


@api_handler
async def update_speed_limit(request: web.Request) -> web.Response:
    """HTTP adapter for ``POST /api/speed-limit``."""
    auth_policy.require_admin(request)
    data = await json_body(request)
    return await set_speed_limit_handler(data, request)


async def set_job_speed_limit_handler(
    data: dict[str, Any], job_id: str, request: web.Request | None = None
) -> web.Response:
    """Give a queued or running job its own speed limit; a running job's worker takes it at once."""
    from downstream.downloader.core.api.download_manager import TERMINAL_STATUSES, get_download_manager

    rate = requested_speed_limit(data)
    manager = get_download_manager()
    job = manager.get_job(job_id)
    if job is None:
        raise APIError(APIErrorCode.JOB_NOT_FOUND, "Job not found", details={"job_id": job_id})
    if job.status in TERMINAL_STATUSES:
        raise APIError(
            APIErrorCode.CONFLICT,
            "Only a queued or running job takes a speed limit",
            details={"job_id": job_id, "status": job.status.value},
        )
    manager.set_job_speed_limit(job, rate)
    return web.json_response({"job_id": job_id, "speed_limit": rate})


@api_handler
async def download_job_speed_limit(request: web.Request) -> web.Response:
    """HTTP adapter for ``POST /api/download/jobs/{job_id}/speed-limit``."""
    auth_policy.require_admin(request)
    data = await json_body(request)
    return await set_job_speed_limit_handler(data, request.match_info["job_id"], request)


async def download_history_handler(data: dict[str, Any], request: web.Request | None = None) -> web.Response:
    """Answer the persisted download history request."""
    from downstream.downloader.core.api.download_manager import owner_id, read_job_history

    try:
        limit = 100
        limit_raw = data.get("limit")
        if limit_raw is not None:
            try:
                limit = int(limit_raw)
            except (TypeError, ValueError):
                raise APIError(
                    APIErrorCode.INVALID_PARAMETERS, "limit must be an integer", details={"limit": limit_raw}
                ) from None
            if limit < 1:
                raise APIError(APIErrorCode.INVALID_PARAMETERS, "limit must be >= 1", details={"limit": limit_raw})

        allowed = auth_policy.request_policy(request).services
        if allowed is None:
            history = await asyncio.to_thread(
                read_job_history,
                limit=limit,
                service=data.get("service"),
                owner=owner_id(auth_policy.caller_key(request)),
            )
        else:
            allowed_upper = {a.upper() for a in allowed}
            entries = await asyncio.to_thread(
                read_job_history,
                limit=0,
                service=data.get("service"),
                owner=owner_id(auth_policy.caller_key(request)),
            )
            history = [e for e in entries if str(e.get("service") or "").upper() in allowed_upper][:limit]
        return web.json_response({"history": history, "count": len(history)})
    except APIError:
        raise
    except (Exception, SystemExit) as e:
        log.exception("Error reading download history")
        debug_mode = request.app.get("debug_api", False) if request else False
        return handle_api_exception(e, context={"operation": "download_history"}, debug_mode=debug_mode)


@api_handler
async def download_history(request: web.Request) -> web.Response:
    """HTTP adapter for ``GET /api/history``."""
    query_params = {"limit": request.query.get("limit"), "service": request.query.get("service")}
    return await download_history_handler(query_params, request)


async def delete_history_handler(job_id: str, request: web.Request | None = None) -> web.Response:
    """Delete one persisted history entry by job_id."""
    from downstream.downloader.core.api.download_manager import delete_job_history, owner_id

    try:
        allowed = auth_policy.request_policy(request).services
        allowed_upper = {a.upper() for a in allowed} if allowed is not None else None
        if not delete_job_history(job_id, allowed=allowed_upper, owner=owner_id(auth_policy.caller_key(request))):
            raise APIError(APIErrorCode.NOT_FOUND, "History entry not found", details={"job_id": job_id})
        return web.Response(status=204)
    except APIError:
        raise
    except (Exception, SystemExit) as e:
        log.exception("Error deleting download history")
        debug_mode = request.app.get("debug_api", False) if request else False
        return handle_api_exception(e, context={"operation": "delete_history"}, debug_mode=debug_mode)


@api_handler
async def delete_history(request: web.Request) -> web.Response:
    """HTTP adapter for ``DELETE /api/history/{job_id}``."""
    return await delete_history_handler(request.match_info["job_id"], request)
