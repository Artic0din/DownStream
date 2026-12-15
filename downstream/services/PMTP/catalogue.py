"""Pure Paramount+ menu, season, content-classification, and section pagination logic."""

from __future__ import annotations

import traceback
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urljoin

import requests

from downstream.services._common.payloads import optional_int

from .client import exhausted_retry_status, redact_at_token


_EPISODE_KEYWORDS = ("Episodes", "Full Episodes", "Episodios", "Fight Selector")
_CLIP_KEYWORDS = ("Clips", "Match Replays", "Highlights", "Most Recent Clips")


class PartialSectionError(EnvironmentError):
    """A section listing failed after some items were already fetched.

    Distinct from a plain EnvironmentError so `fetch_from_configs` preserves a
    mid-pagination failure over a later fallback config failure when nothing
    recovers.
    """


def _failure_reason(error: BaseException) -> str:
    """Summarise an exception as its exhausted HTTP status or type name, never a raw URL."""
    status = exhausted_retry_status(error)
    return f"HTTP {status}" if status else type(error).__name__


@dataclass(frozen=True, slots=True)
class MenuResult:
    """Explicit result of fetching a show's independent menu endpoint."""

    data: dict[str, Any] | None
    failure: str | None = None


@dataclass(frozen=True, slots=True)
class SectionResult:
    """Explicit result of paginating one Paramount+ video section."""

    items: list[dict[str, Any]]
    failed: bool = False
    failure: str | None = None


def extract_show_id(data: Mapping[str, Any]) -> Any:
    """Extract the Paramount+ numeric/string show ID from a show slug payload."""
    show = data.get("show")
    show_results = show.get("results", []) if isinstance(show, Mapping) else []
    for result in show_results:
        if result.get("type") == "show":
            found = result.get("show_id") or result.get("id")
            if found:
                return found

    found = data.get("show_id") or data.get("id")
    if found:
        return found

    for key in ("cbsShowId", "showId", "seriesId"):
        if data.get(key):
            return data[key]
    return None


def extract_configs_from_menu(data: Mapping[str, Any], *, clips_mode: bool, log: Any = None) -> list[str]:
    """Extract unique video config names matching episode or clip menu links."""
    configs: list[str] = []
    target_keywords = _CLIP_KEYWORDS if clips_mode else _EPISODE_KEYWORDS

    for menu_item in data.get("showMenu", []):
        for link in menu_item.get("links", []):
            title_text = link.get("title", "").strip()
            for keyword in target_keywords:
                if keyword.lower() in title_text.lower():
                    config_name = link.get("videoConfigUniqueName")
                    if config_name and config_name not in configs:
                        configs.append(config_name)
                        if log is not None:
                            log.debug(f" + Found config from menu: {title_text} -> {config_name}")
    return configs


def extract_listed_seasons(data: Mapping[str, Any]) -> list[str]:
    """Return sorted season labels from the show payload's `available_video_seasons`."""
    available_seasons = data.get("available_video_seasons")
    if not isinstance(available_seasons, Mapping):
        return []
    seasons = [str(season["seasonNum"]) for season in available_seasons.get("itemList", []) if season.get("seasonNum")]
    # Numbers ascending, then non-numeric labels such as "2024A".
    seasons.sort(key=lambda season: (0, int(season)) if season.isdecimal() else (1, season))
    return seasons


def is_clip(ep: Mapping[str, Any]) -> bool:
    full_ep = ep.get("fullEpisode")
    if full_ep is False or (isinstance(full_ep, str) and full_ep.lower() == "false") or full_ep == 0:
        return True

    clip_flag = ep.get("isClip") or ep.get("clip")
    if clip_flag is True or (isinstance(clip_flag, str) and clip_flag.lower() == "true"):
        return True

    media_type = str(ep.get("mediaType", "")).lower().replace(" ", "").replace("-", "")
    return media_type in ("clip", "highlight", "replay")


def is_full_episode(ep: Mapping[str, Any]) -> bool:
    if is_clip(ep):
        return False
    full_ep = ep.get("fullEpisode")
    if full_ep is True or (isinstance(full_ep, str) and full_ep.lower() == "true") or full_ep == 1:
        return True

    media_type = str(ep.get("mediaType", "")).lower().replace(" ", "").replace("-", "")
    if media_type in ("fullepisode", "episode", "full"):
        return True

    ep_type = str(ep.get("type", "")).lower().replace(" ", "").replace("-", "")
    if ep_type in ("fullepisode", "episode", "full"):
        return True

    return bool(ep.get("seasonNum") and ep.get("episodeNum"))


def item_id(item: Mapping[str, Any]) -> object:
    return item.get("contentId") or item.get("content_id") or item.get("id")


def _optional_list(value: Any, name: str) -> list[Any]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise TypeError(f"Paramount+ {name} must be a list")
    return value


def extract_section_ids(config_data: Mapping[str, Any]) -> tuple[list[str], bool]:
    """Return `(section_ids, display_seasons)` from a video config response payload."""
    section_ids = list(_optional_list(config_data.get("sectionIds"), "video config sectionIds"))
    if not section_ids:
        for result in _optional_list(config_data.get("results"), "video config results"):
            if result.get("id"):
                section_ids.append(result["id"])
    raw_metadata = config_data.get("videoSectionMetadata")
    metadata = [] if raw_metadata == {} else _optional_list(raw_metadata, "videoSectionMetadata")
    display_seasons = False
    for meta in metadata:
        if meta.get("sectionId") in section_ids:
            display_seasons = bool(meta.get("display_seasons", False))
    return section_ids, display_seasons


def extract_section_page(data: Mapping[str, Any]) -> tuple[list[dict[str, Any]], int | None]:
    """Extract `(page_items, total_count)` across Paramount+'s three section response shapes."""
    page_items: list[dict[str, Any]] = []
    results = data.get("results")
    section_items = data.get("sectionItems")
    if results is not None:
        for result in results:
            nested_section = result.get("sectionItems")
            if nested_section is None:
                continue
            item_list = nested_section.get("itemList")
            if item_list is not None:
                page_items.extend(item_list)
    elif section_items is not None:
        item_list = section_items.get("itemList")
        if item_list is not None:
            page_items.extend(item_list)
    elif "itemList" in data:
        item_list = data["itemList"]
        if item_list is not None:
            page_items = list(item_list)

    raw_total: object = None
    if results:
        raw_total = (results[0].get("sectionItems") or {}).get("itemCount", 0)
    elif section_items:
        raw_total = section_items.get("itemCount", data.get("itemCount", 0))
    elif "itemCount" in data:
        raw_total = data["itemCount"]
    total_count = optional_int(raw_total, minimum=0)

    return page_items, total_count


def collect_unique_items(
    items: Iterable[dict[str, Any]],
    *,
    seen_ids: set[object],
    clips_mode: bool,
    allowed_seasons: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Filter and deduplicate items by content ID, clips/episodes mode, and optional season set."""
    content_filter = is_clip if clips_mode else is_full_episode
    collected: list[dict[str, Any]] = []
    for item in items:
        ep_id = item_id(item)
        if not ep_id or ep_id in seen_ids:
            continue
        if allowed_seasons is not None:
            item_season = str(item.get("seasonNum") or item.get("seasonNumber") or "")
            if item_season not in allowed_seasons:
                continue
        if content_filter(item):
            seen_ids.add(ep_id)
            collected.append(item)
    return collected


def fetch_menu(
    authenticated_get: Callable[..., requests.Response],
    make_params: Callable[[Mapping[str, object] | None], dict[str, object]],
    menu_url: str,
    *,
    log: Any,
) -> MenuResult:
    """Fetch a show's independent menu endpoint, returning explicit data or failure reason."""
    failure: str | None = None
    try:
        resp = authenticated_get(menu_url, authenticated_operation=True, params=make_params(None))
        if resp.status_code == 200:
            data = resp.json()
            if data.get("showMenu"):
                log.debug(f" + Got menu from independent endpoint ({len(data['showMenu'])} items)")
                return MenuResult(data=data)
        else:
            failure = f"HTTP {resp.status_code}"
    except Exception as e:
        status = exhausted_retry_status(e)
        failure = f"HTTP {status}" if status else type(e).__name__
        log.debug(f" + Menu endpoint failed: {redact_at_token(e)}")
    if failure:
        log.warning(f" + Menu request failed ({failure}); trying the show's own menu")
    return MenuResult(data=None, failure=failure)


def fetch_seasons(
    data: Mapping[str, Any],
    show_id: str,
    *,
    authenticated_get: Callable[..., requests.Response],
    make_params: Callable[[Mapping[str, object] | None], dict[str, object]],
    base_url: str,
    device_type: str,
    log: Any,
) -> list[str]:
    """Return available seasons from the show payload or the v3.0 season availability API."""
    seasons = extract_listed_seasons(data)
    if seasons:
        return seasons

    try:
        season_endpoint = f"/apps-api/v3.0/{device_type}/shows/{show_id}/video/season/availability.json"
        season_url = urljoin(base_url, season_endpoint)
        season_resp = authenticated_get(season_url, authenticated_operation=True, params=make_params(None))
        if season_resp.status_code == 200:
            season_data = season_resp.json()
            if season_data.get("success") and "video_available_season" in season_data:
                season_items = season_data["video_available_season"].get("itemList", [])
                seasons = [str(item.get("seasonNum")) for item in season_items if item.get("seasonNum")]
    except Exception as e:
        log.debug(f" + Error fetching seasons from API: {redact_at_token(e)}")

    if not seasons:
        log.warning(" + No seasons list found, will discover from content")
        return ["all"]
    return seasons


def fetch_section_items(
    authenticated_get: Callable[..., requests.Response],
    make_params: Callable[[Mapping[str, object] | None], dict[str, object]],
    *,
    base_url: str,
    device_type: str,
    section_id: str,
    rows: int,
    season_num: str | None = None,
    log: Any,
) -> SectionResult:
    """Paginate one section endpoint, raising PartialSectionError on mid-pagination loss."""
    items: list[dict[str, Any]] = []
    full_url = urljoin(base_url, f"/apps-api/v2.0/{device_type}/videos/section/{section_id}.json")
    page = 0
    failure: str | None = None

    while True:
        extra: dict[str, object] = {"begin": str(page * rows), "rows": str(rows), "locale": "en-us"}
        # Double-pass seasonNum (both direct param and params=) to match Android app requests.
        if season_num:
            extra["seasonNum"] = season_num
            extra["params"] = f"seasonNum={season_num}"
        params = make_params(extra)

        log.debug(f" + Fetching section {section_id} page {page}" + (f" season {season_num}" if season_num else ""))

        try:
            resp = authenticated_get(full_url, authenticated_operation=True, params=params)
            if resp.status_code != 200:
                if items:
                    message = (
                        f" - Section {section_id} page {page} failed with HTTP {resp.status_code} "
                        f"after {len(items)} items; refusing to return a partial section."
                    )
                    log.error(message)
                    raise PartialSectionError(message)
                failure = f"HTTP {resp.status_code}"
                log.debug(f" + Section request failed: {resp.status_code}")
                break

            page_items, total_count = extract_section_page(resp.json())
            if not page_items:
                log.debug(f" + No items found on page {page}")
                break

            items.extend(page_items)
            if page == 0:
                log.debug(f" + Section {section_id} itemCount={total_count}, page_items={len(page_items)}")

            if total_count and len(items) >= total_count:
                log.debug(f" + Reached total count: {total_count}")
                break
            if len(page_items) < rows:
                log.debug(f" + Last page reached (got {len(page_items)} < {rows})")
                break

            page += 1
            if page > 50:
                raise PartialSectionError(
                    f" - Section {section_id} reached the {page}-page limit; refusing to return a partial section."
                )

        except PartialSectionError:
            raise
        except Exception as e:
            if items:
                message = (
                    f" - Section {section_id} page {page} failed after {len(items)} items "
                    f"({redact_at_token(e)}); refusing to return a partial section."
                )
                log.error(message)
                raise PartialSectionError(message) from None
            failure = _failure_reason(e)
            log.error(f" + Error fetching section {section_id}: {redact_at_token(e)}")
            log.debug(redact_at_token(traceback.format_exc()))
            break

    log.debug(f" + Returning {len(items)} items from section {section_id}")
    return SectionResult(items=items, failed=failure is not None, failure=failure)


def fetch_from_configs(
    authenticated_get: Callable[..., requests.Response],
    make_params: Callable[[Mapping[str, object] | None], dict[str, object]],
    *,
    base_url: str,
    device_type: str,
    show_id: str,
    configs: list[str],
    seasons: list[str],
    rows: int,
    clips_mode: bool,
    log: Any,
) -> list[dict[str, Any]]:
    """Fetch episodes or clips across fallback video configs with explicit section-failure isolation."""
    episode_list: list[dict[str, Any]] = []
    seen_ids: set[object] = set()
    last_error: PartialSectionError | None = None
    last_failure: str | None = None
    clean_empty = False

    for config in configs:
        section_failed = False
        section_failure: str | None = None
        log.debug(f" + Trying config: {config}")
        config_url = urljoin(base_url, f"/apps-api/v2.0/{device_type}/shows/{show_id}/videos/config/{config}.json")

        try:
            config_resp = authenticated_get(
                config_url,
                authenticated_operation=True,
                params=make_params({"platformType": "apps", "rows": "1", "begin": "0"}),
            )
            if config_resp.status_code != 200:
                last_failure = f"config {config}: HTTP {config_resp.status_code}"
                log.warning(f" + Config {config} request failed (HTTP {config_resp.status_code})")
                continue

            config_data = config_resp.json()
            if not config_data.get("success", True):
                last_failure = f"config {config} returned success=false"
                log.warning(f" + Config {config} returned success=false")
                continue

            section_ids, display_seasons = extract_section_ids(config_data)
            if not section_ids:
                clean_empty = True
                continue

            log.debug(f" + Found section_ids: {section_ids} with config {config}")

            for section_id in section_ids:
                first_page_ids: set[object] | None = None
                api_ignores_season = False
                if display_seasons and seasons and seasons[0] != "all":
                    all_items: list[dict[str, Any]] = []
                    for i, season in enumerate(seasons):
                        if season == "all":
                            continue
                        result = fetch_section_items(
                            authenticated_get,
                            make_params,
                            base_url=base_url,
                            device_type=device_type,
                            section_id=section_id,
                            rows=rows,
                            season_num=season,
                            log=log,
                        )
                        if result.failed:
                            section_failed = True
                            section_failure = f"section {section_id}: {result.failure or 'failed'}"
                        if i == 0:
                            first_page_ids = {item_id(item) for item in result.items}
                        elif not api_ignores_season and first_page_ids:
                            current_ids = {item_id(item) for item in result.items}
                            overlap = len(first_page_ids & current_ids)
                            if overlap / len(first_page_ids) > 0.8:
                                api_ignores_season = True
                                log.debug(
                                    f" + API appears to ignore seasonNum param "
                                    f"(overlap: {overlap}/{len(first_page_ids)}), switching to client-side filter"
                                )
                                retry_result = fetch_section_items(
                                    authenticated_get,
                                    make_params,
                                    base_url=base_url,
                                    device_type=device_type,
                                    section_id=section_id,
                                    rows=rows,
                                    season_num=None,
                                    log=log,
                                )
                                if retry_result.failed:
                                    section_failed = True
                                    section_failure = f"section {section_id}: {retry_result.failure or 'failed'}"
                                all_items = retry_result.items
                                break
                        all_items.extend(result.items)

                    allowed = {str(s) for s in seasons if s != "all"} if api_ignores_season else None
                    episode_list.extend(
                        collect_unique_items(
                            all_items, seen_ids=seen_ids, clips_mode=clips_mode, allowed_seasons=allowed
                        )
                    )
                else:
                    result = fetch_section_items(
                        authenticated_get,
                        make_params,
                        base_url=base_url,
                        device_type=device_type,
                        section_id=section_id,
                        rows=rows,
                        season_num=None,
                        log=log,
                    )
                    if result.failed:
                        section_failed = True
                        section_failure = f"section {section_id}: {result.failure or 'failed'}"
                    episode_list.extend(collect_unique_items(result.items, seen_ids=seen_ids, clips_mode=clips_mode))

            if episode_list:
                if section_failed:
                    raise PartialSectionError(
                        f" - Config {config} lost a section page; refusing to return a partial listing."
                    )
                return episode_list

            if section_failed:
                last_failure = section_failure or f"config {config}: section request failed"
            else:
                clean_empty = True

        except PartialSectionError as e:
            log.error(f" + Error with config {config}: {redact_at_token(e)}")
            last_error = e
            episode_list = []
            seen_ids = set()
            continue

        except Exception as e:
            last_failure = f"config {config}: {_failure_reason(e)}"
            log.error(f" + Error with config {config}: {redact_at_token(e)}")
            log.error(redact_at_token(traceback.format_exc()))
            episode_list = []
            seen_ids = set()
            continue

    if not clean_empty:
        if last_error is not None:
            raise last_error
        if last_failure is not None:
            content = "clips" if clips_mode else "episodes"
            message = f" - Could not load Paramount+ {content} for this show ({last_failure}); try again later"
            log.error(message)
            raise EnvironmentError(message)

    return episode_list
