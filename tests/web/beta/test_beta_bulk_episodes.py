"""Bulk episode selection, range expressions, collapsible seasons, and Choose Tracks modal (#570)."""

from __future__ import annotations

import re
from datetime import timedelta

import pytest
from playwright.sync_api import Locator, Page, expect

from beta_harness import (
    NOW,
    SERIES,
    activate,
    assert_accessible,
    checked,
    configured,
    on_screen,
    tab_key,
    upgradable,
    with_files,
)

SETTLED = "() => document.getAnimations().every(a => a.effect.getTiming().iterations === Infinity)"
ATVP_URL = SERIES[0][3]
DSNP_URL = "https://disneyplus.com/series/harbor-lights"

RICH_TRACKS_S1 = {
    "video": [
        {
            "id": "v-4k-dv",
            "height": 2160,
            "width": 3840,
            "codec": "HEVC",
            "codec_display": "HEVC",
            "range": "DV",
            "hdr10_base": True,
            "bitrate": 24500,
            "fps": 23.976,
            "drm": "widevine",
        },
        {
            "id": "v-1080-hdr10p",
            "height": 1080,
            "width": 1920,
            "codec": "HEVC",
            "range": "HDR10P",
            "bitrate": 12000,
            "fps": 23.976,
            "drm": "widevine",
        },
        {
            "id": "v-1080-avc-hi",
            "height": 1080,
            "width": 1920,
            "codec": "AVC",
            "range": "SDR",
            "bitrate": 8000,
            "fps": 23.976,
        },
        {
            "id": "v-1080-avc-lo",
            "height": 1080,
            "width": 1920,
            "codec": "AVC",
            "range": "SDR",
            "bitrate": 4500,
            "fps": 23.976,
        },
    ],
    "audio": [
        {
            "id": "a-en-atmos",
            "language": "en-US",
            "codec": "EC3",
            "channels": "5.1",
            "atmos": True,
            "bitrate": 768,
            "is_original": True,
        },
        {
            "id": "a-en-aac",
            "language": "en-US",
            "codec": "AAC",
            "channels": "2.0",
            "atmos": False,
            "bitrate": 192,
            "is_original": True,
        },
        {
            "id": "a-fr-ddp",
            "language": "fr",
            "codec": "EC3",
            "channels": "5.1",
            "atmos": False,
            "bitrate": 640,
        },
        {
            "id": "a-en-ad",
            "language": "en-US",
            "codec": "EC3",
            "channels": "5.1",
            "descriptive": True,
            "bitrate": 384,
        },
    ],
    "subtitles": [
        {"id": "s-en-plain", "language": "en-US", "codec": "VTT"},
        {"id": "s-en-sdh", "language": "en-US", "codec": "VTT", "sdh": True},
        {"id": "s-en-forced", "language": "en-US", "codec": "VTT", "forced": True},
        {"id": "s-es-plain", "language": "es", "codec": "VTT"},
    ],
    "chapters": [
        {"timestamp": "00:00:00", "name": "Cold Open"},
        {"timestamp": "00:04:12", "name": "Opening Titles"},
    ],
}

RICH_TRACKS_S2 = {
    "video": [
        {
            "id": "v2-1080-hevc",
            "height": 1080,
            "width": 1920,
            "codec": "HEVC",
            "range": "HDR10",
            "bitrate": 11000,
            "fps": 23.976,
        },
        {
            "id": "v2-720-avc",
            "height": 720,
            "width": 1280,
            "codec": "AVC",
            "range": "SDR",
            "bitrate": 3500,
            "fps": 23.976,
        },
    ],
    "audio": [
        {
            "id": "a2-en-ddp",
            "language": "en",
            "codec": "EC3",
            "channels": "5.1",
            "bitrate": 640,
            "is_original": True,
        },
    ],
    "subtitles": [
        {"id": "s2-en-plain", "language": "en", "codec": "VTT"},
    ],
    "chapters": [],
}

DSNP_TRACKS = {
    "video": [
        {
            "id": "v-dsnp-1080",
            "height": 1080,
            "width": 1920,
            "codec": "AVC",
            "range": "SDR",
            "bitrate": 6200,
            "fps": 24,
        },
    ],
    "audio": [
        {
            "id": "a-dsnp-ja",
            "language": "ja",
            "codec": "AAC",
            "channels": "2.0",
            "bitrate": 256,
            "is_original": True,
        },
    ],
    "subtitles": [
        {"id": "s-dsnp-en", "language": "en", "codec": "VTT"},
    ],
    "chapters": [],
}


def add_season_two(server, count: int = 3) -> None:
    """Add aired Season 2 episodes (E01 on disk, E02..E0N missing) to Harbor Lights."""
    for n in range(1, count + 1):
        aired = NOW - timedelta(days=15 - n)
        has_file = n == 1
        server.sonarr.added.append(
            {
                "id": 2000 + n,
                "seriesId": 1,
                "seasonNumber": 2,
                "episodeNumber": n,
                "title": f"Storm Watch {n}",
                "airDateUtc": aired.isoformat().replace("+00:00", "Z"),
                "airDate": aired.date().isoformat(),
                "hasFile": has_file,
                "monitored": True,
                "episodeFileId": 2500 + n if has_file else 0,
                "runtime": 48,
            }
        )


def open_episodes(downstream, tmp_path, page: Page, config: dict | None = None, *, multi_season: bool = False):
    server = downstream(config or configured(tmp_path))
    if multi_season:
        add_season_two(server)
    server.log_in(page)
    page.goto(f"{server.url}/#/series/900001/episodes")
    expect(page.get_by_role("heading", name="Season 1", exact=True)).to_be_visible()
    return server


def assert_separate(*items: Locator) -> None:
    boxes = []
    for item in items:
        expect(item).to_be_in_viewport(ratio=1)
        assert item.evaluate("""el => {
            const r = el.getBoundingClientRect(), text = document.createRange();
            text.selectNodeContents(el);
            const label = text.getBoundingClientRect();
            return label.left >= r.left && label.right <= r.right
                && (getComputedStyle(el).overflowY === 'visible' || el.scrollHeight <= el.clientHeight)
                && el.contains(document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2));
        }"""), item
        box = item.bounding_box()
        for other in boxes:
            assert any(
                box[axis] + box[size] <= other[axis] or other[axis] + other[size] <= box[axis]
                for axis, size in (("x", "width"), ("y", "height"))
            ), (item, box, other)
        boxes.append(box)


@pytest.mark.parametrize("width", [390, 799, 800, 900, 1024, 1280])
def test_episodes_heading_and_series_link_stay_clear_of_selection(downstream, tmp_path, page: Page, width):
    page.set_viewport_size({"width": width, "height": 844})
    server = open_episodes(downstream, tmp_path, page)
    heading = page.get_by_role("heading", name="Episodes", level=1, exact=True)
    back = page.get_by_role("link", name="Harbor Lights", exact=True)
    bar = page.get_by_role("toolbar", name="Selection")
    count = bar.get_by_role("status")
    select = page.get_by_role("group", name="Bulk selection").get_by_role("button", name="Select All", exact=True)
    clear = bar.get_by_role("button", name="Clear selection")
    tracks = bar.get_by_role("button", name="Choose Tracks")
    review = bar.get_by_role("button", name="Review 4 Episodes")

    def check_header():
        page.wait_for_function(SETTLED)
        expect(back).to_have_attribute("href", "#/series/900001")
        assert_separate(heading, back, bar)

    expect(count).to_have_text("Select Episodes")
    check_header()
    select.click()
    expect(count).to_have_text("4 Selected")
    check_header()
    assert_separate(count, bar.get_by_text("S01E01–E04"), review, tracks, clear)
    expect(review).to_be_enabled()
    expect(tracks).to_be_enabled()
    clear.click()
    expect(count).to_have_text("Select Episodes")
    check_header()

    for keyboard in (False, True):
        activate(select)
        expect(count).to_have_text("4 Selected")
        if keyboard:
            page.keyboard.press(f"Shift+{tab_key(page)}")
            page.keyboard.press(f"Shift+{tab_key(page)}")
            expect(back).to_be_focused()
            page.keyboard.press("Enter")
        else:
            back.click()
        expect(page).to_have_url(f"{server.url}/#/series/900001")
        expect(page.get_by_role("heading", name="Harbor Lights", level=1)).to_be_visible()
        if not keyboard:
            page.go_back()


def test_bulk_select_all_invert_clear_and_compact_spans(downstream, tmp_path, screen: Page):
    open_episodes(downstream, tmp_path, screen, multi_season=True)
    bar = screen.get_by_role("toolbar", name="Selection")

    # Compact rows have no large 16:9 still thumbnail inside .ep-row.
    expect(screen.locator(".ep-row .thumb")).to_have_count(0)

    # Per-season Select All includes on-disk episodes too (S01E01..S01E04; E05 is unaired).
    screen.get_by_role("button", name="Select All, Season 1").click()
    expect(bar.get_by_role("status")).to_have_text("4 Selected")
    expect(bar.locator("[data-spans]")).to_have_text("S01E01–E04")
    expect(screen.get_by_role("button", name="Deselect All, Season 1")).to_be_visible()

    # Global Invert flips all 7 visible selectable episodes (4 in S1 + 3 in S2) -> selects S2 only.
    bulk = screen.get_by_role("group", name="Bulk selection")
    bulk.get_by_role("button", name="Invert").click()
    expect(bar.get_by_role("status")).to_have_text("3 Selected")
    expect(bar.locator("[data-spans]")).to_have_text("S02E01–E03")

    # Global Select All selects every visible selectable episode across both seasons.
    bulk.get_by_role("button", name="Select All").click()
    expect(bar.get_by_role("status")).to_have_text("7 Selected")
    expect(bar.locator("[data-spans]")).to_have_text("S01E01–E04, S02E01–E03")
    expect(bulk.get_by_role("button", name="Deselect All")).to_be_visible()

    # Clear resets selection and hides span summary.
    bulk.get_by_role("button", name="Clear").click()
    expect(bar.get_by_role("status")).to_have_text("Select Episodes")
    expect(bar.locator("[data-spans]")).to_be_hidden()

    # Accessibility check at both 390px and 1280px viewports (light and dark).
    screen.wait_for_function(SETTLED)
    assert_accessible(screen)
    screen.emulate_media(color_scheme="dark")
    screen.wait_for_function(SETTLED)
    assert_accessible(screen)


def test_text_search_and_status_filters_preserve_hidden_selection(downstream, tmp_path, page: Page):
    server = downstream(upgradable(tmp_path))
    server.web.UPGRADE_PAUSE = 0
    server.log_in(page)
    checked(server, page)
    page.route(re.compile(r"/api/upgrades\?tvdb="), with_files)
    with page.expect_response(re.compile(r"/api/upgrades\?tvdb=900001")):
        page.goto(f"{server.url}/#/series/900001/episodes")
    expect(page.get_by_role("heading", name="Season 1", exact=True)).to_be_visible()

    # Check S01E01 (upgradable on-disk) before filtering.
    page.locator('.tick[value="1001"]').check()
    bar = page.get_by_role("toolbar", name="Selection")
    expect(bar.get_by_role("status")).to_have_text("1 Selected")

    # Live text search hides S01E01 while preserving its checked state in selection.
    search = page.get_by_role("searchbox", name="Filter episodes or enter range")
    search.fill("Episode 3")
    expect(page.locator('[data-ep="1001"]')).to_be_hidden()
    expect(page.locator('[data-ep="1003"]')).to_be_visible()
    expect(bar.get_by_role("status")).to_have_text("1 Selected")
    expect(bar.locator("[data-spans]")).to_have_text("S01E01")

    # Bare number stays plain text search (never triggers range button) and hides non-matching episodes.
    search.fill("3")
    expect(page.locator("[data-apply-range]")).to_be_hidden()
    expect(page.locator('[data-ep="1001"]')).to_be_hidden()
    expect(page.locator('[data-ep="1003"]')).to_be_visible()
    search.fill("")

    # Status filter pills filter cleanly and preserve checked hidden episodes.
    filters = page.get_by_role("group", name="Filter by status")
    filters.get_by_role("button", name=re.compile(r"^Missing\b")).click()
    expect(filters.get_by_role("button", name=re.compile(r"^Missing\b"))).to_have_attribute("aria-pressed", "true")
    expect(page.locator('[data-ep="1001"]')).to_be_hidden()
    expect(page.locator('[data-ep="1003"]')).to_be_visible()
    expect(page.locator('[data-ep="1004"]')).to_be_visible()
    expect(bar.get_by_role("status")).to_have_text("1 Selected")

    filters.get_by_role("button", name=re.compile(r"^Upgrades\b")).click()
    expect(page.locator('[data-ep="1001"]')).to_be_visible()
    expect(page.locator('.tick[value="1001"]')).to_be_checked()
    expect(page.locator('[data-ep="1003"]')).to_be_hidden()

    filters.get_by_role("button", name=re.compile(r"^On Disk\b")).click()
    expect(page.locator('[data-ep="1001"]')).to_be_visible()
    expect(page.locator('[data-ep="1002"]')).to_be_visible()
    expect(page.locator('[data-ep="1003"]')).to_be_hidden()

    filters.get_by_role("button", name=re.compile(r"^All\b")).click()
    expect(page.locator('[data-ep="1003"]')).to_be_visible()
    expect(page.locator('.tick[value="1001"]')).to_be_checked()


def test_range_expressions_preview_without_mutating_and_apply_on_enter_or_click(downstream, tmp_path, page: Page):
    open_episodes(downstream, tmp_path, page, multi_season=True)
    search = page.get_by_role("searchbox", name="Filter episodes or enter range")
    apply_btn = page.locator("[data-apply-range]")
    bar = page.get_by_role("toolbar", name="Selection")

    # Typing S01E01-E03 previews count without ticking anything yet.
    search.fill("S01E01-E03")
    expect(apply_btn).to_be_visible()
    expect(apply_btn).to_have_text("Select 3 matching")
    expect(bar.get_by_role("status")).to_have_text("Select Episodes")
    expect(page.locator(".tick:checked")).to_have_count(0)

    # Pressing Enter applies selection, announces count, and clears expression.
    search.press("Enter")
    expect(bar.get_by_role("status")).to_have_text("3 Selected")
    expect(bar.locator("[data-spans]")).to_have_text("S01E01–E03")
    expect(search).to_have_value("")
    expect(page.locator("#live")).to_have_text("3 selected")

    # Exclusion expression S01,-S01E02 previews 3 and applies on button click.
    search.fill("S01,-S01E02")
    expect(apply_btn).to_have_text("Select 3 matching")
    apply_btn.click()
    expect(bar.locator("[data-spans]")).to_have_text("S01E01, S01E03–E04")
    expect(page.locator('.tick[value="1002"]')).not_to_be_checked()

    # Cross-season range S01E03-S02E02 selects S01E03, S01E04, S02E01, S02E02.
    search.fill("S01E03-S02E02")
    expect(apply_btn).to_have_text("Select 4 matching")
    search.press("Enter")
    expect(bar.locator("[data-spans]")).to_have_text("S01E03–E04, S02E01–E02")

    # 'all' selects all 7 selectable episodes across both seasons.
    search.fill("all")
    expect(apply_btn).to_have_text("Select 7 matching")
    search.press("Enter")
    expect(bar.get_by_role("status")).to_have_text("7 Selected")

    # Non-matching range shows disabled 'No matches'.
    search.fill("S99")
    expect(apply_btn).to_have_text("No matches")
    expect(apply_btn).to_be_disabled()


def test_shift_click_range_selection_and_collapsible_seasons_preserve_selection(downstream, tmp_path, page: Page):
    open_episodes(downstream, tmp_path, page, multi_season=True)
    bar = page.get_by_role("toolbar", name="Selection")

    # Click S01E01 then Shift-click S01E04 to select all 4 contiguous episodes.
    page.locator('.tick[value="1001"]').click()
    page.locator('.tick[value="1004"]').click(modifiers=["Shift"])
    expect(bar.get_by_role("status")).to_have_text("4 Selected")
    for ep_id in (1001, 1002, 1003, 1004):
        expect(page.locator(f'.tick[value="{ep_id}"]')).to_be_checked()

    # Collapse Season 1: rows hide, but 4 Selected remains intact.
    s1_toggle = page.get_by_role("button", name="Collapse Season 1")
    s1_toggle.click()
    expect(page.locator("#ep-s-1")).to_be_hidden()
    expect(page.get_by_role("button", name="Expand Season 1")).to_be_visible()
    expect(bar.get_by_role("status")).to_have_text("4 Selected")

    # Expand Season 1 again: all 4 checkboxes are still checked.
    page.get_by_role("button", name="Expand Season 1").click()
    expect(page.locator("#ep-s-1")).to_be_visible()
    for ep_id in (1001, 1002, 1003, 1004):
        expect(page.locator(f'.tick[value="{ep_id}"]')).to_be_checked()

    # Collapse All / Expand All controls fold and restore both seasons.
    bulk = page.get_by_role("group", name="Bulk selection")
    bulk.get_by_role("button", name="Collapse All").click()
    expect(page.locator("#ep-s-1")).to_be_hidden()
    expect(page.locator("#ep-s-2")).to_be_hidden()
    expect(bar.get_by_role("status")).to_have_text("4 Selected")
    bulk.get_by_role("button", name="Expand All").click()
    expect(page.locator("#ep-s-1")).to_be_visible()
    expect(page.locator("#ep-s-2")).to_be_visible()


def test_choose_tracks_modal_filters_toggles_reset_cancel_and_a11y(downstream, tmp_path, screen: Page):
    server = open_episodes(downstream, tmp_path, screen, multi_season=True)
    server.downloader.tracks_payload_by_source[("ATVP", ATVP_URL, "S01E03")] = RICH_TRACKS_S1
    server.downloader.tracks_payload_by_source[("ATVP", ATVP_URL, "S02E02")] = RICH_TRACKS_S2

    # Select S01E03 and S02E02 + type a filter before opening modal to verify cancel restores state.
    screen.locator('.tick[value="1003"]').check()
    screen.locator('.tick[value="2002"]').check()
    bar = screen.get_by_role("toolbar", name="Selection")
    expect(bar.get_by_role("status")).to_have_text("2 Selected")

    bar.get_by_role("button", name="Choose Tracks").click()
    dlg = screen.get_by_role("dialog", name="Choose Tracks")
    expect(dlg).to_be_visible()

    # Multi-season tabs and media tabs with live counts appear once probed.
    s_tabs = dlg.get_by_role("tablist", name="Seasons")
    expect(s_tabs.get_by_role("tab", name=re.compile(r"^Season 1"))).to_have_attribute("aria-selected", "true")
    expect(s_tabs.get_by_role("tab", name=re.compile(r"^Season 2"))).to_be_visible()

    m_tabs = dlg.get_by_role("tablist", name="Track type")
    expect(m_tabs.get_by_role("tab", name="Video 1/4")).to_be_visible()
    expect(m_tabs.get_by_role("tab", name="Audio 1/4")).to_be_visible()
    expect(m_tabs.get_by_role("tab", name="Subtitles 3/4")).to_be_visible()
    expect(m_tabs.get_by_role("tab", name="All 12")).to_be_visible()

    # Check accessibility of open modal at 390px and 1280px in light & dark mode.
    screen.wait_for_function(SETTLED)
    assert_accessible(screen)
    screen.emulate_media(color_scheme="dark")
    screen.wait_for_function(SETTLED)
    assert_accessible(screen)
    screen.emulate_media(color_scheme="light")

    # Filter inside Video tab narrows visible rows without dropping selection.
    trk_q = dlg.get_by_role("searchbox", name="Filter tracks")
    trk_q.fill("H.265")
    expect(dlg.locator('.trk-row input[value="v-4k-dv"]')).to_be_checked()
    expect(dlg.locator('.trk-row input[value="v-1080-avc-lo"]')).to_have_count(0)
    trk_q.fill("HDR10+")
    expect(dlg.locator(".trk-row")).to_have_count(1)
    dlg.locator('.trk-row input[value="v-1080-hdr10p"]').check()
    trk_q.fill("")
    expect(dlg.locator('.trk-row input[value="v-1080-hdr10p"]')).to_be_checked()
    expect(dlg.locator('.trk-row input[value="v-4k-dv"]')).not_to_be_checked()

    # Chapters disclosure toggles open and Include Chapters updates summary.
    ch_btn = dlg.get_by_role("button", name="Chapters (2)")
    ch_btn.click()
    expect(on_screen(dlg, "Cold Open")).to_be_visible()
    dlg.get_by_role("checkbox", name="Include Chapters").uncheck()

    # Switch to Season 2, edit it, switch back to Season 1: Season 1 edit is preserved.
    s_tabs.get_by_role("tab", name=re.compile(r"^Season 2")).click()
    expect(m_tabs.get_by_role("tab", name="Video 1/2")).to_be_visible()
    dlg.locator('.trk-row input[value="v2-720-avc"]').check()
    s_tabs.get_by_role("tab", name=re.compile(r"^Season 1")).click()
    expect(dlg.locator('.trk-row input[value="v-1080-hdr10p"]')).to_be_checked()

    # Clear All disables Start Download; Reset restores defaults and re-enables it.
    dlg.get_by_role("button", name="Clear All").click()
    expect(dlg.get_by_role("button", name="Start Download (2)")).to_be_disabled()
    dlg.get_by_role("button", name="Reset").click()
    expect(dlg.locator('.trk-row input[value="v-4k-dv"]')).to_be_checked()
    expect(dlg.get_by_role("button", name="Start Download (2)")).to_be_enabled()

    # Cancel closes modal and preserves All Episodes selection untouched.
    dlg.get_by_role("button", name="Cancel").click()
    expect(dlg).to_have_count(0)
    expect(bar.get_by_role("status")).to_have_text("2 Selected")
    expect(screen.locator('.tick[value="1003"]')).to_be_checked()
    expect(screen.locator('.tick[value="2002"]')).to_be_checked()


def test_choose_tracks_service_switch_and_end_to_end_download_options(downstream, tmp_path, page: Page):
    cfg = configured(tmp_path)
    cfg["series"][900001]["sources"] = [
        {"service": "ATVP", "title": ATVP_URL},
        {"service": "DSNP", "title": DSNP_URL},
    ]
    server = open_episodes(downstream, tmp_path, page, cfg, multi_season=True)
    server.downloader.titles_by_source[("DSNP", DSNP_URL)] = [
        {"type": "episode", "season": 2, "number": 1, "name": "Storm Watch 1", "series_title": "Harbor Lights"}
    ]
    server.downloader.tracks_payload_by_source[("ATVP", ATVP_URL)] = RICH_TRACKS_S1
    server.downloader.tracks_payload_by_source[("DSNP", DSNP_URL)] = DSNP_TRACKS

    # Pick S01E03 (missing) + S01E04 (missing) for Season 1, and S02E01 (on-disk) for Season 2.
    page.locator('.tick[value="1003"]').check()
    page.locator('.tick[value="1004"]').check()
    page.locator('.tick[value="2001"]').check()

    dl_requests: list[dict] = []
    dl_statuses: list[int] = []
    page.on("request", lambda r: r.url.endswith("/api/ui/download") and dl_requests.append(r.post_data_json))
    page.on("response", lambda r: r.url.endswith("/api/ui/download") and dl_statuses.append(r.status))

    page.get_by_role("toolbar", name="Selection").get_by_role("button", name="Choose Tracks").click()
    dlg = page.get_by_role("dialog", name="Choose Tracks")
    expect(dlg.get_by_role("tablist", name="Track type")).to_be_visible()

    # Season 1 (bulk=True, 2 eps): pick lower-bitrate 1080p AVC SDR -> expects --vbitrate-range "0-4725".
    dlg.locator('.trk-row input[value="v-1080-avc-lo"]').check()

    # Audio tab: uncheck Atmos and select AAC 2.0 + French DD+ -> --a-lang en-US,fr, --noatmos.
    dlg.get_by_role("tab", name=re.compile(r"^Audio\b")).click()
    track_filter = dlg.get_by_role("searchbox", name="Filter tracks")
    track_filter.fill("Dolby Digital+")
    expect(dlg.get_by_text("Dolby Digital+ Atmos", exact=True)).to_be_visible()
    expect(dlg.locator('.trk-row input[value="a-en-aac"]')).to_have_count(0)
    track_filter.fill("")
    dlg.locator('.trk-row input[value="a-en-atmos"]').uncheck()
    dlg.locator('.trk-row input[value="a-en-aac"]').check()
    dlg.locator('.trk-row input[value="a-fr-ddp"]').check()

    # Subtitles tab: select ONLY en-US SDH -> --s-lang en-US, --sdh-mode instead.
    dlg.get_by_role("tab", name=re.compile(r"^Subtitles\b")).click()
    dlg.get_by_role("button", name="Clear", exact=True).click()
    dlg.locator('.trk-row input[value="s-en-sdh"]').check()
    dlg.get_by_role("checkbox", name="Include Chapters").uncheck()

    # Season 2 (single episode, on disk): switch service to Disney+ and clear subtitles -> --no-subs: True.
    dlg.get_by_role("tab", name=re.compile(r"^Season 2")).click()
    with page.expect_response(re.compile(r"/api/series/900001/tracks$")):
        dlg.get_by_label("Service").select_option("DSNP")
    expect(dlg.get_by_role("tab", name="Video 1/1")).to_be_visible()
    dlg.get_by_role("tab", name=re.compile(r"^Subtitles\b")).click()
    dlg.get_by_role("button", name="Clear", exact=True).click()

    # Submit triggers replace confirmation because S02E01 is on disk!
    dlg.get_by_role("button", name="Start Download (3)").click()
    confirm = page.get_by_role("alertdialog", name="Download 3 Episodes?")
    expect(confirm).to_contain_text("Downloads S01E03 Episode 3, S01E04 Episode 4.")
    expect(confirm).to_contain_text("Replaces the file on disk of S02E01 Storm Watch 1.")
    confirm.get_by_role("button", name="Download").click()

    expect(page.locator("#live")).to_have_text("3 episodes queued")
    assert dl_statuses == [200, 200]
    assert len(dl_requests) == 2

    s1_req = next(r for r in dl_requests if r["episodeIds"] == [1003, 1004])
    assert s1_req["service"] == "ATVP"
    assert s1_req["bypass_ladder"] is True
    assert s1_req.get("replace") is not True
    assert s1_req["options"] == {
        "--quality": "1080",
        "--vcodec": "AVC",
        "--range": "SDR",
        "--vbitrate-range": "0-4725",
        "--a-lang": "fr,en-US",
        "--noatmos": True,
        "--acodec": "EC3,AAC",
        "--s-lang": "en-US",
        "--sdh-mode": "instead",
        "--no-chapters": True,
    }

    s2_req = next(r for r in dl_requests if r["episodeIds"] == [2001])
    assert s2_req["service"] == "DSNP"
    assert s2_req["bypass_ladder"] is True
    assert s2_req["replace"] is True
    assert s2_req["episodeFileIds"] == {"2001": 2501}
    assert s2_req["options"] == {
        "--quality": "1080",
        "--vcodec": "AVC",
        "--range": "SDR",
        "--a-lang": "ja",
        "--no-subs": True,
    }


def test_choose_tracks_single_episode_exact_bitrate_codec_channels_and_forced_subs_only(
    downstream, tmp_path, page: Page
):
    server = open_episodes(downstream, tmp_path, page)
    server.downloader.tracks_payload_by_source[("ATVP", ATVP_URL)] = RICH_TRACKS_S1

    page.locator('.tick[value="1003"]').check()
    dl_requests: list[dict] = []
    dl_statuses: list[int] = []
    page.on("request", lambda r: r.url.endswith("/api/ui/download") and dl_requests.append(r.post_data_json))
    page.on("response", lambda r: r.url.endswith("/api/ui/download") and dl_statuses.append(r.status))

    page.get_by_role("toolbar", name="Selection").get_by_role("button", name="Choose Tracks").click()
    dlg = page.get_by_role("dialog", name="Choose Tracks")
    expect(dlg.get_by_role("tablist", name="Track type")).to_be_visible()

    # Single episode lower-bitrate tier -> exact --vbitrate integer (not --vbitrate-range).
    dlg.locator('.trk-row input[value="v-1080-avc-lo"]').check()

    # Audio: select ONLY en-US AAC 2.0 -> --acodec AAC, --channels 2, --noatmos.
    dlg.get_by_role("tab", name=re.compile(r"^Audio\b")).click()
    dlg.locator('.trk-row input[value="a-en-atmos"]').uncheck()
    dlg.locator('.trk-row input[value="a-en-aac"]').check()

    # Subtitles: select ONLY en-US Forced -> --forced-subs-only + --forced-s-lang en-US.
    dlg.get_by_role("tab", name=re.compile(r"^Subtitles\b")).click()
    dlg.get_by_role("button", name="Clear", exact=True).click()
    dlg.locator('.trk-row input[value="s-en-forced"]').check()

    dlg.get_by_role("button", name="Start Download (1)").click()
    expect(page.locator("#live")).to_have_text("1 episode queued")
    assert dl_statuses == [200]
    assert len(dl_requests) == 1
    assert dl_requests[0]["bypass_ladder"] is True
    assert dl_requests[0]["options"] == {
        "--quality": "1080",
        "--vcodec": "AVC",
        "--range": "SDR",
        "--vbitrate": 4500,
        "--a-lang": "en-US",
        "--noatmos": True,
        "--acodec": "AAC",
        "--channels": 2,
        "--forced-subs-only": True,
        "--forced-s-lang": "en-US",
    }


def test_filtered_selection_never_touches_hidden_rows(downstream, tmp_path, page: Page):
    open_episodes(downstream, tmp_path, page, multi_season=True)
    bar = page.get_by_role("toolbar", name="Selection")
    bulk = page.get_by_role("group", name="Bulk selection")
    filters = page.get_by_role("group", name="Filter by status")
    search = page.get_by_role("searchbox", name="Filter episodes or enter range")

    # Activate Missing filter: S01E01, S01E02, S02E01 (on disk) are hidden; S01E03-E04, S02E02-E03 are visible.
    filters.get_by_role("button", name=re.compile(r"^Missing\b")).click()
    for hidden_id in (1001, 1002, 2001):
        expect(page.locator(f'[data-ep="{hidden_id}"]')).to_be_hidden()

    # Global Select All selects ONLY the 4 visible missing episodes.
    bulk.get_by_role("button", name="Select All").click()
    expect(bar.get_by_role("status")).to_have_text("4 Selected")
    expect(bar.locator("[data-spans]")).to_have_text("S01E03–E04, S02E02–E03")
    for hidden_id in (1001, 1002, 2001):
        expect(page.locator(f'.tick[value="{hidden_id}"]')).not_to_be_checked()

    # Global Invert flips ONLY visible missing rows -> 0 Selected, never ticks hidden on-disk rows.
    bulk.get_by_role("button", name="Invert").click()
    expect(bar.get_by_role("status")).to_have_text("Select Episodes")
    for hidden_id in (1001, 1002, 2001):
        expect(page.locator(f'.tick[value="{hidden_id}"]')).not_to_be_checked()

    # Per-season Select All selects ONLY the 2 missing episodes in Season 1.
    page.get_by_role("button", name="Select All, Season 1").click()
    expect(bar.get_by_role("status")).to_have_text("2 Selected")
    expect(bar.locator("[data-spans]")).to_have_text("S01E03–E04")
    expect(page.get_by_role("button", name="Deselect All, Season 1")).to_be_visible()
    expect(page.locator('.tick[value="1001"]')).not_to_be_checked()
    expect(page.locator('.tick[value="1002"]')).not_to_be_checked()

    # Shift-click across seasons (Season 2 is above Season 1 in DOM) skips hidden S01E01/S01E02 in between.
    bulk.get_by_role("button", name="Clear").click()
    page.locator('.tick[value="2002"]').click()
    page.locator('.tick[value="1004"]').click(modifiers=["Shift"])
    expect(bar.get_by_role("status")).to_have_text("4 Selected")
    for hidden_id in (1001, 1002, 2001):
        expect(page.locator(f'.tick[value="{hidden_id}"]')).not_to_be_checked()

    # Range expression S01 while Missing is active matches ONLY the 2 missing episodes in Season 1.
    bulk.get_by_role("button", name="Clear").click()
    search.fill("S01")
    apply_btn = page.locator("[data-apply-range]")
    expect(apply_btn).to_have_text("Select 2 matching")
    search.press("Enter")
    expect(bar.get_by_role("status")).to_have_text("2 Selected")
    expect(bar.locator("[data-spans]")).to_have_text("S01E03–E04")
    expect(page.locator('.tick[value="1001"]')).not_to_be_checked()
    expect(page.locator('.tick[value="1002"]')).not_to_be_checked()

    # Text filter + Select All selects only the visible text-matched episode.
    bulk.get_by_role("button", name="Clear").click()
    search.fill("Episode 3")
    expect(page.locator('[data-ep="1004"]')).to_be_hidden()
    bulk.get_by_role("button", name="Select All").click()
    expect(bar.get_by_role("status")).to_have_text("1 Selected")
    expect(bar.locator("[data-spans]")).to_have_text("S01E03")


def test_choose_tracks_keyboard_roving_tabs_and_space_preserve_focus(downstream, tmp_path, page: Page):
    server = open_episodes(downstream, tmp_path, page)
    server.downloader.tracks_payload_by_source[("ATVP", ATVP_URL)] = RICH_TRACKS_S1

    page.locator('.tick[value="1003"]').check()
    page.get_by_role("toolbar", name="Selection").get_by_role("button", name="Choose Tracks").click()
    dlg = page.get_by_role("dialog", name="Choose Tracks")
    m_tabs = dlg.get_by_role("tablist", name="Track type")
    expect(m_tabs).to_be_visible()

    tab_video = dlg.locator("#trk-mt-video")
    tab_audio = dlg.locator("#trk-mt-audio")
    tab_subs = dlg.locator("#trk-mt-subtitles")
    expect(tab_video).to_have_attribute("tabindex", "0")
    expect(tab_audio).to_have_attribute("tabindex", "-1")
    expect(tab_subs).to_have_attribute("tabindex", "-1")

    # ArrowRight twice moves across 3 tabs without dropping focus to BODY.
    tab_video.focus()
    page.keyboard.press("ArrowRight")
    expect(tab_audio).to_be_focused()
    expect(tab_audio).to_have_attribute("aria-selected", "true")
    expect(tab_audio).to_have_attribute("tabindex", "0")
    expect(tab_video).to_have_attribute("tabindex", "-1")

    page.keyboard.press("ArrowRight")
    expect(tab_subs).to_be_focused()
    expect(tab_subs).to_have_attribute("aria-selected", "true")
    expect(tab_subs).to_have_attribute("tabindex", "0")
    expect(tab_audio).to_have_attribute("tabindex", "-1")

    # ArrowLeft moves back to Audio tab and Space on an audio checkbox keeps focus on that checkbox.
    page.keyboard.press("ArrowLeft")
    expect(tab_audio).to_be_focused()
    cb = dlg.locator('.trk-row input[value="a-en-aac"]')
    cb.focus()
    page.keyboard.press("Space")
    expect(cb).to_be_checked()
    expect(cb).to_be_focused()
    page.keyboard.press("Space")
    expect(cb).not_to_be_checked()
    expect(cb).to_be_focused()


def test_choose_tracks_multi_codec_audio_lower_bitrate_and_hybrid_range(downstream, tmp_path, page: Page):
    cfg = configured(tmp_path)
    cfg["quality_ladders"] = [
        {
            "name": "Hybrid-4K",
            "steps": [{"codec": "HEVC", "range": "HYBRID", "min": 2160, "max": 2160}],
        }
    ]
    cfg["series"][900001]["ladder"] = "Hybrid-4K"
    server = open_episodes(downstream, tmp_path, page, cfg)
    server.downloader.tracks_payload_by_source[("ATVP", ATVP_URL)] = {
        "video": [
            {
                "id": "v-4k-dv",
                "height": 2160,
                "width": 3840,
                "codec": "HEVC",
                "range": "DV",
                "hdr10_base": True,
                "bitrate": 24000,
                "fps": 23.976,
            },
            {
                "id": "v-4k-hdr10",
                "height": 2160,
                "width": 3840,
                "codec": "HEVC",
                "range": "HDR10",
                "bitrate": 22000,
                "fps": 23.976,
            },
        ],
        "audio": [
            {
                "id": "a-en-ec3-hi",
                "language": "en-US",
                "codec": "EC3",
                "channels": "5.1",
                "atmos": False,
                "bitrate": 640,
                "is_original": True,
            },
            {
                "id": "a-en-ec3-lo",
                "language": "en-US",
                "codec": "EC3",
                "channels": "5.1",
                "atmos": False,
                "bitrate": 384,
                "is_original": True,
            },
            {
                "id": "a-en-aac",
                "language": "en-US",
                "codec": "AAC",
                "channels": "2.0",
                "atmos": False,
                "bitrate": 192,
                "is_original": True,
            },
        ],
        "subtitles": [{"id": "s-en-plain", "language": "en-US", "codec": "VTT"}],
        "chapters": [],
    }

    page.locator('.tick[value="1003"]').check()
    dl_requests: list[dict] = []
    page.on("request", lambda r: r.url.endswith("/api/ui/download") and dl_requests.append(r.post_data_json))

    # 1. Multi-codec audio (EC3 + AAC) + HYBRID default video -> sends --acodec EC3,AAC and --range HYBRID.
    page.get_by_role("toolbar", name="Selection").get_by_role("button", name="Choose Tracks").click()
    dlg = page.get_by_role("dialog", name="Choose Tracks")
    expect(dlg.get_by_role("tablist", name="Track type")).to_be_visible()
    expect(dlg.locator(".trk-row.on")).to_contain_text("Hybrid")
    dlg.get_by_role("tab", name=re.compile(r"^Audio\b")).click()
    dlg.locator('.trk-row input[value="a-en-aac"]').check()
    dlg.get_by_role("button", name="Start Download (1)").click()
    expect(page.locator("#live")).to_have_text("1 episode queued")
    assert len(dl_requests) == 1
    assert dl_requests[0]["options"]["--range"] == "HYBRID"
    assert dl_requests[0]["options"]["--acodec"] == "EC3,AAC"
    assert "--abitrate" not in dl_requests[0]["options"]

    # 2. Selecting strictly lower audio bitrate tier (384 vs 640 peer) emits --abitrate 384.
    page.locator('.tick[value="1004"]').check()
    page.get_by_role("toolbar", name="Selection").get_by_role("button", name="Choose Tracks").click()
    dlg2 = page.get_by_role("dialog", name="Choose Tracks")
    expect(dlg2.get_by_role("tablist", name="Track type")).to_be_visible()
    dlg2.get_by_role("tab", name=re.compile(r"^Audio\b")).click()
    dlg2.locator('.trk-row input[value="a-en-ec3-hi"]').uncheck()
    dlg2.locator('.trk-row input[value="a-en-ec3-lo"]').check()
    dlg2.get_by_role("button", name="Start Download (1)").click()
    expect(page.locator("#live")).to_have_text("1 episode queued")
    assert len(dl_requests) == 2
    assert dl_requests[1]["options"]["--acodec"] == "EC3"
    assert dl_requests[1]["options"]["--abitrate"] == 384


def test_choose_tracks_capped_hybrid_single_episode_uses_vbitrate_range(downstream, tmp_path, page: Page):
    cfg = configured(tmp_path)
    cfg["quality_ladders"] = [
        {
            "name": "Capped-Hybrid",
            "steps": [{"min": 2160, "max": 2160, "codec": "HEVC", "range": "HYBRID", "max_kbps": 15000}],
        }
    ]
    cfg["series"][900001]["ladder"] = "Capped-Hybrid"
    server = open_episodes(downstream, tmp_path, page, cfg)
    server.downloader.tracks_payload_by_source[("ATVP", ATVP_URL)] = {
        "video": [
            {"id": "v-dv-hi", "height": 2160, "width": 3840, "codec": "HEVC", "range": "DV", "bitrate": 24000},
            {"id": "v-dv-lo", "height": 2160, "width": 3840, "codec": "HEVC", "range": "DV", "bitrate": 12000},
            {"id": "v-hdr-hi", "height": 2160, "width": 3840, "codec": "HEVC", "range": "HDR10", "bitrate": 22000},
            {"id": "v-hdr-lo", "height": 2160, "width": 3840, "codec": "HEVC", "range": "HDR10", "bitrate": 14000},
        ],
        "audio": [{"id": "a-en", "language": "en-US", "codec": "EC3", "channels": "5.1", "bitrate": 640}],
        "subtitles": [{"id": "s-en", "language": "en-US", "codec": "VTT"}],
        "chapters": [],
    }
    dl_requests: list[dict] = []
    page.on("request", lambda r: r.url.endswith("/api/ui/download") and dl_requests.append(r.post_data_json))

    page.locator('.tick[value="1003"]').check()
    page.get_by_role("toolbar", name="Selection").get_by_role("button", name="Choose Tracks").click()
    dlg = page.get_by_role("dialog", name="Choose Tracks")
    expect(dlg.locator(".trk-row.on")).to_contain_text("Hybrid")
    dlg.get_by_role("button", name="Start Download (1)").click()
    expect(page.locator("#live")).to_have_text("1 episode queued")
    assert len(dl_requests) == 1
    assert dl_requests[0]["options"]["--range"] == "HYBRID"
    assert "--vbitrate" not in dl_requests[0]["options"]
    assert dl_requests[0]["options"]["--vbitrate-range"] == "0-15000"


def test_choose_tracks_merges_multi_season_plans_with_identical_options(downstream, tmp_path, page: Page):
    server = open_episodes(downstream, tmp_path, page, multi_season=True)
    server.downloader.tracks_payload_by_source[("ATVP", ATVP_URL)] = RICH_TRACKS_S1

    for ep_id in (1003, 1004, 2002, 2003):
        page.locator(f'.tick[value="{ep_id}"]').check()

    tracks_requests: list[dict] = []
    dl_requests: list[dict] = []
    page.on(
        "request",
        lambda r: (
            tracks_requests.append(r.post_data_json)
            if r.url.endswith("/api/series/900001/tracks")
            else dl_requests.append(r.post_data_json)
            if r.url.endswith("/api/ui/download")
            else None
        ),
    )

    page.get_by_role("toolbar", name="Selection").get_by_role("button", name="Choose Tracks").click()
    dlg = page.get_by_role("dialog", name="Choose Tracks")
    expect(dlg.get_by_role("tablist", name="Track type")).to_be_visible()
    expect(dlg.get_by_role("button", name="Start Download (4)")).to_be_enabled()
    assert tracks_requests[-1]["episodeIds"] == {"1": [1003, 1004], "2": [2002, 2003]}

    dlg.get_by_role("button", name="Start Download (4)").click()
    expect(page.locator("#live")).to_have_text("4 episodes queued")
    assert len(dl_requests) == 1
    assert dl_requests[0]["episodeIds"] == [1003, 1004, 2002, 2003]
    assert dl_requests[0]["service"] == "ATVP"
    assert dl_requests[0]["bypass_ladder"] is True


def test_review_fixes_range_exclusion_order_cropped_bulk_quality_audio_radio_and_empty_refresh(
    downstream, tmp_path, page: Page
):
    server = open_episodes(downstream, tmp_path, page)
    server.downloader.tracks_payload_by_source[("ATVP", ATVP_URL)] = {
        "video": [
            {"id": "v-crop-1080", "height": 960, "width": 1920, "codec": "HEVC", "range": "SDR", "bitrate": 7000},
        ],
        "audio": [
            {
                "id": "a-en-51",
                "language": "en-US",
                "codec": "EC3",
                "channels": "5.1",
                "bitrate": 640,
                "is_original": True,
            },
            {
                "id": "a-en-20",
                "language": "en-US",
                "codec": "EC3",
                "channels": "2.0",
                "bitrate": 256,
                "is_original": True,
            },
            {
                "id": "a-en-aac",
                "language": "en-US",
                "codec": "AAC",
                "channels": "2.0",
                "bitrate": 192,
                "is_original": True,
            },
        ],
        "subtitles": [{"id": "s-en", "language": "en-US", "codec": "VTT"}],
        "chapters": [],
    }

    # 1. Exclusion placed before overlapping inclusion still excludes S01E03 (-S01E03,S01).
    search = page.get_by_role("searchbox", name="Filter episodes or enter range")
    search.fill("-S01E03,S01")
    apply_btn = page.locator("[data-apply-range]")
    expect(apply_btn).to_have_text("Select 3 matching")
    apply_btn.click()
    expect(page.locator('.tick[value="1003"]')).not_to_be_checked()
    expect(page.locator('.tick[value="1004"]')).to_be_checked()

    # 2. Bulk Choose Tracks uses eq_height (1080) for cropped 1920x960 and enforces single-select per audio (lang, codec, AD).
    dl_requests: list[dict] = []
    page.on("request", lambda r: r.url.endswith("/api/ui/download") and dl_requests.append(r.post_data_json))
    page.get_by_role("toolbar", name="Selection").get_by_role("button", name="Choose Tracks").click()
    dlg = page.get_by_role("dialog", name="Choose Tracks")
    expect(dlg.get_by_role("tablist", name="Track type")).to_be_visible()
    dlg.get_by_role("tab", name=re.compile(r"^Audio\b")).click()
    expect(dlg.locator('.trk-row input[value="a-en-51"]')).to_be_checked()
    # Checking 2.0 EC3 replaces 5.1 EC3 (same language/codec/descriptive group), while AAC stays multi-selectable.
    dlg.locator('.trk-row input[value="a-en-20"]').check()
    expect(dlg.locator('.trk-row input[value="a-en-20"]')).to_be_checked()
    expect(dlg.locator('.trk-row input[value="a-en-51"]')).not_to_be_checked()
    dlg.locator('.trk-row input[value="a-en-aac"]').check()
    expect(dlg.locator('.trk-row input[value="a-en-20"]')).to_be_checked()
    expect(dlg.locator('.trk-row input[value="a-en-aac"]')).to_be_checked()

    dlg.get_by_role("button", name="Start Download (3)").click()
    confirm = page.get_by_role("alertdialog")
    expect(confirm).to_be_visible()
    confirm.get_by_role("button", name="Download").click()
    expect(page.locator("#live")).to_have_text("3 episodes queued")
    assert len(dl_requests) == 2
    for req in dl_requests:
        assert req["options"]["--quality"] == "1080"
        assert req["options"]["--acodec"] == "EC3,AAC"
        assert req["options"]["--channels"] == 2

    # 3. Refreshing to an empty episode list (triggered when an active run finishes) clears old rows and selection state.
    page.locator('.tick[value="1003"]').check()
    expect(page.get_by_role("toolbar", name="Selection").get_by_role("status")).to_have_text("1 Selected")
    page.route(re.compile(r"/api/series/1/episodes$"), lambda route: route.fulfill(status=200, json=[]))
    for job_id in list(server.downloader.jobs):
        server.downloader._cancel_job(job_id)
    expect(page.get_by_role("main").get_by_text("No Episodes in Sonarr")).to_be_visible()
    expect(page.locator('[data-ep="1003"]')).to_have_count(0)
    expect(page.get_by_role("toolbar", name="Selection").get_by_role("status")).to_have_text("Select Episodes")
    expect(page.get_by_role("toolbar", name="Selection").get_by_role("button", name="Download")).to_be_disabled()


def test_choose_tracks_error_alert_and_try_again_recovers(downstream, tmp_path, page: Page):
    server = open_episodes(downstream, tmp_path, page)
    server.downloader.tracks_payload_by_source[("ATVP", ATVP_URL)] = {"error": "Track probe timed out"}

    page.locator('.tick[value="1003"]').check()
    page.get_by_role("toolbar", name="Selection").get_by_role("button", name="Choose Tracks").click()
    dlg = page.get_by_role("dialog", name="Choose Tracks")
    expect(dlg.get_by_role("alert")).to_contain_text("Track probe timed out")
    expect(dlg.get_by_role("button", name="Start Download (1)")).to_be_disabled()

    server.downloader.tracks_payload_by_source[("ATVP", ATVP_URL)] = RICH_TRACKS_S1
    dlg.get_by_role("button", name="Try Again").click()
    expect(dlg.get_by_role("tablist", name="Track type")).to_be_visible()
    expect(dlg.get_by_role("button", name="Start Download (1)")).to_be_enabled()
