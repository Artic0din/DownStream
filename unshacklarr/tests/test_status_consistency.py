"""One fact, one answer: what the bell, Settings, Activity, the series drawer and the setup say about the same thing agree."""

import asyncio
import importlib
import zoneinfo
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest


def fresh_web(tmp_path, monkeypatch):
    monkeypatch.setenv("UNSHACKLARR_DATA", str(tmp_path))
    for name in ("SONARR_URL", "SONARR_API_KEY", "UNSHACKLE_URL", "UNSHACKLE_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    import unshacklarr.sync
    import unshacklarr.web

    importlib.reload(unshacklarr.sync)
    return importlib.reload(unshacklarr.web)


# ---- the bell ----


def test_a_cookie_alert_told_again_replaces_its_line_in_the_bell_and_names_its_service(
    tmp_path, monkeypatch
):
    web = fresh_web(tmp_path, monkeypatch)
    monkeypatch.setattr(web.sonarr_sync.PUSH, "send", lambda *a, **k: 0)
    monkeypatch.setattr(web.sonarr_sync, "free_space_problem", lambda: None)
    monkeypatch.setattr(web, "remote_unsupported", lambda config: [])
    monkeypatch.setattr(web, "cdm_state", lambda: {"devices": []})
    now = datetime(2026, 11, 11, 12, tzinfo=timezone.utc)
    expires = (now + timedelta(days=5)).timestamp()
    monkeypatch.setattr(
        web,
        "cookie_state",
        lambda: {
            "used": ["HULU"],
            "files": {"HULU": [{"profile": "", "expires": expires}]},
        },
    )
    web.check_alerts(now)
    web.check_alerts(now + timedelta(days=1))  # a day later: "4 days", told again
    items = web.sonarr_sync.read_inbox()["items"]
    assert [(i["title"], i.get("service")) for i in items] == [
        ("HULU cookies expire in 4 days", "HULU")
    ]


def test_a_notification_without_a_key_is_never_merged(tmp_path, monkeypatch):
    web = fresh_web(tmp_path, monkeypatch)
    web.sonarr_sync.inbox_add("error", "Failed: Show S01E01", "x")
    web.sonarr_sync.inbox_add("error", "Failed: Show S01E01", "x")
    assert len(web.sonarr_sync.read_inbox()["items"]) == 2


# ---- how many services ----


def test_settings_counts_the_services_as_the_setup_test_does(tmp_path, monkeypatch):
    web = fresh_web(tmp_path, monkeypatch)
    listed = [{"tag": "EXAMPLE"}, {"tag": "DSNP"}, {"tag": "HULU"}]
    monkeypatch.setattr(web.UNSHACKLE, "health", lambda: {"version": "5.5.0"})
    monkeypatch.setattr(web.UNSHACKLE, "services", lambda: listed)
    assert web.unshackle_health()["services"] == web.service_count(listed) == 2


# ---- the setup's country ----


@pytest.mark.skipif(
    not any((Path(p) / "zone.tab").exists() for p in zoneinfo.TZPATH),
    reason="no zone.tab on this system",
)
def test_the_setup_offers_the_time_zone_s_country_until_one_is_chosen(
    tmp_path, monkeypatch
):
    from aiohttp.test_utils import TestClient, TestServer

    web = fresh_web(tmp_path, monkeypatch)

    async def setups():
        async with TestClient(TestServer(web.app)) as client:
            first = (await (await client.get("/api/session")).json())["setup"]
            web.write_config({**web.read_config(), "settings": {"country": "GB"}})
            return first, (await (await client.get("/api/session")).json())["setup"]

    first, chosen = asyncio.run(setups())
    assert (
        first["zone_countries"]["Australia/Melbourne"] == "AU"
        and first["zone_countries"]["Europe/Paris"] == "FR"
    )
    assert chosen["country"] == "GB" and "zone_countries" not in chosen


# ---- the failing series ----


def test_the_failing_series_can_be_asked_again_without_the_whole_state(
    tmp_path, monkeypatch
):
    from aiohttp.test_utils import TestClient, TestServer

    web = fresh_web(tmp_path, monkeypatch)
    web.app._middlewares = type(web.app._middlewares)(
        [web.same_origin_only]
    )  # logged in, for this test
    failed = [
        {
            "tvdbId": 7,
            "outcome": "failed",
            "ended": f"2026-11-1{d}",
            "started": f"2026-11-1{d}",
            "cause": "expired",
        }
        for d in (3, 2, 1)
    ]
    monkeypatch.setattr(web, "run_cards", lambda: failed)
    web.sonarr_sync.RUNS_DIR.mkdir(parents=True, exist_ok=True)

    async def ask():
        async with TestClient(TestServer(web.app)) as client:
            return await (
                await client.get("/api/health", headers={"X-Unshackle": "1"})
            ).json()

    assert asyncio.run(ask()) == {
        "7": {"failing": 3, "cause": "expired", "since": "2026-11-11"}
    }
