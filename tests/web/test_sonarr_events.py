"""Connection test payload captured from an isolated Sonarr 5.0.0.3119 with an empty library."""

import asyncio
import json
from pathlib import Path

import pytest
from aiohttp.test_utils import TestClient, TestServer

from downstream.web import sonarr_events as events


TEST_EVENT = json.loads((Path(__file__).parent / "fixtures/sonarr-v5-test.json").read_text())


def test_events_survive_restart_without_payload_or_key_and_coalesce(tmp_path):
    queue = events.EventQueue(tmp_path)
    queue.configure("", "main-url", "primary")
    queue.configure("4K", "other-url", "secondary")
    for name, address, token in [
        ("4K", "other-url", "primary"),
        ("", "main-url", "secondary"),
        ("", "moved-url", "primary"),
        ("", "main-url", ""),
        ("unknown", "", ""),
    ]:
        assert not queue.accept(name, address, token, TEST_EVENT)
    assert queue.accept("", "main-url", "primary", TEST_EVENT)
    assert queue.pending() == {}
    first = {**TEST_EVENT, "eventType": "Download"}
    second = {**TEST_EVENT, "eventType": "EpisodeFileDelete"}
    assert queue.accept("", "main-url", "primary", first)
    assert queue.accept("", "main-url", "primary", dict(reversed(list(first.items()))))
    restarted = events.EventQueue(tmp_path)
    work = restarted.pending()
    assert list(work) == [""]
    assert restarted.accept("", "main-url", "primary", second)
    restarted.complete("", work[""])
    assert list(restarted.pending()) == [""]
    restarted.complete("", restarted.pending()[""])
    assert restarted.accept("", "main-url", "primary", first)
    assert restarted.pending() == {}
    for path in tmp_path.glob("*.json"):
        assert all(secret not in path.read_text() for secret in ["primary", "secondary", "Test Title", "testpath"])


def test_webhook_only_accepts_its_own_instance_secret(tmp_path, monkeypatch):
    from downstream.web import web

    monkeypatch.setattr(web, "read_auth", lambda *a: {"password": "set", "api_key": "admin"})
    monkeypatch.setattr(web, "sonarr_event_target", lambda name, coord: ("url" + name, {}))
    queue = events.EventQueue(tmp_path)
    monkeypatch.setattr(web, "event_queue", lambda coord: queue)
    queue.configure("", "url", "primary")
    queue.configure("4K", "url4K", "secondary")
    body = {**TEST_EVENT, "eventType": "Download"}

    async def go():
        async with TestClient(
            TestServer(web.build_app(coordinator=web.JobCoordinator(data_dir=tmp_path), register_loops=False))
        ) as client:
            for headers in ({}, {"X-Api-Key": "admin"}, {"X-DownStream": "1"}, {events.HEADER: "secondary"}):
                assert (await client.post(events.PATH, headers=headers, json=body)).status == 401
            for route in ("/api/sync", "/api/v1/downloads"):
                assert (await client.post(route, headers={events.HEADER: "primary"}, json=body)).status in (401, 403)
            resp = await client.post(events.PATH + "?sonarr=4K", headers={events.HEADER: "secondary"}, json=body)
            assert resp.status == 200
            assert list(queue.pending()) == ["4K"]

    asyncio.run(go())


def test_connection_uses_v5_schema_and_replaces_only_its_own_hook(tmp_path, monkeypatch):
    import responses
    from downstream.web import web

    address = "https://example.invalid/api/v5/connection"
    queue = events.EventQueue(tmp_path)
    monkeypatch.setattr(web, "event_queue", lambda coord: queue)
    monkeypatch.setattr(
        web, "sonarr_event_target", lambda name, coord: ("https://example.invalid", {"X-Api-Key": "separate"})
    )
    fields = [{"name": "url"}, {"name": "method", "value": 1}, {"name": "headers"}]
    with responses.RequestsMock() as server:
        server.get(address + "/schema", json=[{"implementation": "Webhook", "fields": fields}])
        server.get(address, json=[{"name": "DownStream", "id": 7, "implementation": "Webhook"}])
        server.put(address + "/7", json={"id": 7})
        web.connect_sonarr("4K", "https://home.invalid/", web.COORDINATOR)
        request = server.calls[-1].request
        payload = json.loads(request.body)
        assert payload["onSeriesAdd"] and payload["onDownload"] and payload["onEpisodeFileDelete"]
        f = {field["name"]: field["value"] for field in payload["fields"]}
        assert f["url"] == "https://home.invalid/api/sonarr/webhook?sonarr=4K"
        secret = f["headers"][0]["value"]
        assert secret != "separate" and secret not in queue.path.read_text()
        assert queue.accept("4K", "https://example.invalid", secret, TEST_EVENT)
        assert not queue.accept("", "https://example.invalid", secret, TEST_EVENT)


def test_events_use_one_authoritative_sync_and_do_not_overlap_scheduled_work(tmp_path, monkeypatch):
    from downstream.web import web

    sync = web.sonarr_sync
    coord = sync.COORDINATOR
    queue = events.EventQueue(tmp_path)
    monkeypatch.setattr(web, "event_queue", lambda coord: queue)
    monkeypatch.setattr(web, "sonarr_event_target", lambda name, coord: ("url", {}))
    queue.configure("", "url", "primary")
    for event in ("Download", "EpisodeFileDelete", "Download"):
        assert queue.accept("", "url", "primary", {**TEST_EVENT, "eventType": event})
    calls = []
    monkeypatch.setattr(sync, "in_download_window", lambda: True)
    monkeypatch.setattr(sync, "read_file", lambda *a: {"series": {}})
    monkeypatch.setattr(sync, "automatic_episodes", lambda config: [{"id": 333}])
    monkeypatch.setattr(
        sync, "sync", lambda config, settings, eps, **kw: calls.append((sync.instance(), eps, kw["kind"])) or 0
    )
    with coord.sweep_lock:
        web.process_sonarr_events(coord)
    assert not calls and queue.pending()
    web.process_sonarr_events(coord)
    web.process_sonarr_events(coord)
    assert calls == [(None, [{"id": 333}], "auto")]
    assert not queue.pending()


def test_failed_reconnect_keeps_old_key_and_limits_new_key_to_tests(tmp_path):
    queue = events.EventQueue(tmp_path)
    queue.configure("", "url", "old")
    with pytest.raises(OSError), queue.install("", "url", "new"):
        assert queue.accept("", "url", "new", TEST_EVENT)
        assert not queue.accept("", "url", "new", {"eventType": "Download"})
        raise OSError
    assert queue.accept("", "url", "old", TEST_EVENT)
    assert not queue.accept("", "url", "new", TEST_EVENT)


def test_events_leave_queued_items_for_import_admission_checks(tmp_path, monkeypatch):
    from downstream.web import web

    sync = web.sonarr_sync
    coord = sync.JobCoordinator(data_dir=tmp_path)
    queue = events.EventQueue(tmp_path)
    queue.configure("", "url", "primary")
    assert queue.accept("", "url", "primary", {**TEST_EVENT, "eventType": "Download"})
    monkeypatch.setattr(web, "event_queue", lambda c: queue)
    monkeypatch.setattr(web, "sonarr_event_target", lambda name, c: ("url", {}))
    coord.waiting = {
        "1": {"id": "1", "episodeId": 1, "tvdbId": 1, "instance": "", "replace": False},
        "2": {"id": "2", "episodeId": 2, "tvdbId": 1, "instance": "", "replace": True},
    }
    monkeypatch.setattr(sync, "in_download_window", lambda: True)
    monkeypatch.setattr(sync, "read_file", lambda *a: {"series": {}})
    monkeypatch.setattr(sync, "automatic_episodes", lambda config: [{"id": 555}])
    cancelled = []
    monkeypatch.setattr(sync, "cancel_queued", lambda card, **kw: cancelled.append(card["id"]))
    synced = []
    monkeypatch.setattr(sync, "sync", lambda config, settings, eps, **kw: synced.append(eps) or 0)
    assert not web.process_sonarr_events(coord)
    assert not cancelled
    assert list(coord.waiting) == ["1", "2"]
    assert synced == [[{"id": 555}]]
    assert not queue.pending()


def test_event_queue_uses_monotonic_sequence_when_clock_steps_back(tmp_path, monkeypatch):
    clock = [10_000_000_000]
    monkeypatch.setattr(events.time, "time_ns", lambda: clock[0])
    monkeypatch.setattr(events.time, "time", lambda: 100.0)
    queue = events.EventQueue(tmp_path)
    queue.configure("", "url", "primary")
    assert queue.accept("", "url", "primary", {**TEST_EVENT, "eventType": "Download"})
    first = queue.pending()[""]
    clock[0] = 5_000_000_000
    assert queue.accept("", "url", "primary", {**TEST_EVENT, "eventType": "EpisodeFileDelete"})
    second = queue.pending()[""]
    assert second[1] > first[1]
    queue.complete("", first)
    assert queue.pending()[""] == second
    queue.complete("", second)
    assert not queue.pending()


def test_unexpected_error_keeps_pending_marker_and_recovers(tmp_path, monkeypatch):
    from downstream.web import web

    sync = web.sonarr_sync
    coord = sync.JobCoordinator(data_dir=tmp_path)
    queue = events.EventQueue(tmp_path)
    queue.configure("", "url", "primary")
    assert queue.accept("", "url", "primary", {**TEST_EVENT, "eventType": "Download"})
    monkeypatch.setattr(web, "event_queue", lambda c: queue)
    monkeypatch.setattr(web, "sonarr_event_target", lambda name, c: ("url", {}))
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


def test_extra_sonarr_failure_keeps_pending_while_reachable_download_miss_completes(tmp_path, monkeypatch):
    from downstream.web import web

    sync = web.sonarr_sync
    coord = sync.JobCoordinator(data_dir=tmp_path)
    queue = events.EventQueue(tmp_path)
    queue.configure("4K", "https://4k.invalid", "secondary")
    monkeypatch.setattr(web, "event_queue", lambda c: queue)
    monkeypatch.setattr(web, "sonarr_event_target", lambda name, c: ("https://4k.invalid", {}))
    inst = {"name": "4K", "url": "https://4k.invalid", "key": "secret", "ladder": "1080p"}
    monkeypatch.setattr(web, "sonarr_named", lambda name, coordinator=None: inst)
    monkeypatch.setattr(sync, "in_download_window", lambda: True)
    monkeypatch.setattr(sync, "read_file", lambda *a: {"series": {}})
    monkeypatch.setattr(sync, "unset_ladder", lambda _inst: False)

    assert queue.accept("4K", "https://4k.invalid", "secondary", {**TEST_EVENT, "eventType": "Download"})

    def fail_unreachable(i, config, settings, *, coordinator=None):
        coordinator.instance_failed[i["name"]] = "ConnectionError: down"
        return 1

    monkeypatch.setattr(sync, "sync_instance", fail_unreachable)
    assert web.process_sonarr_events(coord) is True
    assert "4K" in queue.pending()

    def reachable_with_missing_episode(i, config, settings, *, coordinator=None):
        coordinator.instance_failed.pop(i["name"], None)
        return 1

    monkeypatch.setattr(sync, "sync_instance", reachable_with_missing_episode)
    assert web.process_sonarr_events(coord) is False
    assert not queue.pending()


def test_ack_and_coalesced_authoritative_refresh_within_five_seconds(tmp_path, monkeypatch):
    from downstream.web import web

    sync = web.sonarr_sync
    coord = sync.COORDINATOR
    queue = events.EventQueue(tmp_path)
    queue.configure("", "url", "key")
    monkeypatch.setattr(web, "event_queue", lambda coord: queue)
    monkeypatch.setattr(web, "sonarr_event_target", lambda name, coord: ("url", {}))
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
