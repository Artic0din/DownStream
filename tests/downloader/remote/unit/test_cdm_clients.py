"""The client kinds a run can license with reach the service, and the kind the service reports crosses a remote session."""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import click
import pytest
import requests

from tests.downloader.remote.key_source import remote_keys
from tests.downloader.remote.sessions import launch_session, stub_service_build
from tests.downloader.remote.unit.test_session_plugins import sent_create
from downstream.downloader.core.api import (
    auth_policy,
    key_policy,
    server_keys,
    service_launch,
    service_options,
    session_handlers,
)
from downstream.downloader.core.api import session_store as store_mod
from downstream.downloader.core.api.errors import APIError
from downstream.downloader.core.api.key_policy import KeyPolicy
from downstream.downloader.core.cdm.choice import choose_cdm, reported_client
from downstream.downloader.core.config import config
from downstream.downloader.core.engine import EmbeddedEngine
from downstream.downloader.core.remote_protocol import APIErrorCode, LicensingMode, Licensor
from downstream.downloader.core.service import Service
from downstream.downloader.core.services import Services
from downstream.downloader.core.tracks import Audio, Tracks
from downstream.downloader.core.utils.click_types import ContextData

pytestmark = pytest.mark.unit

KEY_CDM = {"EXAMPLE": {"TV": "pr_tv"}}


class KindService(Service):
    """A service that reads its client kinds first thing in ``__init__``, before ``Service.__init__``."""

    def __init__(self, ctx: click.Context) -> None:
        self.seen = self.cdm_clients

    def get_titles(self) -> Any:
        raise NotImplementedError

    def get_tracks(self, title: Any) -> Any:
        raise NotImplementedError

    def get_chapters(self, title: Any) -> Any:
        raise NotImplementedError


def test_an_entry_gives_its_client_kinds_in_lower_case_without_systems_qualities_or_empty_values() -> None:
    entry = {"TV": "pr_tv", "Web": None, "phone": "wv_phone", "<=1080": "wv_sd", "2160": "pr_uhd", "default": "wv_def"}

    assert choose_cdm({"EXAMPLE": entry}, "EXAMPLE").clients == ("tv", "phone")
    assert choose_cdm({"EXAMPLE": {"widevine": "wv_dev", "tv": "pr_tv"}}, "EXAMPLE").clients == ()


def test_the_service_has_its_client_kinds_before_its_init_runs() -> None:
    ctx = SimpleNamespace(obj=ContextData(config={}, cdm=None, proxy_providers=[], cdm_clients=("tv", "web")))

    assert KindService(ctx).seen == ("tv", "web")  # type: ignore[arg-type]
    assert KindService(SimpleNamespace(obj=None)).seen == ()  # type: ignore[arg-type]


def launched_kinds(monkeypatch: pytest.MonkeyPatch, licensor: Licensor, sent: tuple[str, ...] | None) -> Any:
    """The client kinds that the service of a remote session reads, on a server whose API key maps EXAMPLE by kind."""
    seen: dict[str, Any] = {}
    monkeypatch.setattr(config, "cdm", {}, raising=False)
    monkeypatch.setattr(key_policy, "load_service_config", lambda tag: {})
    monkeypatch.setattr(service_launch, "load_full_cdm", lambda *a, **k: None)
    monkeypatch.setattr(Services, "load", lambda tag: SimpleNamespace())

    def instantiate(parent_ctx: click.Context, *rest: Any) -> Any:
        seen["kinds"] = parent_ctx.obj.cdm_clients
        return SimpleNamespace()

    monkeypatch.setattr(service_options, "instantiate_service", instantiate)
    policy = KeyPolicy({"cdm": KEY_CDM})
    launch_session("EXAMPLE", "t", {"cdm_type": "widevine"}, licensor=licensor, policy=policy, cdm_clients=sent)
    return seen["kinds"]


@pytest.mark.parametrize(
    ("licensor", "sent", "kinds"),
    [
        (Licensor.SERVER_CDM, None, ("tv",)),
        (Licensor.SERVER_CDM, ("web",), ("tv",)),
        (Licensor.CLIENT_DEVICE, ("web",), ("web",)),
        (Licensor.CLIENT_DEVICE, (), ()),
        (Licensor.CLIENT_DEVICE, None, ("tv",)),
    ],
    ids=["server-cdm", "server-cdm-ignores-the-client", "client-device", "client-device-no-kinds", "older-client"],
)
def test_the_service_on_the_server_reads_the_kinds_of_the_entry_that_licenses(
    monkeypatch: pytest.MonkeyPatch, licensor: Licensor, sent: tuple[str, ...] | None, kinds: tuple[str, ...]
) -> None:
    assert launched_kinds(monkeypatch, licensor, sent) == kinds


def test_the_create_body_carries_the_client_kinds_and_the_server_reads_them_back() -> None:
    body = json.loads(json.dumps(sent_create(lambda system, quality=None: None, kinds=("tv", "web"))))

    assert body["cdm_clients"] == ["tv", "web"]
    assert service_launch.client_kinds(body["cdm_clients"]) == ("tv", "web")


def test_the_create_route_reads_the_kinds_of_a_literal_body(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    seen: dict[str, Any] = {}

    class Built:
        _input_bridge = None
        log = None
        cache = None

        def authenticate(self, cookies: Any, credential: Any) -> None:
            pass

    def instantiate(parent_ctx: click.Context, *rest: Any, **kwargs: Any) -> Any:
        seen["kinds"] = parent_ctx.obj.cdm_clients
        return Built()

    monkeypatch.setattr(config.directories, "cache", tmp_path)
    monkeypatch.setattr(auth_policy, "validate_service", lambda service, policy=None: service)
    monkeypatch.setattr(auth_policy, "resolve_handler_proxy", lambda *args: (None, []))
    monkeypatch.setattr(auth_policy, "server_account_for", lambda *args: False)
    monkeypatch.setattr(Services, "load", lambda service: Built)
    monkeypatch.setattr(key_policy, "load_service_config", lambda tag: {})
    monkeypatch.setattr(service_launch, "load_full_cdm", lambda *a, **k: None)
    monkeypatch.setattr(service_launch, "client_device_cdm", lambda *a: None)
    monkeypatch.setattr(service_options, "instantiate_service", instantiate)
    monkeypatch.setattr(
        service_launch, "follow_served_client", lambda service: seen.setdefault("follows", []).append(service)
    )
    options = {
        "session_id": "0b7c1f4e-2a4d-4e8b-9c51-3f6a2d9e8b10",
        "server_cdm": False,
        "cdm_type": "widevine",
        "cdm_clients": ["TV", "web"],
    }

    async def run() -> None:
        created = await EmbeddedEngine().auth.create_session("EXAMPLE", title_id="t", options=options)
        store = store_mod.get_session_store()
        await asyncio.gather(*store._logins)
        await store.delete(created.session_id)

    asyncio.run(run())
    assert seen["kinds"] == ("tv", "web")
    assert len(seen["follows"]) == 2


def test_the_server_keeps_no_quality_key_or_default_of_the_sent_kinds() -> None:
    assert service_launch.client_kinds(["TV", "default", ">=1080", "2160", "web"]) == ("tv", "web")


@pytest.mark.parametrize("sent", ["tv", [1], [""], ["x" * 65], ["tv"] * 33])
def test_a_malformed_kind_list_is_refused(sent: Any) -> None:
    with pytest.raises(APIError) as e:
        service_launch.client_kinds(sent)
    assert e.value.error_code == APIErrorCode.INVALID_INPUT


def tracks_reply(service_kind: Any, policy: KeyPolicy | None = None) -> dict:
    """The tracks reply of a server whose service reports ``service_kind`` in ``cdm_client``, for the API key ``policy``."""
    service = SimpleNamespace(
        fairplay_bridge=lambda: None,
        session=requests.Session(),
        ctx=SimpleNamespace(obj=SimpleNamespace(cdm_for=None)),
        get_tracks=lambda title: Tracks(),
        get_chapters=lambda title: [],
        LICENSE_FIRST=False,
        cdm_client=service_kind,
        cdm_clients=("tv", "web"),
    )

    async def run() -> dict:
        store = store_mod.get_session_store()
        entry = await store.create(service_tag="EXAMPLE", service_instance=service, session_id="kind", policy=policy)
        entry.presence.attached()
        entry.title_map = {"t1": "Title"}
        try:
            return json.loads((await session_handlers.session_tracks_handler({"title_id": "t1"}, "kind")).body)
        finally:
            await store.delete("kind")

    return asyncio.run(run())


def client_kind(reply: dict) -> Any:
    """The ``cdm_client`` that a client-device RemoteService takes from a tracks ``reply``."""
    remote = remote_keys(server_cdm=False)
    remote.client = SimpleNamespace(post=lambda *a, **kw: reply)
    remote.session_call = lambda call: call("kind")
    remote.server_draining = lambda: False
    remote.session = requests.Session()
    remote._tracks_by_title, remote._chapters_by_title, remote._title_alias = {}, {}, {}
    remote._sample_decrypt_tracks = set()
    remote.get_tracks(SimpleNamespace(id="t1"))
    return remote.cdm_client


@pytest.mark.parametrize(("kind", "sent"), [("tv", "tv"), (None, None), ("alice", None)])
def test_the_client_takes_the_kind_the_service_on_the_server_reports(
    monkeypatch: pytest.MonkeyPatch, kind: str | None, sent: str | None
) -> None:
    monkeypatch.setattr(store_mod.bus, "publish", lambda topic, data: None)
    reply = tracks_reply(kind)

    assert reply.get("cdm_client") == sent
    assert client_kind(reply) == sent


def test_the_client_reads_the_kind_of_a_literal_tracks_reply() -> None:
    base = {"video": [], "audio": [], "subtitles": [], "chapters": []}

    assert client_kind({**base, "cdm_client": "tv"}) == "tv"
    assert client_kind(base) is None
    assert client_kind({**base, "cdm_client": ["tv"]}) is None


def test_a_kind_with_no_device_names_the_service_and_the_kind(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config, "cdm", {}, raising=False)
    policy = KeyPolicy({"cdm": {"EXAMPLE": {"web": "wv_web"}}})

    with pytest.raises(APIError) as e:
        server_keys.resolve_device_name(policy, "playready", "EXAMPLE", "tv")
    assert e.value.message == "No PlayReady device configured for EXAMPLE client tv for this API key"


@pytest.mark.parametrize(("kind", "system"), [("tv", "playready"), ("web", "widevine")])
def test_the_tracks_reply_names_the_drm_system_of_the_device_of_the_kind(
    monkeypatch: pytest.MonkeyPatch, kind: str, system: str
) -> None:
    monkeypatch.setattr(store_mod.bus, "publish", lambda topic, data: None)
    monkeypatch.setattr(config, "cdm", {}, raising=False)
    monkeypatch.setattr(server_keys, "device_system", lambda name, _: {"wv": "widevine", "pr": "playready"}[name[:2]])
    policy = KeyPolicy({"cdm": {"EXAMPLE": {"tv": "pr_tv", "web": "wv_web"}}})

    assert tracks_reply(kind, policy)["server_cdm_type"] == system


def relayed_device(call: dict[str, Any]) -> dict[str, Any]:
    """A client that loads its device for the kind the server relays: its facts name the kind."""
    assert call["op"] == "follow"
    return {"cdm_type": "widevine", "cdm_device_type": f"dev_{call['client']}"}


def followed_devices(monkeypatch: pytest.MonkeyPatch, licensor: Licensor) -> tuple[list[Any], int]:
    """A remote session whose service sets ``cdm_client`` to tv in ``__init__``: the device it reads at each step, and the loads."""
    loads: list[str | None] = []
    monkeypatch.setattr(config, "cdm", {}, raising=False)
    monkeypatch.setattr(key_policy, "load_service_config", lambda tag: {})
    monkeypatch.setattr(service_launch, "client_device_cdm", lambda data, *a: data.get("cdm_device_type", "stand_in"))
    monkeypatch.setattr(Services, "load", lambda tag: SimpleNamespace())

    def load(service: str, profile: Any, cdm_type: Any, cfg: Any, cdm_client: str | None = None) -> Any:
        loads.append(cdm_client)
        return choose_cdm(cfg.cdm, service, client=cdm_client).name

    def instantiate(parent_ctx: click.Context, *rest: Any) -> Any:
        return SimpleNamespace(cdm_client="tv", cdm_clients=("tv", "web"), ctx=SimpleNamespace(obj=parent_ctx.obj))

    monkeypatch.setattr(service_launch, "load_full_cdm", load)
    monkeypatch.setattr(service_options, "instantiate_service", instantiate)
    policy = KeyPolicy({"cdm": {"EXAMPLE": {"tv": "pr_tv", "web": "wv_web", "default": "wv_def"}}})
    bridge = SimpleNamespace(request_cdm=relayed_device)
    service = launch_session("EXAMPLE", "t", {}, licensor=licensor, policy=policy, input_bridge=bridge).service
    seen = [service.ctx.obj.cdm]
    for kind in ("web", "WEB", "alice", None):
        service.cdm_client = kind
        service_launch.follow_served_client(service)
        seen.append(service.ctx.obj.cdm)
    return seen, len(loads)


@pytest.mark.parametrize(
    ("licensor", "devices"),
    [
        (Licensor.SERVER_CDM, (["pr_tv", "wv_web", "wv_web", "wv_def", "wv_def"], 4)),
        (Licensor.CLIENT_DEVICE, (["stand_in", "dev_web", "dev_web", "dev_None", "dev_None"], 0)),
    ],
    ids=["server-device", "client-device"],
)
def test_the_device_the_service_reads_on_the_server_follows_its_kind(
    monkeypatch: pytest.MonkeyPatch, licensor: Licensor, devices: tuple[list[str], int]
) -> None:
    """The launch loads once, then each kind that names another device loads once; a kind not listed counts as none.

    A client-device session asks the client for its device of each new kind, and stands in for the device it loads.
    """
    assert followed_devices(monkeypatch, licensor) == devices


def test_a_client_that_cannot_follow_keeps_its_stand_in_and_is_asked_once_per_kind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked: list[Any] = []

    def refuse(call: dict[str, Any]) -> dict[str, Any]:
        asked.append(call["client"])
        raise RuntimeError("The client's CDM refused the call: unknown CDM call 'follow'")

    monkeypatch.setattr(service_launch, "client_device_cdm", lambda data, *a: "stand_in")
    service = served_follow(
        monkeypatch, lambda *a, **k: None, Licensor.CLIENT_DEVICE, {}, SimpleNamespace(request_cdm=refuse)
    )
    for kind in ("tv", "tv", None):
        service.cdm_client = kind
        service_launch.follow_served_client(service)

    assert asked == ["tv", None]
    assert service.ctx.obj.cdm == "stand_in"


def test_the_client_loads_its_device_for_the_relayed_kind_and_answers_its_facts() -> None:
    from pywidevine import DeviceTypes

    from downstream.downloader.core import remote_channel

    android = SimpleNamespace(is_playready=False, security_level=3, system_id=4464, device_type=DeviceTypes.ANDROID)
    remote = remote_keys(server_cdm=False, local_cdm="chrome")
    remote.log = logging.getLogger("test")
    remote.ctx.obj.cdm_clients = ("android", "web")
    remote.ctx.obj.follow_client = lambda served: setattr(
        served.ctx.obj, "cdm", android if reported_client(served) == "android" else "chrome"
    )

    answer = remote_channel.ServerMessages(remote).answer_cdm({"op": "follow", "client": "android"})

    assert remote.cdm_client == "android"
    assert remote.local_cdm is android
    assert answer == {
        "cdm_type": "widevine",
        "cdm_security_level": 3,
        "cdm_system_id": 4464,
        "cdm_device_type": "ANDROID",
    }


def test_a_client_with_no_way_to_follow_refuses_the_relayed_kind() -> None:
    from downstream.downloader.core import remote_channel

    remote = remote_keys(server_cdm=False, local_cdm="chrome")
    remote.log = logging.getLogger("test")

    assert "error" in remote_channel.ServerMessages(remote).answer_cdm({"op": "follow", "client": "android"})
    assert "error" in remote_channel.ServerMessages(remote).answer_cdm({"op": "follow", "client": ["android"]})
    assert remote.local_cdm == "chrome"


def test_the_tracks_route_follows_the_kind_after_get_tracks(monkeypatch: pytest.MonkeyPatch) -> None:
    followed: list[Any] = []
    monkeypatch.setattr(store_mod.bus, "publish", lambda topic, data: None)
    monkeypatch.setattr(service_launch, "follow_served_client", lambda service: followed.append(service.cdm_client))
    tracks_reply("tv")

    assert followed == ["tv"]


def test_a_kind_the_service_reports_counts_only_when_it_is_one_of_its_client_kinds() -> None:
    def kind(reported: Any) -> Any:
        return reported_client(SimpleNamespace(cdm_client=reported, cdm_clients=("tv",)))

    assert [kind("TV"), kind("alice"), kind("1080"), kind("default"), kind(None)] == ["tv", None, None, None, None]
    assert reported_client(SimpleNamespace(cdm_client="tv")) is None


def test_the_client_uses_a_reported_kind_only_when_its_own_entry_lists_it() -> None:
    remote = remote_keys(server_cdm=False)
    remote.ctx = SimpleNamespace(obj=SimpleNamespace(cdm_clients=("tv",)))
    remote.cdm_client = "TV"
    assert reported_client(remote) == "tv"

    remote.cdm_client = "tv\x1b[2J"
    assert reported_client(remote) is None


def test_a_list_follows_the_kind_after_authenticate(monkeypatch: pytest.MonkeyPatch) -> None:
    followed: list[Any] = []

    class Built:
        cdm_client = None

        def authenticate(self, cookies: Any, credential: Any) -> None:
            self.cdm_client = "tv"

    monkeypatch.setattr(service_launch, "follow_served_client", lambda service: followed.append(service.cdm_client))
    stub_service_build(monkeypatch, Built)
    monkeypatch.setattr(Services, "load", lambda tag: Built)
    service_launch.launch_served("list", {}, "EXAMPLE", "t", None)

    assert followed == [None, "tv"]


class TvAuthService(Service):
    """A service that picks its TV API from its client kinds in ``__init__`` and reads the device in ``authenticate``."""

    def __init__(self, ctx: Any) -> None:
        self.ctx = ctx
        if "tv" in self.cdm_clients:
            self.cdm_client = "tv"

    def authenticate(self, cookies: Any = None, credential: Any = None) -> None:
        self.seen = self.ctx.obj.cdm

    def get_titles(self) -> Any:
        raise NotImplementedError

    def get_tracks(self, title: Any) -> Any:
        raise NotImplementedError

    def get_chapters(self, title: Any) -> Any:
        raise NotImplementedError


@pytest.mark.parametrize(("licensor", "seen"), [(Licensor.SERVER_CDM, "pr_tv"), (Licensor.CLIENT_DEVICE, "stand_in")])
def test_a_served_service_that_sets_its_kind_in_init_reads_that_device_in_authenticate(
    monkeypatch: pytest.MonkeyPatch, licensor: Licensor, seen: str
) -> None:
    monkeypatch.setattr(config, "cdm", {}, raising=False)
    monkeypatch.setattr(key_policy, "load_service_config", lambda tag: {})
    monkeypatch.setattr(service_launch, "client_device_cdm", lambda *a: "stand_in")
    monkeypatch.setattr(Services, "load", lambda tag: TvAuthService)
    monkeypatch.setattr(
        service_launch,
        "load_full_cdm",
        lambda service, profile, cdm_type, cfg, cdm_client=None: choose_cdm(cfg.cdm, service, client=cdm_client).name,
    )
    monkeypatch.setattr(
        service_options, "instantiate_service", lambda parent_ctx, cls, *rest: cls(SimpleNamespace(obj=parent_ctx.obj))
    )
    policy = KeyPolicy({"cdm": {"EXAMPLE": {"tv": "pr_tv", "default": "wv_def"}}})

    service = launch_session("EXAMPLE", "t", {}, licensor=licensor, policy=policy, cdm_clients=("tv",)).service
    service.authenticate()

    assert service.seen == seen


def served_follow(
    monkeypatch: pytest.MonkeyPatch, load: Any, licensor: Licensor, data: dict, input_bridge: Any = None
) -> Any:
    """A launched session service with no kind yet, on an API key whose EXAMPLE entry maps tv, with ``load`` as load_full_cdm."""
    monkeypatch.setattr(config, "cdm", {}, raising=False)
    monkeypatch.setattr(key_policy, "load_service_config", lambda tag: {})
    monkeypatch.setattr(Services, "load", lambda tag: SimpleNamespace())
    monkeypatch.setattr(service_launch, "load_full_cdm", load)
    monkeypatch.setattr(
        service_options,
        "instantiate_service",
        lambda parent_ctx, *rest: SimpleNamespace(
            cdm_client=None, cdm_clients=("tv",), ctx=SimpleNamespace(obj=parent_ctx.obj)
        ),
    )
    policy = KeyPolicy({"cdm": {"EXAMPLE": {"tv": "pr_tv", "default": "wv_def"}}})
    bridge = {"input_bridge": input_bridge} if input_bridge else {}
    return launch_session("EXAMPLE", "t", data, licensor=licensor, policy=policy, **bridge).service


def test_a_failed_load_leaves_the_kind_to_follow_again(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[Any] = []

    def load(service: str, profile: Any, cdm_type: Any, cfg: Any, cdm_client: str | None = None) -> Any:
        calls.append(cdm_client)
        if len(calls) == 2:
            raise ValueError("EXAMPLE device file is unreadable")
        return choose_cdm(cfg.cdm, service, client=cdm_client).name

    service = served_follow(monkeypatch, load, Licensor.SERVER_CDM, {})
    service.cdm_client = "tv"
    with pytest.raises(ValueError):
        service_launch.follow_served_client(service)
    service_launch.follow_served_client(service)

    assert service.ctx.obj.cdm == "pr_tv"


def test_a_plugin_session_does_not_follow_the_kind(monkeypatch: pytest.MonkeyPatch) -> None:
    from downstream.downloader.core import plugins

    monkeypatch.setattr(plugins, "get", lambda name: object() if name == "example" else None)
    service = served_follow(monkeypatch, lambda *a, **k: "plugin_dev", Licensor.NO_DEVICE, {"cdm_type": "example"})

    assert service.ctx.obj.follow_client is None


def test_title_cdm_client_is_captured_under_work_and_survives_other_title_tracks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import downstream.downloader.core.cdm as cdm_mod

    monkeypatch.setattr(store_mod.bus, "publish", lambda topic, data: None)
    monkeypatch.setattr(config, "cdm", {}, raising=False)
    monkeypatch.setattr(server_keys, "device_system", lambda name, _: {"wv": "widevine", "pr": "playready"}[name[:2]])
    monkeypatch.setattr(cdm_mod, "load_cdm", lambda *a, **k: pytest.fail("Should not load CDM"))
    policy = KeyPolicy(
        {"devices": ["wv_web"], "playready_devices": ["pr_tv"], "cdm": {"EXAMPLE": {"tv": "pr_tv", "web": "wv_web"}}}
    )
    t1_track = Audio(id_="a-t1", url="https://example.invalid/t1.m3u8", language="en", codec=Audio.Codec.AAC)
    t2_track = Audio(id_="a-t2", url="https://example.invalid/t2.m3u8", language="en", codec=Audio.Codec.AAC)

    class TwoTitleService:
        cdm_client = None
        cdm_clients = ("tv", "web")
        LICENSE_FIRST = False
        session = requests.Session()
        ctx = SimpleNamespace(obj=SimpleNamespace(cdm_for=None))

        def fairplay_bridge(self) -> Any:
            return None

        def decrypts_samples(self, track: Any) -> bool:
            return False

        def get_tracks(self, title: Any) -> Tracks:
            self.cdm_client = "tv" if title == "t1" else "web"
            return Tracks([t1_track if title == "t1" else t2_track])

        def get_chapters(self, title: Any) -> list[Any]:
            return []

    service = TwoTitleService()

    async def run() -> tuple[dict[str, Any], dict[str, Any]]:
        store = store_mod.get_session_store()
        entry = await store.create(service_tag="EXAMPLE", service_instance=service, session_id="multi", policy=policy)
        entry.licensing = LicensingMode(Licensor.SERVER_CDM, True)
        entry.presence.attached()
        entry.title_map = {"t1": "t1", "t2": "t2"}
        try:
            r1 = await session_handlers.session_tracks_handler({"title_id": "t1"}, "multi")
            r2 = await session_handlers.session_tracks_handler({"title_id": "t2"}, "multi")
            assert r1.status == 200 and json.loads(r1.body)["cdm_client"] == "tv"
            assert r2.status == 200 and json.loads(r2.body)["cdm_client"] == "web"
            assert entry.title_cdm_clients == {"t1": "tv", "t2": "web"}
            assert server_keys.licence_candidates(entry, policy, "", t1_track) == ["playready"]
            assert server_keys.licence_candidates(entry, policy, "", t2_track) == ["widevine"]

            seen: list[str | None] = []

            def fake_handle(*args: Any, **kwargs: Any) -> dict[str, str]:
                seen.append(kwargs["cdm_client"])
                return {"0" * 32: "1" * 32}

            monkeypatch.setattr(server_keys, "pick_server_pssh", lambda track, candidates: (candidates[0], "AAAA"))
            monkeypatch.setattr(server_keys, "handle_single_server_cdm", fake_handle)
            res_t1 = server_keys.ServerKeys(entry, policy).license_pssh(t1_track, "t1", ["playready"], None)
            return {"seen": seen, "keys": res_t1.keys}, {}
        finally:
            await store.delete("multi")

    first, _ = asyncio.run(run())
    assert first["seen"] == ["tv"]
    assert first["keys"] == {"0" * 32: "1" * 32}


class SignInService(Service):
    """A service that picks its first client kind at sign-in and signs in on that kind's device, as NF and AMZN do."""

    def __init__(self, ctx: Any) -> None:
        self.ctx = ctx

    def authenticate(self, cookies: Any = None, credential: Any = None) -> None:
        self.cdm_client = self.cdm_clients[0]
        self.follow_cdm_client()
        self.signed_in_on = self.ctx.obj.cdm

    def get_titles(self) -> Any:
        raise NotImplementedError

    def get_tracks(self, title: Any) -> Any:
        raise NotImplementedError

    def get_chapters(self, title: Any) -> Any:
        raise NotImplementedError


@pytest.mark.parametrize(
    ("tag", "entry"),
    [
        ("NF", {"android": "android_l3", "web": "chromecdm_l3"}),
        ("AMZN", {"tv": "android_tv_l3", "web": "chromecdm_l3"}),
    ],
)
@pytest.mark.parametrize("server_cdm", [False, True], ids=["no-server-cdm", "server-cdm-not-asked"])
def test_an_entry_keyed_only_by_client_kind_relays_the_device_of_the_kind_the_service_picks(
    monkeypatch: pytest.MonkeyPatch, tag: str, entry: dict[str, str], server_cdm: bool
) -> None:
    """#191 review: with no ``default`` key the client loads no device before the service picks its kind, so its session
    create still asks for its own device by kind, and the service's follow_cdm_client() loads it over the relay."""
    from pywidevine import DeviceTypes

    from downstream.downloader.core import remote_channel
    from downstream.downloader.core.cdm.choice import service_clients

    kinds = service_clients({tag: entry}, tag, {})
    assert choose_cdm({tag: entry}, tag).device is None
    monkeypatch.setattr(config, "cdm", {"EXAMPLE": entry}, raising=False)
    body = json.loads(json.dumps(sent_create(lambda system, quality=None: None, local_cdm=None, kinds=kinds)))
    policy = KeyPolicy({"server_cdm": server_cdm})
    licensing = service_launch.session_licensing(policy, tag, body)

    assert "cdm_type" not in body and body["cdm_clients"] == list(kinds) and body["server_cdm"] is False
    assert licensing.licensor is Licensor.CLIENT_DEVICE

    device = SimpleNamespace(is_playready=False, security_level=3, system_id=4464, device_type=DeviceTypes.ANDROID)
    client = remote_keys(server_cdm=False)
    client.log = logging.getLogger("test")
    client.ctx.obj.cdm_clients = kinds
    client.ctx.obj.follow_client = lambda own: setattr(
        own.ctx.obj, "cdm", device if reported_client(own) == kinds[0] else None
    )

    def relay(call: dict[str, Any]) -> dict[str, Any]:
        answer = remote_channel.ServerMessages(client).answer_cdm(call)
        if "error" in answer:
            raise RuntimeError(answer["error"])
        return answer

    monkeypatch.setattr(config, "cdm", {}, raising=False)
    monkeypatch.setattr(key_policy, "load_service_config", lambda tag: {})
    monkeypatch.setattr(Services, "load", lambda tag: SignInService)
    monkeypatch.setattr(service_launch, "load_full_cdm", lambda *a, **k: pytest.fail("the client's device licenses"))
    monkeypatch.setattr(
        service_options, "instantiate_service", lambda parent_ctx, cls, *rest: cls(SimpleNamespace(obj=parent_ctx.obj))
    )
    served = launch_session(
        tag,
        "t",
        body,
        licensing=licensing,
        policy=policy,
        input_bridge=SimpleNamespace(request_cdm=relay),
        cdm_clients=service_launch.client_kinds(body["cdm_clients"]),
    ).service
    served.authenticate()

    assert client.cdm_client == kinds[0] and client.local_cdm is device
    assert served.signed_in_on.device_type is DeviceTypes.ANDROID
    assert (served.signed_in_on.security_level, served.signed_in_on.system_id) == (3, 4464)


def test_a_default_entry_keyed_only_by_client_kind_sends_its_kinds_and_leaves_the_licensor_to_the_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "cdm", {"default": {"tv": "android_tv_l3", "web": "chromecdm_l3"}}, raising=False)
    body = sent_create(lambda system, quality=None: None, local_cdm=None, kinds=("tv", "web"))

    assert body["cdm_clients"] == ["tv", "web"] and "server_cdm" not in body
