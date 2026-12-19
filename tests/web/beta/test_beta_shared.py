"""What the React shell gives the screens: sheets, confirmations, config saves, single live stream, and session resets.

Each runs in the real page at 390px and 1280px against the built React SPA.
Pure helper and client-boundary unit tests live in Vitest (frontend/src/**/*.test.{ts,tsx}).
"""

import json
import re

import pytest
from playwright.sync_api import Page, expect

from beta_harness import (
    _until_route,
    edit_listing,
    searchable_services,
    DOWNLOADER_KEY,
    DROPPED_BY_THE_SERVER,
    HEADERS,
    MOVED_DOWNLOADS,
    PASSWORD,
    saved_listing_leaves,
    SONARR_KEY,
    activate,
    assert_accessible,
    configured,
    leaves,
    on_screen,
    rich,
    seed_downloads,
    wait_until,
)

SECRETS = (
    "sonarr_api_key",
    "tmdb_api_key",
    "downloader_api_key",
    "backup_remote_secret",
    "backup_passphrase",
)  # web.py

STALE = (
    "These settings were changed elsewhere since this page was loaded. Reload the page, then make your change again."
)

STREAMS = """window.streams = []; const Opened = window.EventSource;
window.EventSource = class extends Opened {
  constructor(...a) { super(...a); streams.push(this); }
  close() { this.closed = true; super.close(); }
};"""


def settled(dialog) -> None:
    """Its entrance over: a scan mid-fade measures the colours half-way."""
    dialog.evaluate("d => Promise.allSettled(d.getAnimations({ subtree: true }).map(a => a.finished))")


def test_a_sheet_takes_focus_holds_the_page_and_gives_it_back(downstream, tmp_path, screen):
    server = downstream(configured(tmp_path))
    server.log_in(screen)
    screen.goto(f"{server.url}/#/series/900001")
    edit = screen.get_by_role("button", name="Series Settings")
    expect(edit).to_be_visible()
    activate(edit)
    dialog = screen.get_by_role("dialog")
    expect(dialog).to_be_visible()
    settled(dialog)
    assert_accessible(screen)
    link = screen.get_by_role("navigation").first.get_by_role("link").first
    assert link.evaluate("a => { a.focus(); return document.activeElement !== a }")  # the page behind is inert
    screen.keyboard.press("Escape")
    expect(dialog).to_be_hidden()
    expect(edit).to_be_focused()
    activate(edit)
    expect(dialog).to_be_visible()
    dialog.get_by_role("button", name="Cancel").click()
    expect(dialog).to_be_hidden()
    expect(edit).to_be_focused()
    # Route change closes an open sheet cleanly.
    edit.click()
    expect(dialog).to_be_visible()
    screen.evaluate("location.hash = '#/downloads'")
    expect(dialog).to_have_count(0)


def test_a_confirmation_resolves_both_ways_and_closes_on_route_leave(downstream, tmp_path, screen):
    seed_downloads(tmp_path)
    server = downstream(configured(tmp_path))
    server.log_in(screen)
    screen.goto(f"{server.url}/#/downloads")
    ask = screen.get_by_role("button", name="Clear History")
    expect(ask).to_be_visible()
    activate(ask)
    question = screen.get_by_role("alertdialog", name="Clear Download History?")
    expect(question).to_be_visible()
    expect(question.get_by_role("button", name="Cancel")).to_be_focused()  # the harmless choice first
    settled(question)
    assert_accessible(screen)
    question.get_by_role("button", name="Cancel").click()
    expect(question).to_be_hidden()
    expect(ask).to_be_focused()
    activate(ask)
    expect(question).to_be_visible()
    screen.keyboard.press("Escape")
    expect(question).to_be_hidden()
    expect(ask).to_be_focused()
    # Leaving the route dismisses the confirmation without clearing history.
    ask.click()
    expect(question).to_be_visible()
    screen.evaluate("location.hash = '#/series'")
    expect(question).to_have_count(0)
    screen.goto(f"{server.url}/#/downloads")
    expect(screen.get_by_role("button", name="Clear History")).to_be_visible()


def test_saving_a_unit_keeps_every_other_key_and_sends_no_secret(downstream, tmp_path, screen):
    server = downstream(rich(tmp_path))
    kept = {p: v for p, v in leaves(server.config()).items() if p[:2] not in DROPPED_BY_THE_SERVER and p[0] != "auth"}
    server.log_in(screen)
    sent = []
    screen.on("request", lambda r: r.method == "PUT" and sent.append(r.post_data_json))

    # 1. Save Settings -> Connections twice in a row (verifies versions advance cleanly).
    screen.goto(f"{server.url}/#/settings/connections")
    sonarr = screen.get_by_role("region", name="Sonarr")
    dl_field = sonarr.get_by_label("Downloads Folder")
    expect(dl_field).to_be_visible()
    dl_field.fill(f"{MOVED_DOWNLOADS}-first")
    screen.get_by_role("button", name="Save").click()
    wait_until(lambda: server.config()["settings"]["sonarr_downloads"] == f"{MOVED_DOWNLOADS}-first")
    dl_field.fill(MOVED_DOWNLOADS)
    screen.get_by_role("button", name="Save").click()
    wait_until(lambda: server.config()["settings"]["sonarr_downloads"] == MOVED_DOWNLOADS)

    # 2. Save a Series unit.
    screen.goto(f"{server.url}/#/series/900001/setup")
    panel = edit_listing(screen)
    panel.get_by_label("Season map").fill("1: 2")
    panel.get_by_role("button", name="Check match", exact=True).click()
    expect(panel.locator(".m31-good")).to_contain_text(re.compile(r"\d+ episodes"))
    panel.get_by_role("button", name="Review changes", exact=True).click()
    panel.get_by_role("button", name="Save match", exact=True).click()
    wait_until(lambda: server.config()["series"][900001].get("sources"))
    assert server.config()["series"][900001]["sources"][0]["season_map"] == {1: 2}
    kept[("settings", "sonarr_downloads")] = MOVED_DOWNLOADS
    after = saved_listing_leaves(server.config())
    assert {p: (v, after.get(p)) for p, v in kept.items() if after.get(p) != v} == {}  # no key lost, no value changed
    assert [body["changed"] for body in sent] == [
        ["settings"],
        ["settings"],
        ["series:900001"],
    ]
    assert not [
        k for body in sent for k in SECRETS if k in body.get("settings", {})
    ]  # left out: the server keeps its own
    secrets = {v for p, v in kept.items() if p[-1] in SECRETS} | {
        SONARR_KEY,
        DOWNLOADER_KEY,
    }
    assert not [
        s for body in sent for s in (*secrets, "•••") if s in json.dumps(body, ensure_ascii=False).replace("//•••@", "")
    ]


def test_a_stale_save_is_refused(downstream, tmp_path, screen):
    server = downstream(configured(tmp_path))
    server.log_in(screen)
    screen.goto(f"{server.url}/#/settings/connections")
    sonarr = screen.get_by_role("region", name="Sonarr")
    dl_field = sonarr.get_by_label("Downloads Folder")
    expect(dl_field).to_be_visible()

    # Mutate settings out-of-band (simulating another tab saving first).
    cfg_resp = screen.request.get(f"{server.url}/api/ui/config")
    assert cfg_resp.ok
    cfg_data = cfg_resp.json()["config"]
    out_of_band = screen.request.put(
        f"{server.url}/api/ui/config",
        headers=HEADERS,
        data={
            "base": cfg_data["versions"],
            "changed": ["settings"],
            "settings": {**cfg_data["settings"], "sonarr_downloads": MOVED_DOWNLOADS},
        },
    )
    assert out_of_band.ok

    dl_field.fill("/elsewhere")
    screen.get_by_role("button", name="Save").click()
    expect(on_screen(screen, STALE)).to_be_visible()
    assert server.config()["settings"]["sonarr_downloads"] == MOVED_DOWNLOADS


def test_one_live_stream_feeds_every_listener_and_the_badge_until_sign_out(downstream, tmp_path, screen):
    server = downstream(configured(tmp_path), sweep=False)  # only the download asked below may open a question
    server.log_in(screen)
    screen.add_init_script(STREAMS)
    screen.goto(server.url)
    downloads = screen.get_by_role("navigation").first.get_by_role("link", name=re.compile(r"^Downloads\b"))
    expect(downloads).to_have_accessible_name("Downloads")
    r = screen.request.post(f"{server.url}/api/ui/download", data={"episodeIds": [1003]}, headers=HEADERS)
    assert r.ok, r.text()
    expect(downloads).to_have_accessible_name("Downloads, 1 needs you", timeout=15_000)  # its question waits
    assert screen.evaluate("streams.length") == 1  # one stream shared by the shell and screens
    screen.goto(f"{server.url}/#/downloads")
    expect(screen.get_by_role("heading", name="Downloads", exact=True)).to_be_visible()
    assert screen.evaluate("streams.length") == 1
    assert screen.evaluate("streams[0].closed") is None
    assert screen.request.post(f"{server.url}/api/logout", headers=HEADERS).ok
    screen.evaluate("location.hash = '#/series'")
    expect(screen.get_by_role("heading", name=re.compile(r"^(Sign in|Session expired)$"))).to_be_visible()
    assert screen.evaluate("streams.length === 1 && streams[0].closed") is True


def test_a_stream_refused_once_the_session_ended_goes_to_sign_in(downstream, tmp_path, screen):
    server = downstream(configured(tmp_path))
    server.log_in(screen)
    screen.clock.install()
    screen.add_init_script(STREAMS)
    screen.route(
        "**/api/runs/live", lambda route: route.fulfill(status=401)
    )  # the server's answer to a session that ended
    screen.goto(server.url)
    expect(screen.get_by_role("navigation").first).to_be_visible()
    assert screen.request.post(f"{server.url}/api/logout", headers=HEADERS).ok
    wait_until(lambda: screen.evaluate("streams[0]?.readyState === EventSource.CLOSED"))
    screen.clock.fast_forward(5_000)  # the wait before the stream is tried again
    expect(screen.get_by_role("heading", name=re.compile(r"^(Sign in|Session expired)$"))).to_be_visible()


@pytest.mark.parametrize("late", [False, True], ids=["normal", "late-replies"])
def test_session_boundary_clears_held_refresh_downloads_and_setup_drafts(
    downstream, tmp_path, page: Page, playwright, late
):
    seed_downloads(tmp_path)
    config = configured(tmp_path)
    config["series"][900002] = {"managed": True}
    server = downstream(config)
    searchable_services(server)
    server.log_in(page)

    old_live_card = {
        "id": "run-old-approval",
        "series": "Harbor Lights",
        "tvdbId": 900001,
        "sxxeyy": "S01E02",
        "title": "Episode 2",
        "service": "ATVP",
        "outcome": "running",
        "step": "downloading",
        "episodeId": 1002,
    }
    phase = {"stage": "session1"}
    held_state = []
    held_session2 = []

    def record_logout(request):  # not its response: the server can refuse another request before that arrives
        if request.url == f"{server.url}/api/logout":
            phase["stage"] = "signed_out"

    def fetch_session_response(route):
        resp = route.fetch()
        if resp.status == 401 and phase["stage"] == "signed_out":
            route.fulfill(response=resp)
            return None
        assert resp.ok, f"{route.request.url} returned {resp.status} during {phase['stage']}"
        return resp

    def handle_state(route):
        if phase["stage"] in {"hold_state", "session2_state"}:
            held_state.append(route)
            return
        resp = fetch_session_response(route)
        if resp is None:
            return
        body = resp.json()
        if phase["stage"] == "needs_signin":
            body["authentication"] = {
                **body.get("authentication", {}),
                "ATVP": {**body.get("authentication", {}).get("ATVP", {}), "needs_user_action": True},
            }
        route.fulfill(response=resp, json=body)

    def handle_busy(route):
        if phase["stage"] in {"session2_state", "session2_delayed"}:
            held_session2.append(route)
            return
        resp = fetch_session_response(route)
        if resp is None:
            return
        body = resp.json()
        if phase["stage"] in {"session1", "needs_signin", "hold_state"}:
            body["approvals"] = [
                {
                    "service": "ATVP",
                    "message": "Approve previous session\nCode: OLD-1234",
                    "run": old_live_card["id"],
                }
            ]
        route.fulfill(response=resp, json=body)

    def handle_runs_or_leftovers(route):
        if phase["stage"] in {"session2_state", "session2_delayed"}:
            held_session2.append(route)
            return
        route.continue_()

    page.on("request", record_logout)
    open_state = []  # state requests the page is still waiting on
    page.on("request", lambda r: open_state.append(r) if r.url == f"{server.url}/api/state" else None)
    for ended in ("requestfinished", "requestfailed"):
        page.on(ended, lambda r: open_state.remove(r) if r in open_state else None)
    page.route(re.compile(r"/api/state$"), handle_state)
    page.route(re.compile(r"/api/busy$"), handle_busy)
    page.route(re.compile(r"/api/(?:runs|leftovers)(\?.*)?$"), handle_runs_or_leftovers)
    page.route(
        re.compile(r"/api/runs/live$"),
        lambda route: (
            route.fulfill(
                body=f"data: {json.dumps([old_live_card])}\n\n",
                content_type="text/event-stream",
            )
            if phase["stage"] not in {"session2_state", "session2_delayed"}
            else route.fulfill(body="data: []\n\n", content_type="text/event-stream")
        ),
    )

    # 1. Same-session reload on Series restores filter and view state.
    page.goto(f"{server.url}/#/series")
    page.get_by_role("button", name="Sort & filter").click()
    sf = page.get_by_role("dialog", name="Sort and filter")
    sf.get_by_role("combobox", name=re.compile(r"^Status\b")).select_option("miss")
    sf.get_by_role("button", name=re.compile(r"^Show \d+")).click()
    page.get_by_role("button", name="List view").click()
    page.reload()
    expect(page.get_by_role("button", name="Sort & filter (1)")).to_be_visible()
    expect(page.get_by_role("button", name="List view")).to_have_attribute("aria-pressed", "true")

    # 2. Series Setup stores sign-in return draft in memory (never sessionStorage).
    # Hold /api/downloader/authentication/* so Services does not auto-complete sign-in and redirect back before we inspect the draft.
    held_auth_start = []
    page.route(re.compile(r"/api/downloader/authentication/"), lambda route: held_auth_start.append(route))
    phase["stage"] = "needs_signin"
    page.goto(f"{server.url}/#/series/900002")
    panel = edit_listing(page)
    panel.get_by_label("Listing URL or ID").fill("unsaved-listing")
    panel.get_by_label("Season map").fill("1: 3")
    sign_in_btn = panel.get_by_role("button", name="Sign in", exact=True)
    expect(sign_in_btn).to_be_visible()
    sign_in_btn.click()
    expect(page.get_by_role("heading", name="Services", exact=True)).to_be_visible()
    setup_storage_keys = page.evaluate("() => Object.keys(sessionStorage).filter(k => k.startsWith('ds:setup:'))")
    assert setup_storage_keys == []
    # Same-session return to Setup restores the in-memory draft (Apple TV+ stays selected),
    # then navigate to Services again so an active draft remains in memory across sign-out.
    page.goto(f"{server.url}/#/series/900002/setup")
    panel = page.locator("dialog.match-panel[open]")
    expect(panel.get_by_label("Listing URL or ID")).to_have_value("unsaved-listing")
    expect(panel.get_by_label("Season map")).to_have_value("1: 3")
    panel.get_by_role("button", name="Sign in", exact=True).click()
    expect(page.get_by_role("heading", name="Services", exact=True)).to_be_visible()
    while held_auth_start:
        try:
            held_auth_start.pop(0).abort()
        except Exception:
            pass
    page.unroute(re.compile(r"/api/downloader/authentication/"))

    # 3. Downloads populates history, approvals, and live rows in Session 1.
    page.goto(f"{server.url}/#/downloads")
    expect(on_screen(page, "OLD-1234")).to_be_visible()
    expect(on_screen(page, "Harbor Lights").first).to_be_visible()

    # 4. Mount Series (so its unmount writes ds:series:state), hold its refresh, and sign out via Settings -> Account.
    _until_route(page, lambda: not open_state)  # Series would reuse an open request instead of sending one to hold
    phase["stage"] = "hold_state"
    page.goto(f"{server.url}/#/series")
    expect(page.get_by_role("button", name="Sort & filter (1)")).to_be_visible()

    def holds_a_refresh():
        if not held_state:  # a slow page can still be reading the last answer, which Series then shares: ask again
            page.evaluate("window.dispatchEvent(new Event('visibilitychange'))")
        return held_state

    _until_route(page, holds_a_refresh)
    stale_response = fetch_session_response(held_state[0])
    assert stale_response is not None
    stale_answer = stale_response.json()
    stale_answer["series"][0]["title"] = "Previous Session Series"  # only the old answer has it
    page.goto(f"{server.url}/#/settings/account")
    expect(page.get_by_role("button", name="Sign Out", exact=True)).to_be_visible()
    page.get_by_role("button", name="Sign Out", exact=True).click()
    held_late = []
    if late:
        page.route(re.compile(r"/api/(?:busy|state)\?late$"), lambda route: held_late.append(route))
        page.evaluate("() => { void fetch('/api/busy?late'); void fetch('/api/state?late') }")
        _until_route(page, lambda: len(held_late) == 2)
    old_session = playwright.request.new_context(storage_state=page.context.storage_state(), extra_http_headers=HEADERS)
    assert old_session.get(f"{server.url}/api/session").json()["logged_in"]
    page.get_by_role("alertdialog", name="Sign out of this browser?").get_by_role(
        "button", name="Sign out", exact=True
    ).click()
    expect(page.get_by_label("Password")).to_be_visible()
    # Ask the server: any 401 shows the sign-in screen, and the page then drops its own logout request.
    assert not old_session.get(f"{server.url}/api/session").json()["logged_in"]
    old_session.dispose()
    for route in held_late:
        name, handle = ("busy", handle_busy) if "/api/busy" in route.request.url else ("state", handle_state)
        with page.expect_response(f"**/api/{name}?late") as reply:
            handle(route)
        assert reply.value.status == 401
        assert reply.value.text() == "Sign in first"

    # Critical ordering: ds:* sessionStorage keys must be empty AFTER sign-out.
    remaining_ds_keys = page.evaluate("() => Object.keys(sessionStorage).filter(k => k.startsWith('ds:'))")
    assert remaining_ds_keys == []

    # Release the stale held refresh from Session 1; it must not leak into Session 2.
    while held_state:
        try:
            held_state.pop(0).fulfill(json=stale_answer)
        except Exception:
            pass

    # 5. Sign in to Session 2 with its reads delayed: zero previous-session series, rows, approvals, or drafts.
    phase["stage"] = "session2_state"
    page.get_by_label("Password").fill(PASSWORD)
    page.get_by_role("button", name="Sign in", exact=True).click()
    expect(page.get_by_role("navigation").first).to_be_visible()
    page.evaluate("location.hash = '#/series'")
    expect(page.get_by_role("heading", name="Library", exact=True)).to_be_visible()
    _until_route(page, lambda: held_state)
    expect(on_screen(page, "Previous Session Series")).to_have_count(0)
    phase["stage"] = "session2_delayed"
    while held_state:
        handle_state(held_state.pop(0))
    expect(on_screen(page, "Harbor Lights").first).to_be_visible()
    expect(page.get_by_role("button", name="Sort & filter", exact=True)).to_be_visible()
    expect(page.get_by_role("button", name="List view")).to_have_attribute("aria-pressed", "false")

    page.evaluate("location.hash = '#/downloads'")
    expect(page.get_by_role("heading", name="Downloads", exact=True)).to_be_visible()
    _until_route(page, lambda: len(held_session2) >= 2)
    expect(on_screen(page, "OLD-1234")).to_have_count(0)
    expect(page.locator("main .hrow")).to_have_count(0)
    expect(page.locator("main .ask")).to_have_count(0)

    page.evaluate("location.hash = '#/series/900002/setup'")
    expect(page.get_by_role("heading", name="Available Services")).to_be_visible()
    expect(panel).to_have_count(0)
    panel = edit_listing(page)
    expect(panel.get_by_label("Listing URL or ID")).not_to_have_value("unsaved-listing")
    expect(panel.get_by_role("button", name="Sign in", exact=True)).to_have_count(0)

    for route in held_session2:
        try:
            route.abort()
        except Exception:
            pass


def test_proxy_user_change_on_visibility_resume_resets_session_state(downstream, tmp_path, page: Page):
    seed_downloads(tmp_path)
    server = downstream(configured(tmp_path))
    server.log_in(page)

    state = {"user": "alice", "hold_bob_downloads": False}
    held_bob = []
    alice_card = {
        "id": "run-alice-1",
        "series": "Harbor Lights",
        "tvdbId": 900001,
        "sxxeyy": "S01E02",
        "title": "Episode 2",
        "service": "ATVP",
        "outcome": "running",
        "step": "downloading",
        "episodeId": 1002,
    }

    def handle_session(route):
        route.fulfill(
            json={
                "configured": True,
                "logged_in": True,
                "proxy_user": state["user"],
                "expires": None,
                "password_changed": 1700000000,
                "api_key": {"set": False, "created": None},
            }
        )

    def handle_busy(route):
        if state["hold_bob_downloads"]:
            held_bob.append(route)
            return
        resp = route.fetch()
        body = resp.json()
        if state["user"] == "alice":
            body["approvals"] = [
                {
                    "service": "ATVP",
                    "message": "Alice approval\nCode: ALICE-99",
                    "run": alice_card["id"],
                }
            ]
        route.fulfill(response=resp, json=body)

    def handle_runs_or_leftovers(route):
        if state["hold_bob_downloads"]:
            held_bob.append(route)
            return
        route.continue_()

    page.route(re.compile(r"/api/session$"), handle_session)
    page.route(re.compile(r"/api/busy$"), handle_busy)
    page.route(re.compile(r"/api/(?:runs|leftovers)(\?.*)?$"), handle_runs_or_leftovers)
    page.route(
        re.compile(r"/api/runs/live$"),
        lambda route: (
            route.fulfill(
                body=f"data: {json.dumps([alice_card])}\n\n",
                content_type="text/event-stream",
            )
            if state["user"] == "alice"
            else route.fulfill(body="data: []\n\n", content_type="text/event-stream")
        ),
    )

    page.goto(f"{server.url}/#/downloads")
    expect(on_screen(page, "ALICE-99")).to_be_visible()

    page.goto(f"{server.url}/#/series")
    page.get_by_role("button", name="Sort & filter").click()
    sf = page.get_by_role("dialog", name="Sort and filter")
    sf.get_by_role("combobox", name=re.compile(r"^Status\b")).select_option("miss")
    sf.get_by_role("button", name=re.compile(r"^Show \d+")).click()
    expect(page.get_by_role("button", name="Sort & filter (1)")).to_be_visible()

    # Switch proxy_user to bob and resume the hidden tab.
    state["user"] = "bob"
    state["hold_bob_downloads"] = True
    page.evaluate(
        """() => {
      Object.defineProperty(document, 'hidden', { configurable: true, get: () => true });
      document.dispatchEvent(new Event('visibilitychange'));
      Object.defineProperty(document, 'hidden', { configurable: true, get: () => false });
      document.dispatchEvent(new Event('visibilitychange'));
    }"""
    )

    expect(page.get_by_role("button", name="Sort & filter", exact=True)).to_be_visible()
    wait_until(lambda: "bob" in (page.evaluate("() => sessionStorage.getItem('ds:session:id') || ''")))

    # Re-entering Downloads with Bob's reads delayed must show zero Alice history or approvals.
    page.evaluate("location.hash = '#/downloads'")
    expect(page.get_by_role("heading", name="Downloads", exact=True)).to_be_visible()
    _until_route(page, lambda: len(held_bob) >= 2)
    expect(on_screen(page, "ALICE-99")).to_have_count(0)
    expect(page.locator("main .hrow")).to_have_count(0)
    expect(page.locator("main .ask")).to_have_count(0)

    for route in held_bob:
        try:
            route.abort()
        except Exception:
            pass
