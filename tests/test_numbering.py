"""Fixture & GUI persistence tests for Phase 15 (#16): shared episode numbering corrections."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from downstream.numbering import (
    EpisodeNumber,
    NumberingRule,
    build_mapped_release_title,
    map_provider_to_sonarr,
    map_sonarr_to_provider,
)
from downstream.queue import JobQueue
from downstream.scheduler import MissingEpisode, SeriesScheduleRule, schedule_missing_episodes
from ui_helpers import assert_gui_edit_persists


def test_numbering_rules_precedence_offsets_join_parts_and_reverse_mapping() -> None:
    rule = NumberingRule(
        season_map={2026: 18},
        season_offset=1,
        season_offset_from=3,
        episode_offset={18: -1, 4: 2},
        episode_map={"S2026E01": "S00E05"},
        join_parts=True,
    )

    # Explicit episode_map has highest precedence over season_map and offsets
    assert map_provider_to_sonarr(2026, 1, rule) == EpisodeNumber(season=0, episode=5)

    # season_map + per-season episode_offset
    assert map_provider_to_sonarr(2026, 2, rule) == EpisodeNumber(season=18, episode=1)

    # season_offset applies only when season >= season_offset_from
    assert map_provider_to_sonarr(2, 1, rule) == EpisodeNumber(season=2, episode=1)
    assert map_provider_to_sonarr(3, 1, rule) == EpisodeNumber(season=4, episode=3)

    # Reverse lookup (Sonarr -> provider) for scheduler / indexer matching
    assert map_sonarr_to_provider(18, 1, rule) == EpisodeNumber(season=2026, episode=2)
    assert map_sonarr_to_provider(0, 5, rule) == EpisodeNumber(season=2026, episode=1)

    # join_parts formats multi-part episodes cleanly
    assert (
        build_mapped_release_title(
            "MasterChef Australia",
            provider_season=2026,
            provider_episode=2,
            rule=rule,
            part_count=2,
            service="TEN",
        )
        == "MasterChef Australia - S18E01-E02 [1080p TEN WEB-DL]"
    )

    # Reject invalid negative mapped episode numbers cleanly
    bad_rule = NumberingRule(episode_offset={1: -10})
    try:
        map_provider_to_sonarr(1, 2, bad_rule)
        raise AssertionError("Expected ValueError on negative mapped episode")
    except ValueError:
        pass


def test_scheduler_and_release_descriptor_share_same_numbering_path(tmp_path: Path) -> None:
    rule = NumberingRule(season_map={2026: 18}, episode_offset={18: -1})
    sched_rule = SeriesScheduleRule(
        tvdb_id=77711,
        service="TEN",
        provider_title_id="ten-mc-2026",
        since="2026-04-01",
        release_time="06:00",
        timezone="Australia/Melbourne",
        numbering=rule,
    )
    # Provider exposes S2026E02, which maps to Sonarr S18E01
    mapped = map_provider_to_sonarr(2026, 2, rule)
    release_title = build_mapped_release_title(
        "MasterChef Australia", provider_season=2026, provider_episode=2, rule=rule, service="TEN"
    )
    assert "S18E01" in release_title

    queue = JobQueue(tmp_path / "jobs.db")
    missing = [
        MissingEpisode(
            series_title="MasterChef Australia",
            tvdb_id=77711,
            season=mapped.season,
            episode=mapped.episode,
            air_date="2026-04-15",
        )
    ]
    enqueued = schedule_missing_episodes(
        missing,
        {77711: sched_rule},
        queue,
        now=datetime(2026, 4, 15, 0, 0, 0, tzinfo=UTC),
    )
    assert len(enqueued) == 1
    assert enqueued[0].job.season == 18 and enqueued[0].job.episode == 1


def test_numbering_settings_edit_in_real_gui_persists_across_reload(tmp_path: Path) -> None:
    assert_gui_edit_persists(
        tmp_path,
        field_path="numbering.default_join_parts",
        new_value="true",
        expected_yaml_substring="default_join_parts: true",
    )
