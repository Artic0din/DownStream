"""ANONYMOUS_LIST_TITLES skips the service login only: the list-titles route still needs a valid API key."""

from __future__ import annotations

from typing import Any

import pytest
from aiohttp import web

from downstream.downloader.core.api import auth_policy, service_launch
from downstream.downloader.core.api.auth_policy import api_key_authentication
from downstream.downloader.core.api.routes import cors_middleware, setup_routes
from downstream.downloader.core.api.stats import stats
from downstream.downloader.core.services import Services

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("example_service")]

GOOD_KEY = "list-titles-key"


def make_app() -> web.Application:
    app = web.Application(middlewares=[cors_middleware, api_key_authentication])
    app["config"] = {"users": {GOOD_KEY: {"username": "tester"}}}
    app["debug_api"] = False
    setup_routes(app)
    return app


@pytest.mark.parametrize("headers", [{}, {"X-Secret-Key": "wrong-key"}], ids=["no key", "wrong key"])
async def test_an_opted_in_service_still_needs_an_api_key(
    aiohttp_client: Any, monkeypatch: pytest.MonkeyPatch, headers: dict[str, str]
) -> None:
    monkeypatch.setattr(Services.load("EXAMPLE"), "ANONYMOUS_LIST_TITLES", True, raising=False)
    launched: list[Any] = []
    monkeypatch.setattr(service_launch, "launch_served", lambda *a, **k: launched.append(a))
    monkeypatch.setattr(auth_policy, "validate_service", lambda tag, policy=None: "EXAMPLE")
    stats.keys.clear()

    client = await aiohttp_client(make_app())
    response = await client.post(
        "/api/list-titles", json={"service": "EXAMPLE", "title_id": "movie-0001"}, headers=headers
    )

    assert response.status == 401
    assert launched == []


async def test_a_valid_key_reaches_the_anonymous_title_list(
    aiohttp_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(Services.load("EXAMPLE"), "ANONYMOUS_LIST_TITLES", True, raising=False)
    launched: list[Any] = []

    def launch(purpose: str, *a: Any, **k: Any) -> Any:
        launched.append(purpose)
        raise RuntimeError("stop after the launch")

    monkeypatch.setattr(service_launch, "launch_served", launch)
    monkeypatch.setattr(auth_policy, "validate_service", lambda tag, policy=None: "EXAMPLE")
    stats.keys.clear()

    client = await aiohttp_client(make_app())
    response = await client.post(
        "/api/list-titles", json={"service": "EXAMPLE", "title_id": "movie-0001"}, headers={"X-Secret-Key": GOOD_KEY}
    )

    assert response.status != 401
    assert launched == [service_launch.LIST_TITLES]
