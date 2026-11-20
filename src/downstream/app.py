"""FastAPI application factory, `/api/v1` router, and OpenAPI schema generation."""

from __future__ import annotations

import asyncio
import platform
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, FastAPI, Query, Response, status
from fastapi.openapi.utils import get_openapi
from pydantic import BaseModel

from downstream import __version__
from downstream.auth import require_arr_api_key, require_bearer_auth
from downstream.health import HealthReport, collect_health
from downstream.settings import RuntimeSettings


class SystemInfo(BaseModel):
    """Application metadata returned by `GET /api/v1/system`."""

    name: Literal["DownStream"]
    version: str
    python_version: str
    architecture: str
    scheduler_enabled: bool
    arr_key_configured: bool
    scopes: list[Literal["application", "arr"]]


class ArrStatus(BaseModel):
    """Scope-verification status returned by `GET /api/v1/arr/status`."""

    scope: Literal["arr"]
    status: Literal["ready"]
    indexer_enabled: bool
    download_client_enabled: bool


def create_app(settings: RuntimeSettings) -> FastAPI:
    """Create and configure the DownStream FastAPI application."""
    app = FastAPI(
        title="DownStream API",
        version=__version__,
        description=(
            "Private Docker application consolidating unshackle, Unshacklarr, and Molt. "
            "Application endpoints require `BearerAuth`; `*arr` endpoints require the dedicated "
            "`*arr` API key via `X-Api-Key` or `apikey`."
        ),
        openapi_url="/api/v1/openapi.json",
        docs_url=None,
        redoc_url=None,
    )
    app.state.settings = settings

    @app.get(
        "/health",
        response_model=HealthReport,
        tags=["health"],
        summary="Container liveness and runtime tool health",
        responses={
            status.HTTP_503_SERVICE_UNAVAILABLE: {
                "model": HealthReport,
                "description": "Returned when `strict=true` and one or more runtime checks are degraded.",
            }
        },
    )
    async def health(
        response: Response,
        strict: Annotated[
            bool,
            Query(
                description="Return HTTP 503 when any required media tool or state directory check fails.",
            ),
        ] = False,
    ) -> HealthReport:
        report = await asyncio.to_thread(collect_health, settings)
        if strict and report.status != "ok":
            response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        return report

    api_v1 = APIRouter(prefix="/api/v1")

    @api_v1.get(
        "/health",
        response_model=HealthReport,
        tags=["health"],
        summary="Authenticated runtime health report",
        dependencies=[Depends(require_bearer_auth)],
    )
    async def api_health() -> HealthReport:
        return await asyncio.to_thread(collect_health, settings)

    @api_v1.get(
        "/system",
        response_model=SystemInfo,
        tags=["system"],
        summary="Application runtime metadata",
        dependencies=[Depends(require_bearer_auth)],
    )
    async def system_info() -> SystemInfo:
        return SystemInfo(
            name="DownStream",
            version=__version__,
            python_version=platform.python_version(),
            architecture=platform.machine(),
            scheduler_enabled=False,
            arr_key_configured=settings.arr_key_configured,
            scopes=["application", "arr"],
        )

    arr_router = APIRouter(
        prefix="/arr",
        tags=["arr"],
        dependencies=[Depends(require_arr_api_key)],
    )

    @arr_router.get(
        "/status",
        response_model=ArrStatus,
        summary="Dedicated `*arr` scope probe (indexer and download-client routes arrive in later phases)",
    )
    async def arr_status() -> ArrStatus:
        return ArrStatus(
            scope="arr",
            status="ready",
            indexer_enabled=False,
            download_client_enabled=False,
        )

    api_v1.include_router(arr_router)
    app.include_router(api_v1)

    def custom_openapi() -> dict[str, Any]:
        if app.openapi_schema is not None:
            return app.openapi_schema
        schema = get_openapi(
            title=app.title,
            version=app.version,
            description=app.description,
            routes=app.routes,
        )
        # FastAPI combines multiple Security() dependencies on one callable using AND semantics.
        # Convert combined ArrApiKeyHeader + ArrApiKeyQuery entries into OR alternatives matching runtime.
        for path_item in schema.get("paths", {}).values():
            if not isinstance(path_item, dict):
                continue
            for operation in path_item.values():
                if not isinstance(operation, dict) or "security" not in operation:
                    continue
                normalized: list[dict[str, list[str]]] = []
                for requirement in operation["security"]:
                    if isinstance(requirement, dict) and set(requirement.keys()) == {
                        "ArrApiKeyHeader",
                        "ArrApiKeyQuery",
                    }:
                        normalized.append({"ArrApiKeyHeader": []})
                        normalized.append({"ArrApiKeyQuery": []})
                    else:
                        normalized.append(requirement)
                operation["security"] = normalized
        app.openapi_schema = schema
        return schema

    app.openapi = custom_openapi  # type: ignore[method-assign]
    return app
