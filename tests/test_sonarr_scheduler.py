"""Fixture & GUI persistence tests for Phase 14 (#15): release-time missing-episode scheduler."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from downstream.config_store import SchedulerConfig
from downstream.queue import JobQueue
from downstream.scheduler import (
    MissingEpisode,
    SeriesScheduleRule,
    compute_release_utc,
    is_episode_eligible,
    schedule_missing_episodes,
)
from ui_helpers import assert_gui_edit_persists


def test_release_time_timezone_boundaries_and_since_enrollment_gate() -> None:
    assert SchedulerConfig().enabled is False

    rule = SeriesScheduleRule(
        tvdb_id=354308,
        service="AUBC",
        provider_title_id="CH1702Q005S00",
        since="2026-04-10",
        release_time="06:00",
        timezone="Australia/Melbourne",
    )
    ep = MissingEpisode(
        series_title="Bluey",
        tvdb_id=354308,
        season=3,
        episode=48,
        air_date="2026-04-15",
    )

    # 2026-04-15 is AEST (UTC+10), so 06:00 Melbourne == 2026-04-14T20:00:00Z
    rel_utc = compute_release_utc(ep.air_date, rule.release_time, rule.timezone)
    assert rel_utc == datetime(2026, 4, 14, 20, 0, 0, tzinfo=UTC)

    # 1 second before release -> not eligible; exact release second -> eligible
    assert is_episode_eligible(ep, rule, now=datetime(2026, 4, 14, 19, 59, 59, tzinfo=UTC)) is False
    assert is_episode_eligible(ep, rule, now=datetime(2026, 4, 14, 20, 0, 0, tzinfo=UTC)) is True

    # Episode aired before enrollment `since` date -> not eligible
    old_ep = MissingEpisode(series_title="Bluey", tvdb_id=354308, season=3, episode=1, air_date="2026-04-09")
    assert is_episode_eligible(old_ep, rule, now=datetime(2026, 4, 20, 0, 0, 0, tzinfo=UTC)) is False

    # Missing `since` NEVER authorizes backfill (matches Unshacklarr wanted_automatically)
    no_since = SeriesScheduleRule(
        tvdb_id=354308,
        service="AUBC",
        provider_title_id="CH1702Q005S00",
        since=None,
    )
    assert is_episode_eligible(ep, no_since, now=datetime(2026, 4, 20, 0, 0, 0, tzinfo=UTC)) is False


def test_scheduler_enqueues_eligible_episode_once_into_shared_queue(tmp_path: Path) -> None:
    queue = JobQueue(tmp_path / "jobs.db")
    rules = {
        354308: SeriesScheduleRule(
            tvdb_id=354308,
            service="AUBC",
            provider_title_id="CH1702Q005S00",
            since="2026-04-10",
            release_time="06:00",
            timezone="Australia/Melbourne",
        )
    }
    missing = [
        MissingEpisode(series_title="Bluey", tvdb_id=354308, season=3, episode=48, air_date="2026-04-15"),
        MissingEpisode(series_title="Bluey", tvdb_id=354308, season=3, episode=49, air_date="2026-04-22"),
    ]

    now = datetime(2026, 4, 14, 20, 0, 0, tzinfo=UTC)
    first_pass = schedule_missing_episodes(missing, rules, queue, now=now)
    second_pass = schedule_missing_episodes(missing, rules, queue, now=now)

    assert len(first_pass) == 1 and first_pass[0].created is True
    assert first_pass[0].job.request_origin == "scheduler"
    assert first_pass[0].job.import_owner == "downstream"
    assert len(second_pass) == 1 and second_pass[0].created is False
    assert len(queue.list_jobs()) == 1


def test_scheduler_settings_edit_in_real_gui_persists_across_reload(tmp_path: Path) -> None:
    assert_gui_edit_persists(
        tmp_path,
        field_path="scheduler.default_release_time",
        new_value="07:30",
        expected_yaml_substring="07:30",
    )
