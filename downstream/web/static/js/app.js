
const app = document.getElementById('app'), announcer = document.getElementById('live'), keyboard = () => app.matches('.kbd');
const NO_ANSWER = 'DownStream stopped answering. Check that it is running, then try again.';
const NOT_LOADED = 'This screen didn’t load. Try again.';
export const LATE = Symbol('late');

const SECTIONS = [['#/series', 'Series', 'series'], ['#/movies', 'Movies', 'play'], ['#/schedule', 'Schedule', 'cal'], ['#/downloads', 'Downloads', 'down',
  [['#/downloads/catchup', 'Catch-Up', 'catchup'], ['#/downloads/upgrades', 'Upgrades', 'up'], ['#/downloads/languages', 'Languages', 'lang'],
  ['#/downloads/stats', 'Stats', 'stats']]],
  ['#/services', 'Services', 'key', [['#/services/devices', 'Devices', 'chip']]], ['#/settings', 'Settings', 'gear']];
const INBOX = ['#/inbox', 'Inbox', 'tray'];
const ROUTES = [
  [/^#\/series$/, 'Series', 'series.js', 'series.css'],
  [/^#\/series\/(?<tvdb>\d+)(?:\/(?<view>episodes|setup))?$/, 'Series', 'detail.js', 'detail.css'],
  [/^#\/movies(?:\/(?<tmdb>\d+))?$/, 'Movies', 'movies.js', 'movies.css'],
  [/^#\/schedule$/, 'Schedule', 'schedule.js', 'schedule.css'],
  [/^#\/downloads(?:\/(?<view>waiting)|\/log\/(?<run>[\w-]+))?$/, 'Downloads', 'downloads.js', 'downloads.css'],
  [/^#\/downloads\/catchup$/, 'Catch-Up', 'catchup.js', 'catchup.css'],
  [/^#\/downloads\/upgrades$/, 'Upgrades', 'upgrades.js', 'upgrades.css'],
  [/^#\/downloads\/stats$/, 'Stats', 'stats.js', 'stats.css'],
  [/^#\/downloads\/languages$/, 'Languages', 'languages.js', 'languages.css'],
  [/^#\/services(?:\?(?<query>.*))?$/, 'Services', 'services.js', 'services.css'],
  [/^#\/services\/devices$/, 'Devices', 'devices.js', 'devices.css'],
  [/^#\/settings$/, 'Settings', 'settings.js', 'settings.css'],
  [/^#\/settings\/(?<part>connections)$/, 'Connections', 'settings.js', 'settings.css'],
  [/^#\/settings\/(?<part>downloads)$/, 'Downloads', 'settings.js', 'settings.css'],
  [/^#\/settings\/(?<part>automation)$/, 'Automation', 'settings.js', 'settings.css'],
  [/^#\/settings\/(?<part>maintenance)$/, 'Maintenance', 'settings.js', 'settings.css'],
  [/^#\/settings\/(?<part>account)$/, 'Account & Security', 'settings.js', 'settings.css'],
  [/^#\/settings\/quality(?:\/(?<ladder>new|\d+))?$/, 'Quality', 'quality.js', 'quality.css'],
  [/^#\/settings\/audio$/, 'Audio', 'audio.js', 'audio.css'],
  [/^#\/settings\/options$/, 'Options', 'options.js', 'options.css'],
  [/^#\/settings\/downloader(?:\/(?<view>yaml))?$/, 'Downloader', 'downloader.js', 'downloader.css'],
  [/^#\/settings\/backups$/, 'Backups', 'backups.js', 'backups.css'],
  [/^#\/settings\/notifications$/, 'Notifications', 'notifications.js', 'notifications.css'],
  [/^#\/inbox$/, 'Inbox', 'inbox.js', 'inbox.css'],
];

export const esc = v => String(v ?? '').replace(/[&<>"']/g, c => `&#${c.charCodeAt(0)};`);
export const ic = (name, cls = '') => `<svg class="ic ${cls}" aria-hidden="true"><use href="#i-${name}"/></svg>`;
export const glyph = (cls, icon) => `<span class="glyph ${cls}" aria-hidden="true">${ic(icon)}</span>`;
export const img = (src, alt = '', attrs = '') => /^(?:https?:\/\/|\/(?![/\\]))/i.test(src || '') ? `<img src="${esc(src)}" alt="${esc(alt)}"${attrs && ` ${attrs}`}>` : '';
export const epLine = (sxxeyy, title) => [sxxeyy, title && title !== 'TBA' ? title : ''].filter(Boolean).map(esc).join(' · ');
export const connected = a => `Connected · ${a.version ? a.version.split('.').slice(0, 3).join('.') : `${a.services} service${a.services === 1 ? '' : 's'}`}`;
export const activation = msg => ({ text: msg.replace(/\n(?:Open: https?:\/\/\S+|Code: \S+)$/gm, ''),
  url: (msg.match(/^Open: (https?:\/\/\S+)$/m) || [])[1], code: (msg.match(/^Code: (\S+)$/m) || [])[1] });
export const goRow = (href, label, trail = '', attrs = '') => `<a class="cell go" href="${href}" ${attrs}><span>${esc(label)}</span>
  <span class="trail">${trail}${ic('chev', 'chev')}</span></a>`;
export const badge = n => n ? `<span class="dot num" aria-hidden="true"> ${n}</span>` : '';
export const needing = (name, n) => `${name}, ${n} need${n === 1 ? 's' : ''} you`;
export const empty = (icon, title, text, action = '', bad = false) => `<div class="empty"><span class="eicon ${bad ? 'bad' : ''}">${ic(icon)}</span>
  <h2>${esc(title)}</h2>${text ? `<p>${esc(text)}</p>` : ''}${action}</div>`;
let uid = 0;
export function field(name, label, { value = '', type = 'text', err = '', note = '', attrs = '', trail = '' } = {}) {
  const id = `f${++uid}`;
  const sub = err ? `<p class="fnote bad" id="${id}n">${ic('alert')}${esc(err)}</p>` : note ? `<p class="fnote" id="${id}n">${esc(note)}</p>` : '';
  const at = `class="field" id="${id}" name="${name}" ${err ? 'aria-invalid="true"' : ''} ${sub ? `aria-describedby="${id}n"` : ''} ${attrs}`;
  const input = type === 'textarea' ? `<textarea ${at} spellcheck="false">${esc(value)}</textarea>` : `<input ${at} type="${type}" value="${esc(value)}">`;
  return `<div class="fcell"><label for="${id}">${esc(label)}</label>${trail ? `<div class="frow">${input}${trail}</div>` : input}${sub}</div>`;
}
const year = at => new Date(at).toLocaleDateString('en-AU', { year: 'numeric' });
export const day = (at, o = { day: 'numeric', month: 'short', ...(year(at) === year(Date.now()) ? {} : { year: 'numeric' }) }) =>
  new Date(at).toLocaleDateString('en-AU', o);
export const time = at => new Date(at).toLocaleTimeString('en-AU', { hour: '2-digit', minute: '2-digit', hourCycle: 'h23' });
export const when = at => day(at) === day(Date.now()) ? time(at) : day(at);
const LANGUAGES = new Intl.DisplayNames(['en'], { type: 'language' });
export const language = code => { try { return code === 'orig' ? 'Original' : LANGUAGES.of(code); } catch { return code; } };
export async function chosen(input) {
  const picked = input.files[0];
  if (!picked) return null;
  try {
    return { name: picked.name, size: picked.size, text: await picked.text() };
  } catch {
    throw new Error('This file can’t be read');
  }
}
export async function copy(text) {
  await navigator.clipboard.writeText(text);
  say('Copied');
}
const primary = (label, attrs = '') => `<button class="btn primary block lg" ${attrs}>${label}</button>`;
const LOGO = '<span class="wordmark" role="img" aria-label="DownStream"></span>';
function seat() {
  const host = [...app.querySelectorAll(':scope > dialog[open]')].at(-1) || document.body;
  if (announcer.parentNode !== host) host.append(announcer);
}
let saying;
export function say(text, from) {
  seat();
  announcer.textContent = '';
  clearTimeout(saying);
  saying = setTimeout(() => { if (!from || from.isConnected) announcer.textContent = text; }, 50);
}
export const skeleton = (rows = 3) => `<div class="group" aria-hidden="true">${
  '<div class="cell"><div><i class="sk"></i><i class="sk"></i></div><i class="sk"></i></div>'.repeat(rows)}</div>`;
export const values = form => Object.fromEntries(new FormData(form));
const off = b => b?.ariaDisabled === 'true' || b?.ariaBusy === 'true';

export async function busy(button, label, work) {
  if (off(button)) return;
  const { innerHTML, ariaLabel } = button;
  const others = [...(button.form?.querySelectorAll('button:not([aria-disabled="true"])') ?? [])].filter(b => b !== button);
  Object.assign(button, { ariaBusy: 'true', ariaLabel: label, innerHTML: '<span class="spin"></span>' });
  others.forEach(b => b.ariaDisabled = 'true');
  let late = true;
  try { late = await work() === LATE; } finally {
    if (late) {
      Object.assign(button, { ariaBusy: null, ariaLabel, innerHTML });
      others.forEach(b => b.ariaDisabled = null);
    }
  }
}

let shown = '';
const failure = (message, status) => Object.assign(new Error(message), { status });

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
  const own = r.headers.get('Content-Type')?.startsWith('text/plain') && text.trim();
  if (!r.ok) throw failure(own || `${r.status} ${r.statusText}`.trim(), r.status);
  try {
    return text ? JSON.parse(text) : null;
  } catch {
    throw failure('DownStream’s answer couldn’t be read. Reload the page, then try again.', r.status);
  }
}

export let S = null;
let asked = 0, got = 0, signed = 0;
export function state() {
  const mine = ++asked;
  return api('/api/state').then(answer => {
    if (mine < got) return;
    if (mine <= signed) answer.authentication = S.authentication;
    const hadMovies = moviesEnabled();
    S = answer;
    got = mine;
    counts();
    if (hadMovies !== moviesEnabled()) revealCurrentPlace();
  });
}
export function signIns(authentication) { if (S) S.authentication = authentication, signed = asked, counts(); }
export const svc = tag => S?.service_names[tag] || tag;

export function save(config, unit, edits, extra = {}) {
  const units = typeof unit === 'string' ? { [unit]: edits } : unit, body = { changed: Object.keys(units), base: config.versions, ...extra };
  for (const [name, changes] of Object.entries(units)) {
    const [section, tvdb] = name.split(':');
    const replace = !tvdb && section === 'defaults';
    const value = Array.isArray(changes) || replace ? changes : changes && { ...(tvdb ? config.series[tvdb] : config[section]), ...changes };
    if (tvdb) (body.series ??= {})[tvdb] = value;
    else body[section] = value;
  }
  return api('/api/ui/config', body, 'PUT');
}

const focusOn = el => {
  if (!el) return;
  if (el.matches('h1')) el.tabIndex = -1;
  el.focus({ preventScroll: true });
};
function show(update, kbd = keyboard()) {
  const changed = !!app.firstElementChild;
  for (const d of app.querySelectorAll(':scope > dialog[open]')) d.close();
  if (changed && document.startViewTransition && !kbd) document.startViewTransition(() => update(changed));
  else update(changed);
}

export function unmark(el) {
  if (!el.getAttribute('aria-invalid')) return;
  el.removeAttribute('aria-invalid');
  el.removeAttribute('aria-describedby');
  el.closest('.fcell')?.querySelector('.fnote.bad')?.remove();
}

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
    if (wrong?.type === 'password') wrong.select();
  });
}

function modal(kind, title) {
  let d = app.querySelector(`:scope > dialog.${kind}`);
  if (!d) {
    d = app.appendChild(Object.assign(document.createElement('dialog'), { className: kind }));
    d.onclose = () => {
      seat();
      if (document.activeElement === document.body) focusOn(app.querySelector('main h1'));
    };
    d.addEventListener('cancel', e => d.querySelector('[aria-busy="true"]') && e.preventDefault());
  }
  if (!d.open) d.returnValue = '';
  d.ariaLabel = title;
  return d;
}

export function sheet(title, body, { action = '', cancel = 'Cancel', submit, protect } = {}) {
  const d = modal('sheet', title);
  d.innerHTML = `<div class="grab" aria-hidden="true"></div><form novalidate><div class="bar-h"><span>${cancel
    ? `<button class="btn sm" type="button" data-close>${esc(cancel)}</button>` : ''}</span><h2 tabindex="-1">${esc(title)}</h2>
    <span>${action ? `<button class="btn sm primary">${esc(action)}</button>` : ''}</span></div>${body}</form>`;
  seat();
  const f = d.querySelector('form'), clear = () => f.querySelector('#sheet-err')?.remove();
  const dismiss = protect?.(d, f, send);
  f.onclick = e => {
    const b = e.target.closest('[data-close]');
    if (!b) return;
    e.preventDefault();
    dismiss ? dismiss() : d.close(b.value);
  };
  f.oninput = e => { unmark(e.target); clear(); };
  f.onsubmit = e => {
    e.preventDefault();
    dismiss ? dismiss('save') : send(e.submitter);
  };
  function send(b) {
    b ||= f.querySelector('.primary');
    return b && busy(b, b.textContent.trim(), async () => {
      clear();
      try {
        if (await submit?.(f) === LATE) return LATE;
      } catch (e) {
        (b.closest('.bar-h') || b).insertAdjacentHTML('afterend', `<p class="fnote bad" id="sheet-err" role="alert">${ic('alert')}${esc(e.message)}</p>`);
        focusOn(b);
        b.scrollIntoView({ block: 'center' });
        return LATE;
      }
      if (f.isConnected) d.close('ok');
    });
  }
  if (!d.open) d.showModal();
  focusOn(f.querySelector('[aria-invalid="true"]') || f.querySelector('h2'));
  return d;
}

export function confirmed(title, action, text = '', danger = true) {
  const d = modal('confirm', title);
  d.role = 'alertdialog';
  d.ariaDescription = text;
  d.innerHTML = `<h2>${esc(title)}</h2>${text ? `<p>${esc(text)}</p>` : ''}<form method="dialog">
    <button class="btn lg" autofocus>Cancel</button><button class="btn lg ${danger ? 'danger' : 'primary'}" value="yes">${esc(action)}</button></form>`;
  d.showModal();
  return new Promise(resolve => d.addEventListener('close', () => resolve(d.returnValue === 'yes'), { once: true }));
}

export function withPassword(title, action, work, before = '') {
  const ask = (value = '', err = '') => {
    const d = sheet(title, `${before}<div class="group">${field('password', 'Password', { type: 'password', value, err,
      attrs: 'autocomplete="current-password"' })}</div><div class="stack"><button class="btn primary block lg">${esc(action)}</button></div>`, {
      submit: async form => {
        const typed = form.password.value;
        try { await work(typed); } catch (e) { if (e.status !== 403) throw e; ask(typed, e.message); }
      } });
    const pw = d.querySelector('[name="password"]'), go = d.querySelector('.primary'), check = () => go.setAttribute('aria-disabled', String(!pw.value));
    pw.addEventListener('input', check);
    d.addEventListener('close', () => pw.remove(), { once: true });
    check();
    if (err) pw.select();
    return d;
  };
  return ask();
}

export const banner = (cls, icon, title, text = '', action = '') => `<div class="group callout" role="${cls === 'bad' ? 'alert' : 'status'}" tabindex="-1">
  <div class="banner">${glyph(`${cls} lg`, icon)}<div><div class="t">${title}</div>${text ? `<div class="s">${text}</div>` : ''}</div>${action || '<span></span>'}</div></div>`;
export const size = bytes => bytes < 1e6 ? `${Math.ceil(bytes / 1e3)} KB` : `${(bytes / 1e6).toFixed(1)} MB`;

let stream = null, runs = null, queue = '', retries = 0, retryT = 0;
const watchers = new Set();
export function live(fn) {
  watchers.add(fn);
  if (runs) fn(runs, queue);
  return () => watchers.delete(fn);
}
function stopStream() { clearTimeout(retryT); retryT = 0; stream?.close(); stream = null; }
function watch() {
  if (shown !== 'app' || document.hidden) return;
  stopStream();
  const mine = stream = new EventSource('/api/runs/live');
  mine.onmessage = e => {
    if (mine !== stream) return;
    let p;
    try { p = JSON.parse(e.data); } catch { return; }
    if (!Array.isArray(p)) return;
    retries = 0;
    const before = runs?.map(c => c.id).join(), was = queue;
    runs = p, queue = e.lastEventId;
    if (runs.map(c => c.id).join() !== before || queue !== was || Date.now() - askedAt > 5000) ask();
    counts();
    watchers.forEach(fn => fn(runs, queue));
  };
  const again = () => mine === stream && shown === 'app' && !document.hidden && watch();
  mine.onerror = () => {
    if (mine !== stream) return;
    mine.close();
    clearTimeout(retryT);
    if (document.hidden) return void (stream = null);
    retryT = setTimeout(() => { retryT = 0; if (mine === stream && shown === 'app' && !document.hidden) api('/api/busy').then(again, again); },
      Math.min(30000, 1000 * 2 ** retries++));
  };
}
document.addEventListener('visibilitychange', () => {
  if (shown !== 'app') return;
  if (document.hidden) return stopStream();
  retries = 0; if (!stream) watch(); ask();
});

let busyNow = null, asking = null, again = false, askedAt = 0;
export function ask() {
  askedAt = Date.now();
  if (asking) return void (again = true);
  const mine = asking = api('/api/counts').then(answer => { if (asking === mine) busyNow = answer, counts(); }, () => {})
    .finally(() => { if (asking !== mine) return; asking = null; if (again) again = false, ask(); });
}
const moviesEnabled = () => !!S?.config?.settings?.radarr_url;
function counts() {
  const b = busyNow, waits = runs?.filter(c => c.prompt || b?.approvals.some(a => a.run === c.id)).length ?? 0;
  const used = new Set(Object.values(S?.config?.series || {}).flatMap(c => [c.service, c.fallback?.title && c.fallback.service,
    ...(c.sources || []).map(x => x.service), ...Object.values(c.season_pages || {}).map(p => p.service)]));
  const need = { '#/downloads': waits + (b?.audio_questions ?? 0),
    '#/services': Object.entries(S?.authentication || {}).filter(([t, a]) => a.needs_user_action && used.has(t)).length, '#/inbox': b?.unread,
    '#/downloads/languages': b?.audio_questions };
  const plain = { '#/series': S?.series?.length, '#/downloads': b && b.running + b.queued };
  for (const link of app.querySelectorAll(':is(.side, .tabbar, .mbar) a')) {
    link.querySelector('.dot, .n')?.remove();
    const href = link.getAttribute('href'), name = link.textContent.trim(), w = need[href];
    link.hidden = href === '#/movies' && !moviesEnabled();
    const n = !w && link.closest('.side') && plain[href];
    if (w || n) link.setAttribute('aria-label', w ? href === INBOX[0] ? `${name}, ${w} unread` : needing(name, w) : `${name}, ${n}`);
    else link.removeAttribute('aria-label');
    link.insertAdjacentHTML('beforeend', w ? badge(w) : n ? `<span class="n num" aria-hidden="true"> ${n}</span>` : '');
  }
}

let syncing = false, synced = false, syncPosting = false, syncTimer = 0, syncSeq = 0, syncPollTimer = 0;
export let syncErr = '';
export const isSyncing = () => syncing;
const syncListeners = new Set();
export function onSync(fn) { syncListeners.add(fn); return () => syncListeners.delete(fn); }
const syncMarkup = (sm = '') => {
  const st = syncing ? 'busy' : synced ? 'done' : 'idle', on = s => s === st ? 'on' : '';
  return `<button class="btn ${sm} sync" type="button" data-sync ${syncing ? 'aria-disabled="true"' : ''}><span class="swap" aria-hidden="true">${ic('sync', on('idle'))
  }<span data-st="busy" class="${on('busy')}"><span class="spin"></span></span>${ic('check', on('done'))}</span><span class="swap lbl"><span data-st="idle" class="${
    on('idle')}">Sync Now</span><span data-st="busy" class="${on('busy')}">Syncing</span><span data-st="done" class="${on('done')}">Synced</span></span></button>`;
};
function paintSync() {
  const st = syncing ? 'busy' : synced ? 'done' : 'idle';
  for (const b of app.querySelectorAll('[data-sync]')) {
    syncing ? b.setAttribute('aria-disabled', 'true') : b.removeAttribute('aria-disabled');
    const icons = b.querySelector('.swap:not(.lbl)')?.children;
    if (icons?.length === 3) ['idle', 'busy', 'done'].forEach((s, i) => icons[i].classList.toggle('on', s === st));
    for (const el of b.querySelectorAll('.lbl [data-st]')) el.classList.toggle('on', el.dataset.st === st);
  }
  syncListeners.forEach(fn => fn({ syncing, synced, err: syncErr }));
}
export function applySyncLog(log, seq = syncSeq) {
  if (seq < syncSeq || syncPosting || syncing === !!log.running) return;
  if (syncing) {
    synced = true;
    say('Synced');
    clearTimeout(syncTimer);
    syncTimer = setTimeout(() => { synced = false; paintSync(); }, 2000);
  }
  syncing = !!log.running;
  if (syncing) syncErr = '';
  paintSync();
}
export function checkSync() {
  const mine = ++syncSeq;
  return api('/api/log').then(log => { if (shown === 'app') applySyncLog(log, mine); }, () => {});
}
async function triggerSync() {
  if (syncPosting || syncing) return;
  const visit = turn;
  syncErr = '', syncPosting = syncing = true, synced = false;
  clearTimeout(syncTimer);
  paintSync();
  const error = await api('/api/sync', {}).then(() => null, e => e.status === 409 ? null : e);
  if (shown !== 'app') {
    syncPosting = false, syncing = false;
    return;
  }
  syncPosting = false;
  syncing = !error;
  const mine = ++syncSeq;
  const log = await api('/api/log').catch(() => null);
  if (shown !== 'app') return;
  if (log) applySyncLog(log, mine);
  if (!syncing && error && visit === turn) syncErr = error.message;
  paintSync();
  if (visit === turn) {
    if (syncing) say('Syncing');
    else if (error) say(error.message);
  }
}

export let turn = 0;
let leave = () => {}, place = '', guarded = null, onReset = null;
if (!window.navigation) {
  let index = -1;
  function mark() {
    const s = history.state;
    if (s?.index != null) index = s.index;
    else history.replaceState({ ...s, index: ++index }, '');
  }
  mark();
  addEventListener('popstate', mark);
  addEventListener('hashchange', mark);
}
export const guard = (fn, reset = null) => { guarded = fn; onReset = reset; };
export const redraw = () => shown === 'app' && route();

function shell(hash) {
  const within = ([h]) => hash === h || hash.startsWith(`${h}/`) || hash.startsWith(`${h}?`), tab = [...SECTIONS, INBOX].find(within), here = tab?.[3]?.find(within) || tab;
  const link = (place, at) => `<a href="${place[0]}" ${place === at ? 'aria-current="page"' : ''}>${ic(place[2])}<span>${place[1]}</span></a>`;
  const side = [...SECTIONS, INBOX].map(s => link(s, here) + (s[3] ? `<div class="kids" role="group" aria-label="${s[1]}">${
    s[3].map(k => link(k, here)).join('')}</div>` : '')).join('');
  const tabs = SECTIONS.map(s => link(s, tab)).join('');
  return `<nav class="side material" aria-label="DownStream"><div class="brand" aria-hidden="true">${LOGO}</div>${side}
    <div class="side-foot">${syncMarkup('block')}</div></nav><div class="scroll"><header class="mbar narrow-only"><span class="mbrand" aria-hidden="true">${LOGO}</span>
    <span class="acts"><a class="icon-btn" href="${INBOX[0]}" ${tab === INBOX ? 'aria-current="page"' : ''}>${ic(INBOX[2])}<span class="sr">Inbox</span></a>
    ${syncMarkup('sm')}</span></header><main class="main" id="main"></main></div><nav class="tabbar material" aria-label="DownStream">${tabs}</nav>`;
}

function revealCurrentPlace() {
  const side = app.querySelector('.side'), current = side?.querySelector('[aria-current]');
  if (!current?.offsetHeight) return;
  const top = side.getBoundingClientRect().top + side.clientTop, bottom = top + side.clientHeight;
  const box = current.getBoundingClientRect();
  if (box.top < top) side.scrollTop -= Math.ceil(top - box.top);
  else if (box.bottom > bottom) side.scrollTop += Math.ceil(box.bottom - bottom);
}
addEventListener('resize', revealCurrentPlace);

export function paint(root, html) {
  const focused = root.contains(document.activeElement);
  root.innerHTML = html;
  if (focused) focusOn(root.querySelector('h1'));
}
export const failed = (label, title, message) => `<div class="titlebar"><h1 class="large" id="view-h">${esc(label)}</h1></div>${empty('alert', title, message,
  `<button class="btn primary" type="button" data-reload>Try Again</button>${label === 'Settings'
    ? '<button class="btn" type="button" data-signout>Sign Out</button>' : ''}`, true)}`;

const actions = ['actions.css'];
const DEPS = { 'movies.css': ['series.css', 'detail.css'], 'detail.css': actions, 'downloads.css': actions,
  'catchup.css': actions, 'languages.css': actions, 'upgrades.css': actions }, stylesheets = new Map();
const styleNames = n => n ? [...(DEPS[n] || []), n] : [];
function loadStyle(name) {
  if (!stylesheets.has(name)) {
    const link = Object.assign(document.createElement('link'), { rel: 'stylesheet', media: 'not all', href: import.meta.resolve(`/css/${name}`) });
    link.ready = new Promise((res, rej) => {
      link.onload = res;
      link.onerror = () => { stylesheets.delete(name); link.remove(); rej(new Error(`${name} did not load`)); };
    });
    stylesheets.set(name, link);
    document.head.append(link);
  }
  return stylesheets.get(name).ready;
}
const styles = n => { const l = styleNames(n); return l.length ? Promise.all(l.map(loadStyle)) : null; };
const wear = n => { const on = new Set(styleNames(n)); stylesheets.forEach((l, k) => { l.media = on.has(k) ? 'all' : 'not all'; }); };

async function route(kbd = keyboard()) {
  const found = ROUTES.find(([pattern]) => pattern.test(location.hash));
  if (!found) {
    history.replaceState(history.state, '', '#/series');
    return route(kbd);
  }
  const [pattern, label, file, style] = found, hash = location.hash, match = hash.match(pattern), mine = ++turn;
  syncErr = '';
  ask();
  checkSync();
  let screen, worn = style;
  try {
    [screen] = await Promise.all([import(`./${file}`), styles(style)]);
  } catch {
    const session = await api('/api/session').catch(e => ({ error: e.message }));
    if (mine !== turn || shown !== 'app') return;
    if (session.logged_in === false) return signIn();
    worn = null;
    screen = { render: root => { root.innerHTML = failed(label, `Can’t Load ${label}`, session.error || NOT_LOADED); } };
  }
  if (mine !== turn || shown !== 'app') return;
  leave?.();  // before show() closes dialogs
  leave = null;
  show(changed => {
    if (mine !== turn) return;
    place = hash;
    wear(worn);
    const sideTop = app.querySelector('.side')?.scrollTop ?? 0;
    app.innerHTML = shell(hash);
    counts();
    app.querySelector('.side').scrollTop = sideTop;
    revealCurrentPlace();
    document.title = `${label} – DownStream`;
    const main = app.querySelector('main');
    try {
      leave = screen.render(main, match.groups || {}) || (() => {});
    } catch {
      leave = () => {};
      main.innerHTML = failed(label, `Can’t Load ${label}`, NOT_LOADED);
    }
    if (changed) focusOn(main.querySelector('h1'));
    if (!asked) state().catch(() => {});
  }, kbd);
}

function enter() {
  shown = 'app';
  navigator.serviceWorker?.register('/sw.js', { updateViaCache: 'none' }).catch(() => {});
  if (!stream && !document.hidden) watch();
  clearInterval(syncPollTimer);
  syncPollTimer = setInterval(() => shown === 'app' && syncing && checkSync(), 3000);
  route();
}

async function signOut(button) {
  const mine = turn;
  await busy(button, 'Signing out', async () => {
    const sub = await navigator.serviceWorker?.getRegistration()?.then(r => r?.pushManager?.getSubscription()).catch(() => null);
    let note;
    try {
      await api('/api/logout', sub ? { endpoint: sub.endpoint } : {});
    } catch (e) {
      if (e.status !== 503) {
        if (mine !== turn) return LATE;
        leave?.();
        leave = () => {};
        const main = app.querySelector('main');
        main.innerHTML = failed('Settings', 'Can’t Sign Out', e.message);
        return focusOn(main.querySelector('h1'));
      }
      note = e.message;
    }
    await sub?.unsubscribe().catch(() => {});
    signIn('', '', note);
  });
}

addEventListener('keydown', () => app.classList.add('kbd'), true);
addEventListener('pointerdown', () => app.classList.remove('kbd'), true);
for (const type of ['pointerdown', 'pointerup', 'pointercancel']) app.addEventListener(type, e => {
  if (e.pointerType === 'touch' && e.isPrimary) e.target.closest('.tile')?.classList.toggle('pressed', type === 'pointerdown');
});
app.addEventListener('click', e => {
  if (!off(e.target.closest('button, a'))) return;
  e.preventDefault();
  e.stopImmediatePropagation();
}, true);
app.addEventListener('click', e => {
  const button = e.target.closest('[data-reload], [data-signout], [data-sync]');
  if (button?.hasAttribute('data-reload')) location.reload();
  else if (button?.hasAttribute('data-sync')) { if (!off(button)) triggerSync(); }
  else if (button && !off(button)) signOut(button);
});
addEventListener('hashchange', async () => {
  if (shown !== 'app') return;
  const mine = ++turn, kbd = keyboard(), check = app.querySelector('dialog[open]')?.leave || guarded;
  if (check) {
    const ok = await check(location.hash);
    if (mine !== turn || shown !== 'app') return;
    if (ok === false) history.replaceState(history.state, '', place);
    if (ok === LATE || location.hash === place && leave) return;
  }
  route(kbd);
});

function signIn(err = '', password = '', note) {
  shown = 'signin';
  place = '';
  turn++;
  onReset?.();
  syncing = synced = syncPosting = false, syncErr = '';
  clearTimeout(syncTimer);
  leave?.();
  leave = () => {};
  stopStream();
  retries = 0;
  runs = busyNow = asking = null;
  clearInterval(syncPollTimer);
  watchers.clear();
  auth('Sign In', `<h1 id="view-h">${LOGO}</h1>${field('password', 'Password',
    { type: 'password', value: password, err, note, attrs: 'autocomplete="current-password"' })}${primary('Sign In')}`, {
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

async function start() {
  try {
    const session = await api('/api/session');
    if (!session.configured) {
      shown = 'setup';
      const { setUp } = await import('./setup.js');
      setUp(session.setup, { auth, enter, primary, LOGO });
    } else if (session.logged_in) enter();
    else signIn();
  } catch (e) {
    auth('DownStream', `${LOGO}<h1 id="view-h">Can’t Reach DownStream</h1><p>${esc(e.message)}</p>${primary('Try Again')}`,
      { submit: () => location.reload() });
  }
}
start();
