"""Browser security tests (#308): strict CSP enforcement without UI violations, plus DOM XSS sink escaping."""

import json
import re

import pytest
from playwright.sync_api import Page, expect

from beta_harness import (
    FAILED_RUN,
    configured,
    on_screen,
    seed_downloads,
    wait_until,
)

SKIPPED_TRANSITION = "Transition was skipped. New ViewTransition started"
PUSH_ENDPOINT = "https://push.example/csp-check"
FAKE_PUSH_SCRIPT = (
    """(() => {
  let sub = null, perm = 'default';
  const made = endpoint => ({ endpoint, toJSON: () => ({ endpoint, keys: { p256dh: 'k', auth: 'a' } }),
    unsubscribe: async () => { sub = null; return true; } });
  PushManager.prototype.getSubscription = async function () { return sub; };
  PushManager.prototype.subscribe = async function () { return sub = made('%s'); };
  Object.defineProperty(Notification, 'permission', { configurable: true, get: () => perm });
  Notification.requestPermission = async () => perm = 'granted';
})()"""
    % PUSH_ENDPOINT
)


def _install_csp_collector(page: Page) -> list[str]:
    errors: list[str] = []

    def on_error(err) -> None:
        text = str(err)
        if SKIPPED_TRANSITION not in text:
            errors.append(text)

    page.on("pageerror", on_error)
    page.add_init_script(
        """
        window.__cspViolations = [];
        document.addEventListener('securitypolicyviolation', e => {
            window.__cspViolations.push({
                violatedDirective: e.violatedDirective,
                effectiveDirective: e.effectiveDirective,
                blockedURI: e.blockedURI,
                sourceFile: e.sourceFile,
                lineNumber: e.lineNumber,
            });
        });
        """
    )
    return errors


@pytest.mark.browser_context_args(service_workers="allow")
def test_strict_csp_allows_ui_sse_terminal_ws_pwa_and_blocks_injections(downstream, tmp_path, page: Page):
    page_errors = _install_csp_collector(page)
    page.add_init_script(FAKE_PUSH_SCRIPT)
    art_url = "http://art.test/fanart.svg"
    page.route(
        art_url,
        lambda route: route.fulfill(
            body='<svg xmlns="http://www.w3.org/2000/svg" width="320" height="180"><rect width="320" height="180" fill="#1d3557"/></svg>',
            content_type="image/svg+xml",
        ),
    )
    server = downstream(configured(tmp_path))
    seed_downloads(server.data)
    server.sonarr.changed[1] = {
        "images": [
            {"coverType": "fanart", "remoteUrl": art_url},
            {"coverType": "poster", "remoteUrl": art_url},
        ]
    }
    live_run = {
        "id": "run-live-csp-1",
        "series": "Harbor Lights",
        "tvdbId": 900001,
        "sxxeyy": "S01E03",
        "title": "Episode 3",
        "episodeId": 1003,
        "service": "ATVP",
        "kind": "auto",
        "started": "2026-12-05T09:00:00+00:00",
        "outcome": "running",
        "step": "downloading",
        "live": {"progress": 42, "speed": "10 MB/s", "completed_tracks": 1, "total_tracks": 2},
    }
    page.route(
        re.compile(r"/api/runs/live$"),
        lambda route: route.fulfill(
            status=200,
            body=f"data: {json.dumps([live_run])}\n\n",
            content_type="text/event-stream",
        ),
    )
    server.log_in(page)

    with page.expect_response(re.compile(r"/api/runs/live$")):
        page.goto(f"{server.url}/#/")
    expect(page.get_by_role("heading", name="Home", exact=True)).to_be_visible()
    expect(on_screen(page, "Downloading · 42%")).to_be_visible()
    page.goto(f"{server.url}/#/series")
    expect(page.get_by_role("heading", name="Library", exact=True)).to_be_visible()
    page.wait_for_function("() => navigator.serviceWorker.getRegistrations().then(r => r.length > 0)")

    page.goto(f"{server.url}/#/series/900001")
    expect(page.get_by_role("heading", name="Harbor Lights", exact=True)).to_be_visible()
    expect(page.get_by_role("img", name="Downloading 42%")).to_be_visible()

    page.goto(f"{server.url}/#/downloads")
    expect(page.get_by_role("progressbar", name="Harbor Lights S01E03")).to_be_visible()

    page.goto(f"{server.url}/#/downloads/log/{FAILED_RUN}")
    expect(page.locator(f"#log-{FAILED_RUN}")).to_contain_text("session expired")

    for route, heading in (
        ("downloads/stats", "Stats"),
        ("settings/quality", "Quality"),
        ("services", "Services"),
        ("settings", "Settings"),
    ):
        page.goto(f"{server.url}/#/{route}")
        expect(page.get_by_role("heading", name=heading, exact=True)).to_be_visible()

    # Legacy #/inbox opens the Notification Bell overlay over Home.
    page.goto(f"{server.url}/#/inbox")
    bell = page.get_by_role("dialog", name="Notifications")
    expect(bell).to_be_visible()
    bell.get_by_role("button", name="Close").click()
    expect(bell).to_be_hidden()

    # Exercise PushManager registration flow under strict CSP.
    page.goto(f"{server.url}/#/settings/notifications")
    expect(page.get_by_role("heading", name="Notifications", exact=True)).to_be_visible()
    push_switch = page.get_by_role("region", name="This Device").get_by_role("switch", name="Notifications")
    expect(push_switch).not_to_be_checked()
    push_switch.click()
    expect(push_switch).to_be_checked()
    wait_until(lambda: [s["endpoint"] for s in server.web.sonarr_sync.PUSH.subscriptions()] == [PUSH_ENDPOINT])

    # Exercise CSSOM drag gesture (drag.js element.style.* is allowed by style-src-attr 'none').
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(f"{server.url}/#/series/900001")
    expect(page.get_by_role("heading", name="Harbor Lights", exact=True)).to_be_visible()
    page.get_by_role("button", name="Series Settings").click()
    sheet = page.get_by_role("dialog", name="Harbor Lights Settings")
    expect(sheet.locator(".grab")).to_be_visible()
    box = sheet.locator(".grab").bounding_box()
    assert box is not None
    page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
    page.mouse.down()
    page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2 + 40)
    assert sheet.evaluate("d => d.style.translate") != ""
    page.mouse.up()
    page.keyboard.press("Escape")

    violations = page.evaluate("() => window.__cspViolations")
    assert violations == [], f"Unexpected CSP violations during normal UI navigation: {violations}"
    assert page_errors == [], f"Unexpected page errors during normal UI navigation: {page_errors}"

    result = page.evaluate(
        """() => new Promise(resolve => {
            window.__cspViolations = [];
            window.__cspBypass = false;
            window.__inlineHandlerBypass = false;
            window.__evalBypass = false;
            const s = document.createElement('script');
            s.textContent = 'window.__cspBypass = true;';
            document.body.appendChild(s);
            const st = document.createElement('style');
            st.textContent = 'body { outline: 1px solid red; }';
            document.body.appendChild(st);
            const styled = document.createElement('div');
            styled.setAttribute('style', 'color: rgb(255, 0, 123);');
            document.body.appendChild(styled);
            const inlineStyleApplied = getComputedStyle(styled).color === 'rgb(255, 0, 123)';
            styled.remove();
            const img = document.createElement('img');
            img.setAttribute('onerror', 'window.__inlineHandlerBypass = true;');
            img.src = '/nonexistent-csp-probe.png';
            document.body.appendChild(img);
            setTimeout(() => {
                let evalBlocked = false;
                try {
                    new Function('window.__evalBypass = true;')();
                } catch {
                    evalBlocked = true;
                }
                resolve({
                    cspBypass: window.__cspBypass,
                    inlineHandlerBypass: window.__inlineHandlerBypass,
                    inlineStyleApplied,
                    evalBypass: window.__evalBypass,
                    evalBlocked,
                });
            }, 0);
        })"""
    )
    assert result["cspBypass"] is False
    assert result["inlineHandlerBypass"] is False
    assert result["inlineStyleApplied"] is False
    assert result["evalBypass"] is False
    assert result["evalBlocked"] is True

    page.wait_for_function(
        """() => {
            const dirs = new Set(window.__cspViolations.map(v => v.effectiveDirective || v.violatedDirective || ''));
            return [...dirs].some(d => d.startsWith('script-src-elem') || d === 'script-src')
                && dirs.has('script-src-attr')
                && dirs.has('style-src-elem')
                && dirs.has('style-src-attr');
        }"""
    )


def test_downloads_stage_escapes_prompt_and_approval_keys(downstream, tmp_path, page: Page):
    page_errors = _install_csp_collector(page)
    server = downstream(configured(tmp_path))
    server.log_in(page)

    bad_prompt_id = '"><img class="xss-probe" src="x">'
    bad_run_id = '"><svg class="xss-probe"></svg>'
    bad_series = '<b class="xss-probe">Hostile Series</b>'
    bad_prompt_text = '<em class="xss-probe">Enter the 6-digit code</em>'
    live_runs = [
        {
            "id": "run-ask-1",
            "series": bad_series,
            "tvdbId": 900001,
            "sxxeyy": "S01E03",
            "title": "Episode 3",
            "service": "ATVP",
            "kind": "auto",
            "started": "2026-12-05T09:00:00+00:00",
            "outcome": "running",
            "step": "downloading",
            "prompt": {
                "id": bad_prompt_id,
                "service": "ATVP",
                "text": bad_prompt_text,
            },
        },
        {
            "id": bad_run_id,
            "series": "Harbor Lights",
            "tvdbId": 900001,
            "sxxeyy": "S01E04",
            "title": "Episode 4",
            "service": "ATVP",
            "kind": "auto",
            "started": "2026-12-05T09:05:00+00:00",
            "outcome": "running",
            "step": "downloading",
        },
    ]

    page.route(
        re.compile(r"/api/runs(\?.*)?$"),
        lambda route: route.fulfill(status=200, body=json.dumps(live_runs), content_type="application/json"),
    )
    page.route(
        re.compile(r"/api/busy(\?.*)?$"),
        lambda route: route.fulfill(
            status=200,
            body=json.dumps(
                {
                    "approvals": [{"run": bad_run_id, "service": "ATVP", "message": "Approve on device"}],
                    "audio_questions": 0,
                }
            ),
            content_type="application/json",
        ),
    )
    page.route(
        re.compile(r"/api/runs/live$"),
        lambda route: route.fulfill(
            status=200,
            body=f"data: {json.dumps(live_runs)}\n\n",
            content_type="text/event-stream",
        ),
    )

    page.goto(f"{server.url}/#/downloads")
    expect(on_screen(page, bad_prompt_text)).to_be_visible()
    expect(on_screen(page, "Approve on device")).to_be_visible()

    assert page.locator(".xss-probe").count() == 0
    ask_heading = page.locator("section.stage.ask h2", has_text=bad_prompt_text)
    assert ask_heading.get_attribute("id") == f"q-{bad_prompt_id}"
    ask_input = page.locator('form[data-answer="run-ask-1"] input[name="answer"]')
    assert ask_input.get_attribute("aria-labelledby") == f"q-{bad_prompt_id}"
    assert page.evaluate("() => window.__cspViolations") == []
    assert page_errors == []


def test_quality_step_label_and_inputs_escape_untrusted_values(downstream, tmp_path, page: Page):
    page_errors = _install_csp_collector(page)
    config = configured(tmp_path)
    bad_codec = '<img class="xss-probe" src="x">'
    bad_range = '<span class="xss-probe">HDR</span>'
    config["settings"]["upgrade_check_days"] = '7" data-xss-probe="1'
    config["quality_ladders"] = [
        {
            "name": "Custom Ladder",
            "steps": [{"min": 1080, "max": 1080, "codec": bad_codec, "range": bad_range}],
        }
    ]
    server = downstream(config)
    server.log_in(page)

    page.goto(f"{server.url}/#/settings/quality")
    expect(page.get_by_role("heading", name="Quality", exact=True)).to_be_visible()
    expect(page.get_by_role("heading", name="Custom Ladder", exact=True)).to_be_visible()
    assert page.locator(".xss-probe").count() == 0
    assert page.locator("[data-xss-probe]").count() == 0
    expect(page.locator(".rungs li")).to_contain_text(bad_codec)

    page.goto(f"{server.url}/#/settings/quality/0")
    expect(page.get_by_role("heading", name="Custom Ladder", exact=True)).to_be_visible()
    assert page.locator(".xss-probe").count() == 0
    expect(page.locator(".step-t .s")).to_contain_text(bad_codec)
    assert page.evaluate("() => window.__cspViolations") == []
    assert page_errors == []


def test_detail_sonarr_link_rejects_non_http_schemes_and_encodes_slug(downstream, tmp_path, page: Page):
    page_errors = _install_csp_collector(page)
    config = configured(tmp_path)
    config["settings"]["sonarr_public_url"] = "javascript:alert(1)"
    server = downstream(config)
    server.sonarr.changed[1] = {"monitored": False, "titleSlug": 'harbor-lights" onclick="window.__xss=1'}
    server.log_in(page)

    page.goto(f"{server.url}/#/series/900001")
    expect(on_screen(page, "Not Monitored in Sonarr")).to_be_visible()
    expect(page.get_by_role("link", name="Open in Sonarr")).to_have_count(0)
    assert page.locator('a[href^="javascript:"]').count() == 0

    cfg = server.config()
    cfg["settings"]["sonarr_public_url"] = "https://sonarr.example.com/"
    server.web.write_config(cfg)

    page.goto(f"{server.url}/#/series")
    expect(page.get_by_role("heading", name="Library", exact=True)).to_be_visible()
    page.goto(f"{server.url}/#/series/900001")
    expect(on_screen(page, "Not Monitored in Sonarr")).to_be_visible()
    link = page.get_by_role("link", name="Open in Sonarr")
    expect(link).to_be_visible()
    assert link.get_attribute("onclick") is None
    assert (
        link.get_attribute("href")
        == "https://sonarr.example.com/series/harbor-lights%22%20onclick%3D%22window.__xss%3D1"
    )
    assert page.evaluate("() => window.__cspViolations") == []
    assert page_errors == []


def test_cached_detail_refreshes_the_sonarr_link_after_an_external_edit(downstream, tmp_path, page: Page):
    config = configured(tmp_path)
    config["settings"]["sonarr_public_url"] = "https://old.example.com"
    server = downstream(config)
    server.sonarr.changed[1] = {"monitored": False, "titleSlug": "harbor-lights"}
    server.log_in(page)
    page.add_init_script("""{
        const original = window.fetch;
        window.fetch = async (input, init) => {
            const url = new URL(input instanceof Request ? input.url : input, location.href);
            if (window.holdState && url.pathname === '/api/state') {
                window.refreshCount++;
                await window.holdState;
            }
            return original(input, init);
        };
    }""")
    page.goto(f"{server.url}/#/series")
    expect(page.get_by_role("heading", name="Library", exact=True)).to_be_visible()
    expect(page.locator(".lib-open").first).to_be_visible()

    # Hold the detail refresh so the cached link can be checked before the new address arrives.
    page.evaluate("""() => {
        window.refreshCount = 0;
        window.holdState = new Promise(resolve => { window.releaseState = resolve; });
    }""")
    config = server.config()
    config["settings"]["sonarr_public_url"] = "https://new.example.com"
    server.web.write_config(config)
    page.evaluate("location.hash = '#/series/900001'")
    link = page.get_by_role("link", name="Open in Sonarr")
    expect(link).to_have_attribute("href", "https://old.example.com/series/harbor-lights")
    page.wait_for_function("window.refreshCount > 0")
    page.evaluate("window.releaseState()")
    expect(link).to_have_attribute("href", "https://new.example.com/series/harbor-lights")
    assert page.evaluate("window.refreshCount") == 1
