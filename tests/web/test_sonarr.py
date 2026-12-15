"""Sonarr v5 client module (#297): HTTP transport, redirect/key safety, error classification, unified cache, FakeSonarr."""

import asyncio
import concurrent.futures
import hashlib
import importlib
import json
import threading
from datetime import datetime, timezone

import pytest
import requests
import responses
from aiohttp.test_utils import TestClient, TestServer

from downstream.downloader.core.engine import FakeEngine
from downstream.web import sonarr
from downstream.web.coordinator import JobCoordinator
from downstream.web.sonarr import FakeSonarr, HttpSonarrClient, SonarrSeriesCache, SonarrTarget

URL = "http://sonarr:8989"
KEY = "sonarr-key-for-the-unit-tests-0001"
LOGIN_URL = "http://admin:" + "hunter2@sonarr:8989"  # synthetic URL built so secret scanners skip it


def _target(name: str = "", url: str = URL, api_key: str = KEY) -> SonarrTarget:
    return SonarrTarget(name=name, url=url, api_key=api_key)


def _http_error(status: int, headers: dict | None = None) -> requests.HTTPError:
    resp = requests.Response()
    resp.status_code = status
    resp.url = f"{URL}/api/v5/system/status"
    resp.headers.update(headers or {})
    return requests.HTTPError(f"{status} Error for url: {resp.url}", response=resp)


def _reload_web(tmp_path, monkeypatch):
    monkeypatch.setenv("DOWNSTREAM_DATA", str(tmp_path))
    import downstream.web.sync
    import downstream.web.web

    importlib.reload(downstream.web.sync)
    return importlib.reload(downstream.web.web)


# ---- HTTP transport & sonarr_status ----


@responses.activate
def test_status_reads_api_v5_with_key_and_rejects_bad_replies():
    responses.get(f"{URL}/api/v5/system/status", json={"version": "5.1.0.100"})
    assert sonarr.sonarr_status(f"{URL}/", KEY) == "5.1.0.100"
    assert responses.calls[0].request.headers["X-Api-Key"] == KEY

    responses.get("http://old:8989/api/v5/system/status", status=404)
    with pytest.raises(sonarr.SonarrProtocolError, match="no /api/v5 at this address"):
        sonarr.sonarr_status("http://old:8989", KEY)

    responses.get("http://odd:8989/api/v5/system/status", json=["not", "status"])
    with pytest.raises(sonarr.SonarrProtocolError, match="unexpected JSON"):
        sonarr.sonarr_status("http://odd:8989", KEY)


@responses.activate
def test_status_defaults_missing_version_to_question_mark():
    responses.get(f"{URL}/api/v5/system/status", json={})
    assert sonarr.sonarr_status(URL, KEY) == "?"


@pytest.mark.parametrize("code", [301, 302, 307])
@responses.activate
def test_redirect_is_refused_so_api_key_never_follows_it(code):
    responses.get(
        f"{URL}/api/v5/system/status",
        status=code,
        headers={"Location": "http://evil:8989/api/v5/system/status"},
    )
    responses.get("http://evil:8989/api/v5/system/status", json={"version": "5.1.0"})
    with pytest.raises(sonarr.SonarrProtocolError, match=rf"redirects \(HTTP {code}\)") as exc_info:
        sonarr.sonarr_status(URL, KEY)
    assert [c.request.url for c in responses.calls] == [f"{URL}/api/v5/system/status"]
    assert sonarr.sonarr_answered(exc_info.value) is True
    assert "Sonarr answered with an error" in sonarr.sonarr_failure(exc_info.value)


@responses.activate
def test_http_client_refuses_redirects_on_regular_operations():
    client = HttpSonarrClient()
    responses.get(
        f"{URL}/api/v5/series",
        status=302,
        headers={"Location": "http://evil:8989/api/v5/series"},
    )
    responses.get("http://evil:8989/api/v5/series", json=[])
    with pytest.raises(sonarr.SonarrProtocolError, match=r"redirects \(HTTP 302\)"):
        client.series_list(_target())
    assert [c.request.url for c in responses.calls] == [f"{URL}/api/v5/series"]


@pytest.mark.parametrize("bad_key", ["sonarr-secret-0001\nX-Injected: 1", "sonarr-secret-0001\u2019"])
def test_invalid_api_key_raises_key_error_without_leaking_secret(bad_key):
    with pytest.raises(sonarr.SonarrKeyError) as exc_info:
        sonarr.sonarr_status(URL, bad_key)
    msg = sonarr.sonarr_failure(exc_info.value)
    assert "sonarr-secret" not in msg
    assert "Copy it again" in msg
    assert sonarr.sonarr_answered(exc_info.value) is False


# ---- HttpSonarrClient operations ----


@responses.activate
def test_http_client_series_episodes_calendar_and_metadata_operations():
    traced: list[tuple[str, int]] = []
    client = HttpSonarrClient(on_response=lambda _method, path, _params, resp: traced.append((path, resp.status_code)))
    target = _target()

    responses.get(f"{URL}/api/v5/series", json=[{"id": 10, "tvdbId": 1001, "title": "Alpha"}])
    responses.get(f"{URL}/api/v5/series/10", json={"id": 10, "tvdbId": 1001, "title": "Alpha Fresh"})
    responses.get(f"{URL}/api/v5/series/lookup", json=[{"tvdbId": 1001, "title": "Alpha"}])
    responses.put(f"{URL}/api/v5/series/10", json={"id": 10, "tvdbId": 1001, "title": "Alpha Updated"})
    responses.get(f"{URL}/api/v5/episode/55", json={"id": 55, "seriesId": 10, "hasFile": True, "episodeFileId": 7})
    responses.get(f"{URL}/api/v5/episodefile", json=[{"id": 7, "seriesId": 10, "path": "/tv/Alpha/S01E01.mkv"}])
    responses.get(f"{URL}/api/v5/episodefile/7", json={"id": 7, "path": "/tv/Alpha/S01E01.mkv"})
    responses.get(f"{URL}/api/v5/calendar", json=[{"id": 55, "seriesId": 10}])
    responses.get(f"{URL}/api/v5/rootfolder", json=[{"path": "/tv", "freeSpace": 50_000_000_000}])
    responses.get(f"{URL}/api/v5/qualityprofile/4", json={"id": 4, "name": "HD-1080p"})
    responses.get(f"{URL}/api/v5/language", json=[{"id": 1, "name": "English"}])
    responses.get(f"{URL}/api/v5/filesystem", json={"directories": [{"path": "/tv"}], "parent": "/"})

    assert client.series_list(target)[0]["id"] == 10
    assert client.series(target, 10)["title"] == "Alpha Fresh"
    assert client.series_lookup(target, tvdb_id=1001)[0]["tvdbId"] == 1001
    assert responses.calls[-1].request.params == {"tvdbId": "1001"}

    updated = client.update_series(target, 10, {"id": 10, "title": "Alpha Updated"})
    assert updated["title"] == "Alpha Updated"
    assert json.loads(responses.calls[-1].request.body) == {"id": 10, "title": "Alpha Updated"}

    assert client.episode(target, 55)["episodeFileId"] == 7
    assert client.episode_files(target, 10)[0]["id"] == 7
    assert responses.calls[-1].request.params == {"seriesId": "10"}
    assert client.episode_file(target, 7)["path"] == "/tv/Alpha/S01E01.mkv"

    start = datetime(2026, 6, 1, 0, 0, tzinfo=timezone.utc)
    end = datetime(2026, 6, 8, 0, 0, tzinfo=timezone.utc)
    assert client.calendar(target, start, end, include_unmonitored=False, include_subresources="series")[0]["id"] == 55
    cal_params = responses.calls[-1].request.params
    assert cal_params["start"] == start.isoformat()
    assert cal_params["end"] == end.isoformat()
    assert cal_params["includeUnmonitored"] == "false"
    assert cal_params["includeSubresources"] == "series"

    assert client.root_folders(target)[0]["path"] == "/tv"
    assert client.quality_profile(target, 4)["name"] == "HD-1080p"
    assert client.languages(target)[0]["name"] == "English"
    assert client.filesystem(target, "/tv")["parent"] == "/"
    assert all(c.request.headers["X-Api-Key"] == KEY for c in responses.calls)
    assert ("series", 200) in traced and ("calendar", 200) in traced


@responses.activate
def test_http_client_episodes_chunks_over_200_ids_and_supports_subresources():
    client = HttpSonarrClient()
    target = _target()
    seen_chunks: list[list[str]] = []

    def episode_callback(req):
        ids = req.params.get("episodeIds", [])
        chunk = ids if isinstance(ids, list) else [ids]
        seen_chunks.append(chunk)
        return 200, {}, json.dumps([{"id": int(i)} for i in chunk])

    responses.add_callback(responses.GET, f"{URL}/api/v5/episode", callback=episode_callback)

    all_ids = list(range(1, 206))
    got = client.episodes(target, episode_ids=all_ids, include_subresources=["series", "episodeFile"])
    assert [e["id"] for e in got] == all_ids
    assert [len(c) for c in seen_chunks] == [200, 5]
    assert responses.calls[0].request.params["includeSubresources"] == ["series", "episodeFile"]


@responses.activate
def test_http_client_manual_import_and_webhook_connections():
    client = HttpSonarrClient()
    target = _target()

    responses.get(f"{URL}/api/v5/manualimport", json=[{"path": "/dl/S01E01.mkv"}])
    responses.post(f"{URL}/api/v5/command", json={"id": 99, "status": "queued"})
    responses.get(f"{URL}/api/v5/command/99", json={"id": 99, "status": "completed"})
    responses.get(f"{URL}/api/v5/connection", json=[{"id": 7, "name": "DownStream"}])
    responses.get(f"{URL}/api/v5/connection/schema", json=[{"implementation": "Webhook", "fields": []}])
    responses.post(f"{URL}/api/v5/connection", json={"id": 8, "name": "DownStream"})
    responses.put(f"{URL}/api/v5/connection/8", json={"id": 8, "name": "DownStream"})
    responses.delete(f"{URL}/api/v5/connection/8", status=200, body="")

    assert client.manual_import_candidates(target, "/dl")[0]["path"] == "/dl/S01E01.mkv"
    cmd = client.manual_import(target, [{"path": "/dl/S01E01.mkv", "seriesId": 1, "episodeIds": [5]}])
    assert cmd["id"] == 99
    assert json.loads(responses.calls[-1].request.body)["name"] == "ManualImport"
    assert client.command(target, 99)["status"] == "completed"

    assert client.connections(target)[0]["id"] == 7
    assert client.connection_schema(target)[0]["implementation"] == "Webhook"
    assert client.create_connection(target, {"name": "DownStream"})["id"] == 8
    assert client.update_connection(target, 8, {"name": "DownStream"})["id"] == 8
    client.delete_connection(target, 8)
    assert responses.calls[-1].request.method == "DELETE"


# ---- Error classification ----


@pytest.mark.parametrize(
    "error, name, said, answered",
    [
        (_http_error(401), "", "Sonarr refused the API key", True),
        (_http_error(401), "4K", "Sonarr 4K refused the API key", True),
        (_http_error(401, {"WWW-Authenticate": "Basic"}), "", "Sonarr answered with an error", True),
        (_http_error(403), "", "Sonarr answered with an error", True),
        (_http_error(500), "4K", "Sonarr 4K answered with an error", True),
        (sonarr.SonarrProtocolError("Sonarr has no /api/v5"), "", "Sonarr answered with an error", True),
        (requests.ConnectionError("Connection refused"), "", "Can't reach Sonarr", False),
        (requests.ConnectTimeout("Connect timed out"), "4K", "Sonarr 4K is unreachable", False),
        (requests.exceptions.InvalidURL("Invalid URL 'sonarr'"), "", "Can't reach Sonarr", False),
        (requests.JSONDecodeError("Expecting value", "<html>", 0), "", "Sonarr answered with an error", True),
        (requests.exceptions.ContentDecodingError("bad gzip"), "", "Sonarr answered with an error", True),
        (requests.exceptions.ChunkedEncodingError("truncated"), "", "Sonarr answered with an error", True),
        (UnicodeEncodeError("latin-1", "\u200b", 0, 1, "ordinal not in range"), "", "Can't reach Sonarr", False),
        (
            sonarr.SonarrKeyError("The Sonarr API key holds characters no HTTP header can carry. Copy it again."),
            "",
            "The Sonarr API key holds characters",
            False,
        ),
    ],
)
def test_sonarr_failure_and_answered_classification(error, name, said, answered):
    assert sonarr.sonarr_answered(error) is answered
    assert said in sonarr.sonarr_failure(error, name)


def test_sonarr_failure_redacts_password_in_url():
    err = requests.ConnectionError(f"Max retries exceeded with url: {LOGIN_URL}/api/v5/series")
    assert "hunter2" not in sonarr.sonarr_failure(err)


# ---- Unified generation-stamped SonarrSeriesCache ----


def test_series_cache_shares_ui_and_library_entries_and_throttles_misses():
    clock = [1000.0]
    cache = SonarrSeriesCache(clock=lambda: clock[0])
    target = _target()
    fetches = 0
    payload = [[{"id": 1, "tvdbId": 100, "title": "Show A", "seasonType": "dvd"}]]

    def fetch(_target):
        nonlocal fetches
        fetches += 1
        return list(payload[0])

    # UI list fetch warms both series_list and series_by_tvdb.
    assert cache.series_list(target, fetch, max_age=60)[0]["title"] == "Show A"
    assert cache.series_by_tvdb(target, fetch, wanted={100}, max_age=3600)[100]["id"] == 1
    assert fetches == 1

    # Missing TVDB ID does not refetch within 60s miss-retry window.
    assert 200 not in cache.series_by_tvdb(target, fetch, wanted={200}, max_age=3600)
    assert fetches == 1

    # Past 60s miss-retry window: refetches.
    clock[0] += 61.0
    payload[0].append({"id": 2, "tvdbId": 200, "title": "Show B"})
    assert cache.series_by_tvdb(target, fetch, wanted={200}, max_age=3600)[200]["id"] == 2
    assert fetches == 2

    # In-place update reflects immediately in library and expires UI snapshot.
    cache.update_series(target, {"id": 1, "tvdbId": 100, "title": "Show A French"}, expire_ui=True)
    assert cache.series_by_tvdb(target, fetch, wanted={100}, max_age=3600)[100]["title"] == "Show A French"
    assert fetches == 2
    cache.series_list(target, fetch, max_age=60)
    assert fetches == 3


def test_series_cache_known_order_is_non_blocking_and_respects_connection_key():
    cache = SonarrSeriesCache()
    main = _target(name="", url="http://main:8989", api_key="k1")
    four_k = _target(name="4K", url="http://4k:8989", api_key="k2")

    # Empty cache never calls HTTP and defaults to "official".
    assert cache.known_order(100, [main, four_k]) == "official"

    cache.series_list(four_k, lambda _t: [{"id": 5, "tvdbId": 100, "seasonType": "dvd"}])
    assert cache.known_order(100, [main, four_k]) == "dvd"

    # Edited target URL/key no longer matches cached connection_key -> falls back to "official".
    edited_4k = _target(name="4K", url="http://new-4k:8989", api_key="k2")
    assert cache.known_order(100, [main, edited_4k]) == "official"


def test_series_cache_generation_blocks_inflight_stale_write_and_retries_resolver():
    cache = SonarrSeriesCache()
    old_target = _target(url="http://old:8989", api_key="old-key")
    new_target = _target(url="http://new:8989", api_key="new-key")
    active = [old_target]
    started, release = threading.Event(), threading.Event()

    def fetch(target: SonarrTarget):
        if target.url == old_target.url:
            started.set()
            assert release.wait(5)
            return [{"id": 1, "tvdbId": 100, "title": "Old"}]
        return [{"id": 2, "tvdbId": 100, "title": "New"}]

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(
            cache.series_by_tvdb,
            old_target,
            fetch,
            wanted={100},
            target_resolver=lambda: active[0],
        )
        assert started.wait(5)
        cache.reconfigure(lambda: active.__setitem__(0, new_target), invalidated_names=[""])
        release.set()
        result = future.result(timeout=5)

    assert result[100]["id"] == 2
    assert cache.series_by_tvdb(new_target, fetch, wanted={100})[100]["id"] == 2


# ---- FakeSonarr + isolated JobCoordinator integration ----


def test_fake_sonarr_multi_instance_imports_and_error_injection():
    fake = FakeSonarr(
        version={"": "5.0.0", "4K": "5.2.0"},
        series={
            "": [{"id": 1, "tvdbId": 100, "title": "Main Show"}],
            "4K": [{"id": 2, "tvdbId": 100, "title": "4K Show"}],
        },
        episodes={
            "": [{"id": 11, "seriesId": 1, "seasonNumber": 1, "episodeNumber": 1, "hasFile": False}],
            "4K": [{"id": 22, "seriesId": 2, "seasonNumber": 1, "episodeNumber": 1, "hasFile": False}],
        },
    )
    main = _target(name="")
    four_k = _target(name="4K", url="http://4k:8989", api_key="k4")

    assert fake.status(main) == "5.0.0"
    assert fake.status(four_k) == "5.2.0"
    assert fake.series_by_tvdb(main, {100})[100]["title"] == "Main Show"
    assert fake.series_by_tvdb(four_k, {100})[100]["title"] == "4K Show"

    cmd = fake.manual_import(main, [{"path": "/dl/a.mkv", "seriesId": 1, "episodeIds": [11]}])
    assert fake.command(main, cmd["id"])["status"] == "completed"
    assert fake.episode(main, 11)["hasFile"] is True
    assert len(fake.imports) == 1

    fake.set_error("status", requests.ConnectionError("down"), instance="4K")
    with pytest.raises(requests.ConnectionError):
        fake.status(four_k)
    assert fake.status(main) == "5.0.0"


def test_isolated_coordinator_runs_with_fake_sonarr_and_no_monkeypatching(tmp_path, monkeypatch):
    web = _reload_web(tmp_path / "default", monkeypatch)
    sync = web.sonarr_sync

    fake_sonarr = FakeSonarr(
        version="5.3.0",
        series=[{"id": 10, "tvdbId": 4001, "title": "Isolated Show"}],
        episodes=[
            {
                "id": 701,
                "seriesId": 10,
                "seasonNumber": 1,
                "episodeNumber": 1,
                "hasFile": False,
                "title": "Pilot",
            },
            {
                "id": 702,
                "seriesId": 10,
                "seasonNumber": 1,
                "episodeNumber": 2,
                "hasFile": True,
                "episodeFile": {"mediaInfo": {"audioStreams": [{"language": "fr"}]}},
                "title": "Second",
            },
        ],
        root_folders=[{"path": "/tv", "freeSpace": 80_000_000_000}],
    )
    api_key = "iso-sonarr-key"
    coord = JobCoordinator(
        data_dir=tmp_path / "isolated",
        engine=FakeEngine(services=[{"tag": "ATVP"}]),
        sonarr=fake_sonarr,
    )
    coord.config_store.write(
        {
            "auth": {
                "password": web.hash_password("pw"),
                "secret": "iso-secret",
                "api_key": hashlib.sha256(api_key.encode()).hexdigest(),
            },
            "settings": {
                "downloads": str(tmp_path / "isolated" / "downloads"),
                "sonarr_url": "http://sonarr.isolated.invalid",
                "sonarr_api_key": "k-isolated",
            },
            "series": {4001: {"service": "ATVP", "title": "iso-show"}},
        }
    )

    with sync.on_coordinator(coord):
        assert sync.sonarr_series({4001})[4001]["title"] == "Isolated Show"
        eps = sync.chosen_episodes([701, 702])
        assert [e["id"] for e in eps] == [701, 702]
        assert sync.root_folders()[0]["path"] == "/tv"

    # Also verify /api/v1/status and /api/v1/downloads run purely through coord.sonarr.
    app = web.build_app(coordinator=coord, register_loops=False)
    monkeypatch.setattr(sync, "main", lambda *_a, **_kw: 0)
    monkeypatch.setattr(sync, "no_cdm", lambda *_a, **_kw: "")

    async def exercise():
        async with TestClient(TestServer(app)) as client:
            status_resp = await client.get("/api/v1/status", headers={"X-Api-Key": api_key})
            assert status_resp.status == 200
            status_body = await status_resp.json()
            assert "version" in status_body

            dl_resp = await client.post(
                "/api/v1/downloads",
                json={"episodeIds": [701, 702], "audio": "fr"},
                headers={"X-Api-Key": api_key},
            )
            assert dl_resp.status == 200, await dl_resp.text()
            dl_body = await dl_resp.json()
            assert dl_body["outcome"] == "added"
            assert len(dl_body["job_ids"]) == 2

    asyncio.run(exercise())
    assert any(op == "episodes" for op, _, _ in fake_sonarr.calls)


# ---- Multi-Sonarr targeting & error-boundary regression tests ----


def test_secondary_sonarr_due_in_and_release_slot_target_named_instance_and_folder(tmp_path, monkeypatch):
    web = _reload_web(tmp_path, monkeypatch)
    sync = web.sonarr_sync
    four_k = {"name": "4K", "url": "http://sonarr-4k.invalid", "api_key": "k4", "quality_ladder": "4K"}
    web.write_config(
        {
            "settings": {
                "downloads": str(tmp_path / "downloads"),
                "timezone": "UTC",
                "sonarr_url": "http://sonarr-main.invalid",
                "sonarr_api_key": "k1",
                "sonarrs": [four_k],
            },
            "series": {
                100: {
                    "service": "ATVP",
                    "title": "show-100",
                    "release_time": "10:00",
                    "release_gap": 30,
                }
            },
        }
    )
    now = datetime(2026, 6, 2, 10, 5, tzinfo=timezone.utc)
    ep_4k = {
        "id": 9,
        "seriesId": 7,
        "seasonNumber": 1,
        "episodeNumber": 1,
        "hasFile": False,
        "airDateUtc": "2026-06-02T10:00:00Z",
        "series": {"id": 7, "tvdbId": 100, "title": "Show"},
    }
    fake_sonarr = FakeSonarr(
        calendar={"4K": [ep_4k]},
        episodes={"4K": [ep_4k]},
    )
    sync.set_sonarr(fake_sonarr)

    # Main Sonarr's folder does not hide 4K's due episode.
    main_folder = sync.episode_folder(ep_4k)
    main_folder.mkdir(parents=True, exist_ok=True)
    assert web.due_in(now, four_k) == [9]
    assert [(op, inst) for op, inst, _ in fake_sonarr.calls] == [("calendar", "4K"), ("episodes", "4K")]

    # 4K's own waiting folder suppresses re-triggering.
    four_k_folder = sync.episode_folder(ep_4k, inst=four_k)
    four_k_folder.mkdir(parents=True, exist_ok=True)
    assert web.due_in(now, four_k) == []


def test_series_tracks_passes_secondary_sonarr_instance_to_programme_for(tmp_path, monkeypatch):
    web = _reload_web(tmp_path, monkeypatch)
    sync = web.sonarr_sync
    four_k = {"name": "4K", "url": "http://sonarr-4k.invalid", "api_key": "k4", "quality_ladder": "4K"}
    password = "tracks-prog-password"
    web.write_config(
        {
            "auth": {"password": web.hash_password(password), "secret": "prog-secret"},
            "settings": {
                "downloads": str(tmp_path / "downloads"),
                "timezone": "UTC",
                "sonarr_url": "http://sonarr-main.invalid",
                "sonarr_api_key": "k1",
                "sonarrs": [four_k],
            },
            "quality_ladders": [{"name": "4K", "steps": [{"codec": "HEVC", "range": "SDR", "min": 2160, "max": 2160}]}],
            "series": {100: {"service": "ATVP", "programmes": True}},
        }
    )
    fake_engine = FakeEngine(services=[{"tag": "ATVP", "options": []}])
    sync.set_engine(fake_engine)
    fake_sonarr = FakeSonarr(
        series={"4K": [{"id": 7, "tvdbId": 100, "title": "Docs"}]},
        episodes={
            "4K": [
                {
                    "id": 9,
                    "seriesId": 7,
                    "seasonNumber": 1,
                    "episodeNumber": 1,
                    "title": "Pilot",
                    "airDateUtc": "2026-06-01T00:00:00Z",
                }
            ]
        },
    )
    sync.set_sonarr(fake_sonarr)

    app = web.build_app(engine=fake_engine, register_loops=False)
    hdr = {"X-DownStream": "1"}

    async def exercise():
        async with TestClient(TestServer(app)) as client:
            assert (await client.post("/api/login", json={"password": password}, headers=hdr)).status == 200
            resp = await client.post("/api/series/100/tracks", json={"seasons": [1], "sonarr": "4K"}, headers=hdr)
            assert resp.status == 200

    asyncio.run(exercise())
    saved = json.loads(sync.PROGRAMMES_FILE.read_text())
    assert "miss:4K:ATVP:9" in saved
    assert "miss::ATVP:9" not in saved


def test_clear_sonarr_series_cache_preserves_known_order_and_language_update_guards_connection_change(
    tmp_path, monkeypatch
):
    from aiohttp import web as aioweb

    web = _reload_web(tmp_path, monkeypatch)
    sync = web.sonarr_sync
    web.write_config(
        {"settings": {"sonarr_url": "http://old.invalid", "sonarr_api_key": "old-key"}},
    )
    fake_sonarr = FakeSonarr(
        series=[{"id": 11, "tvdbId": 100, "title": "Show", "seasonType": "dvd"}],
        languages=[{"id": 2, "name": "French"}],
    )
    sync.set_sonarr(fake_sonarr)

    assert web.sonarr_series()[0]["title"] == "Show"
    assert web.known_order(100, web.read_config()["settings"]) == "dvd"
    web.clear_sonarr_series_cache()
    assert web.known_order(100, web.read_config()["settings"]) == "dvd"

    # If the Sonarr connection changes while reading the library, set_series_language refuses to PUT to the old server.
    puts: list[tuple[str, int]] = []

    def change_connection_mid_read(_target):
        sync.SETTINGS["sonarr_url"] = "http://new.invalid"
        sync.SONARR = "http://new.invalid"
        return [{"id": 11, "tvdbId": 100, "title": "Show"}]

    fake_sonarr.invalidate_series_cache()
    fake_sonarr.on_call("series_list", change_connection_mid_read)
    fake_sonarr.on_call("update_series", lambda t, sid, payload: puts.append((t.url, sid)) or dict(payload))
    with pytest.raises(aioweb.HTTPConflict):
        web.set_series_language(100, "French")
    assert puts == []


def test_sonarr_protocol_error_is_handled_by_schedule_and_scan_upgrades(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from aiohttp import web as aioweb

    web = _reload_web(tmp_path, monkeypatch)
    sync = web.sonarr_sync
    web.write_config({"settings": {"sonarr_url": "http://sonarr.invalid", "sonarr_api_key": "k"}})
    fake_sonarr = FakeSonarr()
    redirect_err = sonarr.SonarrProtocolError("Sonarr redirects (HTTP 302)")
    fake_sonarr.set_error("calendar", redirect_err)
    fake_sonarr.set_error("series_list", redirect_err)
    sync.set_sonarr(fake_sonarr)

    with pytest.raises(aioweb.HTTPBadGateway):
        asyncio.run(web.schedule(SimpleNamespace(query={})))

    assert web.scan_upgrades_in(None, "") is False
