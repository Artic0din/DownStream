"""Each builder of a service's launch context, and the launch keys it sets in ``ctx.parent.params``."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import click
import pytest

from tests.downloader.remote.sessions import launch_session
from downstream.downloader.core.launch import LaunchKeys

pytestmark = pytest.mark.unit


class Stop(Exception):
    pass


class ExampleProxy:
    def get_proxy(self, query: str) -> str:
        return f"http://{query}.proxy.example:8080"


def cli_dl(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> click.Context:
    from downstream.downloader.commands import dl as dl_module

    monkeypatch.setattr(dl_module.config, "key_vaults", [])
    monkeypatch.setattr(dl_module.config, "output_template", {"movies": "{title}"})
    monkeypatch.setattr(dl_module.dl, "get_cdm", lambda self, *a, **k: None)
    monkeypatch.setattr(dl_module.Services, "get_path", staticmethod(lambda tag: tmp_path))
    # dl.__init__ hangs its result callback on the shared click command
    monkeypatch.setattr(dl_module.dl.cli, "_result_callback", dl_module.dl.cli._result_callback)
    ctx = click.Context(dl_module.dl.cli)
    ctx.invoked_subcommand = "EXAMPLE"
    dl_module.dl(ctx=ctx, no_proxy=False, proxy="us", proxy_providers=[ExampleProxy()])
    return ctx


def cli_search(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> click.Context:
    from downstream.downloader.commands import search as search_module

    monkeypatch.setattr(search_module, "load_proxy_providers", lambda: [ExampleProxy()])
    monkeypatch.setattr(search_module.Services, "get_path", staticmethod(lambda tag: tmp_path))
    ctx = click.Context(search_module.search)
    ctx.invoked_subcommand = "EXAMPLE"
    ctx.params = {"proxy": "us", "no_proxy": False}
    with ctx:
        assert search_module.search.callback
        search_module.search.callback(no_proxy=False, proxy="us")
    return ctx


def rest_handlers(monkeypatch: pytest.MonkeyPatch) -> tuple[Any, dict]:
    """Stub the service, its config, CDM and proxy, and return the captured context."""
    from downstream.downloader.core.api import auth_policy, key_policy, service_launch, service_options
    from downstream.downloader.core.services import Services

    seen: dict = {}

    def instantiate(parent_ctx: click.Context, *a: Any) -> Any:
        seen["ctx"] = parent_ctx
        return SimpleNamespace(authenticate=lambda cookies, credential: None)

    monkeypatch.setattr(key_policy, "load_service_config", lambda tag: {})
    monkeypatch.setattr(auth_policy, "resolve_handler_proxy", lambda *a: (None, []))
    monkeypatch.setattr(service_launch, "load_full_cdm", lambda *a: None)
    monkeypatch.setattr(Services, "load", lambda tag: SimpleNamespace())
    monkeypatch.setattr(service_options, "instantiate_service", instantiate)
    return service_launch, seen


def rest_relay(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> click.Context:
    from downstream.downloader.core import remote_service
    from downstream.downloader.core.api import relay_pool

    rest_handlers(monkeypatch)
    monkeypatch.setattr(remote_service, "make_remote_service", lambda ctx, *a, **k: ctx)
    return relay_pool.relay_service({"service": "EXAMPLE"}, "server", None, "t").parent


def rest_list(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> click.Context:
    service_launch, seen = rest_handlers(monkeypatch)
    service_launch.launch_served(service_launch.LIST, {}, "EXAMPLE", "t", None)
    return seen["ctx"]


def rest_search(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> click.Context:
    from downstream.downloader.core.api import service_options
    from downstream.downloader.core.api.errors import APIError

    service_launch, seen = rest_handlers(monkeypatch)

    def instantiate(parent_ctx: click.Context, *a: Any) -> Any:
        seen["ctx"] = parent_ctx
        raise Stop

    monkeypatch.setattr(service_options, "instantiate_service", instantiate)
    with pytest.raises(APIError):
        service_launch.run_service_search({}, "EXAMPLE", "query")
    return seen["ctx"]


def rest_session(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> click.Context:
    _, seen = rest_handlers(monkeypatch)
    launch_session("EXAMPLE", "t", {})
    return seen["ctx"]


def rest_job(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> click.Context:
    from downstream.downloader.commands import dl as dl_module
    from downstream.downloader.core.api import download_manager

    class FakeDl:
        cli = dl_module.dl.cli

        def __init__(self, ctx: click.Context, **kwargs: Any) -> None:
            raise Stop(ctx)

    monkeypatch.setattr(dl_module, "dl", FakeDl)
    with pytest.raises(Stop) as stopped:
        download_manager.perform_download("job-1", "EXAMPLE", "t1", {})
    return stopped.value.args[0]


SERVED_LOGIN: LaunchKeys = {"served": True, "cookies_supplied": False}


@pytest.mark.parametrize(
    ("build", "expected"),
    [
        (cli_dl, {"proxy_arg": "us", "proxy_query": "us"}),
        (cli_search, {"proxy_arg": "us", "proxy_query": "us"}),
        (rest_relay, {"served": True, "client_argv": "serve (REST API)"}),
        (rest_list, SERVED_LOGIN),
        (rest_search, SERVED_LOGIN),
        (rest_session, {**SERVED_LOGIN, "client_device": False, "client_identity": False}),
        (rest_job, {"client_argv": "serve (REST API) download job job-1"}),
    ],
    ids=lambda v: v.__name__ if callable(v) else "",
)
@pytest.mark.usefixtures("example_service")
def test_each_builder_sets_its_launch_keys(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    build: Callable[[pytest.MonkeyPatch, Path], click.Context],
    expected: LaunchKeys,
) -> None:
    params = build(monkeypatch, tmp_path).params
    assert {key: params[key] for key in LaunchKeys.__annotations__ if key in params} == expected


def served_paths(monkeypatch: pytest.MonkeyPatch) -> dict[str, Callable[[dict], click.Context]]:
    """Each served builder, as a function of the request body to the parent context its service gets."""
    from downstream.downloader.core import remote_service
    from downstream.downloader.core.api import relay_pool, service_options

    service_launch, seen = rest_handlers(monkeypatch)
    monkeypatch.setattr(remote_service, "make_remote_service", lambda ctx, *a, **k: ctx)

    def instantiate(parent_ctx: click.Context, *a: Any) -> Any:
        seen["ctx"] = parent_ctx
        return SimpleNamespace(authenticate=lambda cookies, credential: None, search=lambda: iter(()))

    monkeypatch.setattr(service_options, "instantiate_service", instantiate)

    def captured(call: Callable[[], Any]) -> click.Context:
        call()
        return seen["ctx"]

    return {
        "relay": lambda data: relay_pool.relay_service(data, "server", None, "t").parent,
        "list": lambda data: captured(
            lambda: service_launch.launch_served(service_launch.LIST, data, "EXAMPLE", "t", None)
        ),
        "search": lambda data: captured(lambda: service_launch.run_service_search(data, "EXAMPLE", "query")),
        "session": lambda data: captured(lambda: launch_session("EXAMPLE", "t", data)),
    }


@pytest.mark.parametrize("path", ["relay", "list", "search", "session"])
def test_every_served_path_takes_its_dl_options_from_the_served_plan(
    monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    from downstream.downloader.core.tracks import Video

    data = {"service": "EXAMPLE", "service_params": {}, "range_": ["DV"], "dl_params": {"a_lang": ["en"]}}
    params = served_paths(monkeypatch)[path](data).params
    assert (params["range_"], params["a_lang"], params["served"]) == ([Video.Range.DV], ["en"], True)


@pytest.mark.parametrize("path", ["relay", "list", "search", "session"])
def test_every_served_path_refuses_an_unknown_range(monkeypatch: pytest.MonkeyPatch, path: str) -> None:
    from downstream.downloader.core.api.errors import APIError
    from downstream.downloader.core.remote_protocol import APIErrorCode

    with pytest.raises(APIError) as exc:
        served_paths(monkeypatch)[path]({"service": "EXAMPLE", "service_params": {}, "range_": ["NOPE"]})
    assert exc.value.error_code is APIErrorCode.INVALID_PARAMETERS


def test_a_relay_session_is_pooled_per_dl_selection() -> None:
    from downstream.downloader.core.api.relay_pool import remote_pool_key

    data = {"service": "EXAMPLE", "dl_params": {"a_lang": ["en"]}}
    keys = {
        remote_pool_key(d, "server", {}, None, "t", None) for d in (data, {**data, "dl_params": {"a_lang": ["fr"]}})
    }
    assert len(keys) == 2
