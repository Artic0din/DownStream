"""Connection test payload captured from an isolated Sonarr 5.0.0.3119 with an empty library."""

import asyncio
import json
import threading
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
    queue.configure("", "url", "primary")
    assert queue.accept("", "url", "primary", {**TEST_EVENT, "eventType": "Download"})
    first = queue.pending()[""]
    clock[0] = 50.0
    assert queue.accept("", "url", "primary", {**TEST_EVENT, "eventType": "EpisodeFileDelete"})
    second = queue.pending()[""]
    assert second[1] > first[1]
    queue.complete("", first)
    assert queue.pending()[""] == second
    queue.complete("", second)
    assert not queue.pending()


def test_corrupt_event_store_is_quarantined_and_recovers(tmp_path):
    queue = events.EventQueue(tmp_path)
    for bad in ("{not-json", "[]"):
        corrupt = queue.path.with_suffix(".json.corrupt")
        corrupt.unlink(missing_ok=True)
        queue.path.write_text(bad, encoding="utf-8")
        assert queue.pending() == {}
        assert corrupt.exists()
        queue.configure("", "url", "primary")
        assert queue.accept("", "url", "primary", {**TEST_EVENT, "eventType": "Download"})
        assert list(queue.pending()) == [""]
        queue.complete("", queue.pending()[""])
        assert not queue.pending()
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


def test_events_stay_pending_outside_download_window_until_window_opens(tmp_path, monkeypatch):
    from downstream.web import web

    sync = web.sonarr_sync
    coord = sync.JobCoordinator(data_dir=tmp_path)
    queue = events.EventQueue(tmp_path)
    queue.configure("", "url", "primary")
    assert queue.accept("", "url", "primary", {**TEST_EVENT, "eventType": "Download"})
    allowed = [False]
    synced = []
    monkeypatch.setattr(web, "event_queue", lambda c: queue)
    monkeypatch.setattr(web, "sonarr_event_target", lambda name, c: ("url", {}))
    monkeypatch.setattr(sync, "in_download_window", lambda: allowed[0])
    monkeypatch.setattr(sync, "read_file", lambda *a: {"series": {}})
    monkeypatch.setattr(sync, "automatic_episodes", lambda _config: [{"id": 888}])
    monkeypatch.setattr(sync, "sync", lambda config, settings, eps, **kw: synced.append(eps) or 0)

    assert web.process_sonarr_events(coord) is False
    assert synced == [] and "" in queue.pending()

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
    queue.configure("4K", "https://old.invalid", "primary")
    assert queue.accept("4K", "https://old.invalid", "primary", {**TEST_EVENT, "eventType": "Download"})
    before = queue.pending()["4K"]
    queue.configure("4K", "https://new.invalid", "secondary")
    after = queue.pending()["4K"]
    assert after[0] == events.digest("https://new.invalid")
    assert after[1] > before[1]
    assert not queue.accept("4K", "https://new.invalid", "primary", TEST_EVENT)
    assert queue.accept("4K", "https://new.invalid", "secondary", TEST_EVENT)


def test_install_checks_storage_before_calling_sonarr(tmp_path, monkeypatch):
    queue = events.EventQueue(tmp_path)
    monkeypatch.setattr(queue, "_save", lambda _state: (_ for _ in ()).throw(OSError("read-only")))
    called = False
    with pytest.raises(OSError), queue.install("", "https://sonarr.invalid", "tok"):
        called = True
    assert not called
    assert not events._TESTS


def test_reconciliation_failure_logs_redact_webhook_and_api_secrets(tmp_path, monkeypatch, capsys):
    from downstream.web import web

    sync = web.sonarr_sync
    coord = sync.JobCoordinator(data_dir=tmp_path)
    queue = events.EventQueue(tmp_path)
    queue.configure("", "url", "primary")
    assert queue.accept("", "url", "primary", {**TEST_EVENT, "eventType": "Download"})
    secret_msg = (
        "boom X-DownStream-Sonarr: super-webhook-token X-Api-Key: super-sonarr-key "
        "https://user:pass@sonarr.internal/api?apikey=abc"
    )
    monkeypatch.setattr(web, "event_queue", lambda c: queue)
    monkeypatch.setattr(web, "sonarr_event_target", lambda name, c: ("url", {}))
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


SCHEMA = [
    {"implementation": "Webhook", "fields": [{"name": "url"}, {"name": "method", "value": 1}, {"name": "headers"}]}
]


def hook(id, name, base="https://home.invalid"):
    query = f"?sonarr={name}" if name else ""
    return {
        "id": id,
        "name": "DownStream",
        "implementation": "Webhook",
        "fields": [{"name": "url", "value": f"{base}{events.PATH}{query}"}, {"name": "method", "value": 1}],
    }


def sent_url(call):
    return {f["name"]: f.get("value") for f in json.loads(call.request.body)["fields"]}["url"]


def sent_token(call):
    return {f["name"]: f.get("value") for f in json.loads(call.request.body)["fields"]}["headers"][0]["value"]


def test_rebind_carries_pending_work_swaps_names_and_drops_removed(tmp_path):
    queue = events.EventQueue(tmp_path)
    queue.configure("a", "u1", "ta")
    queue.configure("b", "u2", "tb")
    queue.configure("c", "u3", "tc")
    assert queue.accept("a", "u1", "ta", {**TEST_EVENT, "eventType": "Download"})
    pending = queue.pending()["a"]
    assert queue.rebind({"a": "b", "b": "a", "c": None, "never": "x"}) == {"a", "b", "c"}
    assert queue.pending() == {"b": pending}
    assert queue.accept("b", "u1", "ta", TEST_EVENT) and queue.accept("a", "u2", "tb", TEST_EVENT)
    assert not queue.accept("a", "u1", "ta", TEST_EVENT)
    assert not queue.accept("c", "u3", "tc", TEST_EVENT)
    written = queue.path.stat().st_mtime_ns
    assert queue.rebind({"never": None}) == set()
    assert queue.path.stat().st_mtime_ns == written


def test_sonarr_changes_find_each_sonarr_by_address_then_by_name():
    from downstream.web import web

    a, b, c, d = ({"name": n, "url": f"http://{n}:8989"} for n in "abcd")
    renamed, moved = {"name": "a2", "url": a["url"]}, {"name": "b", "url": "http://b2:8989"}
    assert web.sonarr_changes([a, b, c, d], [renamed, moved, d]) == [(a, renamed), (b, moved), (c, None)]
    # names swapped: each address is still its Sonarr
    swapped = [{"name": "b", "url": a["url"]}, {"name": "a", "url": b["url"]}]
    assert web.sonarr_changes([a, b], swapped) == [(a, swapped[0]), (b, swapped[1])]
    # b renamed onto the name of a, removed in the same save: a is gone, never moved onto b's Sonarr
    onto = {"name": "a", "url": b["url"]}
    assert web.sonarr_changes([a, b], [onto]) == [(a, None), (b, onto)]
    assert web.sonarr_changes([a, "junk", {"url": "x"}], [a]) == []


def connected(tmp_path, monkeypatch, name, url, token="old"):
    from downstream.web import web

    queue = events.EventQueue(tmp_path)
    queue.configure(name, url, token)
    assert queue.accept(name, url, token, {**TEST_EVENT, "eventType": "Download"})
    monkeypatch.setattr(web, "event_queue", lambda coord: queue)
    return web, queue


def test_rehook_after_url_change_reaches_the_moved_sonarr_when_its_old_address_is_gone(tmp_path, monkeypatch, capsys):
    import responses

    old = {"name": "4K", "url": "https://old.invalid", "api_key": "k-old"}
    new = {"name": "4K", "url": "https://new.invalid", "api_key": "k-new"}
    web, queue = connected(tmp_path, monkeypatch, "4K", old["url"])
    pending = queue.pending()["4K"]
    monkeypatch.setattr(web, "sonarr_event_target", lambda name, coord: (new["url"], {"X-Api-Key": "k-new"}))
    connection = new["url"] + "/api/v5/connection"
    with responses.RequestsMock() as server:  # nothing answers at the old address
        server.get(connection + "/schema", json=SCHEMA)
        server.get(connection, json=[hook(9, "4K", "http://downstream:8080")])
        server.put(connection + "/9", json={"id": 9})
        web.rehook_sonarrs([(old, new)], web.COORDINATOR)
        assert sent_url(server.calls[-1]) == "http://downstream:8080/api/sonarr/webhook?sonarr=4K"
        token = sent_token(server.calls[-1])
    assert queue.accept("4K", new["url"], token, TEST_EVENT)
    assert queue.pending()["4K"][1] > pending[1]  # the work it had waiting is kept
    assert "Could not" not in capsys.readouterr().out


def test_rehook_never_removes_a_hook_that_calls_another_sonarr(tmp_path, monkeypatch, capsys):
    import responses

    old = {"name": "4K", "url": "https://4k.invalid", "api_key": "k4"}
    web, _ = connected(tmp_path, monkeypatch, "4K", old["url"])
    with responses.RequestsMock() as server:
        server.get(old["url"] + "/api/v5/connection", json=[hook(3, "other")])
        web.rehook_sonarrs([(old, None)], web.COORDINATOR)
        assert [c.request.method for c in server.calls] == ["GET"]
        assert server.calls[0].request.headers["X-Api-Key"] == "k4"
    assert "Could not" not in capsys.readouterr().out


def test_rehook_failure_is_logged_without_credentials_and_still_reconnects(tmp_path, monkeypatch, capsys):
    import responses

    gone = {"name": "4K", "url": "https://4k.invalid", "api_key": "super-sonarr-key"}
    moved = {"name": "HD", "url": "https://hd.invalid", "api_key": "k-hd"}
    there = {"name": "HD", "url": "https://hd2.invalid", "api_key": "k-hd2"}
    web, _ = connected(tmp_path, monkeypatch, "4K", gone["url"])
    monkeypatch.setattr(web, "sonarr_event_target", lambda name, coord: (there["url"], {"X-Api-Key": "k-hd2"}))
    with responses.RequestsMock() as server:
        server.get(gone["url"] + "/api/v5/connection", json=[hook(3, "4K")])
        server.delete(gone["url"] + "/api/v5/connection/3", status=500)
        server.get(moved["url"] + "/api/v5/connection", json=[hook(4, "HD")])
        server.delete(moved["url"] + "/api/v5/connection/4", status=500)
        server.get(there["url"] + "/api/v5/connection/schema", json=SCHEMA)
        server.get(there["url"] + "/api/v5/connection", json=[])
        server.post(there["url"] + "/api/v5/connection", json={"id": 1})
        web.rehook_sonarrs([(gone, None), (moved, there)], web.COORDINATOR)
        assert sent_url(server.calls[-1]) == "https://home.invalid/api/sonarr/webhook?sonarr=HD"
    out = capsys.readouterr().out
    assert "Could not remove DownStream's webhook from Sonarr 4K" in out
    assert "Could not remove DownStream's webhook from Sonarr HD" in out
    assert "super-sonarr-key" not in out and "Could not move" not in out


@pytest.mark.parametrize("change", ["rename", "move", "remove"])
def test_a_save_keeps_a_connected_sonarrs_webhook_bound(tmp_path, monkeypatch, capsys, change):
    import importlib
    from types import SimpleNamespace

    import responses

    monkeypatch.setenv("DOWNSTREAM_DATA", str(tmp_path))
    import downstream.web.sync
    import downstream.web.web

    importlib.reload(downstream.web.sync)
    web = importlib.reload(downstream.web.web)
    monkeypatch.setattr(web, "known_services", lambda: None)
    four_k = {"name": "sonarr-4k", "url": "http://sonarr4k:8989", "api_key": "k4", "quality_ladder": "1080p"}
    hd = {"name": "sonarr-hd", "url": "http://sonarrhd:8989", "api_key": "khd", "quality_ladder": "1080p"}
    web.write_config(
        {
            **web.read_config(),
            "settings": {"sonarr_url": "http://sonarr:8989", "sonarr_api_key": "k", "sonarrs": [four_k, hd]},
        }
    )
    queue = web.event_queue(web.COORDINATOR)
    assert queue.path.parent == tmp_path
    queue.configure("sonarr-4k", four_k["url"], "old")
    assert queue.accept("sonarr-4k", four_k["url"], "old", {**TEST_EVENT, "eventType": "Download"})
    settings = web.public_config(web.read_config())["settings"]
    old_api = four_k["url"] + "/api/v5/connection"
    with responses.RequestsMock() as server:  # an unchanged or unconnected Sonarr is never called
        if change == "rename":
            settings["sonarrs"][0]["name"] = "sonarr-uhd"
            server.get(old_api + "/schema", json=SCHEMA)
            server.get(old_api, json=[hook(7, "sonarr-4k")])
            server.put(old_api + "/7", json={"id": 7})
            name, url = "sonarr-uhd", four_k["url"]
        elif change == "move":
            url, name = "http://sonarr4k-new:8989", "sonarr-4k"
            settings["sonarrs"][0].update(url=url, api_key="k4-new")
            server.get(old_api, json=[hook(7, "sonarr-4k")])
            server.delete(old_api + "/7")
            server.get(url + "/api/v5/connection/schema", json=SCHEMA)
            server.get(url + "/api/v5/connection", json=[])
            server.post(url + "/api/v5/connection", json={"id": 1})
        else:
            settings["sonarrs"] = settings["sonarrs"][1:]
            server.get(old_api, json=[hook(7, "sonarr-4k")])
            server.delete(old_api + "/7")
        versions = web.public_config(web.read_config())["versions"]
        body = {"settings": settings, "changed": ["settings"], "base": {"settings": versions.get("settings")}}

        async def page():
            return body

        asyncio.run(web.save_config(SimpleNamespace(json=page)))
        last = server.calls[-1]
    assert "Could not" not in capsys.readouterr().out
    if change == "remove":
        assert last.request.method == "DELETE"
        assert queue.pending() == {} and not queue.accept("sonarr-4k", four_k["url"], "old", TEST_EVENT)
        return
    assert sent_url(last) == f"https://home.invalid/api/sonarr/webhook?sonarr={name}"
    assert list(queue.pending()) == [name]  # the change it was told of still syncs
    assert queue.accept(name, url, sent_token(last), TEST_EVENT)
    assert not queue.accept(name, url, "old", TEST_EVENT)
