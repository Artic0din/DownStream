"""Embedded Engine implementation for download Job lifecycle (preserving WorkerProcess / killpg)."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Mapping
from datetime import datetime
from typing import Any

from downstream.downloader.core import services as services_module
from downstream.downloader.core.api import auth_policy, download_manager, job_handlers
from downstream.downloader.core.api.download_manager import TERMINAL_STATUSES, JobStatus
from downstream.downloader.core.api.errors import EngineError
from downstream.downloader.core.api.job_admission import admit_job, resubmission
from downstream.downloader.core.api.key_policy import KeyPolicy
from downstream.downloader.core.engine.runtime import EngineRuntime
from downstream.downloader.core.engine.types import CancelOutcome, JobStarted
from downstream.downloader.core.remote_protocol import APIErrorCode
from downstream.downloader.core.utils.redact import redact_path

VALID_SORT_FIELDS = ("created_time", "started_time", "completed_time", "progress", "status", "service")


class EmbeddedJobs:
    """In-process download Job admission, listing, inspection, cancellation, and prompt forwarding."""

    def __init__(self, runtime: EngineRuntime) -> None:
        self._runtime = runtime

    async def _admit_and_enqueue(self, body: dict[str, Any], eff_policy: KeyPolicy) -> JobStarted:
        service = str(body.get("service") or "")
        # Surface actionable missing-module import errors for local Services before job admission.
        if not body.get("remote") and eff_policy.admin:
            for raw_error in services_module.LOAD_ERRORS:
                cleaned = redact_path(re.sub(r" \([^()]*\)$", "", raw_error))
                if cleaned.partition(":")[0].casefold() == service.casefold():
                    if module := re.search(r"No module named '([A-Za-z0-9_.]+)'", cleaned):
                        raise EngineError(
                            APIErrorCode.INVALID_SERVICE,
                            f"{service} did not load in DownStream: the Python module {module[1]} is missing. "
                            "Check the startup log for details.",
                            details={"service": service},
                        )
                    raise EngineError(
                        APIErrorCode.INVALID_SERVICE,
                        f"{service} did not load in DownStream: check the startup log for details.",
                        details={"service": service},
                    )

        spec = await admit_job(body, eff_policy)
        manager = download_manager.get_download_manager()
        await manager.start_workers()
        job = manager.create_job(spec.service, spec.title_id, owner_key=eff_policy.owner_key, **spec.params)
        return JobStarted(
            job_id=job.job_id,
            status=job.status.value,
            created_time=job.created_time.isoformat(),
        )

    async def start(
        self,
        service: str,
        title_id: str,
        *,
        options: Mapping[str, Any] | None = None,
        remote: str | bool | None = None,
        policy: KeyPolicy | None = None,
    ) -> JobStarted:
        async def _op(eff_policy: KeyPolicy) -> JobStarted:
            body = self._runtime.resolve_relay_payload(options, remote)
            body["service"] = service
            body["title_id"] = title_id
            return await self._admit_and_enqueue(body, eff_policy)

        return await self._runtime.run(
            "create_download_job", _op, policy=policy, context={"service": service, "title_id": title_id}
        )

    async def list(
        self,
        *,
        status: str | None = None,
        service: str | None = None,
        sort_by: str = "created_time",
        sort_order: str = "desc",
        full: bool = False,
        policy: KeyPolicy | None = None,
    ) -> list[dict[str, Any]]:
        async def _op(eff_policy: KeyPolicy) -> list[dict[str, Any]]:
            if sort_by not in VALID_SORT_FIELDS:
                raise EngineError(
                    APIErrorCode.INVALID_PARAMETERS,
                    f"Invalid sort_by: {sort_by}. Must be one of: {', '.join(VALID_SORT_FIELDS)}",
                    details={"sort_by": sort_by, "valid_values": list(VALID_SORT_FIELDS)},
                )
            if sort_order not in ("asc", "desc"):
                raise EngineError(
                    APIErrorCode.INVALID_PARAMETERS,
                    "Invalid sort_order: must be 'asc' or 'desc'",
                    details={"sort_order": sort_order, "valid_values": ["asc", "desc"]},
                )

            manager = download_manager.get_download_manager()
            jobs = [job for job in manager.list_jobs() if auth_policy.owns_job(job, eff_policy)]
            if status:
                jobs = [job for job in jobs if job.status.value == status]
            if service:
                jobs = [job for job in jobs if job.service == service]

            reverse = sort_order == "desc"

            def get_sort_key(job: Any) -> Any:
                value = getattr(job, sort_by, None)
                if value is None:
                    if sort_by in ("created_time", "started_time", "completed_time"):
                        return datetime.min if not reverse else datetime.max
                    if sort_by == "progress":
                        return 0
                    if sort_by in ("status", "service"):
                        return ""
                return value

            jobs = sorted(jobs, key=get_sort_key, reverse=reverse)
            return [job_handlers.client_job_view(job.to_dict(include_full_details=full), eff_policy) for job in jobs]

        return await self._runtime.run("list_download_jobs", _op, policy=policy)

    async def get(
        self,
        job_id: str,
        *,
        policy: KeyPolicy | None = None,
    ) -> dict[str, Any]:
        async def _op(eff_policy: KeyPolicy) -> dict[str, Any]:
            manager = download_manager.get_download_manager()
            job = manager.get_job(job_id)
            if not job or not auth_policy.owns_job(job, eff_policy):
                raise EngineError(
                    APIErrorCode.JOB_NOT_FOUND,
                    "Job not found",
                    details={"job_id": job_id},
                )
            return job_handlers.client_job_view(job.to_dict(include_full_details=True), eff_policy)

        return await self._runtime.run("get_download_job", _op, policy=policy, context={"job_id": job_id})

    async def cancel(
        self,
        job_id: str,
        *,
        policy: KeyPolicy | None = None,
    ) -> CancelOutcome:
        async def _op(eff_policy: KeyPolicy) -> CancelOutcome:
            manager = download_manager.get_download_manager()
            job = manager.get_job(job_id)
            if not job or not auth_policy.owns_job(job, eff_policy):
                raise EngineError(
                    APIErrorCode.JOB_NOT_FOUND,
                    "Job not found",
                    details={"job_id": job_id},
                )
            if job.status in TERMINAL_STATUSES:
                manager.remove_job(job_id)
                return CancelOutcome(job_id=job_id, action="removed")
            if manager.cancel_job(job_id):
                return CancelOutcome(job_id=job_id, action="cancelled")
            raise EngineError(
                APIErrorCode.INVALID_PARAMETERS,
                "Job cannot be cancelled (already completed or failed)",
                details={"job_id": job_id},
            )

        return await self._runtime.run("cancel_download_job", _op, policy=policy, context={"job_id": job_id})

    async def submit_input(
        self,
        job_id: str,
        response: str | None,
        *,
        policy: KeyPolicy | None = None,
    ) -> None:
        async def _op(eff_policy: KeyPolicy) -> None:
            manager = download_manager.get_download_manager()
            job = manager.get_job(job_id)
            if not job or not auth_policy.owns_job(job, eff_policy):
                raise EngineError(APIErrorCode.JOB_NOT_FOUND, "Job not found", details={"job_id": job_id})
            if response is None:
                raise EngineError(APIErrorCode.INVALID_INPUT, "Missing required field: response")
            if not manager.submit_input(job, str(response)):
                raise EngineError(
                    APIErrorCode.CONFLICT,
                    "No prompt pending for this job",
                    details={"job_id": job_id},
                )

        await self._runtime.run("download_job_input", _op, policy=policy, context={"job_id": job_id})

    async def clear_finished(
        self,
        *,
        policy: KeyPolicy | None = None,
    ) -> int:
        async def _op(eff_policy: KeyPolicy) -> int:
            manager = download_manager.get_download_manager()
            return int(manager.clear_finished_jobs(owner_key=eff_policy.owner_key))

        return await self._runtime.run("clear_finished_download_jobs", _op, policy=policy)

    async def retry(
        self,
        job_id: str,
        *,
        policy: KeyPolicy | None = None,
    ) -> JobStarted:
        async def _op(eff_policy: KeyPolicy) -> JobStarted:
            manager = download_manager.get_download_manager()
            job = manager.get_job(job_id)
            if not job or not auth_policy.owns_job(job, eff_policy):
                raise EngineError(
                    APIErrorCode.JOB_NOT_FOUND,
                    "Job not found",
                    details={"job_id": job_id},
                )
            if job.status not in TERMINAL_STATUSES:
                raise EngineError(
                    APIErrorCode.CONFLICT,
                    "Only completed, failed, or cancelled jobs can be retried",
                    details={"job_id": job_id, "status": job.status.value},
                )
            return await self._admit_and_enqueue(resubmission(job.service, job.title_id, job.parameters), eff_policy)

        return await self._runtime.run("retry_download_job", _op, policy=policy, context={"job_id": job_id})

    async def prioritize(
        self,
        job_id: str,
        *,
        policy: KeyPolicy | None = None,
    ) -> dict[str, Any]:
        async def _op(eff_policy: KeyPolicy) -> dict[str, Any]:
            manager = download_manager.get_download_manager()
            job = manager.get_job(job_id)
            if not job or not auth_policy.owns_job(job, eff_policy):
                raise EngineError(
                    APIErrorCode.JOB_NOT_FOUND,
                    "Job not found",
                    details={"job_id": job_id},
                )
            if job.status != JobStatus.QUEUED:
                raise EngineError(
                    APIErrorCode.CONFLICT,
                    "Only queued jobs can be prioritized",
                    details={"job_id": job_id, "status": job.status.value},
                )
            manager.prioritize_job(job_id)
            return {"job_id": job_id, "position": "front"}

        return await self._runtime.run("prioritize_download_job", _op, policy=policy, context={"job_id": job_id})

    async def get_speed_limits(
        self,
        *,
        policy: KeyPolicy | None = None,
    ) -> dict[str, float | None]:
        async def _op(_eff_policy: KeyPolicy) -> dict[str, float | None]:
            return job_handlers.speed_limits()

        return await self._runtime.run("speed_limit", _op, policy=policy, categorize_unknown=False)

    async def set_speed_limit(
        self,
        data: Mapping[str, Any],
        *,
        policy: KeyPolicy | None = None,
    ) -> dict[str, float | None]:
        async def _op(eff_policy: KeyPolicy) -> dict[str, float | None]:
            auth_policy.require_admin(eff_policy)
            rate = job_handlers.requested_speed_limit(dict(data))
            download_manager.get_download_manager().set_global_speed_limit(rate)
            return job_handlers.speed_limits()

        return await self._runtime.run("set_speed_limit", _op, policy=policy, categorize_unknown=False)

    async def set_job_speed_limit(
        self,
        job_id: str,
        data: Mapping[str, Any],
        *,
        policy: KeyPolicy | None = None,
    ) -> dict[str, Any]:
        async def _op(eff_policy: KeyPolicy) -> dict[str, Any]:
            auth_policy.require_admin(eff_policy)
            rate = job_handlers.requested_speed_limit(dict(data))
            manager = download_manager.get_download_manager()
            job = manager.get_job(job_id)
            if job is None:
                raise EngineError(APIErrorCode.JOB_NOT_FOUND, "Job not found", details={"job_id": job_id})
            if job.status in TERMINAL_STATUSES:
                raise EngineError(
                    APIErrorCode.CONFLICT,
                    "Only a queued or running job takes a speed limit",
                    details={"job_id": job_id, "status": job.status.value},
                )
            manager.set_job_speed_limit(job, rate)
            return {"job_id": job_id, "speed_limit": rate}

        return await self._runtime.run("set_job_speed_limit", _op, policy=policy, categorize_unknown=False)

    async def list_history(
        self,
        *,
        limit: Any = None,
        service: str | None = None,
        policy: KeyPolicy | None = None,
    ) -> dict[str, Any]:
        async def _op(eff_policy: KeyPolicy) -> dict[str, Any]:
            parsed_limit = 100
            if limit is not None:
                try:
                    parsed_limit = int(limit)
                except (TypeError, ValueError):
                    raise EngineError(
                        APIErrorCode.INVALID_PARAMETERS, "limit must be an integer", details={"limit": limit}
                    ) from None
                if parsed_limit < 1:
                    raise EngineError(APIErrorCode.INVALID_PARAMETERS, "limit must be >= 1", details={"limit": limit})

            owner = download_manager.owner_id(eff_policy.owner_key)
            allowed = eff_policy.services
            if allowed is None:
                history = await asyncio.to_thread(
                    download_manager.read_job_history,
                    limit=parsed_limit,
                    service=service,
                    owner=owner,
                )
            else:
                allowed_upper = {a.upper() for a in allowed}
                entries = await asyncio.to_thread(
                    download_manager.read_job_history,
                    limit=0,
                    service=service,
                    owner=owner,
                )
                history = [e for e in entries if str(e.get("service") or "").upper() in allowed_upper][:parsed_limit]
            return {"history": history, "count": len(history)}

        return await self._runtime.run("download_history", _op, policy=policy)

    async def delete_history(
        self,
        job_id: str,
        *,
        policy: KeyPolicy | None = None,
    ) -> None:
        async def _op(eff_policy: KeyPolicy) -> None:
            allowed = eff_policy.services
            allowed_upper = {a.upper() for a in allowed} if allowed is not None else None
            owner = download_manager.owner_id(eff_policy.owner_key)
            deleted = await asyncio.to_thread(
                download_manager.delete_job_history,
                job_id,
                allowed=allowed_upper,
                owner=owner,
            )
            if not deleted:
                raise EngineError(APIErrorCode.NOT_FOUND, "History entry not found", details={"job_id": job_id})

        await self._runtime.run("delete_history", _op, policy=policy)
