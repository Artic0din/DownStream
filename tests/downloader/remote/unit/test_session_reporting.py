"""The dashboard's view of a remote session: the live title, and the client's redacted command line."""

import asyncio
import shlex
import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from tests.downloader.remote.sessions import stub_service_build
from downstream.downloader.core.api import session_store as store_mod
from downstream.downloader.core.api.server_keys import find_title_for_track
from downstream.downloader.core.api.session_handlers import session_tracks_handler
from downstream.downloader.core.api.session_store import SessionEntry
from downstream.downloader.core.tracks import Tracks
from downstream.downloader.core.utils.redact import redact_text


class FakeTitle:
    def __init__(self, name: str) -> None:
        self.name = name

    def __str__(self) -> str:
        return self.name


def make_entry() -> SessionEntry:
    entry = SessionEntry(session_id="s1", service_tag="EXAMPLE", service_instance=None)
    entry.title_map = {"t1": FakeTitle("Example Show 2024 S01E01"), "t3": FakeTitle("Example Show 2024 S01E03")}
    return entry


def test_summary_reports_the_title_the_client_asked_for() -> None:
    entry = make_entry()
    entry.current_title_id = "t3"
    summary = entry.summary()
    assert summary["title_id"] == "t3"
    assert summary["title"] == "Example Show 2024 S01E03"


def test_unknown_track_resolves_to_the_live_title() -> None:
    entry = make_entry()
    entry.current_title_id = "t3"
    assert find_title_for_track("nope", entry) is entry.title_map["t3"]


def test_a_reused_track_id_resolves_to_the_title_that_registered_it_last() -> None:
    """Licence callbacks and active-title tracking must agree on which episode owns a shared track id."""
    entry = make_entry()
    track = SimpleNamespace(id="shared")
    entry.add_tracks("t1", SimpleNamespace(videos=[track], audio=[], subtitles=[]))  # type: ignore[arg-type]
    entry.add_tracks("t3", SimpleNamespace(videos=[track], audio=[], subtitles=[]))  # type: ignore[arg-type]
    entry.current_title_id = "t1"

    entry.mark_track_active("shared")

    assert find_title_for_track("shared", entry) is entry.title_map["t3"]
    assert list(entry.active_titles) == ["t3"]


def test_the_recorded_owner_wins_over_the_registration_order() -> None:
    entry = make_entry()
    entry.tracks_by_title = {"t1": {"shared": object()}, "t3": {"shared": object()}}
    entry.track_owners["shared"] = "t1"
    assert find_title_for_track("shared", entry) is entry.title_map["t1"]


def test_a_session_without_track_owners_falls_back_to_the_latest_registration() -> None:
    title_map = {"t1": FakeTitle("Example Show 2024 S01E01"), "t3": FakeTitle("Example Show 2024 S01E03")}
    session = SimpleNamespace(
        tracks_by_title={"t1": {"shared": object()}, "t3": {"shared": object()}},
        title_map=title_map,
        current_title_id="t1",
    )
    assert find_title_for_track("shared", session) is title_map["t3"]
    assert find_title_for_track("nope", session) is title_map["t1"]


def argv_line(argv: list[str], credentials: dict[str, str] | None = None) -> str:
    """Mirror the argv capture in RemoteService.authenticate."""
    secrets = [v for v in (credentials or {}).values() if isinstance(v, str) and len(v) >= 4]
    return redact_text(shlex.join(argv), secrets) or ""


def test_argv_keeps_the_flags_and_drops_the_proxy_password() -> None:
    line = argv_line(
        [
            "dl",
            "-w",
            "s1e1-s1e4",
            "-r",
            "HDR10",
            "-v",
            "H.264,H.265",
            "--list",
            "--proxy",
            "http://bob:hunter2@proxy.example.com:8080",
            "--remote",
            "EXAMPLE",
            "https://example.com/title/1",
        ]
    )
    assert "hunter2" not in line
    assert "bob" not in line
    assert "***@proxy.example.com:8080" in line
    assert "-w s1e1-s1e4" in line
    assert "-r HDR10" in line
    assert "--list" in line


def test_argv_drops_credential_values_and_url_tokens() -> None:
    line = argv_line(
        ["dl", "--remote", "EXAMPLE", "https://example.com/t?token=abc123"],
        credentials={"username": "bob", "password": "hunter2", "extra": "totp-seed"},
    )
    assert "hunter2" not in line
    assert "totp-seed" not in line
    assert "abc123" not in line
    assert "token=***" in line


def test_argv_does_not_mask_a_short_credential_value() -> None:
    line = argv_line(
        ["dl", "-w", "s1e1", "--remote", "EXAMPLE", "t1"], credentials={"username": "s1", "password": "e1"}
    )
    assert "-w s1e1" in line


@pytest.mark.parametrize("param", ["access_token", "auth_token", "client_secret", "api-key", "X-Api-Key"])
def test_argv_masks_affixed_secret_query_params(param: str) -> None:
    line = argv_line(["dl", "--remote", "EXAMPLE", f"https://example.com/t?{param}=abc123&kind=movie"])
    assert "abc123" not in line
    assert f"{param}=***" in line
    assert "kind=movie" in line


def test_tracks_handler_marks_the_title_live_before_it_fetches(monkeypatch: pytest.MonkeyPatch) -> None:
    """The dashboard should see the new title while get_tracks runs, not a title later."""
    published: list[tuple[str, dict[str, Any]]] = []
    seen_during_fetch: list[str | None] = []
    monkeypatch.setattr(store_mod.bus, "publish", lambda topic, data: published.append((topic, data)))

    class StubService:
        LICENSE_FIRST = False

        session = SimpleNamespace(headers={}, cookies=[])

        def fairplay_bridge(self) -> None:
            return None

        def get_tracks(self, title: Any) -> Tracks:
            seen_during_fetch.append(published[-1][1]["title"] if published else None)
            return Tracks()

        def get_chapters(self, title: Any) -> None:
            raise NotImplementedError

    async def run() -> None:
        store = store_mod.get_session_store()
        entry = await store.create(
            service_tag="EXAMPLE", service_instance=StubService(), session_id="live", owner_key=None
        )
        entry.presence.attached()
        entry.title_map = {"t1": FakeTitle("Example Show 2024 S01E01"), "t3": FakeTitle("Example Show 2024 S01E03")}
        published.clear()
        resp = await session_tracks_handler({"title_id": "t3"}, "live")
        assert resp.status == 200, resp.text
        assert seen_during_fetch == ["Example Show 2024 S01E03"]
        assert entry.current_title_id == "t3"
        assert entry.summary()["title"] == "Example Show 2024 S01E03"
        await store.delete("live")

    asyncio.run(run())


def test_the_create_event_carries_the_session_as_created(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    """The dashboard learns a new session with its licensing mode, client and login state, not the defaults."""
    from downstream.downloader.core.api import auth_policy, service_launch
    from downstream.downloader.core.api.events import bus
    from downstream.downloader.core.config import config
    from downstream.downloader.core.engine import EmbeddedEngine
    from downstream.downloader.core.services import Services

    class Service:
        _input_bridge = None
        log = None
        cache = None

        def authenticate(self, cookies: Any, credential: Any) -> None:
            pass

    monkeypatch.setattr(config.directories, "cache", tmp_path)
    monkeypatch.setattr(auth_policy, "validate_service", lambda service, policy=None: service)
    monkeypatch.setattr(auth_policy, "resolve_handler_proxy", lambda *args: (None, []))
    monkeypatch.setattr(auth_policy, "server_account_for", lambda *args: False)
    monkeypatch.setattr(service_launch, "choose_session_cdm", lambda *args: (True, 1080))
    monkeypatch.setattr(Services, "load", lambda service: Service)
    stub_service_build(monkeypatch, Service)

    async def run() -> list:
        mark = bus.seq
        result = await EmbeddedEngine().auth.create_session(
            "EXAMPLE", title_id="t", options={"session_id": str(uuid.uuid4()), "client": {"version": "1.0"}}
        )
        await store_mod.get_session_store().delete(result.session_id)
        return [e["data"] for e in bus.since(mark) if e["event"] == "session" and e["data"]["action"] == "create"]

    (created,) = asyncio.run(run())
    assert {k: created[k] for k in ("auth_status", "server_cdm", "server_cdm_max_height", "client")} == {
        "auth_status": "authenticating",
        "server_cdm": True,
        "server_cdm_max_height": 1080,
        "client": {"version": "1.0"},
    }
