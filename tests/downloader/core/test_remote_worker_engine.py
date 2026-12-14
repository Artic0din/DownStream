"""Tests for RemoteWorkerEngine HTTP protocol adapter and probe_worker readiness checks (#169)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from downstream.downloader.core.engine import RemoteWorkerEngine, probe_worker
from downstream.downloader.core.remote_protocol import APIErrorCode


def _make_worker_app(state: dict[str, Any]) -> web.Application:
    app = web.Application()

    async def check_key(request: web.Request) -> web.Response | None:
        expected = state.get("api_key")
        if expected and request.headers.get("X-Secret-Key") != expected:
            return web.json_response({"error_code": "AUTH_FAILED", "message": "Invalid key"}, status=401)
        return None

    async def health(request: web.Request) -> web.Response:
        if denied := await check_key(request):
            return denied
        if request.path == "/api/redirect-me" or state.get("redirect_health"):
            raise web.HTTPFound(location="https://attacker.invalid/steal")
        return web.json_response(
            {
                "status": state.get("health_status", "ok"),
                "version": "6.1.0",
                "code_hash": "abc1234",
                "draining": bool(state.get("draining", False)),
                "update_check": {},
            }
        )

    async def services(request: web.Request) -> web.Response:
        if denied := await check_key(request):
            return denied
        return web.json_response({"services": state.get("services", [{"tag": "NF", "name": "Netflix"}])})

    async def search(request: web.Request) -> web.Response:
        if denied := await check_key(request):
            return denied
        body = await request.json()
        return web.json_response({"results": [{"id": "1", "service": body["service"]}], "count": 1})

    async def download_start(request: web.Request) -> web.Response:
        if denied := await check_key(request):
            return denied
        if state.get("rate_limit"):
            return web.json_response(
                {"error_code": "RATE_LIMITED", "message": "Too fast", "retryable": True},
                status=429,
                headers={"Retry-After": "12"},
            )
        body = await request.json()
        state["last_started"] = body
        return web.json_response(
            {"job_id": "worker-job-1", "status": "queued", "created_time": "2026-12-14T00:00:00Z"}, status=202
        )

    async def job_detail(request: web.Request) -> web.Response:
        if denied := await check_key(request):
            return denied
        job_id = request.match_info["job_id"]
        if job_id == "missing":
            return web.json_response({"error_code": "JOB_NOT_FOUND", "message": "No such job"}, status=404)
        return web.json_response({"job_id": job_id, "status": "downloading", "progress": 50.0})

    async def job_cancel(request: web.Request) -> web.Response:
        if denied := await check_key(request):
            return denied
        if request.match_info["job_id"] == "gone":
            return web.Response(status=204)
        return web.json_response({"status": "success", "message": "Job cancelled"})

    async def job_input(request: web.Request) -> web.Response:
        if denied := await check_key(request):
            return denied
        state["last_input"] = await request.json()
        return web.json_response({"status": "accepted"})

    async def cdm_devices(request: web.Request) -> web.Response:
        if denied := await check_key(request):
            return denied
        return web.json_response({"devices": state.get("devices", [{"kind": "widevine", "name": "l3"}])})

    async def server_config(request: web.Request) -> web.Response:
        if denied := await check_key(request):
            return denied
        return web.json_response(
            {
                "config": {
                    "dl": {},
                    "serve": {},
                    "services": [s["tag"] for s in state.get("services", [{"tag": "NF"}])],
                    "remote_services": [],
                    "directories": {"downloads": state.get("worker_downloads", "/worker/downloads")},
                }
            }
        )

    app.router.add_get("/api/health", health)
    app.router.add_get("/api/services", services)
    app.router.add_post("/api/search", search)
    app.router.add_post("/api/download", download_start)
    app.router.add_get("/api/download/jobs/{job_id}", job_detail)
    app.router.add_delete("/api/download/jobs/{job_id}", job_cancel)
    app.router.add_post("/api/download/jobs/{job_id}/input", job_input)
    app.router.add_get("/api/cdm/devices", cdm_devices)
    app.router.add_get("/api/config", server_config)
    return app


async def test_remote_worker_engine_roundtrip_errors_and_no_redirect() -> None:
    state: dict[str, Any] = {"api_key": "worker-secret"}
    async with TestServer(_make_worker_app(state)) as server:
        url = str(server.make_url("")).rstrip("/")
        engine = RemoteWorkerEngine(url, api_key="worker-secret", name="eu-worker")
        try:
            health = await engine.system.health()
            assert health.status == "ok" and health.version == "6.1.0" and not health.draining

            cat = await engine.catalogue.list_services()
            assert [s["tag"] for s in cat.services] == ["NF"]

            started = await engine.jobs.start("NF", "12345", options={"output_dir": "/worker/downloads/show"})
            assert started.job_id == "worker-job-1"
            assert state["last_started"]["service"] == "NF"

            detail = await engine.jobs.get("worker-job-1")
            assert detail["progress"] == 50.0

            await engine.jobs.submit_input("worker-job-1", "1234")
            assert state["last_input"] == {"response": "1234"}

            assert (await engine.jobs.cancel("worker-job-1")).action == "cancelled"
            assert (await engine.jobs.cancel("gone")).action == "removed"

            with pytest.raises(Exception) as exc_404:
                await engine.jobs.get("missing")
            assert getattr(exc_404.value, "code", None) == APIErrorCode.JOB_NOT_FOUND
            assert getattr(exc_404.value, "http_status", None) == 404

            state["rate_limit"] = True
            with pytest.raises(Exception) as exc_429:
                await engine.jobs.start("NF", "12345")
            assert getattr(exc_429.value, "code", None) == APIErrorCode.RATE_LIMITED
            assert getattr(exc_429.value, "retry_after", None) == 12
            assert getattr(exc_429.value, "retryable", None) is True

            state["redirect_health"] = True
            with pytest.raises(Exception) as exc_redir:
                await engine.system.health()
            assert getattr(exc_redir.value, "code", None) == APIErrorCode.NETWORK_ERROR
            assert getattr(exc_redir.value, "http_status", None) == 302
        finally:
            await engine.close()

        bad_auth = RemoteWorkerEngine(url, api_key="wrong-key")
        try:
            with pytest.raises(Exception) as exc_401:
                await bad_auth.system.health()
            assert getattr(exc_401.value, "code", None) == APIErrorCode.AUTH_FAILED
        finally:
            await bad_auth.close()


async def test_probe_worker_validates_health_capability_cdm_and_mapping(tmp_path: Path) -> None:
    state: dict[str, Any] = {
        "api_key": "probe-key",
        "services": [{"tag": "NF", "name": "Netflix"}],
        "devices": [{"kind": "widevine", "name": "l3"}],
        "worker_downloads": "/worker/downloads",
    }
    local_dl = tmp_path / "downloads"
    local_dl.mkdir()
    not_a_dir = tmp_path / "file.txt"
    not_a_dir.write_text("x", encoding="utf-8")

    async with TestServer(_make_worker_app(state)) as server:
        url = str(server.make_url("")).rstrip("/")
        engine = RemoteWorkerEngine(url, api_key="probe-key")
        try:
            ok_res = await probe_worker(engine, service="nf", require_cdm=True, local_downloads=local_dl)
            assert ok_res.ok is True
            assert ok_res.worker_downloads == "/worker/downloads"
            assert ok_res.services == ("NF",)

            missing_svc = await probe_worker(engine, service="ATVP", local_downloads=local_dl)
            assert missing_svc.ok is False and missing_svc.capabilities_ok is False

            bad_map = await probe_worker(engine, worker_downloads="/worker/../escape", local_downloads=local_dl)
            assert bad_map.ok is False and bad_map.mapping_ok is False

            bad_local = await probe_worker(engine, local_downloads=not_a_dir)
            assert bad_local.ok is False and bad_local.mapping_ok is False

            state["devices"] = []
            no_cdm = await probe_worker(engine, service="NF", require_cdm=True, local_downloads=local_dl)
            assert no_cdm.ok is False and no_cdm.cdm_ok is False

            state["draining"] = True
            draining = await probe_worker(engine, service="NF", local_downloads=local_dl)
            assert draining.ok is False and draining.health_ok is False and draining.draining is True
        finally:
            await engine.close()
