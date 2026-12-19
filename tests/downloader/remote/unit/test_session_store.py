"""Unit tests for downstream.downloader.core.api.session_store.SessionStore."""

from __future__ import annotations

import asyncio
import base64
import os
import threading
import time
import zlib
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests.downloader.remote.sessions import stub_service_build
from downstream.downloader.core.api import auth_policy
from downstream.downloader.core.api import session_store as session_store_module
from downstream.downloader.core.api.input_bridge import AUTH_INPUT_TIMEOUT, InputBridge
from downstream.downloader.core.api.request_cache import collect_cache_files, write_client_cache
from downstream.downloader.core.api.session_store import PendingCreate, SessionEntry, SessionStore
from downstream.downloader.core.cacher import Cacher
from downstream.downloader.core.config import config
from downstream.downloader.core.engine import EmbeddedEngine
from downstream.downloader.core.remote_protocol import AuthStatus
from downstream.downloader.core.services import Services

pytestmark = pytest.mark.unit


class _FakeService:
    """Minimal stub Service used to fill SessionEntry.service_instance."""

    def __init__(self, tag: str = "TEST") -> None:
        self.tag = tag


@pytest.fixture
def store() -> SessionStore:
    return SessionStore()


async def test_delete_removes_and_cancels_bridge(store: SessionStore) -> None:
    entry = await store.create("EXAMPLE", _FakeService(), input_bridge=InputBridge())

    deleted = await store.delete(entry.session_id)
    assert deleted is True
    with pytest.raises(RuntimeError, match="cancelled"):
        entry.input_bridge.ensure_active()
    assert entry.channel.ended
    assert entry.auth_status is AuthStatus.AUTHENTICATING  # the delete event reports the login state as it was
    assert store.session_count == 0


@pytest.mark.parametrize("via", ["get", "sweep"])
@pytest.mark.parametrize(
    ("ttl", "status", "idle", "expires"),
    [
        (300, AuthStatus.AUTHENTICATING, 301, False),
        (300, AuthStatus.AUTHENTICATING, AUTH_INPUT_TIMEOUT + 1, True),
        (300, AuthStatus.AUTHENTICATED, 301, True),
        (900, AuthStatus.AUTHENTICATING, AUTH_INPUT_TIMEOUT + 1, False),
        (900, AuthStatus.AUTHENTICATING, 901, True),
        (900, AuthStatus.AUTHENTICATED, AUTH_INPUT_TIMEOUT + 1, False),
        (900, AuthStatus.AUTHENTICATED, 901, True),
    ],
)
async def test_get_and_the_sweep_share_one_expiry_rule(
    store: SessionStore,
    monkeypatch: pytest.MonkeyPatch,
    via: str,
    ttl: int,
    status: AuthStatus,
    idle: float,
    expires: bool,
) -> None:
    """A login that still runs gets max(ttl, AUTH_INPUT_TIMEOUT), never less than an idle authenticated session."""
    monkeypatch.setattr(type(store), "ttl", property(lambda _: ttl))
    bridge = InputBridge()
    bridge.login_status = status
    entry = await store.create("EXAMPLE", _FakeService(), session_id="s", input_bridge=bridge)
    entry.idle_since = time.monotonic() - idle

    if via == "get":
        assert (await store.get("s") is None) is expires
    else:
        assert await store.cleanup_expired() == int(expires)
    assert store.session_count == int(not expires)


@pytest.mark.parametrize("step", [1, -1], ids=["forward", "back"])
@pytest.mark.parametrize("idle", [0, 1], ids=["active", "idle"])
async def test_a_step_of_the_wall_clock_changes_no_expiry(
    store: SessionStore, monkeypatch: pytest.MonkeyPatch, step: int, idle: int
) -> None:
    entry = await store.create("EXAMPLE", _FakeService(), session_id="s")
    entry.idle_since -= idle * (store.ttl + 100)
    stepped = datetime.now(UTC) + timedelta(seconds=step * 2 * (store.ttl + 100))
    monkeypatch.setattr(session_store_module, "datetime", SimpleNamespace(now=lambda tz: stepped))

    assert entry.summary()["idle_seconds"] // (store.ttl + 100) == idle
    assert await store.cleanup_expired() == idle
    assert await store.get("s") is (None if idle else entry)


async def test_session_with_work_in_progress_does_not_expire(store: SessionStore) -> None:
    """A request that holds the lock for longer than the TTL keeps its session and cache directory."""
    entry = await store.create("EXAMPLE", _FakeService(), session_id="busy")
    entry.idle_since = time.monotonic() - store.ttl - 100
    async with entry.lock:
        assert await store.cleanup_expired() == 0
        assert await store.get("busy") is entry


async def test_close_ends_every_session_and_removes_its_cache_dir(
    store: SessionStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A shutdown ends each session without a delete event or a staged service reload."""
    removed: list = []
    published: list = []
    monkeypatch.setattr(
        SessionStore, "cleanup_cache_dir", staticmethod(lambda tag, cache_roots=None: removed.append(tag))
    )
    monkeypatch.setattr(session_store_module, "_publish", lambda *a, **k: published.append(a))
    monkeypatch.setattr(session_store_module, "_schedule_pending_reload", lambda tag: published.append(tag))
    a = await store.create("EXAMPLE", _FakeService(), input_bridge=InputBridge(), cache_tag="_sessions/k/s/EXAMPLE")
    b = await store.create("OTHER", _FakeService(), input_bridge=InputBridge())
    published.clear()

    await store.close()
    for entry in (a, b):
        with pytest.raises(RuntimeError, match="cancelled"):
            entry.input_bridge.ensure_active()
        assert entry.channel.ended
    assert removed == [a.cache_tag, None]
    assert store.session_count == 0
    assert published == []


async def test_get_expiry_removes_cache_dir(store: SessionStore, monkeypatch: pytest.MonkeyPatch) -> None:
    removed: list = []
    monkeypatch.setattr(
        SessionStore, "cleanup_cache_dir", staticmethod(lambda tag, cache_roots=None: removed.append(tag))
    )
    entry = await store.create("EXAMPLE", _FakeService())
    entry.cache_tag = "_sessions/k/s/EXAMPLE"
    entry.idle_since = time.monotonic() - store.ttl - 100
    assert await store.get(entry.session_id) is None
    assert removed == ["_sessions/k/s/EXAMPLE"]


def test_the_login_state_is_the_one_its_bridge_holds(monkeypatch: pytest.MonkeyPatch) -> None:
    """A waiting prompt keeps the session authenticating; the bridge alone moves it to authenticated or failed."""
    entry = SessionEntry("s", "EXAMPLE", None, input_bridge=InputBridge())
    bridge = entry.input_bridge
    assert bridge.channel is entry.channel
    offered = threading.Event()
    monkeypatch.setattr(entry.channel, "offer", lambda ask: offered.set() or False)
    answers: list[str] = []
    worker = threading.Thread(target=lambda: answers.append(bridge.request_input("Code?")))
    worker.start()
    assert offered.wait(5)
    assert bridge.get_pending_ask().prompt == "Code?"
    assert entry.auth_status is AuthStatus.AUTHENTICATING
    assert bridge.submit_response("1234")
    worker.join(5)
    assert answers == ["1234"]

    bridge.login_status = AuthStatus.AUTHENTICATED
    assert entry.summary()["auth_status"] == "authenticated"
    bridge.login_status = AuthStatus.FAILED
    assert entry.summary()["auth_status"] == "failed"
    assert SessionEntry("s", "EXAMPLE", None).auth_status is AuthStatus.AUTHENTICATED


def test_add_tracks_registers_every_track_of_a_title() -> None:
    entry = SessionEntry("s", "EXAMPLE", None)
    video, audio, subtitle, other = (SimpleNamespace(id=i) for i in ("v", "a", "s", "o"))
    entry.add_tracks("t1", SimpleNamespace(videos=[video], audio=[audio], subtitles=[subtitle]))  # type: ignore[arg-type]
    entry.add_tracks("t2", SimpleNamespace(videos=[other], audio=[], subtitles=[]))  # type: ignore[arg-type]
    assert entry.tracks == {"v": video, "a": audio, "s": subtitle, "o": other}
    assert entry.tracks_by_title == {"t1": {"v": video, "a": audio, "s": subtitle}, "t2": {"o": other}}


TAG = "_sessions/k/s/EXAMPLE"


def _seed(root: Path, name: str = "tokens", text: str = "{}") -> None:
    """Write one cache file of the session under ``root``, as the service's Cacher would."""
    (root / TAG).mkdir(parents=True, exist_ok=True)
    (root / TAG / f"{name}.json").write_text(text, encoding="utf8")


@pytest.fixture
def moved_cache(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> tuple[Path, Path]:
    """The cache root a session starts under, and the root a later config reload moves ``directories.cache`` to."""
    old, new = tmp_path / "old_cache", tmp_path / "new_cache"
    old.mkdir()
    new.mkdir()
    monkeypatch.setattr(config.directories, "cache", old)
    return old, new


def _assert_no_session_cache(*roots: Path) -> None:
    for root in roots:
        assert not (root / "_sessions").exists(), f"orphaned session cache under {root}"


async def test_a_session_keeps_the_cache_root_it_was_created_under(
    store: SessionStore, moved_cache: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    old, new = moved_cache
    entry = await store.create("EXAMPLE", None, cache_tag=TAG)
    monkeypatch.setattr(config.directories, "cache", new)
    later = await store.create("EXAMPLE", None, cache_tag=TAG)

    assert list(entry.cache_roots) == [old, new]
    assert list(later.cache_roots) == [new]


@pytest.mark.parametrize("ending", ["delete", "get", "sweep", "close", "evict", "replace"])
async def test_an_ended_session_cache_is_removed_from_its_creation_root_after_a_cache_move(
    store: SessionStore, moved_cache: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, ending: str
) -> None:
    """A reload that moves directories.cache leaves no session cache behind in the old root, nor in the new one."""
    old, new = moved_cache
    entry = await store.create("EXAMPLE", None, session_id="s", cache_tag=TAG)
    _seed(old)
    monkeypatch.setattr(config.directories, "cache", new)
    _seed(new, "refreshed")  # the service's Cacher follows the live root after the reload

    if ending == "delete":
        assert await store.delete("s")
    elif ending == "get":
        entry.idle_since = time.monotonic() - store.ttl - 100
        assert await store.get("s") is None
    elif ending == "sweep":
        entry.idle_since = time.monotonic() - store.ttl - 100
        assert await store.cleanup_expired() == 1
    elif ending == "close":
        await store.close()
    elif ending == "evict":
        monkeypatch.setattr(type(store), "max_sessions", property(lambda _: 1))
        await store.create("OTHER", None, session_id="other")
    else:
        await store.create("EXAMPLE", None, pending=PendingCreate("s", "EXAMPLE", owner_key="k", creator_ip=None))

    assert entry.retired
    _assert_no_session_cache(old, new)


async def test_a_busy_session_cache_is_removed_from_its_creation_root_once_its_request_returns(
    store: SessionStore, moved_cache: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The deferred removal after a request that held the lock still targets the root the session started under."""
    old, new = moved_cache
    entry = await store.create("EXAMPLE", None, session_id="s", cache_tag=TAG)
    async with entry.lock:
        assert await store.delete("s")
        monkeypatch.setattr(config.directories, "cache", new)
        _seed(old)  # the request's service thread still writes after the delete
        _seed(new, "refreshed")
    await asyncio.gather(*list(store._logins))

    _assert_no_session_cache(old, new)


async def test_remove_cache_dirs_still_takes_plain_tags(moved_cache: tuple[Path, Path]) -> None:
    old, _ = moved_cache
    _seed(old)

    await SessionStore.remove_cache_dirs([TAG, None])

    _assert_no_session_cache(old)


def test_an_empty_list_of_roots_leaves_the_live_root_alone(moved_cache: tuple[Path, Path]) -> None:
    old, _ = moved_cache
    _seed(old)

    assert collect_cache_files(TAG, cache_roots=[]) == {}
    SessionStore.cleanup_cache_dir(TAG, cache_roots=[])

    assert (old / TAG / "tokens.json").exists()


async def test_delete_returns_the_client_cache_from_both_roots_and_removes_them(
    store: SessionStore, moved_cache: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The client gets back the files it started with and those its service refreshed under the moved root."""
    old, new = moved_cache
    monkeypatch.setattr(session_store_module, "session_store", store)
    await store.create("EXAMPLE", None, session_id="s", cache_tag=TAG, client_auth=True)
    _seed(old, "tokens", '{"v": "old"}')
    _seed(old, "profile", '{"v": "kept"}')
    os.utime(old / TAG / "tokens.json", (1, 1))
    monkeypatch.setattr(config.directories, "cache", new)
    _seed(new, "tokens", '{"v": "new"}')

    returned_cache = await EmbeddedEngine().auth.close_session("s")

    cache = {k: zlib.decompress(base64.b64decode(v)).decode() for k, v in returned_cache.items()}
    assert cache == {"tokens": '{"v": "new"}', "profile": '{"v": "kept"}'}
    _assert_no_session_cache(old, new)


def test_the_client_cache_is_written_under_the_session_root(
    moved_cache: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    old, new = moved_cache
    monkeypatch.setattr(config.directories, "cache", new)

    write_client_cache({"tokens": base64.b64encode(zlib.compress(b"{}")).decode()}, TAG, cache_root=old)

    assert (old / TAG / "tokens.json").read_text(encoding="utf8") == "{}"
    _assert_no_session_cache(new)


async def test_an_upload_lands_where_authentication_reads_it_when_a_reload_moves_the_cache_mid_build(
    store: SessionStore, moved_cache: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A reload during the service build still lets the login read the client's cache, and the delete removes it."""
    old, new = moved_cache
    Cacher("seed", "profile").set({"seen": "client"})
    upload = (old / "seed" / "profile.json").read_bytes()
    read: list = []

    class Service:
        cache: Any = None
        log = None
        login_cookies = None

        def authenticate(self, cookies: Any, credential: Any) -> None:
            read.append(self.cache.get("profile").data)

        def close(self) -> None:
            pass

    def build() -> Service:
        monkeypatch.setattr(config.directories, "cache", new)  # a SIGHUP lands while the service builds
        return Service()

    monkeypatch.setattr(session_store_module, "session_store", store)
    monkeypatch.setattr(auth_policy, "validate_service", lambda *_: "EXAMPLE")
    monkeypatch.setattr(auth_policy, "resolve_handler_proxy", lambda *_, **__: (None, []))
    monkeypatch.setattr(auth_policy, "server_account_for", lambda *_: None)
    monkeypatch.setattr(Services, "load", lambda *_: Service)
    stub_service_build(monkeypatch, build)
    engine = EmbeddedEngine()

    created = await engine.auth.create_session(
        "EXAMPLE",
        title_id="t",
        options={"cache": {"profile": base64.b64encode(zlib.compress(upload)).decode()}},
    )
    session_id = created.session_id
    await asyncio.gather(*store._logins)
    assert list(store.peek(session_id).cache_roots) == [old, new]
    returned_cache = await engine.auth.close_session(session_id)

    assert read == [{"seen": "client"}]
    assert "profile" in returned_cache
    _assert_no_session_cache(old, new)
