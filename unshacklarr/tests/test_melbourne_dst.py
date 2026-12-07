"""Fixed Australia/Melbourne DST boundary checks for scheduling helpers."""

from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import pytest

import unshacklarr.sync as sync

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
    assert fall_back_slot.astimezone(timezone.utc) == datetime(
        2026, 4, 5, 9, 30, tzinfo=timezone.utc
    )

    # 13:30Z is 23:30 same day in AEST (+10) on 2026-10-03 -> local date 2026-10-03 (AEST).
    pre_spring_slot = sync.release_slot(show, {"airDateUtc": "2026-10-03T13:30:00Z"})
    assert pre_spring_slot == datetime(2026, 10, 3, 19, 30, tzinfo=MELBOURNE)
    assert pre_spring_slot.astimezone(timezone.utc) == datetime(
        2026, 10, 3, 9, 30, tzinfo=timezone.utc
    )

    # 13:30Z on 2026-10-04 is 00:30 next day in AEDT (+11) -> local date 2026-10-05 (AEDT).
    post_spring_slot = sync.release_slot(show, {"airDateUtc": "2026-10-04T13:30:00Z"})
    assert post_spring_slot == datetime(2026, 10, 5, 19, 30, tzinfo=MELBOURNE)
    assert post_spring_slot.astimezone(timezone.utc) == datetime(
        2026, 10, 5, 8, 30, tzinfo=timezone.utc
    )
