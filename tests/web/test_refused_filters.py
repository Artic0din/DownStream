"""A service that refuses the codec or range filters of a track listing (#288), by every way a listing is asked for."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable, Iterator
from threading import Thread
from types import SimpleNamespace
from typing import Any

import pytest
import requests
from aiohttp import web

from downstream.downloader.core import remote_service
from downstream.downloader.core.api import (
    auth_policy,
    download_worker,
    relay_pool,
    service_launch,
    service_options,
    session_store,
)
from downstream.downloader.core.api.auth_policy import api_key_authentication
from downstream.downloader.core.api.errors import EngineError
from downstream.downloader.core.api.job_channel import JobPayload, WorkerResult
from downstream.downloader.core.api.routes import setup_routes
from downstream.downloader.core.cacher import Cacher
from downstream.downloader.core.config import config
from downstream.downloader.core.engine import EmbeddedEngine, EngineConfig, FakeEngine, RemoteWorkerEngine, TrackList
from downstream.downloader.core.engine.sync_adapter import SyncEngine, get_default_loop_bridge
from downstream.downloader.core.service import Service, TrackRequest
from downstream.downloader.core.services import Services
from downstream.downloader.core.title_source import TitleSource
from downstream.downloader.core.titles import Episode, Series
from downstream.downloader.core.tracks import Chapters, Tracks, Video
from downstream.downloader.core.utils import ip_info
from downstream.services.AMZN import AMZN
from downstream.services.STAN import STAN
from downstream.web import quality, sync
from tests.downloader.remote.sessions import stub_service_build
from tests.web.test_sync import episode, load

KEY = "refused-filters-key"
BATCH = ["S01E01", "S01E02"]
AV1_ONLY = {"name": "AV1 only", "steps": [{"codec": "AV1", "range": "", "min": 0, "max": 0}]}
OTHER_FAILURES = [
    Exception("Invalid credentials provided"),
    Exception("Not available in your region"),
    ConnectionError("Connection refused"),
]
REFUSED_LADDER = {"AMZN": quality.EVERY_TRACK, "STAN": AV1_ONLY}


def no_manifest() -> Exception:
    return ValueError("Amazon returned no DASH manifest")


def amazon_refusal() -> Exception:
    hdr = SimpleNamespace(track_request=TrackRequest(ranges=[Video.Range.HDR10]))
    with pytest.raises(ValueError, match="SDR video only") as caught:
        AMZN._streaming_technology(hdr)  # type: ignore[arg-type]
    return caught.value


class Accepted(Exception):
    """The adapter's own filter check let the request through."""


class StandIn(TitleSource):
    """An adapter that checks filters with AMZN's or STAN's own code and answers every accepted request itself."""

    drm_type = "Widevine"
    tag = "AMZN"
    failing: dict[int, Callable[[], Exception]] = {}
    asked: list[dict[str, Any]] = []
    get_tracks_for_variants = Service.get_tracks_for_variants

    def __init__(self, parent: Any) -> None:
        params = parent.params
        self.ctx = SimpleNamespace(parent=parent)  # type: ignore[assignment]
        self.log = logging.getLogger("stand-in")
        self.session = requests.Session()
        self.cache = Cacher(self.tag)
        self._input_bridge: Any = None
        self._auth = SimpleNamespace(prepare_stream_allocation=self.accept)
        self.track_request = TrackRequest(
            codecs=list(params.get("vcodec") or []),
            ranges=list(params.get("range_") or []) or [Video.Range.SDR],
            best_available=bool(params.get("best_available")),
            range_fallback=bool(params.get("range_fallback")),
        )
        self.asked.append({"codecs": self.track_request.codecs, "range_fallback": self.track_request.range_fallback})

    @staticmethod
    def accept() -> None:
        raise Accepted

    def authenticate(self, cookies: Any = None, credential: Any = None) -> None:
        return None

    def get_titles(self) -> Series:
        return Series([Episode(id_=f"ep-{n}", service=StandIn, title="Show", season=1, number=n) for n in (1, 2)])

    def content(self, title: Episode) -> Tracks:
        if failure := self.failing.get(getattr(title, "number", 1)):  # a film has none
            raise failure()
        return Tracks(
            Video(
                url=f"https://cdn.example/{title.id}.mp4",
                language="en",
                codec=Video.Codec.AVC,
                range_=Video.Range.SDR,
                width=1920,
                height=1080,
                bitrate=8_000_000,
                id_=f"{title.id}-video",
            )
        )

    def variant(self, title: Episode, codec: Any, range_: Any) -> Tracks:
        try:
            STAN._get_tracks_variant(self, title, codec, range_)  # type: ignore[arg-type]
        except Accepted:
            return self.content(title)
        raise AssertionError("STAN answered without a stream")

    def get_tracks(self, title: Episode) -> Tracks:
        if self.tag == "STAN":
            return self.get_tracks_for_variants(title, self.variant)  # type: ignore[arg-type, misc]
        tracks = self.content(title)  # as AMZN, which asks for the title's playback envelope before its filter check
        AMZN._streaming_technology(self)  # type: ignore[arg-type]
        return tracks

    def get_chapters(self, title: Episode) -> Chapters:
        return Chapters()


@pytest.fixture(params=["AMZN", "STAN"])
def adapter(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> type[StandIn]:
    monkeypatch.setattr(StandIn, "tag", request.param)
    monkeypatch.setattr(StandIn, "failing", {})
    monkeypatch.setattr(StandIn, "asked", [])
    monkeypatch.setattr(config, "credentials", {})
    monkeypatch.setattr(config.directories, "cache", tmp_path / "cache")
    monkeypatch.setattr(config.directories, "cookies", tmp_path / "cookies")
    monkeypatch.setattr(auth_policy, "validate_service", lambda service, policy=None: service)
    monkeypatch.setattr(auth_policy, "resolve_handler_proxy", lambda *args: (None, []))
    monkeypatch.setattr(auth_policy, "server_account_for", lambda *args: False)
    monkeypatch.setattr(service_launch, "server_login_material", lambda *args: (None, None))
    monkeypatch.setattr(Services, "load", lambda service: StandIn)
    stub_service_build(monkeypatch, lambda: None)
    monkeypatch.setattr(service_options, "instantiate_service", lambda parent, *args: StandIn(parent))
    return StandIn


@pytest.fixture
def server(adapter: type[StandIn], monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    """The real REST routes on a loopback port: a remote worker, and the far end of a relay."""
    monkeypatch.setattr(session_store, "session_store", None)
    monkeypatch.setattr(config, "serve", {})
    app = web.Application(middlewares=[api_key_authentication])
    app["config"] = {"users": [KEY]}
    setup_routes(app)

    async def close_store(_: web.Application) -> None:
        await session_store.get_session_store().close()

    app.on_cleanup.append(close_store)
    loop = asyncio.new_event_loop()
    runner = web.AppRunner(app)
    loop.run_until_complete(runner.setup())
    loop.run_until_complete(web.TCPSite(runner, "127.0.0.1", 0).start())
    thread = Thread(target=loop.run_forever, daemon=True)
    thread.start()
    host, port = runner.addresses[0][:2]
    try:
        yield f"http://{host}:{port}"
    finally:
        asyncio.run_coroutine_threadsafe(runner.cleanup(), loop).result(10)
        loop.call_soon_threadsafe(loop.stop)
        thread.join(10)
        loop.close()


@pytest.fixture(params=["engine", "http", "relay"])
def route(
    request: pytest.FixtureRequest, adapter: type[StandIn], monkeypatch: pytest.MonkeyPatch
) -> Iterator[SimpleNamespace]:
    """A way to ask: this process's engine, a remote worker's REST API, or a ``remote_services`` relay."""
    extra: dict[str, Any] = {}
    engine: Any = EmbeddedEngine()
    if request.param != "engine":
        url = request.getfixturevalue("server")
        if request.param == "http":
            engine = RemoteWorkerEngine(url, api_key=KEY, name="worker")
        else:
            extra = {"remote": "far"}
            monkeypatch.setattr(config, "remote_services", {"far": {"url": url, "api_key": KEY}})
            monkeypatch.setattr(remote_service, "remote_service_list", lambda name: [{"tag": adapter.tag}])
            monkeypatch.setattr(relay_pool, "_remote_pool", {})
    bridged = SyncEngine(engine)
    yield SimpleNamespace(name=request.param, engine=bridged, extra=extra)
    leases = list(relay_pool._remote_pool.values())
    relay_pool.close_remote_services([lease.service for lease in leases if lease.service])
    if request.param == "http":
        get_default_loop_bridge().run(engine.close())


def ask(route: SimpleNamespace, wanted: list[str], ladder: dict | None, adapter: type[StandIn]) -> list[dict]:
    """The episodes as DownStream's own caller gets them."""
    request = {"service": adapter.tag, "title_id": "show", "wanted": wanted, **route.extra}
    return sync.list_tracks({"service": adapter.tag}, {}, request, ladder, route.engine)


def refusal(route: SimpleNamespace, wanted: list[str], adapter: type[StandIn]) -> EngineError:
    """The error of one filtered listing, with no caller to retry it."""
    filters = {"service_params": {}, "range_": ["DV", "HDR10"], "vcodec": ["AV1"], "range_fallback": True}
    with pytest.raises(EngineError) as caught:
        route.engine.catalogue.list_tracks(adapter.tag, "show", wanted=wanted, options={**filters, **route.extra})
    return caught.value


def numbers(episodes: list[dict]) -> list[int]:
    return [ep["title"]["number"] for ep in episodes if ep["video"]]


def test_a_batch_refused_for_its_filters_is_listed_again_without_them(
    route: SimpleNamespace, adapter: type[StandIn]
) -> None:
    assert numbers(ask(route, BATCH, REFUSED_LADDER[adapter.tag], adapter)) == [1, 2]
    assert [plan["range_fallback"] for plan in adapter.asked] == [True, False]


def test_a_batch_refused_for_its_filters_has_one_code_on_every_route(
    route: SimpleNamespace, adapter: type[StandIn]
) -> None:
    error = refusal(route, BATCH, adapter)
    assert (error.code, error.http_status) == ("FILTERS_REJECTED", 400)
    assert error.details["refused_episodes"] == ["S1E01", "S1E02"]
    assert error.details["unavailable_episodes"] == []
    assert error.message.startswith(
        f"{adapter.tag} refused the codec or range for S1E01, S1E02. Ask again without vcodec and range_."
    )


def test_one_refused_episode_names_the_reason_and_what_to_do(route: SimpleNamespace, adapter: type[StandIn]) -> None:
    reason = {"AMZN": "Amazon playback currently supports AVC", "STAN": "Stan web playback currently supports SDR"}
    assert (
        "The streaming service refused the codec or range. "
        f"Leave both out, or choose ones it offers: {reason[adapter.tag]} video only"
    ) in refusal(route, ["S01E01"], adapter).message


def test_a_batch_without_manifests_is_asked_for_once(route: SimpleNamespace, adapter: type[StandIn]) -> None:
    adapter.failing = {1: no_manifest, 2: no_manifest}
    assert numbers(ask(route, BATCH, quality.EVERY_TRACK, adapter)) == []
    assert len(adapter.asked) == 1


@pytest.mark.parametrize("adapter", ["AMZN"], indirect=True)
def test_a_batch_without_manifests_is_still_no_content(route: SimpleNamespace, adapter: type[StandIn]) -> None:
    adapter.failing = {1: no_manifest, 2: no_manifest}
    error = refusal(route, BATCH, adapter)
    assert (error.code, error.http_status) == ("NO_CONTENT", 404)
    assert error.details["unavailable_episodes"] == ["S1E01", "S1E02"]
    assert ask(route, BATCH, quality.EVERY_TRACK, adapter) == []


@pytest.mark.parametrize("adapter", ["AMZN"], indirect=True)
def test_a_mixed_batch_keeps_the_refused_episode(route: SimpleNamespace, adapter: type[StandIn]) -> None:
    adapter.failing = {2: no_manifest}
    error = refusal(route, BATCH, adapter)
    assert error.code == "FILTERS_REJECTED"
    assert error.details["refused_episodes"] == ["S1E01"]
    assert error.details["unavailable_episodes"] == ["S1E02"]
    adapter.asked.clear()
    assert numbers(ask(route, BATCH, quality.EVERY_TRACK, adapter)) == [1]
    assert len(adapter.asked) == 2


@pytest.mark.parametrize("adapter", ["AMZN"], indirect=True)
@pytest.mark.parametrize("failure", [no_manifest, amazon_refusal], ids=["no-manifest", "refused"])
def test_a_batch_with_a_success_lists_it_and_names_the_rest(
    route: SimpleNamespace, adapter: type[StandIn], failure: Callable[[], Exception]
) -> None:
    adapter.failing = {2: failure}
    found = route.engine.catalogue.list_tracks(adapter.tag, "show", wanted=BATCH, options=route.extra)
    assert numbers(found.raw["episodes"]) == [1]
    assert found.raw["unavailable_episodes"] == ["S1E02"]


def test_one_episode_refused_for_its_filters_is_listed_again_without_them(
    route: SimpleNamespace, adapter: type[StandIn]
) -> None:
    [episode] = ask(route, ["S01E01"], REFUSED_LADDER[adapter.tag], adapter)
    assert episode["title"]["number"] == 1 and episode["video"]
    assert len(adapter.asked) == 2


@pytest.mark.parametrize("adapter", ["AMZN"], indirect=True)
def test_one_episode_without_a_manifest_is_asked_for_once(route: SimpleNamespace, adapter: type[StandIn]) -> None:
    adapter.failing = {1: no_manifest}
    with pytest.raises(EngineError, match="no DASH manifest"):
        ask(route, ["S01E01"], quality.EVERY_TRACK, adapter)
    assert len(adapter.asked) == 1


@pytest.mark.parametrize("adapter", ["AMZN"], indirect=True)
@pytest.mark.parametrize("failure", OTHER_FAILURES, ids=["sign-in", "region", "network"])
def test_a_sign_in_region_or_network_failure_is_never_a_refusal(
    route: SimpleNamespace, adapter: type[StandIn], failure: Exception
) -> None:
    adapter.failing = {1: lambda: failure, 2: lambda: failure}
    assert refusal(route, BATCH, adapter).code != "FILTERS_REJECTED"
    adapter.asked.clear()
    ask(route, BATCH, quality.EVERY_TRACK, adapter)
    assert len(adapter.asked) == 1

    adapter.failing = {2: lambda: failure}  # beside a refused episode: named apart from it
    mixed = refusal(route, BATCH, adapter)
    assert mixed.details["refused_episodes"] == ["S1E01"]
    assert mixed.details["unavailable_episodes"] == ["S1E02"]


@pytest.fixture(params=["local", "relay"])
def work(
    request: pytest.FixtureRequest, adapter: type[StandIn], monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> Callable[[dict[str, Any]], WorkerResult]:
    """Fail a job in the worker's own code against the stand-in, here or through a ``remote_services`` relay."""
    remote: dict[str, Any] = {}
    if request.param == "relay":
        remote = {"remote": "far"}
        far = {"url": request.getfixturevalue("server"), "api_key": KEY}
        monkeypatch.setattr(config, "remote_services", {"far": far})
        monkeypatch.setattr(remote_service, "remote_service_list", lambda name: [{"tag": adapter.tag}])
    monkeypatch.setattr(ip_info, "get_ip_info", lambda *args, **kwargs: None)
    monkeypatch.setattr(download_worker, "relay_prompts", lambda *args, **kwargs: None)
    monkeypatch.setattr(config.directories, "temp", tmp_path / "temp")
    monkeypatch.setattr(config, "output_template", {"series": "{title}", "movies": "{title}"})

    def run(params: dict[str, Any]) -> WorkerResult:
        params = {k: v for k, v in params.items() if k not in ("service", "title_id", "output_dir")} | remote
        payload, result = tmp_path / "payload.json", tmp_path / "result.json"
        payload.write_text(json.dumps(vars(JobPayload("job", adapter.tag, "show", params))))
        assert download_worker.main(["worker", str(payload), str(result)]) == 1
        return WorkerResult(**json.loads(result.read_text()))

    return run


@pytest.fixture
def downloads(
    work: Callable[[dict[str, Any]], WorkerResult],
    adapter: type[StandIn],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> Callable[[dict[str, Any]], list[list[str]]]:
    """Download one episode with a ladder that tries its unlisted first step, and give the codecs of each job.

    The first job is the worker's own.
    """
    module = load(tmp_path, monkeypatch)
    monkeypatch.setattr(module, "no_cdm", lambda *args, **kwargs: "")

    def run(step: dict[str, Any]) -> list[list[str]]:
        listed = {"video": [{"height": 1080, "codec": "AVC", "range": "SDR"}]}
        engine = FakeEngine(services=[{"tag": adapter.tag, "cli_params": []}], config=EngineConfig(dl={}, cdm={}))
        engine.on_call("catalogue.list_tracks", lambda *args, **kwargs: TrackList(raw={"episodes": [listed]}))
        module.set_engine(engine.sync())
        settings = module.read_file()
        steps = [step, {"codec": "AVC", "range": "SDR", "min": 1080, "max": 1080}]
        settings["quality_ladders"] = [{"name": "unlisted first", "blind": True, "steps": steps}]
        settings["series"][111] = {
            "service": adapter.tag,
            "title": "show",
            "ladder": "unlisted first",
            "options": {"--best-available": True},
        }
        asked: list[list[str]] = []

        def job(payload: dict[str, Any], run: Any = None) -> list[str]:
            asked.append(payload["vcodec"])
            if len(asked) > 1:
                return []
            result = work({**payload, "wanted": ["S01E01"]})
            raise module.JobFailed(str(result.message), error_code=str(result.error_code))

        monkeypatch.setattr(module, "run_job_retrying", job)
        module.sync(settings, {}, [episode(111, 1, 1)], manual=True, kind="manual")
        return asked

    return run


@pytest.mark.parametrize("adapter", ["STAN"], indirect=True)
@pytest.mark.parametrize("codec, range_", [("AV1", "SDR"), ("HEVC", "HDR10")], ids=["codec", "range"])
def test_a_download_whose_unlisted_step_is_refused_takes_the_listed_step(
    downloads: Callable[[dict[str, Any]], list[list[str]]], codec: str, range_: str
) -> None:
    assert downloads({"codec": codec, "range": range_, "min": 1080, "max": 1080}) == [[codec], ["AVC"]]


@pytest.mark.parametrize("adapter", ["AMZN"], indirect=True)
@pytest.mark.parametrize("failure", OTHER_FAILURES, ids=["sign-in", "region", "network"])
def test_a_download_that_fails_for_another_reason_never_takes_the_listed_step(
    downloads: Callable[[dict[str, Any]], list[list[str]]], adapter: type[StandIn], failure: Exception
) -> None:
    adapter.failing = {1: lambda: failure}
    assert downloads({"codec": "HEVC", "range": "SDR", "min": 1080, "max": 1080}) == [["HEVC"]]
