"""What the shell gives the screens (#447): sheets, confirmations, the config save and the live downloads.

Each runs in the real page at 390px and 1280px: the shell's own exports, imported as a screen imports them. A screen
module the harness alone serves (KIT, in place of Settings') holds the buttons that open a sheet or ask a question,
so focus has somewhere to go back to; no screen of the app is needed.
"""
import json
import re

from playwright.sync_api import Page, expect

from beta_harness import (DROPPED_BY_THE_SERVER, HEADERS, MOVED_DOWNLOADS, PASTED_TITLE, SONARR_KEY, UNSHACKLE_KEY,
                          assert_accessible, configured, leaves, rich, wait_until)

SECRETS = ("sonarr_api_key", "tmdb_api_key", "unshackle_api_key", "backup_remote_secret", "backup_passphrase")  # web.py
# a screen of the harness's own: Edit opens a sheet with the arguments the test leaves in window.kit, Delete asks
KIT = """import { sheet, confirmed, skeleton, field } from 'app';
export function render(root) {
  root.innerHTML = `<div class="titlebar"><h1 class="large" id="view-h">Kit</h1></div>${skeleton(2)}<div class="stack">
    <button class="btn" type="button" data-edit>Edit</button><button class="btn" type="button" data-ask>Delete</button></div>`;
  root.addEventListener('click', e => {
    if (e.target.closest('[data-edit]')) window.opened = sheet('Cookies', `<div class="group">${field('profile', 'Profile')}</div>
      <button class="btn" data-close value="done">Done</button>`, window.kit);
    if (e.target.closest('[data-ask]')) window.answer = confirmed('Delete Harbor Lights S01E01?', 'Delete');
  });
}
"""
REFUSED = "The Sonarr URL must start with http:// or https://"  # the server's words for a bad address (web.py check_settings)
STALE = "These settings were changed elsewhere since this page was loaded. Reload the page, then make your change again."


def kit(downstream, tmp_path, page: Page):
    server = downstream(configured(tmp_path))
    server.log_in(page)
    page.route(re.compile(r"/js/settings\.js(\?.*)?$"), lambda route: route.fulfill(body=KIT, content_type="text/javascript"))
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
    edit, dialog = screen.get_by_role("button", name="Edit"), screen.get_by_role("dialog", name="Cookies")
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
    dialog.get_by_role("button", name="Done").click()  # a close button of the screen's, of no type: it closes, not submits
    expect(dialog).to_be_hidden()
    assert screen.evaluate("[opened.returnValue, window.submitted]") == ["done", None]


def test_a_sheet_shows_a_refusal_as_written_then_closes_once_done(downstream, tmp_path, screen):
    server = kit(downstream, tmp_path, screen)
    # submit saves what is typed: the server's refusal first, then a save it takes
    screen.evaluate("""() => { window.calls = 0; window.kit = { action: 'Save', submit: async form => {
      calls++; const { api, save } = await import('app'), { config } = await api('/api/state');
      await new Promise(go => { window.go = go; });
      await save(config, 'settings', { sonarr_downloads: form.profile.value, sonarr_url: calls === 1 ? 'ftp://sonarr' : config.settings.sonarr_url });
    } }; }""")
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
    ask, question = screen.locator("main").get_by_role("button", name="Delete"), screen.get_by_role("alertdialog", name="Delete Harbor Lights S01E01?")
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
    config = screen.evaluate("""async ([downloads, title]) => {
      const { api, save } = await import('app'), { config } = await api('/api/state');
      const first = await save(config, 'settings', { sonarr_downloads: downloads });
      const saved = await save(first, 'settings', { sonarr_downloads: downloads });  // on the versions the first answered
      return save(saved, 'series:900001', { title });
    }""", [MOVED_DOWNLOADS, PASTED_TITLE])
    kept[("settings", "sonarr_downloads")], kept[("series", 900001, "title")] = MOVED_DOWNLOADS, PASTED_TITLE
    after = leaves(server.config())
    assert {p: (v, after.get(p)) for p, v in kept.items() if after.get(p) != v} == {}  # no key lost, no value changed
    assert [body["changed"] for body in sent] == [["settings"], ["settings"], ["series:900001"]]
    assert not [k for body in sent for k in SECRETS if k in body.get("settings", {})]  # left out: the server keeps its own
    secrets = {v for p, v in kept.items() if p[-1] in SECRETS} | {SONARR_KEY, UNSHACKLE_KEY}
    assert not [s for body in sent for s in (*secrets, "•••") if s in json.dumps(body, ensure_ascii=False)]  # nor masked
    assert config["series"]["900001"]["title"] == PASTED_TITLE and config["versions"]  # the server's answer, stamps and all


def test_a_stale_save_is_refused_and_a_series_can_be_let_go(downstream, tmp_path, screen):
    server = downstream(configured(tmp_path))
    server.log_in(screen)
    screen.goto(server.url)
    expect(screen.get_by_role("navigation").first).to_be_visible()
    refused = screen.evaluate("""async downloads => {
      const { api, save } = await import('app'), { config } = await api('/api/state');
      await save(config, 'settings', { sonarr_downloads: downloads });  // as from another tab
      const error = await save(config, 'settings', { sonarr_downloads: '/elsewhere' }).catch(e => e);
      await save((await api('/api/state')).config, 'series:900001', null);
      return [error.status, error.message];
    }""", MOVED_DOWNLOADS)
    assert refused == [409, STALE]
    assert server.config()["settings"]["sonarr_downloads"] == MOVED_DOWNLOADS  # the other change stands
    assert 900001 not in server.config()["series"]


# every EventSource the page opens, and whether it was closed
def test_a_button_whose_work_fails_is_given_back(downstream, tmp_path, screen):
    kit(downstream, tmp_path, screen)
    heard = screen.evaluate("""async () => { const { busy } = await import('app');
      return busy(document.querySelector('[data-edit]'), 'Saving', async () => { throw new Error('No answer'); }).catch(e => e.message); }""")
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
    screen.evaluate("""async () => { const { live } = await import('app');
      window.seen = [[], []]; window.stops = seen.map(list => live(cards => list.push(cards))); }""")
    r = screen.request.post(f"{server.url}/api/download", data={"episodeIds": [1003]}, headers=HEADERS)
    assert r.ok, r.text()
    expect(downloads).to_have_accessible_name("Downloads, 1 needs you", timeout=15_000)  # its question waits
    seen = screen.evaluate("seen.map(list => list.at(-1)?.map(card => [card.sxxeyy, !!card.prompt]))")
    assert seen == [[["S01E03", True]], [["S01E03", True]]]  # both listeners, the same cards
    assert screen.evaluate("streams.length") == 1  # one stream for the badge and both
    screen.evaluate("stops.forEach(stop => stop())")
    assert screen.evaluate("streams[0].closed") is None  # the badge still listens
    assert screen.request.post(f"{server.url}/api/logout", headers=HEADERS).ok
    screen.evaluate("import('app').then(({ api }) => { api('/api/state'); })")  # the next call finds the session ended
    expect(screen.get_by_role("heading", name="DownStream")).to_be_visible()  # sign-in
    assert screen.evaluate("streams.length === 1 && streams[0].closed") is True


def test_an_approval_is_read_into_its_line_its_link_and_its_code(downstream, tmp_path, screen):
    kit(downstream, tmp_path, screen)
    read = "async message => (await import('app')).activation(message)"  # the lines sync.py approval_from_job writes
    assert screen.evaluate(read, "Approve this device\nOpen: https://example.test/activate\nCode: ABCD-1234") == {
        "text": "Approve this device", "url": "https://example.test/activate", "code": "ABCD-1234"}
    assert screen.evaluate(read, "Sign in to continue") == {"text": "Sign in to continue", "url": None, "code": None}


def test_a_stream_refused_once_the_session_ended_goes_to_sign_in(downstream, tmp_path, screen):
    server = downstream(configured(tmp_path))
    server.log_in(screen)
    screen.clock.install()
    screen.add_init_script(STREAMS)
    screen.route("**/api/runs/live", lambda route: route.fulfill(status=401))  # the server's answer to a session that ended
    screen.goto(server.url)
    expect(screen.get_by_role("navigation").first).to_be_visible()
    assert screen.request.post(f"{server.url}/api/logout", headers=HEADERS).ok
    wait_until(lambda: screen.evaluate("streams[0]?.readyState === EventSource.CLOSED"))
    screen.clock.fast_forward(5_000)  # the wait before the stream is tried again
    expect(screen.get_by_role("heading", name="DownStream")).to_be_visible()  # sign-in, with nothing pressed
