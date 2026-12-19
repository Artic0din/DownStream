"""Fixed Australia/Melbourne DST boundary checks for scheduling helpers."""

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

import downstream.web.sync as sync

MELBOURNE = ZoneInfo("Australia/Melbourne")


@pytest.mark.parametrize(
    ("utc_iso", "expected_local", "expected_offset", "in_quiet"),
    [
        # 2026-04-05 fall-back: 03:00 AEDT (+11) -> 02:00 AEST (+10) at 2026-04-04T16:00:00Z.
        ("2026-04-04T15:30:00Z", "2026-04-05 02:30", "+1100", True),
        ("2026-04-04T16:30:00Z", "2026-04-05 02:30", "+1000", True),
        ("2026-04-04T17:00:00Z", "2026-04-05 03:00", "+1000", False),
        # 2026-10-04 spring-forward: 02:00 AEST (+10) -> 03:00 AEDT (+11) at 2026-10-03T16:00:00Z.
        ("2026-10-03T15:59:00Z", "2026-10-04 01:59", "+1000", True),
        ("2026-10-03T16:00:00Z", "2026-10-04 03:00", "+1100", False),
    ],
)
def test_quiet_hours_respects_melbourne_dst_boundaries(
    monkeypatch,
    utc_iso: str,
    expected_local: str,
    expected_offset: str,
    in_quiet: bool,
) -> None:
    monkeypatch.setattr(sync, "LOCAL", MELBOURNE)
    instant = sync.parse_time(utc_iso)
    local_instant = instant.astimezone(MELBOURNE)
    assert local_instant.strftime("%Y-%m-%d %H:%M") == expected_local
    assert local_instant.strftime("%z") == expected_offset
    assert (
        sync.in_quiet_hours(
            {"quiet": {"from": "01:00", "to": "03:00"}},
            now=instant,
        )
        is in_quiet
    )


def test_release_slot_uses_melbourne_local_date_across_dst_transitions(
    monkeypatch,
) -> None:
    monkeypatch.setattr(sync, "LOCAL", MELBOURNE)
    show = {"release_time": "19:30"}

    # 13:30Z is 00:30 next day in AEDT (+11) on 2026-04-04 -> local date 2026-04-05 (AEST by 19:30).
    fall_back_slot = sync.release_slot(show, {"airDateUtc": "2026-04-04T13:30:00Z"})
    assert fall_back_slot == datetime(2026, 4, 5, 19, 30, tzinfo=MELBOURNE)
    assert fall_back_slot.astimezone(timezone.utc) == datetime(2026, 4, 5, 9, 30, tzinfo=timezone.utc)

    # 13:30Z is 23:30 same day in AEST (+10) on 2026-10-03 -> local date 2026-10-03 (AEST).
    pre_spring_slot = sync.release_slot(show, {"airDateUtc": "2026-10-03T13:30:00Z"})
    assert pre_spring_slot == datetime(2026, 10, 3, 19, 30, tzinfo=MELBOURNE)
    assert pre_spring_slot.astimezone(timezone.utc) == datetime(2026, 10, 3, 9, 30, tzinfo=timezone.utc)

    # 13:30Z on 2026-10-04 is 00:30 next day in AEDT (+11) -> local date 2026-10-05 (AEDT).
    post_spring_slot = sync.release_slot(show, {"airDateUtc": "2026-10-04T13:30:00Z"})
    assert post_spring_slot == datetime(2026, 10, 5, 19, 30, tzinfo=MELBOURNE)
    assert post_spring_slot.astimezone(timezone.utc) == datetime(2026, 10, 5, 8, 30, tzinfo=timezone.utc)


PARIS = ZoneInfo("Europe/Paris")


@pytest.mark.parametrize(
    ("aired_utc", "expected_utc"),
    [
        # Paris on CEST (+2), Melbourne on AEST (+10): 06:00 Paris is 04:00Z, Melbourne's date is already the 15th.
        ("2026-07-14T19:00:00Z", datetime(2026, 7, 14, 4, 0, tzinfo=timezone.utc)),
        # Paris on CET (+1), Melbourne on AEDT (+11): 06:00 Paris is 05:00Z.
        ("2026-01-13T20:00:00Z", datetime(2026, 1, 13, 5, 0, tzinfo=timezone.utc)),
        # Either side of Paris springing forward (29 March) while Melbourne holds until 5 April.
        ("2026-03-24T20:00:00Z", datetime(2026, 3, 24, 5, 0, tzinfo=timezone.utc)),
        ("2026-03-31T19:00:00Z", datetime(2026, 3, 31, 4, 0, tzinfo=timezone.utc)),
        # Either side of Melbourne springing forward (4 October) while Paris holds until 25 October.
        ("2026-09-29T19:00:00Z", datetime(2026, 9, 29, 4, 0, tzinfo=timezone.utc)),
        ("2026-10-06T19:00:00Z", datetime(2026, 10, 6, 4, 0, tzinfo=timezone.utc)),
    ],
)
def test_release_slot_keeps_a_foreign_release_time_on_its_own_clock(monkeypatch, aired_utc, expected_utc) -> None:
    monkeypatch.setattr(sync, "LOCAL", MELBOURNE)
    slot = sync.release_slot({"release_time": "06:00", "release_zone": "Europe/Paris"}, {"airDateUtc": aired_utc})
    assert slot == expected_utc
    assert slot.astimezone(PARIS).strftime("%H:%M") == "06:00"
    assert slot.tzinfo is MELBOURNE  # handed on in local time, like every other slot


def test_release_slot_with_a_zone_counts_days_and_gaps_on_that_clock(monkeypatch) -> None:
    monkeypatch.setattr(sync, "LOCAL", MELBOURNE)
    show = {"release_time": "23:30", "release_zone": "Europe/Paris", "release_day": 1}
    # aired 21:00 Paris on 13 January (07:00 the 14th in Melbourne): the day after there is the 14th, 23:30 Paris
    slot = sync.release_slot(show, {"airDateUtc": "2026-01-13T20:00:00Z"})
    assert slot == datetime(2026, 1, 14, 22, 30, tzinfo=timezone.utc)


def test_release_slot_without_a_usable_zone_stays_on_local_time(monkeypatch) -> None:
    monkeypatch.setattr(sync, "LOCAL", MELBOURNE)
    ep = {"airDateUtc": "2026-07-14T19:00:00Z"}
    local = sync.release_slot({"release_time": "06:00"}, ep)
    assert local == datetime(2026, 7, 15, 6, 0, tzinfo=MELBOURNE)
    assert sync.release_slot({"release_time": "06:00", "release_zone": "Nowhere/Town"}, ep) == local  # hand-edited
    # no own time: midnight (days before) is the local one, whatever the zone
    assert sync.release_slot({"release_day": -1, "release_zone": "Europe/Paris"}, ep) == datetime(
        2026, 7, 14, 0, 0, tzinfo=MELBOURNE
    )


# The series page's release() is checked against the same cases, in frontend/src/features/series/seriesHelpers.test.ts.
RELEASE_MOMENTS = json.loads((Path(__file__).parent / "fixtures/release_moments.json").read_text(encoding="utf8"))


@pytest.mark.parametrize("case", RELEASE_MOMENTS, ids=lambda case: case["name"])
def test_release_slot_is_the_moment_the_series_page_shows(monkeypatch, case) -> None:
    monkeypatch.setattr(sync, "LOCAL", MELBOURNE)
    utc = lambda at: at and at.astimezone(timezone.utc)
    airs, dated = utc(datetime.fromisoformat(case["airs"])), case.get("dated", False)
    sonarr = airs - timedelta(days=2, hours=6) if dated else airs  # what the schedule dates, Sonarr has on another day
    eps = [
        {"id": n, "seriesId": 9, "seasonNumber": 1, "episodeNumber": n, "airDateUtc": sonarr.isoformat()}
        for n in (1, 2)
    ]
    monkeypatch.setattr(sync, "series_episodes", lambda *_: eps)
    ep = eps[case.get("episode", 1) - 1]
    # the page gets the schedule's own date for an episode it dates, else Sonarr's
    assert utc(sync.broadcast_dates(case["show"], eps).get(ep["id"])) == (airs if dated else None)
    assert utc(sync.release_slot(case["show"], ep)) == (case["out"] and utc(datetime.fromisoformat(case["out"])))


def test_a_release_time_is_suggested_on_the_series_zone_clock(monkeypatch) -> None:
    monkeypatch.setattr(sync, "LOCAL", MELBOURNE)
    seen = [  # aired 21:00 Paris, out at 06:02 Paris the day after, in summer and in winter
        {"aired": "2026-07-13T19:00:00Z", "available": "2026-07-14T04:02:00Z"},
        {"aired": "2026-01-12T20:00:00Z", "available": "2026-01-13T05:02:00Z"},
    ]
    assert sync.suggest_release(seen, PARIS) == {
        "time": "06:00",
        "day": 1,
        "episodes": 2,
        "between": [None, "06:02"],
    }
    assert sync.release_zone({"release_zone": "Europe/Paris"}) == PARIS
    assert sync.release_zone({}) is MELBOURNE


def test_episodes_on_one_date_abroad_keep_their_gap_across_local_midnight(monkeypatch) -> None:
    monkeypatch.setattr(sync, "LOCAL", MELBOURNE)
    # 15:30 and 16:30 in Paris on 14 July: 23:30 the 14th and 00:30 the 15th in Melbourne
    eps = [
        {"id": n, "seriesId": 9, "seasonNumber": 1, "episodeNumber": n, "airDateUtc": f"2026-07-14T{12 + n}:30:00Z"}
        for n in (1, 2)
    ]
    monkeypatch.setattr(sync, "series_episodes", lambda *_: eps)
    show = {"release_time": "23:30", "release_zone": "Europe/Paris", "release_gap": 60}
    assert [sync.release_slot(show, e) for e in eps] == [
        datetime(2026, 7, 14, 21, 30, tzinfo=timezone.utc),
        datetime(2026, 7, 14, 22, 30, tzinfo=timezone.utc),
    ]


def test_a_release_gap_is_minutes_that_pass_across_a_clock_going_back(monkeypatch) -> None:
    monkeypatch.setattr(sync, "LOCAL", MELBOURNE)
    eps = [
        {"id": n, "seriesId": 9, "seasonNumber": 1, "episodeNumber": n, "airDateUtc": f"2026-10-25T1{n}:00:00Z"}
        for n in (1, 2)
    ]
    monkeypatch.setattr(sync, "series_episodes", lambda *_: eps)
    show = {"release_time": "02:30", "release_zone": "Europe/Paris", "release_gap": 60}
    # 02:30 the first time round in Paris (CEST, 00:30Z), then an hour later: 02:30 again (CET), not 03:30
    assert [sync.release_slot(show, e) for e in eps] == [
        datetime(2026, 10, 25, 0, 30, tzinfo=timezone.utc),
        datetime(2026, 10, 25, 1, 30, tzinfo=timezone.utc),
    ]


def test_a_broadcast_evening_is_dated_on_the_release_zone_calendar(monkeypatch) -> None:
    monkeypatch.setattr(sync, "LOCAL", MELBOURNE)
    ep = {"id": 1, "seriesId": 9, "seasonNumber": 1, "episodeNumber": 1, "airDateUtc": "2026-01-13T00:00:00Z"}
    monkeypatch.setattr(sync, "series_episodes", lambda *_: [ep])
    broadcast = {"start": "2026-01-13", "time": "07:00", "every": "weekly", "days": [1]}
    # 07:00 Tuesday in Melbourne is 21:00 Monday in Paris: out 23:30 that Monday there
    show = {"release_time": "23:30", "release_zone": "Europe/Paris", "broadcast": broadcast}
    assert sync.release_slot(show, ep) == datetime(2026, 1, 12, 22, 30, tzinfo=timezone.utc)
    assert sync.release_slot({**show, "release_zone": ""}, ep) == datetime(2026, 1, 13, 23, 30, tzinfo=MELBOURNE)


@pytest.mark.parametrize("name", ["Factory", "posixrules", "europe/paris", "Nowhere/Town"])
def test_a_zone_no_browser_reads_is_the_local_one(monkeypatch, name) -> None:
    monkeypatch.setattr(sync, "LOCAL", MELBOURNE)
    assert sync.release_zone({"release_zone": name}) is MELBOURNE
    assert name not in sync.release_zones() and "Europe/Paris" in sync.release_zones()


def test_a_host_only_zone_name_is_not_a_release_zone(monkeypatch) -> None:
    listed = {"UTC", "Europe/Paris", "localtime", "Factory", "posixrules", "EST", "posix/Europe/Paris", "right/UTC"}
    monkeypatch.setattr(sync, "available_timezones", lambda: listed)
    sync.release_zones.cache_clear()
    try:
        assert sync.release_zones() == {"UTC", "Europe/Paris"}
    finally:
        sync.release_zones.cache_clear()


def test_a_broadcast_gap_abroad_ranks_episodes_on_the_release_zone_calendar(monkeypatch) -> None:
    monkeypatch.setattr(sync, "LOCAL", MELBOURNE)
    eps = [
        {"id": n, "seriesId": 9, "seasonNumber": 1, "episodeNumber": n, "airDateUtc": "2026-01-12T22:30:00Z"}
        for n in (1, 2)
    ]
    monkeypatch.setattr(sync, "series_episodes", lambda *_: eps)
    # both one Melbourne evening, 09:30 and 10:30; in Paris 23:30 on the 12th and 00:30 on the 13th: each first that day
    broadcast = {"start": "2026-01-13", "time": "09:30", "every": "daily", "per_evening": 2, "gap": 60}
    show = {"release_time": "06:00", "release_day": 1, "release_zone": "Europe/Paris", "broadcast": broadcast}
    assert [sync.release_slot(show, e) for e in eps] == [
        datetime(2026, 1, 13, 6, 0, tzinfo=PARIS),
        datetime(2026, 1, 14, 6, 0, tzinfo=PARIS),
    ]
