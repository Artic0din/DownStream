"""What the shell gives the screens (#447): sheets, confirmations, the config save and the live downloads.

Each runs in the real page at 390px and 1280px: the shell's own exports, imported via the Vite manifest entry URL.
Pure helper probes (activation, failed, empty) live in Vitest (frontend/src/legacy/helpers.test.ts).
"""

import json
import re

from playwright.sync_api import Page, expect

from beta_harness import (
    DROPPED_BY_THE_SERVER,
    HEADERS,
    MOVED_DOWNLOADS,
    PASSWORD,
    PASTED_TITLE,
    SONARR_KEY,
    DOWNLOADER_KEY,
    assert_accessible,
    configured,
    leaves,
    on_screen,
    rich,
    seed_downloads,
    vite_asset,
    wait_until,
)

SECRETS = (
    "sonarr_api_key",
    "tmdb_api_key",
    "downloader_api_key",
    "backup_remote_secret",
    "backup_passphrase",
)  # web.py


def _app_url() -> str:
    return vite_asset("app.js")


def _kit_source() -> str:
    return f"""import {{ sheet, confirmed, skeleton, field }} from '{_app_url()}';
export function render(root) {{
  root.innerHTML = `<div class="titlebar"><h1 class="large" id="view-h">Kit</h1></div>${{skeleton(2)}}<div class="stack">
    <button class="btn" type="button" data-edit>Edit</button><button class="btn" type="button" data-ask>Delete</button></div>`;
  root.addEventListener('click', e => {{
    if (e.target.closest('[data-edit]')) window.opened = sheet('Cookies', `<div class="group">${{field('profile', 'Profile')}}</div>
      <button class="btn" data-close value="done">Done</button>`, window.kit);
    if (e.target.closest('[data-ask]')) window.answer = confirmed('Delete Harbor Lights S01E01?', 'Delete');
  }});
}}
"""


REFUSED = (
    "The Sonarr URL must start with http:// or https://"  # the server's words for a bad address (web.py check_settings)
)
STALE = (
    "These settings were changed elsewhere since this page was loaded. Reload the page, then make your change again."
)


def kit(downstream, tmp_path, page: Page):
    server = downstream(configured(tmp_path))
    server.log_in(page)
    page.route(
        f"**{vite_asset('settings.js')}",
        lambda route: route.fulfill(body=_kit_source(), content_type="text/javascript"),
    )
    page.goto(f"{server.url}/#/settings")
    expect(page.get_by_role("heading", name="Kit")).to_be_visible()
    return server


def focused(page: Page) -> str:
    return page.evaluate("document.activeElement.textContent.trim()")


def settled(dialog) -> None:
    """Its entrance over: a scan mid-fade measures the colours half-way."""
    dialog.evaluate("d => Promise.all(d.getAnimations({ subtree: true }).map(a => a.finished))")


def test_a_sheet_takes_focus_holds_the_page_and_gives_it_back(downstream, tmp_path, screen):
    kit(downstream, tmp_path, screen)
    edit, dialog = (
        screen.get_by_role("button", name="Edit"),
        screen.get_by_role("dialog", name="Cookies"),
    )
    edit.click()
    expect(dialog).to_be_visible()
    assert focused(screen) == "Cookies"  # its title: the sheet is announced first
    settled(dialog)
    assert_accessible(screen)  # the skeleton behind it too
    link = screen.get_by_role("navigation").first.get_by_role("link").first
    assert link.evaluate("a => { a.focus(); return document.activeElement !== a }")  # the page behind is inert
    screen.keyboard.press("Escape")
    expect(dialog).to_be_hidden()
    expect(edit).to_be_focused()
    edit.click()
    dialog.get_by_role("button", name="Cancel").click()
    expect(dialog).to_be_hidden()
    expect(edit).to_be_focused()
    assert screen.evaluate("opened.returnValue") == ""  # cancelled, not done
    screen.evaluate("window.kit = { action: 'Save', submit: () => { window.submitted = true; } }")
    edit.click()
    dialog.get_by_role(
        "button", name="Done"
    ).click()  # a close button of the screen's, of no type: it closes, not submits
    expect(dialog).to_be_hidden()
    assert screen.evaluate("[opened.returnValue, window.submitted]") == ["done", None]


def test_a_sheet_shows_a_refusal_as_written_then_closes_once_done(downstream, tmp_path, screen):
    server = kit(downstream, tmp_path, screen)
    # submit saves what is typed: the server's refusal first, then a save it takes
    screen.evaluate(
        """url => { window.calls = 0; window.kit = { action: 'Save', submit: async form => {
      calls++; const { api, save } = await import(url), { config } = await api('/api/state');
      await new Promise(go => { window.go = go; });
      await save(config, 'settings', { sonarr_downloads: form.profile.value, sonarr_url: calls === 1 ? 'ftp://sonarr' : config.settings.sonarr_url });
    } }; }""",
        _app_url(),
    )
    screen.get_by_role("button", name="Edit").click()
    dialog = screen.get_by_role("dialog", name="Cookies")
    dialog.get_by_label("Profile").fill(MOVED_DOWNLOADS)
    save = dialog.get_by_role("button", name="Save")
    save.click()
    expect(save).to_have_attribute("aria-busy", "true")
    save.click(force=True)  # a second press while it works does nothing
    expect(dialog.get_by_role("button", name="Cancel")).to_have_attribute("aria-disabled", "true")
    dialog.get_by_role("button", name="Cancel").click(force=True)
    screen.keyboard.press("Escape")  # nor can it be left meanwhile: the answer would have nowhere to show
    expect(dialog).to_be_visible()
    wait_until(lambda: screen.evaluate("typeof go === 'function'"))
    screen.evaluate("go(); go = null")
    # an error of the form, the server's own words, and an alert in the sheet: the page's announcer is inert behind it
    expect(dialog.get_by_role("alert")).to_have_text(REFUSED)
    expect(dialog.get_by_role("status")).to_have_count(0)  # said once: nothing announced beside the alert
    expect(save).not_to_have_attribute("aria-busy", "true")
    assert screen.evaluate("calls") == 1
    assert server.config()["settings"]["sonarr_downloads"] != MOVED_DOWNLOADS
    save.click()
    wait_until(lambda: screen.evaluate("calls === 2 && typeof go === 'function'"))
    screen.evaluate("go(); go = null")
    expect(dialog).to_be_hidden()
    assert screen.evaluate("opened.returnValue") == "ok"
    assert server.config()["settings"]["sonarr_downloads"] == MOVED_DOWNLOADS
    expect(screen.get_by_role("button", name="Edit")).to_be_focused()


def test_a_confirmation_resolves_both_ways(downstream, tmp_path, screen):
    kit(downstream, tmp_path, screen)
    ask, question = (
        screen.locator("main").get_by_role("button", name="Delete"),
        screen.get_by_role("alertdialog", name="Delete Harbor Lights S01E01?"),
    )
    ask.click()
    expect(question).to_be_visible()
    expect(question.get_by_role("button", name="Cancel")).to_be_focused()  # the harmless choice first
    settled(question)
    assert_accessible(screen)
    question.get_by_role("button", name="Cancel").click()
    expect(question).to_be_hidden()
    assert screen.evaluate("answer") is False
    expect(ask).to_be_focused()
    ask.click()
    screen.keyboard.press("Escape")
    assert screen.evaluate("answer") is False
    ask.click()
    question.get_by_role("button", name="Delete").click()
    assert screen.evaluate("answer") is True
    expect(ask).to_be_focused()


def test_saving_a_unit_keeps_every_other_key_and_sends_no_secret(downstream, tmp_path, screen):
    server = downstream(rich(tmp_path))
    kept = {p: v for p, v in leaves(server.config()).items() if p[:2] not in DROPPED_BY_THE_SERVER and p[0] != "auth"}
    server.log_in(screen)
    sent = []
    screen.on("request", lambda r: r.method == "PUT" and sent.append(r.post_data_json))
    screen.goto(server.url)
    expect(screen.get_by_role("navigation").first).to_be_visible()
    config = screen.evaluate(
        """async ([url, downloads, title]) => {
      const { api, save } = await import(url), { config } = await api('/api/state');
      const first = await save(config, 'settings', { sonarr_downloads: `${downloads}-first` });
      const saved = await save(first, 'settings', { sonarr_downloads: downloads });  // a new value: only the first's versions pass
      return save(saved, 'series:900001', { title });
    }""",
        [_app_url(), MOVED_DOWNLOADS, PASTED_TITLE],
    )
    kept[("settings", "sonarr_downloads")], kept[("series", 900001, "title")] = (
        MOVED_DOWNLOADS,
        PASTED_TITLE,
    )
    after = leaves(server.config())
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
    # nor masked; a proxy's credentials alone go back masked, for the server to put back (web.py real_options)
    assert not [
        s for body in sent for s in (*secrets, "•••") if s in json.dumps(body, ensure_ascii=False).replace("//•••@", "")
    ]
    assert (
        config["series"]["900001"]["title"] == PASTED_TITLE and config["versions"]
    )  # the server's answer, stamps and all


def test_a_stale_save_is_refused_and_a_series_can_be_let_go(downstream, tmp_path, screen):
    server = downstream(configured(tmp_path))
    server.log_in(screen)
    screen.goto(server.url)
    expect(screen.get_by_role("navigation").first).to_be_visible()
    refused = screen.evaluate(
        """async ([url, downloads]) => {
      const { api, save } = await import(url), { config } = await api('/api/state');
      await save(config, 'settings', { sonarr_downloads: downloads });  // as from another tab
      const error = await save(config, 'settings', { sonarr_downloads: '/elsewhere' }).catch(e => e);
      await save((await api('/api/state')).config, 'series:900001', null);
      return [error.status, error.message];
    }""",
        [_app_url(), MOVED_DOWNLOADS],
    )
    assert refused == [409, STALE]
    assert server.config()["settings"]["sonarr_downloads"] == MOVED_DOWNLOADS  # the other change stands
    assert 900001 not in server.config()["series"]


# every EventSource the page opens, and whether it was closed
def test_a_button_whose_work_fails_is_given_back(downstream, tmp_path, screen):
    kit(downstream, tmp_path, screen)
    heard = screen.evaluate(
        """async url => { const { busy } = await import(url);
      return busy(document.querySelector('[data-edit]'), 'Saving', async () => { throw new Error('No answer'); }).catch(e => e.message); }""",
        _app_url(),
    )
    assert heard == "No answer"  # its screen still hears of it
    edit = screen.get_by_role("button", name="Edit")
    expect(edit).to_have_text("Edit")
    expect(edit).not_to_have_attribute("aria-busy", "true")


STREAMS = """window.streams = []; const Opened = window.EventSource;
window.EventSource = class extends Opened {
  constructor(...a) { super(...a); streams.push(this); }
  close() { this.closed = true; super.close(); }
};"""


def test_one_live_stream_feeds_every_listener_and_the_badge_until_sign_out(downstream, tmp_path, screen):
    server = downstream(configured(tmp_path))
    server.log_in(screen)
    screen.add_init_script(STREAMS)
    screen.goto(server.url)
    downloads = screen.get_by_role("navigation").first.get_by_role("link", name=re.compile(r"^Downloads\b"))
    expect(downloads).to_have_accessible_name("Downloads")
    screen.evaluate(
        """async url => { const { live } = await import(url);
      window.seen = [[], []]; window.stops = seen.map(list => live(cards => list.push(cards))); }""",
        _app_url(),
    )
    r = screen.request.post(f"{server.url}/api/ui/download", data={"episodeIds": [1003]}, headers=HEADERS)
    assert r.ok, r.text()
    expect(downloads).to_have_accessible_name("Downloads, 1 needs you", timeout=15_000)  # its question waits
    seen = screen.evaluate("seen.map(list => list.at(-1)?.map(card => [card.sxxeyy, !!card.prompt]))")
    assert seen == [
        [["S01E03", True]],
        [["S01E03", True]],
    ]  # both listeners, the same cards
    assert screen.evaluate("streams.length") == 1  # one stream for the badge and both
    screen.evaluate("stops.forEach(stop => stop())")
    assert screen.evaluate("streams[0].closed") is None  # the badge still listens
    assert screen.request.post(f"{server.url}/api/logout", headers=HEADERS).ok
    screen.evaluate("url => import(url).then(({ api }) => { api('/api/state'); })", _app_url())
    expect(screen.get_by_role("heading", name="DownStream")).to_be_visible()  # sign-in
    assert screen.evaluate("streams.length === 1 && streams[0].closed") is True


def test_a_busy_button_holds_its_form_and_keeps_its_name(downstream, tmp_path, screen):
    kit(downstream, tmp_path, screen)
    seen = screen.evaluate(
        """async url => { const { busy, LATE, ic } = await import(url), main = document.querySelector('main');
      main.insertAdjacentHTML('beforeend', `<form><button type="button" class="icon-btn" aria-label="Stop Harbor Lights S01E04">${ic('stop')}</button>
        <button type="button" class="btn">Import</button><a href="#/downloads" aria-disabled="true">Log</a></form>`);
      const [stop, other] = main.querySelectorAll('form button'), link = main.querySelector('form a');
      let pressed = 0, go;
      other.addEventListener('click', () => pressed++);
      const done = busy(stop, 'Stopping', () => new Promise(resolve => { go = resolve; }));
      other.click(); link.click();
      const held = [pressed, stop.getAttribute('aria-label')];
      go(LATE); await done; other.click();
      return [...held, pressed, stop.getAttribute('aria-label'), location.hash]; }""",
        _app_url(),
    )
    assert seen == [
        0,
        "Stopping",
        1,
        "Stop Harbor Lights S01E04",
        "#/settings",
    ]  # held while it works; a link that is off goes nowhere


def test_saving_a_list_section_replaces_the_list(downstream, tmp_path, screen):
    server = downstream(rich(tmp_path))
    server.log_in(screen)
    screen.goto(server.url)
    expect(screen.get_by_role("navigation").first).to_be_visible()
    assert server.config()["tmdb_countries"] != ["AU"]
    saved = screen.evaluate(
        """async url => { const { api, save } = await import(url), { config } = await api('/api/state');
      return (await save(config, 'tmdb_countries', ['AU'])).tmdb_countries; }""",
        _app_url(),
    )
    assert saved == ["AU"] and server.config()["tmdb_countries"] == ["AU"]


def test_a_sheet_carries_what_is_said_and_a_change_of_view_closes_it(downstream, tmp_path, screen):
    kit(downstream, tmp_path, screen)
    app_url = _app_url()
    screen.evaluate("window.kit = {}")
    screen.get_by_role("button", name="Edit").click()
    expect(screen.get_by_role("dialog", name="Cookies")).to_be_visible()
    screen.evaluate(
        "url => import(url).then(({ say }) => say('Copied'))",
        app_url,
    )  # the page behind a sheet is inert: it is said in the sheet
    expect(screen.get_by_role("dialog").get_by_role("status")).to_have_text("Copied")
    screen.evaluate(
        "url => import(url).then(({ sheet }) => { window.opened = sheet('Second', '<p>Its body</p>'); })",
        app_url,
    )  # takes its place
    expect(screen.get_by_role("dialog")).to_have_count(1)
    expect(screen.get_by_role("dialog", name="Second")).to_be_visible()
    screen.evaluate(
        "url => import(url).then(({ say, sheet }) => { say('Step one done'); sheet('Third', '<p>Its body</p>'); })",
        app_url,
    )
    expect(screen.get_by_role("dialog").get_by_role("status")).to_have_text("Step one done")  # said, then drawn afresh
    screen.evaluate("url => import(url).then(({ say }) => { say('Saved'); opened.close(); })", app_url)
    expect(screen.locator("body > #live")).to_have_text("Saved")
    screen.get_by_role("button", name="Edit").click()
    expect(screen.get_by_role("dialog", name="Cookies")).to_be_visible()
    screen.evaluate("opened.addEventListener('close', () => { window.heard = true; }, { once: true })")
    screen.evaluate("location.hash = '#/downloads'")
    wait_until(lambda: screen.evaluate("window.heard === true"))  # its screen hears of it before it goes


def test_a_question_left_by_a_change_of_view_is_answered_no(downstream, tmp_path, screen):
    kit(downstream, tmp_path, screen)
    screen.locator("main").get_by_role("button", name="Delete").click()
    expect(screen.get_by_role("alertdialog")).to_be_visible()
    screen.evaluate("void answer.then(said => { window.said = said; }); location.hash = '#/downloads'")
    wait_until(lambda: screen.evaluate("window.said === false"))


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
    expect(screen.get_by_role("heading", name="DownStream")).to_be_visible()  # sign-in, with nothing pressed


def _until_route(page: Page, check, timeout_ms: int = 5_000) -> None:
    """Pump Playwright's event loop while waiting on an intercepted route."""
    for _ in range(timeout_ms // 50):
        if check():
            return
        page.wait_for_timeout(50)
    raise AssertionError(f"route condition still not true after {timeout_ms} ms")


def test_session_boundary_clears_held_refresh_downloads_and_setup_drafts(downstream, tmp_path, page: Page):
    seed_downloads(tmp_path)
    server = downstream(configured(tmp_path))
    server.log_in(page)
    app_url = _app_url()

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

    def handle_state(route):
        if phase["stage"] == "hold_state":
            held_state.append(route)
            return
        resp = route.fetch()
        body = resp.json()
        if phase["stage"] == "needs_signin":
            body["authentication"] = {
                **body.get("authentication", {}),
                "ATVP": {**body.get("authentication", {}).get("ATVP", {}), "needs_user_action": True},
            }
        route.fulfill(response=resp, json=body)

    def handle_busy(route):
        if phase["stage"] == "session2_delayed":
            held_session2.append(route)
            return
        resp = route.fetch()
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
        if phase["stage"] == "session2_delayed":
            held_session2.append(route)
            return
        route.continue_()

    page.route(re.compile(r"/api/state$"), handle_state)
    page.route(re.compile(r"/api/busy$"), handle_busy)
    page.route(re.compile(r"/api/(?:runs|leftovers)$"), handle_runs_or_leftovers)
    page.route(
        re.compile(r"/api/runs/live$"),
        lambda route: (
            route.fulfill(
                body=f"data: {json.dumps([old_live_card])}\n\n",
                content_type="text/event-stream",
            )
            if phase["stage"] != "session2_delayed"
            else route.fulfill(body="data: []\n\n", content_type="text/event-stream")
        ),
    )

    # 1. Same-session reload on Series restores filter and view state.
    page.goto(f"{server.url}/#/series")
    page.get_by_label("Show").select_option("miss")
    page.get_by_role("button", name="List").click()
    page.reload()
    expect(page.get_by_label("Show")).to_have_value("miss")
    expect(page.get_by_role("button", name="List")).to_have_attribute("aria-pressed", "true")

    # 2. Hold a /api/state refresh across a config save: saved config must outlast the older refresh.
    phase["stage"] = "hold_state"
    page.evaluate("url => import(url).then(({ state }) => { window.__heldState = state(); })", app_url)
    _until_route(page, lambda: len(held_state) == 1)
    stale_answer = held_state[0].fetch().json()
    saved_path = page.evaluate(
        """async ([url, downloads]) => {
      const { S, save } = await import(url);
      const saved = await save(S.config, 'settings', { sonarr_downloads: downloads });
      return saved.settings.sonarr_downloads;
    }""",
        [app_url, MOVED_DOWNLOADS],
    )
    assert saved_path == MOVED_DOWNLOADS
    held_state.pop(0).fulfill(json=stale_answer)
    page.evaluate("() => window.__heldState")
    assert (
        page.evaluate("url => import(url).then(m => m.S.config.settings.sonarr_downloads)", app_url) == MOVED_DOWNLOADS
    )

    # 3. Series Setup stores sign-in return draft in memory (never sessionStorage).
    phase["stage"] = "needs_signin"
    page.evaluate("url => import(url).then(({ state }) => state())", app_url)
    page.goto(f"{server.url}/#/series/900002")
    page.get_by_role("button", name="Choose Service").click()
    page.get_by_role("dialog").get_by_role("button", name="Apple TV+").click()
    sign_in_link = page.get_by_role("link", name="Sign In to Apple TV+")
    expect(sign_in_link).to_be_visible()
    sign_in_link.click()
    expect(page.get_by_role("heading", name="Services", exact=True)).to_be_visible()
    setup_storage_keys = page.evaluate("() => Object.keys(sessionStorage).filter(k => k.startsWith('ds:setup:'))")
    assert setup_storage_keys == []
    # Same-session return to Setup restores the in-memory draft (Apple TV+ stays selected),
    # then re-stores a draft before signing out so Session 2 must prove it was cleared.
    page.goto(f"{server.url}/#/series/900002/setup")
    expect(page.get_by_role("button", name="Service Apple TV+")).to_be_visible()
    page.evaluate(
        "url => import(url).then(({ setSetupDraft }) => setSetupDraft(900002, { service: 'ATVP', title: 'Old Session Draft' }))",
        app_url,
    )

    # 4. Downloads populates module-level history, approvals, and live rows in Session 1.
    page.goto(f"{server.url}/#/downloads")
    expect(on_screen(page, "OLD-1234")).to_be_visible()
    expect(on_screen(page, "Harbor Lights").first).to_be_visible()

    # 5. Mount Series (so its leave() writes ds:series:state), hold its refresh, and sign out.
    phase["stage"] = "hold_state"
    page.goto(f"{server.url}/#/series")
    expect(page.get_by_label("Show")).to_have_value("miss")
    _until_route(page, lambda: len(held_state) == 1)
    page.evaluate("url => import(url).then(({ session }) => session.signOut())", app_url)
    expect(page.get_by_label("Password")).to_be_visible()

    # Critical ordering: ds:* sessionStorage keys must be empty AFTER series.js leave() ran.
    remaining_ds_keys = page.evaluate("() => Object.keys(sessionStorage).filter(k => k.startsWith('ds:'))")
    assert remaining_ds_keys == []

    # Release the stale held refresh from Session 1; it must not leak into Session 2.
    if held_state:
        try:
            held_state.pop(0).fulfill(json=stale_answer)
        except Exception:
            held_state.clear()
    assert page.evaluate("url => import(url).then(({ S }) => S === null)", app_url)

    # 6. Sign in to Session 2 with Downloads reads delayed: zero previous-session rows, approvals, or drafts.
    phase["stage"] = "session2_delayed"
    page.get_by_label("Password").fill(PASSWORD)
    page.get_by_role("button", name="Sign In").click()
    expect(page.get_by_role("heading", name="Series", exact=True)).to_be_visible()
    expect(page.get_by_label("Show")).to_have_value("")
    expect(page.get_by_role("button", name="List")).to_have_attribute("aria-pressed", "false")

    page.evaluate("location.hash = '#/downloads'")
    expect(page.get_by_role("heading", name="Downloads", exact=True)).to_be_visible()
    _until_route(page, lambda: len(held_session2) >= 2)
    expect(on_screen(page, "OLD-1234")).to_have_count(0)
    expect(page.locator("main .hrow")).to_have_count(0)
    expect(page.locator("main .ask")).to_have_count(0)

    page.evaluate("location.hash = '#/series/900002'")
    expect(page.get_by_role("button", name="Choose Service")).to_be_visible()
    expect(page.get_by_role("link", name="Sign In to Apple TV+")).to_have_count(0)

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
    page.route(re.compile(r"/api/(?:runs|leftovers)$"), handle_runs_or_leftovers)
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
    page.get_by_label("Show").select_option("miss")
    expect(page.get_by_label("Show")).to_have_value("miss")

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

    expect(page.get_by_label("Show")).to_have_value("")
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
