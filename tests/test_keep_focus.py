"""Keyboard focus survives a redraw: the real helpers and call sites, on a small fake DOM (no browser)."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from css_assets import load_css

JS = Path(__file__).parents[1] / "unshacklarr" / "static" / "js"

HARNESS = r"""
const fs = require("fs"), vm = require("vm"), path = require("path");
const read = (file) => fs.readFileSync(path.join(process.argv[1], file), "utf8");
const fn = (src, name) => src.match(new RegExp(`^(async )?function ${name}\\b.*?^\\}`, "ms"))[0];
const line = (src, name) => src.match(new RegExp(`^(const|let) ${name} = .*$`, "m"))[0];
const core = read("core.js"), cdm = read("cookies-cdm.js"), activity = read("activity.js"), schedule = read("schedule.js"), navigation = read("navigation.js"), quality = read("quality.js");

let root;
const doc = { activeElement: null, listeners: {}, body: null, addEventListener(type, f) { (this.listeners[type] ||= []).push(f); },
  createElement: (tag) => new Node(tag), createElementNS: (_, tag) => new Node(tag) };
const isControl = (n) => ["button", "input", "select", "textarea", "summary"].includes(n.tag) || (n.tag === "a" && n.href) || n.tabIndex !== undefined;
class Node {
  constructor(tag) { this.tag = tag; this.children = []; this.dataset = {}; this.attrs = {}; this.parent = null; this.hidden = false;
    this.focusCalls = 0; this.classList = { add() {}, remove() {}, toggle() {}, contains: () => false }; }
  get isConnected() { let n = this; while (n.parent) n = n.parent; return n === root; }
  append(...kids) { for (const k of kids) if (k instanceof Node) { k.parent = this; this.children.push(k); } }
  replaceChildren(...kids) {
    for (const old of this.children) { if (old.contains(doc.activeElement)) doc.activeElement = root; old.parent = null; }
    this.children = [];
    this.append(...kids);
  }
  contains(x) { for (let n = x; n; n = n.parent) if (n === this) return true; return false; }
  *walk() { for (const c of this.children) { yield c; yield* c.walk(); } }
  querySelectorAll() { return [...this.walk()].filter(isControl); }
  getClientRects() { return this.noBox ? [] : [{}]; }
  getBoundingClientRect() { return { top: 0 }; }
  focus() { this.focusCalls++; if (this.isConnected && !this.disabled) doc.activeElement = this; }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  getAttribute(k) { return this.attrs[k] ?? null; }
  removeAttribute(k) { delete this.attrs[k]; }
  setSelectionRange(a, b, direction) { this.selected = [a, b, direction]; }
  scrollIntoView() {}
}
root = new Node("body"); doc.body = root; doc.activeElement = root;
const page = () => { const n = new Node("div"); root.append(n); return n; };
const make = (tag, props = {}) => Object.assign(new Node(tag), props);
const named = (n) => n ? (n.fk ?? n.dataset.fk ?? n.textContent ?? n.tag) : null;
const find = (box, pick) => [...box.walk()].find(pick);

const ctx = { document: doc, matchMedia: () => ({ matches: false }), console };
vm.createContext(ctx);
const run = (code) => vm.runInContext(code, ctx);
run(fn(core, "el") + "\n" + line(core, "CONTROLS") + "\n" + fn(core, "keepFocus") + "\n" + fn(core, "focusHeading"));
const out = {};
let pending;
const scenario = process.argv[2];

if (scenario === "helper") {
  const box = page();
  const row = (...keys) => keys.map((k) => ctx.el("button", { textContent: k, dataset: { fk: k } }));
  box.append(...row("a", "b", "c"));
  find(box, (n) => n.textContent === "b").focus();
  ctx.keepFocus(box, () => box.replaceChildren(...row("c", "b", "a")));  // reordered: found by its key
  out.byKey = named(doc.activeElement);

  const chips = () => ["x", "y", "z"].map((t) => ctx.el("button", { textContent: t }));
  box.replaceChildren(...chips());
  box.children[1].focus();
  ctx.keepFocus(box, () => box.replaceChildren(...chips()));  // no key: the same place
  out.byPlace = [named(doc.activeElement), doc.activeElement === box.children[1]];

  box.replaceChildren(...chips());
  box.children[2].focus();
  ctx.keepFocus(box, () => box.replaceChildren(...chips().slice(0, 2)));  // the last one went: the one before
  out.clamped = named(doc.activeElement);

  box.replaceChildren(...row("a"));
  box.children[0].focus();
  const kept = box.children[0];
  ctx.keepFocus(box, () => {});  // not redrawn: left alone
  out.untouched = [doc.activeElement === kept, kept.focusCalls];

  const outside = make("button"); root.append(outside); outside.focus();
  let drawn = false;
  ctx.keepFocus(box, () => { drawn = true; box.replaceChildren(...row("a")); });  // focus elsewhere: only drawn
  out.outside = [drawn, doc.activeElement === outside, box.children[0].focusCalls];

  box.replaceChildren(...row("a", "b"));
  const [one, two] = box.children; two.focus();
  ctx.keepFocus(box, () => box.replaceChildren(two, one));  // moved in the list: blurred, the same element
  out.moved = [doc.activeElement === two, two.focusCalls];

  box.replaceChildren(...row("a"));
  box.children[0].focus();
  const hidden = ctx.el("button", { dataset: { fk: "a" } }); hidden.noBox = true;
  const shown = ctx.el("button", { dataset: { fk: "a" } });
  ctx.keepFocus(box, () => box.replaceChildren(hidden, shown));  // the same key twice: the one in sight
  out.visibleCopy = doc.activeElement === shown;

  box.replaceChildren(...row("a"));
  box.children[0].focus();
  ctx.keepFocus(box, () => box.replaceChildren(...row("b")));  // its key is gone: nothing else takes the focus
  out.gone = doc.activeElement === root;

  const field = () => ctx.el("input", { type: "text", value: "answer", dataset: { fk: "prompt:1" } });
  const first = field(); Object.assign(first, { selectionStart: 3, selectionEnd: 3, selectionDirection: "none" });
  box.replaceChildren(first); first.focus();
  const second = field();
  ctx.keepFocus(box, () => box.replaceChildren(second));
  out.caret = [doc.activeElement === second, second.selected];

  const marked = field(); Object.assign(marked, { selectionStart: 2, selectionEnd: 5, selectionDirection: "backward" });  // typing replaces it
  box.replaceChildren(marked); marked.focus();
  const redrawn = field();
  ctx.keepFocus(box, () => box.replaceChildren(redrawn));
  out.range = [doc.activeElement === redrawn, redrawn.selected];

  const heading = ctx.el("h2", { textContent: "Title" }); root.append(heading);
  ctx.focusHeading(heading); ctx.focusHeading(null);
  out.heading = [doc.activeElement === heading, heading.tabIndex];
}

if (scenario === "cdm") {  // a device's test result reorders the list: the focus stays on the device it was on
  const nodes = {};
  const at = (sel) => nodes[sel] ||= page();
  const state = page(); state.querySelector = () => ({});
  Object.assign(ctx, { Date, Intl, Math, Set, Object, Map, LOCALE: "en-GB", S: { config: { series: {}, settings: {} } }, tr: String, ago: () => "now", svcName: String,
    hideTip() {}, onTop() {}, COUNT: new Proxy({}, { get: () => (n) => `${n}` }), api: async () => ({}), toast() {}, confirmClick: () => true,
    $: (sel) => sel === "#cdm-state" ? state : sel === "#cdm-devices" ? null : at(sel) });
  run([/^let cdmData = .*$/m, /^const cdmOpen = .*$/m, /^const cdmRunning = .*$/m, /^let cdmPop = .*$/m, /^const closeCdmPop = .*$/m].map((re) => cdm.match(re)[0]).join("\n") + "\n" + cdm.match(/^const cdmCard = [\s\S]*?\.\.\.body\);$/m)[0] + "\n"
    + cdm.match(/^const cdmUsageName = .*$/m)[0] + "\n" + ["cdmTitle", "cdmStatus", "cdmShort", "renderCdm"].map((n) => fn(cdm, n)).join("\n"));
  const device = (name) => ({ name, kind: "Widevine", folder: false, used_by: ["Netflix"], info: null, test: null, level: "L3" });
  run("cdmData = " + JSON.stringify({ folder: "/cdm", map: {}, services: [], remote: [], devices: [device("alpha"), device("bravo")] }));
  ctx.renderCdm();
  const list = at("#cdm-list");
  const rows = () => [...list.walk()].filter((n) => n.dataset.fk?.startsWith("row:")).map((n) => n.dataset.fk.split(":")[2]);
  const label = (n) => n?.ariaLabel ?? n?.dataset.fk;
  const menu = (who) => find(list, (n) => n.ariaLabel === `Actions for ${who}`);
  out.before = rows();
  menu("alpha").focus();
  run("cdmData.devices[1].test = { ok: false, error: 'refused', at: 1 }");  // bravo fails its test, so it sorts ahead of alpha
  ctx.renderCdm();
  out.menu = [rows(), label(doc.activeElement), doc.activeElement === menu("alpha")];
  find(list, (n) => n.dataset?.fk === "row:Widevine:alpha").focus();  // the row's summary button is a control too
  run("cdmData.devices[1].test = null");  // and back again
  ctx.renderCdm();
  out.row = [rows(), label(doc.activeElement)];
  const defaultActionIsPrimary = (name) => {
    run(`cdmData.map.default = ${JSON.stringify(name)}`);
    ctx.renderCdm();
    return find(list, (n) => n.dataset?.key === "svc:default").className.split(" ").includes("primary");
  };
  out.defaultAction = ["", "alpha", "none", "missing"].map(defaultActionIsPrimary);
  run("cdmData.devices[0].test = { ok: false }");
  out.failedDefaultAction = defaultActionIsPrimary("alpha");
  run("cdmData.devices[0].test = null; cdmData.devices[0].info = { unreadable: true }");
  out.unreadableDefaultAction = defaultActionIsPrimary("alpha");
}

if (scenario === "chips") {  // a slide-out's chips are rebuilt at each pick
  run(fn(quality, "defaultChips"));
  const box = page();
  let own;
  const draw = () => ctx.defaultChips(box, [["1080", "1080p"], ["720", "720p"], ["480", "480p"]], own, "1080", (v) => { own = v; draw(); });
  draw();
  box.children[1].focus();
  box.children[1].onclick();
  out.after = [doc.activeElement === box.children[1], box.children.map((c) => c.ariaPressed)];
}

if (scenario === "lang") {  // Escape closes the language menu and the focus goes back to its button
  Object.assign(ctx, { LANGS: { en: "English", fr: "Francais" }, LANG: "en", setLang() {}, tr: (t) => t, trWith: (t, ...fill) => t.replace(/\{(\d+)\}/g, (_, i) => fill[i]) });
  run(fn(core, "langCorner"));
  const corner = ctx.langCorner(); root.append(corner);
  const [button, menu] = corner.children;
  button.onclick();
  menu.children[1].focus();
  const escape = (key) => doc.listeners.keydown.forEach((f) => f({ key }));
  escape("a");
  out.otherKey = [menu.hidden, doc.activeElement === menu.children[1]];
  escape("Escape");
  out.escaped = [menu.hidden, doc.activeElement === button, button.attrs["aria-expanded"]];
  doc.activeElement = root;
  escape("Escape");  // nothing open: nothing taken
  out.idle = doc.activeElement === root;
}

if (scenario === "settings") {  // a phone: a section opens on its heading, Back returns to its item in the list
  const html = read("../index.html"), settings = html.split('id="tab-settings"')[1].split('id="tab-log"')[0];
  const panels = [], anchors = {}, buttons = {};
  let panel;
  for (const [_, group, anchor] of settings.matchAll(/class="set-sec sx" data-sec="([^"]+)"|class="sx sx-subsection" id="([^"]+)"/g)) {
    if (group) {
      panel = make("div", { dataset: { sec: group } });
      panel.append(make("h2"));
      panels.push(panel); root.append(panel);
      buttons[group] = make("button", { dataset: { sec: group } }); root.append(buttons[group]);
    } else {
      const h = make("h3", { closest: () => null }), node = make("div", { id: anchor, closest: () => null, querySelectorAll: () => [h], scrollIntoView() { out.scrolledTo = anchor; } });
      node.append(h); panel.append(node); anchors[anchor] = node;
    }
  }
  const loads = [], location = { hash: "" }, dlg = { close() {} };
  const history = { state: null, pushState(state, _, hash = location.hash) { this.replaceState(state, _, hash); },
    replaceState(state, _, hash = location.hash) { this.state = state; location.hash = hash; } };
  Object.assign(ctx, { current: null, location, showTab(tab, _fromRoute, _quiet, after) { run(`currentTab = ${JSON.stringify(tab)}`); after?.(); },
    phone: true, window: { scrollY: 0 }, ResizeObserver: class { observe() {} disconnect() {} },
    leaveSettingsNews() {}, updateTitle() {}, scrollTo() {}, S: { series: [], config: {} },
    history,
    $: (sel) => sel === "#news-dlg" || sel === "#inbox-dialog" ? dlg : sel === ".set-layout" ? root : doc.querySelector(sel),
    phoneLayout: () => ctx.phone });
  doc.documentElement = root;
  doc.querySelector = (sel) => {
    const sec = sel.match(/data-sec="([^"]+)"/)?.[1];
    return sel.endsWith(" h2") ? panels.find((n) => n.dataset.sec === sec).children[0] : buttons[sec] || anchors[sel.slice(1)];
  };
  doc.querySelectorAll = (sel) => sel === ".set-sec" ? panels : Object.values(buttons);
  doc.getElementById = (id) => anchors[id];
  const loaders = "renderSonarrState loadUnshackleStatus renderAutomation renderImportMode renderLearnWindow renderQuality renderUpgradeSeries renderUpgradeGroups loadServices loadCdm renderPush loadSent renderInterface renderRegion loadHistory loadAccount";
  for (const name of loaders.split(" ")) ctx[name] = () => { loads.push(name); if (name === "renderPush") return Promise.resolve(); };
  run(navigation.split('document.querySelectorAll(".set-nav [data-sec]").forEach((x) => x.onclick')[0]);
  run(navigation.slice(navigation.indexOf('let currentTab ='), navigation.indexOf("/* The tab's title")));
  run('let routed = false;\n' + fn(navigation, "applyRoute"));
  const routes = ["sonarr", "unshackle", "downloads", "automation", "quality", "upgrades", "services", "cdm",
    "interface", "region", "history", "account", "cookies", ...Object.keys(buttons)];
  out.routes = {};
  for (const route of routes) {
    location.hash = `#/settings/${route}`;
    delete out.scrolledTo;
    run('routed = false; currentTab = "schedule";');
    delete ctx.S.config.settings;
    loads.length = 0;
    ctx.applyRoute();  // before /api/state
    const before = loads.slice();
    ctx.S.config.settings = {};
    ctx.applyRoute();
    const afterState = loads.slice();
    const initialAnchor = out.scrolledTo;
    delete out.scrolledTo;
    root.focus();
    ctx.applyRoute();
    out.routes[route] = [panels.filter((n) => !n.hidden).map((n) => n.dataset.sec), initialAnchor, before,
      afterState, loads.slice(), !out.scrolledTo && doc.activeElement === root];
    ctx.showSettingsList(true);
  }
  delete out.scrolledTo;
  const nav = buttons.connections, heading = anchors["sonarr-sec"].children[0];
  doc.activeElement = root;
  run("settingsList = false; settingsSec = 'connections'");
  nav.setAttribute("aria-current", "true");
  ctx.showSettingsList(true, false);
  out.list = [doc.activeElement === root, nav.getAttribute("aria-current")];
  ctx.showSettingsSec("sonarr");
  out.opened = [doc.activeElement === heading, heading.tabIndex, run("settingsList")];
  doc.activeElement = root;
  ctx.showSettingsList(true);
  out.back = [doc.activeElement === nav, run("settingsList")];
  doc.activeElement = root; ctx.phone = false; run("settingsList = false"); ctx.showSettingsList(true);
  out.wide = doc.activeElement === root;  // a wide screen keeps both: nothing moves

  const option = make("div", { scrollIntoView() { out.optionScrolled = true; }, closest: () => null, querySelectorAll: () => [] }); root.append(option);
  anchors["ax-window-card"] = option;
  run(fn(read("news.js"), "showOption"));
  ctx.showOption({ sec: "automation", target: "#ax-window-card" });
  out.news = [location.hash, panels.find((n) => !n.hidden).dataset.sec, doc.activeElement === option];
  Object.assign(ctx, { getSelection: () => "", INBOX_ICONS: {}, LOCALE: "en", inboxSeenAt: null,
    renderServices: () => ctx.revealService(), svcName: (s) => s,
    trWith: (template, label) => template.replace("{0}", label) });
  const row = make("div", { id: "sv-EXAMPLE", closest: () => null, scrollIntoView() { out.serviceScrolled = true; } });
  root.append(row); anchors[row.id] = row;
  run(["openServiceRow", "serviceRow", "revealService"].map((name) => fn(read("services.js"), name)).join("\n"));
  run(["inboxRow", "closeInbox"].map((name) => fn(read("inbox.js"), name)).join("\n"));
  ctx.inboxRow({ items: [{ service: "EXAMPLE", at: "2025-01-01" }], eps: [], level: "error" }, 0, 4).onclick();
  out.inbox = [location.hash, panels.find((n) => !n.hidden).dataset.sec, doc.activeElement === row];
  delete out.scrolledTo;
}

if (scenario === "service-redraw") {
  const src = read("services.js"), box = page();
  const state = make("div", { querySelector: () => make("span") });
  const nodes = { "#sv-list": box, "#sv-state": state, "#sv-folder": make("div"), "#sv-note": make("div") };
  const services = ["HULU", "NETFLIX"].map((key) => ({ key, service: key, cookieFiles: [] }));
  let position = 0;
  Object.assign(ctx, { $: (sel) => nodes[sel], S: { config: { settings: {} } }, serviceModels: () => services,
    svcName: (name) => name, signInCounts: () => ({}), signInSummary: () => "", paintServicesBadge() {},
    revealService() {}, innerHeight: 844,
    scrollBy: ({ top }) => { position += top; } });
  const el = ctx.el;
  ctx.el = (...args) => {
    const n = el(...args);
    if (n.tag === "tr" && n.id) {
      n.matches = (sel) => sel === ".sv-row";
      n.getBoundingClientRect = () => ({ top: 250 + n.parent.children.indexOf(n) * 800 - position,
        bottom: 450 + n.parent.children.indexOf(n) * 800 - position });
    }
    return n;
  };
  run(['let servicesCookies = null, servicesDrawn = "", servicesAsked = "";', line(src, "SERVICE_COLUMNS"), fn(src, "renderServices")].join("\n"));
  const target = () => find(box, (n) => n.id === "sv-HULU");
  ctx.renderServices();
  const old = target();
  old.focus();
  services.reverse();
  ctx.renderServices();
  out.restored = doc.activeElement === target() && doc.activeElement !== old;
  out.top = target().getBoundingClientRect().top;
}

if (scenario === "activity" || scenario === "chip-back") {
  const con = page(), title = make("h3"), rows = page();
  const strip = page(), downloads = make("button", { textContent: "Downloads" });
  root.append(downloads);
  root.append(title);
  let picked = null;
  const drawRows = () => rows.replaceChildren(...["job:j1", "r1"].map((k) => ctx.el("button", { className: "crow", dataset: { fk: `row:${k}` } })));
  const lookup = (sel) => {
    const m = /^(#con-running )?\[data-fk="(.*)"\]$/.exec(sel);
    return m ? find(m[1] || m[2].startsWith("chip:") ? strip : rows, (n) => n.dataset.fk === m[2])
      : ({ "#con": con, "#con-running": strip, "#con-downloads": downloads })[sel] ?? title;
  };
  Object.assign(ctx, { $: lookup, innerWidth: 500, scrollTo() {}, renderConsole: drawRows, picked_run: null,
    history: { state: null }, recordActivityDetail() {} });
  doc.getElementById = (id) => id === "con-downloads" ? downloads : null;
  drawRows();
  run(fn(activity, "pickRun") + "\n" + fn(activity, "closeActivityDetail") + "\n" + "let picked_run = null, activityDetail = null;");
  con.classList.add = () => {};
  const back = {};
  ctx.$ = (sel) => sel === "#cd-back" ? back : lookup(sel);
  run(activity.match(/^\$\("#cd-back"\)\.onclick = .*;$/m)[0]);
  rows.children[0].focus();
  ctx.pickRun("job:j1");
  out.phoneOpen = [doc.activeElement === title, title.tabIndex];
  ctx.innerWidth = 1280; doc.activeElement = root; title.tabIndex = undefined;
  ctx.pickRun("r1");
  out.wideOpen = doc.activeElement === root;
  run("picked_run = 'job:j1'");
  back.onclick();
  out.back = [named(doc.activeElement), doc.activeElement === rows.children[0]];
  if (scenario === "chip-back") {
    ctx.innerWidth = 390;
    ctx.getComputedStyle = () => ({ scrollPaddingInlineEnd: "14px" });
    Object.assign(strip, { scrollLeft: 0, clientWidth: 300, getBoundingClientRect: () => ({ left: 20 }) });
    const chip = make("button", { dataset: { fk: "chip:r1" },
      getBoundingClientRect: () => ({ left: 20 - strip.scrollLeft, right: 120 - strip.scrollLeft, width: 100 }) });
    strip.append(chip);
    chip.focus = (options) => { chip.preventScroll = options?.preventScroll; doc.activeElement = chip; };
    ctx.pickRun("r1", "chip:r1");
    strip.scrollLeft = 200;
    back.onclick();
    out.revealed = [named(doc.activeElement), strip.scrollLeft, chip.preventScroll];
    const laterChip = make("button", { dataset: { fk: "chip:later" },
      getBoundingClientRect: () => ({ left: 520 - strip.scrollLeft, right: 620 - strip.scrollLeft, width: 100 }) });
    strip.append(laterChip);
    ctx.pickRun("later", "chip:later");
    back.onclick();
    out.revealedFromRight = [named(doc.activeElement), strip.scrollLeft];
    ctx.pickRun("r1", "chip:r1");
    strip.replaceChildren();
    back.onclick();
    out.missing = named(doc.activeElement);
  }
}

if (scenario === "tick") {  // the live feed redraws a job's actions: the one in use is found again by its key
  const con = page();
  run(fn(activity, "renderConsole"));
  Object.assign(ctx, { $: () => con, drawConsole: () => con.replaceChildren(...["open", "pause", "stop"].map((k) => ctx.el("button", { textContent: k, dataset: { fk: k } }))) });
  ctx.drawConsole();
  con.children[1].focus();
  ctx.renderConsole(true);
  out.pause = [named(doc.activeElement), doc.activeElement === con.children[1]];
  ctx.renderConsole(true);
  out.again = named(doc.activeElement);
}

if (scenario === "finish") {
  const tab = page(), chips = make("div"), history = make("div"), downloads = make("button", { textContent: "Downloads" });
  tab.append(downloads, chips, history);
  const live = { id: "one", batch: "batch", series: "Show", sxxeyy: "S01E01", outcome: "running", step: "downloading" };
  const second = { ...live, id: "two", sxxeyy: "S01E02" };
  Object.assign(ctx, {
    $: (sel) => ({ "#tab-log": tab, "#con-running": chips, "#con-downloads": downloads })[sel] ??
      find(history, (n) => sel === `#runs-history [data-fk="${n.dataset.fk}"]`),
    drawConsole: () => {
      ctx.drawRunningChips(ctx.job ? [{ job: "batch", cards: [live, second] }] : []);
      history.replaceChildren(...(ctx.job ? [] : [make("button", { dataset: { fk: "row:job:batch" }, noBox: ctx.hidden })]));
    },
  });
  run(["itemKey", "isLive", "isQueued"].map((n) => line(activity, n)).join("\n") + "\n" +
    "const syncRunningChipEdge = undefined;\n" + ["drawRunningChips", "renderConsole"].map((n) => fn(activity, n)).join("\n"));
  for (const hidden of [false, true]) {
    ctx.job = true; ctx.renderConsole(); chips.children[0].focus();
    ctx.job = false; ctx.hidden = hidden; ctx.renderConsole();
    out[hidden ? "hidden" : "visible"] = named(doc.activeElement);
  }
}

if (scenario === "week") {
  const board = page();
  board.style = { setProperty() {} };
  Object.assign(ctx, { Date, $: () => board, S: { series: [] }, LOCALE: "en-GB", EYE_SHUT: "",
    countText: (list) => `${list.length} episodes`, renderRange() {}, inScope: () => true, syncDetails() {},
    whenText: () => "", posterSrc: () => "", posterFail: () => null, statusPill: () => "", networkBadge: () => "" });
  run(["cal", "startOfDay", "addDays", "isoDay", "weekStartOf", "triesAt", "whenOf", "byWhen", "FINALE"]
    .map((n) => line(schedule, n)).join("\n") + "\n"
    + ["hideButton", "schedCard", "focusFirstEpisode", "keepCardFocus", "renderWeek"].map((n) => fn(schedule, n)).join("\n"));
  const day = "2026-11-02";
  const first = { tvdbId: 1, series: "First", sxxeyy: "S01E01", airDateUtc: `${day}T10:00:00Z` };
  const second = { tvdbId: 2, series: "Second", sxxeyy: "S01E01", airDateUtc: `${day}T12:00:00Z` };
  ctx.episodes = [first, second];
  run(`cal.date = new Date(2026, 10, 2); cal.byDay.set("${day}", episodes);`);
  const openButton = (key) => find(board, (n) => n.className === "sc-open" && n.dataset.fk === key);
  const key = "open|false|2|S01E01";
  ctx.renderWeek();
  const original = openButton(key);
  original.focus();
  let fellBack = 0;
  ctx.focusFirstEpisode = () => { fellBack++; };
  // it moves, and an earlier episode now leads the day: focus follows the same card, not the first one
  second.airDateUtc = `${day}T08:00:00Z`;
  ctx.episodes.unshift({ tvdbId: 3, series: "Earlier", sxxeyy: "S01E01", airDateUtc: `${day}T06:00:00Z` });
  ctx.renderWeek();
  out.focus = named(doc.activeElement);
  out.onReplacement = !original.isConnected && doc.activeElement === openButton(key) && doc.activeElement !== openButton("open|false|3|S01E01");
  out.fellBackOnMove = fellBack;
  // its episode leaves the week while focused: the keyboard goes on to the first episode (focusFirstEpisode), not the body
  ctx.episodes.splice(ctx.episodes.indexOf(second), 1);
  ctx.renderWeek();
  out.fellBackWhenGone = fellBack;
  ctx.renderWeek();  // nothing focused in the board now: a plain redraw moves nothing
  out.fellBackAgain = fellBack;
}

if (scenario === "month") {
  const grid = page(), dayBox = make("div");
  Object.assign(ctx, { Date, Map, Math, Intl, cal: null, $: (sel) => sel === "#cal-grid" ? grid : dayBox, renderRange() {}, inScope: () => true, LOCALE: "en-GB",
    COUNT: { episode: (n) => `${n} episodes` }, tr: (text) => text, time: () => "", day: () => "", schedCard: () => make("article"), syncDetails() {}, SCROLL: "auto" });
  run(["startOfDay", "addDays", "isoDay", "weekStartOf", "monthStartOf", "dayOfKey", "whenOf", "byWhen"].map((n) => line(schedule, n)).join("\n") + "\n"
    + line(schedule, "cal").replace("const ", "var ") + "\n" + fn(schedule, "pickDay") + "\n" + ["focusFirstEpisode", "keepCardFocus", "renderMonth"].map((n) => fn(schedule, n)).join("\n"));
  run("cal.month = new Date(2026, 10, 1); cal.byDay = new Map(); cal.pick = null");
  ctx.renderMonth();
  const cells = () => grid.children.filter((c) => c.tag === "button");
  out.before = cells().filter((c) => c.ariaPressed === "true").length;
  cells()[10].focus();
  cells()[10].onclick();
  const now = cells();
  out.after = [doc.activeElement === now[10], now.filter((c) => c.ariaPressed === "true").length, now[10].ariaPressed];
}

if (scenario === "network-logo") {
  Object.assign(ctx, { S: { series: [{ tvdbId: 1, tmdbId: 2 }] },
    networksById: { 2: { name: "Original network", providers: [{ name: "Streaming service", logo: "https://image.tmdb.org/logo.png" }] } } });
  Node.prototype.remove = function () { this.parent.children = this.parent.children.filter((n) => n !== this); this.parent = null; };
  const helper = /^function schedLogo\b/m.test(schedule) ? fn(schedule, "schedLogo") : "";
  run(`${helper}\n${fn(schedule, "networkBadge")}`);
  const badge = ctx.networkBadge({ tvdbId: 1 });
  out.pending = find(badge, (n) => n.textContent === "Streaming service")?.textContent;
  find(badge, (n) => n.tag === "img")?.onerror?.();
  out.failed = find(badge, (n) => n.textContent === "Streaming service")?.textContent;
  out.hasBrokenImage = Boolean(find(badge, (n) => n.tag === "img"));
  ctx.networksById[2].providers = [];
  ctx.networksById[2].logo = "https://image.tmdb.org/network.png";
  const network = ctx.networkBadge({ tvdbId: 1, managed: true });
  find(network, (n) => n.tag === "img")?.onload?.();
  out.loaded = [...network.walk()].map((n) => n.alt ?? n.textContent).filter(Boolean);
}

if (scenario === "open-series") {  // "Open the series" in the popover: the card's own button is the opener
  const trigger = make("button", { closest: () => ({ getBoundingClientRect: () => ({ left: 100, right: 268, top: 300 }) }) });
  const pop = make("div", { offsetWidth: 380, scrollHeight: 300, style: {}, hidden: true }), dlg = make("dialog", { open: false, close() { this.open = false; } });
  root.append(trigger, pop, dlg);
  const opened = [];
  Object.assign(ctx, { Date, Math, innerWidth: 1280, innerHeight: 800, phoneLayout: () => false, S: { series: [{ tvdbId: 1 }] }, shellQuote: String,
    $: (sel) => sel === "#sched-pop" ? pop : dlg, openDrawer: () => opened.push(doc.activeElement === trigger ? "card" : doc.activeElement === root ? "body" : "other") });
  run(line(schedule, "det") + "\n" + ["detailsPlan", "detailsNode", "popoverPlace", "placeDetails", "openDetails", "closeDetails"].map((n) => fn(schedule, n)).join("\n"));
  ctx.openDetails(trigger, { tvdbId: 1, series: "Show", sxxeyy: "S01E01", managed: false }, "k");
  const button = find(pop, (n) => n.textContent === "Open the series");
  button.focus();
  button.onclick();
  out.openedFrom = opened;
}

if (scenario === "copy-command") {
  Node.prototype.addEventListener = function () {};
  const toasts = [], writes = [];
  Object.assign(ctx, { S: { series: [] }, placeDetails() {}, toast: (...args) => toasts.push(args),
    navigator: { clipboard: { async writeText(text) { writes.push(text); throw new Error("Clipboard denied"); } } } });
  run(line(schedule, "shellQuote") + "\n" + ["detailsPlan", "detailsNode"].map((n) => fn(schedule, n)).join("\n"));
  const details = ctx.detailsNode({ tvdbId: 1, series: "Show", sxxeyy: "S01E01", managed: true,
    command: ["unshackle", "Show Name"] });
  const command = find(details, (n) => n.tag === "details" && n.className === "cmd");
  const copy = find(details, (n) => n.tag === "button" && n.textContent === "Copy command");
  out.closedInitially = !command.open;
  out.summary = find(command, (n) => n.tag === "summary")?.textContent;
  pending = copy.onclick().then(() => {
    out.openAfterRejection = command.open === true;
    out.command = find(command, (n) => n.tag === "code")?.textContent;
    out.writes = writes;
    out.toasts = toasts;
  });
}

if (scenario === "quality") {
  const qlState = page(), qlDef = page(), qlList = page();
  const stB = make("b"), stSmall = make("small");
  qlState.append(stB, stSmall);
  qlState.querySelector = (s) => s === "b" ? stB : stSmall;
  const lad = {
    name: "Best",
    steps: [
      { codec: "HEVC", range: "HDR", min: 2160, max: 2160 },
      { codec: "AVC", range: "SDR", min: 1080, max: 1080 },
      { codec: "AVC", range: "SDR", min: 720, max: 720 },
    ],
  };
  let fieldIds = 0;
  Object.assign(ctx, {
    S: { config: { settings: { quality_ladder: "" }, service_defaults: {}, series: {}, quality_ladders: [lad] } },
    CODECS: [["", "Any"], ["AVC", "H.264"], ["HEVC", "H.265"]],
    RANGES: [["", "Any"], ["SDR", "SDR"], ["HDR", "HDR"]],
    fieldIds,
    ladders: () => ctx.S.config.quality_ladders,
    ladderUse: () => [],
    dirty: () => {},
    renderServiceDefaults: () => {},
    renderNews: () => {},
    markInvalid: () => {},
    confirmClick: () => true,
    renameRefs: () => {},
    $: (sel) => sel === "#ql-state" ? qlState : sel === "#ql-default" ? qlDef : sel === "#ql-list" ? qlList : null,
  });
  run(["qlFocus", "renderQuality", "ladderCard", "stepRow"].map((n) => fn(quality, n)).join("\n"));
  if (quality.includes("const qlIds =")) {
    run(line(quality, "qlIds") + "\n" + line(quality, "qlSeq") + "\n" + line(quality, "qlId"));
  }
  ctx.renderQuality();

  // 1. Default ladder chip keeps focus on click
  const bestChip = find(qlDef, (n) => n.tag === "button" && n.textContent === "Best");
  bestChip.focus();
  bestChip.onclick();
  out.defChip = [doc.activeElement?.textContent === "Best", doc.activeElement !== root];

  // 2. Changing step 2's codec select keeps focus on that select
  const steps = () => [...qlList.walk()].filter((n) => n.className === "ql-step");
  const s2Codec = find(steps()[1], (n) => n.tag === "select" && n.ariaLabel === "Codec");
  s2Codec.focus();
  s2Codec.onchange({ target: { value: "HEVC" } });
  out.codec = [doc.activeElement?.tag === "select", doc.activeElement?.ariaLabel === "Codec", doc.activeElement !== root];

  // 3. Moving step 3 (index 2) up to index 1 follows the moved step's Move up button
  const s3Up = find(steps()[2], (n) => n.tag === "button" && n.ariaLabel === "Move up");
  s3Up.focus();
  s3Up.onclick();
  out.moveMid = [doc.activeElement?.ariaLabel === "Move up", steps()[1].contains(doc.activeElement)];

  // 4. Moving that step (now index 1) up to index 0 disables Move up -> focus lands on Move down inside index 0
  const sTopUp = doc.activeElement;
  sTopUp.onclick();
  out.moveTop = [doc.activeElement !== root, steps()[0].contains(doc.activeElement), doc.activeElement?.disabled === false];

  // 5. Removing step 0 keeps focus inside the ladder instead of dropping to body
  const s0Del = find(steps()[0], (n) => n.tag === "button" && n.ariaLabel === "Remove this step");
  s0Del.focus();
  s0Del.onclick();
  out.remove = [doc.activeElement !== root, qlList.contains(doc.activeElement), doc.activeElement?.disabled !== true];

  // 6. Moving the last ladder up to the top disables its Move up: the focus stays inside the ladders
  ctx.S.config.quality_ladders.push({ name: "Fast", steps: [{ codec: "AVC", range: "SDR", min: 720, max: 720 }] });
  ctx.renderQuality();
  const cards = () => [...qlList.walk()].filter((n) => n.tag === "section");
  const fastUp = find(cards()[1], (n) => n.tag === "button" && n.ariaLabel === "Move this ladder up");
  fastUp.focus();
  fastUp.onclick();
  out.ladderMove = [doc.activeElement !== root, cards()[0].contains(doc.activeElement), doc.activeElement?.disabled === false];

  // 7. Deleting the last ladder keeps the focus inside the ladders
  const lastDel = find(cards()[1], (n) => n.tag === "button" && n.textContent === "Delete");
  lastDel.focus();
  lastDel.onclick({ target: lastDel });
  out.ladderDelete = [doc.activeElement !== root, qlList.contains(doc.activeElement)];

  // 8. A renamed ladder's chip picks it by its new name and keeps the focus
  const nameInput = find(cards()[0], (n) => n.tag === "input" && n.ariaLabel === "Ladder name");
  nameInput.oninput({ target: { value: "Top" } });
  const topChip = find(qlDef, (n) => n.tag === "button" && n.textContent === "Top");
  topChip.focus();
  topChip.onclick();
  out.rename = [ctx.S.config.settings.quality_ladder, doc.activeElement?.textContent === "Top"];
}

if (scenario === "notify") {
  const seg = page();
  Object.assign(ctx, { $: (sel) => sel === "#d-notify-seg" ? seg : null, dirty: () => {} });
  run(fn(quality, "notifyChips"));
  const conf = {};
  ctx.notifyChips(conf);
  const failBtn = find(seg, (n) => n.tag === "button" && n.textContent === "Failures only");
  failBtn.focus();
  failBtn.onclick();
  out.notify = [doc.activeElement?.textContent === "Failures only", doc.activeElement?.ariaPressed === "true"];
}

if (scenario === "languages" || scenario === "upgrades") {  // a scan's refresh redraws the whole list
  const main = page(), nodes = {};
  let answer;
  Object.assign(ctx, { $: (sel) => sel === "#cd-main" ? main : nodes[sel] ||= page(), api: async () => answer,
    S: { series: [], config: { settings: {} } }, markPicked() {}, renderDock() {}, setTimeout() {}, clearTimeout() {},
    ago: () => "now", posterSrc: () => "", thumb: () => make("img"), mainSonarr: () => "Main", savedSonarr: (n) => n, unsetNote: () => null });
  run(["runCards", "isLive", "isQueued", "langTimer", "upgradeTimer", "upgradeLast"].map((n) => line(activity, n)).join("\n") + "\n"
    + ["sonarrPicker", "showLanguages", "showUpgrades"].map((n) => fn(activity, n)).join("\n"));
  const label = (n) => n === root ? "body" : n.ariaLabel ?? n.title ?? n.textContent;
  const control = (name) => () => find(main, (n) => isControl(n) && label(n) === name);
  pending = (async () => {
    if (scenario === "languages") {
      const ep = (episodeId, series, lacks = "preferred") => ({ episodeId, tvdbId: episodeId, series, sxxeyy: "S01E01", lacks, audio: ["English"], forced: [], file: "" });
      const list = (...items) => ({ scan: { running: true, done: 1, total: 9 }, items });
      const [a, b, c, d] = [ep(1, "Alpha"), ep(2, "Bravo"), ep(3, "Charlie"), ep(4, "Delta", "accepted")];
      answer = list(a, b, d); await ctx.showLanguages();
      control("Bravo S01E01")().focus();
      answer = list(ep(5, "Aardvark"), a, b, d); await ctx.showLanguages();
      out.added = label(doc.activeElement);
      answer = list(b, d); await ctx.showLanguages();
      out.removed = label(doc.activeElement);
      const box = control("Bravo S01E01")(); box.focus(); box.checked = true; box.onchange({ target: box });  // ticked by the keyboard
      out.ticked = [label(doc.activeElement), doc.activeElement.checked];
      const lastSelect = () => [...main.walk()].filter((n) => /^Select (all|none)$/.test(n.textContent)).at(-1);  // the second section's
      lastSelect().focus();
      answer = list(a, b, c, d); await ctx.showLanguages();
      out.sectionButton = doc.activeElement === lastSelect();
      control("Stop the check")().focus();
      answer = { scan: {}, checked: 1, items: [a, b, c, d] }; await ctx.showLanguages();
      out.check = label(doc.activeElement);
      control("Charlie S01E01")().focus();
      answer = list(a, b, d); await ctx.showLanguages();
      out.gone = label(doc.activeElement);
      const outside = make("button"); root.append(outside); outside.focus();
      await ctx.showLanguages();
      out.outside = doc.activeElement === outside;
    } else {
      const ep = (episodeId, tvdbId, series, sxxeyy) => ({ episodeId, tvdbId, series, sxxeyy, file: "720p", fileStep: 2, better: "1080p", betterStep: 1, ladder: 2 });
      const alpha = [ep(1, 1, "Alpha", "S01E01"), ep(2, 1, "Alpha", "S01E02")], bravo = [ep(3, 2, "Bravo", "S01E01"), ep(4, 2, "Bravo", "S01E02")];
      const first = { scan: {}, items: [...alpha, ...bravo] };
      const second = { scan: {}, items: [ep(5, 3, "Charlie", "S01E01"), bravo[1], bravo[0], ...alpha] };  // a new series first, Bravo's episodes swapped
      run('upgradeOpen.add("1|Alpha"); upgradeOpen.add("2|Bravo")');
      const after = async (pick, next = second) => {
        answer = first; await ctx.showUpgrades();
        pick().focus();
        answer = next; await ctx.showUpgrades();
        return doc.activeElement;
      };
      const summary = () => find(main, (n) => n.tag === "summary" && find(n, (m) => m.textContent === "Bravo"));
      out.episode = label(await after(control("Replace Bravo S01E02")));
      out.selectEvery = label(await after(control("Select every Bravo episode")));
      out.check = label(await after(control("Ask the service again about Bravo")));
      out.summary = (await after(summary)) === summary();
      out.open = [...main.walk()].filter((n) => n.tag === "details").map((n) => n.open);
      out.gone = label(await after(control("Replace Bravo S01E02"), { scan: {}, items: [...alpha, bravo[0]] }));
      const every = control("Select every Bravo episode")(); every.focus(); every.checked = true; every.onchange({ target: every });
      out.ticked = [label(doc.activeElement), doc.activeElement.checked];

      // Switching Sonarr instances must not carry focus onto another instance's episode with the same ID,
      // and reordering picker options keeps focus on the same Sonarr button.
      ctx.S.config.settings.sonarrs = [{ name: "4K" }, { name: "Anime" }];
      answer = { scan: {}, items: [ep(15, 1, "Alpha", "S01E02")] };
      await ctx.showUpgrades();
      control("Replace Alpha S01E02")().focus();
      run('upgradeSonarr = "4K"');
      answer = { scan: {}, items: [ep(15, 9, "Other", "S01E09")] };
      await ctx.showUpgrades();
      out.switchedInstance = label(doc.activeElement);
      control("4K")().focus();
      ctx.S.config.settings.sonarrs = [{ name: "Anime" }, { name: "4K" }];
      await ctx.showUpgrades();
      out.reorderedPicker = label(doc.activeElement);
    }
  })();
}
Promise.resolve(pending).then(() => console.log(JSON.stringify(out)));
"""


def run_scenario(scenario: str) -> dict:
    if not shutil.which("node"):
        pytest.skip("node is not installed")
    done = subprocess.run(
        ["node", "-e", HARNESS, "--", str(JS), scenario], capture_output=True, text=True
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def test_a_redraw_gives_the_focus_back_to_the_same_control():
    assert run_scenario("helper") == {
        "byKey": "b",
        "byPlace": ["y", True],
        "clamped": "y",
        "untouched": [True, 1],
        "moved": [True, 2],
        "outside": [True, True, 0],
        "visibleCopy": True,
        "gone": True,
        "caret": [True, [3, 3, "none"]],
        "range": [True, [2, 5, "backward"]],
        "heading": [True, -1],
    }


def test_a_device_keeps_the_focus_when_a_test_result_reorders_the_devices():
    assert run_scenario("cdm") == {
        "before": ["alpha", "bravo"],
        "menu": [["bravo", "alpha"], "Actions for alpha", True],
        "row": [["alpha", "bravo"], "row:Widevine:alpha"],
        "defaultAction": [True, False, False, True],
        "failedDefaultAction": True,
        "unreadableDefaultAction": True,
    }


def test_a_chip_keeps_the_focus_when_the_chips_are_rebuilt():
    assert run_scenario("chips") == {"after": [True, ["false", "true", "false"]]}


def test_escape_closes_the_language_menu_and_returns_to_its_button():
    assert run_scenario("lang") == {
        "otherKey": [False, True],
        "escaped": [True, True, "false"],
        "idle": True,
    }


def test_a_phone_section_opens_on_its_heading_and_back_returns_to_its_item():
    result = run_scenario("settings")
    assert result["list"] == [True, None]
    assert result["opened"] == [True, -1, False]
    assert result["back"] == [True, True]
    assert result["wide"]
    assert (
        result["news"] == ["#/settings/automation", "downloading", True]
        and result["optionScrolled"]
    )
    assert (
        result["inbox"] == ["#/settings/services", "services-devices", True]
        and result["serviceScrolled"]
    )


def test_a_service_table_redraw_keeps_the_focused_row_in_view_when_it_reorders():
    assert run_scenario("service-redraw") == {"restored": True, "top": 250}


def test_every_settings_route_reveals_its_panel_and_loads_once_after_state():
    routes = run_scenario("settings")["routes"]
    groups = {
        "connections": (
            ["sonarr", "unshackle"],
            ["renderSonarrState", "loadUnshackleStatus"],
        ),
        "downloading": (
            ["downloads", "automation"],
            ["renderAutomation", "renderImportMode", "renderLearnWindow"],
        ),
        "quality-upgrades": (
            ["quality", "upgrades"],
            ["renderQuality", "renderUpgradeSeries", "renderUpgradeGroups"],
        ),
        "services-devices": (
            ["services", "cdm", "cookies"],
            ["loadServices", "loadCdm"],
        ),
        "notifications": (["notifications"], ["renderPush", "loadSent"]),
        "general": (
            ["interface", "region", "history", "account"],
            ["renderInterface", "renderRegion", "loadHistory", "loadAccount"],
        ),
    }
    assert len(routes) == 19
    for section, (old_ids, data) in groups.items():
        for route in {section, *old_ids}:
            anchor = "services" if route == "cookies" else route
            assert routes[route] == [
                [section],
                None if route == section else f"{anchor}-sec",
                [],
                data,
                data,
                True,
            ], route


def test_a_phone_download_opens_on_its_heading_and_back_returns_to_its_row():
    assert run_scenario("activity") == {
        "phoneOpen": [True, -1],
        "wideOpen": True,
        "back": ["row:job:j1", True],
    }


def test_phone_back_reveals_its_running_chip_or_focuses_downloads():
    result = run_scenario("chip-back")
    assert result["revealed"] == ["chip:r1", 0, True]
    assert result["revealedFromRight"] == ["chip:later", 314]
    assert result["missing"] == "Downloads"


def test_the_live_tick_keeps_the_focus_on_the_control_in_use():
    assert run_scenario("tick") == {"pause": ["pause", True], "again": "pause"}


def test_a_finished_running_chip_moves_focus_to_history_or_downloads():
    assert run_scenario("finish") == {"visible": "row:job:batch", "hidden": "Downloads"}


def test_a_week_card_keeps_focus_when_episodes_reorder():
    assert run_scenario("week") == {
        "focus": "open|false|2|S01E01",
        "onReplacement": True,
        "fellBackOnMove": 0,
        "fellBackWhenGone": 1,
        "fellBackAgain": 1,
    }


def test_a_picked_month_day_keeps_the_focus_and_says_it_is_pressed():
    assert run_scenario("month") == {"before": 0, "after": [True, 1, "true"]}


def test_the_series_opened_from_a_popover_returns_to_its_card():
    assert run_scenario("open-series") == {"openedFrom": ["card"]}


def test_failed_command_copy_opens_the_command_and_shows_a_toast():
    assert run_scenario("copy-command") == {
        "closedInitially": True,
        "summary": "Show command",
        "openAfterRejection": True,
        "command": "unshackle 'Show Name'",
        "writes": ["unshackle 'Show Name'"],
        "toasts": [["Could not copy: select the command instead", True]],
    }


def test_schedule_logo_keeps_its_readable_name_until_the_image_loads():
    assert run_scenario("network-logo") == {
        "pending": "Streaming service",
        "failed": "Streaming service",
        "hasBrokenImage": False,
        "loaded": ["Original network"],
    }


def test_quality_editor_and_notify_chips_keep_focus_on_redraw():
    assert run_scenario("quality") == {
        "defChip": [True, True],
        "codec": [True, True, True],
        "moveMid": [True, True],
        "moveTop": [True, True, True],
        "remove": [True, True, True],
        "ladderMove": [True, True, True],
        "ladderDelete": [True, True],
        "rename": ["Top", True],
    }
    assert run_scenario("notify") == {"notify": [True, True]}


def test_a_languages_refresh_keeps_the_focus_on_the_same_episode():
    assert run_scenario("languages") == {
        "added": "Bravo S01E01",
        "removed": "Bravo S01E01",
        "ticked": ["Bravo S01E01", True],
        "sectionButton": True,
        "check": "Check again",
        "gone": "body",
        "outside": True,
    }


def test_an_upgrades_refresh_keeps_the_focus_on_the_same_episode_or_series():
    assert run_scenario("upgrades") == {
        "episode": "Replace Bravo S01E02",
        "selectEvery": "Select every Bravo episode",
        "check": "Ask the service again about Bravo",
        "summary": True,
        "open": [False, True, True],
        "gone": "body",
        "ticked": ["Select every Bravo episode", True],
        "switchedInstance": "body",
        "reorderedPicker": "4K",
    }


def test_inbox_filters_and_cdm_chip_focus_ring():
    inbox_js = (JS / "inbox.js").read_text()
    assert 'keepFocus($("#inbox-filters")' in inbox_js
    # the click that redraws the filters must not read as a click outside the menu and close it
    assert (
        "!e.composedPath().includes(menu)" in inbox_js
        and "!menu.contains(e.target)" not in inbox_js
    )
    css = load_css()
    cdm_rule = next(
        line for line in css.splitlines() if line.startswith(".cdm-chip:focus-visible")
    )
    assert "outline: none" not in cdm_rule
