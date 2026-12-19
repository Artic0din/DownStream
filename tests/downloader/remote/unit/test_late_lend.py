"""A service that borrows the server's device after its launch: the remote session turns to lent mode at once.

Each test creates a remote session on the client's own device and login, and has the service call
``lend_server_device()`` later. Every secret here is made up.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import click
import pytest

from downstream.downloader.core.api import (
    auth_policy,
    key_policy,
    request_cache,
    service_launch,
    session_handlers,
    session_licensing,
    session_store,
)
from downstream.downloader.core.api.errors import APIError
from downstream.downloader.core.api.input_bridge import InputBridge
from downstream.downloader.core.api.session_store import SessionStore, get_session_store
from downstream.downloader.core.cacher import Cacher
from downstream.downloader.core.config import config
from downstream.downloader.core.drm.cenc import drm_stub
from downstream.downloader.core.engine import EmbeddedEngine
from downstream.downloader.core.remote_protocol import APIErrorCode, AuthStatus, Licensor
from downstream.downloader.core.services import Services
from downstream.downloader.core.tracks import Tracks, Video
from downstream.downloader.core.tracks.track import Track

pytestmark = pytest.mark.unit

KID = "161219ec3df64e0eadbb3827c0ccc46d"
WAIT = 10
CLIENT_SECRETS = ("client-bearer", "client-cookie", "client-track-token")
SERVER_SECRETS = ("server-bearer", "server-cookie", "server-track-token", "SERVER-ESN")
DEVICE = object()


def nothing(service: Any) -> None: ...


def lend(service: Any) -> Any:
    return service.ctx.obj.cdm.lend_server_device()


def follow_and_lend(service: Any) -> Any:
    """Have the client load its device of another kind, and borrow the server's device through that stand-in."""
    launched = service.ctx.obj.cdm
    service.cdm_client = "tv"
    service_launch.follow_served_client(service)
    assert service.ctx.obj.cdm is not launched
    return lend(service)


def sign_in(service: Any, who: str) -> None:
    """Put the login of ``who`` everywhere a service keeps one."""
    service.session.headers["Authorization"] = f"{who}-bearer"
    service.session.cookies[:] = [
        SimpleNamespace(name="sid", value=f"{who}-cookie", domain=".example.test", path="/", secure=True)
    ]
    service.video.data["token"] = f"{who}-track-token"
    service.cache.get("login").set({"token": f"{who}-cache-token"})


class EXAMPLE:
    """A service that takes a client's device identity, and runs a hook of the test in each of its steps."""

    CLIENT_CONFIG = ("esn",)
    IDENTITY_CACHE = ("device/",)
    LICENSE_FIRST = False
    cdm_clients = ("tv",)
    hooks: dict[str, Callable[[Any], Any]] = {}

    def __init__(self, ctx: click.Context, title: str) -> None:
        self.ctx = ctx
        self.log = logging.getLogger("EXAMPLE")
        self.cdm_client: str | None = None
        self.session = SimpleNamespace(headers={"User-Agent": "ua"}, cookies=[])
        self.video = Video(
            id_="vid",
            url="https://example.test/video.mp4",
            language="en",
            descriptor=Track.Descriptor.URL,
            codec=Video.Codec.HEVC,
            height=1080,
            drm=[drm_stub("widevine", [KID])],
        )
        self.step("init")

    @staticmethod
    @click.command()
    @click.argument("title")
    @click.pass_context
    def cli(ctx: click.Context, title: str) -> EXAMPLE:
        return EXAMPLE(ctx, title)

    def step(self, name: str) -> Any:
        return self.hooks.get(name, nothing)(self)

    def authenticate(self, cookies: Any, credential: Any) -> None:
        sign_in(self, "client")
        self.step("authenticate")

    def get_tracks(self, title: Any) -> Tracks:
        self.step("get_tracks")
        return Tracks([self.video])

    def get_widevine_license(self, *, challenge: bytes, title: Any, track: Any) -> bytes:
        self.step("get_widevine_license")
        return b"made-up licence"

    def get_chapters(self, title: Any) -> list:
        return []

    def fairplay_bridge(self) -> None: ...

    def decrypts_samples(self, track: Any) -> bool:
        return False

    def close(self) -> None: ...


@pytest.fixture(autouse=True)
def hooks(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict[str, Callable[[Any], Any]]:
    """Serve EXAMPLE to a client that can load its own device of any kind, and give the hooks of its steps."""
    found: dict[str, Callable[[Any], Any]] = {}
    monkeypatch.setattr(EXAMPLE, "hooks", found)
    monkeypatch.setattr(service_launch, "load_full_cdm", lambda *a, **k: DEVICE)
    monkeypatch.setattr(InputBridge, "request_cdm", lambda self, call: {"cdm_type": "widevine"})
    monkeypatch.setattr(auth_policy, "validate_service", lambda service, policy=None: service)
    monkeypatch.setattr(auth_policy, "resolve_handler_proxy", lambda *a: (None, []))
    monkeypatch.setattr(Services, "load", lambda tag: EXAMPLE)
    monkeypatch.setattr(key_policy, "load_service_config", lambda tag: {"esn": "SERVER-ESN", "keys": "server-keys"})
    monkeypatch.setattr(config, "serve", {})
    monkeypatch.setattr(config, "key_vaults", [])
    monkeypatch.setattr(config.directories, "cache", tmp_path)
    monkeypatch.setattr(session_store, "session_store", SessionStore())
    return found


async def create(**body: Any) -> tuple[Any, dict[str, Any]]:
    """A remote session on the client's device, identity and login, after its sign-in, and the create reply."""
    options = {
        "session_id": str(uuid.uuid4()),
        "cdm_type": "widevine",
        "server_cdm": False,
        "credentials": {"username": "someone", "password": "made-up"},
        "service_config": {"esn": "CLIENT-ESN"},
        **body,
    }
    created = await EmbeddedEngine().auth.create_session("EXAMPLE", title_id="t1", options=options)
    entry = get_session_store().peek(created.session_id)
    assert entry is not None and entry.login is not None
    await entry.login
    assert entry.auth_status is AuthStatus.AUTHENTICATED, entry.auth_error
    entry.presence.attached()
    entry.title_map = {"t1": "EXAMPLE title"}
    return entry, created.payload


async def tracks(entry: Any) -> str:
    return (await session_handlers.session_tracks_handler({"title_id": "t1"}, entry.session_id)).text or ""


async def segments(entry: Any) -> str:
    return (await session_handlers.session_segments_handler({"track_ids": ["vid"]}, entry.session_id)).text or ""


async def relay(entry: Any) -> Any:
    """The licence relay of a client that licenses with its own device."""
    body = {"track_id": "vid", "challenge": "bWFkZS11cA==", "drm_type": "widevine"}
    return await session_licensing.session_license_handler(body, entry.session_id)


async def close(entry: Any) -> dict[str, str]:
    return await EmbeddedEngine().auth.close_session(entry.session_id)


def holds_no_secret(*replies: str) -> bool:
    return not [secret for secret in (*CLIENT_SECRETS, *SERVER_SECRETS) for reply in replies if secret in reply]


async def assert_lent(entry: Any) -> None:
    """The session is in lent mode, and no reply to its client has a login, a track secret, a licence or a cache file."""
    assert entry.licensing.licensor is Licensor.LENT_DEVICE
    assert session_handlers.client_owns_login(entry) is False
    assert session_handlers.client_session_auth(entry) == ({"User-Agent": "ua"}, [])
    assert session_handlers.scrub_track_data({"token": "made-up", "id": 1}, entry) == {"id": 1}
    assert holds_no_secret(await tracks(entry), await segments(entry))
    with pytest.raises(APIError) as refusal:
        await relay(entry)
    assert refusal.value.error_code is APIErrorCode.SERVER_CDM_CAPPED
    assert refusal.value.details == {"reason": "server_device"}
    assert await close(entry) == {}


async def test_a_session_that_borrows_nothing_gives_the_client_its_own_login() -> None:
    entry, created = await create()

    listed, segment = await tracks(entry), await segments(entry)

    assert entry.licensing.licensor is Licensor.CLIENT_DEVICE and created["server_device"] is False
    assert all(secret in listed and secret in segment for secret in CLIENT_SECRETS)
    assert json.loads((await relay(entry)).text)["license"]
    assert list(await close(entry)) == ["login"]


async def test_a_lend_during_the_launch_still_starts_the_session_in_lent_mode(hooks: dict) -> None:
    hooks["init"] = lend

    entry, created = await create()

    assert created["server_device"] is True
    assert entry.service_instance.ctx.obj.config == {"esn": "SERVER-ESN", "keys": "server-keys"}
    assert entry.service_instance.ctx.obj.follow_client is None
    await assert_lent(entry)


async def test_a_service_that_keeps_the_borrowed_device_at_launch_starts_in_lent_mode(hooks: dict) -> None:
    def keep(service: Any) -> None:
        service.ctx.obj.cdm = lend(service)

    hooks["init"] = keep

    entry, created = await create()

    assert created["server_device"] is True
    await assert_lent(entry)


@pytest.mark.parametrize("borrow", [lend, follow_and_lend], ids=["original-stand-in", "followed-stand-in"])
@pytest.mark.parametrize("step", ["authenticate", "get_tracks"])
async def test_a_lend_after_the_launch_turns_the_session_to_lent_mode(
    hooks: dict, step: str, borrow: Callable[[Any], Any]
) -> None:
    def borrow_and_sign_in(service: Any) -> None:
        assert borrow(service) is DEVICE
        sign_in(service, "server")

    hooks[step] = borrow_and_sign_in
    entry, _ = await create()

    assert holds_no_secret(await tracks(entry))
    assert entry.service_instance.ctx.obj.config == {"esn": "SERVER-ESN", "keys": "server-keys"}
    hooks.clear()
    await assert_lent(entry)


async def test_a_second_lend_changes_nothing(hooks: dict) -> None:
    entry, _ = await create()
    service = entry.service_instance
    assert follow_and_lend(service) is DEVICE
    lent = entry.licensing
    service.ctx.obj.config["seen"] = "by the service"

    assert lend(service) is DEVICE

    assert entry.licensing is lent
    assert service.ctx.obj.config["seen"] == "by the service"
    await assert_lent(entry)


async def test_two_lends_at_once_turn_the_session_to_lent_mode_once(
    monkeypatch: pytest.MonkeyPatch, hooks: dict
) -> None:
    both_load = threading.Barrier(2)

    def load(*_: Any) -> object:
        both_load.wait(WAIT)
        return DEVICE

    entry, _ = await create()
    service = entry.service_instance
    first = service.ctx.obj.cdm
    service.cdm_client = "tv"
    service_launch.follow_served_client(service)
    monkeypatch.setattr(service_launch, "load_full_cdm", load)
    got: list[Any] = []

    def borrow(stand_in: Any) -> None:
        got.append((stand_in.lend_server_device(), entry.licensing.licensor, dict(service.ctx.obj.config)))

    threads = [threading.Thread(target=borrow, args=(cdm,)) for cdm in (first, service.ctx.obj.cdm)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(WAIT)

    assert got == [(DEVICE, Licensor.LENT_DEVICE, {"esn": "SERVER-ESN", "keys": "server-keys"})] * 2
    await assert_lent(entry)


@pytest.mark.parametrize("step", ["init", "authenticate"])
async def test_a_failed_lend_changes_nothing_and_a_later_one_still_works(
    monkeypatch: pytest.MonkeyPatch, hooks: dict, step: str
) -> None:
    def broken(*_: Any) -> None:
        raise RuntimeError("no such device")

    def borrow(service: Any) -> None:
        with pytest.raises(RuntimeError, match="no such device"):
            lend(service)

    hooks[step] = borrow
    monkeypatch.setattr(service_launch, "load_full_cdm", broken)
    entry, created = await create()
    service = entry.service_instance

    assert entry.licensing.licensor is Licensor.CLIENT_DEVICE and created["server_device"] is False
    assert service.ctx.obj.cdm.lent is False
    assert service.ctx.obj.config["esn"] == "CLIENT-ESN"
    listed = await tracks(entry)
    assert all(secret in listed for secret in CLIENT_SECRETS)

    monkeypatch.setattr(service_launch, "load_full_cdm", lambda *_: DEVICE)
    assert lend(service) is DEVICE
    await assert_lent(entry)


async def test_a_lend_with_no_device_to_load_is_private_too(monkeypatch: pytest.MonkeyPatch) -> None:
    """The loader then gives a stub or None, but the service has the server's config, and so its identity."""
    entry, _ = await create()
    monkeypatch.setattr(service_launch, "load_full_cdm", lambda *_: None)

    assert lend(entry.service_instance) is None

    assert entry.service_instance.ctx.obj.config["esn"] == "SERVER-ESN"
    await assert_lent(entry)


async def test_the_session_is_lent_before_the_service_gets_the_server_identity(
    monkeypatch: pytest.MonkeyPatch, hooks: dict
) -> None:
    seen: list[tuple[str, Licensor]] = []
    overlay = service_launch.client_config_overlay

    class Watched(dict):
        def clear(self) -> None:
            seen.append(("config", entry.licensing.licensor))
            super().clear()

    def watched_overlay(*a: Any) -> tuple[dict, bool]:
        merged, identity = overlay(*a)
        return Watched(merged), identity

    def load(*_: Any) -> object:
        seen.append(("load", entry.licensing.licensor))
        return DEVICE

    monkeypatch.setattr(service_launch, "client_config_overlay", watched_overlay)
    entry, _ = await create()
    monkeypatch.setattr(service_launch, "load_full_cdm", load)

    lend(entry.service_instance)

    assert seen == [("load", Licensor.CLIENT_DEVICE), ("config", Licensor.LENT_DEVICE)]


async def test_a_lend_from_a_worker_thread_before_the_session_entry_exists_counts(
    monkeypatch: pytest.MonkeyPatch, hooks: dict
) -> None:
    launched = threading.Event()
    workers: list[threading.Thread] = []
    make_entry = SessionStore.create

    def start_worker(service: Any) -> None:
        def work() -> None:
            assert launched.wait(WAIT)
            lend(service)

        workers.append(threading.Thread(target=work))
        workers[0].start()

    async def create_after_the_lend(self: SessionStore, *a: Any, **k: Any) -> Any:
        assert not self._sessions
        launched.set()
        workers[0].join(WAIT)
        return await make_entry(self, *a, **k)

    hooks["init"] = start_worker
    monkeypatch.setattr(SessionStore, "create", create_after_the_lend)

    entry, created = await create()

    assert created["server_device"] is True
    await assert_lent(entry)


async def test_the_create_reply_tells_of_a_lend_right_after_the_entry_exists(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_entry = SessionStore.create

    async def lend_after_create(self: SessionStore, *a: Any, **k: Any) -> Any:
        entry = await make_entry(self, *a, **k)
        lend(entry.service_instance)
        return entry

    monkeypatch.setattr(SessionStore, "create", lend_after_create)

    entry, created = await create()

    assert created["server_device"] is True
    await assert_lent(entry)


class LendingJar(list):
    """A cookie jar that the service fills with the server's login while a reply reads it."""

    def __init__(self, service: Any, cookies: list[Any]) -> None:
        super().__init__(cookies)
        self.service = service

    def __iter__(self) -> Iterator[Any]:
        if self.service is not None:
            service, self.service = self.service, None
            lend(service)
            sign_in(service, "server")
        return super().__iter__()


@pytest.mark.parametrize("route", [tracks, segments])
async def test_a_lend_while_a_reply_reads_the_cookies_withholds_them(route: Callable[[Any], Any]) -> None:
    entry, _ = await create()
    await tracks(entry)
    service = entry.service_instance
    service.session.cookies = LendingJar(service, service.session.cookies)

    assert holds_no_secret(await route(entry))
    await assert_lent(entry)


@pytest.mark.parametrize(
    ("route", "last_read"),
    [(tracks, "serialize_tracks_reply"), (segments, "serialize_track_data")],
    ids=["tracks", "segments"],
)
async def test_a_lend_on_another_thread_while_a_reply_is_built_withholds_the_login(
    monkeypatch: pytest.MonkeyPatch, route: Callable[[Any], Any], last_read: str
) -> None:
    entry, _ = await create()
    await tracks(entry)
    read, lent = threading.Event(), threading.Event()
    real = getattr(session_handlers, last_read)

    def read_then_wait(*a: Any) -> Any:
        found = real(*a)
        read.set()
        assert lent.wait(WAIT)
        return found

    def borrow() -> None:
        assert read.wait(WAIT)
        lend(entry.service_instance)
        sign_in(entry.service_instance, "server")
        lent.set()

    monkeypatch.setattr(session_handlers, last_read, read_then_wait)
    worker = threading.Thread(target=borrow)
    worker.start()

    reply = await route(entry)
    worker.join(WAIT)

    assert holds_no_secret(reply)
    await assert_lent(entry)


@pytest.mark.parametrize("fails", [False, True], ids=["licence", "licence-error"])
async def test_a_lend_while_the_service_makes_a_relayed_licence_refuses_it(hooks: dict, fails: bool) -> None:
    def borrow(service: Any) -> None:
        lend(service)
        if fails:
            raise RuntimeError("SERVER-ESN is not allowed")

    entry, _ = await create()
    await tracks(entry)
    hooks["get_widevine_license"] = borrow

    with pytest.raises(APIError) as refusal:
        await relay(entry)

    assert refusal.value.details == {"reason": "server_device"}
    assert "SERVER-ESN" not in refusal.value.message
    await assert_lent(entry)


async def test_a_lent_session_asks_the_service_for_no_relayed_licence(hooks: dict) -> None:
    entry, _ = await create()
    await tracks(entry)
    lend(entry.service_instance)
    asked: list[Any] = []
    hooks["get_widevine_license"] = asked.append

    with pytest.raises(APIError):
        await relay(entry)

    assert asked == []


async def test_a_session_that_ends_returns_no_cache_file_written_before_or_after_the_lend() -> None:
    entry, _ = await create()
    service = entry.service_instance
    lend(service)
    service.cache.get("after").set({"token": "server-cache-token"})

    assert await close(entry) == {}


async def test_a_lend_while_a_session_ends_returns_no_cache_file(monkeypatch: pytest.MonkeyPatch) -> None:
    entry, _ = await create()
    service = entry.service_instance
    collect = request_cache.collect_cache_files

    def lend_then_collect(*a: Any, **k: Any) -> dict[str, str]:
        worker = threading.Thread(target=lambda: (lend(service), sign_in(service, "server")))
        worker.start()
        worker.join(WAIT)
        found = collect(*a, **k)
        assert list(found) == ["login"]
        return found

    monkeypatch.setattr(request_cache, "collect_cache_files", lend_then_collect)

    assert await close(entry) == {}
    assert entry.licensing.licensor is Licensor.LENT_DEVICE


async def test_a_lend_while_the_store_removes_a_session_returns_no_cache_file(monkeypatch: pytest.MonkeyPatch) -> None:
    entry, _ = await create()
    delete = SessionStore.delete

    async def lend_then_delete(self: SessionStore, session_id: str) -> bool:
        lend(entry.service_instance)
        return await delete(self, session_id)

    monkeypatch.setattr(SessionStore, "delete", lend_then_delete)

    assert await close(entry) == {}


async def test_a_lend_by_a_request_whose_session_ended_leaves_nothing_behind(hooks: dict, tmp_path: Path) -> None:
    listing, ended = threading.Event(), threading.Event()

    def borrow_after_the_end(service: Any) -> None:
        listing.set()
        assert ended.wait(WAIT)
        lend(service)
        sign_in(service, "server")

    entry, _ = await create()
    hooks["get_tracks"] = borrow_after_the_end
    request = asyncio.create_task(tracks(entry))
    assert await asyncio.to_thread(listing.wait, WAIT)

    assert list(await close(entry)) == ["login"]
    ended.set()
    reply = await request
    await asyncio.gather(*get_session_store()._logins)

    assert holds_no_secret(reply)
    assert entry.licensing.licensor is Licensor.LENT_DEVICE
    assert not [*tmp_path.rglob("*.json")]


async def test_a_lend_after_a_session_expired_still_marks_it_lent() -> None:
    entry, _ = await create()
    entry.idle_since = time.monotonic() - 10_000
    assert await get_session_store().cleanup_expired() == 1

    assert lend(entry.service_instance) is DEVICE

    assert entry.licensing.licensor is Licensor.LENT_DEVICE
    assert get_session_store().peek(entry.session_id) is None


async def test_a_lend_keeps_the_device_identity_cache_on_the_server(tmp_path: Path) -> None:
    """As for a lend during the launch, the client neither gets these files nor gives them."""
    entry, _ = await create()
    service = entry.service_instance
    service.cache.get("device/keys").set({"made": "by the client's device"})

    lend(service)

    assert not service.cache.get("device/keys")
    service.cache.get("device/keys").set({"made": "by the server's device"})
    assert Cacher(service.cache.route[1]).get("device/keys").data == {"made": "by the server's device"}
    assert service.cache.route[1].startswith("_identity/")
    assert await close(entry) == {}


async def test_the_device_of_a_lent_session_no_longer_follows_the_client(hooks: dict) -> None:
    entry, _ = await create()
    service = entry.service_instance
    service.ctx.obj.cdm = lend(service)
    service.cdm_client = "tv"

    service_launch.follow_served_client(service)

    assert service.ctx.obj.cdm is DEVICE


async def test_a_lend_while_the_client_loads_another_kind_keeps_the_borrowed_device(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entry, _ = await create()
    service = entry.service_instance
    stand_in = service.ctx.obj.cdm

    def lend_then_answer(self: InputBridge, call: dict) -> dict:
        def borrow() -> None:
            service.ctx.obj.cdm = stand_in.lend_server_device()

        worker = threading.Thread(target=borrow)
        worker.start()
        worker.join(WAIT)
        return {"cdm_type": "widevine"}

    monkeypatch.setattr(InputBridge, "request_cdm", lend_then_answer)
    service.cdm_client = "tv"

    service_launch.follow_served_client(service)

    assert service.ctx.obj.cdm is DEVICE
    await assert_lent(entry)
