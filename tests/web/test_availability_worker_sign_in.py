"""Availability reads the sign-in record of the engine that probes each service (#286)."""

from __future__ import annotations

import secrets
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from aiohttp.test_utils import TestClient, TestServer

from downstream.downloader.core.api.errors import EngineError
from downstream.downloader.core.remote_protocol import APIErrorCode
from downstream.web import sonarr
from downstream.web.coordinator import JobCoordinator
from tests.web.test_availability import _probe_call_count, _reload_web, _seed_fbi_fake_engine

BUILT_IN = ""
FBI = 349422
STAN_PAGE = "https://www.stan.com.au/watch/fbi"


class World:
    """The app on its own coordinator and clock. STAN is the only service, and each engine counts what it is asked."""

    def __init__(self, tmp_path, monkeypatch):
        default = tmp_path / "default"
        default.mkdir()
        self.web = _reload_web(default, monkeypatch)
        self.now = datetime(2026, 6, 1, tzinfo=timezone.utc)
        self.tmp_path = tmp_path
        self.engines = {BUILT_IN: self.engine()}
        library = sonarr.FakeSonarr(
            series=[{"id": 1, "tvdbId": FBI, "title": "FBI", "year": 2018, "monitored": True}],
        )
        self.coord = JobCoordinator(
            data_dir=tmp_path, sonarr=library, engine=self.engines[BUILT_IN], clock=lambda: self.now
        )
        self.password = secrets.token_hex(8)
        self.secret = secrets.token_hex(16)
        self.client: Any = None

    def engine(self):
        engine = _seed_fbi_fake_engine(self.tmp_path)
        engine.catalogue.services = [s for s in engine.catalogue.services if s["tag"] == "STAN"]
        return engine

    def configure(self, *workers: str, route: str = "", show: dict | None = None) -> None:
        for name in workers:
            if name not in self.engines:
                self.engines[name] = self.engine()
                self.coord.set_worker_engine(name, self.engines[name])
        self.web.write_config(
            {
                **self.web.read_config(self.coord),
                "auth": {"password": self.web.hash_password(self.password), "secret": self.secret},
                "settings": {
                    "sonarr_url": "http://main",
                    "sonarr_api_key": "key",
                    "radarr_url": "http://radarr",
                    "radarr_api_key": "key",
                    "country": "AU",
                    "cookies_dir": str(self.tmp_path / "cookies"),
                    "workers": [{"name": name, "url": "http://worker.example:8788"} for name in workers],
                },
                "service_defaults": {"STAN": {"worker": route}} if route else {},
                "series": {FBI: show} if show else {},
            },
            self.coord,
        )

    def signed_in(self, backend: str, *, state: str = "validated") -> None:
        with self.web.sonarr_sync.on_coordinator(self.coord):
            self.web.sonarr_sync.record_authentication_observation("STAN", backend, state, self.now.isoformat())

    def refuse_once(self, backend: str) -> None:
        """The engine's next STAN request fails as signed out, whatever its sign-in record says."""
        self.engines[backend].fail_next("catalogue.search", EngineError(APIErrorCode.AUTH_FAILED, "Sign in again"))

    def later(self, **delta) -> None:
        self.now += timedelta(**delta)

    async def check(self) -> tuple[str | None, dict[str, int]]:
        """One look at the series: STAN's row, and what each engine was asked for."""
        for engine in self.engines.values():
            engine.calls.clear()
        response = await self.client.get(f"/api/series/{FBI}/availability")
        assert response.status == 200, await response.text()
        rows = (await response.json())["services"]
        status = next((row["status"] for row in rows if row["service"] == "STAN"), None)
        return status, {name: n for name, engine in self.engines.items() if (n := _probe_call_count(engine))}

    async def services(self, library: str = "tv") -> list[str]:
        response = await self.client.get("/api/availability/rechecks?services=1")
        return (await response.json())[library]["services"]

    async def probed_by(self) -> str:
        resolve, config = self.web.sonarr_sync.resolve_worker, self.web.read_config(self.coord)
        worker, _ = await self.web._run_ui_sync(resolve, "STAN", config, coordinator=self.coord, require_service=False)
        return worker

    def signature(self) -> str:
        return self.web._read_availability_entry(self.coord, str(FBI))["service_signatures"]["STAN"]


@pytest.fixture
async def world(tmp_path, monkeypatch):
    world = World(tmp_path, monkeypatch)
    world.configure()
    async with TestClient(TestServer(world.web.build_app(coordinator=world.coord, register_loops=False))) as client:
        login = await client.post("/api/login", headers={"X-DownStream": "1"}, json={"password": world.password})
        assert login.status == 200
        world.client = client
        yield world


# ---- plan_availability_refresh ----


@pytest.mark.parametrize(
    ("workers", "route", "backend"),
    [
        ((), "", BUILT_IN),
        (("Box",), "Box", "Box"),
        (("Box",), "bOX", "Box"),
        (("Box",), "  box ", "Box"),
        ((" Box ",), "box", " Box "),
        (("box@home",), "BOX@home", "box@home"),
        (("Attic", "Box"), "box", "Box"),
    ],
)
async def test_needs_auth_is_asked_again_once_after_a_sign_in_where_it_is_probed(world, workers, route, backend):
    world.configure(*workers, route=route)
    assert await world.probed_by() == backend  # the name every record of this engine is kept under
    world.signed_in(backend)  # valid before and after, so only the newer time can bring the service back
    world.later(minutes=1)
    world.refuse_once(backend)
    assert await world.check() == ("needs_auth", {backend: 1})
    world.later(minutes=1)
    assert await world.check() == ("needs_auth", {})

    world.signed_in(backend)
    world.later(minutes=1)
    status, asked = await world.check()
    assert status == "found" and set(asked) == {backend}
    assert await world.check() == ("found", {})


@pytest.mark.parametrize("elsewhere", [BUILT_IN, "Attic"])
async def test_a_sign_in_on_another_engine_does_not_ask_the_worker_again(world, elsewhere):
    world.configure("Box", "Attic", route="Box")
    for backend in ("Box", elsewhere):
        world.signed_in(backend)
    world.later(minutes=1)
    world.refuse_once("Box")
    assert await world.check() == ("needs_auth", {"Box": 1})
    world.later(minutes=1)
    world.signed_in(elsewhere)
    world.later(minutes=1)
    assert await world.check() == ("needs_auth", {})


# ---- _availability_service_signatures ----


async def test_only_the_workers_own_sign_in_state_changes_the_signature(world):
    world.configure("Box", route="box")
    assert (await world.check())[0] == "found"
    before = world.signature()

    world.signed_in(BUILT_IN)
    assert await world.check() == ("found", {})
    assert world.signature() == before

    world.signed_in("Box")
    status, asked = await world.check()
    assert status == "found" and set(asked) == {"Box"}
    assert world.signature() != before
    assert await world.check() == ("found", {})


def test_a_worker_without_a_record_signs_like_a_service_without_evidence(world):
    """Versions before #286 saved the built-in engine's "unknown" here, so an update alone must not ask again."""
    config = {"service_defaults": {"STAN": {"worker": "Box"}}}
    unknown = {"state": "unknown", "validated_at": None, "observed_at": None, "needs_user_action": None}
    none, recorded = (
        world.web._availability_service_signatures([{"tag": "STAN"}], {"title": "FBI"}, {}, config, {}, auth)
        for auth in ({}, {"STAN@Box": unknown})
    )
    assert none == recorded


async def test_moving_a_service_between_engines_changes_its_signature(world):
    for backend in (BUILT_IN, "Box", "Attic"):
        world.signed_in(backend)
    seen = []
    for route in ("", "Box", "Attic", ""):
        world.configure("Box", "Attic", route=route)
        world.later(minutes=1)
        status, asked = await world.check()
        assert status == "found" and set(asked) == {route}
        seen.append(world.signature())
    assert len(set(seen)) == 3 and seen[0] == seen[-1]


async def test_a_moved_service_uses_the_new_workers_sign_in(world):
    world.configure("Box", "Attic", route="Box", show={"service": "STAN", "title": STAN_PAGE})
    world.signed_in("Box", state="needs_user_action")
    world.signed_in("Attic")
    assert await world.check() == ("needs_auth", {})
    world.configure("Box", "Attic", route="Attic", show={"service": "STAN", "title": STAN_PAGE})
    status, asked = await world.check()
    assert status == "found" and set(asked) == {"Attic"}


# ---- eligible_services ----


async def test_a_signed_in_worker_stays_eligible_when_the_built_in_engine_needs_sign_in(world):
    world.configure("Box", route="box")
    world.signed_in(BUILT_IN, state="needs_user_action")
    world.signed_in("Box")
    assert "STAN" in await world.services()
    status, asked = await world.check()
    assert status == "found" and set(asked) == {"Box"}


async def test_a_worker_that_needs_sign_in_is_left_out_for_series_but_not_for_movies(world):
    world.configure("Box", route="box")
    world.signed_in(BUILT_IN)
    world.signed_in("Box", state="needs_user_action")  # this record has no validated_at
    assert "STAN" not in await world.services()
    assert "STAN" in await world.services("movies")
    assert await world.check() == (None, {})


async def test_the_built_in_engines_own_record_still_decides_without_a_worker(world):
    world.configure("Box")
    world.signed_in("Box")
    world.signed_in(BUILT_IN, state="needs_user_action")
    assert "STAN" not in await world.services()
    world.later(minutes=1)
    world.signed_in(BUILT_IN)
    assert "STAN" in await world.services()


# ---- Which engine, and how often ----


async def test_a_linked_service_whose_worker_needs_sign_in_is_never_asked_over_and_over(world):
    show = {"service": "STAN", "title": STAN_PAGE}
    world.configure("Box", route="Box", show=show)
    world.signed_in("Box", state="needs_user_action")
    for _ in range(48):
        assert await world.check() == ("needs_auth", {})
        with world.web.sonarr_sync.on_coordinator(world.coord):
            await world.web._refresh_managed(world.coord)
        assert _probe_call_count(world.engines["Box"]) == 0
        world.later(hours=1)


async def test_a_worker_named_by_the_series_or_its_source_is_not_the_engine_that_probes(world):
    """Only the service's default routes a probe, so its worker's record is the one that counts."""
    source = {"service": "STAN", "title": STAN_PAGE, "worker": "Attic", "backend": "Attic"}
    world.configure("Box", "Attic", route="Box", show={"worker": "Attic", "backend": "Attic", "sources": [source]})
    world.signed_in("Attic", state="needs_user_action")
    world.signed_in("Box")
    status, asked = await world.check()
    assert status == "found" and set(asked) == {"Box"}

    world.later(minutes=1)
    world.signed_in("Attic")
    world.signed_in("Box", state="needs_user_action")
    assert await world.check() == ("needs_auth", {})


async def test_a_worker_that_is_not_configured_any_more_never_borrows_the_built_in_record(world):
    world.configure("Box", route="Gone")
    world.signed_in(BUILT_IN, state="needs_user_action")
    assert "STAN" in await world.services()
    assert await world.check() == ("error", {})

    world.signed_in("Gone", state="needs_user_action")
    world.signed_in(BUILT_IN)
    assert "STAN" not in await world.services()
