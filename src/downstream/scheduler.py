"""Release-time missing-episode scheduler feeding the shared deduplicated job queue."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from downstream.numbering import NumberingRule
from downstream.queue import EnqueueResult, JobQueue, MediaIdentity


@dataclass(frozen=True, slots=True)
class SeriesScheduleRule:
    """Retained per-series scheduling rule (missing `since` never triggers backfill)."""

    tvdb_id: int
    service: str
    provider_title_id: str
    since: str | None = None
    release_time: str = "06:00"
    timezone: str = "Australia/Melbourne"
    release_delay_minutes: int = 0
    enabled: bool = True
    numbering: NumberingRule | None = None


@dataclass(frozen=True, slots=True)
class MissingEpisode:
    """Normalized missing episode descriptor from Sonarr `/wanted/missing`."""

    series_title: str
    tvdb_id: int
    season: int
    episode: int
    air_date: str | None


def compute_release_utc(
    air_date_iso: str,
    release_time_hhmm: str,
    timezone_name: str,
    *,
    delay_minutes: int = 0,
) -> datetime:
    """Compute exact UTC release timestamp from `YYYY-MM-DD`, `HH:MM`, and IANA timezone."""
    air = date.fromisoformat(air_date_iso[:10])
    hh_str, mm_str = release_time_hhmm.split(":", 1)
    tz = ZoneInfo(timezone_name)
    local_dt = datetime.combine(air, time(int(hh_str), int(mm_str)), tzinfo=tz)
    return (local_dt + timedelta(minutes=delay_minutes)).astimezone(UTC)


def is_episode_eligible(
    episode: MissingEpisode,
    rule: SeriesScheduleRule,
    *,
    now: datetime,
) -> bool:
    """Return True iff the episode is enrolled (`since` present and <= air_date) and released."""
    if not rule.enabled or not rule.since or not episode.air_date:
        return False
    since_date = date.fromisoformat(rule.since[:10])
    air_date = date.fromisoformat(episode.air_date[:10])
    if air_date < since_date:
        return False
    release_utc = compute_release_utc(
        episode.air_date,
        rule.release_time,
        rule.timezone,
        delay_minutes=rule.release_delay_minutes,
    )
    now_utc = now.astimezone(UTC) if now.tzinfo else now.replace(tzinfo=UTC)
    return now_utc >= release_utc


def schedule_missing_episodes(
    missing: Sequence[MissingEpisode],
    rules_by_tvdb: Mapping[int, SeriesScheduleRule],
    queue: JobQueue,
    *,
    now: datetime,
) -> list[EnqueueResult]:
    """Evaluate missing episodes against release-time rules and enqueue eligible ones once."""
    results: list[EnqueueResult] = []
    for ep in missing:
        rule = rules_by_tvdb.get(ep.tvdb_id)
        if rule is None or not is_episode_eligible(ep, rule, now=now):
            continue
        identity = MediaIdentity.for_episode(
            title=ep.series_title,
            season=ep.season,
            episode=ep.episode,
            tvdb_id=ep.tvdb_id,
        )
        results.append(
            queue.enqueue(
                identity=identity,
                service=rule.service,
                provider_title_id=rule.provider_title_id,
                request_origin="scheduler",
            )
        )
    return results
