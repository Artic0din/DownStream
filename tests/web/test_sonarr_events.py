"""Connection test payload captured from an isolated Sonarr 5.0.0.3119 with an empty library."""

import asyncio
import json
import threading
from pathlib import Path

import pytest
from aiohttp.test_utils import TestClient, TestServer

from downstream.web import sonarr_events as events


TEST_EVENT = json.loads((Path(__file__).parent / "fixtures/sonarr-v5-test.json").read_text())


def configure_target(monkeypatch, web):
    target = web.sonarr.SonarrTarget(url="url", api_key="separate")
    monkeypatch.setattr(web.sonarr_sync, "sonarr_target", lambda *, coordinator: target)


def test_events_survive_restart_without_payload_or_key_and_coalesce(tmp_path):
    queue = events.EventQueue(tmp_path)
    queue.configure("main-url", "primary")
    for address, token in [("main-url", "secondary"), ("moved-url", "primary"), ("main-url", "")]:
        assert not queue.accept(address, token, TEST_EVENT)
    assert queue.accept("main-url", "primary", TEST_EVENT)
    assert queue.pending() is None
    first = {**TEST_EVENT, "eventType": "Download"}
    second = {**TEST_EVENT, "eventType": "EpisodeFileDelete"}
    assert queue.accept("main-url", "primary", first)
    assert queue.accept("main-url", "primary", dict(reversed(list(first.items()))))
    restarted = events.EventQueue(tmp_path)
    work = restarted.pending()
    assert work == (events.digest("main-url"), 1)
    assert restarted.accept("main-url", "primary", second)
    restarted.complete(work)
    assert restarted.pending() == (events.digest("main-url"), 2)
    restarted.complete(restarted.pending())
    assert restarted.accept("main-url", "primary", first)
    assert restarted.pending() is None
    for path in tmp_path.glob("*.json"):
        assert all(secret not in path.read_text() for secret in ["primary", "secondary", "Test Title", "testpath"])


def test_webhook_rejects_stale_selectors_even_with_the_current_secret(tmp_path, monkeypatch):
    from downstream.web import web

    monkeypatch.setattr(web, "read_auth", lambda *a: {"password": "set", "api_key": "admin"})
    coord = web.JobCoordinator(data_dir=tmp_path)
    web.write_config({"settings": {"sonarr_url": "url", "sonarr_api_key": "separate"}}, coordinator=coord)
    queue = events.EventQueue(tmp_path)
    queue.configure("url", "primary")
    body = {**TEST_EVENT, "eventType": "Download"}

    async def go():
        async with TestClient(TestServer(web.build_app(coordinator=coord, register_loops=False))) as client:
            for headers in ({}, {"X-Api-Key": "admin"}, {"X-DownStream": "1"}, {events.HEADER: "secondary"}):
                assert (await client.post(events.PATH, headers=headers, json=body)).status == 401
            for route in ("/api/sync", "/api/v1/downloads"):
                assert (await client.post(route, headers={events.HEADER: "primary"}, json=body)).status in (401, 403)
            for token in ("secondary", "primary"):
                resp = await client.post(events.PATH + "?sonarr=4K", headers={events.HEADER: token}, json=body)
                assert resp.status == 401
            assert not queue.pending()
            resp = await client.post(events.PATH, headers={events.HEADER: "primary"}, json=body)
            assert resp.status == 200
            assert queue.pending() == (events.digest("url"), 1)

    asyncio.run(go())


async def test_connect_rejects_obsolete_selector_before_contacting_sonarr(monkeypatch):
    from downstream.web import web

    app = web.web.Application()
    app.router.add_post("/api/sonarr/connect", web.enable_sonarr_events)
    calls = []
    monkeypatch.setattr(web, "connect_sonarr", lambda *args: calls.append(args))
    async with TestClient(TestServer(app)) as client:
        response = await client.post("/api/sonarr/connect", json={"url": "https://home.invalid", "sonarr": "4K"})
        assert response.status == 400
        response = await client.post("/api/sonarr/connect?sonarr=4K", json={"url": "https://home.invalid"})
        assert response.status == 400
    assert not calls


@pytest.mark.parametrize("reconnect", [False, True])
def test_connection_uses_v5_schema_and_replaces_only_its_own_hook(tmp_path, reconnect):
    import responses
    from downstream.web import web

    url = "https://example.invalid"
    address = url + "/api/v5/connection"
    coord = web.JobCoordinator(data_dir=tmp_path)
    web.write_config({"settings": {"sonarr_url": url, "sonarr_api_key": "separate"}}, coordinator=coord)
    queue = events.EventQueue(tmp_path)
    hooks = [
        {"name": "DownStream", "id": 5, "implementation": "Discord"},
        {"name": "Unrelated", "id": 6, "implementation": "Webhook"},
    ]
    fields = [{"name": "url"}, {"name": "method", "value": 1}, {"name": "headers"}]
    with responses.RequestsMock() as server:
        server.get(address + "/schema", json=[{"implementation": "Webhook", "fields": fields}])
        if reconnect:
            queue.configure(url, "old")
            assert queue.accept(url, "old", {"eventType": "Download"})
            hooks.append({"name": "DownStream", "id": 7, "implementation": "Webhook"})
            server.put(address + "/7", json={"id": 7})
        else:
            server.post(address, json={"id": 7})
        server.get(address, json=hooks)
        web.connect_sonarr("https://home.invalid/", coord)
        request = server.calls[-1].request
        payload = json.loads(request.body)
        assert payload["onSeriesAdd"] and payload["onDownload"] and payload["onEpisodeFileDelete"]
        f = {field["name"]: field["value"] for field in payload["fields"]}
        assert f["url"] == "https://home.invalid/api/sonarr/webhook"
        secret = f["headers"][0]["value"]
        assert secret != "separate" and secret not in queue.path.read_text()
        assert queue.accept(url, secret, TEST_EVENT)
        assert not queue.accept(url, "old", TEST_EVENT)
        assert queue.pending() == ((events.digest(url), 1) if reconnect else None)


def test_events_use_one_authoritative_sync_and_do_not_overlap_scheduled_work(tmp_path, monkeypatch):
    from downstream.web import web

    sync = web.sonarr_sync
    coord = sync.COORDINATOR
    queue = events.EventQueue(tmp_path)
    monkeypatch.setattr(web, "event_queue", lambda coord: queue)
    configure_target(monkeypatch, web)
    queue.configure("url", "primary")
    for event in ("Download", "EpisodeFileDelete", "Download"):
        assert queue.accept("url", "primary", {**TEST_EVENT, "eventType": event})
    calls = []
    monkeypatch.setattr(sync, "in_download_window", lambda: True)
    monkeypatch.setattr(sync, "read_file", lambda *a: {"series": {}})
    monkeypatch.setattr(sync, "automatic_episodes", lambda config: [{"id": 333}])
    monkeypatch.setattr(sync, "sync", lambda config, settings, eps, **kw: calls.append((eps, kw["kind"])) or 0)
    with coord.sweep_lock:
        web.process_sonarr_events(coord)
    assert not calls and queue.pending()
    web.process_sonarr_events(coord)
    web.process_sonarr_events(coord)
    assert calls == [([{"id": 333}], "auto")]
    assert not queue.pending()


def test_failed_reconnect_keeps_old_key_and_limits_new_key_to_tests(tmp_path):
    queue = events.EventQueue(tmp_path)
    queue.configure("url", "old")
    with pytest.raises(OSError), queue.install("url", "new"):
        assert queue.accept("url", "new", TEST_EVENT)
        assert not queue.accept("url", "new", {"eventType": "Download"})
        raise OSError
    assert queue.accept("url", "old", TEST_EVENT)
    assert not queue.accept("url", "new", TEST_EVENT)


def test_events_leave_queued_items_for_import_admission_checks(tmp_path, monkeypatch):
    from downstream.web import web

    sync = web.sonarr_sync
    coord = sync.JobCoordinator(data_dir=tmp_path)
    queue = events.EventQueue(tmp_path)
    queue.configure("url", "primary")
    assert queue.accept("url", "primary", {**TEST_EVENT, "eventType": "Download"})
    monkeypatch.setattr(web, "event_queue", lambda c: queue)
    configure_target(monkeypatch, web)
    coord.waiting = {
        "1": {"id": "1", "episodeId": 1, "tvdbId": 1, "replace": False},
        "2": {"id": "2", "episodeId": 2, "tvdbId": 1, "replace": True},
    }
    monkeypatch.setattr(sync, "in_download_window", lambda: True)
    monkeypatch.setattr(sync, "read_file", lambda *a: {"series": {}})
    monkeypatch.setattr(sync, "automatic_episodes", lambda config: [{"id": 555, "series": {"tvdbId": 1}}])
    cancelled = []
    monkeypatch.setattr(sync, "cancel_queued", lambda card, **kw: cancelled.append(card["id"]))
    synced = []
    monkeypatch.setattr(sync, "run_episodes", lambda _cfg, _settings, eps, *_a, **_kw: synced.append(eps) or 0)
    assert not web.process_sonarr_events(coord)
    assert not cancelled
    assert list(coord.waiting) == ["1", "2"]
    assert synced == [[{"id": 555, "series": {"tvdbId": 1}}]]
    assert not queue.pending()


def test_event_queue_uses_monotonic_sequence_when_clock_steps_back(tmp_path, monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(events.time, "time", lambda: clock[0])
    queue = events.EventQueue(tmp_path)
    queue.configure("url", "primary")
    assert queue.accept("url", "primary", {**TEST_EVENT, "eventType": "Download"})
    first = queue.pending()
    clock[0] = 50.0
    assert queue.accept("url", "primary", {**TEST_EVENT, "eventType": "EpisodeFileDelete"})
    second = queue.pending()
    assert second[1] > first[1]
    queue.complete(first)
    assert queue.pending() == second
    queue.complete(second)
    assert not queue.pending()


def test_corrupt_event_store_is_quarantined_and_recovers(tmp_path):
    queue = events.EventQueue(tmp_path)
    for bad in ("{not-json", "[]"):
        corrupt = queue.path.with_suffix(".json.corrupt")
        corrupt.unlink(missing_ok=True)
        queue.path.write_text(bad, encoding="utf-8")
        assert queue.pending() is None
        assert corrupt.exists()
        queue.configure("url", "primary")
        assert queue.accept("url", "primary", {**TEST_EVENT, "eventType": "Download"})
        assert queue.pending() == (events.digest("url"), 1)
        queue.complete(queue.pending())
        assert not queue.pending()
    assert not queue.pending()


def test_unexpected_error_keeps_pending_marker_and_recovers(tmp_path, monkeypatch):
    from downstream.web import web

    sync = web.sonarr_sync
    coord = sync.JobCoordinator(data_dir=tmp_path)
    queue = events.EventQueue(tmp_path)
    queue.configure("url", "primary")
    assert queue.accept("url", "primary", {**TEST_EVENT, "eventType": "Download"})
    monkeypatch.setattr(web, "event_queue", lambda c: queue)
    configure_target(monkeypatch, web)
    monkeypatch.setattr(sync, "in_download_window", lambda: True)
    monkeypatch.setattr(sync, "read_file", lambda *a: {"series": {}})
    attempts = []

    def episodes(_config):
        attempts.append("run")
        if len(attempts) == 1:
            raise KeyError("episodes")
        return [{"id": 777}]

    synced = []
    monkeypatch.setattr(sync, "automatic_episodes", episodes)
    monkeypatch.setattr(sync, "sync", lambda config, settings, eps, **kw: synced.append(eps) or 0)
    assert web.process_sonarr_events(coord) is True
    assert queue.pending()
    assert web.process_sonarr_events(coord) is False
    assert not queue.pending()
    assert synced == [[{"id": 777}]]


def test_watch_sonarr_events_backs_off_and_resets_after_recovery(monkeypatch):
    from downstream.web import web

    sleeps = []
    outcomes = iter([True, True, True, True, True, True, False])

    async def fake_sleep(delay):
        sleeps.append(delay)
        if len(sleeps) >= 8:
            raise asyncio.CancelledError

    monkeypatch.setattr(web.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(web, "process_sonarr_events", lambda _coord: next(outcomes))

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(web.watch_sonarr_events(web.COORDINATOR))
    assert sleeps == [1, 5.0, 10.0, 20.0, 40.0, 60.0, 60.0, 1]


def test_only_the_original_primary_queue_entry_can_authenticate_or_trigger_sync(tmp_path, monkeypatch):
    from downstream.web import web

    coord = web.JobCoordinator(data_dir=tmp_path)
    configure_target(monkeypatch, web)
    queue = events.EventQueue(tmp_path)
    address = events.digest("url")
    old = {"address": address, "key": events.digest("secondary"), "seq": 7, "pending": 7}
    queue.path.write_text(json.dumps({"4K": old}))
    assert not queue.accept("url", "secondary", TEST_EVENT)
    assert queue.pending() is None
    assert not web.process_sonarr_events(coord)

    primary = {"address": address, "key": events.digest("primary"), "seq": 3, "pending": 3}
    queue.path.write_text(json.dumps({"4K": old, "": primary}))
    assert queue.accept("url", "primary", TEST_EVENT)
    assert not queue.accept("url", "secondary", TEST_EVENT)
    assert queue.pending() == (address, 3)
    queue.complete((address, 3))
    assert not queue.pending()
    assert events.digest("secondary") not in queue.path.read_text()


def test_ack_and_coalesced_authoritative_refresh_within_five_seconds(tmp_path, monkeypatch):
    from downstream.web import web

    sync = web.sonarr_sync
    coord = sync.COORDINATOR
    queue = events.EventQueue(tmp_path)
    queue.configure("url", "key")
    monkeypatch.setattr(web, "event_queue", lambda coord: queue)
    configure_target(monkeypatch, web)
    monkeypatch.setattr(sync, "in_download_window", lambda: True)
    monkeypatch.setattr(sync, "read_file", lambda *a: {"series": {}})
    monkeypatch.setattr(sync, "automatic_episodes", lambda config: [{"id": 444}])
    monkeypatch.setattr(coord, "waiting", {})
    calls = []

    async def go():
        loop = asyncio.get_running_loop()
        seen = asyncio.Event()

        def refresh(config, settings, eps, **kwargs):
            calls.append(eps)
            loop.call_soon_threadsafe(seen.set)
            return 0

        monkeypatch.setattr(sync, "sync", refresh)
        async with TestClient(
            TestServer(web.build_app(coordinator=web.JobCoordinator(data_dir=tmp_path), register_loops=False))
        ) as client:
            worker = asyncio.create_task(web.watch_sonarr_events(coord))
            try:
                start = loop.time()
                times = []
                for event in ("Download", "EpisodeFileDelete", "Download"):
                    sent = loop.time()
                    response = await client.post(
                        events.PATH, headers={events.HEADER: "key"}, json={**TEST_EVENT, "eventType": event}
                    )
                    assert response.status == 200
                    times.append(loop.time() - sent)
                assert queue.pending() and not calls
                await asyncio.wait_for(seen.wait(), timeout=5)
                elapsed = loop.time() - start
                print(f"max ACK {max(times) * 1000:.1f} ms, refresh {elapsed:.3f} s")
                assert max(times) < 0.2 and elapsed < 5
                assert calls == [[{"id": 444}]]
            finally:
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)

    asyncio.run(go())


def test_events_stay_pending_outside_download_window_until_window_opens(tmp_path, monkeypatch):
    from downstream.web import web

    sync = web.sonarr_sync
    coord = sync.JobCoordinator(data_dir=tmp_path)
    queue = events.EventQueue(tmp_path)
    queue.configure("url", "primary")
    assert queue.accept("url", "primary", {**TEST_EVENT, "eventType": "Download"})
    allowed = [False]
    synced = []
    monkeypatch.setattr(web, "event_queue", lambda c: queue)
    configure_target(monkeypatch, web)
    monkeypatch.setattr(sync, "in_download_window", lambda: allowed[0])
    monkeypatch.setattr(sync, "read_file", lambda *a: {"series": {}})
    monkeypatch.setattr(sync, "automatic_episodes", lambda _config: [{"id": 888}])
    monkeypatch.setattr(sync, "sync", lambda config, settings, eps, **kw: synced.append(eps) or 0)

    assert web.process_sonarr_events(coord) is False
    assert synced == [] and queue.pending()

    allowed[0] = True
    assert web.process_sonarr_events(coord) is False
    assert synced == [[{"id": 888}]]
    assert not queue.pending()


def test_watch_sonarr_events_runs_on_daemon_thread_and_cancels_cleanly_when_blocked(monkeypatch):
    from downstream.web import web

    entered = threading.Event()
    unblock = threading.Event()
    observed_daemon = []
    real_sleep = asyncio.sleep

    async def fast_sleep(_delay):
        await real_sleep(0)

    def blocked_process(_coord):
        observed_daemon.append(threading.current_thread().daemon)
        entered.set()
        unblock.wait(timeout=5)
        return False

    monkeypatch.setattr(web.asyncio, "sleep", fast_sleep)
    monkeypatch.setattr(web, "process_sonarr_events", blocked_process)

    async def go():
        worker = asyncio.create_task(web.watch_sonarr_events(web.COORDINATOR))
        try:
            await asyncio.to_thread(entered.wait, 2)
            worker.cancel()
            results = await asyncio.wait_for(asyncio.gather(worker, return_exceptions=True), timeout=1)
            assert isinstance(results[0], asyncio.CancelledError)
        finally:
            unblock.set()

    asyncio.run(go())
    assert observed_daemon == [True]


def test_configure_preserves_pending_work_when_address_changes(tmp_path):
    queue = events.EventQueue(tmp_path)
    queue.configure("https://old.invalid", "primary")
    assert queue.accept("https://old.invalid", "primary", {**TEST_EVENT, "eventType": "Download"})
    before = queue.pending()
    queue.configure("https://new.invalid", "secondary")
    after = queue.pending()
    assert after[0] == events.digest("https://new.invalid")
    assert after[1] > before[1]
    queue.complete(before)
    assert queue.pending() == after
    assert not queue.accept("https://new.invalid", "primary", TEST_EVENT)
    assert queue.accept("https://new.invalid", "secondary", TEST_EVENT)


def test_install_checks_storage_before_calling_sonarr(tmp_path, monkeypatch):
    queue = events.EventQueue(tmp_path)
    monkeypatch.setattr(queue, "_save", lambda _state: (_ for _ in ()).throw(OSError("read-only")))
    called = False
    with pytest.raises(OSError), queue.install("https://sonarr.invalid", "tok"):
        called = True
    assert not called
    assert not events._TESTS


def test_reconciliation_failure_logs_redact_webhook_and_api_secrets(tmp_path, monkeypatch, capsys):
    from downstream.web import web

    sync = web.sonarr_sync
    coord = sync.JobCoordinator(data_dir=tmp_path)
    queue = events.EventQueue(tmp_path)
    queue.configure("url", "primary")
    assert queue.accept("url", "primary", {**TEST_EVENT, "eventType": "Download"})
    secret_msg = (
        "boom X-DownStream-Sonarr: super-webhook-token X-Api-Key: super-sonarr-key "
        "https://user:pass@sonarr.internal/api?apikey=abc"
    )
    monkeypatch.setattr(web, "event_queue", lambda c: queue)
    configure_target(monkeypatch, web)
    monkeypatch.setattr(sync, "in_download_window", lambda: True)
    monkeypatch.setattr(sync, "read_file", lambda *a: {"series": {}})
    monkeypatch.setattr(sync, "automatic_episodes", lambda _c: (_ for _ in ()).throw(RuntimeError(secret_msg)))

    assert web.process_sonarr_events(coord) is True

    sleeps = []

    async def stop_after_one(delay):
        sleeps.append(delay)
        if len(sleeps) >= 2:
            raise asyncio.CancelledError

    monkeypatch.setattr(web.asyncio, "sleep", stop_after_one)
    monkeypatch.setattr(web, "process_sonarr_events", lambda _c: (_ for _ in ()).throw(RuntimeError(secret_msg)))
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(web.watch_sonarr_events(coord))

    out = capsys.readouterr().out
    assert "Sonarr event reconciliation failed" in out
    assert "Could not process Sonarr events" in out
    for secret in ("super-webhook-token", "super-sonarr-key", "user:pass", "apikey=abc"):
        assert secret not in out
    assert "super-webhook-token" not in sync.no_credentials('{"X-DownStream-Sonarr": "super-webhook-token"}')


def test_event_queue_tells_replays_by_its_own_clock(tmp_path):
    clock = [1000.0]
    queue = events.EventQueue(tmp_path, clock=lambda: clock[0])
    queue.configure("url", "primary")
    body = {**TEST_EVENT, "eventType": "Download"}
    assert queue.accept("url", "primary", body)
    first = queue.pending()
    clock[0] += 59
    assert queue.accept("url", "primary", body)
    assert queue.pending() == first  # the same delivery within a minute: nothing new
    clock[0] += 1
    assert queue.accept("url", "primary", body)
    assert queue.pending()[1] > first[1]  # a minute on, the same body is a new change
