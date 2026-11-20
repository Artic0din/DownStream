"""Shared episode numbering engine used by both the scheduler and *arr indexer/download-client."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

_SE_RE = re.compile(r"^S(\d+)E(\d+)$", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class EpisodeNumber:
    season: int
    episode: int

    def format_code(self, *, part_count: int = 1) -> str:
        if part_count > 1:
            end_ep = self.episode + part_count - 1
            return f"S{self.season:02d}E{self.episode:02d}-E{end_ep:02d}"
        return f"S{self.season:02d}E{self.episode:02d}"


@dataclass(frozen=True, slots=True)
class NumberingRule:
    """Retained per-series numbering corrections (`AUTO-06`)."""

    season_map: dict[int, int] = field(default_factory=dict)
    season_offset: int = 0
    season_offset_from: int = 1
    episode_offset: dict[int, int] = field(default_factory=dict)
    episode_map: dict[str, str] = field(default_factory=dict)
    sonarr_order: bool = False
    join_parts: bool = False


def _parse_se(code: str) -> EpisodeNumber:
    match = _SE_RE.match(code.strip())
    if not match:
        raise ValueError(f"Invalid SxxExx episode code: {code!r}")
    return EpisodeNumber(season=int(match.group(1)), episode=int(match.group(2)))


def map_provider_to_sonarr(
    provider_season: int,
    provider_episode: int,
    rule: NumberingRule | None = None,
) -> EpisodeNumber:
    """Translate provider `(season, episode)` to the intended Sonarr `(season, episode)`."""
    if rule is None:
        return EpisodeNumber(season=provider_season, episode=provider_episode)

    # 1. Explicit episode_map has highest precedence (supports both S1E1 and S01E01 keys).
    for key in (
        f"S{provider_season:02d}E{provider_episode:02d}",
        f"S{provider_season}E{provider_episode}",
    ):
        if key in rule.episode_map:
            return _parse_se(rule.episode_map[key])

    # 2. Season mapping: explicit season_map beats season_offset.
    if provider_season in rule.season_map:
        mapped_season = rule.season_map[provider_season]
    elif rule.season_offset != 0 and provider_season >= rule.season_offset_from:
        mapped_season = provider_season + rule.season_offset
    else:
        mapped_season = provider_season

    # 3. Per-season episode offset (checked on mapped Sonarr season first, then provider season).
    ep_delta = rule.episode_offset.get(mapped_season, rule.episode_offset.get(provider_season, 0))
    mapped_episode = provider_episode + ep_delta
    if mapped_season < 0 or mapped_episode < 0:
        raise ValueError(
            f"Numbering rule produced negative identity S{mapped_season}E{mapped_episode} "
            f"from provider S{provider_season}E{provider_episode}"
        )
    return EpisodeNumber(season=mapped_season, episode=mapped_episode)


def map_sonarr_to_provider(
    sonarr_season: int,
    sonarr_episode: int,
    rule: NumberingRule | None = None,
) -> EpisodeNumber:
    """Invert a numbering rule so Sonarr queries/schedules locate the provider's episode."""
    if rule is None:
        return EpisodeNumber(season=sonarr_season, episode=sonarr_episode)

    target = EpisodeNumber(season=sonarr_season, episode=sonarr_episode)
    for raw_prov, raw_sonarr in rule.episode_map.items():
        if _parse_se(raw_sonarr) == target:
            return _parse_se(raw_prov)

    reverse_seasons = {v: k for k, v in rule.season_map.items()}
    if sonarr_season in reverse_seasons:
        prov_season = reverse_seasons[sonarr_season]
    elif rule.season_offset != 0 and (sonarr_season - rule.season_offset) >= rule.season_offset_from:
        prov_season = sonarr_season - rule.season_offset
    else:
        prov_season = sonarr_season

    ep_delta = rule.episode_offset.get(sonarr_season, rule.episode_offset.get(prov_season, 0))
    prov_episode = sonarr_episode - ep_delta
    if prov_season < 0 or prov_episode < 0:
        raise ValueError(
            f"Reverse numbering produced negative provider identity S{prov_season}E{prov_episode}"
        )
    return EpisodeNumber(season=prov_season, episode=prov_episode)


def build_mapped_release_title(
    series_title: str,
    *,
    provider_season: int,
    provider_episode: int,
    rule: NumberingRule | None = None,
    part_count: int = 1,
    quality: str = "1080p",
    service: str = "WEB",
) -> str:
    """Format a Sonarr-compatible release descriptor using the shared numbering engine."""
    mapped = map_provider_to_sonarr(provider_season, provider_episode, rule)
    effective_parts = part_count if (rule is not None and rule.join_parts) else 1
    code = mapped.format_code(part_count=effective_parts)
    return f"{series_title} - {code} [{quality} {service.upper()} WEB-DL]"
