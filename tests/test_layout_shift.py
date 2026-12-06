"""Settings holds its place while it loads: what is under a list, a status or a hint stays put when they come in."""

import re
from pathlib import Path

import pytest

from css_assets import load_css
from test_ui_misc import JS, node

PAGE = (Path(__file__).parents[1] / "unshacklarr" / "static" / "index.html").read_text()
CSS = re.sub(r"/\*.*?\*/", "", load_css(), flags=re.S)
LOADING = r'<div class="loading(?:\s+loading-hold)?" role="status"><span class="spinner" aria-hidden="true"></span>([^<]+)</div>'


def selectors(group):
    """Each selector of a list, an :is() spelled out: `:is(#a, #b) > p` names `#a > p` and `#b > p`."""
    out = []
    for part in re.split(r",(?![^()]*\))", group):
        m = re.fullmatch(r"\s*(.*?):is\(([^()]*)\)(.*?)\s*", part)
        out += (
            [f"{m[1]}{name.strip()}{m[3]}" for name in m[2].split(",")]
            if m
            else [part.strip()]
        )
    return out


def rules(selector, css=CSS):
    """The declarations of every rule naming `selector`, in the order the browser applies them."""
    return [
        body
        for group, body in re.findall(r"([^{}]+)\{([^{}]*)\}", css)
        if selector in selectors(group)
    ]


def phone_rules(selector):
    return [
        body
        for inner in re.findall(
            r"@media \(max-width: 700px\) \{((?:[^{}]|\{[^{}]*\})*)\}", CSS
        )
        for body in rules(selector, inner)
    ]


@pytest.mark.parametrize(
    "region, script, loader",
    [
        ("sv-list", "services.js", "async function loadServices("),
        ("u-status", "settings-services.js", "async function loadUnshackleStatus("),
        ("cdm-list", None, None),
    ],
)
def test_a_loading_region_says_so_from_the_first_paint(region, script, loader):
    """Empty until its data came, then a line, then the list: everything under it moved twice."""
    found = re.search(rf'id="{region}"[^>]*>{LOADING}', PAGE)
    assert found, f"#{region} starts empty"
    if script:  # the script's own loading line is the same one, and does not replace an existing loading element
        source = (JS / script).read_text()
        body = source[source.index(loader) :]
        assert f'loading("{found[1]}")' in body[: body.index("\n}\n")]
        kept = node(
            r"""
const src = fs.readFileSync(process.argv[1], "utf8");
const fnName = process.argv[2], sel = process.argv[3];
const pick = (name) => src.match(new RegExp(`(?:async )?function ${name}\\b[\\s\\S]*?\\n}\\n`))[0];
let replaced = 0;
const box = { replaceChildren() { replaced += 1; } };
const ctx = {
  $: (q) => (q === sel ? box : q === `${sel} > .loading` ? {} : null),
  loading: (t) => ({ loading: t }), failed: (m) => ({ failed: m }),
  S: { authentication: {}, serviceChecks: {} },
  api: () => new Promise(() => {}), refreshHealth: () => new Promise(() => {}),
  renderHealth() {}, renderServices() {},
};
vm.createContext(ctx);
vm.runInContext(`let servicesDrawn = "", servicesCookies = null, unshackleDrawn = false;\n${pick(fnName)}`, ctx);
ctx[fnName]();
console.log(JSON.stringify(replaced));
""",
            str(JS / script),
            loader.split()[-1].rstrip("("),
            f"#{region}",
        )
        assert kept == 0


@pytest.mark.parametrize(
    "selector, least",
    [
        (
            "#sv-list > .loading",
            37.5,
        ),  # it starts about 300px down a 900px window: what is under it stays out of sight until the list comes
        (
            "#cdm-list > .loading",
            37.5,
        ),  # the same room for the devices, under the services
        (
            "#u-status > .loading.loading-hold",
            15,
        ),  # Unshackle's queue, maintenance and tools: about 300px wide open, initial load only
    ],
)
def test_a_loading_region_keeps_grey_rows_as_tall_as_what_comes(selector, least):
    assert any(
        "flex-wrap: wrap" in body for body in rules(selector)
    )  # the rows under the status, not beside it
    rows = rules(f"{selector}::after")
    assert any('content: ""' in body for body in rows) and any(
        "var(--well)" in body for body in rows
    )  # the wall's skeleton grey
    heights = [
        float(h)
        for body in rows
        for h in re.findall(r"(?<![\w-])height: ([\d.]+)rem", body)
    ]
    assert heights and heights[-1] >= least


def test_failed_lists_keep_their_place_and_unshackle_restart_does_not_reopen_skeleton():
    """503/empty lists keep height steady at the top; Unshackle full-status recovery retries until tools render, preserves caps, and never lets a stale health 503 overwrite Restarting."""
    for region in ("#sv-list", "#cdm-list"):
        decls = rules(f"{region}:has(> :is(.failed, .muted))")
        assert any(
            "min-height: 40rem" in body
            and "align-content: start" in body
            and "align-items: start" in body
            for body in decls
        )
    assert not rules("#u-status > .loading::after")
    result = node(
        r"""
const src = fs.readFileSync(process.argv[1], "utf8");
const sched = fs.readFileSync(process.argv[2], "utf8");
const pick = (text, name) => text.match(new RegExp(`(?:async )?function ${name}\\b[\\s\\S]*?\\n}\\n`))[0];
const writes = [];
let currentEl = { loading: "Checking Unshackle…", dataset: {}, parentNode: null };
const uStatus = { replaceChildren: (...kids) => {
  writes.push(kids);
  if (currentEl) currentEl.parentNode = null;
  currentEl = kids[0] || null;
  if (currentEl) currentEl.parentNode = uStatus;
} };
currentEl.parentNode = uStatus;
const stub = { replaceChildren() {}, querySelector: () => null };
const healthCalls = [];
const uxRunWrites = [];
const uxRun = { replaceChildren(...nodes) { uxRunWrites.push(nodes); } };
let failFullCount = 0, partialFullCount = 0, failRestart = false, statusReply = { unshackle: { ok: true }, authentication: {} };
let rejectStaleFull;
const ctx = {
  S: { config: { settings: {} } },
  CLEAR_CACHE_WHY: "",
  document: { hidden: false },
  $: (sel) => (sel === "#u-status" ? uStatus
    : sel === "#ux-run" ? uxRun
    : sel === "#u-status > .loading" ? (currentEl?.loading ? currentEl : null)
    : sel === "#u-status > .loading:not([data-restarting])" ? (currentEl?.loading && !currentEl.dataset?.restarting ? currentEl : null)
    : sel === "#u-status > .failed" ? (currentEl?.failed ? currentEl : null)
    : stub),
  el: (tag, props = {}, ...children) => ({ tag, ...props, children }),
  icon: () => "",
  loading: (text) => ({ loading: text, dataset: {}, parentNode: null }),
  failed: (msg) => ({ failed: msg, dataset: {}, parentNode: null }),
  svcName: (s) => s,
  trWith: (s, v) => s.replace("{0}", v),
  toast() {},
  showServeLog() {},
  showingSettings: (name) => name === "unshackle",
  paintLights() {}, renderSonarrState() {}, renderUnshackleState() {}, paintServers() {}, paintSonarrs() {}, renderServices() {},
  clearTimeout() {}, setTimeout: () => 0,
  api: async (path) => {
    healthCalls.push(path);
    if (path === "/api/unshackle/restart") {
      if (failRestart) throw new Error("503 restart");
      return { ok: true, tools: [{ name: "ffmpeg", installed: true, required: true }] };
    }
    if (path === "/api/status?full=1") {
      if (rejectStaleFull === "hold") return new Promise((_, rej) => { rejectStaleFull = rej; });
      if (failFullCount > 0) { failFullCount -= 1; throw new Error("secret://internal:9999/503"); }
      if (partialFullCount > 0) {
        partialFullCount -= 1;
        return {
          ...statusReply,
          unshackle: {
            ...statusReply.unshackle,
            error: "env check timed out",
            caps: [{ name: "Dashboard", ok: true }],
          },
        };
      }
      return {
        ...statusReply,
        unshackle: {
          ...statusReply.unshackle,
          tools: [{ name: "ffmpeg", installed: true, required: true }],
          caps: [{ name: "Dashboard", ok: true }],
        },
      };
    }
    return statusReply;
  },
};
vm.createContext(ctx);
vm.runInContext(
  `let confirmingClear = false, unshackleDrawn = false, healthTimer = null, unshackleDetails = null;\n` +
  `${pick(src, "renderUnshackleStatus")}\n${pick(src, "loadUnshackleStatus")}\n${pick(src, "restartUnshackle")}\n` +
  `${pick(sched, "refreshHealth")}\n${pick(sched, "renderHealth")}`,
  ctx
);
(async () => {
  // 1. Initial full 503 uses fixed message (no leaked raw URL), first retry ALSO 503s, second routine poll retries full and hydrates tools+caps, third poll preserves caps!
  failFullCount = 2;
  await ctx.refreshHealth(true);
  const initialError = currentEl?.failed;
  statusReply = { unshackle: { ok: true, jobs: [{ id: "1", title: "Ep 1", service: "TEST", status: "downloading", progress: 10 }] }, authentication: {} };
  await ctx.refreshHealth(false);
  await new Promise((r) => setTimeout(r, 0));
  statusReply = { unshackle: { ok: true, jobs: [{ id: "1", title: "Ep 1", service: "TEST", status: "downloading", progress: 50 }, { id: "2", title: "Ep 2", service: "TEST", status: "queued", progress: 0 }] }, authentication: {} };
  await ctx.refreshHealth(false);
  await new Promise((r) => setTimeout(r, 0));
  const afterSecondPollJson = JSON.stringify(writes.at(-1));
  await ctx.refreshHealth(false);
  const afterThirdPollJson = JSON.stringify(writes.at(-1));

  // 2. Intervening ok:false 200 clears alert, then ok:true routine poll hydrates tools+caps automatically.
  vm.runInContext("unshackleDetails = null; unshackleDrawn = false;", ctx);
  currentEl = { failed: "err", parentNode: uStatus };
  statusReply = { unshackle: { ok: false, error: "down" }, authentication: {} };
  await ctx.refreshHealth(false);
  statusReply = { unshackle: { ok: true }, authentication: {} };
  await ctx.refreshHealth(false);
  await new Promise((r) => setTimeout(r, 0));
  const recoveredFromDown = JSON.stringify(writes.at(-1)).includes("Tools: all 1 required ones found");

  // 3. Stale full health failure does not overwrite active Restarting indicator.
  currentEl = { loading: "Checking Unshackle…", dataset: {}, parentNode: uStatus };
  rejectStaleFull = "hold";
  const stale = ctx.refreshHealth(true);
  failRestart = true;
  const restartBox = ctx.loading("Restarting Unshackle…");
  restartBox.dataset.restarting = "1";
  uStatus.replaceChildren(restartBox);
  rejectStaleFull(new Error("stale 503"));
  await stale;
  const keptRestarting = currentEl?.loading === "Restarting Unshackle…";

  // 4. Restart 503 switches from Restarting -> Checking -> fixed failed alert on second 503.
  const beforeRestart = writes.length;
  failFullCount = 1;
  await ctx.restartUnshackle();
  const restartSequence = writes.slice(beforeRestart).map((w) => w[0]?.loading || w[0]?.failed || "status");

  // 5. Partial full 200 (ok:true without tools) clears initial skeleton without looping; next routine poll hydrates tools.
  vm.runInContext("unshackleDetails = null; unshackleDrawn = false;", ctx);
  currentEl = { loading: "Checking Unshackle…", dataset: {}, parentNode: uStatus };
  statusReply = { unshackle: { ok: true, mode: "remote" }, authentication: {} };
  const callsBeforePartial = healthCalls.length;
  partialFullCount = 1;
  await ctx.refreshHealth(true);
  await new Promise((r) => setTimeout(r, 0));
  const partialCalls = healthCalls.slice(callsBeforePartial);
  const partialClearedSkeleton = !currentEl?.loading && JSON.stringify(writes.at(-1)).includes("Supports: 1 of 1");
  await ctx.refreshHealth(false);
  await new Promise((r) => setTimeout(r, 0));
  const hydratedAfterPartial = JSON.stringify(writes.at(-1)).includes("Tools: all 1 required ones found");

  // 6. After full hydration, an ok:false outage followed by a healthy routine poll keeps caps (Supports + remote View log).
  statusReply = { unshackle: { ok: false, mode: "remote", error: "down" }, authentication: {} };
  await ctx.refreshHealth(false);
  statusReply = { unshackle: { ok: true, mode: "remote" } };
  await ctx.refreshHealth(false);
  const keptCapsAfterOutage = JSON.stringify(writes.at(-1)).includes("Supports: 1 of 1")
    && JSON.stringify(uxRunWrites.at(-1)).includes("View log");

  console.log(JSON.stringify({
    initialError,
    toolsHydrated: afterSecondPollJson.includes("Tools: all 1 required ones found") && afterSecondPollJson.includes("Ep 2"),
    capsPreserved: afterThirdPollJson.includes("Supports: 1 of 1"),
    recoveredFromDown,
    keptRestarting,
    restartSequence,
    partialCalls,
    partialClearedSkeleton,
    hydratedAfterPartial,
    keptCapsAfterOutage,
  }));
})();
""",
        str(JS / "settings-services.js"),
        str(JS / "schedule.js"),
    )
    assert result == {
        "initialError": "unshackle serve is unreachable",
        "toolsHydrated": True,
        "capsPreserved": True,
        "recoveredFromDown": True,
        "keptRestarting": True,
        "restartSequence": [
            "Restarting Unshackle…",
            "Checking Unshackle…",
            "unshackle serve is unreachable",
        ],
        "partialCalls": ["/api/status?full=1"],
        "partialClearedSkeleton": True,
        "hydratedAfterPartial": True,
        "keptCapsAfterOutage": True,
    }


def test_services_growth_keeps_devices_anchored_when_deep_linked():
    """When Services expands above an in-view Devices section, scrollBy compensates synchronously before paint."""
    result = node(
        r"""
const src = fs.readFileSync(process.argv[1], "utf8");
const pick = (name) => src.match(new RegExp(`(?:async )?function ${name}\\b[\\s\\S]*?\\n}\\n`))[0];
let cdmTop = 118;
const scrolled = [];
const stub = () => ({ textContent: "", className: "", replaceChildren() {}, querySelector: () => stub(), querySelectorAll: () => [] });
const svList = { replaceChildren() { cdmTop += 2273; }, querySelector: () => null };
const cdmSec = { getBoundingClientRect: () => ({ top: cdmTop }) };
const ctx = {
  scrollY: 1300,
  innerHeight: 844,
  scrollBy: (o) => scrolled.push(o),
  document: { activeElement: null, querySelector: () => null, querySelectorAll: () => [] },
  S: { authentication: {}, config: { settings: {} } },
  SERVICE_COLUMNS: [],
  $: (sel) => (sel === "#sv-list" ? svList : sel === "#cdm-sec" ? cdmSec : stub()),
  el: (tag, props = {}, ...children) => ({ tag, ...props, children }),
  icon: () => "",
  serviceModels: () => [],
  signInCounts: () => ({ confirmed: 0 }),
  signInSummary: () => "",
  paintServicesBadge() {},
  revealService() {},
};
vm.createContext(ctx);
vm.runInContext(`let servicesCookies = null, servicesDrawn = "", servicesAsked = 0;\n${pick("renderServices")}`, ctx);
ctx.renderServices();
console.log(JSON.stringify(scrolled));
""",
        str(JS / "services.js"),
    )
    assert result == [{"top": 2273}]


def test_the_loading_rows_pulse_like_the_walls_and_stand_still_for_reduced_motion():
    assert any(
        "animation: skel " in body for body in rules("#sv-list > .loading::after")
    )
    still = re.findall(
        r"@media \(prefers-reduced-motion: reduce\) \{ ([^{]+)\{[^}]*animation: none",
        CSS,
    )
    assert any(
        {"::after", "#sv-list > .loading::after"} & set(selectors(group))
        for group in still
    )


def test_the_tmdb_key_help_is_on_the_page_before_the_settings_come():
    """Static help, drawn only with the settings: it grew from nothing and pushed the cards under it down."""
    drawn = node(
        r"""
const hints = [];
const ctx = sandbox({ setInterval: () => 0, setTimeout: () => 0, tmdbHint: () => ["the hint"],
  $: (sel) => (sel === "#tmdb-hint" ? { replaceChildren: (...kids) => hints.push(kids) } : any) });
vm.runInContext(read(process.argv[1]), ctx);
console.log(JSON.stringify(hints));
""",
        str(JS / "settings-options.js"),
    )
    assert drawn == [["the hint"]]


def test_a_subsections_address_line_is_held_before_it_is_filled():
    """Sonarr's and Unshackle's addresses, the cookies and CDM folders: written once the settings come."""
    assert re.findall(
        r'<div class="sx-id"><h3>[^<]+</h3><p id="([\w-]+)"></p>', PAGE
    ) == ["sx-where", "ux-where", "sv-folder", "cdm-folder"]
    assert any("min-height: 1lh" in body for body in rules(".sx-id p"))


def test_on_a_phone_a_subsections_state_has_a_row_of_its_own():
    """Beside the title while it said Checking…, under it once its longer answer came: it moved, and the cards under it."""
    assert any(
        "flex-basis: 100%" in body for body in phone_rules(".sx-subhead .sx-state")
    )
