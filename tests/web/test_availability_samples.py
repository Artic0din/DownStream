"""The probe saves the tracks each season was judged on, so a profile set at any level can pick its winner (#403)."""

from __future__ import annotations

import json
import time
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from downstream.downloader.core.engine import FakeEngine
from downstream.downloader.core.engine.types import EnginePaths
from downstream.web import availability, profiles, web
from downstream.web.coordinator import JobCoordinator

SERIE = {"id": 10, "tvdbId": 403, "title": "Made Up Show", "year": 2018}
PAGES = {tag: f"https://{tag.lower()}.example/show" for tag in ("AAAA", "BBBB")}
HDR, BALANCED = "1080p Quality HDR", "1080p Balanced"
LEGACY = {"name": "Legacy", "steps": [{"codec": "", "range": "", "min": 1080, "max": 1080}]}
PER_SERVICE = {"AAAA": BALANCED, "BBBB": HDR}
SOURCES = [{"service": t, "title": PAGES[t], "ladder": p} for t, p in PER_SERVICE.items()]
BELOW_THE_SERIES = {
    "sources": {"series": {"sources": SOURCES}},
    "services": {"service_defaults": {t: {"ladder": p} for t, p in PER_SERVICE.items()}},
}
NO_PROFILE = {
    "legacy": {"settings": {"quality_ladder": "Legacy"}, **BELOW_THE_SERIES["services"]},
    "off": {"series": {"ladder": "off"}},
    "off under a default profile": {
        "settings": {"quality_ladder": HDR},
        "series": {"ladder": "off", "sources": [{"service": "AAAA", "title": PAGES["AAAA"]}]},
    },
}
PRIVATE = ("https:", "example", "PRIVATE")


def _listing(dynamic: str, rate: int) -> dict[str, Any]:
    """One episode as an engine lists it, with the private fields a worker sends along."""
    private = {
        "id": "PRIVATE-id",
        "name": "PRIVATE-name",
        "url": "https://cdn.example/v.mpd?auth=PRIVATE-query",
        "drm": [{"system": "Widevine", "license_url": "https://drm.example/PRIVATE", "content_keys": ["PRIVATE-key"]}],
        "data": {"headers": {"Cookie": "PRIVATE-cookie"}},
    }
    return {
        "title": {"id": "PRIVATE-title", "season": 1, "number": 1, "url": "https://example/PRIVATE"},
        "license_url": "https://drm.example/PRIVATE",
        "video": [
            {"height": 1080, "width": 1920, "codec": "HEVC", "range": dynamic, "bitrate": rate, **private},
        ],
        "audio": [
            {"codec": "EC3", "channels": 5.1, "language": "fr", "is_original": True, "atmos": False, "bitrate": 768}
            | private
        ],
        "subtitles": [{"codec": "WVTT", "language": "en", "forced": False, "sdh": False, "cc": False, **private}],
    }


class Series:
    """One series, refreshed the way its page and the rechecks refresh it."""

    def __init__(self, tmp_path: Path, levels: dict[str, Any]) -> None:
        self.now = datetime(2026, 6, 1, tzinfo=timezone.utc)
        paths = {name: tmp_path / name for name in EnginePaths.__dataclass_fields__}
        paths["cookies"].mkdir()
        self.engine = FakeEngine(
            paths=EnginePaths(**paths),
            services=[{"tag": t, "url": u, "has_search": True, "needs_auth": False} for t, u in PAGES.items()],
            search_results={(t, "*"): [{"id": t, "title": SERIE["title"], "url": u}] for t, u in PAGES.items()},
            titles={(t, u): [{"type": "episode", "season": 1, "number": 1, "name": "One"}] for t, u in PAGES.items()},
            tracks={
                ("AAAA", PAGES["AAAA"]): {"episodes": [_listing("HDR10", 5000)]},
                ("BBBB", PAGES["BBBB"]): {"episodes": [_listing("HDR10P", 7000)]},
            },
        )
        self.coord = JobCoordinator(data_dir=tmp_path, engine=self.engine, clock=lambda: self.now)
        self.config = {
            **deepcopy(profiles.templates()),
            "settings": {"country": "AU", **levels.get("settings", {})},
            "service_defaults": levels.get("service_defaults", {}),
        }
        self.config["quality_ladders"].append(LEGACY)
        self.show = levels.get("series", {})

    async def view(self, **options: Any) -> dict[str, Any]:
        with web.sonarr_sync.on_coordinator(self.coord):
            context = await web._tv_services(self.coord, self.config)
            return await web._refresh_series(self.coord, SERIE, self.show, context, time.time_ns(), **options)

    def scored(self, rows: list[dict[str, Any]]) -> dict[str, Any]:
        ladder = web._series_ladder(self.show, self.config)
        return availability.recompute_availability_view(rows, ladder=ladder, show=self.show, config=self.config)

    def asked(self) -> list[str]:
        """What the services were asked since the last look."""
        names = [call[0].removeprefix("catalogue.") for call in self.engine.calls]
        self.engine.calls.clear()
        return sorted(name for name in names if name in ("search", "list_titles", "list_tracks"))

    def saved(self) -> dict[str, Any]:
        entry = web._read_availability_entry(self.coord, "403")
        assert entry is not None
        return entry

    def forget_samples(self) -> None:
        """Leave the rows as the previous release saved them."""
        entry = self.saved()
        for row in entry["services"]:
            for season in row["seasons"].values():
                season["quality"].pop("sample_parts", None)
        entry["services"] = self.scored(entry["services"])["services"]
        web._write_availability_entry(self.coord, "403", entry)


@pytest.mark.parametrize("levels", BELOW_THE_SERIES.values(), ids=BELOW_THE_SERIES)
async def test_profiles_below_the_series_pick_a_winner_fresh_and_from_the_cache(tmp_path: Path, levels: dict) -> None:
    series = Series(tmp_path, levels)

    fresh = await series.view()

    assert [(row["service"], row["status"]) for row in fresh["services"]] == [("AAAA", "found"), ("BBBB", "found")]
    winner = fresh["winners"]["1"]
    assert (winner["service"], winner["estimate"]["score"]) == ("BBBB", 1150)
    assert [alt["service"] for alt in winner["alternatives"]] == ["AAAA"]

    series.asked()
    for options in ({}, {"cached_only": True}):
        again = await series.view(**options)
        assert (again["cached"], again["winners"]) == (True, fresh["winners"])

    next(rule for rule in series.config["scoring_rules"] if rule["id"] == "hdr10plus")["points"] = -300
    changed = series.scored(series.saved()["services"])["winners"]["1"]
    assert (changed["service"], changed["estimate"]["score"]) == ("AAAA", 850)
    assert series.asked() == []
    assert (await series.view())["winners"]["1"] == changed


@pytest.mark.parametrize("levels", BELOW_THE_SERIES.values(), ids=BELOW_THE_SERIES)
async def test_rows_cached_without_samples_are_checked_again_once(tmp_path: Path, levels: dict) -> None:
    series = Series(tmp_path, levels)
    fresh = await series.view()
    series.forget_samples()
    assert (await series.view(cached_only=True))["winners"] == {}
    series.asked()

    assert (await series.view())["winners"] == fresh["winners"]
    assert series.asked() == ["list_titles"] * 2 + ["list_tracks"] * 2

    for _ in range(23):
        series.now += timedelta(hours=1)
        assert (await series.view())["winners"] == fresh["winners"]
    assert series.asked() == []


@pytest.mark.parametrize("step", ["list_titles", "list_tracks"])
async def test_a_failed_check_for_samples_waits_for_the_normal_retry(tmp_path: Path, step: str) -> None:
    series = Series(tmp_path, BELOW_THE_SERIES["sources"])
    await series.view()
    series.forget_samples()
    before = {row["service"]: row["seasons"]["1"]["quality"] for row in series.saved()["services"]}
    for _ in PAGES:
        series.engine.fail_next(f"catalogue.{step}", RuntimeError("Upstream 503"))

    await series.view()
    series.asked()
    await series.view()

    assert series.asked() == []
    assert {row["service"]: row["seasons"]["1"]["quality"] for row in series.saved()["services"]} == before


async def test_malformed_cached_seasons_do_not_stop_the_check_for_samples(tmp_path: Path) -> None:
    series = Series(tmp_path, BELOW_THE_SERIES["sources"])
    fresh = await series.view()
    series.forget_samples()
    entry = series.saved()
    for row in entry["services"]:
        row["seasons"] = {
            "\N{SUPERSCRIPT TWO}": row["seasons"]["1"],
            "2": "junk",
            "3": {"quality": 5},
            **row["seasons"],
        }
    web._write_availability_entry(series.coord, "403", entry)

    assert (await series.view())["winners"] == fresh["winners"]


async def test_a_service_that_lists_no_tracks_is_not_checked_on_every_view(tmp_path: Path) -> None:
    series = Series(tmp_path, BELOW_THE_SERIES["sources"])
    series.engine.catalogue.tracks[("AAAA", PAGES["AAAA"])] = {"episodes": []}
    series.engine.catalogue.tracks[("BBBB", PAGES["BBBB"])] = {"video": [], "audio": [], "subtitles": []}
    assert (await series.view())["winners"] == {}
    series.asked()

    assert (await series.view())["cached"] is True
    assert series.asked() == []


@pytest.mark.parametrize("levels", NO_PROFILE.values(), ids=NO_PROFILE)
async def test_a_series_without_a_profile_keeps_its_winners_and_schedule(tmp_path: Path, levels: dict) -> None:
    series = Series(tmp_path, levels)
    fresh = await series.view()
    series.forget_samples()
    series.asked()

    # As on the previous release, the rows have a winner without samples. They can wait until they expire.
    assert (await series.view())["winners"] == fresh["winners"]
    assert "estimate" not in fresh["winners"]["1"]
    assert series.asked() == []

    series.now += timedelta(days=1)
    assert (await series.view())["winners"] == fresh["winners"]
    assert series.asked() == ["list_titles"] * 2 + ["list_tracks"] * 2
    series.now += timedelta(days=1)
    await series.view()
    assert series.asked() == ["list_titles"] * 2


async def test_an_off_series_is_not_won_by_the_default_profile(tmp_path: Path) -> None:
    winner = (await Series(tmp_path, NO_PROFILE["off under a default profile"]).view())["winners"]["1"]
    assert (winner["service"], winner["alternatives"], "estimate" in winner) == ("AAAA", [], False)


async def test_samples_keep_no_url_credential_or_provider_id(tmp_path: Path) -> None:
    series = Series(tmp_path, BELOW_THE_SERIES["sources"])
    await series.view()
    for row in series.saved()["services"]:
        season = row["seasons"]["1"]
        assert all(season["quality"]["sample_parts"][0][kind] for kind in ("video", "audio", "subtitles"))
        assert not [word for word in PRIVATE if word in json.dumps(season)]
