"""Optional independent workers and per-service routing UI (#169)."""

import re
from contextlib import contextmanager

from aiohttp import web as aioweb
from conftest import serve
from playwright.sync_api import Page, expect

from beta_harness import (
    PASSWORD,
    assert_accessible,
    configured,
    on_screen,
    wait_until,
)

WORKER_KEY = "worker-ui-secret-001"


@contextmanager
def mock_worker_server(*, services: list[str] | None = None):
    state = {
        "ok": True,
        "draining": False,
        "services": list(services or ["ATVP", "DSNP"]),
        "tested": 0,
    }

    async def handle_health(request: aioweb.Request) -> aioweb.Response:
        if request.headers.get("X-Secret-Key") != WORKER_KEY:
            return aioweb.json_response({"error_code": "AUTH_FAILED", "error": "Invalid worker API key"}, status=401)
        state["tested"] += 1
        return aioweb.json_response(
            {
                "status": "ok" if state["ok"] else "degraded",
                "version": "6.2.0",
                "draining": state["draining"],
            }
        )

    async def handle_services(_: aioweb.Request) -> aioweb.Response:
        return aioweb.json_response({"services": [{"tag": t} for t in state["services"]]})

    async def handle_devices(_: aioweb.Request) -> aioweb.Response:
        return aioweb.json_response({"devices": [{"name": "worker_l3"}]})

    async def handle_config(_: aioweb.Request) -> aioweb.Response:
        return aioweb.json_response({"config": {"directories": {"downloads": "/worker-dl"}}})

    app = aioweb.Application()
    app.router.add_get("/api/health", handle_health)
    app.router.add_get("/api/services", handle_services)
    app.router.add_get("/api/cdm/devices", handle_devices)
    app.router.add_get("/api/config", handle_config)
    url, stop = serve(app)
    try:
        yield url, state
    finally:
        stop()


def closed(page: Page) -> None:
    expect(page.locator("dialog[open]")).to_have_count(0)
    page.wait_for_function("() => document.getAnimations().every(a => a.effect.getTiming().iterations === Infinity)")


def test_workers_crud_test_routing_and_rollback(downstream, tmp_path, screen: Page):
    page = screen
    cfg = configured(tmp_path)
    cfg["service_defaults"] = {"ATVP": {"service_options": {"--region": "us"}}}
    server = downstream(cfg)
    server.log_in(page)

    with mock_worker_server() as (worker_url, worker_state):
        page.goto(f"{server.url}/#/settings/connections")
        workers_region = page.get_by_role("region", name="Workers")
        expect(workers_region).to_be_visible()

        # 1. Failed probe keeps the sheet open with inline feedback.
        workers_region.get_by_role("button", name="Add Worker").click()
        dlg = page.get_by_role("dialog", name="Add Worker")
        dlg.get_by_label("Name").fill("eu-worker")
        dlg.get_by_label("URL").fill(worker_url)
        dlg.get_by_label("API Key").fill("wrong-key")
        dlg.get_by_role("button", name="Test").click()
        expect(dlg.locator("[data-wk-tested] .s.bad")).to_be_visible()
        expect(dlg).to_be_visible()

        # 2. Valid probe passes, saves worker, hides secret in UI, and preserves service_routing section.
        dlg.get_by_label("API Key").fill(WORKER_KEY)
        dlg.get_by_label("Downloads Folder").fill("/worker-dl")
        dlg.get_by_label("Max Concurrent").fill("2")
        dlg.get_by_role("button", name="Test").click()
        # The mock worker predates the shared-storage marker check, so the sheet says it was not checked.
        expect(page.locator("#live")).to_contain_text("Connected · 2 services · shared storage not checked")
        expect(on_screen(dlg, "Connected · 2 services · shared storage not checked")).to_be_visible()
        dlg.get_by_role("button", name="Save").click()
        closed(page)

        wait_until(lambda: len(server.config()["settings"].get("workers") or []) == 1)
        saved_worker = server.config()["settings"]["workers"][0]
        assert saved_worker == {
            "name": "eu-worker",
            "url": worker_url,
            "api_key": WORKER_KEY,
            "downloads": "/worker-dl",
            "enabled": True,
            "max_concurrent": 2,
        }
        assert WORKER_KEY not in page.content()

        # 3. Assign Apple TV+ to eu-worker via Service Routing and persist without losing ATVP service_options.
        routing = page.get_by_role("region", name="Service Routing")
        expect(routing).to_be_visible()
        atvp_select = routing.get_by_label("Apple TV+")
        expect(atvp_select).to_have_value("")
        atvp_select.select_option("eu-worker")
        page.get_by_role("button", name="Save").click()
        wait_until(lambda: server.config().get("service_defaults", {}).get("ATVP", {}).get("worker") == "eu-worker")
        assert server.config()["service_defaults"]["ATVP"]["service_options"] == {"--region": "us"}
        assert_accessible(page)

        # 4. Edit saved worker without retyping API key: saved secret still authenticates Test and rename updates routing.
        workers_region.get_by_role("button", name=re.compile(r"eu-worker")).click()
        edit_dlg = page.get_by_role("dialog", name="Worker: eu-worker")
        expect(edit_dlg.get_by_label("API Key")).to_have_value("")
        before_tests = worker_state["tested"]
        edit_dlg.get_by_role("button", name="Test").click()
        expect(page.locator("#live")).to_contain_text("Connected · 2 services")
        expect(on_screen(edit_dlg, "Connected · 2 services")).to_be_visible()
        assert worker_state["tested"] > before_tests

        edit_dlg.get_by_label("Name").fill("us-worker")
        edit_dlg.get_by_role("button", name="Save").click()
        closed(page)
        wait_until(lambda: server.config()["settings"]["workers"][0]["name"] == "us-worker")
        assert server.config()["service_defaults"]["ATVP"]["worker"] == "us-worker"
        expect(routing.get_by_label("Apple TV+")).to_have_value("us-worker")

        # 5. Remove worker: warns about services switching back to Built-in and clears referencing routes.
        workers_region.get_by_role("button", name=re.compile(r"us-worker")).click()
        edit_dlg = page.get_by_role("dialog", name="Worker: us-worker")
        edit_dlg.get_by_role("button", name="Remove Worker").click()
        alert = page.get_by_role("alertdialog")
        expect(on_screen(alert, "Services using it will switch back to Built-in.")).to_be_visible()
        alert.get_by_role("button", name="Remove").click()
        closed(page)

        wait_until(lambda: server.config()["settings"].get("workers") == [])
        assert "worker" not in server.config()["service_defaults"]["ATVP"]
        assert server.config()["service_defaults"]["ATVP"]["service_options"] == {"--region": "us"}
        expect(page.get_by_role("region", name="Service Routing")).to_have_count(0)


def test_settings_proxy_auth_save_passes_confirmation_password(downstream, tmp_path, page: Page):
    server = downstream(configured(tmp_path))
    server.log_in(page)
    page.set_viewport_size({"width": 1280, "height": 800})
    page.goto(f"{server.url}/#/settings/account")
    proxy_sec = page.get_by_role("region", name=re.compile(r"Reverse Proxy|Sign-?In", re.I))
    header_input = page.get_by_label("Reverse-Proxy Auth Header")
    expect(header_input).to_be_visible()
    header_input.fill("Remote-User")
    page.get_by_label("Trusted Proxy CIDRs").fill("127.0.0.1/32")
    page.get_by_role("button", name="Save").click()
    dlg = page.get_by_role("dialog", name="Confirm Password")
    expect(dlg).to_be_visible()
    dlg.get_by_label("Password").fill(PASSWORD)
    dlg.get_by_role("button", name="Save").click()
    closed(page)
    wait_until(lambda: server.config()["settings"].get("proxy_auth_header") == "Remote-User")
    assert server.config()["settings"].get("proxy_auth_from") == "127.0.0.1/32"
    assert proxy_sec is not None
