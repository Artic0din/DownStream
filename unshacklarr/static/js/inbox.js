/* The bell: every notification kept by the server; what waits for you (a code to enter) first. */
let inboxData = null, inboxOpening = 0;
async function refreshInbox() {
  const dialog = $("#inbox-dialog"), opening = inboxOpening, wasOpen = dialog.open;
  let data;
  try { data = await api("/api/inbox"); } catch { return false; }
  if (opening !== inboxOpening || wasOpen !== dialog.open) return false;
  inboxData = data;
  const n = wasOpen ? 0 : data.unread;
  $("#bell-count").hidden = !n;
  $("#bell-count").textContent = n > 99 ? "99+" : String(n);
  const unread = inboxData.items.filter((i) => i.at > (inboxData.read_at || ""));
  const worst = ["error", "warning", "success", "info"].find((lv) => unread.some((i) => (i.level || "info") === lv)) || "info";
  $("#bell-count").className = `count ${worst}`;
  $("#bell").setAttribute("aria-label", n ? `Notifications, ${n} new` : "Notifications");
  if ($("#inbox-dialog").open) renderInbox();
  return true;
}
/* Text with its https links clickable; nothing of it ever read as HTML. */
function linkified(text) {
  return String(text || "").split(/(https:\/\/[^\s<>"]+[^\s<>".,;:!?)])/).map((part, i) =>
    i % 2 ? el("a", { href: part, target: "_blank", rel: "noopener", textContent: part }) : part);
}
function linkifiedTranslated(text) {
  const raw = String(text || ""), urls = [];
  let mark = "\uE000";
  while (raw.includes(mark)) mark += "\uE000";
  const staged = raw.replace(/https:\/\/[^\s<>"]+[^\s<>".,;:!?)]/g, (u) => `${mark}${urls.push(u) - 1}${mark}`);
  const out = trLines(staged);
  if (!urls.length) return [out];
  const split = new RegExp(`${mark}(\\d+)${mark}`);
  return out.split(split).map((part, i) =>
    i % 2 ? el("a", { href: urls[+part], target: "_blank", rel: "noopener", textContent: urls[+part] }) : part).filter(Boolean);
}
const copyCode = async (code) => { try { await navigator.clipboard.writeText(code); toast("Code copied"); } catch { /* on screen anyway */ } };
/* One line per series and kind of news on a given day: "Downloaded · Faites entrer l'accusé" with its episodes. */
const INBOX_LEVELS = { success: "Downloaded", warning: "Warnings", error: "Failed" };
const INBOX_EP_LIMIT = 6;
const INBOX_ICONS = {
  success: '<path d="M5 12.5l4.5 4.5L19 7.5"/>', warning: '<circle cx="12" cy="12" r="8.5"/><path d="M12 7.5V12l3 2"/>',
  error: '<path d="M7 7l10 10M17 7L7 17"/>', info: '<path d="M6 8a6 6 0 0 1 12 0c0 7 3 9 3 9H3s3-2 3-9"/>',
};
let inboxFilter = "all", inboxSeenAt = "";
function inboxGroups(items) {
  const day = (iso) => new Date(iso).toDateString();
  const groups = [];
  for (const i of items) {
    const m = /^([^:]+): (.+?)(?: (S\d+E\d+(?:\.\d+)?))?$/.exec(i.title || "");
    const kind = m ? m[1] : "", name = m ? m[2] : i.title, ep = m?.[3];
    // a job's lines go together wherever they are; others with the line before, same series and day
    const same = (g) => g.ep && g.kind === kind && g.name === name && g.level === i.level && (g.batch || null) === (i.batch || null);
    const into = ep && (i.batch ? groups.find(same) : [groups.at(-1)].find((g) => g && same(g) && day(g.items[0].at) === day(i.at)));
    if (into) { into.items.push(i); into.eps.push(ep); continue; }
    groups.push({ kind, name, ep, eps: ep ? [ep] : [], level: i.level, batch: i.batch, items: [i], series: S.series.find((x) => x.title === name) });
  }
  return groups;
}
function inboxDay(iso) {
  const d = new Date(iso), today = new Date();
  const days = Math.round((new Date(today.toDateString()) - new Date(d.toDateString())) / 86400000);
  return days === 0 ? "Today" : days === 1 ? "Yesterday" : d.toLocaleDateString(LOCALE, { weekday: "long", day: "numeric", month: "long" });
}
function inboxRow(g, n, cap = INBOX_EP_LIMIT) {  // the menu caps a job's episodes; the full list names them all
  const i = g.items[0], mark = el("span", { className: "lv", ariaHidden: "true" });
  mark.innerHTML = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round">${INBOX_ICONS[g.level] || INBOX_ICONS.info}</svg>`;
  const art = el("span", { className: "inbox-art" }, ...(g.series?.poster ? [el("img", { src: g.series.poster, alt: "", loading: "lazy", onerror: (e) => e.target.remove() })] : []), mark);
  const when = new Date(i.at);
  // two lines: the series and its episodes; then what happened, in its colour, and the message
  // in its title's words ("Kept the existing file: {0}"): the languages translate the title, not its first words alone
  const kindTpl = g.kind ? `${g.kind}: {0}` : "";
  const kindTr = kindTpl && tr(kindTpl);
  let titleName = g.name, what = kindTr && kindTr.replace(/\s*[:：]?\s*\{0\}$/, "");
  if (!g.ep && !g.series && kindTpl && kindTr === kindTpl && i.title) {
    const full = tr(i.title), split = full !== i.title && /^([^:：]+)[:：]\s*(.+)$/.exec(full);
    if (split) { what = split[1].trim(); titleName = split[2]; }
  }
  const kind = what ? [el("span", { className: "inbox-kind", textContent: g.batch && g.items.length > 1 ? trWith("{0} · job", what) : what })] : [];
  // a job's episodes aired on different days: its line keeps where, not when; a single row translates parts into its own slot
  const unaired = /^Aired (\S+), still not on (\S+)(.*)\.$/.exec(i.message || "");
  const message = unaired ? [g.items.length > 1
    ? trWith("still not on {0}{1}.", unaired[2], tr(unaired[3]))
    : trWith("Aired {0}, still not on {1}{2}.", unaired[1], unaired[2], tr(unaired[3]))]
    : i.message ? linkifiedTranslated(i.message) : [];  // keep original URL boundaries across translated punctuation
  const episodes = g.eps.slice().sort();
  const chips = episodes.slice(0, cap).map((e) => el("span", { textContent: e }));
  const extra = episodes.slice(cap);
  if (extra.length) chips.push(el("span", { textContent: `+${extra.length}`, title: extra.join(", ") }));
  const body = el("span", { className: "inbox-main" },
    el("span", { className: "inbox-l1" }, el("b", { textContent: titleName }),
      ...(chips.length ? [el("span", { className: "inbox-eps" }, ...chips)] : [])),
    ...(kind.length || message.length ? [el("p", {}, ...kind, ...(kind.length && message.length ? [" · "] : []), ...message)] : []));
  const time = el("time", { dateTime: i.at, title: when.toLocaleString(LOCALE, { dateStyle: "full", timeStyle: "short" }),
    textContent: Date.now() - when < 86400000 ? ago(i.at) : when.toLocaleTimeString(LOCALE, { hour: "2-digit", minute: "2-digit" }) });
  const isNew = inboxSeenAt !== null && g.items.some((x) => x.at > inboxSeenAt);
  const props = { className: `inbox-item ${g.level}${isNew ? " new" : ""}`, style: `--i: ${n}` };
  // ponytail: a series is found by its exact title in Sonarr; a renamed one just isn't clickable
  // a service's (its cookies): its row in Settings › Services & Devices › Services
  if (!g.series && !i.service) return el("div", props, art, body, time);
  // not a <button>: its text can be selected (an error to copy); a click that selects doesn't open the series
  const open = () => {
    if (!String(getSelection()).trim()) closeInbox(() => g.series ? openDrawer(g.series) : openServiceRow(i.service));
  };
  return el("div", { ...props, className: `${props.className} link`, role: "button", tabIndex: 0, title: trWith("Open {0}", g.series ? g.name : svcName(i.service)), onclick: open,
    onkeydown: (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); open(); } } }, art, body, time);
}
const clearable = (items) => items.filter((i) => !(i.action && !i.action.done));  // what the server clears: all but what still waits for you
function renderInbox(animate = false) {
  const items = inboxData?.items || [];
  const now = Date.now() / 1000;
  const waiting = items.filter((i) => ["input", "confirm-audio"].includes(i.action?.kind) && !i.action.done && (!i.action.expires_at || i.action.expires_at > now));
  const rest = items.filter((i) => !waiting.includes(i));
  const count = (lv) => rest.filter((i) => i.level === lv).length;
  const fresh = rest.filter((i) => inboxSeenAt !== null && i.at > inboxSeenAt).length;
  $("#inbox-summary").textContent = !items.length ? "" : [fresh && `${fresh} new`, `${rest.length} in all`].filter(Boolean).join(" · ");
  if (inboxFilter !== "all" && !count(inboxFilter)) inboxFilter = "all";
  $("#inbox-filters").hidden = rest.length < 4;
  keepFocus($("#inbox-filters"), () => $("#inbox-filters").replaceChildren(...[["all", "All", rest.length], ...Object.entries(INBOX_LEVELS).map(([lv, label]) => [lv, label, count(lv)])]
    .filter(([, , n]) => n).map(([lv, label, n]) => el("button", { type: "button", dataset: { fk: `inbox-filter:${lv}` }, ariaPressed: String(inboxFilter === lv), style: `--lv: var(--${{ success: "ok", warning: "warn", error: "err" }[lv] || "muted"})`,
      onclick: () => { inboxFilter = lv; renderInbox(true); } }, ...(lv === "all" ? [] : [el("i")]), label, el("b", { textContent: String(n) })))));
  const shown = rest.filter((i) => inboxFilter === "all" || i.level === inboxFilter);
  const days = [], cap = $("#inbox-dialog").classList.contains("menu") ? INBOX_EP_LIMIT : Infinity;
  for (const g of inboxGroups(shown)) {
    const label = inboxDay(g.items[0].at);
    if (days.at(-1)?.label !== label) days.push({ label, groups: [] });
    days.at(-1).groups.push(g);
  }
  let n = 0;
  const empty = el("div", { className: "inbox-empty" });
  empty.innerHTML = `<svg class="ico" viewBox="0 0 24 24" aria-hidden="true">${INBOX_ICONS.info}<path d="M10.3 21a1.9 1.9 0 0 0 3.4 0"/></svg><p>All quiet. Downloads, failures and anything that waits for you show up here.</p>`;
  keepFocus($("#inbox-list"), () => $("#inbox-list").replaceChildren(
    ...(waiting.length ? [el("div", { className: "inbox-sub", textContent: "Waiting for you" }),
      ...waiting.map((i) => (i.action.kind === "input" ? promptBox(i.action) : audioBox(i.action)))] : []),
    ...days.flatMap((d) => [el("div", { className: "inbox-sub", textContent: d.label }), ...d.groups.map((g) => inboxRow(g, n++, cap))]),
    ...(!items.length ? [empty] : [])));
  $("#inbox-list").classList.toggle("enter", animate);
  $("#inbox-clear").hidden = !rest.length;
  const clear = $("#inbox-clear");  // a question about N notifications is not left standing when N changed: the second click would clear another number
  if (clear.dataset.sure === "1" && clear.dataset.asked !== String(clearable(items).length)) confirmCancel(clear, $("#inbox-clear span"));
}
/* The bell opens a menu under it; its ⤢ (or a push notification) the whole list, as a window over the page. */
async function openInbox(mode = "full") {
  const dialog = $("#inbox-dialog"), opening = ++inboxOpening;
  const stillOpen = () => opening === inboxOpening && dialog.open;
  if (dialog.open && dialog.classList.contains("menu") !== (mode === "menu")) dialog.close();
  dialog.classList.toggle("menu", mode === "menu");
  const bell = $("#bell").getBoundingClientRect();
  dialog.style.right = mode === "menu" && !phoneLayout() ? `${Math.max(8, innerWidth - bell.right)}px` : "";
  if (!dialog.open) {
    if (mode === "menu") dialog.show();
    else {
      if (!history.state?.inbox) history.pushState({ ...history.state, inbox: true }, "");
      $("#bell").focus({ preventScroll: true });
      dialog.showModal();
    }
  }
  $("#inbox-list").replaceChildren(loading("Reading the notifications…"));
  $("#inbox-clear").hidden = $("#inbox-filters").hidden = true;
  $("#inbox-summary").textContent = "";
  inboxFilter = "all";
  const loaded = await refreshInbox();
  if (!stillOpen()) return;
  if (!loaded) {
    $("#inbox-list").replaceChildren(failed("Could not load notifications", () => openInbox(mode)));
    return;
  }
  inboxSeenAt = inboxData?.read_at ?? null;  // what came since the last look is marked new while the list is open
  renderInbox(true);
  try {
    const data = await api("/api/inbox/read", { method: "POST" });
    if (stillOpen()) inboxData = data;
  } catch { /* the next refresh picks up the server's unread count */ }
}
let afterInboxClose = null;
function closeInbox(afterClose = () => {}) {
  if (history.state?.inbox) {
    if (afterInboxClose) return;
    afterInboxClose = afterClose;
    return history.back();
  }
  $("#inbox-dialog").close();
  afterClose();
}
function syncInboxRoute() {
  const dialog = $("#inbox-dialog");
  const samePage = location.hash === routeHash();
  if (history.state?.inbox) {
    if (samePage && (!dialog.open || dialog.classList.contains("menu"))) openInbox();
    return samePage;
  }
  if (!afterInboxClose && (!dialog.open || dialog.classList.contains("menu"))) return false;
  if (dialog.open) dialog.close();
  const next = afterInboxClose;
  afterInboxClose = null;
  next?.();
  return samePage;
}
$("#bell").onclick = (e) => {
  e.stopPropagation();
  $("#inbox-dialog").open ? $("#inbox-dialog").close() : openInbox("menu");
};
$("#inbox-full").onclick = () => openInbox("full");
document.addEventListener("click", (e) => {  // the menu closes with a click anywhere else
  const menu = $("#inbox-dialog");
  // by the path at dispatch: a filter redraws its own buttons on click, so the target is detached by now
  if (menu.open && menu.classList.contains("menu") && !e.composedPath().includes(menu)) menu.close();
});
document.addEventListener("keydown", (e) => { if (e.key === "Escape" && $("#inbox-dialog").classList.contains("menu")) $("#inbox-dialog").close(); });
$("#inbox-close").onclick = () => closeInbox();
$("#inbox-dialog").addEventListener("click", (e) => {  // a click outside the panel (on the backdrop) closes it
  const r = $("#inbox-dialog").getBoundingClientRect();
  if (e.target === $("#inbox-dialog") && (e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom)) closeInbox();
});
$("#inbox-dialog").addEventListener("cancel", (e) => {
  if (!history.state?.inbox) return;
  e.preventDefault();
  closeInbox();
});
$("#inbox-dialog").addEventListener("close", () => { if (!$("#inbox-dialog").open) refreshInbox(); });
$("#inbox-clear").onclick = async (e) => {
  if (!inboxData || e.currentTarget.hidden) return;
  const gone = clearable(inboxData.items).length;
  e.currentTarget.dataset.asked = String(gone);
  if (!confirmClick(e.currentTarget, `Clear ${COUNT.notification(gone)}? They cannot be brought back`, $("#inbox-clear span"))) return;
  try { inboxData = await api("/api/inbox/clear", { method: "POST" }); renderInbox(true); toast("Notifications cleared"); }
  catch (e) { toast(e.message, true); }
};
setInterval(() => { if (!document.hidden) refreshInbox(); }, 30000);  // a tab out of sight asks nothing
/* Add audio track, a file that doesn't say it comes from the series' service: add the audio to it anyway, or the whole episode */
function audioBox(a) {
  const choose = (choice) => async (e) => {
    e.target.closest(".act-row").querySelectorAll("button").forEach((b) => { b.disabled = true; });
    try {
      await api(`/api/audio-upgrade/${a.episode}`, { method: "POST", body: JSON.stringify({ choice }) });
      toast(choice === "add" ? `${a.label}: adding the audio` : `${a.label}: downloading the whole episode`);
    } catch (err) { toast(err.message, true); }
    refreshInbox();
  };
  return el("div", { className: "act-box", role: "status" }, el("b", { textContent: `Audio to add: ${a.label}` }),
    el("span", { className: "q", textContent: a.text }),
    el("div", { className: "act-row" },
      el("button", { className: "btn primary", type: "button", textContent: "Add the audio track", onclick: choose("add") }),
      el("button", { className: "btn", type: "button", textContent: "Redownload", onclick: choose("whole") })));
}
