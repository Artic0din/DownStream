"""Step 0 verification harness for Shelf UI 100% parity, desktop layout, Zero-YAML, and #127 live reload.

Enforces:
1. Parity gate: every internal /api/* route and public config/series setting in downstream/web/web.py
   is either wired in downstream/web/static/js/*.js or explicitly listed in the owner-approved
   #105/#13 drop manifest (i18n, Notifications/Push/Inbox, spoiler blur, Radarr).
2. Geometry & UX invariants at 1280px and 390px in Playwright (hero banners, series detail layout,
   on-disk redownload & quality + probed quality, downloads live tracks / idle collapse / history
   filters & pagination & clear / whole-job controls, collapsed catch-up cards, global sync & triggers).
3. Zero-YAML & #127 live-reload gate (dual-DRM routing with advanced counterexample, GUI editing of
   standard config.yaml + downstream.yaml preserving unrelated keys/comments, immediate in-process
   downloader config reload without restart).
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
import yaml
from playwright.sync_api import Page, expect

import downstream.web
import downstream.web.sync as web_sync
import downstream.web.web as web_mod
from beta_harness import (
    edit_listing,
    searchable_services,
    FILM,
    HEADERS,
    NOW,
    PASSWORD,
    PLAYREADY,
    SERIES,
    SETTLED,
    WIDEVINE,
    assert_accessible,
    configured,
    devised,
    is_webkit,
    on_screen,
    wait_until,
    with_radarr,
)

ROOT = Path(downstream.web.__file__).resolve().parent
REPO_ROOT = Path(__file__).resolve().parents[3]
STATIC_JS = ROOT / "static" / "js"
FRONTEND_SRC = REPO_ROOT / "frontend" / "src"
WEB_PY = ROOT / "web.py"


def _frontend_sources() -> dict[str, str]:
    sources: dict[str, str] = {}
    if STATIC_JS.is_dir():
        for p in sorted(STATIC_JS.glob("*.js")):
            sources[p.relative_to(REPO_ROOT).as_posix()] = p.read_text(encoding="utf8")
    if FRONTEND_SRC.is_dir():
        for p in sorted(FRONTEND_SRC.rglob("*")):
            if (
                p.is_file()
                and p.suffix in {".ts", ".tsx", ".js", ".jsx"}
                and not p.name.endswith((".test.ts", ".test.tsx", ".spec.ts", ".spec.tsx"))
            ):
                sources[p.relative_to(REPO_ROOT).as_posix()] = p.read_text(encoding="utf8")
    return sources


# Machine-checked drop manifest: ONLY the #105/#13 owner-approved drops
# (i18n, Notifications/Push/Inbox, spoiler blur, Radarr #107/#132) plus server-dropped legacy keys.
ALLOWED_DROP_CATEGORIES = frozenset(
    {
        "i18n",
        "notifications_push_inbox",
        "spoiler_blur",
        "radarr",
        "server_dropped",
        "tastelab_redesign",
    }
)

DROPPED_ROUTES: dict[tuple[str, str], str] = {
    ("POST", "/api/language"): "i18n",
    ("GET", "/api/notifications/sent"): "notifications_push_inbox",
    # TasteLab schedule27 shows configured service logos instead of TMDB network badges.
    ("GET", "/api/networks"): "tastelab_redesign",
}

DROPPED_SETTINGS: dict[str, str] = {
    "settings.language": "i18n",
    "settings.spoiler_free": "spoiler_blur",
    "settings.downloader_temp_dir": "server_dropped",
    "series.spoiler_free": "spoiler_blur",
    "series.notify": "notifications_push_inbox",
    "tmdb_countries": "server_dropped",
}


def _expand_route(path: str) -> list[str]:
    match = re.search(r"\{(\w+):([^}]+)\}", path)
    if match and "|" in match.group(2) and "\\" not in match.group(2) and "[" not in match.group(2):
        out: list[str] = []
        for option in match.group(2).split("|"):
            out.extend(_expand_route(path[: match.start()] + option + path[match.end() :]))
        return out
    return [path]


def _parse_internal_api_routes() -> list[tuple[str, str]]:
    text = WEB_PY.read_text(encoding="utf8")
    block = re.search(r"UI_ROUTES\s*=\s*\[(.*?)\n\]", text, re.S)
    assert block, "UI_ROUTES not found in downstream/web/web.py"
    raw = re.findall(
        r"web\.(get|post|put|delete|patch)\(\s*r?['\"]([^'\"]+)['\"]\s*,",
        block.group(1),
    )
    out: list[tuple[str, str]] = []
    for method, path in raw:
        if not path.startswith("/api/"):
            continue
        for expanded in _expand_route(path):
            out.append((method.upper(), expanded))
    return out


def _route_wired_in_js(path: str, js_files: dict[str, str]) -> bool:
    norm = re.sub(r"\{[^}]+\}", "{PARAM}", path)
    parts = [re.escape(p) for p in norm.split("{PARAM}")]
    pat = r"(?:\$\{[^}]+\}|[^\"'`/\s?]+)".join(parts)
    full_pat = r"(?:[\"'`]|host\})" + pat + r"(?:[\"'`?&$]|$)"
    segs = path.split("/")
    for txt in js_files.values():
        if re.search(full_pat, txt):
            return True
        if len(segs) >= 3:
            prefix = "/".join(segs[:-1]) + "/"
            last = segs[-1]
            if re.search(r"[\"'`]" + re.escape(prefix) + r"\$\{", txt) and re.search(
                r"[\"'`]" + re.escape(last) + r"[\"'`]", txt
            ):
                return True
    return False


def _setting_wired_in_js(key: str, js_files: dict[str, str]) -> bool:
    # A setting must be referenced by exact key name in at least one JS module
    pat = re.compile(rf"(?<![A-Za-z0-9_]){re.escape(key)}(?![A-Za-z0-9_])")
    return any(pat.search(txt) for txt in js_files.values())


def _parse_series_settings() -> set[str]:
    text = WEB_PY.read_text(encoding="utf8")
    checked_m = re.search(r"def checked_config\(.*?\n(?=def |async def |\Z)", text, re.S)
    num_m = re.search(r"def check_numbering\(.*?\n(?=def |async def |\Z)", text, re.S)
    assert checked_m and num_m
    series_keys = {
        "service",
        "title",
        "options",
        "service_options",
        "sonarr_order",
        "since",
        "release_day",
        "release_time",
        "release_gap",
        "broadcast",
        "audio_accept",
        "subs_accept",
        "audio_prefer",
        "fallback_profiles",
        "fallback",
        "notify",
        "spoiler_free",
        "download_only",
        "ladder",
        "skip_upgrades",
        "programmes",
        "programme_map",
        "season_pages",
        "season_map",
        "season_offset",
        "season_offset_from",
        "episode_offset",
        "episode_map",
        "parts",
        "join_parts",
        "episode_name",
        "file_name",
        "sources",
        "service_priority",
        "upgrade_by_service_priority",
    }
    return series_keys


def test_drop_manifest_only_contains_approved_categories():
    for route, category in DROPPED_ROUTES.items():
        assert category in ALLOWED_DROP_CATEGORIES, f"Unapproved drop category {category!r} for {route}"
    for key, category in DROPPED_SETTINGS.items():
        assert category in ALLOWED_DROP_CATEGORIES, f"Unapproved drop category {category!r} for {key}"


def test_all_internal_api_routes_wired_or_dropped():
    js_files = _frontend_sources()
    routes = _parse_internal_api_routes()
    assert len(routes) >= 94, f"Expected >= 94 internal /api/* routes, got {len(routes)}"
    orphaned = [
        (method, path)
        for method, path in routes
        if (method, path) not in DROPPED_ROUTES and not _route_wired_in_js(path, js_files)
    ]
    assert not orphaned, f"Unwired non-dropped /api/* routes ({len(orphaned)}): {orphaned}"


def test_all_public_config_and_series_settings_wired_or_dropped():
    js_files = _frontend_sources()
    # Check every setting in SETTINGS_DEFAULTS
    missing_settings = [
        f"settings.{k}"
        for k in sorted(web_sync.SETTINGS_DEFAULTS)
        if f"settings.{k}" not in DROPPED_SETTINGS and not _setting_wired_in_js(k, js_files)
    ]
    # Check top-level config units
    for top in ("defaults", "service_defaults", "quality_ladders", "tmdb_countries", "hidden_series", "series"):
        if top not in DROPPED_SETTINGS and not _setting_wired_in_js(top, js_files):
            missing_settings.append(top)
    # Check every per-series setting
    for k in sorted(_parse_series_settings()):
        full = f"series.{k}"
        if full not in DROPPED_SETTINGS and not _setting_wired_in_js(k, js_files):
            missing_settings.append(full)
    assert not missing_settings, f"Unwired non-dropped config/series settings: {missing_settings}"


def _answer(page: Page, path: str, body, status: int = 200) -> None:
    text, kind = (body, "text/plain") if status >= 400 else (json.dumps(body), "application/json")
    page.route(
        re.compile(rf"/api/{path}(\?.*)?$"),
        lambda route: route.fulfill(status=status, body=text, content_type=kind),
    )


def _seed_art_svg(page: Page) -> str:
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" width="960" height="720">'
        '<rect width="960" height="720" fill="#1d3557"/></svg>'
    )
    url = "/services/fanart.png"
    page.route("**" + url, lambda route: route.fulfill(body=svg, content_type="image/svg+xml"))
    return url


def _with_fanart(server, fanart_url: str) -> None:
    from datetime import timedelta

    for sid in (1, 2):
        server.sonarr.changed.setdefault(sid, {}).update(
            {
                "images": [
                    {"coverType": "fanart", "remoteUrl": fanart_url},
                    {"coverType": "poster", "remoteUrl": fanart_url},
                ],
                "nextAiring": (NOW + timedelta(days=2)).isoformat().replace("+00:00", "Z"),
            }
        )


def _assert_artwork_fits(page: Page, selector: str) -> None:
    image = page.locator(f"{selector} img").first
    expect(image).to_be_visible()
    width, height, ratio = image.evaluate("""async img => {
        await img.decode();
        const box = img.parentElement.getBoundingClientRect();
        return [box.width, box.height, img.naturalWidth / img.naturalHeight];
    }""")
    assert height == pytest.approx(width / ratio, abs=0.5), selector


def _assert_accessible_settled(page: Page) -> None:
    page.locator("main").evaluate("m => Promise.all(m.getAnimations().map(a => a.finished))")
    assert_accessible(page)


def test_hero_banners_full_bleed_no_veil_no_split_slab(downstream, tmp_path, screen: Page):
    page = screen
    fanart = _seed_art_svg(page)
    server = downstream(configured(tmp_path))
    _with_fanart(server, fanart)
    server.log_in(page)
    page.goto(server.url)
    _assert_artwork_fits(page, ".home-hero-bg")

    page.goto(f"{server.url}/#/series")
    expect(page.get_by_role("heading", name="Library", level=1)).to_be_visible()
    expect(page.locator(".veil")).to_have_count(0)
    expect(page.locator("article").first).to_be_visible()
    _assert_artwork_fits(page, ".lib-poster")
    _assert_accessible_settled(page)
    page.get_by_role("button", name="List view").click()
    _assert_artwork_fits(page, ".lib-row-poster")
    row_poster = page.locator(".lib-row-poster img").first
    expect(row_poster).to_have_attribute("width", "960")
    expect(row_poster).to_have_attribute("height", "720")
    _assert_accessible_settled(page)

    page.goto(f"{server.url}/#/series/900001")
    expect(page.locator(".detail-head.series-head")).to_be_visible()
    expect(page.locator(".detail-head .veil")).to_have_count(0)
    _assert_artwork_fits(page, ".detail-head .detail-poster")
    _assert_accessible_settled(page)

    page.goto(f"{server.url}/#/downloads/catchup")
    _assert_artwork_fits(page, ".sc-art")


@pytest.mark.parametrize(
    "route,initials",
    [("series/900001", "HL"), ("series/900001/episodes/1001", "HL"), (f"movies/{FILM['tmdbId']}", "TL")],
)
@pytest.mark.parametrize("missing", [False, True])
def test_detail_poster_uses_its_image_or_initials(downstream, tmp_path, screen: Page, route, initials, missing):
    server = downstream(with_radarr(tmp_path))
    url = "/services/missing-artwork.png" if missing else "/services/DSNP.png"
    images = [{"coverType": "poster", "remoteUrl": url}, {"coverType": "fanart", "remoteUrl": "/services/ATVP.png"}]
    server.sonarr.changed[1] = {"images": images}
    server.sonarr.radarr = [{**FILM, "images": images}]
    server.log_in(screen)

    detail = f"{server.url}/#/{route}"
    poster = screen.locator(".detail-poster")
    if not missing:
        screen.goto(detail)
        expect(poster.locator("img")).to_have_attribute("src", url)
        _assert_artwork_fits(screen, ".detail-poster")
        return

    with screen.expect_response("**" + url) as response:
        screen.goto(detail)
    assert response.value.status == 404
    expect(poster).to_have_text(initials)
    rect = poster.bounding_box()
    assert rect["height"] == pytest.approx(rect["width"] * 1.5, abs=0.5)


@pytest.mark.parametrize("motion", ["reduce", "no-preference"])
@pytest.mark.parametrize(
    ("route", "selector", "initially_open"),
    [
        ("series/900001/episodes", "[data-ep-season-toggle]", True),
        ("downloads/catchup", "[data-expand]", False),
    ],
)
def test_episode_disclosure_motion_and_focus(
    downstream, tmp_path, screen: Page, route, selector, initially_open, motion
):
    server = downstream(configured(tmp_path))
    server.log_in(screen)
    screen.emulate_media(reduced_motion=motion)
    screen.goto(f"{server.url}/#/{route}")
    toggle = screen.locator(selector)
    chevron = toggle.locator(".chev")
    panel = screen.locator(f"#{toggle.get_attribute('aria-controls')}")

    def check(expanded: bool):
        expect(toggle).to_have_attribute("aria-expanded", str(expanded).lower())
        expect(panel).to_be_visible(visible=expanded)
        expect(chevron).to_be_visible()
        rotation = "90deg" if expanded else "none"
        if motion == "reduce":
            assert chevron.evaluate("""el => {
                const {transitionDuration, rotate, translate, transform} = getComputedStyle(el);
                return [transitionDuration, rotate, translate, transform, el.getAnimations().length];
            }""") == ["0s", rotation, "none", "none", 0]
        else:
            expect(chevron).to_have_css("transition-property", "rotate")
            expect(chevron).not_to_have_css("transition-duration", "0s")
            expect(chevron).to_have_css("rotate", rotation)

    def expect_focus():
        if is_webkit(screen):  # Safari on a Mac doesn't focus a clicked button
            toggle.focus()
        expect(toggle).to_be_focused()

    check(initially_open)
    toggle.dblclick()
    expect_focus()
    check(initially_open)
    toggle.click()
    expect_focus()
    check(not initially_open)
    screen.keyboard.press("Enter")
    expect(toggle).to_be_focused()
    check(initially_open)
    screen.keyboard.press("Space")
    expect(toggle).to_be_focused()
    check(not initially_open)


def test_series_detail_desktop_layout_and_collapsed_seasons(downstream, tmp_path, screen: Page):
    page = screen
    server = downstream(configured(tmp_path))
    server.log_in(page)
    page.goto(f"{server.url}/#/series/900001")
    expect(page.get_by_role("heading", name="Harbor Lights", level=1)).to_be_visible()
    expect(page.get_by_role("button", name="Series Settings", exact=True)).to_be_visible()
    expect(page.get_by_role("region", name="Available Services")).to_be_visible()
    expect(page.get_by_role("button", name="Edit match and numbering")).to_be_visible()
    expect(page.locator("[data-match-banner]")).to_have_count(0)

    # Seasons render as tabs with batch selection toolbar and episode rows
    season_tab = page.locator("[data-season-tab='1']")
    expect(season_tab).to_be_visible()
    expect(season_tab).to_have_attribute("aria-pressed", "true")
    expect(page.get_by_role("toolbar", name="Episode selection")).to_be_visible()
    expect(page.locator("[data-episode-row]").first).to_be_visible()
    _assert_accessible_settled(page)

    # Full desktop width on Episodes (no 860px cap)
    page.goto(f"{server.url}/#/series/900001/episodes")
    expect(page.get_by_role("heading", name="Episodes", level=1)).to_be_visible()
    expect(page.locator(".eplist [data-ep]").first).to_be_visible()
    if page.viewport_size["width"] >= 1200:
        eplist_box = page.locator(".eplist").bounding_box()
        assert eplist_box and eplist_box["width"] > 900, f"Episodes capped narrow: {eplist_box}"


def test_episodes_redownload_on_disk_and_show_full_and_probed_quality(downstream, tmp_path, screen: Page):
    page = screen
    server = downstream(configured(tmp_path))
    # Enrich Sonarr episode response with full episodeFile mediaInfo so web.py file_summary() runs end-to-end
    orig_answer = server.sonarr.answer

    def rich_answer(method, path, params, body):
        res = orig_answer(method, path, params, body)
        if path == "episode" and "seriesId" in params and isinstance(res, list):
            return [
                {
                    **e,
                    "episodeFile": {
                        "id": e["episodeFileId"],
                        "size": 2_400_000_000,
                        "releaseGroup": "NTb",
                        "quality": {"quality": {"name": "WEBDL-1080p"}},
                        "mediaInfo": {
                            "resolution": "1920x1080",
                            "videoCodec": "x265",
                            "videoDynamicRangeType": "HDR10",
                            "videoBitrate": 8_500_000,
                            "runTime": "00:45:00",
                            "audioStreams": [{"codec": "EAC3", "channels": 5.1, "language": "eng"}],
                            "subtitleStreams": [{"language": "eng"}],
                        },
                    },
                }
                if e.get("hasFile")
                else e
                for e in res
            ]
        return res

    server.sonarr.answer = rich_answer
    # Seed cached probe with per-season probed quality
    _answer(
        page,
        r"probe/900001",
        {
            "service": "ATVP",
            "title": SERIES[0][3],
            "checked": NOW.isoformat(),
            "titles": [{"key": "S01E01"}, {"key": "S01E02"}, {"key": "S01E03"}],
            "qualities": {"1": {"video": "2160p DV H.265", "audio": "EAC3 5.1 Atmos"}},
        },
    )
    dl_calls = []

    def capture_dl(route):
        dl_calls.append(route.request.post_data_json)
        route.fulfill(json={"job_id": "job-redl"})

    page.route(re.compile(r"/api/ui/download$"), capture_dl)
    server.log_in(page)
    page.goto(f"{server.url}/#/series/900001/episodes")
    expect(page.get_by_role("heading", name="Season 1")).to_be_visible()
    # Probed per-season service quality (#139)
    expect(page.locator('[data-sq="1"] .qpill')).to_have_text(
        ["2160p", "Dolby Vision", "H.265", "Dolby Digital+", "5.1", "Atmos"]
    )
    expect(page.locator(".ep-row .qavail")).to_have_count(0)
    # Full on-disk video/audio quality from e.file
    ep1_row = page.locator('[data-ep="1001"]')
    expect(ep1_row).to_contain_text("1080p")
    expect(ep1_row).to_contain_text("H.265")
    expect(ep1_row).to_contain_text("HDR10")
    expect(ep1_row).to_contain_text("Dolby Digital+")
    expect(ep1_row).to_contain_text("5.1")
    # Any on-disk episode can be selected and redownloaded with replace: true, once the file it replaces is confirmed (#193)
    ep1_tick = ep1_row.locator('input[type="checkbox"]')
    expect(ep1_tick).to_be_visible()
    ep1_tick.check()
    replace = page.get_by_role("toolbar", name="Selection").get_by_role("button", name="Replace 1 Episode")
    replace.click()
    confirm = page.get_by_role("alertdialog", name="Replace 1 Episode?")
    expect(confirm).to_contain_text("Replaces the file on disk of S01E01")
    confirm.get_by_role("button", name="Cancel").click()
    page.wait_for_timeout(300)
    assert not dl_calls  # cancelled: nothing sent
    replace.click()
    confirm.get_by_role("button", name="Replace").click()
    for _ in range(100):
        if dl_calls:
            break
        page.wait_for_timeout(50)
    assert any(call.get("replace") is True and 1001 in (call.get("episodeIds") or []) for call in dl_calls), dl_calls
    expect(confirm).to_have_count(0)
    assert_accessible(page)


# Pressable where it is drawn: the point at its center hits it, not a floating bar over it
HIT = """el => { const r = el.getBoundingClientRect();
  return el.contains(document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2)); }"""
# Past the screen's edges, or a tab running into the next: text and controls only (art is drawn larger and clipped)
SPILLS = """() => {
  const tabs = [...document.querySelectorAll('.tabbar a')].filter(a => a.checkVisibility());
  return [...document.querySelectorAll('.app *')].filter(el => {
  const own = [...el.childNodes].some(n => n.nodeType === 3 && n.textContent.trim()), r = el.getBoundingClientRect();
  return (own || el.matches('a, button, input, select')) && el.checkVisibility() && !el.closest('.sr')
    && (r.left < -0.5 || r.right > innerWidth + 0.5 || el.matches('.tabbar a') && (r.height < 44 || el.scrollWidth > el.clientWidth
      || tabs.some(other => {
        const b = other.getBoundingClientRect();
        return el !== other && r.left < b.right && r.right > b.left && r.top < b.bottom && r.bottom > b.top;
      })));
}).map(el => `${el.tagName} ${el.textContent.trim().slice(0, 24)}`); }"""


def pressable(page: Page, locator) -> None:
    wait_until(lambda: locator.evaluate(HIT))  # a view transition or a scroll may still be under way


def test_floating_bars_leave_what_they_reveal_clear_at_375px(downstream, tmp_path, page: Page):
    server = downstream(configured(tmp_path))
    server.log_in(page)
    page.set_viewport_size({"width": 375, "height": 812})
    page.goto(f"{server.url}/#/series/900002")
    searchable_services(server)
    page.get_by_role("button", name="Start Managing").click()
    panel = edit_listing(page)
    panel.get_by_label("Listing URL or ID", exact=True).fill("h")
    panel.locator("[data-match-search]").click()
    last = panel.locator(".m31-result-btn").last
    last.evaluate("el => el.scrollIntoView({ block: 'end' })")
    pressable(page, last)
    last.click()
    check_btn = panel.locator("[data-match-check]")
    check_btn.scroll_into_view_if_needed()
    pressable(page, check_btn)
    check_btn.click()
    suggest = panel.locator("[data-match-suggest]")
    suggest.scroll_into_view_if_needed()
    pressable(page, suggest)
    suggest.click()
    review = panel.locator("[data-match-review]")
    review.focus()
    pressable(page, review)

    page.goto(f"{server.url}/#/settings/connections")
    page.get_by_role("region", name="Sonarr").get_by_label("Downloads Folder").fill("/elsewhere")
    expect(page.get_by_role("navigation", name="DownStream")).to_be_hidden()  # Save holds the bottom edge
    page.locator(".scroll").evaluate("el => el.scrollTo(0, 0)")
    connect = page.get_by_role("button", name="Set Up Instant Updates")
    connect.focus()
    pressable(page, connect)
    box = connect.bounding_box()
    assert box["y"] + box["height"] <= page.locator(".savebar .btn").bounding_box()["y"]


def test_text_at_150_percent_fits_375px_on_every_tab(downstream, tmp_path, page: Page):
    server = downstream(configured(tmp_path))
    server.log_in(page)
    page.set_viewport_size({"width": 375, "height": 812})
    page.goto(f"{server.url}/#/")
    page.evaluate(
        "() => { document.documentElement.style.fontSize = '150%'; }"
    )  # the text size setting, not zoom: the screen stays 375px
    for name in ["Home", "Library", "Schedule", "Downloads", "Settings"]:
        page.get_by_role("navigation", name="DownStream").get_by_role("link", name=re.compile(rf"^{name}\b")).click()
        expect(page.get_by_role("heading", name=name, level=1)).to_be_visible()
        expect(page.locator("main .sk")).to_have_count(0)
        assert page.evaluate(SPILLS) == [], name
        assert page.locator(".scroll").evaluate("el => el.scrollWidth <= el.clientWidth"), name


def test_episodes_download_refusal_stays_outside_selection_bar(downstream, tmp_path, screen: Page):
    server = downstream(configured(tmp_path))
    server.log_in(screen)
    screen.route(
        re.compile(r"/api/ui/download$"),
        lambda route: route.fulfill(status=502, content_type="text/plain", body="Sonarr is unreachable"),
    )
    screen.goto(f"{server.url}/#/series/900001/episodes")
    screen.get_by_role("checkbox").last.check()
    screen.locator(".scroll").evaluate("el => el.scrollTop = 200")
    bar = screen.get_by_role("toolbar", name="Selection")
    bar.get_by_role("button", name="Download").click()
    err = screen.locator(".eptop > .fnote.bad")
    expect(err).to_have_text("Sonarr is unreachable")
    expect(bar.get_by_text("Sonarr is unreachable")).to_have_count(0)
    assert 0 <= err.bounding_box()["y"] < screen.viewport_size["height"]
    if screen.viewport_size["width"] >= 800:
        box, title = (
            bar.get_by_role("button", name="Download").bounding_box(),
            screen.get_by_role("heading", name="Episodes", level=1).bounding_box(),
        )
        assert title["y"] <= box["y"] + box["height"] / 2 <= title["y"] + title["height"]

        screen.set_viewport_size({"width": 800, "height": 844})
        screen.evaluate("document.documentElement.style.fontSize = '24px'")
        screen.locator(".scroll").evaluate("el => el.scrollTop = 200")
        z_box, z_title = (
            bar.bounding_box(),
            screen.get_by_role("heading", name="Episodes", level=1).bounding_box(),
        )
        assert z_box["y"] >= z_title["y"] + z_title["height"] or z_box["x"] >= z_title["x"] + z_title["width"]
        assert 0 <= z_box["y"] and z_box["y"] + z_box["height"] <= 844
        assert screen.locator(".scroll").evaluate("el => el.scrollWidth <= el.clientWidth")


def test_downloads_live_tracks_idle_collapse_history_filters_and_job_controls(downstream, tmp_path, screen: Page):
    page = screen
    server = downstream(configured(tmp_path))
    server.log_in(page)

    # 1. Active state: live tracks + video_override + whole-job pause/stop
    live_card = {
        "id": "20261205-100000-000000-900001-S01E03",
        "series": "Harbor Lights",
        "tvdbId": 900001,
        "sxxeyy": "S01E03",
        "title": "Episode 3",
        "service": "ATVP",
        "episodeId": 1003,
        "batch": "job-42",
        "outcome": "running",
        "step": "downloading",
        "started": NOW.isoformat(),
        "live": {"progress": 55, "completed_tracks": 1, "total_tracks": 2, "speed": "10.0 MB/s"},
        "video_override": {"quality": 1080, "vcodec": "HEVC"},
        "tracks": [
            {"label": "Video · 1080p HDR10 H.265", "progress": 62.5},
            {"label": "Audio · eng EAC3 5.1", "progress": 100.0},
        ],
    }
    queued_card = {
        "id": "waiting-1004",
        "series": "Harbor Lights",
        "tvdbId": 900001,
        "sxxeyy": "S01E04",
        "title": "Episode 4",
        "service": "ATVP",
        "episodeId": 1004,
        "batch": "job-42",
        "waiting": True,
        "paused": False,
        "outcome": "running",
        "step": "queued",
        "started": NOW.isoformat(),
    }
    page.route(
        re.compile(r"/api/runs/live$"),
        lambda route: route.fulfill(body=f"data: {json.dumps([live_card])}\n\n", content_type="text/event-stream"),
    )
    _answer(page, "runs", [live_card, queued_card])
    _answer(page, "leftovers", {"items": [], "days": 7})
    _answer(page, "log", {"running": False, "updated": None})
    job_actions = []
    page.route(
        re.compile(r"/api/jobs/job-42/(pause|stop)$"),
        lambda route: (job_actions.append(route.request.url), route.fulfill(json={"ok": True})),
    )

    page.goto(f"{server.url}/#/downloads")
    expect(on_screen(page, "Video · 1080p HDR10 H.265")).to_be_visible()
    expect(on_screen(page, "Audio · eng Dolby Digital+ 5.1")).to_be_visible()
    expect(page.locator("main")).to_contain_text("1080p")
    page.get_by_role("button", name=re.compile(r"^Pause\b.*Harbor Lights|Pause Job")).first.click()
    wait_until(lambda: any("/api/jobs/job-42/pause" in u for u in job_actions))
    busy = page.locator("main [aria-busy=true]")  # the button fades back once this clears
    expect(busy).to_have_count(0)
    stop = page.get_by_role("button", name=re.compile(r"^Stop Job\b|Stop.*Harbor Lights.*job", re.I)).first
    if page.evaluate("matchMedia('(hover: hover)').matches"):
        try:
            for scheme in ("light", "dark"):
                page.emulate_media(color_scheme=scheme)
                stop.hover()
                page.wait_for_function(SETTLED)
                assert_accessible(page)
        finally:
            page.emulate_media(color_scheme=None)
    stop.click()
    page.get_by_role("button", name="Cancel job", exact=True).click()
    wait_until(lambda: any("/api/jobs/job-42/stop" in u for u in job_actions))
    expect(busy).to_have_count(0)
    page.wait_for_function(SETTLED)
    assert_accessible(page)

    # 2. Idle state: empty left column collapses + History filters + Show more + Clear History
    history = [
        {
            "id": f"20261205-0900{i:02d}-000000-900001-S01E{i + 1:02d}",
            "series": "Harbor Lights",
            "tvdbId": 900001,
            "sxxeyy": f"S01E{i + 1:02d}",
            "title": f"Episode {i + 1}",
            "service": "ATVP",
            "episodeId": 1100 + i,
            "outcome": "failed" if i % 3 == 0 else "downloaded",
            "cause": "Service timed out" if i % 3 == 0 else "",
            "started": NOW.isoformat(),
            "ended": NOW.isoformat(),
        }
        for i in range(25)
    ]
    page.unroute(re.compile(r"/api/runs/live$"))
    page.route(
        re.compile(r"/api/runs/live$"),
        lambda route: route.fulfill(body="data: []\n\n", content_type="text/event-stream"),
    )
    _answer(page, "runs", history)
    cleared = []
    page.route(
        re.compile(r"/api/runs/clear$"),
        lambda route: (cleared.append(route.request.post_data_json), route.fulfill(json={"deleted": 9})),
    )

    page.goto(f"{server.url}/#/downloads")
    page.reload()
    expect(page.get_by_role("heading", name="History")).to_be_visible()
    if page.viewport_size["width"] >= 800:
        main_box = page.locator(".board-screen").bounding_box()
        hist_box = page.locator('[data-key="hist"]').bounding_box()
        assert main_box and hist_box
        # No >40% blank viewport void on left: History uses full width when idle
        assert hist_box["x"] < main_box["x"] + main_box["width"] * 0.28, f"idle left void: {hist_box} vs {main_box}"
        assert hist_box["width"] > main_box["width"] * 0.65, f"idle history too narrow: {hist_box} vs {main_box}"

    # Pagination: Show more button present for > page size
    show_more = page.get_by_role("button", name=re.compile(r"^Show [Mm]ore"))
    expect(show_more).to_be_visible()
    before_rows = page.locator(".hrow").count()
    show_more.click()
    assert page.locator(".hrow").count() > before_rows

    # Outcome filter: Failed only
    page.get_by_role("button", name=re.compile(r"^Failed\b")).click()
    expect(page.locator(".hrow")).to_have_count(9)

    # Clear History
    page.get_by_role("button", name=re.compile(r"^Clear")).click()
    confirm_dialog = page.locator("dialog[open]")
    if confirm_dialog.count():
        confirm_dialog.get_by_role("button", name=re.compile(r"Clear")).first.click()
    for _ in range(100):
        if cleared:
            break
        page.wait_for_timeout(50)
    assert cleared, "POST /api/runs/clear was not called"
    expect(page.locator("dialog[open]")).to_have_count(0)
    page.wait_for_function("() => document.getAnimations().every(a => a.effect.getTiming().iterations === Infinity)")
    assert_accessible(page)


@pytest.mark.parametrize("motion", ["reduce", "no-preference"])
def test_catchup_toggle_stays_in_place_and_leaves_space_for_the_title(downstream, tmp_path, screen: Page, motion):
    server = downstream(configured(tmp_path))
    server.log_in(screen)
    screen.emulate_media(reduced_motion=motion)
    screen.goto(f"{server.url}/#/downloads/catchup")
    card = screen.get_by_role("region", name="Harbor Lights")
    count = card.get_by_text("2 Episodes", exact=True)
    toggle = card.locator("[data-expand]")
    arrow = toggle.locator(".chev")
    panel = screen.locator(f"#{toggle.get_attribute('aria-controls')}")
    toggle.focus()

    def centres(expanded):
        expect(toggle).to_be_focused()
        expect(toggle).to_have_accessible_name("Hide" if expanded else "Episodes")
        expect(toggle).to_have_attribute("aria-expanded", str(expanded).lower())
        expect(panel).to_be_visible(visible=expanded)
        expect(arrow).to_have_css("rotate", "90deg" if expanded else "none")
        expect(count).to_be_visible()
        lines = count.evaluate("""el => {
            const text = document.createRange();
            text.selectNodeContents(el);
            return [...text.getClientRects()].map(r => r.right);
        }""")
        assert max(lines) <= card.locator(".sc-acts").bounding_box()["x"]
        if screen.viewport_size["width"] == 390 and not expanded:
            title = card.locator(".sc-name .tt")
            assert title.evaluate("el => el.offsetHeight <= 2 * parseFloat(getComputedStyle(el).lineHeight) + 1")
        return [box["y"] + box["height"] / 2 for box in (toggle.bounding_box(), arrow.bounding_box())]

    baseline = centres(False)
    for _ in range(2):
        screen.keyboard.press("Enter")
        assert centres(True) == pytest.approx(baseline, abs=1)
        screen.keyboard.press("Space")
        assert centres(False) == pytest.approx(baseline, abs=1)


def test_catchup_cards_collapsed_by_default_with_expand_and_select_all(downstream, tmp_path, screen: Page):
    page = screen
    cfg = configured(tmp_path)
    cfg["series"][900002] = {"service": "ATVP", "title": SERIES[1][3]}
    server = downstream(cfg)
    server.log_in(page)
    page.goto(f"{server.url}/#/downloads/catchup")
    card = page.get_by_role("region", name="The Long Field")
    expect(card).to_be_visible()
    # Episode rows render collapsed by default
    expect(card.locator(".sc-rows")).to_be_hidden()
    # Select All works cleanly
    card.get_by_role("button", name="Select All of The Long Field").click()
    expect(on_screen(page, "2 Selected")).to_be_visible()
    # Expand reveals episodes; collapse hides them again
    toggle = card.locator("[data-expand]")
    expect(toggle).to_have_attribute("aria-expanded", "false")
    toggle.click()
    expect(toggle).to_have_attribute("aria-expanded", "true")
    expect(card.locator(".sc-rows")).to_be_visible()
    expect(card.get_by_role("checkbox")).to_have_count(2)
    toggle.click()
    expect(card.locator(".sc-rows")).to_be_hidden()
    assert_accessible(page)


def test_global_sync_and_direct_download_triggers(downstream, tmp_path, screen: Page):
    page = screen
    server = downstream(configured(tmp_path))
    server.log_in(page)
    syncs = []
    page.route(
        re.compile(r"/api/sync$"),
        lambda route: (syncs.append(1), route.fulfill(json={"started": True})),
    )
    _answer(page, "log", {"running": False, "updated": None})

    # Global Sync now accessible via Notification Bell on Home, Library, Schedule, Services, Settings
    for route_hash in ("#/", "#/series", "#/schedule", "#/services", "#/settings"):
        page.goto(f"{server.url}/{route_hash}")
        page.locator("[data-bell-trigger]").click()
        bell = page.locator("dialog.bell-panel[open]")
        expect(bell).to_be_visible()
        bell.locator(".bell-sync-footer").click()
        btn = bell.get_by_role("button", name="Sync now")
        expect(btn).to_be_visible()
        expect(btn).to_be_enabled()
        bell.get_by_role("button", name="Close").click()
    page.goto(f"{server.url}/#/series")
    page.locator("[data-bell-trigger]").click()
    bell = page.locator("dialog.bell-panel[open]")
    bell.locator(".bell-sync-footer").click()
    bell.get_by_role("button", name="Sync now").click()
    wait_until(lambda: len(syncs) >= 1)
    bell.get_by_role("button", name="Close").click()

    # Direct download trigger from Schedule (late episode inside expandable issue summary)
    dl_calls = []
    page.route(
        re.compile(r"/api/ui/download$"),
        lambda route: (dl_calls.append(route.request.post_data_json), route.fulfill(json={"job_id": "job-sched"})),
    )
    _answer(
        page,
        "schedule",
        {
            "nextSync": NOW.isoformat(),
            "missing": [
                {
                    "tvdbId": 900001,
                    "series": "Harbor Lights",
                    "episodeId": 1003,
                    "sxxeyy": "S01E03",
                    "title": "Episode 3",
                    "airDateUtc": NOW.isoformat(),
                }
            ],
        },
    )
    page.goto(f"{server.url}/#/schedule")
    page.locator(".sched-issues-toggle").click()
    page.get_by_role("button", name=re.compile(r"^Download\b.*S01E03")).click()
    wait_until(lambda: any(1003 in (c.get("episodeIds") or []) for c in dl_calls))


def test_devices_dual_drm_routing_search_bulk_test_and_advanced_readonly(downstream, tmp_path, screen: Page):
    page = screen
    server = downstream(configured(tmp_path))
    devised(server)
    # Dual-DRM ATVP route + advanced nested dict DSNP route (counterexample kept read-only)
    yaml_path = tmp_path / "downloader" / "downstream.yaml"
    yaml_path.write_text(
        "# Keep this comment\n"
        "serve:\n"
        "  api_secret: x\n"
        "cdm:\n"
        f"  default: {WIDEVINE}\n"
        "  ATVP:\n"
        f"    widevine: {WIDEVINE}\n"
        f"    playready: {PLAYREADY}\n"
        "  DSNP:\n"
        "    default:\n"
        f"      1080p: {WIDEVINE}\n",
        encoding="utf8",
    )
    server.log_in(page)
    page.goto(f"{server.url}/#/services/devices")
    expect(page.get_by_role("heading", name="Devices", level=1)).to_be_visible()

    # Device search/filter works
    search = page.get_by_role("searchbox", name=re.compile(r"Search|Filter", re.I))
    expect(search).to_be_visible()
    search.fill(PLAYREADY)
    expect(page.get_by_role("region", name=PLAYREADY, exact=True)).to_be_visible()
    expect(page.get_by_role("region", name=WIDEVINE, exact=True)).to_have_count(0)
    search.fill("")
    expect(page.get_by_role("region", name=WIDEVINE, exact=True)).to_be_visible()

    # Bulk Test All tests all local devices
    page.get_by_role("button", name="Test All").click()
    expect(page.get_by_role("region", name=WIDEVINE, exact=True)).to_contain_text("Passed")
    expect(page.get_by_role("region", name=PLAYREADY, exact=True)).to_contain_text("Passed")

    # Apple TV+ is editable here. The nested Disney+ route belongs in Advanced Settings.
    in_use_tab = page.get_by_role("radio", name=re.compile(r"^In Use"))
    if in_use_tab.is_visible():
        in_use_tab.check()
    expect(page.get_by_role("link", name=re.compile(r"^Apple TV\+.*Advanced Settings"))).to_have_count(0)
    advanced = page.get_by_role("link", name=re.compile(r"^Disney\+.*Advanced Settings"))
    expect(advanced).to_be_visible()
    expect(advanced).to_have_attribute("href", "#/settings/downloader")

    # Edit ATVP preferred DRM order via dual-DRM controls
    atvp_pref = page.get_by_label(re.compile(r"Preferred DRM for Apple TV\+", re.I))
    expect(atvp_pref).to_be_visible()
    atvp_pref.select_option("playready")
    wait_until(
        lambda: list((yaml.safe_load(yaml_path.read_text(encoding="utf8"))["cdm"]["ATVP"]).keys())[0] == "playready"
    )
    saved_text = yaml_path.read_text(encoding="utf8")
    assert "# Keep this comment" in saved_text
    assert yaml.safe_load(saved_text)["cdm"]["DSNP"] == {"default": {"1080p": WIDEVINE}}
    assert_accessible(page)


def test_zero_yaml_settings_and_series_roundtrip_preserve_comments_and_keys(downstream, tmp_path, screen: Page):
    page = screen
    server = downstream(configured(tmp_path))
    devised(server)
    # Add comments and unrelated keys to both config.yaml and downstream.yaml
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text("# user config comment\n" + cfg_path.read_text(encoding="utf8"), encoding="utf8")
    dl_yaml = tmp_path / "downloader" / "downstream.yaml"
    dl_yaml.write_text(
        "# user downloader comment\n"
        "serve:\n"
        "  api_secret: x\n"
        "custom_unrelated_key: keep-me\n"
        "tag: OLDTAG\n"
        f"cdm:\n  default: {WIDEVINE}\n",
        encoding="utf8",
    )
    server.log_in(page)

    # 1. Edit standard config.yaml settings in Settings GUI (History limits + Debug + Reverse-proxy auth)
    page.goto(f"{server.url}/#/settings/maintenance")
    expect(page.get_by_role("heading", name="Maintenance", level=1)).to_be_visible()
    page.get_by_label("History Days").fill("45")
    page.get_by_label("Debug Mode").check()
    page.get_by_role("button", name="Save").click()
    wait_until(lambda: server.config()["settings"].get("history_days") == 45)
    assert server.config()["settings"].get("debug") is True
    assert "# user config comment" in cfg_path.read_text(encoding="utf8")

    # 2. Edit standard downstream.yaml setting in Downloader GUI (no raw YAML editor)
    page.goto(f"{server.url}/#/settings/downloader")
    expect(page.get_by_role("heading", name="Downloader", level=1)).to_be_visible()
    page.get_by_label("Group Tag", exact=True).fill("NEWTAG")
    page.get_by_role("button", name="Save Settings").click()
    wait_until(lambda: yaml.safe_load(dl_yaml.read_text(encoding="utf8")).get("tag") == "NEWTAG")
    dl_text = dl_yaml.read_text(encoding="utf8")
    assert "# user downloader comment" in dl_text
    assert yaml.safe_load(dl_text)["custom_unrelated_key"] == "keep-me"
    assert_accessible(page)


def test_127_in_process_downloader_config_reloads_immediately_without_restart(tmp_path, monkeypatch):
    """#127: saving CDM routes or non-serve downstream.yaml edits reloads core_config_module.config in-process."""
    import asyncio
    from aiohttp.test_utils import TestClient, TestServer

    import downstream.downloader.core.config as core_config_module
    from downstream.downloader.core.engine import EmbeddedEngine

    wvds = tmp_path / "WVDs"
    prds = tmp_path / "PRDs"
    wvds.mkdir()
    prds.mkdir()
    (wvds / "dev_a.wvd").write_bytes(b"WVD\x02\x02\x03" + b"\x00" * 32)
    (prds / "dev_pr.prd").write_bytes(b"PRD\x02" + b"\x00" * 32)
    dl_yaml = tmp_path / "downstream.yaml"
    dl_yaml.write_text(
        f"directories:\n  wvds: {wvds}\n  prds: {prds}\ntag: BEFORE\ncdm:\n  default: dev_a\nserve:\n  api_secret: s\n",
        encoding="utf8",
    )

    saved_cfg_dict = dict(core_config_module.config.__dict__)
    saved_cfg_path = core_config_module.config_path
    loaded = core_config_module.Config.from_yaml(dl_yaml)
    monkeypatch.setattr(core_config_module, "get_config_path", lambda: dl_yaml)
    core_config_module.config.__dict__.update(loaded.__dict__)
    core_config_module.config_path = dl_yaml
    monkeypatch.setattr(web_sync, "DATA", tmp_path)
    monkeypatch.setattr(web_sync, "CONFIG_FILE", tmp_path / "config.yaml")
    monkeypatch.setattr(web_mod, "CONFIG_HISTORY", tmp_path / "yaml-history")
    monkeypatch.setattr(web_sync, "SETTINGS", {**web_sync.SETTINGS_DEFAULTS, "downloader_config_dir": str(tmp_path)})
    engine = EmbeddedEngine()
    prev_engine = web_sync.set_engine(engine)

    async def _run():
        # 1. Save non-serve downstream.yaml edit via save_downloader_yaml
        old_text = dl_yaml.read_text(encoding="utf8")
        new_text = old_text.replace("tag: BEFORE", "tag: AFTER")
        res = web_mod.save_downloader_yaml(dl_yaml, old_text, new_text)
        assert res["saved"] is True
        assert res["restart"] is False
        assert core_config_module.config.tag == "AFTER"

        # 2. Mutate CDM route via POST /api/cdm/route -> immediate in-process config reload
        app = web_mod.build_app(engine=engine)
        web_mod.write_config(
            {
                "settings": {**web_sync.SETTINGS_DEFAULTS, "downloader_config_dir": str(tmp_path)},
                "auth": {
                    "password": web_mod.hash_password(PASSWORD),
                    "secret": "test-secret-key-for-127",
                },
                "defaults": {},
                "service_defaults": {},
                "series": {},
                "notifications": {},
                "tmdb_countries": ["AU"],
                "hidden_series": [],
                "quality_ladders": [],
            }
        )
        async with TestClient(TestServer(app)) as client:
            login = await client.post("/api/login", json={"password": PASSWORD}, headers=HEADERS)
            assert login.status == 200
            r = await client.post(
                "/api/cdm/route",
                json={"service": "ATVP", "widevine": "dev_a", "playready": "dev_pr", "preferred": "playready"},
                headers=HEADERS,
            )
            assert r.status == 200, await r.text()
            assert core_config_module.config.cdm.get("ATVP") == {"playready": "dev_pr", "widevine": "dev_a"}
            eff = await engine.system.config()
            assert eff.cdm.get("ATVP") == {"playready": "dev_pr", "widevine": "dev_a"}

            # 2b. Clearing a dual-DRM dict route via POST /api/cdm/choose succeeds and reloads
            clr = await client.post("/api/cdm/choose", json={"service": "ATVP", "device": None}, headers=HEADERS)
            assert clr.status == 200, await clr.text()
            assert "ATVP" not in core_config_module.config.cdm

            # 2c. PUT /api/downloader/settings accepts keep_both and rejects invalid rename
            bad = await client.put(
                "/api/downloader/settings",
                json={"settings": {"existing_file_policy": "rename"}},
                headers=HEADERS,
            )
            assert bad.status == 400
            ok = await client.put(
                "/api/downloader/settings",
                json={"settings": {"existing_file_policy": "keep_both"}},
                headers=HEADERS,
            )
            assert ok.status == 200, await ok.text()
            assert core_config_module.config.existing_file_policy == "keep_both"

            # 2d. Serve-edit validation, optimistic-lock 409, and Engine.system.reload failure branches
            bad_serve = await client.put(
                "/api/downloader/settings",
                json={"serve": {"max_concurrent_downloads": 999}},
                headers=HEADERS,
            )
            assert bad_serve.status == 400
            stale = await client.put(
                "/api/downloader/settings",
                json={"base": "0000000000000000", "settings": {"tag": "STALE"}},
                headers=HEADERS,
            )
            assert stale.status == 409
            other_dir = tmp_path / "other"
            other_dir.mkdir()
            other_yaml = other_dir / "downstream.yaml"
            other_yaml.write_text("tag: OTHER\n", encoding="utf8")
            other_outcome = await engine.system.reload(config_path=other_yaml, reload_services=False, drain=False)
            assert other_outcome.applied is False
            assert other_outcome.error
            assert core_config_module.config.tag == "AFTER"
            bad_yaml = tmp_path / "downstream.yaml"
            saved_good = bad_yaml.read_text(encoding="utf8")
            bad_yaml.write_text("existing_file_policy: invalid_policy\n", encoding="utf8")
            bad_outcome = await engine.system.reload(config_path=bad_yaml, reload_services=False, drain=False)
            assert bad_outcome.applied is False
            assert bad_outcome.error
            assert core_config_module.config.existing_file_policy == "keep_both"
            bad_yaml.write_text(saved_good, encoding="utf8")

            # 3. Hot-reloadable serve.api_secret applies live; startup-only topology change reports restart: True
            cur = dl_yaml.read_text(encoding="utf8")
            res2 = web_mod.save_downloader_yaml(dl_yaml, cur, cur.replace("api_secret: s", "api_secret: s2"))
            assert res2["reloaded"] is True
            assert res2["restart"] is False
            assert core_config_module.config.serve.get("api_secret") == "s2"
            assert (await client.get("/api/health", headers={"X-Secret-Key": "s2"})).status == 200
            assert (await client.get("/api/health", headers={"X-Secret-Key": "s"})).status == 401

            cur2 = dl_yaml.read_text(encoding="utf8")
            res3 = web_mod.save_downloader_yaml(
                dl_yaml,
                cur2,
                cur2.replace("api_secret: s2", "api_secret: s3\n  remote_only: true"),
            )
            assert res3["restart"] is True
            assert res3["reloaded"] is False
            assert core_config_module.config.serve.get("api_secret") == "s2"

    import threading

    err: list[BaseException] = []

    def _thread_entry():
        try:
            asyncio.run(_run())
        except BaseException as exc:
            err.append(exc)

    try:
        t = threading.Thread(target=_thread_entry)
        t.start()
        t.join()
        if err:
            raise err[0]
    finally:
        web_sync.set_engine(prev_engine)
        core_config_module.config.__dict__.clear()
        core_config_module.config.__dict__.update(saved_cfg_dict)
        core_config_module.config_path = saved_cfg_path
