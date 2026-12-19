"""A malformed piece of a cached availability row never raises, wins a season or reaches the view."""

from __future__ import annotations

import json
from collections.abc import Iterator
from copy import deepcopy
from typing import Any

import pytest

from downstream.web import availability, profiles, quality, sync

PROFILE_CONFIG = {
    **deepcopy(profiles.templates()),
    "settings": {"quality_ladder": "1080p Quality HDR", "service_priority": ["AMZN"]},
}
PLAIN_CONFIG = {"settings": {"service_priority": ["AMZN"]}}
LEGACY = {"name": "Legacy", "steps": [{"codec": "", "range": "", "min": 1080, "max": 1080}]}
LADDERS = {
    "profile": (sync.ladder_of({}, PROFILE_CONFIG), PROFILE_CONFIG),
    "legacy": (LEGACY, PLAIN_CONFIG),
    "none": (None, PLAIN_CONFIG),
}
SHOW = {"service": "AMZN", "title": "amzn"}
# Digits that int() refuses.
UNREADABLE = ["\N{SUPERSCRIPT TWO}", "9" * 5000]
WRONG: list[Any] = [["junk"], {"junk": "junk"}, 5, True, "junk", None]


def _season(number: int) -> dict[str, Any]:
    video = {
        "height": 1080,
        "width": 1920,
        "codec": "HEVC",
        "range": "HDR10",
        "bitrate": 5000,
        "hdr10_base": True,
        "hdr10plus": False,
    }
    audio = {
        "codec": "EC3",
        "channels": "5.1",
        "language": "en",
        "is_original": True,
        "is_original_lang": True,
        "atmos": False,
        "descriptive": False,
        "bitrate": 768,
    }
    subtitle = {"codec": "SRT", "language": "en", "forced": False, "sdh": False, "cc": False}
    parts = [{"video": [video], "audio": [audio], "subtitles": [subtitle]}]
    evidence = quality.extract_season_quality(
        [{"video": [{**video, "layers": ["HDR10"]}], "audio": [audio]}], ladder=LEGACY
    )
    evidence["sample_parts"] = [
        {**part, "title": {"availability": {"access": "granted", "paid": False}}, "availability": {"access": "granted"}}
        for part in profiles.sample_parts(parts)
    ]
    code = f"S{number:02d}E03"
    return {
        "episodes": 3,
        "episode_titles": ["One", "Two", "Three"],
        "access": {code: "eligible"},
        "sample_episode": code,
        "quality_stale": False,
        "quality": evidence,
    }


def _rows() -> list[dict[str, Any]]:
    return [
        {
            "service": tag,
            "display_service": "",
            "name": tag.title(),
            "status": "found",
            "match": "confident",
            "probe_failed": False,
            "url": tag.lower(),
            "title": "Show",
            "catalog": "",
            "service_options": {"--catalog": ""},
            "seasons": {"1": _season(1), "2": _season(2)},
        }
        for tag in ("AMZN", "NF")
    ]


def _results(rows: list[dict[str, Any]], mode: str) -> tuple[dict, dict]:
    ladder, config = LADDERS[mode]
    return (
        availability.compute_season_winners(rows, ladder=ladder, show=SHOW, config=config),
        availability.recompute_availability_view(rows, ladder=ladder, show=SHOW, config=config),
    )


def _set(data: Any, path: tuple, value: Any) -> None:
    for key in path[:-1]:
        data = data[key]
    data[path[-1]] = value


def _paths(value: Any, path: tuple = ()) -> Iterator[tuple[tuple, Any]]:
    items = value.items() if isinstance(value, dict) else enumerate(value) if isinstance(value, list) else ()
    for key, item in items:
        yield (*path, key), item
        yield from _paths(item, (*path, key))


def _wrong_values(valid: Any, path: tuple) -> list[Any]:
    """The values that cannot stand in for ``valid``. The probe itself writes null for a missing scalar, quality or match."""
    nullable = not isinstance(valid, (dict, list)) or path[-1] in ("quality", "matched_track")
    number = isinstance(valid, (int, float)) and not isinstance(valid, bool)
    wrong = [v for v in WRONG if type(v) is not type(valid) and not (v is None and nullable)]
    if path[-1] == "channels":
        wrong.remove(5)
        wrong += UNREADABLE
    return [*wrong, -1, float("nan"), float("inf"), 10**400] if number else wrong


@pytest.mark.parametrize("mode", LADDERS)
@pytest.mark.parametrize(
    "path",
    [
        ("seasons", "1", "quality"),
        ("seasons", "1"),
        ("seasons", "1", "access"),
        ("seasons", "1", "quality", "sample_parts"),
    ],
    ids=["quality", "season", "access", "samples"],
)
def test_malformed_season_is_left_out(path: tuple, mode: str) -> None:
    rows = _rows()
    _set(rows[0], path, "junk")

    winners, view = _results(rows, mode)

    assert view["winners"] == winners
    assert (winners["1"]["service"], winners["1"]["alternatives"]) == ("NF", [])
    assert winners["2"]["service"] == "AMZN"
    assert [alt["service"] for alt in winners["2"]["alternatives"]] == ["NF"]
    assert list(view["configured_winners"]) == ["2"]
    assert [row["service"] for row in view["services"]] == ["AMZN", "NF"]
    assert "junk" not in json.dumps(view)


@pytest.mark.parametrize("mode", LADDERS)
@pytest.mark.parametrize("seasons", [["junk"], "junk", 5, True, None])
def test_malformed_seasons_leave_the_service_without_any(seasons: Any, mode: str) -> None:
    rows = _rows()
    rows[0]["seasons"] = seasons

    winners, view = _results(rows, mode)

    assert view["winners"] == winners
    assert {key: (w["service"], w["alternatives"]) for key, w in winners.items()} == {
        "1": ("NF", []),
        "2": ("NF", []),
    }
    assert (view["services"][0]["seasons"], view["services"][0]["eligibility"]) == ({}, "needs_confirmation")


@pytest.mark.parametrize("mode", LADDERS)
def test_every_malformed_season_field_leaves_out_only_that_season(mode: str) -> None:
    without = _rows()
    del without[0]["seasons"]["1"]
    expected = _results(without, mode)
    checked = 0
    for path, valid in _paths({"1": _season(1)}):
        if path[-1] == "sample_episode":  # Neither function reads it.
            continue
        for wrong in _wrong_values(valid, path):
            rows = _rows()
            _set(rows[0]["seasons"], path, wrong)
            assert _results(rows, mode) == expected, (path, wrong)
            checked += 1
    assert checked > 250


@pytest.mark.parametrize("mode", LADDERS)
def test_a_missing_value_keeps_its_season(mode: str) -> None:
    """The probe writes null for what a service doesn't report, such as a bitrate, or a step when no rung matches."""
    for path, valid in _paths(_rows()[0]):
        if (
            path == ("service",)
            or "episode_titles" in path
            or (isinstance(valid, (dict, list)) and path[-1] != "matched_track")
        ):
            continue
        rows = _rows()
        _set(rows[0], path, None)
        _, view = _results(rows, mode)
        kept = {row["service"]: list(row["seasons"]) for row in view["services"]}
        assert kept == {"AMZN": ["1", "2"], "NF": ["1", "2"]}, path


@pytest.mark.parametrize("mode", LADDERS)
def test_every_malformed_service_field_leaves_out_only_that_service(mode: str) -> None:
    expected = _results(_rows()[1:], mode)
    for path, valid in _paths({k: v for k, v in _rows()[0].items() if k != "seasons"}):
        for wrong in [*_wrong_values(valid, path), *([None, ""] if path == ("service",) else [])]:
            rows = _rows()
            _set(rows[0], path, wrong)
            assert _results(rows, mode) == expected, (path, wrong)


@pytest.mark.parametrize(
    "key",
    ["junk", "", "-1", "1.5", *UNREADABLE],
    ids=["word", "empty", "negative", "fraction", "superscript", "huge"],
)
def test_unreadable_season_number_is_left_out(key: str) -> None:
    rows = _rows()
    rows[0]["seasons"][key] = _season(3)
    assert _results(rows, "none") == _results(_rows(), "none")


def test_seasons_without_quality_keep_their_place() -> None:
    """The probe writes null when a service lists no tracks, and a checked episode can add a season with access only."""
    rows = _rows()
    rows[0]["seasons"]["1"]["quality"] = None
    rows[0]["seasons"]["2"] = {"verified": {"S02E01": "1080p"}, "access": {"S02E01": "eligible"}}

    winners, view = _results(rows, "none")

    for key in ("1", "2"):
        assert winners[key]["service"] == "NF"
        assert [(alt["service"], alt["video"]) for alt in winners[key]["alternatives"]] == [("AMZN", "")]
    assert view["services"][0]["seasons"] == rows[0]["seasons"]
    assert view["services"][0]["eligibility"] == "eligible"
