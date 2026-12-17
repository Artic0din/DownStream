"""#168, each at 390px and 1280px: the installable app and its push-only service worker taking over from the retired
one, the Inbox (what waits first, Mark All Read, Clear), notification destinations edited while the page only sees them
masked, and this device's Web Push on, off and revoked. The browser's push service is faked in the page: Chromium
offline has none to subscribe to."""

import re
from datetime import datetime, timedelta, timezone

from playwright.sync_api import Page, expect

from beta_harness import FAILED_RUN, PASSWORD, assert_accessible, configured, on_screen, wait_until

RETIRED = (
    'self.addEventListener("install", () => self.skipWaiting());\n'
    'self.addEventListener("activate", e => e.waitUntil(self.registration.unregister()));\n'
)  # the worker DownStream served before #168
TELEGRAM = "tgram://123456:AAH-secret-token/987654"
HOOK = "json://localhost/hook"
ENDPOINT = "https://push.example/this-device"
# PushManager and the permission prompt, answered in the page: __grant is what the next prompt answers
FAKE_PUSH = (
    """(() => {
  let sub = null, perm = 'default';
  const made = endpoint => ({ endpoint, toJSON: () => ({ endpoint, keys: { p256dh: 'k', auth: 'a' } }),
    unsubscribe: async () => { sub = null; return true; } });
  PushManager.prototype.getSubscription = async function () { return sub; };
  PushManager.prototype.subscribe = async function () { return sub = made('%s'); };
  Object.defineProperty(Notification, 'permission', { configurable: true, get: () => perm });
  Notification.requestPermission = async () => perm = window.__grant || 'granted';
})()"""
    % ENDPOINT
)


def inbox_link(page: Page):
    return page.get_by_role("link", name=re.compile(r"^Inbox\b"))  # the sidebar's, or on a phone the header's


def test_the_app_installs_and_its_worker_replaces_the_retired_one_caching_nothing(downstream, tmp_path, screen):
    server = downstream(configured(tmp_path))
    server.log_in(screen)
    retired = []
    screen.context.route(
        "**/sw.js",
        lambda route: (retired.append(1), route.fulfill(body=RETIRED, content_type="text/javascript"))[1],
    )
    screen.goto(server.url)
    expect(screen.locator('link[rel="manifest"]')).to_have_attribute("href", "/manifest.webmanifest")
    expect(screen.get_by_role("heading", name="Managed", exact=True)).to_be_visible()
    wait_until(lambda: bool(retired))
    # the retired worker installs, then takes itself away: nothing controls the page
    screen.wait_for_function("() => navigator.serviceWorker.getRegistrations().then(r => r.length === 0)")
    screen.context.unroute("**/sw.js")
    api = []
    screen.on("response", lambda r: api.append(r) if "/api/" in r.url else None)
    screen.reload()
    screen.wait_for_function(
        "() => navigator.serviceWorker.controller?.scriptURL.endsWith('/sw.js')"
    )  # the new one claims
    screen.reload()  # now under the worker: every request still goes to the server
    expect(screen.get_by_role("heading", name="Managed", exact=True)).to_be_visible()
    assert screen.evaluate("navigator.serviceWorker.controller.scriptURL").endswith("/sw.js")
    assert screen.evaluate("caches.keys()") == []
    assert api and not [r.url for r in api if r.from_service_worker]
    manifest = screen.request.get(f"{server.url}/manifest.webmanifest")
    assert manifest.ok and manifest.json()["display"] == "standalone"


def test_the_inbox_shows_what_waits_first_and_marks_read_and_clears(downstream, tmp_path, screen):
    server = downstream(configured(tmp_path), sweep=False)  # a swept S01E04 would add another question to this inbox
    sync = server.web.sonarr_sync
    past = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
    sync.inbox_add(
        "warning",
        "ATVP already answered",
        "Done",
        action={"kind": "input", "id": "done1", "run": "20260410-120000-111-S01E01", "done": True},
    )
    sync.change_inbox(lambda box: (box["items"][0].__setitem__("at", past), box.update(read_at=past)))
    sync.inbox_add("success", "Downloaded: Harbor Lights S01E01", "Aired yesterday")
    sync.inbox_add(
        "warning", "ATVP asks you something", "Enter the code", action={"kind": "input", "id": "q1", "run": FAILED_RUN}
    )
    sync.inbox_add("warning", "Choose an audio language", "Pick track", action={"kind": "confirm-audio", "id": "a1"})
    sync.inbox_add("warning", "Relay needs sign in", "Sign in", action={"kind": "input", "id": "r2"})
    server.log_in(screen)
    screen.goto(server.url)
    expect(inbox_link(screen)).to_have_accessible_name("Inbox, 4 unread")
    inbox_link(screen).click()
    expect(screen.get_by_role("heading", name="Inbox", level=1)).to_be_visible()
    waiting = screen.get_by_role("region", name="Waiting for You")
    expect(waiting.get_by_role("link", name=re.compile("ATVP asks you something"))).to_have_attribute(
        "href", "#/downloads"
    )
    expect(waiting.get_by_role("link", name=re.compile("Choose an audio language"))).to_have_attribute(
        "href", "#/downloads/languages"
    )
    expect(waiting.get_by_role("link", name=re.compile("Relay needs sign in"))).to_have_attribute("href", "#/services")
    notes = screen.get_by_role("region", name="Notifications")
    expect(on_screen(notes, "Downloaded: Harbor Lights S01E01")).to_be_visible()
    expect(notes.get_by_role("link", name=re.compile("ATVP already answered"))).to_have_attribute(
        "href", "#/downloads/log/20260410-120000-111-S01E01"
    )
    assert_accessible(screen)

    screen.get_by_role("button", name="Mark All Read").click()
    expect(inbox_link(screen)).to_have_accessible_name("Inbox")
    expect(screen.get_by_role("button", name="Mark All Read")).to_have_attribute("aria-disabled", "true")
    assert sync.read_inbox()["read_at"] > past

    screen.get_by_role("button", name="Clear").click()
    screen.get_by_role("alertdialog", name="Clear Notifications?").get_by_role("button", name="Clear").click()
    expect(screen.locator("#live")).to_have_text("Notifications cleared")
    expect(on_screen(screen, "Downloaded: Harbor Lights S01E01")).to_have_count(0)
    expect(on_screen(screen, "ATVP already answered")).to_have_count(0)
    expect(on_screen(screen, "ATVP asks you something")).to_be_visible()  # a question still waiting stays
    expect(screen.get_by_role("button", name="Mark All Read")).to_be_visible()
    expect(screen.get_by_role("button", name="Clear")).to_have_count(0)
    assert [i["title"] for i in sync.read_inbox()["items"]] == [
        "Relay needs sign in",
        "Choose an audio language",
        "ATVP asks you something",
    ]
    expect(screen.get_by_role("alertdialog")).to_be_hidden()
    assert_accessible(screen)
    waiting.get_by_role("link", name=re.compile("ATVP asks you something")).click()
    expect(screen).to_have_url(re.compile(r"#/downloads$"))


def test_destinations_are_edited_and_tested_while_the_page_sees_them_masked(downstream, tmp_path, screen, monkeypatch):
    server = downstream(
        {**configured(tmp_path), "notifications": {"targets": [{"url": TELEGRAM, "levels": ["error"]}]}}
    )
    sent = []
    monkeypatch.setattr(server.web.sonarr_sync, "send_to", lambda url, *a, **kw: sent.append(url) or "")
    saved = lambda: server.config()["notifications"]
    server.log_in(screen)
    screen.goto(f"{server.url}/#/settings/automation")
    screen.get_by_role("link", name="Notifications").click()
    expect(screen.get_by_role("heading", name="Notifications", level=1)).to_be_visible()
    destinations = screen.get_by_role("region", name="Destinations")
    expect(on_screen(destinations, "tgram://•••")).to_be_visible()
    assert "secret-token" not in screen.content()
    assert_accessible(screen)

    destinations.get_by_role("button", name=re.compile(r"^tgram:")).click()
    sheet = screen.get_by_role("dialog", name="Destination")
    sheet.get_by_role("switch", name="Warnings").check()
    sheet.get_by_role("button", name="Save").click()
    wait_until(lambda: saved()["targets"] == [{"url": TELEGRAM, "levels": ["warning", "error"]}])

    destinations.get_by_role("button", name="Add Destination").click()
    sheet = screen.get_by_role("dialog", name="Add Destination")
    sheet.get_by_label("URL").fill(HOOK)
    sheet.get_by_role("button", name="Add").click()
    wait_until(lambda: [t["url"] for t in saved()["targets"]] == [TELEGRAM, HOOK])
    expect(sheet).to_be_hidden()

    destinations.get_by_role("button", name="Test").click()
    expect(on_screen(destinations, "Sent")).to_have_count(2)
    assert sorted(sent) == sorted([TELEGRAM, HOOK])  # sent side by side; the masked one as saved

    messages = screen.locator("form[data-messages]")
    messages.get_by_role("switch", name="Warnings").uncheck()
    messages.get_by_label("From").fill("23:00")
    messages.get_by_label("To").fill("07:00")
    messages.get_by_role("switch", name="Low Disk Space").uncheck()
    messages.get_by_role("button", name="Save").click()
    wait_until(lambda: saved()["quiet"] == {"from": "23:00", "to": "07:00"})
    assert (saved()["warning"], saved()["events"]["disk"], saved()["events"]["down"]) == (False, False, True)

    destinations.get_by_role("button", name=re.compile(r"^json:")).click()
    screen.get_by_role("button", name="Remove Destination").click()
    screen.get_by_role("alertdialog", name="Remove Destination?").get_by_role("button", name="Remove").click()
    wait_until(lambda: saved()["targets"] == [{"url": TELEGRAM, "levels": ["warning", "error"]}])
    assert "•••" not in (server.data / "config.yaml").read_text()  # never saved masked
    expect(screen.get_by_role("dialog")).to_be_hidden()
    assert_accessible(screen)


def test_this_device_turns_push_on_and_off_and_sees_it_revoked(downstream, tmp_path, screen, monkeypatch):
    server = downstream(configured(tmp_path))
    push = server.web.sonarr_sync.PUSH
    monkeypatch.setattr(push, "send", lambda *a: 1)
    screen.add_init_script(FAKE_PUSH)
    server.log_in(screen)
    screen.goto(f"{server.url}/#/settings/notifications")
    switch = screen.get_by_role("region", name="This Device").get_by_role("switch", name="Notifications")
    expect(switch).not_to_be_checked()
    assert_accessible(screen)

    switch.click()
    expect(switch).to_be_checked()
    wait_until(lambda: [s["endpoint"] for s in push.subscriptions()] == [ENDPOINT])
    screen.get_by_role("button", name="Send a Test").click()
    expect(screen.locator("#live")).to_have_text("Test sent to this device")
    switch.click()
    expect(switch).not_to_be_checked()
    expect(switch).to_be_enabled()
    wait_until(lambda: push.subscriptions() == [])

    for revoke, body in (
        ("/api/logout-others", {}),
        ("/api/password", {"current": PASSWORD, "new": f"{PASSWORD}-new"}),
    ):
        switch.click()
        wait_until(lambda: [s["endpoint"] for s in push.subscriptions()] == [ENDPOINT])  # its request landed first
        expect(switch).to_be_enabled()
        r = screen.request.post(f"{server.url}{revoke}", data=body, headers={"X-DownStream": "1"})
        assert r.ok, r.text()
        screen.evaluate("location.hash = '#/settings/automation'")
        screen.get_by_role("link", name="Notifications").click()
        expect(
            switch
        ).not_to_be_checked()  # this browser still holds its subscription; the server no longer sends to it
    assert push.subscriptions() == []

    screen.evaluate("window.__grant = 'denied'")
    switch.click()
    expect(on_screen(screen, "Notifications weren’t allowed in this browser.")).to_be_visible()
    expect(on_screen(screen.get_by_role("region", name="This Device"), "Blocked in Browser Settings")).to_be_visible()
    assert_accessible(screen)


def test_a_browser_without_push_says_so(downstream, tmp_path, page: Page):
    server = downstream(configured(tmp_path))
    page.add_init_script("delete window.PushManager")
    server.log_in(page)
    page.goto(f"{server.url}/#/settings/notifications")
    expect(on_screen(page.get_by_role("region", name="This Device"), "Not Supported")).to_be_visible()


def test_omitted_target_levels_and_numeric_quiet_hours_render_without_clearing(downstream, tmp_path, page: Page):
    server = downstream(configured(tmp_path))
    cfg = server.config()
    cfg["notifications"] = {"targets": [{"url": TELEGRAM}], "quiet": {"from": 1320, "to": 420}}
    server.web.write_config(cfg)
    server.log_in(page)
    page.goto(f"{server.url}/#/settings/notifications")
    destinations = page.get_by_role("region", name="Destinations")
    target_btn = destinations.get_by_role("button", name=re.compile(r"^tgram:"))
    expect(target_btn).to_contain_text("All")
    target_btn.click()
    sheet = page.get_by_role("dialog")
    for label in ("Downloaded", "Warnings", "Failures"):
        expect(sheet.get_by_role("switch", name=label)).to_be_checked()
    sheet.get_by_role("button", name="Cancel").click()
    expect(sheet).to_be_hidden()
    quiet_region = page.get_by_role("region", name="Quiet Hours")
    expect(quiet_region.get_by_label("From")).to_have_value("22:00")
    expect(quiet_region.get_by_label("To")).to_have_value("07:00")

    destinations.get_by_role("button", name="Add Destination").click()
    add_sheet = page.get_by_role("dialog", name="Add Destination")
    add_sheet.get_by_label("URL").fill(HOOK)
    add_sheet.get_by_role("button", name="Add").click()
    wait_until(lambda: [t["url"] for t in server.config()["notifications"]["targets"]] == [TELEGRAM, HOOK])
    expect(add_sheet).to_be_hidden()
    assert server.config()["notifications"].get("quiet") == {"from": "22:00", "to": "07:00"}

    messages = page.locator("form[data-messages]")
    messages.get_by_role("region", name="Alerts").get_by_role("switch", name="Low Disk Space").click()
    messages.get_by_role("button", name="Save").click()
    wait_until(lambda: server.config()["notifications"].get("events", {}).get("disk") is False)
    assert server.config()["notifications"].get("quiet") == {"from": "22:00", "to": "07:00"}


def test_unchanged_inbox_refresh_keeps_focus_and_inflight_save_keeps_newer_edits(downstream, tmp_path, page: Page):
    server = downstream(configured(tmp_path), sweep=False)  # a swept S01E04 would add another question to this inbox
    sync = server.web.sonarr_sync
    sync.inbox_add(
        "warning", "ATVP asks you something", "Enter code", action={"kind": "input", "id": "q1", "run": FAILED_RUN}
    )
    page.add_init_script(
        """(() => {
  const orig = window.setInterval;
  window.__inboxTicks = [];
  window.setInterval = (fn, ms, ...args) => {
    if (ms === 15000) window.__inboxTicks.push(fn);
    return orig(fn, ms, ...args);
  };
})();"""
    )
    server.log_in(page)
    page.goto(f"{server.url}/#/inbox")
    first_link = page.get_by_role("region", name="Waiting for You").get_by_role(
        "link", name=re.compile("ATVP asks you something")
    )
    expect(first_link).to_be_visible()
    first_link.focus()
    assert page.evaluate("(window.__focused = document.activeElement) !== null")

    inbox_responses = []
    page.on("response", lambda r: inbox_responses.append(r.status) if r.url.endswith("/api/inbox") else None)
    before = len(inbox_responses)
    page.evaluate("window.__inboxTicks.at(-1)()")
    wait_until(lambda: len(inbox_responses) > before)
    assert page.evaluate("document.activeElement === window.__focused")

    sync.inbox_add("success", "Downloaded: Another Episode", "Just finished")
    before = len(inbox_responses)
    page.evaluate("window.__inboxTicks.at(-1)()")
    wait_until(lambda: len(inbox_responses) > before)
    expect(on_screen(page, "Downloaded: Another Episode")).to_be_visible()

    page.goto(f"{server.url}/#/settings/notifications")
    messages = page.locator("form[data-messages]")
    expect(messages).to_be_visible()
    page.evaluate(
        """(() => {
  const orig = window.fetch.bind(window);
  window.__holdNextPut = true;
  window.fetch = async (input, init) => {
    if (window.__holdNextPut && String(input).endsWith('/api/ui/config') && init?.method === 'PUT') {
      window.__holdNextPut = false;
      const responsePromise = orig(input, init);
      await new Promise(resolve => { window.__releasePut = resolve; });
      return responsePromise;
    }
    return orig(input, init);
  };
})();"""
    )
    messages.get_by_role("switch", name="Warnings").click()
    save_btn = messages.get_by_role("button", name="Save")
    expect(save_btn).to_be_enabled()
    save_btn.click()
    page.wait_for_function("() => typeof window.__releasePut === 'function'")

    messages.get_by_role("switch", name="Low Disk Space").click()
    page.evaluate("window.__releasePut()")
    save_again = messages.locator(".formfoot button")
    expect(save_again).to_be_enabled()
    expect(save_again).not_to_have_attribute("aria-busy", "true")
    expect(page.locator("#live")).not_to_have_text("Saved")

    save_again.click()
    expect(page.locator("#live")).to_have_text("Saved")
    expect(save_again).to_be_disabled()
    wait_until(
        lambda: (
            server.config()["notifications"].get("warning") is False
            and server.config()["notifications"].get("events", {}).get("disk") is False
        )
    )
