// DownStream's shell: first-run set-up, sign-in, the sections and the one way to the server.
// A screen is a module, static/js/<name>.js, loaded on its first visit: render(root, params) draws it into root and
// returns its cleanup. It draws its heading before it waits for anything: the shell moves focus there right after
// render. It imports what it shares from "app" or "./app.js": the server's import map sends both, and every screen,
// to the address of its current version, so there is one copy of the shell.
// Each export is described where it is defined, and in README.md (Run it from the source).

const app = document.getElementById('app'), announcer = document.getElementById('live');
const NO_ANSWER = 'DownStream stopped answering. Check that it is running, then try again.';
const NOT_LOADED = 'This screen didn’t load. Try again.';
const ADDRESS = /^https?:\/\/[^\s/]+(\/\S*)?$/i;  // as the server checks its URLs
export const LATE = Symbol('late');  // what work returns when it drew nothing new: its answer came late, or was refused

// The navigation: hash, label, icon, and the places under a section only the sidebar lists
const SECTIONS = [['#/series', 'Series', 'series'], ['#/schedule', 'Schedule', 'cal'], ['#/downloads', 'Downloads', 'down',
  [['#/downloads/catchup', 'Catch-Up', 'catchup'], ['#/downloads/upgrades', 'Upgrades', 'up'], ['#/downloads/stats', 'Stats', 'stats']]],
  ['#/services', 'Services', 'key', [['#/services/devices', 'Devices', 'chip']]], ['#/settings', 'Settings', 'gear']];
// Each route: its screen's name, its module, and its own stylesheet under css/ (a core screen's styles are in app.css).
// Its named groups are the screen's params. A screen not built yet opens the shell's Can't Load.
const ROUTES = [
  [/^#\/series$/, 'Series', 'series.js'],
  [/^#\/series\/(?<tvdb>\d+)(?:\/(?<view>episodes|setup))?$/, 'Series', 'detail.js', 'detail.css'],
  [/^#\/schedule$/, 'Schedule', 'schedule.js', 'schedule.css'],
  [/^#\/downloads(?:\/(?<view>waiting)|\/log\/(?<run>[\w-]+))?$/, 'Downloads', 'downloads.js'],
  [/^#\/downloads\/catchup$/, 'Catch-Up', 'catchup.js', 'catchup.css'],
  [/^#\/downloads\/upgrades$/, 'Upgrades', 'upgrades.js', 'upgrades.css'],
  [/^#\/downloads\/stats$/, 'Stats', 'stats.js', 'stats.css'],
  [/^#\/downloads\/languages$/, 'Languages', 'languages.js', 'languages.css'],
  [/^#\/services$/, 'Services', 'services.js'],
  [/^#\/services\/devices$/, 'Devices', 'devices.js', 'devices.css'],
  [/^#\/settings$/, 'Settings', 'settings.js'],
  [/^#\/settings\/quality(?:\/(?<ladder>new|\d+))?$/, 'Quality', 'quality.js', 'quality.css'],
  [/^#\/settings\/audio$/, 'Audio', 'audio.js', 'audio.css'],
  [/^#\/settings\/downloader(?:\/(?<view>yaml))?$/, 'Downloader', 'downloader.js', 'downloader.css'],
  [/^#\/settings\/backups$/, 'Backups', 'backups.js', 'backups.css'],
];

/* ---------- Markup ---------- */
export const esc = v => String(v ?? '').replace(/[&<>"']/g, c => `&#${c.charCodeAt(0)};`);
export const ic = (name, cls = '') => `<svg class="ic ${cls}" aria-hidden="true"><use href="#i-${name}"/></svg>`;
export const glyph = (cls, icon) => `<span class="glyph ${cls}" aria-hidden="true">${ic(icon)}</span>`;
export const img = (src, alt = '', attrs = '') => src ? `<img src="${esc(src)}" alt="${esc(alt)}"${attrs && ` ${attrs}`}>` : '';
// An episode's code and its title, escaped; Sonarr's TBA is no title
export const epLine = (sxxeyy, title) => [sxxeyy, title && title !== 'TBA' ? title : ''].filter(Boolean).map(esc).join(' · ');
// A passed connection test, worded: its version, or else (Downloader) how many services it has
export const connected = a => `Connected · ${a.version ? a.version.split('.').slice(0, 3).join('.') : `${a.services} service${a.services === 1 ? '' : 's'}`}`;
// An approval or a sign-in, the server's words whole. An older core's link and code, which sync.py approval_from_job
// writes as Open: and Code: lines, come apart from them; a link is a web address or it stays in the words.
export const activation = msg => ({ text: msg.replace(/\n(?:Open: https?:\/\/\S+|Code: \S+)$/gm, ''),
  url: (msg.match(/^Open: (https?:\/\/\S+)$/m) || [])[1], code: (msg.match(/^Code: (\S+)$/m) || [])[1] });
// A row to another screen: its name, what it shows of it (markup)
export const goRow = (href, label, trail = '', attrs = '') => `<a class="cell go" href="${href}" ${attrs}><span>${esc(label)}</span>
  <span class="trail">${trail}${ic('chev', 'chev')}</span></a>`;
// A link's badge: n things waiting on the user, as its aria-label says (needing); spaced as that name is
export const badge = n => n ? `<span class="dot num" aria-hidden="true"> ${n}</span>` : '';
export const needing = (name, n) => `${name}, ${n} need${n === 1 ? 's' : ''} you`;
export const empty = (icon, title, text, action = '', bad = false) => `<div class="empty"><span class="eicon ${bad ? 'bad' : ''}">${ic(icon)}</span>
  <h2>${esc(title)}</h2>${text ? `<p>${esc(text)}</p>` : ''}${action}</div>`;
let uid = 0;
// A real input (type 'textarea': a text area) with its visible label; its error, or else its note, is linked to it.
// trail: a control beside the input, such as Copy.
export function field(name, label, { value = '', type = 'text', err = '', note = '', attrs = '', trail = '' } = {}) {
  const id = `f${++uid}`;
  const sub = err ? `<p class="fnote bad" id="${id}n">${ic('alert')}${esc(err)}</p>` : note ? `<p class="fnote" id="${id}n">${esc(note)}</p>` : '';
  const at = `class="field" id="${id}" name="${name}" ${err ? 'aria-invalid="true"' : ''} ${sub ? `aria-describedby="${id}n"` : ''} ${attrs}`;
  const input = type === 'textarea' ? `<textarea ${at} spellcheck="false">${esc(value)}</textarea>` : `<input ${at} type="${type}" value="${esc(value)}">`;
  return `<div class="fcell"><label for="${id}">${esc(label)}</label>${trail ? `<div class="frow">${input}${trail}</div>` : input}${sub}</div>`;
}
// A day and a time as people say them here, in Melbourne: "3 Dec" (the year only when it is not this one), "13:12";
// day's o words other parts of the day, such as { weekday: 'short' }; when is the time today, else the day
const HERE = { timeZone: 'Australia/Melbourne' }, year = at => new Date(at).toLocaleDateString('en-AU', { ...HERE, year: 'numeric' });
export const day = (at, o = { day: 'numeric', month: 'short', ...(year(at) === year(Date.now()) ? {} : { year: 'numeric' }) }) =>
  new Date(at).toLocaleDateString('en-AU', { ...HERE, ...o });
export const time = at => new Date(at).toLocaleTimeString('en-AU', { ...HERE, hour: '2-digit', minute: '2-digit', hour12: false });
export const when = at => day(at) === day(Date.now()) ? time(at) : day(at);
const LANGUAGES = new Intl.DisplayNames(['en'], { type: 'language' });
// A language code's English name ("orig": the series' own); a code the browser doesn't know, as written
export const language = code => { try { return code === 'orig' ? 'Original' : LANGUAGES.of(code); } catch { return code; } };
// The file a file input holds, read: { name, size, text }, or null when none is chosen; one that can't be read throws, worded
export async function chosen(input) {
  const picked = input.files[0];
  if (!picked) return null;
  try {
    return { name: picked.name, size: picked.size, text: await picked.text() };
  } catch {
    throw new Error('This file can’t be read');
  }
}
// Copied, and said so; the clipboard needs a secure page (https or this machine), so elsewhere it rejects
export async function copy(text) {
  await navigator.clipboard.writeText(text);
  say('Copied');
}
const primary = (label, attrs = '') => `<button class="btn primary block lg" ${attrs}>${label}</button>`;
const LOGO = '<span class="wordmark" role="img" aria-label="DownStream"></span>';
// Said from inside the open sheet or question: the page behind one is inert, and nothing there is read out. The announcer
// follows them: seated again when one closes or is drawn afresh, so what was said a moment before is still heard.
function seat() {
  const host = [...app.querySelectorAll(':scope > dialog[open]')].at(-1) || document.body;
  if (announcer.parentNode !== host) host.append(announcer);
}
let saying;  // what is said next takes the place of what has not been said yet: one thing is read out, not both
export function say(text, from) {  // from: the screen it is said of; left by the time it is read, nothing is said
  seat();
  announcer.textContent = '';
  clearTimeout(saying);
  saying = setTimeout(() => { if (!from || from.isConnected) announcer.textContent = text; }, 50);
}
// A group of rows still loading, under the screen's heading: drawn at once, replaced by what comes
export const skeleton = (rows = 3) => `<div class="group" aria-hidden="true">${
  '<div class="cell"><div><i class="sk"></i><i class="sk"></i></div><i class="sk"></i></div>'.repeat(rows)}</div>`;
export const values = form => Object.fromEntries(new FormData(form));
const off = button => button.matches('[aria-disabled="true"], [aria-busy="true"]');

// A button at work shows a spinner for its label; it keeps focus, a second press does nothing, and its form's other
// buttons wait. The work ends in a new view, which replaces them; or it returns LATE or throws, and they are as they were.
export async function busy(button, label, work) {
  if (off(button)) return;
  const text = button.innerHTML, name = button.getAttribute('aria-label');
  const others = [...(button.form?.querySelectorAll('button:not([aria-disabled="true"])') ?? [])].filter(b => b !== button);
  button.setAttribute('aria-busy', 'true');  // still the main action, so not greyed: off() ignores a second press
  button.setAttribute('aria-label', label);
  button.innerHTML = '<span class="spin"></span>';
  others.forEach(b => b.setAttribute('aria-disabled', 'true'));
  let late = true;
  try { late = await work() === LATE; } finally {
    if (late) {
      button.removeAttribute('aria-busy');
      name === null ? button.removeAttribute('aria-label') : button.setAttribute('aria-label', name);
      button.innerHTML = text;
      others.forEach(b => b.removeAttribute('aria-disabled'));
    }
  }
}

/* ---------- The server ---------- */
let shown = '';  // what the page shows: 'setup', 'signin' or 'app'
const failure = (message, status) => Object.assign(new Error(message), { status });

// Every request goes through here: JSON both ways, marked as the page's own (X-DownStream). A 401 to anything but the
// sign-in itself is a session that ended (or a set-up finished elsewhere): the page goes to sign-in, once, and the
// caller's promise never settles, as its screen is gone.
export async function api(path, body, method = body === undefined ? 'GET' : 'POST') {
  const headers = { 'X-DownStream': '1', ...(body === undefined ? {} : { 'Content-Type': 'application/json' }) };
  let r, text;
  try {
    r = await fetch(path, { method, headers, body: body === undefined ? undefined : JSON.stringify(body) });
    text = await r.text();
  } catch {
    throw failure(NO_ANSWER, 0);
  }
  if (r.status === 401 && path !== '/api/login') {
    if (shown !== 'signin') signIn();
    return new Promise(() => {});
  }
  // the server words its own errors in plain text; anything else (a proxy's error page) is named by its status
  const own = r.headers.get('Content-Type')?.startsWith('text/plain') && text.trim();
  if (!r.ok) throw failure(own || `${r.status} ${r.statusText}`.trim(), r.status);
  try {
    return text ? JSON.parse(text) : null;
  } catch {
    throw failure('DownStream’s answer couldn’t be read. Reload the page, then try again.', r.status);
  }
}

export let S = null;  // /api/state as last loaded: a screen draws from it at once while a fresh one loads
let asked = 0, got = 0, signed = 0;  // signed: the last state() asked before a screen read the sign-ins afresh
export function state() {
  const mine = ++asked;
  return api('/api/state').then(answer => {
    if (mine < got) return;  // asked before the one already shown: older
    if (mine <= signed) answer.authentication = S.authentication;  // its sign-ins are older than a screen's since
    S = answer;
    got = mine;
    counts();
  });
}
// The sign-ins as a screen has just read them, newer than S has them: the navigation's Services count follows
export function signIns(authentication) { if (S) S.authentication = authentication, signed = asked, counts(); }
export const svc = tag => S?.service_names[tag] || tag;  // a service's name; its tag until S has loaded

// One unit of the config saved (#447): unit is a section ("settings") or "series:<tvdb>", config what /api/state,
// /api/config or the last save answered. The unit goes back as config has it, with edits over it: only the keys the
// screen shows, a secret only when typed (config holds none); a section that is a list goes whole; null edits stop
// managing a series. The server keeps the rest. Resolves to the config as now saved, its stamps and versions included;
// refused, it throws the server's words (409: changed elsewhere). unit may be { unit: edits }: several units in one save,
// as a ladder renamed with every unit that names it, which the server refuses one at a time.
export function save(config, unit, edits) {
  const units = typeof unit === 'string' ? { [unit]: edits } : unit, body = { changed: Object.keys(units), base: config.versions };
  for (const [name, changes] of Object.entries(units)) {
    const [section, tvdb] = name.split(':');
    const value = Array.isArray(changes) ? changes : changes && { ...(tvdb ? config.series[tvdb] : config[section]), ...changes };
    if (tvdb) (body.series ??= {})[tvdb] = value;
    else body[section] = value;
  }
  return api('/api/ui/config', body, 'PUT');
}

/* ---------- Views ---------- */
const focusOn = el => {
  if (!el) return;
  if (el.matches('h1')) el.tabIndex = -1;
  el.focus({ preventScroll: true });
};
// One cross-fade per change of view; the first paint, and a browser without view transitions, swap at once
function show(update) {
  const changed = !!app.firstElementChild;
  for (const d of app.querySelectorAll(':scope > dialog[open]')) d.close();  // its screen hears of it, a question is answered no
  if (changed && document.startViewTransition) document.startViewTransition(() => update(changed));
  else update(changed);
}

// An edit takes back its field's error
export function unmark(el) {
  if (!el.getAttribute('aria-invalid')) return;
  el.removeAttribute('aria-invalid');
  el.removeAttribute('aria-describedby');
  el.closest('.fcell')?.querySelector('.fnote.bad')?.remove();
}

// Sign-in and set-up: one form on a dark stage. submit handles its primary button, act its other buttons (data-act),
// input every edit; focus goes to the first field in error, else what `at` names, else the new view's heading.
function auth(title, body, { submit, act, input } = {}, at = '') {
  show(changed => {
    wear(null);
    app.innerHTML = `<div class="scroll"><main class="auth" id="main"><form class="col" novalidate>${body}</form></main></div>`;
    document.title = `${title} – DownStream`;
    const form = app.querySelector('form');
    form.addEventListener('submit', e => {
      e.preventDefault();
      const button = e.submitter || form.querySelector('.primary');
      if (!off(button)) submit(form, button);
    });
    form.addEventListener('click', e => {
      const button = e.target.closest('[data-act]');
      if (button && !off(button)) act(button.dataset.act, button, form);
    });
    form.addEventListener('input', e => {
      unmark(e.target);
      input?.(form, e.target);
    });
    const wrong = form.querySelector('[aria-invalid="true"]');
    focusOn(wrong || at && form.querySelector(at) || changed && form.querySelector('h1'));
    if (wrong?.type === 'password') wrong.select();  // a refused password or key: typing replaces it
  });
}

/* ---------- Sheets and confirmations: native modal dialogs, which hold Tab, close on Esc and make the page inert ---------- */
// One of each, in the app, so a change of view takes it away. Closed, focus goes back to its opener, or to the heading.
function modal(kind) {
  let d = app.querySelector(`:scope > dialog.${kind}`);
  if (!d) {
    d = app.appendChild(Object.assign(document.createElement('dialog'), { className: kind }));
    d.addEventListener('close', () => document.activeElement === document.body && focusOn(app.querySelector('main h1')));
    d.addEventListener('close', seat);
    d.addEventListener('cancel', e => d.querySelector('[aria-busy="true"]') && e.preventDefault());  // its answer needs it open
  }
  if (!d.open) d.returnValue = '';
  return d;
}

// A sheet holding one form: Cancel (o.cancel, '' for none), the title, o.action (its primary button) and body. A submit
// button runs o.submit(form), busy and held open meanwhile. Resolved, the sheet closes with returnValue 'ok', unless submit drew a new
// sheet, which takes its place; thrown, the error's message shows under the form, as written. A data-close button
// closes it, its value the returnValue. Returns the <dialog>: its close event tells the screen.
export function sheet(title, body, { action = '', cancel = 'Cancel', submit = () => {} } = {}) {
  const d = modal('sheet');
  d.setAttribute('aria-labelledby', 'sheet-t');
  d.innerHTML = `<div class="grab" aria-hidden="true"></div><form novalidate><div class="bar-h"><span>${cancel
    ? `<button class="btn sm" type="button" data-close>${esc(cancel)}</button>` : ''}</span><h2 id="sheet-t" tabindex="-1">${esc(title)}</h2>
    <span>${action ? `<button class="btn sm primary">${esc(action)}</button>` : ''}</span></div>${body}</form>`;
  seat();  // an open sheet drawn afresh has just lost the announcer
  const form = d.querySelector('form');
  form.addEventListener('click', e => {
    const close = e.target.closest('[data-close]');
    if (close) e.preventDefault();  // a close button of any type: it never submits
    if (close && !off(close)) d.close(close.value);
  });
  form.addEventListener('input', e => unmark(e.target));
  form.addEventListener('submit', e => {
    e.preventDefault();
    const button = e.submitter || form.querySelector('.primary');
    button && busy(button, button.textContent.trim(), async () => {
      try { await submit(form); } catch (error) {  // refused: an error of the form, which no field of it can claim
        form.querySelector('#sheet-err')?.remove();  // an alert of its own: the page's announcer is inert behind a sheet
        form.insertAdjacentHTML('beforeend', `<p class="fnote bad" id="sheet-err" role="alert">${ic('alert')}${esc(error.message)}</p>`);
        return LATE;
      }
      if (form.isConnected) d.close('ok');
    });
  });
  if (!d.open) d.showModal();
  focusOn(form.querySelector('[aria-invalid="true"]') || form.querySelector('h2'));
  return d;
}

// A question before what can't be undone: Cancel, focused first, or the action. Resolves true for the action only.
// danger false: an action that keeps what it replaces, not drawn in red.
export function confirmed(title, action, text = '', danger = true) {
  const d = modal('confirm');
  d.setAttribute('role', 'alertdialog');
  d.setAttribute('aria-labelledby', 'confirm-t');
  text ? d.setAttribute('aria-describedby', 'confirm-d') : d.removeAttribute('aria-describedby');
  d.innerHTML = `<h2 id="confirm-t">${esc(title)}</h2>${text ? `<p id="confirm-d">${esc(text)}</p>` : ''}<form method="dialog">
    <button class="btn lg" autofocus>Cancel</button><button class="btn lg ${danger ? 'danger' : 'primary'}" value="yes">${esc(action)}</button></form>`;
  d.showModal();
  return new Promise(resolve => d.addEventListener('close', () => resolve(d.returnValue === 'yes'), { once: true }));
}

// A sheet that asks for the password, then runs work(password). A wrong one is marked on its field and kept, selected to
// type over; other refusals show under the form. The password lives only in this sheet: never kept, never sent elsewhere.
export function withPassword(title, action, work, before = '') {
  const ask = (value = '', err = '') => {
    const d = sheet(title, `${before}<div class="group">${field('password', 'Password', { type: 'password', value, err,
      attrs: 'autocomplete="current-password"' })}</div><div class="stack"><button class="btn primary block lg">${esc(action)}</button></div>`, {
      submit: async form => {
        const typed = form.password.value;
        try { await work(typed); } catch (e) { if (e.status !== 403) throw e; ask(typed, e.message); }
      } });
    const pw = d.querySelector('[name="password"]'), go = d.querySelector('.primary'), check = () => go.setAttribute('aria-disabled', String(!pw.value));
    pw.addEventListener('input', check);  // every refused try counts toward the lockout: nothing is sent empty
    d.addEventListener('close', () => pw.remove(), { once: true });  // the password goes with its sheet, typed or drawn back in
    check();
    if (err) pw.select();
    return d;
  };
  return ask();
}

// A message over a screen's content: cls ok, warn, bad (an alert) or '' (news); text and action are markup
export const banner = (cls, icon, title, text = '', action = '') => `<div class="group callout" role="${cls === 'bad' ? 'alert' : 'status'}" tabindex="-1">
  <div class="banner">${glyph(`${cls} lg`, icon)}<div><div class="t">${title}</div>${text ? `<div class="s">${text}</div>` : ''}</div>${action || '<span></span>'}</div></div>`;
export const size = bytes => bytes < 1e6 ? `${Math.ceil(bytes / 1e3)} KB` : `${(bytes / 1e6).toFixed(1)} MB`;

/* ---------- Live downloads: one stream, from entering the app to signing in again ---------- */
let stream = null, runs = null, queue = '';  // the downloads going on, as the stream last sent them, and its mark of the queue
const watchers = new Set();

// fn(cards, queue) as soon as the downloads going on are known, then on each change: the running ones (the queue is not
// among them: queue changes with it), a question waiting in a card's prompt. Returns the call that stops it; signing out stops them all.
export function live(fn) {
  watchers.add(fn);
  if (runs) fn(runs, queue);
  return () => watchers.delete(fn);
}

function watch() {
  const mine = stream = new EventSource('/api/runs/live');
  mine.onmessage = e => {
    const before = runs?.map(card => card.id).join(), was = queue;
    runs = JSON.parse(e.data), queue = e.lastEventId;  // the message's id: web.py runs_live
    if (runs.map(card => card.id).join() !== before || queue !== was || Date.now() - askedAt > 5000) ask();
    counts();
    watchers.forEach(fn => fn(runs, queue));
  };
  // The browser reconnects a dropped stream itself, not one answered otherwise (a proxy's error page, a session ended):
  // a call finds which. An ended session goes to sign-in there; anything else, the stream is tried again.
  const again = () => mine === stream && watch();
  mine.onerror = () => mine.readyState === EventSource.CLOSED && setTimeout(() => mine === stream && api('/api/busy').then(again, again), 5000);
}

/* ---------- The navigation's badges ---------- */
let busyNow = null, asking = null, again = false, askedAt = 0;  // /api/counts last answered, the ask out, one more wanted, when asked
// shortcut: asked on each view and as runs go on; an audio question while none runs shows on the next view.
// A screen that changed what is counted (an audio question answered) asks too.
export function ask() {
  askedAt = Date.now();
  if (asking) return void (again = true);  // the answer on its way may be older than what asks now: asked again once it lands
  const mine = asking = api('/api/counts').then(answer => { if (asking === mine) busyNow = answer, counts(); }, () => {})
    .finally(() => { if (asking !== mine) return; asking = null; if (again) again = false, ask(); });  // signed out meanwhile: dropped
}
// What waits on the user; sign-ins of the services in use (web.py services_in_use)
function counts() {
  const b = busyNow, waits = runs?.filter(c => c.prompt || b?.approvals.some(a => a.run === c.id)).length ?? 0;
  const used = new Set(Object.values(S?.config?.series || {}).flatMap(c => [c.service, c.fallback?.title && c.fallback.service,
    ...Object.values(c.season_pages || {}).map(p => p.service)]));
  const need = { '#/downloads': waits + (b?.audio_questions ?? 0),
    '#/services': Object.entries(S?.authentication || {}).filter(([t, a]) => a.needs_user_action && used.has(t)).length };
  const plain = { '#/series': S?.series?.length, '#/downloads': b && b.running + b.queued };
  for (const link of app.querySelectorAll(':is(.side, .tabbar) a')) {
    link.querySelector('.dot, .n')?.remove();
    const href = link.getAttribute('href'), name = link.textContent.trim(), w = need[href];
    const n = !w && link.closest('.side') && plain[href];  // a plain count: the sidebar's only, where nothing waits
    if (w || n) link.setAttribute('aria-label', w ? needing(name, w) : `${name}, ${n}`);
    else link.removeAttribute('aria-label');
    link.insertAdjacentHTML('beforeend', w ? badge(w) : n ? `<span class="n num" aria-hidden="true"> ${n}</span>` : '');
  }
}

/* ---------- Shell and routes ---------- */
export let turn = 0;  // one more per change of view: a screen left stays connected until the next one draws (#545)
let leave = () => {};

// The sidebar marks the place listed nearest the hash, the tab bar its section
function shell(hash) {
  const within = ([h]) => hash === h || hash.startsWith(`${h}/`), tab = SECTIONS.find(within), here = tab?.[3]?.find(within) || tab;
  const link = (place, at) => `<a href="${place[0]}" ${place === at ? 'aria-current="page"' : ''}>${ic(place[2])}<span>${place[1]}</span></a>`;
  const side = SECTIONS.map(s => link(s, here) + (s[3] ? `<div class="kids" role="group" aria-label="${s[1]}">${
    s[3].map(k => link(k, here)).join('')}</div>` : '')).join('');
  const tabs = SECTIONS.map(s => link(s, tab)).join('');
  return `<nav class="side material" aria-label="DownStream"><div class="brand" aria-hidden="true">${LOGO}</div>${side}</nav>
    <div class="scroll"><main class="main" id="main"></main></div><nav class="tabbar material" aria-label="DownStream">${tabs}</nav>`;
}

// A section's error state. Sign Out lives in Settings, so it stays reachable while Settings can't be drawn.
// A whole screen drawn again: focus in it goes to its heading, as what had it is gone; focus elsewhere stays
export function paint(root, html) {
  const focused = root.contains(document.activeElement);
  root.innerHTML = html;
  if (focused) focusOn(root.querySelector('h1'));
}
export const failed = (label, title, message) => `<div class="titlebar"><h1 class="large" id="view-h">${esc(label)}</h1></div>${empty('alert', title, message,
  `<button class="btn primary" type="button" data-reload>Try Again</button>${label === 'Settings'
    ? '<button class="btn" type="button" data-signout>Sign Out</button>' : ''}`, true)}`;

// A screen's own stylesheet, at its version's address (the import map has it): added switched off (media "not all"),
// it loads without touching the screen still showing. Resolves once loaded; one that fails is dropped, to be asked again.
const stylesheets = new Map();
function styles(name) {
  if (!name) return null;
  if (!stylesheets.has(name)) {
    const link = Object.assign(document.createElement('link'), { rel: 'stylesheet', media: 'not all', href: import.meta.resolve(`/css/${name}`) });
    link.ready = new Promise((resolve, reject) => {
      link.onload = resolve;
      link.onerror = () => {
        stylesheets.delete(name);
        link.remove();
        reject(new Error(`${name} did not load`));
      };
    });
    stylesheets.set(name, link);
    document.head.append(link);
  }
  return stylesheets.get(name).ready;
}
// Only the screen showing has its stylesheet on: two screens' rules never meet, whatever was visited first
function wear(name) {
  stylesheets.forEach((link, key) => { link.media = key === name ? 'all' : 'not all'; });
}

async function route() {
  const found = ROUTES.find(([pattern]) => pattern.test(location.hash));
  if (!found) {
    history.replaceState(null, '', '#/series');
    return route();
  }
  const [pattern, label, file, style] = found, hash = location.hash, match = hash.match(pattern), mine = ++turn;
  ask();
  let screen, worn = style;
  try {  // the module and its stylesheet together: the screen first draws with both in
    [screen] = await Promise.all([import(`./${file}`), styles(style)]);
  } catch {  // page files need no session: ask whether the server answers at all, and whether the session ended meanwhile
    const session = await api('/api/session').catch(e => ({ error: e.message }));
    if (mine !== turn || shown !== 'app') return;
    if (session.logged_in === false) return signIn();
    worn = null;
    screen = { render: root => { root.innerHTML = failed(label, `Can’t Load ${label}`, session.error || NOT_LOADED); } };
  }
  if (mine !== turn || shown !== 'app') return;
  leave();  // first: the sheet the change of view closes tells a screen that knows it has gone
  leave = () => {};
  show(changed => {
    if (mine !== turn) return;  // a newer view came while this one waited to be drawn: it draws instead
    wear(worn);
    app.innerHTML = shell(hash);
    counts();
    document.title = `${label} – DownStream`;
    const main = app.querySelector('main');
    try {
      leave = screen.render(main, match.groups || {}) || (() => {});
    } catch {
      leave = () => {};
      main.innerHTML = failed(label, `Can’t Load ${label}`, NOT_LOADED);
    }
    if (changed) focusOn(main.querySelector('h1'));
    if (!asked) state().catch(() => {});  // the navigation's counts, on a screen that never asks for them
  });
}

function enter() {
  shown = 'app';
  if (!stream) watch();
  route();
}

// Signed out, whatever shows by then. A failure is drawn only over the view it was asked from.
async function signOut(button) {
  const mine = turn;
  await busy(button, 'Signing out', async () => {
    try {
      await api('/api/logout', {});
    } catch (e) {
      if (mine !== turn) return LATE;
      leave();
      leave = () => {};
      const main = app.querySelector('main');
      main.innerHTML = failed('Settings', 'Can’t Sign Out', e.message);
      return focusOn(main.querySelector('h1'));
    }
    signIn();
  });
}

// A button or link that is off, or at work, takes no press: no screen has to ask
app.addEventListener('click', e => {
  if (!e.target.closest('button, a')?.matches('[aria-disabled="true"], [aria-busy="true"]')) return;
  e.preventDefault();
  e.stopImmediatePropagation();
}, true);
// What any screen may put on a button: data-reload loads the page again, data-signout signs out
app.addEventListener('click', e => {
  const button = e.target.closest('[data-reload], [data-signout]');
  if (button?.hasAttribute('data-reload')) location.reload();
  else if (button && !off(button)) signOut(button);
});
addEventListener('hashchange', () => shown === 'app' && route());

/* ---------- Sign-in ---------- */
function signIn(err = '', password = '') {
  shown = 'signin';
  turn++;  // a screen still loading is not drawn over the sign-in
  leave();
  leave = () => {};
  stream?.close();
  stream = runs = busyNow = asking = null;
  watchers.clear();
  auth('Sign In', `<h1 id="view-h">${LOGO}</h1>${field('password', 'Password',
    { type: 'password', value: password, err, attrs: 'autocomplete="current-password"' })}${primary('Sign In')}`, {
    submit: (form, button) => busy(button, 'Signing in', async () => {
      const typed = values(form).password;
      try {
        await api('/api/login', { password: typed });
      } catch (e) {
        return signIn(e.message, typed);
      }
      enter();
    }),
  });
}

/* ---------- Set-up: the setup code, a password, Sonarr, Downloader; or a backup restored ---------- */
const SONARR = ['sonarr_url', 'sonarr_api_key', 'sonarr_downloads'];
const DOWNLOADER = ['downloader_mode', 'downloader_url', 'downloader_api_key', 'downloader_command'];
const BACK = { password: 'code', sonarr: 'password', downloader: 'sonarr', restore: 'code' };
const TITLES = { restore: 'Restore', restored: 'Restored' };

function setUp(start) {
  shown = 'setup';
  const S = { downloader_mode: start.downloader_mode }, E = {}, tested = {};
  // The server's time zone, or the browser's when the server knows only UTC; that zone's country, else the server's
  const timezone = start.timezone !== 'UTC' ? start.timezone : Intl.DateTimeFormat().resolvedOptions().timeZone;
  const place = { timezone, country: start.zone_countries?.[timezone] || start.country };
  let step = 'code', found = {}, backups = [], file = null, restored = null;
  // Every view and every edit counts: an answer asked for before the latest one is about what is no longer shown
  let changes = 0;
  const unchanged = () => {
    const asked = changes;
    return () => asked === changes;
  };
  const pick = names => Object.fromEntries(names.map(name => [name, S[name] ?? '']));
  const put = (name, label, o = {}) => field(name, label, { value: S[name], err: E[name], ...o });
  const keyField = () => step === 'sonarr' ? 'sonarr_api_key' : S.downloader_mode === 'local' ? 'downloader_command' : 'downloader_api_key';
  const badAddress = name => !ADDRESS.test(S[name].trim());
  // An error that is no field's own (E.backup, E.form): shown under its controls, which it describes
  const note = name => E[name] ? `<p class="fnote bad" id="${name}-err">${ic('alert')}${esc(E[name])}</p>` : '';
  const linked = name => E[name] ? `aria-describedby="${name}-err"` : '';
  const back = `<button class="back" type="button" data-act="back">${ic('back')}Back</button>`;
  const dots = n => `<div class="steps" role="img" aria-label="Step ${n + 1} of 4">${[0, 1, 2, 3].map(i =>
    `<i class="${i === n ? 'on' : ''}"></i>`).join('')}</div>`;
  const okLine = text => `<span class="ok-line">${glyph('ok', 'check')}${esc(text)}</span>`;  // Sonarr's own version string
  const testRow = () => `<div class="frow"><span data-tested>${tested[step] ? okLine(tested[step]) : ''}</span>
    <button class="btn sm" type="button" data-act="test">Test</button></div>`;
  const where = { type: 'url', attrs: 'autocomplete="off" spellcheck="false"' };
  const key = what => ({ type: 'password', note: found[`${what}_api_key_set`] ? 'Found in the environment' : '', attrs: 'autocomplete="off"' });
  const mode = m => `data-mode="${m}" ${S.downloader_mode === m ? '' : 'hidden'}`;
  const choice = (value, title, sub) => `<label class="cell lead"><input class="tick" type="radio" name="backup" value="${esc(value)}"
    ${S.backup === value ? 'checked' : ''} ${linked('backup')}><div><div class="t">${esc(title)}</div><div class="s">${esc(sub)}</div></div><span></span></label>`;
  const outcome = (name, c) => c.ok
    ? `<div class="cell"><span>${name}</span><span class="trail"><span class="status ok">${glyph('ok', 'check')}Connected</span></span></div>`
    : `<div class="cell"><div><div>${name}</div><div class="s bad">${esc(c.error)}</div></div>
      <div class="trail"><span class="status bad">${glyph('bad', 'x')}Not Connected</span></div></div>`;

  const VIEWS = {
    code: () => `${dots(0)}<h1 id="view-h">Set Up DownStream</h1>
      ${put('setup_code', 'Setup Code', { attrs: 'autocomplete="off" autocapitalize="off" spellcheck="false"' })}
      <div class="stack">${primary('Continue')}<button class="btn block lg" type="button" data-act="backups">Restore From Backup</button></div>`,
    password: () => `${back}${dots(1)}<h1 id="view-h">Password</h1>
      ${put('password', 'Password', { type: 'password', attrs: 'autocomplete="new-password"' })}
      ${put('confirm', 'Confirm', { type: 'password', attrs: 'autocomplete="new-password"' })}${primary('Continue')}`,
    sonarr: () => `${back}${dots(2)}<h1 id="view-h">Sonarr</h1>${put('sonarr_url', 'URL', where)}${put('sonarr_api_key', 'API Key', key('sonarr'))}
      ${put('sonarr_downloads', 'Downloads Folder', { attrs: 'autocomplete="off" spellcheck="false"' })}${testRow()}${primary('Continue')}`,
    downloader: () => `${back}${dots(3)}<h1 id="view-h">Downloader</h1><fieldset class="fcell"><legend>Runs</legend><div class="seg">
      ${['Remote', 'Local'].map(l => `<label><input type="radio" name="downloader_mode" value="${l.toLowerCase()}"
        ${S.downloader_mode === l.toLowerCase() ? 'checked' : ''}>${l}</label>`).join('')}</div></fieldset>
      <div class="stack" ${mode('remote')}>${put('downloader_url', 'URL', where)}${put('downloader_api_key', 'API Key', key('downloader'))}</div>
      <div ${mode('local')}>${put('downloader_command', 'Command', { attrs: 'placeholder="downloader" autocomplete="off" spellcheck="false"' })}</div>
      ${testRow()}${note('form')}${primary('Finish Setup', linked('form'))}`,
    restore: () => `${back}<h1 id="view-h">Restore</h1><fieldset><legend class="sec"><h2>${backups.length ? 'Saved Backups' : 'Backup'}</h2></legend>
      <div class="group">${file ? choice('file', file.name, `${Math.ceil(file.size / 1024)} KB`) : ''}${backups.map(b => choice(b.name, day(b.at), b.name)).join('')}
      <button class="cell go" type="button" data-act="file" ${linked('backup')}><span>Choose File</span><span class="trail">${ic('chev', 'chev')}</span></button></div>
      ${note('backup')}</fieldset>
      <input type="file" accept=".yaml,.yml,.enc" hidden>
      ${put('password', 'Password', { type: 'password', note: 'The new password for DownStream', attrs: 'autocomplete="new-password"' })}
      ${S.passphrase === undefined ? '' : put('passphrase', 'Passphrase', { type: 'password', attrs: 'autocomplete="off"' })}${primary('Restore')}`,
    restored: () => `${LOGO}<h1 id="view-h">Restored</h1><div class="group">
      <div class="cell"><span>Series</span><span class="trail num">${restored.series}</span></div>
      ${outcome('Sonarr', restored.sonarr)}${outcome('Downloader', restored.downloader)}</div>${primary('Continue')}`,
  };

  function go(to, errors = {}, at = '') {
    step = to;
    changes++;
    for (const name in E) delete E[name];
    Object.assign(E, errors);
    const control = E.backup ? '[name="backup"]:checked, [data-act="file"]' : E.form ? '.primary' : '';
    auth(TITLES[step] || 'Set Up', VIEWS[step](), { submit, act, input }, at || control);
  }

  // Whether what is typed reaches Sonarr or Downloader; the row says so, or the key's field says why not
  async function test(form) {
    const at = step, url = at === 'sonarr' ? 'sonarr_url' : 'downloader_url';
    if ((at === 'sonarr' || S.downloader_mode === 'remote') && badAddress(url)) {
      go(at, { [url]: 'Enter an address that starts with http:// or https://' });
      return false;
    }
    const row = form.querySelector('[data-tested]'), hold = form.querySelectorAll('[data-act="test"], .primary');
    row.innerHTML = '<span class="status"><span class="spin" aria-hidden="true"></span>Testing</span>';
    hold.forEach(b => b.setAttribute('aria-disabled', 'true'));
    const same = unchanged();
    const answer = await api(`/api/${at}/test`, { setup_code: S.setup_code, ...pick(at === 'sonarr' ? SONARR : DOWNLOADER) }).catch(e => e);
    if (!same()) {  // edited meanwhile: the answer is about values no longer there, and is not a pass
      hold.forEach(b => b.removeAttribute('aria-disabled'));
      return false;
    }
    if (answer instanceof Error) {
      go(at, { [keyField()]: answer.message });
      return false;
    }
    tested[at] = connected(answer);
    row.innerHTML = okLine(tested[at]);
    hold.forEach(b => b.removeAttribute('aria-disabled'));
    say(tested[at]);
    return true;
  }

  function submit(form, button) {
    Object.assign(S, values(form));
    if (step === 'code') {
      return busy(button, 'Checking', async () => {
        const same = unchanged();
        const answer = await api('/api/setup/found', { setup_code: S.setup_code }).catch(e => e);
        if (!same()) return LATE;
        if (answer instanceof Error) return go('code', { setup_code: answer.message });
        found = answer;
        for (const name of ['sonarr_url', 'sonarr_downloads', 'downloader_url', 'downloader_command']) S[name] ??= found[name];
        go('password');
      });
    }
    if (step === 'password') {
      const wrong = S.password.length < 8 ? { password: 'Use at least 8 characters' }
        : S.confirm !== S.password ? { confirm: 'Doesn’t match the password' } : null;
      return wrong ? go('password', wrong) : go('sonarr');
    }
    if (step === 'sonarr') {
      if (!S.sonarr_downloads.trim()) return go('sonarr', { sonarr_downloads: 'Enter the downloads folder as Sonarr sees it' });
      return (tested.sonarr ? Promise.resolve(true) : test(form)).then(ok => ok && go('downloader'));
    }
    if (step === 'downloader') {
      if (S.downloader_mode === 'remote' && badAddress('downloader_url')) {
        return go('downloader', { downloader_url: 'Enter an address that starts with http:// or https://' });
      }
      return busy(button, 'Finishing Setup', async () => {
        const same = unchanged();
        const answer = await api('/api/setup', { setup_code: S.setup_code, password: S.password, ...pick(SONARR), ...pick(DOWNLOADER), ...place })
          .catch(e => e);
        if (!(answer instanceof Error)) return enter();  // set up: the server keeps these values, whatever changed since
        // any part of the set-up can be refused (Sonarr, the folder, the code): an error of the whole form
        return same() ? go('downloader', { form: answer.message }) : LATE;
      });
    }
    if (step === 'restore') {
      if (S.password.length < 8) return go('restore', { password: 'Use at least 8 characters' });
      if (!S.backup) return go('restore', { backup: 'Choose a backup' });
      return busy(button, 'Restoring', async () => {
        const from = S.backup === 'file' ? { text: file.text } : { name: S.backup };
        const same = unchanged();
        const answer = await api('/api/setup/restore', { setup_code: S.setup_code, password: S.password, passphrase: S.passphrase || '', ...from })
          .catch(e => e);
        if (!(answer instanceof Error)) {  // restored: the server has the backup, whatever changed since
          restored = answer;
          return go('restored');
        }
        if (!same()) return LATE;
        // an encrypted backup asks for its passphrase: its field appears, with the server's words
        const asked = /passphrase/i.test(answer.message);
        if (asked) S.passphrase ??= '';
        go('restore', asked ? { passphrase: answer.message } : { backup: answer.message });
      });
    }
    enter();  // Restored: on to the app
  }

  function act(name, button, form) {
    Object.assign(S, values(form));
    if (name === 'back') go(BACK[step]);
    if (name === 'test') test(form);
    if (name === 'file') form.querySelector('[type="file"]').click();
    if (name === 'backups') {
      busy(button, 'Checking', async () => {
        const same = unchanged();
        const answer = await api('/api/setup/backups', { setup_code: S.setup_code }).catch(e => e);
        if (!same()) return LATE;
        if (answer instanceof Error) return go('code', { setup_code: answer.message });
        backups = answer.saved;
        S.backup ??= backups[0]?.name;
        go('restore');
      });
    }
  }

  // An edit takes back a passed test, and makes late any answer still coming about the old values
  async function input(form, target) {
    changes++;
    Object.assign(S, values(form));
    if (target.type === 'file') {
      const read = await chosen(target).catch(e => e);
      if (read instanceof Error) return go('restore', { backup: read.message });
      if (!read) return;
      file = read;
      S.backup = 'file';
      return go('restore', {}, '[value="file"]');
    }
    form.querySelectorAll('[data-mode]').forEach(group => { group.hidden = group.dataset.mode !== S.downloader_mode; });
    tested[step] = null;
    form.querySelector('[data-tested]')?.replaceChildren();
  }

  go('code');
}

/* ---------- Start ---------- */
async function start() {
  try {
    const session = await api('/api/session');
    if (!session.configured) setUp(session.setup);
    else if (session.logged_in) enter();
    else signIn();
  } catch (e) {
    auth('DownStream', `${LOGO}<h1 id="view-h">Can’t Reach DownStream</h1><p>${esc(e.message)}</p>${primary('Try Again')}`,
      { submit: () => location.reload() });
  }
}
start();
