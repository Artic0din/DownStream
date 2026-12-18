"""Exercise the benchmark through authenticated HTTP without installing a browser in the unit job."""

import os
import re
import sqlite3
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

import pytest
import requests
from playwright.sync_api import sync_playwright

from tests.web.beta import beta_harness
from tools.ci.benchmark_fixture import start_offline_server, verify_fixture


@pytest.fixture
def data_dir(tmp_path):
    # Do not retain a gigabyte of generated images in pytest's last three temporary trees.
    with TemporaryDirectory(dir=tmp_path) as directory:
        yield Path(directory)


@pytest.mark.parametrize("scale", [1, 3])
def test_offline_library(data_dir, scale, monkeypatch):
    monkeypatch.setenv("SONARR_URL", "https://unused.invalid")
    data_before = os.environ["DOWNSTREAM_DATA"]
    request_before = requests.Session.request
    server, cleanup = start_offline_server(data_dir, scale)
    try:
        assert requests.Session.request is request_before
        assert os.environ["DOWNSTREAM_DATA"] == data_before
        assert os.environ["SONARR_URL"] == "https://unused.invalid"
        assert not list(data_dir.rglob("*.wvd")) and not list(data_dir.rglob("*.prd"))
        with sync_playwright() as playwright:
            page = SimpleNamespace(request=playwright.request.new_context())
            assert page.request.get(server.url + "/api/state").status == 401
            server.log_in(page)
            result = verify_fixture(server, page, scale)
            assert re.fullmatch("[0-9a-f]{64}", result.pop("fingerprint"))
            assert result == {
                "scale": scale,
                "series": 359 * scale,
                "movies": 1101 * scale,
                "episodes": 7180 * scale,
                "runs": 1000 * scale,
                "inbox": 200 * scale,
                "devices": 65 * scale,
                "artwork": 2920 * scale,
            }
            state = page.request.get(server.url + "/api/state").json()
            shows = state["series"]
            ladders = state["config"]["quality_ladders"]
            assert "profile" not in ladders[0] and "profile" in ladders[1]
            upgrades = page.request.get(server.url + "/api/upgrades").json()
            assert upgrades["checked"] and upgrades["items"][0]["episodeId"] == 1002
            assert 1 < len(state["config"]["series"]) < len(shows)
            health = page.request.get(server.url + "/api/status").json()
            assert all(health[name]["ok"] for name in ("sonarr", "radarr", "downloader"))
            inbox = page.request.get(server.url + "/api/inbox").json()
            assert any(i.get("action", {}).get("kind") == "confirm-audio" for i in inbox["items"])
            assert 0 < inbox["unread"] < len(inbox["items"])
            networks = page.request.get(server.url + "/api/networks?tmdb=990001,990002").json()
            assert set(networks) == {"990001", "990002"}
            films = page.request.get(server.url + "/api/movies").json()["movies"]
            assert (films[0]["tmdbId"], films[0]["title"]) == (700001, "The Long Harbor")
            assert {d["kind"] for d in page.request.get(server.url + "/api/cdm").json()["devices"]} == {
                "Widevine",
                "PlayReady",
            }
            assert [(s["id"], s["title"]) for s in shows[:2]] == [(1, "Harbor Lights"), (2, "The Long Field")]
            assert (server.data / "runs" / f"{server.failed_run}.log").read_bytes() == beta_harness.FAILED_LOG.encode()
            for show in (shows[0], shows[-1]):
                episodes = page.request.get(f"{server.url}/api/series/{show['id']}/episodes").json()
                assert len(episodes) == 20 and episodes[0]["file"]["height"] == 720
                assert episodes[2]["id"] == show["id"] * 1000 + 3
                if show["id"] == 1:
                    assert not episodes[2]["hasFile"]
                for kind in ("poster", "fanart"):
                    image = page.request.get(server.url + show[kind])
                    assert image.ok and image.headers["content-type"] == "image/png"
                    assert len(image.body()) > 10_000
            if scale == 1:
                art = server.data / shows[-1]["poster"].lstrip("/")
                art.write_bytes((server.data / shows[0]["poster"].lstrip("/")).read_bytes())
                with pytest.raises(ValueError, match="fingerprint|artwork"):
                    verify_fixture(server, page, scale)
            else:
                with closing(sqlite3.connect(server.data / "state.db")) as db, db:
                    db.execute("DELETE FROM cache_entries WHERE store = 'episodes.v1'")
                with pytest.raises(ValueError, match="episode"):
                    verify_fixture(server, page, scale)
    finally:
        cleanup()


def test_fingerprint_ignores_clock_origin_and_temporary_directory(data_dir):
    origin = beta_harness.SEEDED
    earlier = origin - timedelta(minutes=5)
    first, stop = start_offline_server(data_dir / "first", seeded_at=origin)
    stop()
    second, stop = start_offline_server(data_dir / "second", seeded_at=earlier)
    try:
        assert first.failed_run == beta_harness.FAILED_RUN
        assert second.failed_run == f"{earlier:%Y%m%d-%H%M%S}-000000-900001-S01E03"
        assert first.fingerprint == second.fingerprint
    finally:
        stop()


def test_reject_unbounded_or_existing_data(tmp_path):
    with pytest.raises(ValueError):
        start_offline_server(tmp_path, 2)
    existing = tmp_path / "config.yaml"
    existing.write_text("existing")
    with pytest.raises(ValueError):
        start_offline_server(tmp_path)
    assert existing.read_text() == "existing"
