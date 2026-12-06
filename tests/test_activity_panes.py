"""Activity's Stats and Waiting in downloads panes draw only their own answer; the output terminal says when it cannot connect."""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from css_assets import load_css

JS = Path(__file__).parents[1] / "unshacklarr" / "static" / "js"

# Runs the page's real showStats / showLeftovers with api answers released in a chosen order, and prints what the pane ended up showing.
PANES = r"""
const fs = require("fs"), vm = require("vm");
const src = fs.readFileSync(process.argv[1], "utf8");
const grab = (name) => src.match(new RegExp(`(?:async )?function ${name}\\b[\\s\\S]*?\\n}\\n`))[0];
const [first, second] = JSON.parse(process.argv[2]);  // the pane opened first, then the one opened second
const main = { children: [], replaceChildren(...children) { this.children = children; },
  get heading() { return JSON.stringify(this.children).match(/"textContent":"(Stats|Waiting in downloads)"/)?.[1] ?? "other"; } };
const title = { textContent: "" };
const stub = { textContent: "", hidden: false, classList: { add() {} }, replaceChildren() {} };
const pending = {};
const ctx = {
  $: (sel) => (sel === "#cd-main" ? main : sel === "#cd-top-title" ? title : stub),
  document: { querySelectorAll: () => [] },
  el: (tag, props = {}, ...kids) => ({ tag, ...props, kids }),
  failed: (t) => ({ failed: t }),
  clearTimeout() {},
  api: (path) => new Promise((resolve, reject) => { pending[path] = { resolve, reject }; }),
  day: () => "", ago: () => "", duration: () => "", LOCALE: "en", S: { series: [] }, svcName: (tag) => tag, icon: () => ({}), COUNT: {}, posterSrc: () => "", posterFail: () => null, OUTCOME: {}, renderDock: () => {},
};
vm.createContext(ctx);
vm.runInContext(`let picked_run = null, langTimer, langLast;\n` +
  ["markPicked", "showLeftovers", "showStats", "showLanguages"].map(grab).join("\n"), ctx);
const path = { stats: "/api/stats", left: "/api/leftovers" };
const answer = { stats: { month: {}, weeks: [], services: [], since: null }, left: { items: [], days: 0 } };
const open = { stats: ctx.showStats, left: ctx.showLeftovers };
(async () => {
  if (first === "languages") {
    const languages = ctx.showLanguages(), replacement = open[second]();
    pending[path[second]].resolve(answer[second]);
    await replacement;
    const content = main.children;
    pending["/api/languages"].reject(Error("network offline"));
    await languages;
    console.log(JSON.stringify({ title: title.textContent, heading: main.heading, unchanged: main.children === content }));
    return;
  }
  const a = open[first](), b = open[second]();
  for (const which of [second, first]) { pending[path[which]].resolve(answer[which]); await (which === second ? b : a); }
  console.log(JSON.stringify({ title: title.textContent, heading: main.heading }));
})();
"""

# Runs the page's real streamTerm against a fake socket and prints what was written into the terminal box.
TERMINAL = r"""
const fs = require("fs"), vm = require("vm");
const src = fs.readFileSync(process.argv[1], "utf8");
const grab = (name) => src.match(new RegExp(`(?:async )?function ${name}\\b[\\s\\S]*?\\n}\\n`))[0];
const scenario = process.argv[2];
const written = [];
const sockets = [];
class FakeSocket { constructor() { sockets.push(this); } close() {} }
const ctx = { term: { write: (t) => written.push(typeof t === "string" ? t : "output") }, termSocket: null, termFor: null, termQuery: "",
  openTerm: () => true, termFilter: () => (b) => b, WebSocket: FakeSocket, location: { protocol: "http:", host: "x" } };
vm.createContext(ctx);
vm.runInContext(grab("streamTerm"), ctx);
ctx.streamTerm("run", "run=1");
const sock = sockets[0];
if (scenario === "output first") sock.onmessage({ data: new ArrayBuffer(1) });
if (scenario === "replaced") { ctx.termSocket = {}; }
sock.onclose?.(scenario === "clean" ? { code: 1000 } : { code: 1006 });
console.log(JSON.stringify(written));
"""


def node(script, *args):
    if not shutil.which("node"):
        pytest.skip("node is not installed")
    out = subprocess.run(
        ["node", "-e", script, "--", *args], capture_output=True, text=True
    )
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


ACTIVITY_ACTIONS = r"""
const fs = require("fs"), vm = require("vm");
const [dir, scenario, ...args] = process.argv.slice(1);
const src = fs.readFileSync(`${dir}/activity.js`, "utf8");
const series = fs.readFileSync(`${dir}/series.js`, "utf8");
const core = fs.readFileSync(`${dir}/core.js`, "utf8");
const grab = (name, text = src) => text.match(new RegExp(`(?:async )?function ${name}\\b[\\s\\S]*?\\n}\\n`))[0];
const line = (name, text = src) => text.match(new RegExp(`^const ${name} = .*?;(?:  //.*)?$`, "m"))[0];
const elements = {};
const el = (tag, props = {}, ...children) => ({ tag, children, classList: { add() {} },
  replaceChildren(...kids) { this.children = kids; }, querySelector: () => null,
  insertBefore(child) { this.children.push(child); }, cloneNode() { return { ...this }; }, ...props });
const $ = (sel) => elements[sel] ??= el(sel);
const walk = (n) => n?.tag ? [n, ...n.children.flatMap(walk)] : [];
const posts = [], toasts = [], opened = [];
let finishPost;
const target = args[0] || "";
const sonarrs = [{ name: "4K", quality_ladder: ["2160"] }, { name: "Unset" }];
const ctx = { $, el, URL, URLSearchParams, LOCALE: "en", KIND: {}, DOCK: {},
  S: { config: { settings: { sonarrs }, series: { 72: { service: "NF", season_pages: { 2: { service: "DSNP" } } } } },
    serviceNames: { NF: "Netflix", DSNP: "Disney+" }, series: [] },
  savedSonarr: (n) => n === "4K" ? "4K Saved" : n, mainSonarr: () => "Main",
  markPicked() {}, renderDock() {}, loading() {}, posterSrc() {}, posterFail() {}, ago: () => "yesterday", keepFocus: (_, draw) => draw(),
  toast: (...data) => toasts.push(data), episodeTitle: (_, __, title) => title,
  trWith: (key, ...fill) => key.replace(/\{(\d+)\}/g, (_, i) => fill[i]),
  AbortSignal, tr: (text) => text,
  fetch: async (path, options) => {
    const ok = (body) => ({ ok: true, json: async () => body });
    if (options.method === "POST") {
      posts.push({ path, body: JSON.parse(options.body) });
      if (args[1] === "refused") return { ok: false, status: 500, text: async () => "read-only proxy" };
      if (args[1] === "gateway") return { ok: false, status: 504, text: async () => "gateway timeout" };
      if (args[1] === "pending" && posts.length === 1) await new Promise((resolve) => { finishPost = resolve; });
      if (args[1] === "lost") throw new TypeError("network offline");
      if (args[1] === "timeout") throw new DOMException("timed out", "TimeoutError");
      return ok({});
    }
    if (path === "/api/runs?live=1") throw new Error("Catch up should not check runs");
    if (path.startsWith("/api/upgrades")) return ok({ items: scenario !== "upgrade-replace" ? [] : [
      { episodeId: 123, tvdbId: 72, series: "Example", sxxeyy: "S01E05", episodeFileId: 10 },
      { episodeId: 456, tvdbId: 72, series: "Example", sxxeyy: "S02E01" },  // found before the file id was kept
    ], scan: {} });
    return ok({ items: [
      { episodeId: 123, tvdbId: 72, series: "Example", sxxeyy: "S01E05" },
      { episodeId: 456, tvdbId: 72, series: "Example", sxxeyy: "S02E01" },
    ] });
  },
  FINISHING: new Set(), jobHidden: new Set(), jobCards: new Map(), openCards: new Set(),
  following: null, isLive: (c) => c.outcome === "running", isQueued: (c) => c.step === "queued",
  thumb() {}, posterOf() {}, day() {}, time() {}, clearTimeout() {}, runCards: [],
  outcomeOf: (c) => c.outcome, hovering: () => "", stepStates: () => [], icon() {}, glideBars() {}, jobDone: () => el("div"),
  duration: () => "1 min", stepList: () => el("div"), checksNote() {}, cardActs: () => [],
  renderConsole: () => ctx.renderJob(job),
  openServiceRow: (...data) => opened.push(data),
};
let job;
vm.createContext(ctx);
vm.runInContext(`let picked_run;\n` +
  [src.slice(src.indexOf("let missingDays"), src.indexOf('$("#con-missing").onclick')),
    src.slice(src.indexOf("let upgrade"), src.indexOf('$("#con-upgrades").onclick')),
    grab("api", core), grab("responseError", core), line("svcName", series), grab("seasonTag", series), line("fixSignIn"),
    line("JOB_TRANSIENT"),
    ...["signInFailed", "signInAction", "cardKind", "jobState", "jobFailure", "renderJob", "runBody"].map((n) => grab(n))
  ].join("\n"), ctx);
(async () => {
  if (scenario === "job") {
    const card = { tvdbId: 72, series: "Example", outcome: "failed", started: "2026-01-01", service: "NF" };
    const auth = target !== "unclassified" ? { auth_failures: { DSNP: "expired" }, auth_failure_backends: { DSNP: "secondary" } }
      : { cause: "Login failed" };
    const waiting = target === "live" ? { outcome: "running", step: "queued", waiting: true, paused: true } : {};
    const first = target === "mixed" ? { cause: "Connection timed out" } : { ...auth, ...waiting };
    ctx.renderJob({ job: "job1", cards: [{ ...card, ...first, id: "a", episodeId: 123 }, { ...card, ...auth, id: "b", episodeId: 456 }] });
    const buttons = $("#cd-foot").children;
    const fix = buttons.find((b) => b.textContent === "Fix sign-in");
    fix?.onclick();
    console.log(JSON.stringify({ primary: buttons.filter((b) => b.className.includes("primary")).map((b) => b.textContent),
      opened, fk: fix?.dataset?.fk ?? null }));
    return;
  }
  if (scenario === "failure-reasons") {
    const failures = JSON.parse(target);
    job = { job: "job1", cards: failures.map((failure, i) => ({
      id: `run${i}`, episodeId: i + 1, sxxeyy: `S01E${String(i + 1).padStart(2, "0")}`, tvdbId: 72, series: "Example", service: "AMZN",
      outcome: "failed", started: "2026-01-01T00:00:00Z", ended: "2026-01-01T00:01:00Z",
      ...(typeof failure === "string" ? { cause: failure } : failure),
    })) };
    ctx.renderJob(job);
    const text = () => walk($("#cd-main")).flatMap((n) => typeof n.textContent === "string" ? [n.textContent] : []);
    const groups = $("#cd-main").children.flatMap(walk).find((n) => n.className === "cd-note err")?.children.map((n) => n.textContent);
    const folded = text();
    const retry = $("#cd-foot").children.find((b) => b.dataset?.fk === "retry");
    walk($("#cd-main")).find((n) => n.dataset?.fk === "card:run0").onclick();
    console.log(JSON.stringify({ folded, groups: groups ?? null, expanded: text(), retry: retry.textContent, primary: retry.className.includes("primary") }));
    return;
  }
  if (scenario === "upgrade-replace") {
    await ctx.showUpgrades();
    const button = (fk) => walk($("#cd-main")).find((n) => n.dataset?.fk === fk);
    button("all").onclick();
    await button("go").onclick({ target: button("go") });
    console.log(JSON.stringify(posts));
    return;
  }
  if (scenario === "upgrades") {
    await ctx.showUpgrades();
    console.log(JSON.stringify(walk($("#cd-main")).filter((n) => n.tag === "small").map((n) => n.textContent)));
    return;
  }
  await ctx.showMissing();
  if (target) {
    walk($("#cd-main")).find((n) => n.tag === "button" && n.textContent === target).onclick();
    await new Promise(setImmediate);
  }
  const click = (b) => b?.onclick({ currentTarget: b, target: b });
  const lastRow = () => walk($("#cd-main")).filter((n) => n.textContent === "Download").at(-1);
  const unavailable = (b) => !!b.disabled || b.ariaDisabled === "true";
  // a pending or accepted row stays focusable: aria-disabled, never the native attribute
  const held = (b) => { if (b.disabled) throw new Error("natively disabled: focus would drop"); return b.ariaDisabled === "true"; };
  if (scenario === "redraw") {
    const posted = click(lastRow());
    const remainsFocusable = lastRow().ariaDisabled === "true" && !lastRow().disabled;
    await click(walk($("#cd-main")).find((n) => n.textContent === "90 days"));
    await new Promise(setImmediate);
    await click(lastRow());
    finishPost();
    await posted;
    const locked = held(lastRow());
    await click(walk($("#cd-main")).find((n) => n.textContent === "4K"));
    await new Promise(setImmediate);
    const otherInstance = held(lastRow());
    console.log(JSON.stringify({ posts, remainsFocusable, locked, otherInstance }));
    return;
  }
  if (scenario === "reload") {
    const button = lastRow();
    await click(button);
    await click(button);
    const beforeReload = held(button), initialPosts = posts.length;
    await ctx.showMissing();
    const afterReload = held(lastRow());
    await click(lastRow());
    console.log(JSON.stringify({ beforeReload, initialPosts, afterReload, posts, toasts }));
    return;
  }
  const all = walk($("#cd-main"));
  const rows = all.filter((n) => n.className?.split(" ").includes("left-row"));
  const buttons = rows.map((r) => walk(r).find((n) => n.tag === "button" && n.textContent === "Download"));
  const bulk = all.find((n) => n.tag === "button" && n.textContent === "Download the 2");
  let nativelyDisabledDuring;
  for (const action of scenario.split("-")) {
    const b = action === "row" ? buttons[1] : bulk;
    const request = click(b);
    nativelyDisabledDuring = !!b.disabled;
    await request;
  }
  console.log(JSON.stringify({ posts, toasts, bulkHidden: bulk.hidden, chips: rows.map((r) =>
    walk(r).find((n) => n.className === "sv-chip")?.textContent),
    nativelyDisabledDuring, buttons: buttons.map((b) => b && { primary: b.className.includes("primary"), disabled: unavailable(b), native: !!b.disabled }) }));
})();
"""


@pytest.mark.parametrize(
    ("target", "sonarr"), [("", {}), ("4K", {"sonarr": "4K Saved"})]
)
def test_catch_up_row_download_uses_same_sonarr_as_bulk(target, sonarr):
    row = node(ACTIVITY_ACTIONS, str(JS), "row", target)
    bulk = node(ACTIVITY_ACTIONS, str(JS), "bulk", target)
    assert row["posts"] == [
        {"path": "/api/download", "body": {"episodeIds": [456], **sonarr}}
    ]
    assert bulk["posts"] == [
        {"path": "/api/download", "body": {"episodeIds": [123, 456], **sonarr}}
    ]
    assert row["chips"] == ["Netflix", "Disney+"]
    assert row["buttons"] == [
        {"primary": False, "disabled": False, "native": False},
        {"primary": False, "disabled": True, "native": False},
    ]


@pytest.mark.parametrize("action", ["row", "bulk"])
def test_catch_up_never_queues_when_sonarr_quality_is_unset(action):
    result = node(ACTIVITY_ACTIONS, str(JS), action, "Unset")
    assert result["posts"] == []
    assert result["bulkHidden"] is True
    assert all(b and b["disabled"] for b in result["buttons"])


def test_catch_up_download_error_allows_retry():
    result = node(ACTIVITY_ACTIONS, str(JS), "row-row", "", "refused")
    assert result["toasts"] == [["read-only proxy", True]] * 2
    assert len(result["posts"]) == 2
    assert result["buttons"][1]["disabled"] is False
    assert result["nativelyDisabledDuring"] is False


def test_catch_up_blocks_duplicate_after_redraw_but_not_in_another_sonarr():
    result = node(ACTIVITY_ACTIONS, str(JS), "redraw", "", "pending")
    assert [request["body"] for request in result["posts"]] == [{"episodeIds": [456]}]
    assert result["remainsFocusable"] is True
    assert result["locked"] is True
    assert result["otherInstance"] is False


@pytest.mark.parametrize("sonarr", ["", "4K"])
def test_catch_up_can_retry_accepted_download_still_missing_after_reload(sonarr):
    result = node(ACTIVITY_ACTIONS, str(JS), "reload", sonarr)
    assert result["beforeReload"] is True
    assert result["initialPosts"] == 1
    assert result["afterReload"] is False
    body = {"episodeIds": [456], **({"sonarr": "4K Saved"} if sonarr else {})}
    assert [request["body"] for request in result["posts"]] == [body, body]


@pytest.mark.parametrize("failure", ["lost", "timeout", "gateway"])
def test_catch_up_can_retry_when_download_response_fails(failure):
    result = node(ACTIVITY_ACTIONS, str(JS), "row-row", "", failure)
    assert len(result["posts"]) == 2
    assert len(result["toasts"]) == 2 and all(error for _, error in result["toasts"])
    assert result["buttons"][1]["disabled"] is False


@pytest.mark.parametrize(
    ("order", "sent"), [("row-bulk", [[456], [123]]), ("bulk-row", [[123, 456]])]
)
def test_catch_up_row_and_bulk_do_not_queue_the_same_episode(order, sent):
    result = node(ACTIVITY_ACTIONS, str(JS), order)
    assert [request["body"]["episodeIds"] for request in result["posts"]] == sent
    assert all(
        b["disabled"] and not b["native"] for b in result["buttons"]
    )  # held rows keep keyboard focus


@pytest.mark.parametrize(
    ("classification", "primary", "opened", "fk"),
    [
        ("classified", ["Fix sign-in"], [["DSNP", "secondary"]], "sign-in"),
        ("live", ["Fix sign-in"], [["DSNP", "secondary"]], "sign-in"),
        ("mixed", ["Retry 2 failed"], [["DSNP", "secondary"]], "sign-in"),
        ("unclassified", ["Retry 2 failed"], [], None),
    ],
)
def test_failed_job_footer_offers_sign_in_only_for_classified_failure(
    classification, primary, opened, fk
):
    result = node(ACTIVITY_ACTIONS, str(JS), "job", classification)
    assert result == {"primary": primary, "opened": opened, "fk": fk}


@pytest.mark.parametrize(
    ("other", "summary", "primary"),
    [
        ([], [], False),
        (
            ["404 Client Error: Not Found for url: https://example.test/three"],
            ["404 Not Found"],
            True,
        ),
        (["HTTP 403: Forbidden"], ["403 Forbidden"], True),
        (
            [
                "503 Server Error: Service Unavailable for url: https://example.test/three",
                "Connection timed out",
            ],
            ["503 Service Unavailable", "Connection timed out"],
            True,
        ),
    ],
)
def test_job_summarizes_failure_reasons_and_keeps_episode_details(
    other, summary, primary
):
    raw = (
        "451 Client Error: Unavailable for Legal Reason for url: https://example.test/"
    )
    causes = [
        f"AMZN through Unshackle: HTTP 422: An unexpected error occurred: {raw}manifest?ep=1 (ref a0e2e9)",
        raw + "manifest?ep=2",
        *other,
    ]
    result = node(ACTIVITY_ACTIONS, str(JS), "failure-reasons", json.dumps(causes))
    assert len(result["groups"]) == 1 + len(summary)
    assert result["groups"][0].startswith(
        "2 episodes: 451 Unavailable for Legal Reason"
    )
    if not other:
        assert result["groups"] == ["2 episodes: 451 Unavailable for Legal Reason"]
        assert (
            sum("451 Unavailable for Legal Reason" in text for text in result["folded"])
            == 1
        )
    assert all("https://" not in text for text in result["folded"])
    assert result["folded"].count("failed") == len(causes)
    assert causes[0] in result["expanded"]
    assert all(
        group.startswith(f"1 episode: {reason}")
        for group, reason in zip(result["groups"][1:], summary)
    )
    assert result["retry"] == f"Retry {len(causes)} failed"
    assert result["primary"] is primary


def test_job_groups_same_status_by_provider_not_endpoint():
    raw = "403 Client Error: Forbidden for url: https://example.test/"
    failures = [
        raw + "licence?request=first (ref abc123)",
        raw + "licence?request=second (ref def456)",
        raw + "episodes/first-episode/manifest.mpd?request=third",
        raw + "episodes/second-episode/manifest.mpd?request=fourth",
        {"service": "DSNP", "cause": raw + "episodes/third-episode/manifest.mpd"},
    ]
    result = node(ACTIVITY_ACTIONS, str(JS), "failure-reasons", json.dumps(failures))
    assert result["groups"] == [
        "4 episodes: 403 Forbidden · AMZN (S01E01, S01E02, S01E03, S01E04)",
        "1 episode: 403 Forbidden · Disney+ (S01E05)",
    ]


def test_job_groups_same_reason_across_operations_without_a_url():
    causes = [
        "Amazon widevine licence HTTP 403: Denied (ref a0e2e9)",
        "Manifest HTTP 403: Denied (ref b1e3f0)",
    ]
    result = node(ACTIVITY_ACTIONS, str(JS), "failure-reasons", json.dumps(causes))
    assert result["groups"] == ["2 episodes: 403 Denied"]


def test_job_groups_eleven_prime_451s_across_endpoints_but_keeps_403_separate():
    denied = "Amazon widevine licence HTTP 403: Denied"
    raw = "451 Client Error: Unavailable for Legal Reason for url: https://"
    causes = [
        denied,
        *[raw + f"first.example/v1/playback?episode={i}" for i in range(10)],
        raw + "second.example/v2/manifest.mpd",
    ]
    result = node(ACTIVITY_ACTIONS, str(JS), "failure-reasons", json.dumps(causes))
    assert result["groups"] == [
        "1 episode: 403 Denied (S01E01)",
        "11 episodes: 451 Unavailable for Legal Reason "
        "(S01E02, S01E03, S01E04, S01E05, S01E06, S01E07, S01E08, S01E09, S01E10, S01E11, S01E12)",
    ]
    assert result["primary"] is True


def test_job_groups_netflix_failures_with_different_or_truncated_references():
    prefix = (
        "NF through Unshackle: HTTP 400: Invalid input: Netflix MSL request failed: "
        "{'code': 'FAIL', 'detail': 'manifest/playapi-105: Viewable not available - validation error. "
    )
    complete = prefix + "(E3-first-reference)'} (ref abc123)"
    truncated = prefix + "(E3-second-truncated-reference (ref def456)"
    cards = [{"service": "NF", "cause": cause} for cause in [complete, truncated]]
    result = node(ACTIVITY_ACTIONS, str(JS), "failure-reasons", json.dumps(cards))
    assert result["groups"] == [
        "2 episodes: 400 Viewable not available - validation error."
    ]
    assert complete in result["expanded"]


@pytest.mark.parametrize(
    "first_line",
    [
        "HTTP 451: Unavailable for Legal Reason",
        "451 Client Error: Unavailable for Legal Reason",
    ],
)
def test_job_parses_multiline_451_and_demotes_retry(first_line):
    cause = (
        f"\n  {first_line}\r\nTraceback from https://example.test/path?token=internal"
    )
    result = node(
        ACTIVITY_ACTIONS, str(JS), "failure-reasons", json.dumps([cause, first_line])
    )
    assert result["groups"] == ["2 episodes: 451 Unavailable for Legal Reason"]
    assert result["primary"] is False
    assert cause in result["expanded"]


def test_job_groups_multiline_causes_by_first_http_error():
    causes = [
        "Provider request failed\nHTTP 451: Denied\nHTTP 403: Forbidden",
        "Provider request failed\n503 Server Error: Service Unavailable",
    ]
    result = node(ACTIVITY_ACTIONS, str(JS), "failure-reasons", json.dumps(causes))
    assert result["groups"] == [
        "1 episode: 451 Denied (S01E01)",
        "1 episode: 503 Service Unavailable (S01E02)",
    ]


def test_job_keeps_retry_primary_for_connection_reset_after_451():
    cause = "HTTP 451: Denied\nTemporary failure: connection reset"
    result = node(
        ACTIVITY_ACTIONS, str(JS), "failure-reasons", json.dumps([cause, cause])
    )
    assert result["groups"] == ["2 episodes: 451 Denied"]
    assert result["primary"] is True


def test_job_transient_pattern_matches_backend():
    from unshacklarr.sync import TRANSIENT

    source = (JS / "activity.js").read_text(encoding="utf-8")
    classifier = re.search(
        r"^const JOB_TRANSIENT = /(.+)/([a-z]*);$", source, re.MULTILINE
    )
    assert classifier is not None
    assert classifier.groups() == (
        TRANSIENT.pattern,
        "i" if TRANSIENT.flags & re.IGNORECASE else "",
    )


def test_job_groups_long_reasons_by_full_sanitized_text():
    prefix = "The sign-in request did not complete. " * 3
    cancelled = f"HTTP 401: {prefix}Sign-in was cancelled"
    rejected = f"HTTP 401: {prefix}Sign-in was rejected"
    causes = [cancelled + " (ref abc123)", cancelled + " (ref def456)", rejected]
    result = node(ACTIVITY_ACTIONS, str(JS), "failure-reasons", json.dumps(causes))
    label = "401 The sign-in request did not complete. The sign-in request did not complete. The sign-in request did…"
    assert result["groups"] == [
        f"2 episodes: {label} (S01E01, S01E02)",
        f"1 episode: {label} (S01E03)",
    ]


def test_single_episode_job_shows_clean_reason_on_card_without_summary():
    cause = "HTTP 403: Denied ?request=first"
    result = node(ACTIVITY_ACTIONS, str(JS), "failure-reasons", json.dumps([cause]))
    assert result["groups"] is None
    assert "403 Denied · took 1 min" in result["folded"]
    assert cause in result["expanded"]


@pytest.mark.parametrize(
    "cause",
    [
        "HTTP 403: Temporarily denied",
        "HTTP 404: Not found",
        "HTTP 451: Temporarily denied",
        "HTTP 451: Denied\nService is temporarily unavailable",
    ],
)
def test_job_keeps_retry_primary_unless_failures_are_clearly_permanent(cause):
    result = node(
        ACTIVITY_ACTIONS, str(JS), "failure-reasons", json.dumps([cause, cause])
    )
    assert result["retry"] == "Retry 2 failed"
    assert result["primary"] is True


def test_job_lists_affected_episodes_only_when_failure_reasons_differ():
    denied = (
        "download worker failed: RuntimeError: Amazon widevine licence HTTP 403: Denied"
    )
    blocked = "451 Client Error: Unavailable for Legal Reason for url: https://example.test/playback"
    result = node(
        ACTIVITY_ACTIONS,
        str(JS),
        "failure-reasons",
        json.dumps([denied, blocked, blocked]),
    )
    assert result["groups"] == [
        "1 episode: 403 Denied (S01E01)",
        "2 episodes: 451 Unavailable for Legal Reason (S01E02, S01E03)",
    ]
    assert denied in result["expanded"]


def test_upgrades_explains_which_files_the_quality_ladder_selects():
    assert (
        node(ACTIVITY_ACTIONS, str(JS), "upgrades")[0].split(".")[0]
        == "Your quality ladder decides which files can be upgraded"
    )


def test_upgrades_replace_sends_the_file_each_find_was_checked_against():
    # #535: the server refuses to replace a file Sonarr imported after the list loaded
    assert node(ACTIVITY_ACTIONS, str(JS), "upgrade-replace") == [
        {
            "path": "/api/download",
            "body": {
                "episodeIds": [123, 456],
                "replace": True,
                "episodeFileIds": {"123": 10},
            },
        }
    ]


SWITCHER = r"""
const fs = require("fs"), vm = require("vm");
const src = fs.readFileSync(process.argv[1], "utf8"), html = fs.readFileSync(process.argv[2], "utf8");
const grab = (name) => src.match(new RegExp(`(?:async )?function ${name}\\b[\\s\\S]*?\\n}\\n`))[0];
const line = (name) => src.match(new RegExp(`^const ${name} = .*;$`, "m"))[0];
const handler = (id) => src.match(new RegExp(`^\\$\\("#${id}"\\)\\.onclick = .*?^\\};`, "ms"))[0];
const doc = { activeElement: null };
const node = (props = {}) => ({
  children: [], attrs: {}, dataset: {}, classList: { toggle() {}, add() {}, remove() {} },
  setAttribute(k, v) { this.attrs[k] = v; }, getAttribute(k) { return this.attrs[k]; },
  removeAttribute(k) { delete this.attrs[k]; },
  replaceChildren(...children) { this.children = children; }, get childElementCount() { return this.children.length; },
  focus() { doc.activeElement = this; },
  getBoundingClientRect: () => ({ left: 0, right: 100, width: 100 }),
  ...props,
});
const conClasses = new Set();
const elements = { "#con-search": node({ value: "" }), "#con": node({ classList: {
  add: (name) => conClasses.add(name), remove: (name) => conClasses.delete(name),
} }) };
const activityNav = node({ dataset: { tab: "log" } });
const filters = ["all", "downloaded", "failed", "kept", "stopped"].map((f) => {
  const count = node();
  return node({ dataset: { f }, count, querySelector: () => count });
});
const buttons = [...html.matchAll(/id="(con-[^"]+)" data-con-view="([^"]+)" aria-pressed="([^"]+)"/g)].map(([, id, conView, pressed]) =>
  elements[`#${id}`] = node({ dataset: { conView }, attrs: { "aria-pressed": pressed } }));
const $ = (s) => {
  if (s.startsWith("#cd-main > ")) return $("#cd-main").children.find((n) => [`.${n.className}`, `#${n.id}`].includes(s.slice(11)));
  const chip = s.match(/^#con-running \[data-fk="([^"]+)"\]$/);
  if (chip) return $("#con-running").children.find((n) => n.dataset.fk === chip[1]);
  const row = s.match(/^\[data-fk="row:([^"]+)"\]$/);
  if (row) return [...$("#runs-live").children, ...$("#runs-history").children].find((n) => n.dataset.hk === `row:${row[1]}`);
  return elements[s] ??= node();
};
let detail = null, modalOpen = false;
const pending = {};
const location = { hash: "#/activity" };
const entries = [{ state: null, hash: location.hash }];
let entry = 0;
const historyStack = {
  get state() { return entries[entry].state; },
  pushState(state, _, hash = location.hash) { entries.splice(++entry, Infinity, { state, hash }); location.hash = hash; },
  replaceState(state, _, hash = location.hash) { entries[entry] = { state, hash }; location.hash = hash; },
  back() { traverse(-1); },
  forward() { traverse(1); },
};
function traverse(delta) {
  if (!entries[entry + delta]) return;
  location.hash = entries[entry += delta].hash;
  ctx.applyRoute({});
}
const panes = ["log", "schedule", "series"].map((id) =>
  elements[`#tab-${id}`] = node({ id: `tab-${id}`, hidden: id !== "log" }));
const strip = $("#con-running"), classes = new Set();
let scroll = () => {}, resize = () => {};
Object.assign(strip, { scrollLeft: 0, scrollWidth: 800, clientWidth: 300,
  addEventListener: (event, listener) => { if (event === "scroll") scroll = listener; },
  classList: { toggle: (name, on) => on ? classes.add(name) : classes.delete(name) },
});
const ctx = { $, innerWidth: 1000, history: historyStack, location, el: (tag, props) => node(props),
  CSS: { supports: () => process.argv[3] !== "chip-overflow" },
  ResizeObserver: class { constructor(callback) { resize = callback; } observe() {} },
  document: Object.assign(doc, { getElementById: (id) => elements[`#${id}`],
    querySelector: (s) => s === "dialog:modal" && modalOpen ? node() : null, querySelectorAll: (s) => ({
    ".con-views [data-con-view]": buttons, "#con-running .chip": $("#con-running").children,
    "#con .crow": [...$("#runs-live").children, ...$("#runs-history").children],
    "#tab-log .con-filters button": filters, "main > section": panes, "nav [data-tab]": [activityNav],
  })[s] || [] }), glideBars() {}, emptyHistory: () => node(),
  scrollTo() {}, focusHeading: (heading) => heading.focus(), getComputedStyle: () => ({ scrollPaddingInlineEnd: "0px" }),
  itemRow: (item) => node({ item, dataset: { hk: `row:${ctx.keyOf(item)}` }, onclick: () => ctx.pickRun(ctx.keyOf(item)) }),
  renderDetail: (card) => { detail = card.id; }, renderJob: (job) => { detail = `job:${job.job}`; },
  nothingPicked: () => { detail = null; $("#cd-main").replaceChildren(); }, keepFocus: (_, draw) => draw(),
  loading: () => node({ className: "loading" }), renderDock() {}, failed: (textContent) => node({ textContent }),
  clearTimeout() {}, setTimeout() {}, activityLater() {}, forgetGoneRuns() {}, followLive() {},
  api: (path) => new Promise((resolve, reject) => { pending[path] = { resolve, reject }; }),
};
vm.createContext(ctx);
if (src.includes("function watchRunningChipEdge")) {
  vm.runInContext(grab("watchRunningChipEdge") + "\n" + line("syncRunningChipEdge"), ctx);
}
vm.runInContext(`let picked_run = null, runBackKey, landOnLive = false, conFilter = "all", runCards = [], runsShown = 50, runsSeq = 0, runsTimer, liveFeed;\n` +
  ["itemKey", "isLive", "isQueued"].map(line).join("\n") + "\n" +
  ["openActivity", "renderConsole", "drawRunningChips", "drawConsole", "jobsOf", "markPicked", "pickRun", "openActivityTool", "showStats"].map(grab).join("\n") +
  '\nthis.keyOf = itemKey;\n' + src.match(/^\$\("#con-stats"\)\.onclick = .*;$/m)[0] + "\n" +
  handler("con-downloads") + "\n" + src.match(/^\$\("#cd-back"\)\.onclick = .*?(?:\};|;)$/ms)[0], ctx);
const pressed = () => buttons.filter((b) => b.attrs["aria-pressed"] === "true").map((b) => b.dataset.conView);
const snapshot = () => [pressed(), $("#con-running").hidden, detail];
const addRuns = (cards, liveOnly = false) => {
  ctx.cards = cards;
  vm.runInContext(`runCards = cards; renderConsole(${liveOnly})`, ctx);
};
for (const name of ["activityIsVisible", "recordActivityDetail", "syncActivityRoute", "closeActivityDetail"]) {
  if (src.includes(`function ${name}(`)) vm.runInContext(grab(name), ctx);
}
vm.runInContext("let activityDetail = null", ctx);
const navigation = require("fs").readFileSync(require("path").join(require("path").dirname(process.argv[1]), "navigation.js"), "utf8");
vm.runInContext("let routed = true, currentTab = 'log', current = null, termSocket = null;\n" +
  ["routeHash", "navigate", "parseRoute", "applyRoute", "showTab"].map((name) =>
    navigation.match(new RegExp(`^function ${name}\\b[\\s\\S]*?^}`, "m"))[0]).join("\n") + "\n" +
  navigation.match(/^document\.querySelectorAll\("nav \[data-tab\]"\)\.forEach\(\(b\) => b\.onclick = [\s\S]*?^\}\);/m)[0], Object.assign(ctx, {
  HASH_OF: { log: "activity" }, TAB_OF: { activity: "log" }, inSettingsSec: () => false,
  updateTitle() {}, closeDetails() {}, cancelSettingsJump() {}, loadSchedule() {}, refreshLog() {},
}));
const inbox = fs.readFileSync(require("path").join(require("path").dirname(process.argv[1]), "inbox.js"), "utf8");
elements["#inbox-dialog"] = node({
  classList: { contains: () => false, toggle() {} },
  style: {}, showModal() { modalOpen = true; }, close() { modalOpen = false; },
});
Object.defineProperty(elements["#inbox-dialog"], "open", { get: () => modalOpen });
Object.assign(ctx, { phoneLayout: () => ctx.innerWidth <= 700, refreshInbox: async () => true, renderInbox() {}, inboxData: null });
vm.runInContext("let inboxOpening = 0;\n" + inbox.slice(inbox.indexOf("async function openInbox("), inbox.indexOf('$("#bell").onclick')), ctx);
const active = { id: "live", series: "Show", sxxeyy: "S01E01", outcome: "running", step: "downloading", batch: "batch" };
const queued = { ...active, id: "queued", sxxeyy: "S01E02", waiting: true, step: "queued" };
const history = { id: "old", series: "Older", outcome: "downloaded" };
async function lateRuns(selection) {
  // On phones opening Activity from the menu would automatically open the first live download.
  ctx.innerWidth = 500;
  if (selection !== "stats") addRuns([active, history]); // Cached rows remain available during a refresh.
  vm.runInContext("landOnLive = true", ctx);
  const request = ctx.openActivity();
  if (selection === "stats") $("#con-stats").onclick();
  if (selection === "downloads") $("#con-downloads").onclick({ currentTarget: $("#con-downloads") });
  if (selection === "run") $("#runs-history").children[0].onclick();
  pending["/api/runs"].resolve([active, history]);
  await request;
  console.log(JSON.stringify([pressed(), detail]));
}
async function lateAutoOpen(destination) {
  ctx.innerWidth = 390;
  vm.runInContext("landOnLive = true", ctx);
  const request = ctx.openActivity();
  if (destination === "series") ctx.showTab("series");
  if (destination === "inbox") { modalOpen = true; historyStack.pushState({ inbox: true }); }
  if (destination === "drawer") historyStack.pushState(null, "", "#/activity/s/12/episodes");
  pending["/api/runs"].resolve([active, history]);
  await request;
  console.log(JSON.stringify([detail, entry, historyStack.state?.activity ?? null]));
}
async function activityNavClicks() {
  // Leaving a wide selection behind makes narrow re-entry reconcile the old detail before auto-opening Live.
  addRuns([history]);
  $("#runs-history").children[0].onclick();
  ctx.showTab("schedule");
  ctx.innerWidth = 390;
  const click = async () => {
    activityNav.onclick({ button: 0, preventDefault() {} });
    pending["/api/runs"].resolve([active, history]);
    await new Promise(setImmediate);
    return [conClasses.has("open"), detail, historyStack.state?.activity?.id ?? null];
  };
  const fromSchedule = await click();
  $("#cd-back").onclick();
  const afterBack = [conClasses.has("open"), detail];
  console.log(JSON.stringify([fromSchedule, afterBack, await click()]));
}
async function failedRuns(selection) {
  const request = ctx.openActivity();
  if (selection === "stats") $("#con-stats").onclick();
  else {
    const id = html.match(/id="cd-main"><div ([^>]+)/)[1].match(/\bid="([^"]+)"/)?.[1];
    $("#cd-main").replaceChildren(node({ className: "loading", id }));
  }
  const loader = $("#cd-main").children[0];
  pending["/api/runs"].reject(Error("network offline"));
  await request;
  console.log(JSON.stringify([pressed(), $("#cd-main").children[0] === loader, $("#runs-live").children[0].textContent]));
}
function switchViews() {
const states = [pressed()];
addRuns([queued, history]);
states.push(snapshot());
addRuns([active, queued, history]);
const chip = $("#con-running").children[0];
const chipCount = $("#con-running").childElementCount;
addRuns([{ ...active, live: { progress: 10 } }, queued, history], true);
const steady = chip === $("#con-running").children[0];
$("#con-stats").onclick();
states.push(snapshot());
$("#runs-history").children[0].onclick();
states.push(snapshot());
$("#con-stats").onclick();
$("#runs-live").children[0].onclick();
states.push(snapshot());
$("#runs-history").children[0].onclick();
chip.onclick();
states.push(snapshot(), chip.attrs["aria-current"]);
vm.runInContext('picked_run = "serve"; markPicked(picked_run); landOnLive = true; renderConsole()', ctx);
states.push(snapshot());
$("#con-downloads").onclick({ currentTarget: $("#con-downloads") });
states.push(snapshot());
addRuns([history]);
states.push($("#con-running").hidden);
console.log(JSON.stringify({ states, chipCount, steady }));
}
const scenario = process.argv[3];
if (scenario === "chip-overflow") {
  const cue = () => classes.has("more-chips");
  addRuns([active]);
  const atStart = cue();
  strip.scrollLeft = 500; scroll();
  const atEnd = cue();
  strip.scrollLeft = 0; scroll();
  const backAtStart = cue();
  strip.clientWidth = 800; resize();
  console.log(JSON.stringify([atStart, atEnd, backAtStart, cue()]));
}
else if (scenario === "mixed-history") {
  const cards = ["downloaded", "downloaded", "failed"].map((outcome, i) => ({
    ...history, batch: "mixed", id: `r${i}`, sxxeyy: `S01E0${i + 1}`, outcome,
  }));
  addRuns([...cards, active, { ...queued, outcome: "downloaded" }]);
  const counts = filters.map((b) => b.count.textContent);
  const rows = ["downloaded", "failed"].map((filter) => {
    ctx.filter = filter;
    vm.runInContext("conFilter = filter; renderConsole()", ctx);
    return $("#runs-history").children.map(({ item }) => item?.cards?.map((c) => c.outcome) || [item?.outcome]);
  });
  console.log(JSON.stringify([counts, rows]));
}
else if (scenario === "mixed-series-history") {
  const episodeId = process.argv[4] === "legacy" ? undefined : 9;
  const first = { ...history, batch: "catch-up", series: "Alpha", tvdbId: 1, episodeId, sxxeyy: "S01E01" };
  addRuns([
    { ...first, id: "alpha-new", started: "2026-11-03" },
    { ...first, id: "beta", series: "Beta", tvdbId: 2, started: "2026-11-02", outcome: "failed" },
    { ...first, id: "alpha-old", started: "2026-11-01", outcome: "failed" },
  ]);
  const counts = () => filters.map((b) => b.count.textContent);
  const all = counts();
  $("#con-search").value = "beta";
  vm.runInContext('conFilter = "failed"; renderConsole()', ctx);
  const rows = $("#runs-history").children.map(({ item }) => item?.cards?.map((c) => c.id) || [item?.id]);
  console.log(JSON.stringify([all, counts(), rows]));
}
else if (scenario === "fail-stats" || scenario === "fail-downloads") failedRuns(scenario.slice(5));
else if (scenario === "back-to-chip") {
  ctx.innerWidth = 500;
  addRuns([active, history]);
  const chip = strip.children[0], back = $("#cd-back");
  chip.onclick();
  const opened = detail;
  back.focus();
  back.onclick();
  console.log(JSON.stringify([opened, detail, doc.activeElement === chip]));
}
else if (scenario === "phone-history") {
  ctx.innerWidth = 390;
  addRuns([active, history]);
  const row = () => $("#runs-history").children[0];
  row().onclick();
  const opened = detail;
  historyStack.back();
  const browserBack = [detail, doc.activeElement === row()];
  historyStack.forward();
  const browserForward = detail;
  $("#cd-back").onclick();
  const buttonBack = [detail, doc.activeElement === row()];
  $("#con-stats").onclick();
  const stats = pressed();
  historyStack.back();
  console.log(JSON.stringify([opened, browserBack, browserForward, buttonBack, stats, pressed(), doc.activeElement === $("#con-stats")]));
}
else if (scenario === "reload-stats") {
  ctx.innerWidth = 390;
  $("#con-stats").onclick();
  vm.runInContext("routed = false; picked_run = activityDetail = null", ctx);
  addRuns([]);
  ctx.applyRoute();
  const reloaded = pressed();
  historyStack.back();
  console.log(JSON.stringify([reloaded, pressed(), doc.activeElement === $("#con-stats")]));
}
else if (scenario === "inbox-jump-to-downloads") {
  ctx.innerWidth = 390;
  $("#con-stats").onclick();
  ctx.openInbox();
  const state = () => [pressed(), modalOpen];
  const covered = state();
  traverse(-2);
  const backToList = state();
  traverse(2);
  const forwardToInbox = state();
  historyStack.back();
  console.log(JSON.stringify([covered, backToList, forwardToInbox, state()]));
}
else if (scenario === "reenter-activity") {
  ctx.innerWidth = Number(process.argv[4]);
  addRuns([history]);
  $("#runs-history").children[0].onclick();
  const opened = [detail, conClasses.has("open")];
  ctx.showTab("schedule");
  ctx.showTab("log");
  const reentered = [detail, conClasses.has("open"), historyStack.state];
  historyStack.back();
  const back = location.hash;
  historyStack.back();
  console.log(JSON.stringify([opened, reentered, back, location.hash, detail]));
}
else if (scenario === "reenter-after-resize") {
  addRuns([history]);
  $("#runs-history").children[0].onclick();
  const wide = [detail, conClasses.has("open"), historyStack.state];
  ctx.showTab("schedule");
  ctx.innerWidth = 390;
  activityNav.focus();
  ctx.showTab("log");
  console.log(JSON.stringify([wide, detail, conClasses.has("open"), doc.activeElement === activityNav]));
}
else if (scenario === "activity-nav-clicks") activityNavClicks();
else if (scenario === "late-auto-open") lateAutoOpen(process.argv[4]);
else if (scenario === "downloads-width") {
  addRuns([active, history]);
  $("#runs-history").children[0].onclick();
  const downloads = $("#con-downloads"), list = $("#runs-history"), row = list.children[0];
  const state = () => [detail, downloads.getAttribute("aria-pressed"), list.children[0] === row];
  const before = state();
  const click = () => downloads.onclick({ currentTarget: downloads });
  click();
  const wide = state();
  ctx.innerWidth = 500;
  click();
  console.log(JSON.stringify([before, wide, state()]));
}
else if (scenario) lateRuns(scenario);
else switchViews();
"""


def switcher(*args):
    return node(SWITCHER, str(JS / "activity.js"), str(JS.parent / "index.html"), *args)


def test_running_strip_keeps_overflow_cue_without_scroll_timeline():
    assert switcher("chip-overflow") == [True, False, True, False]
    css = load_css()
    assert re.search(
        r"@supports not \(animation-timeline: scroll\(\)\)\s*\{\s*"
        r":is\([^\n]*\.con-running[^\n]*\)\.more-chips\s*\{[^}]*mask-image:",
        css,
    )


def test_switcher_follows_run_selection_and_only_shows_chips_for_running_downloads():
    shown = switcher()
    assert shown == {
        "chipCount": 1,
        "steady": True,
        "states": [
            ["downloads"],
            [["downloads"], True, "queued"],
            [["stats"], True, "queued"],
            [["downloads"], False, "old"],
            [["downloads"], False, "job:batch"],
            [["downloads"], False, "job:batch"],
            "true",
            [[], True, "job:batch"],
            [["downloads"], False, "job:batch"],
            True,
        ],
    }


@pytest.mark.parametrize(
    ("selection", "expected"),
    [
        ("stats", [["stats"], None]),
        ("downloads", [["downloads"], None]),
        ("run", [["downloads"], "old"]),
    ],
)
def test_pending_runs_do_not_override_an_explicit_selection(selection, expected):
    assert switcher(selection) == expected


def test_failed_runs_leave_a_pending_tool_loader_in_place():
    assert switcher("fail-stats") == [
        ["stats"],
        True,
        "Could not load the downloads: network offline",
    ]
    assert switcher("fail-downloads") == [
        ["downloads"],
        False,
        "Could not load the downloads: network offline",
    ]


def test_history_outcomes_count_and_keep_whole_jobs_without_running_jobs():
    mixed = ["downloaded", "downloaded", "failed"]
    assert switcher("mixed-history") == [
        ["(1)", "(1)", "(1)", "(0)", "(0)"],
        [[mixed], [mixed]],
    ]


@pytest.mark.parametrize("identity", ["episode-id", "legacy"])
def test_catch_up_history_counts_and_keeps_same_number_episodes_from_different_series(
    identity,
):
    assert switcher("mixed-series-history", identity) == [
        ["(1)", "(1)", "(1)", "(0)", "(0)"],
        ["(1)", "(0)", "(1)", "(0)", "(0)"],
        [["alpha-new", "beta"]],
    ]


def test_back_from_a_running_download_returns_focus_to_its_chip():
    assert switcher("back-to-chip") == ["live", None, True]


def test_phone_activity_browser_and_in_app_back_restore_the_list_and_opener():
    assert switcher("phone-history") == [
        "old",
        [None, True],
        "old",
        [None, True],
        ["stats"],
        ["downloads"],
        True,
    ]


def test_phone_activity_reload_restores_stats_before_browser_back():
    assert switcher("reload-stats") == [["stats"], ["downloads"], True]


def test_history_menu_reconciles_activity_when_traversing_across_the_full_inbox():
    assert switcher("inbox-jump-to-downloads") == [
        [["stats"], True],
        [["downloads"], False],
        [["stats"], True],
        [["stats"], False],
    ]


def test_reentering_activity_from_schedule_uses_the_destination_detail():
    assert switcher("reenter-activity", "390") == [
        ["old", True],
        [None, False, None],
        "#/schedule",
        "#/activity",
        "old",
    ]


def test_reentering_wide_activity_keeps_the_side_by_side_run_selection():
    assert switcher("reenter-activity", "1440") == [
        ["old", True],
        ["old", True, None],
        "#/schedule",
        "#/activity",
        "old",
    ]


def test_reentering_activity_after_resize_closes_the_wide_selection_without_moving_focus():
    assert switcher("reenter-after-resize") == [["old", True, None], None, False, True]


def test_phone_activity_nav_opens_the_live_download_on_entry_and_reclick():
    assert switcher("activity-nav-clicks") == [
        [True, "live", "live"],
        [False, None],
        [True, "live", "live"],
    ]


@pytest.mark.parametrize("destination", ["series", "inbox", "drawer"])
def test_late_activity_response_does_not_open_a_run_behind_another_view(destination):
    assert switcher("late-auto-open", destination) == [None, 1, None]


def test_pressed_downloads_keeps_wide_detail_but_returns_to_the_narrow_list():
    assert switcher("downloads-width") == [
        ["old", "true", True],
        ["old", "true", True],
        [None, "true", False],
    ]


def test_late_languages_error_does_not_replace_stats_content():
    assert node(PANES, str(JS / "activity.js"), '["languages", "stats"]') == {
        "title": "Stats",
        "heading": "Stats",
        "unchanged": True,
    }


@pytest.mark.parametrize("suggestions", [{"2": {"service": "SBS", "count": 8}}, {}])
@pytest.mark.parametrize("failure", [False, True])
def test_series_refresh_displays_new_search_before_a_slower_saved_result(
    suggestions, failure
):
    shown = node(
        r"""
const fs = require("fs"), vm = require("vm");
const src = fs.readFileSync(process.argv[1], "utf8"), suggestions = JSON.parse(process.argv[2]);
const failure = JSON.parse(process.argv[3]), errors = [];
const s = { tvdbId: 1, id: 10, title: "Show" }, stub = { replaceChildren() {}, setAttribute() {}, removeAttribute() {} };
let rendered;
const pages = Object.fromEntries(Array.from({length: 10}, (_, i) => [i + 1, {url: `https://iview/season-${i + 1}`} ]));
const ctx = { S: { services: ["IV", "SBS", "NF"], config: { series: { 1: {season_pages: pages} } } }, current: s, epElsewhere: { 3: { service: "NF" } }, epElsewhereFresh: false,
  $: () => stub, el: () => ({}), seriesSvcs: () => "IV", slowHint: () => 0, clearTimeout() {},
  api: async (path, opts) => {
    if (opts.wait < 1100) throw Error("No answer before slow season pages and services finish");
    return { elsewhere: suggestions, elsewhere_error: failure ? "Search failed" : undefined, available: {}, checked: "2026-11-13T02:00:00Z" };
  },
  viewAvail: (x) => x, localTitles() {}, renderSeason: () => { rendered = ctx.epElsewhere; },
  renderPreview() {}, renderCatchUp() {}, checkLabel() {}, renderSeriesLanguage() {}, toast: (message) => { errors.push(message); } };
vm.createContext(ctx);
vm.runInContext(src.match(/async function askService\b[\s\S]*?\n}\n/)[0], ctx);
(async () => {
  await ctx.askService(s);
  const cache = src.match(/api\(`\/api\/probe\/\$\{s.tvdbId\}`\)\.then\((\(hit\) => \{[\s\S]*?)\n    }\)\.catch/)[1] + "\n}";
  ctx.s = s;
  vm.runInContext(`(${cache})({elsewhere: {4: {service: "STAN"}}, checked: "2026-11-13T03:00:00Z", elsewhere_checked: "2026-11-12T02:00:00Z"})`, ctx);
  console.log(JSON.stringify({ rendered, kept: ctx.epElsewhere, errors }));
})();
""",
        str(JS / "series.js"),
        json.dumps(suggestions),
        json.dumps(failure),
    )
    assert shown == {
        "rendered": suggestions,
        "kept": suggestions,
        "errors": [
            "Availability refreshed, but the search on other services failed: Search failed"
        ]
        if failure
        else [],
    }


@pytest.mark.parametrize("on_service", ["none", "future", "aired"])
def test_other_service_suggestions_are_visible_when_every_aired_episode_is_on_disk(
    on_service,
):
    shown = node(
        r"""
const fs = require("fs"), vm = require("vm"), src = fs.readFileSync(process.argv[1], "utf8");
const box = { hidden: true, classList: {toggle() {}}, replaceChildren(...kids) { this.kids = kids; } };
const onService = process.argv[2];
const ctx = { $: () => box, svcName: (tag) => tag, COUNT: { episode: (n) => n === 1 ? "1 episode" : `${n} episodes`, upgrade: (n) => `${n}`, missingEpisode: (n) => `${n}` }, current: {tvdbId: 1}, S: {config: {series: {1: {service: "BINGE"}}}},
  epSeasons: {7: [{id: 1, seasonNumber: 7, hasFile: true, sonarrAir: "2000-01-01T00:00:00Z"}, {id: 2, seasonNumber: 7, hasFile: false, sonarrAir: "2999-01-01T00:00:00Z"}]},
  epAvail: onService === "none" ? {} : {[onService === "aired" ? 1 : 2]: {service: "S07E01"}}, epBusy: new Map(), epPages: {}, epElsewhere: {7: {service: "NINE", count: 5, url: "https://9now/paramedics"}},
  state: (e) => e.hasFile ? "disk" : "soon", belowAsked: () => false, seriesSvcs: () => "BINGE", seasonSvc: () => "BINGE",
  document: {querySelectorAll: () => []}, el: (tag, props = {}, ...kids) => ({tag, ...props, kids}) };
vm.createContext(ctx);
vm.runInContext(src.match(/function renderCatchUp\b[\s\S]*?\n}\n/)[0], ctx);
ctx.renderCatchUp();
console.log(JSON.stringify({hidden: box.hidden, content: JSON.stringify(box.kids || [])}));
""",
        str(JS / "series.js"),
        on_service,
    )
    assert shown["hidden"] is (on_service == "aired")
    assert ("Season 7 is on NINE (5 episodes)" in shown["content"]) is (
        on_service != "aired"
    )


@pytest.mark.parametrize(
    "first,second,heading",
    [("stats", "left", "Waiting in downloads"), ("left", "stats", "Stats")],
)
def test_a_late_answer_does_not_fill_the_pane_of_the_one_picked_since(
    first, second, heading
):
    shown = node(PANES, str(JS / "activity.js"), json.dumps([first, second]))
    assert shown == {"title": heading, "heading": heading}


def test_terminal_says_so_when_it_closes_before_any_output():
    written = node(TERMINAL, str(JS / "attempts.js"), "silent")
    assert len(written) == 1 and "WebSocket" in written[0]


def test_terminal_stays_quiet_when_it_closes_after_output():
    assert node(TERMINAL, str(JS / "attempts.js"), "output first") == ["output"]


def test_terminal_stays_quiet_when_the_server_ends_it_cleanly_with_no_output():
    assert (
        node(TERMINAL, str(JS / "attempts.js"), "clean") == []
    )  # a cancelled episode has no log


def test_terminal_ignores_the_close_of_a_socket_it_already_replaced():
    assert node(TERMINAL, str(JS / "attempts.js"), "replaced") == []


def test_opening_languages_clears_the_dock_of_the_download_shown_before():
    # The dock's Stop, Retry and Pause act on the download it was drawn for: Languages is no download
    shown = node(
        r"""
const fs = require("fs"), vm = require("vm");
const src = fs.readFileSync(process.argv[1], "utf8");
const grab = (name) => src.match(new RegExp(`(?:async )?function ${name}\\b[\\s\\S]*?\\n}\\n`))[0];
const docks = [];
const stub = { textContent: "", hidden: false, classList: { add() {} }, replaceChildren() {} };
const ctx = { $: () => stub, document: { querySelectorAll: () => [] }, api: () => new Promise(() => {}),
  renderDock: (d) => docks.push(d), clearTimeout() {} };
vm.createContext(ctx);
vm.runInContext(`var picked_run = null, langTimer = null, langLast = null;\n${grab("markPicked")}\n${grab("showLanguages")}`, ctx);
ctx.showLanguages();
console.log(JSON.stringify(docks));
""",
        str(JS / "activity.js"),
    )
    assert shown == [None]


QUEUE_AGAIN_THEN_CANCEL = r"""
const fs = require("fs"), vm = require("vm");
const src = fs.readFileSync(process.argv[1], "utf8");
const grab = (name) => src.match(new RegExp(`(?:async )?function ${name}\\b[\\s\\S]*?\\n}\\n`))[0];
const cancelled = JSON.parse(process.argv[2]);
const posts = [];
const ctx = { TextEncoder, runCards: [cancelled], renderConsole() {}, toast() {}, openActivity() {},
  api: async (path) => { posts.push(path); return {}; } };
vm.createContext(ctx);
vm.runInContext(["cancelLocally", "requeue", "unqueue"].map(grab).join("\n"), ctx);
(async () => {
  await ctx.requeue(cancelled);
  const queued = ctx.runCards[0];
  await ctx.unqueue(queued);
  console.log(JSON.stringify({ id: queued.id, removed: posts[1] }));
})();
"""


def test_a_card_queued_again_from_activity_is_the_one_its_sonarr_queues_and_cancels():
    # Queued again, a cancelled card shows at once under the id the server gives it, another Sonarr's episode 42 never
    # under the main Sonarr's; its cross then cancels that Sonarr's episode
    from urllib.parse import parse_qs, urlsplit

    from unshacklarr import sync

    ep = {
        "id": 42,
        "seasonNumber": 1,
        "episodeNumber": 2,
        "series": {"title": "Show", "tvdbId": 7},
    }
    ids = set()
    for sonarr in ("", "sonarr-4k", "Anime HD"):
        with sync.on_instance({"name": sonarr} if sonarr else None):
            server = sync.queued_card(ep, {"service": "TEST"}, "manual", "J")["id"]
        cancelled = {
            "id": "run1",
            "episodeId": 42,
            "batch": "J",
            "outcome": "cancelled",
            **({"instance": sonarr} if sonarr else {}),
        }
        page = node(
            QUEUE_AGAIN_THEN_CANCEL, str(JS / "activity.js"), json.dumps(cancelled)
        )
        assert page["id"] == server
        removed = urlsplit(page["removed"])
        assert removed.path == "/api/queue/42/remove"
        assert parse_qs(removed.query) == ({"sonarr": [sonarr]} if sonarr else {})
        ids.add(server)
    assert len(ids) == 3 and "waiting-42" in ids


def test_a_standalone_queued_card_offers_cancel_for_its_sonarr():
    result = node(
        r"""
const fs = require("fs"), vm = require("vm");
const src = fs.readFileSync(process.argv[1], "utf8");
const grab = (name) => src.match(new RegExp(`(?:async )?function ${name}\\b[\\s\\S]*?\\n}\\n`))[0];
const posts = [];
const card = { id: "waiting-736f6e6172722d346b-42", episodeId: 42, instance: "sonarr-4k", sxxeyy: "S01E02",
  series: "Show", service: "TEST", kind: "manual", started: "2026-12-04T01:29:00Z", outcome: "running", waiting: true, paused: true };
const historyCard = { id: "20261204-013000-42", episodeId: 42, instance: "sonarr-4k", sxxeyy: "S01E02",
  series: "Show", service: "TEST", kind: "manual", outcome: "cancelled", waiting: false, started: "2026-12-04T01:30:00Z" };
function runCase(width, mode) {
  const classes = new Set(["open"]);
  const stub = () => ({ textContent: "", title: "", value: "", hidden: false, open: false,
    classList: { add: (c) => classes.add(c), remove: (c) => classes.delete(c) }, replaceChildren() {}, cloneNode() { return { onclick: null }; } });
  const con = stub(), raw = stub();
  raw.open = true;
  let rendered = null, nothing = 0, inflight = null, streamed = [], docks = [];
  const stack = mode === "phone-reload" || width <= 700 ? [{}, { activity: { id: card.id, tool: false, backKey: null, hash: "#log" } }] : [{}];
  let idx = stack.length - 1;
  const history = {
    get state() { return stack[idx]; },
    replaceState(s) { stack[idx] = s; },
    back() { if (idx > 0) idx -= 1; },
  };
  const ctx = {
    innerWidth: width,
    history,
    LOCALE: "en",
    S: { series: [] },
    KIND: { manual: "started by hand" },
    termFor: null,
    document: { querySelectorAll: () => [] },
    $: (sel) => (sel === "#con" ? con : sel === "#cd-raw" ? raw : stub()),
    el: (tag, props = {}, ...children) => ({ tag, ...props, children, cloneNode() { return { tag, ...props, children }; } }),
    isLive: (c) => c.outcome === "running",
    itemKey: (i) => (i ? (i.job ? `job:${i.job}` : i.id) : null),
    itemRow: (i) => i,
    emptyHistory: () => ({}),
    drawRunningChips() {},
    glideBars() {},
    activityIsVisible: () => false,
    recordActivityDetail() {},
    markPicked: () => "downloads",
    renderJob() {},
    thumb: () => ({}),
    posterOf: () => "",
    svcName: (s) => s,
    day: () => "today",
    time: () => "01:30",
    runBody: () => [],
    streamRun: (c) => streamed.push(c.id),
    renderDock: (d) => docks.push(d),
    dockOf: (c) => ({ id: c.id }),
    onRendered: (r) => { rendered = r; },
    nothingPicked: () => { rendered = null; nothing += 1; },
    setupButton: () => "",
    signInAction: () => "",
    toast() {},
    api: async (path) => {
      posts.push(path);
      inflight = { labels: ctx.runActs(ctx.runCards[0]).map((a) => a.textContent), rawHidden: raw.hidden, streamed: [...streamed], lastDock: docks[docks.length - 1] };
      return {};
    },
    renderConsole: () => ctx.drawConsole(false),
    openActivity: () => {
      ctx.runCards = mode === "phone-reload" ? [card] : [historyCard];
      ctx.runsLoaded = true;
      ctx.renderConsole();
    },
  };
  vm.createContext(ctx);
  vm.runInContext(
    `var runCards = ${mode === "phone-reload" ? "[]" : `[${JSON.stringify(card)}]`}, picked_run = ${JSON.stringify(card.id)}, conFilter = "all", runsShown = 50, landOnLive = false, runsLoaded = ${mode !== "phone-reload"}, runBackKey = null, activityDetail = ${width <= 700 ? JSON.stringify({ id: card.id }) : "null"};\n` +
    ["jobsOf", "drawConsole", "dropWaitingDetail", "renderDetail", "cancelLocally", "unqueue", "runActs"].map(grab).join("\n") +
    "\nconst _origRenderDetail = renderDetail; renderDetail = (c) => { _origRenderDetail(c); onRendered({ id: c.id, acts: runActs(c).map((a) => [a.textContent, a.dataset?.fk]) }); };",
    ctx
  );
  return (async () => {
    if (mode === "cancel") {
      const initialLabels = ctx.runActs(ctx.runCards[0]).map((a) => a.textContent);
      const cancel = ctx.runActs(ctx.runCards[0]).find((a) => a.textContent === "Cancel");
      await cancel.onclick();
      return { initialLabels, inflight, picked: ctx.picked_run, rendered, nothing, conOpen: classes.has("open"), stack, idx, streamed };
    }
    if (mode === "phone-reload") {
      ctx.renderConsole();
      const beforeLoad = ctx.picked_run;
      ctx.openActivity();
      return { beforeLoad, picked: ctx.picked_run, renderedId: rendered?.id, conOpen: classes.has("open") };
    }
    ctx.openActivity();
    return { picked: ctx.picked_run, renderedId: rendered?.id, conOpen: classes.has("open") };
  })();
}
(async () => {
  const desktop = await runCase(1200, "cancel");
  const mobile = await runCase(600, "cancel");
  const externalRefresh = await runCase(1200, "refresh");
  const phoneReload = await runCase(600, "phone-reload");
  console.log(JSON.stringify({ posts, desktop, mobile, externalRefresh, phoneReload }));
})();
""",
        str(JS / "activity.js"),
    )
    assert result["posts"] == [
        "/api/queue/42/remove?sonarr=sonarr-4k",
        "/api/queue/42/remove?sonarr=sonarr-4k",
    ]
    assert result["desktop"]["initialLabels"] == ["Cancel"]
    assert result["desktop"]["inflight"] == {
        "labels": [],
        "rawHidden": True,
        "streamed": [],
        "lastDock": None,
    }
    assert result["desktop"]["picked"] == "20261204-013000-42"
    assert result["desktop"]["rendered"]["id"] == "20261204-013000-42"
    assert ["Delete", "delete"] in result["desktop"]["rendered"]["acts"]
    assert result["desktop"]["streamed"] == ["20261204-013000-42"]
    assert result["mobile"]["picked"] is None
    assert result["mobile"]["rendered"] is None
    assert result["mobile"]["nothing"] == 1
    assert result["mobile"]["conOpen"] is False
    assert result["mobile"]["idx"] == 0
    assert result["mobile"]["stack"] == [{}, {}]
    assert result["externalRefresh"]["picked"] == "20261204-013000-42"
    assert result["externalRefresh"]["renderedId"] == "20261204-013000-42"
    assert result["phoneReload"] == {
        "beforeLoad": "waiting-736f6e6172722d346b-42",
        "picked": "waiting-736f6e6172722d346b-42",
        "renderedId": "waiting-736f6e6172722d346b-42",
        "conOpen": True,
    }


def test_queued_card_edge_cases_inbox_refresh_dedup_and_instance_label():
    result = node(
        r"""
const fs = require("fs"), vm = require("vm");
const src = fs.readFileSync(process.argv[1], "utf8");
const grab = (name) => src.match(new RegExp(`(?:async )?function ${name}\\b[\\s\\S]*?\\n}\\n`))[0];
const card4k = { id: "waiting-736f6e6172722d346b-42", episodeId: 42, instance: "sonarr-4k", sxxeyy: "S01E02",
  series: "Show", service: "TEST", kind: "manual", started: "2026-12-04T01:29:00Z", outcome: "running", waiting: true };
const cardMain = { ...card4k, id: "waiting-42", instance: "" };

// 1. Background refresh while Inbox is open over a queued phone detail strips activity without calling history.back()
let backs = 0;
const inboxStack = [{}, { inbox: true, activity: { id: card4k.id, tool: false, backKey: null, hash: "#log" } }];
const history = { get state() { return inboxStack[1]; }, replaceState(s) { inboxStack[1] = s; }, back() { backs += 1; } };
const stub = () => ({ textContent: "", title: "", value: "", hidden: false, open: false, children: [], classList: { add() {}, remove() {} }, replaceChildren(...kids) { this.children = kids; }, querySelector: () => null, insertBefore(node) { this.children.push(node); } });
const cdMain = stub();
let resolveCancel;
const posts = [];
const ctx = {
  innerWidth: 600, history, LOCALE: "en", S: { series: [] }, KIND: { manual: "started by hand" }, termFor: null,
  FINISHING: new Set(), jobHidden: new Set(), jobCards: new Map(), openCards: new Set(), following: null,
  document: { hidden: false, querySelectorAll: () => [] },
  $: (sel) => sel === "#cd-main" ? cdMain : stub(),
  el: (tag, props = {}, ...children) => ({ tag, ...props, children, cloneNode() { return { tag, ...props, children }; }, insertBefore(node) { this.children.push(node); } }),
  isLive: (c) => c.outcome === "running", isQueued: () => true, afterTracks: () => "", speedOf: () => "",
  svcName: (s) => s, day: () => "today", time: () => "01:30", duration: () => "1 s", outcomeOf: (c) => c.outcome,
  thumb: () => ({}), posterOf: () => "", pulse: () => ({}), hovering: () => "", icon: () => "",
  stepStates: () => ["wait"], jobTotals: () => [], jobDone: () => ({}), jobFailure: () => null, signInFailed: () => false, signInAction: () => "",
  cardActs: () => [], runBody: () => [], renderDock() {}, dockOf: () => ({}), DOCK: { play: "", pause: "", stop: "", retry: "" },
  itemKey: (i) => i?.id || null, itemRow: (i) => i, emptyHistory: () => ({}), drawRunningChips() {}, glideBars() {},
  activityIsVisible: () => false, recordActivityDetail() {}, markPicked: () => "downloads", renderDetail() {},
  nothingPicked() {}, setupButton: () => "", toast() {}, followLive() {}, forgetGoneRuns() {},
  further: () => false, failed: () => ({}), activityLater() {}, clearTimeout() {}, setTimeout: () => 0,
  renderConsole: () => ctx.drawConsole(false),
  api: (path) => {
    if (path.startsWith("/api/queue/")) { posts.push(path); return new Promise((r) => { resolveCancel = r; }); }
    if (path === "/api/runs") return Promise.resolve([card4k]);
    return Promise.resolve({ items: [] });
  },
};
vm.createContext(ctx);
vm.runInContext(
  `var runCards = [${JSON.stringify(card4k)}], picked_run = ${JSON.stringify(card4k.id)}, conFilter = "all", runsShown = 50, landOnLive = false, runsLoaded = true, runBackKey = null, activityDetail = ${JSON.stringify({ id: card4k.id })}, runsSeq = 0, runsTimer = null, liveFeed = null;\n` +
  `const cancellingIds = new Set();\n` +
  ["jobsOf", "cardKind", "jobState", "jobRow", "renderJob", "drawConsole", "dropWaitingDetail", "openActivity", "cancelLocally", "unqueue", "runActs", "listRow"].map(grab).join("\n"),
  ctx
);
(async () => {
  // 1. Inbox open: refresh sees card4k vanished -> strips activity from state, does NOT call history.back()
  ctx.runCards = [];
  ctx.drawConsole(false);
  const afterInboxRefresh = { backs, state: inboxStack[1] };

  // 2. Refresh while cancel POST is pending keeps optimistic cancelled state (no duplicate POST),
  //    AND if Inbox opened before cancel completes, completion strips activity without calling history.back().
  inboxStack[1] = { inbox: true, activity: { id: card4k.id, tool: false, backKey: null, hash: "#log" } };
  ctx.runCards = [card4k];
  ctx.picked_run = card4k.id;
  const pending = ctx.unqueue(card4k);
  await ctx.openActivity();
  const labelsDuringRefresh = ctx.runActs(ctx.runCards[0]).map((a) => a.textContent);
  // While pending cancel is in flight, grouped job card omits "Queue it again" (avoids sending temporary waiting-* id)
  ctx.renderJob({ job: "j4k", cards: [ctx.runCards[0], { ...card4k, id: "waiting-736f6e6172722d346b-43", episodeId: 43, sxxeyy: "S01E03" }] });
  const groupedDuringCancel = JSON.stringify(cdMain.children);
  await ctx.unqueue(card4k);  // duplicate click ignored while in flight
  resolveCancel({});
  await pending;
  const afterInboxCancelComplete = { backs, state: inboxStack[1] };

  // 3. Duplicate episode rows AND grouped job rows/cards across main Sonarr and sonarr-4k render distinct labels
  const mainText = JSON.stringify(ctx.listRow(cardMain));
  const otherText = JSON.stringify(ctx.listRow(card4k));
  const mainJobRow = JSON.stringify(ctx.jobRow({ job: "jm", cards: [cardMain, { ...cardMain, id: "waiting-43", episodeId: 43, sxxeyy: "S01E03" }] }));
  const otherJobRow = JSON.stringify(ctx.jobRow({ job: "j4k", cards: [card4k, { ...card4k, id: "waiting-736f6e6172722d346b-43", episodeId: 43, sxxeyy: "S01E03" }] }));
  console.log(JSON.stringify({
    afterInboxRefresh,
    afterInboxCancelComplete,
    labelsDuringRefresh,
    cancelPosts: posts.length,
    mainHas4k: mainText.includes("sonarr-4k"),
    otherHas4k: otherText.includes("sonarr-4k"),
    mainJobHas4k: mainJobRow.includes("sonarr-4k"),
    otherJobHas4k: otherJobRow.includes("sonarr-4k"),
    groupedCardHas4k: groupedDuringCancel.includes("sonarr-4k"),
    groupedHidesRequeueDuringCancel: !groupedDuringCancel.includes("Queue it again"),
  }));
})();
""",
        str(JS / "activity.js"),
    )
    assert result == {
        "afterInboxRefresh": {"backs": 0, "state": {"inbox": True}},
        "afterInboxCancelComplete": {"backs": 0, "state": {"inbox": True}},
        "labelsDuringRefresh": [],
        "cancelPosts": 1,
        "mainHas4k": False,
        "otherHas4k": True,
        "mainJobHas4k": False,
        "otherJobHas4k": True,
        "groupedCardHas4k": True,
        "groupedHidesRequeueDuringCancel": True,
    }
