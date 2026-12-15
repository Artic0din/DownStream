import asyncio
import importlib
import json
import threading
from pathlib import Path
from types import SimpleNamespace

import aiohttp
import pytest
from aiohttp.test_utils import TestClient, TestServer

VALID_RUN = "20261005-000000-123456-1-S01E01"
VALID_RUN_2 = "20261005-000001-123456-1-S01E02"
VALID_BATCH = "20261005-000000-abcdef"

# 5 s re-check interval / 0.25 s log poll (+1 boundary tick), and 5 s / 0.5 s batch poll (+1 boundary tick).
_RUN_RECHECK_TICKS = 21
_BATCH_RECHECK_TICKS = 11


def _terminal_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, password: str | None = None):
    monkeypatch.setenv("DOWNSTREAM_DATA", str(tmp_path))
    import downstream.web.sync
    import downstream.web.web

    importlib.reload(downstream.web.sync)
    web = importlib.reload(downstream.web.web)
    auth = {
        "password": web.hash_password(password) if password is not None else "synth-hash",
        "secret": "synth-signing",
    }
    web.write_config({**web.read_config(), "auth": auth})
    app = web.build_app(register_loops=False)
    real_sleep, ticks = asyncio.sleep, []

    async def tick(delay, result=None):
        if delay in (0.25, 0.5):
            ticks.append(delay)
            delay = 0.005
        return await real_sleep(delay, result)

    monkeypatch.setattr(web.asyncio, "sleep", tick)
    return web, app, auth, ticks


def _origin(client: TestClient) -> dict[str, str]:
    return {"Origin": f"http://{client.host}:{client.port}"}


async def _drain_ws(ws, *, timeout: float = 10.0) -> list[bytes]:
    chunks: list[bytes] = []

    async def _read():
        async for msg in ws:
            if msg.type == aiohttp.WSMsgType.BINARY:
                chunks.append(msg.data)
            elif msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                break

    await asyncio.wait_for(_read(), timeout=timeout)
    return chunks


@pytest.mark.parametrize(
    "params",
    [
        [("batch", VALID_BATCH), ("run", "../secret")],
        [("batch", VALID_BATCH), ("run", "not-a-run")],
        [("batch", VALID_BATCH), ("run", "")],
        [("run", VALID_RUN), ("batch", "../secret")],
        [("run", VALID_RUN), ("batch", "not-a-batch")],
        [("run", VALID_RUN), ("batch", "")],
        [("run", VALID_RUN), ("run", "../secret")],
        [("batch", VALID_BATCH), ("batch", "../secret")],
        [],
        [("run", ""), ("batch", "")],
        [("run", "../secret")],
        [("batch", "../secret")],
    ],
)
def test_terminal_rejects_invalid_or_traversal_params_even_when_other_param_is_valid(tmp_path, monkeypatch, params):
    web, app, auth, _ = _terminal_app(tmp_path, monkeypatch)
    web.sonarr_sync.RUNS_DIR.mkdir(parents=True, exist_ok=True)
    # Place a decoy file one directory up from RUNS_DIR to prove traversal cannot read it.
    (web.sonarr_sync.RUNS_DIR.parent / "secret.log").write_bytes(b"TOP-SECRET-DATA\n")

    async def go():
        async with TestClient(TestServer(app)) as client:
            client.session.cookie_jar.update_cookies({web.SESSION_COOKIE: web.session_value(auth)})
            with pytest.raises(aiohttp.WSServerHandshakeError) as exc_info:
                async with client.ws_connect("/api/terminal", params=params, headers=_origin(client)) as ws:
                    leaked = b"".join(await _drain_ws(ws))
                    pytest.fail(f"terminal unexpectedly accepted {params!r} and leaked {leaked!r}")
            return exc_info.value.status

    assert asyncio.run(go()) == 400


def test_terminal_streams_completed_live_and_combined_run_batch(tmp_path, monkeypatch):
    web, app, auth, _ = _terminal_app(tmp_path, monkeypatch)
    runs_dir = web.sonarr_sync.RUNS_DIR
    runs_dir.mkdir(parents=True, exist_ok=True)

    # 1) Completed run > 3 MB verifies tail offset and clean close.
    tail_marker = b"TAIL-END-MARKER\n"
    (runs_dir / f"{VALID_RUN}.log").write_bytes(b"A" * 3_100_000 + tail_marker)
    (runs_dir / f"{VALID_RUN}.json").write_text(
        json.dumps(
            {
                "id": VALID_RUN,
                "series": "Show",
                "sxxeyy": "S01E01",
                "outcome": "downloaded",
                "ended": "2026-10-05T00:01:00Z",
            }
        )
    )

    # 2) Live run in a batch appends a chunk mid-stream and then finishes.
    live_log = runs_dir / f"{VALID_RUN_2}.log"
    live_card = runs_dir / f"{VALID_RUN_2}.json"
    live_log.write_bytes(b"chunk-1\n")
    live_card.write_text(
        json.dumps(
            {
                "id": VALID_RUN_2,
                "batch": VALID_BATCH,
                "series": "Show",
                "sxxeyy": "S01E02",
                "outcome": "running",
            }
        )
    )
    active = {VALID_RUN_2: object()}
    monkeypatch.setattr(web.sonarr_sync.EpisodeRun, "active", active)

    async def go():
        async with TestClient(TestServer(app)) as client:
            client.session.cookie_jar.update_cookies({web.SESSION_COOKIE: web.session_value(auth)})

            # Completed single run
            async with client.ws_connect(f"/api/terminal?run={VALID_RUN}", headers=_origin(client)) as ws:
                completed_bytes = b"".join(await _drain_ws(ws))

            # Combined valid run + valid batch where batch episode streams live
            async with client.ws_connect(
                f"/api/terminal?run={VALID_RUN}&batch={VALID_BATCH}", headers=_origin(client)
            ) as ws:
                received = bytearray()
                while b"chunk-1\n" not in received:
                    msg = await asyncio.wait_for(ws.receive(), timeout=10.0)
                    assert msg.type == aiohttp.WSMsgType.BINARY
                    received.extend(msg.data)
                with live_log.open("ab") as f:
                    f.write(b"chunk-2\n")
                while b"chunk-2\n" not in received:
                    msg = await asyncio.wait_for(ws.receive(), timeout=10.0)
                    assert msg.type == aiohttp.WSMsgType.BINARY
                    received.extend(msg.data)
                live_card.write_text(
                    json.dumps(
                        {
                            "id": VALID_RUN_2,
                            "batch": VALID_BATCH,
                            "series": "Show",
                            "sxxeyy": "S01E02",
                            "outcome": "downloaded",
                            "ended": "2026-10-05T00:02:00Z",
                        }
                    )
                )
                active.pop(VALID_RUN_2, None)
                received.extend(b"".join(await _drain_ws(ws)))
                closed = ws.closed
            return completed_bytes, bytes(received), closed

    completed_bytes, combined_bytes, closed = asyncio.run(go())
    assert len(completed_bytes) == 3_000_000
    assert completed_bytes.endswith(tail_marker)
    assert tail_marker in combined_bytes
    assert b"Show S01E02" in combined_bytes
    assert b"chunk-1\n" in combined_bytes and b"chunk-2\n" in combined_bytes
    assert closed


def test_terminal_closes_promptly_on_logout_mid_stream(tmp_path, monkeypatch):
    web, app, auth, ticks = _terminal_app(tmp_path, monkeypatch)
    runs_dir = web.sonarr_sync.RUNS_DIR
    runs_dir.mkdir(parents=True, exist_ok=True)
    (runs_dir / f"{VALID_RUN}.log").write_bytes(b"before-logout\n")
    (runs_dir / f"{VALID_RUN}.json").write_text(json.dumps({"id": VALID_RUN, "outcome": "running"}))
    monkeypatch.setattr(web.sonarr_sync.EpisodeRun, "active", {VALID_RUN: object()})

    async def go():
        async with TestClient(TestServer(app)) as client:
            client.session.cookie_jar.update_cookies({web.SESSION_COOKIE: web.session_value(auth)})
            async with client.ws_connect(f"/api/terminal?run={VALID_RUN}", headers=_origin(client)) as ws:
                first = await asyncio.wait_for(ws.receive(), timeout=10.0)
                logout = await client.post("/api/logout", headers={"X-DownStream": "1"})
                before = len(ticks)
                await _drain_ws(ws)
                after = len(ticks) - before
                return first.data, logout.status, after, ws.closed

    first_data, logout_status, ticks_after, closed = asyncio.run(go())
    assert first_data == b"before-logout\n"
    assert logout_status == 200
    assert closed
    assert ticks_after <= _RUN_RECHECK_TICKS


@pytest.mark.parametrize("action", ["password", "logout-others"])
def test_terminal_closes_promptly_on_password_change_and_logout_others(tmp_path, monkeypatch, action):
    web, app, auth, ticks = _terminal_app(tmp_path, monkeypatch, password="password1" if action == "password" else None)
    runs_dir = web.sonarr_sync.RUNS_DIR
    runs_dir.mkdir(parents=True, exist_ok=True)
    (runs_dir / f"{VALID_RUN}.log").write_bytes(b"live-line\n")
    (runs_dir / f"{VALID_RUN}.json").write_text(json.dumps({"id": VALID_RUN, "outcome": "running"}))
    monkeypatch.setattr(web.sonarr_sync.EpisodeRun, "active", {VALID_RUN: object()})

    async def go():
        async with (
            TestClient(TestServer(app)) as viewer,
            TestClient(TestServer(app)) as owner,
        ):
            viewer.session.cookie_jar.update_cookies({web.SESSION_COOKIE: web.session_value(auth)})
            owner.session.cookie_jar.update_cookies({web.SESSION_COOKIE: web.session_value(auth)})
            async with viewer.ws_connect(f"/api/terminal?run={VALID_RUN}", headers=_origin(viewer)) as ws:
                first = await asyncio.wait_for(ws.receive(), timeout=10.0)
                if action == "password":
                    res = await owner.post(
                        "/api/password",
                        json={"current": "password1", "new": "new-password-2"},
                        headers={"X-DownStream": "1"},
                    )
                else:
                    res = await owner.post("/api/logout-others", headers={"X-DownStream": "1"})
                before = len(ticks)
                await _drain_ws(ws)
                return first.data, res.status, len(ticks) - before, ws.closed

    first_data, status, ticks_after, closed = asyncio.run(go())
    assert first_data == b"live-line\n"
    assert status == 200
    assert closed
    assert ticks_after <= _RUN_RECHECK_TICKS


def test_terminal_batch_closes_promptly_on_logout_while_waiting_for_next_episode(tmp_path, monkeypatch):
    web, app, auth, ticks = _terminal_app(tmp_path, monkeypatch)
    monkeypatch.setitem(web.sonarr_sync.running_jobs, VALID_BATCH, {"episodes": [], "stubs": {}})

    async def go():
        async with TestClient(TestServer(app)) as client:
            client.session.cookie_jar.update_cookies({web.SESSION_COOKIE: web.session_value(auth)})
            async with client.ws_connect(f"/api/terminal?batch={VALID_BATCH}", headers=_origin(client)) as ws:
                with pytest.raises(asyncio.TimeoutError):
                    await asyncio.wait_for(ws.receive(), timeout=0.05)
                assert not ws.closed and len(ticks) > 0
                logout = await client.post("/api/logout", headers={"X-DownStream": "1"})
                before = len(ticks)
                await _drain_ws(ws)
                return logout.status, len(ticks) - before, ws.closed

    logout_status, ticks_after, closed = asyncio.run(go())
    assert logout_status == 200
    assert closed
    assert ticks_after <= _BATCH_RECHECK_TICKS


def test_terminal_batch_stops_before_next_episode_when_revoked_mid_episode(tmp_path, monkeypatch):
    web, app, auth, ticks = _terminal_app(tmp_path, monkeypatch)
    runs_dir = web.sonarr_sync.RUNS_DIR
    runs_dir.mkdir(parents=True, exist_ok=True)
    (runs_dir / f"{VALID_RUN}.log").write_bytes(b"ep1-live\n")
    (runs_dir / f"{VALID_RUN}.json").write_text(
        json.dumps(
            {
                "id": VALID_RUN,
                "batch": VALID_BATCH,
                "series": "Show",
                "sxxeyy": "S01E01",
                "outcome": "running",
            }
        )
    )
    (runs_dir / f"{VALID_RUN_2}.log").write_bytes(b"ep2-must-not-leak\n")
    (runs_dir / f"{VALID_RUN_2}.json").write_text(
        json.dumps(
            {
                "id": VALID_RUN_2,
                "batch": VALID_BATCH,
                "series": "Show",
                "sxxeyy": "S01E02",
                "outcome": "downloaded",
                "ended": "2026-10-05T00:02:00Z",
            }
        )
    )
    monkeypatch.setattr(web.sonarr_sync.EpisodeRun, "active", {VALID_RUN: object()})

    async def go():
        async with TestClient(TestServer(app)) as client:
            client.session.cookie_jar.update_cookies({web.SESSION_COOKIE: web.session_value(auth)})
            async with client.ws_connect(f"/api/terminal?batch={VALID_BATCH}", headers=_origin(client)) as ws:
                received = bytearray()
                while b"ep1-live\n" not in received:
                    msg = await asyncio.wait_for(ws.receive(), timeout=10.0)
                    assert msg.type == aiohttp.WSMsgType.BINARY
                    received.extend(msg.data)
                logout = await client.post("/api/logout", headers={"X-DownStream": "1"})
                before = len(ticks)
                received.extend(b"".join(await _drain_ws(ws)))
                return bytes(received), logout.status, len(ticks) - before, ws.closed

    payload, logout_status, ticks_after, closed = asyncio.run(go())
    assert logout_status == 200
    assert closed
    assert ticks_after <= _RUN_RECHECK_TICKS
    assert b"ep1-live\n" in payload
    assert b"S01E02" not in payload
    assert b"ep2-must-not-leak\n" not in payload


def test_terminal_continuous_streaming_disconnects_on_logout_without_sleeps(tmp_path, monkeypatch):
    web, app, auth, ticks = _terminal_app(tmp_path, monkeypatch)
    runs_dir = web.sonarr_sync.RUNS_DIR
    runs_dir.mkdir(parents=True, exist_ok=True)
    log_path = runs_dir / f"{VALID_RUN}.log"
    log_path.write_bytes(b"burst-0\n")
    (runs_dir / f"{VALID_RUN}.json").write_text(json.dumps({"id": VALID_RUN, "outcome": "running"}))
    monkeypatch.setattr(web.sonarr_sync.EpisodeRun, "active", {VALID_RUN: object()})

    real_monotonic = web.time.monotonic
    offset = [0.0]
    monkeypatch.setattr(web.time, "monotonic", lambda: real_monotonic() + offset[0])

    real_read_step = web._read_log_step
    chunk_num = 0

    def growing_step(log, card, pos):
        nonlocal chunk_num
        step = real_read_step(log, card, pos)
        if not step.data:
            chunk_num += 1
            with log.open("ab") as f:
                f.write(f"burst-{chunk_num}\n".encode())
            return real_read_step(log, card, pos)
        return step

    monkeypatch.setattr(web, "_read_log_step", growing_step)

    async def go():
        async with TestClient(TestServer(app)) as client:
            client.session.cookie_jar.update_cookies({web.SESSION_COOKIE: web.session_value(auth)})
            async with client.ws_connect(f"/api/terminal?run={VALID_RUN}", headers=_origin(client)) as ws:
                first = await asyncio.wait_for(ws.receive(), timeout=10.0)
                logout = await client.post("/api/logout", headers={"X-DownStream": "1"})
                offset[0] += 5.5  # advance wall clock past the 5 s check window without any sleep tick
                await _drain_ws(ws)
                return first.data, logout.status, len(ticks), ws.closed

    first_data, logout_status, total_ticks, closed = asyncio.run(go())
    assert first_data.startswith(b"burst-")
    assert logout_status == 200
    assert closed
    assert total_ticks == 0


def test_terminal_isolated_coordinator_closes_promptly_on_logout_mid_stream(tmp_path, monkeypatch):
    from downstream.downloader.core.engine import FakeEngine
    from downstream.web.coordinator import JobCoordinator

    web, _, _, ticks = _terminal_app(tmp_path / "default", monkeypatch)
    coord = JobCoordinator(data_dir=tmp_path / "isolated", engine=FakeEngine())
    iso_auth = {"password": "iso-synth-hash", "secret": "isolated-secret"}
    coord.config_store.write({**coord.config_store.read_copy(), "auth": iso_auth})
    runs_dir = coord.runs_dir()
    runs_dir.mkdir(parents=True, exist_ok=True)
    (runs_dir / f"{VALID_RUN}.log").write_bytes(b"iso-live\n")
    (runs_dir / f"{VALID_RUN}.json").write_text(json.dumps({"id": VALID_RUN, "outcome": "running"}))
    coord.active_runs.add(VALID_RUN)
    iso_app = web.build_app(coordinator=coord, register_loops=False)

    async def go():
        async with TestClient(TestServer(iso_app)) as client:
            client.session.cookie_jar.update_cookies({web.SESSION_COOKIE: web.session_value(iso_auth)})
            async with client.ws_connect(f"/api/terminal?run={VALID_RUN}", headers=_origin(client)) as ws:
                first = await asyncio.wait_for(ws.receive(), timeout=10.0)
                logout = await client.post("/api/logout", headers={"X-DownStream": "1"})
                before = len(ticks)
                await _drain_ws(ws)
                return first.data, logout.status, len(ticks) - before, ws.closed

    first_data, logout_status, ticks_after, closed = asyncio.run(go())
    assert first_data == b"iso-live\n"
    assert logout_status == 200
    assert closed
    assert ticks_after <= _RUN_RECHECK_TICKS


def test_terminal_proxy_header_passed_before_proxy_auth_enabled_does_not_keep_socket_open(tmp_path, monkeypatch):
    web, app, auth, ticks = _terminal_app(tmp_path, monkeypatch)
    runs_dir = web.sonarr_sync.RUNS_DIR
    runs_dir.mkdir(parents=True, exist_ok=True)
    (runs_dir / f"{VALID_RUN}.log").write_bytes(b"line-1\n")
    (runs_dir / f"{VALID_RUN}.json").write_text(json.dumps({"id": VALID_RUN, "outcome": "running"}))
    monkeypatch.setattr(web.sonarr_sync.EpisodeRun, "active", {VALID_RUN: object()})

    async def go():
        async with TestClient(TestServer(app)) as client:
            client.session.cookie_jar.update_cookies({web.SESSION_COOKIE: web.session_value(auth)})
            headers = {**_origin(client), "Remote-User": "owner"}
            async with client.ws_connect(f"/api/terminal?run={VALID_RUN}", headers=headers) as ws:
                first = await asyncio.wait_for(ws.receive(), timeout=10.0)
                web.sonarr_sync.SETTINGS.update(proxy_auth_header="Remote-User", proxy_auth_from="127.0.0.1/32")
                logout = await client.post("/api/logout", headers={"X-DownStream": "1"})
                before = len(ticks)
                await _drain_ws(ws)
                return first.data, logout.status, len(ticks) - before, ws.closed

    first_data, logout_status, ticks_after, closed = asyncio.run(go())
    assert first_data == b"line-1\n"
    assert logout_status == 200
    assert closed
    assert ticks_after <= _RUN_RECHECK_TICKS


def test_terminal_active_session_stays_open_past_rechecks_and_checks_auth_off_loop(tmp_path, monkeypatch):
    web, app, auth, _ = _terminal_app(tmp_path, monkeypatch)
    runs_dir = web.sonarr_sync.RUNS_DIR
    runs_dir.mkdir(parents=True, exist_ok=True)
    log_path = runs_dir / f"{VALID_RUN}.log"
    card_path = runs_dir / f"{VALID_RUN}.json"
    log_path.write_bytes(b"start\n")
    card_path.write_text(json.dumps({"id": VALID_RUN, "outcome": "running"}))
    active = {VALID_RUN: object()}
    monkeypatch.setattr(web.sonarr_sync.EpisodeRun, "active", active)

    real_read_auth = web.read_auth
    auth_on_loop: list[bool] = []
    rechecked = asyncio.Event()

    async def go():
        loop = asyncio.get_running_loop()

        def watched_read_auth():
            auth_on_loop.append(threading.current_thread() is threading.main_thread())
            loop.call_soon_threadsafe(rechecked.set)
            return real_read_auth()

        async with TestClient(TestServer(app)) as client:
            client.session.cookie_jar.update_cookies({web.SESSION_COOKIE: web.session_value(auth)})
            async with client.ws_connect(f"/api/terminal?run={VALID_RUN}", headers=_origin(client)) as ws:
                first = await asyncio.wait_for(ws.receive(), timeout=10.0)
                monkeypatch.setattr(web, "read_auth", watched_read_auth)
                await asyncio.wait_for(rechecked.wait(), timeout=10.0)
                with log_path.open("ab") as f:
                    f.write(b"after-recheck\n")
                second = await asyncio.wait_for(ws.receive(), timeout=10.0)
                card_path.write_text(
                    json.dumps({"id": VALID_RUN, "outcome": "downloaded", "ended": "2026-10-05T00:05:00Z"})
                )
                active.pop(VALID_RUN, None)
                await _drain_ws(ws)
                return first.data, second.data, ws.closed

    first_data, second_data, closed = asyncio.run(go())
    assert first_data == b"start\n"
    assert second_data == b"after-recheck\n"
    assert closed
    assert auth_on_loop and not any(auth_on_loop)


@pytest.mark.parametrize("finish_point", ["after_read_step", "between_card_and_stat"])
def test_terminal_run_finishing_mid_read_never_loses_final_log_line(tmp_path, monkeypatch, finish_point):
    web, app, auth, _ = _terminal_app(tmp_path, monkeypatch)
    runs_dir = web.sonarr_sync.RUNS_DIR
    runs_dir.mkdir(parents=True, exist_ok=True)
    log_path = runs_dir / f"{VALID_RUN}.log"
    card_path = runs_dir / f"{VALID_RUN}.json"
    log_path.write_bytes(b"first-line\n")
    card_path.write_text(json.dumps({"id": VALID_RUN, "outcome": "running"}))
    active = {VALID_RUN: object()}
    monkeypatch.setattr(web.sonarr_sync.EpisodeRun, "active", active)

    finished = False

    def finish_run():
        nonlocal finished
        finished = True
        with log_path.open("ab") as f:
            f.write(b"final-line\n")
        card_path.write_text(json.dumps({"id": VALID_RUN, "outcome": "failed", "ended": "2026-10-05T00:05:00Z"}))
        active.pop(VALID_RUN, None)

    if finish_point == "after_read_step":
        real_step = web._read_log_step

        def hooked_step(log, card, pos):
            step = real_step(log, card, pos)
            if not step.data and not finished:
                # Writer finishes after the worker read saw EOF, before send_log checks end state.
                finish_run()
            return step

        monkeypatch.setattr(web, "_read_log_step", hooked_step)
    else:
        path_cls = type(card_path)
        real_read_text = path_cls.read_text
        card_reads = 0

        def hooked_read_text(self, *args, **kwargs):
            nonlocal card_reads
            text = real_read_text(self, *args, **kwargs)
            if self == card_path:
                card_reads += 1
                if card_reads == 2 and not finished:
                    # Writer finishes between reading the card and statting the log.
                    finish_run()
            return text

        monkeypatch.setattr(path_cls, "read_text", hooked_read_text)

    async def go():
        async with TestClient(TestServer(app)) as client:
            client.session.cookie_jar.update_cookies({web.SESSION_COOKIE: web.session_value(auth)})
            async with client.ws_connect(f"/api/terminal?run={VALID_RUN}", headers=_origin(client)) as ws:
                return b"".join(await _drain_ws(ws))

    payload = asyncio.run(go())
    assert payload == b"first-line\nfinal-line\n"


def test_terminal_unreadable_log_raises_permission_error_instead_of_clean_close(tmp_path, monkeypatch):
    web, _, _, _ = _terminal_app(tmp_path, monkeypatch)
    runs_dir = web.sonarr_sync.RUNS_DIR
    runs_dir.mkdir(parents=True, exist_ok=True)
    log_path = runs_dir / f"{VALID_RUN}.log"
    log_path.write_bytes(b"cannot-read\n")
    (runs_dir / f"{VALID_RUN}.json").write_text(json.dumps({"id": VALID_RUN, "ended": "2026-10-05T00:05:00Z"}))

    path_cls = type(log_path)
    real_open = path_cls.open

    def denied_open(self, *args, **kwargs):
        if self == log_path:
            raise PermissionError("log unreadable")
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(path_cls, "open", denied_open)

    class Socket:
        closed = False

        async def prepare(self, request):
            pass

        async def send_bytes(self, data):
            pass

        async def close(self):
            self.closed = True

    socket = Socket()
    monkeypatch.setattr(web.web, "WebSocketResponse", lambda **kwargs: socket)
    request = SimpleNamespace(headers={"Origin": "http://localhost"}, host="localhost", query={"run": VALID_RUN})
    with pytest.raises(PermissionError, match="log unreadable"):
        asyncio.run(web.terminal(request))
    assert not socket.closed


def test_terminal_log_and_card_reads_run_off_event_loop_without_stalling_http(tmp_path, monkeypatch):
    web, app, auth, _ = _terminal_app(tmp_path, monkeypatch)
    runs_dir = web.sonarr_sync.RUNS_DIR
    runs_dir.mkdir(parents=True, exist_ok=True)
    log_path = runs_dir / f"{VALID_RUN}.log"
    card_path = runs_dir / f"{VALID_RUN}.json"
    log_path.write_bytes(b"slow-disk-log\n")
    card_path.write_text(json.dumps({"id": VALID_RUN, "outcome": "downloaded", "ended": "2026-10-05T00:05:00Z"}))

    path_cls = type(log_path)
    real_stat = path_cls.stat
    real_open = path_cls.open
    real_read_text = path_cls.read_text

    io_on_loop: list[tuple[str, bool]] = []
    read_entered = threading.Event()
    release_read = threading.Event()
    blocked_once = False

    def watched_stat(self, *args, **kwargs):
        if self == log_path:
            io_on_loop.append(("log.stat", threading.current_thread() is threading.main_thread()))
        return real_stat(self, *args, **kwargs)

    def watched_open(self, *args, **kwargs):
        nonlocal blocked_once
        if self == log_path:
            on_main = threading.current_thread() is threading.main_thread()
            io_on_loop.append(("log.open", on_main))
            if not blocked_once:
                blocked_once = True
                read_entered.set()
                if not on_main:
                    assert release_read.wait(timeout=5.0), "slow disk read gate was never released"
        return real_open(self, *args, **kwargs)

    def watched_read_text(self, *args, **kwargs):
        if self == card_path:
            io_on_loop.append(("card.read_text", threading.current_thread() is threading.main_thread()))
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(path_cls, "stat", watched_stat)
    monkeypatch.setattr(path_cls, "open", watched_open)
    monkeypatch.setattr(path_cls, "read_text", watched_read_text)

    async def go():
        async with TestClient(TestServer(app)) as client:
            client.session.cookie_jar.update_cookies({web.SESSION_COOKIE: web.session_value(auth)})

            async def stream_terminal():
                async with client.ws_connect(f"/api/terminal?run={VALID_RUN}", headers=_origin(client)) as ws:
                    return b"".join(await _drain_ws(ws))

            ws_task = asyncio.create_task(stream_terminal())
            try:
                await asyncio.wait_for(asyncio.to_thread(read_entered.wait, 3.0), timeout=4.0)
                # While log disk I/O is blocked on a worker thread, concurrent HTTP must still respond immediately.
                health = await asyncio.wait_for(client.get("/health"), timeout=1.0)
                health_status = health.status
            finally:
                release_read.set()
            payload = await asyncio.wait_for(ws_task, timeout=10.0)
            return health_status, payload

    health_status, payload = asyncio.run(go())
    assert health_status == 200
    assert payload == b"slow-disk-log\n"
    ops = {op for op, _ in io_on_loop}
    assert {"log.stat", "log.open", "card.read_text"} <= ops
    assert not any(on_main for _, on_main in io_on_loop), f"blocking I/O ran on event loop: {io_on_loop}"
