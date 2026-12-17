import actionsCss from '../css/actions.css?url';
import audioCss from '../css/audio.css?url';
import backupsCss from '../css/backups.css?url';
import catchupCss from '../css/catchup.css?url';
import detailCss from '../css/detail.css?url';
import devicesCss from '../css/devices.css?url';
import downloaderCss from '../css/downloader.css?url';
import downloadsCss from '../css/downloads.css?url';
import inboxCss from '../css/inbox.css?url';
import languagesCss from '../css/languages.css?url';
import moviesCss from '../css/movies.css?url';
import notificationsCss from '../css/notifications.css?url';
import optionsCss from '../css/options.css?url';
import qualityCss from '../css/quality.css?url';
import scheduleCss from '../css/schedule.css?url';
import seriesCss from '../css/series.css?url';
import servicesCss from '../css/services.css?url';
import settingsCss from '../css/settings.css?url';
import statsCss from '../css/stats.css?url';
import upgradesCss from '../css/upgrades.css?url';

const STYLE_URLS = {
  'actions.css': actionsCss,
  'audio.css': audioCss,
  'backups.css': backupsCss,
  'catchup.css': catchupCss,
  'detail.css': detailCss,
  'devices.css': devicesCss,
  'downloader.css': downloaderCss,
  'downloads.css': downloadsCss,
  'inbox.css': inboxCss,
  'languages.css': languagesCss,
  'movies.css': moviesCss,
  'notifications.css': notificationsCss,
  'options.css': optionsCss,
  'quality.css': qualityCss,
  'schedule.css': scheduleCss,
  'series.css': seriesCss,
  'services.css': servicesCss,
  'settings.css': settingsCss,
  'stats.css': statsCss,
  'upgrades.css': upgradesCss,
};
const SCREEN_LOADERS = {
  'series.js': () => import('./series.js'),
  'detail.js': () => import('./detail.js'),
  'movies.js': () => import('./movies.js'),
  'schedule.js': () => import('./schedule.js'),
  'downloads.js': () => import('./downloads.js'),
  'catchup.js': () => import('./catchup.js'),
  'upgrades.js': () => import('./upgrades.js'),
  'stats.js': () => import('./stats.js'),
  'languages.js': () => import('./languages.js'),
  'services.js': () => import('./services.js'),
  'devices.js': () => import('./devices.js'),
  'settings.js': () => import('./settings.js'),
  'quality.js': () => import('./quality.js'),
  'audio.js': () => import('./audio.js'),
  'options.js': () => import('./options.js'),
  'downloader.js': () => import('./downloader.js'),
  'backups.js': () => import('./backups.js'),
  'notifications.js': () => import('./notifications.js'),
  'inbox.js': () => import('./inbox.js'),
};

const app = document.getElementById('app'), announcer = document.getElementById('live'), keyboard = () => !pointer;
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
  [/^#\/settings(?:\/(?<part>connections|downloads|automation|availability|maintenance|account))?$/, 'Settings', 'settings.js', 'settings.css'],
  [/^#\/settings\/quality(?:\/(?<ladder>new|\d+))?$/, 'Quality', 'quality.js', 'quality.css'],
  [/^#\/settings\/(?<profiles>profiles)(?:\/(?<ladder>\d+)|\/new\/(?<preset>[^\/]+))?$/, 'Download Profiles', 'quality.js', 'quality.css'],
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
const primary = label => `<button class="btn primary block lg">${label}</button>`;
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

export let S = null, cache = {};
let asked = 0, got = 0, signed = 0, savedAt = 0, movies = false;
export function state() {
  const mine = ++asked;
  return api('/api/state').then(answer => {
    if (mine < got) return;
    if (mine <= signed) answer.authentication = S.authentication;
    if (mine <= cache.savedAt) answer.config = cache.config;
    S = answer;
    got = mine;
    nav(mine > savedAt ? !!S.config?.settings?.radarr_url : movies);
  });
}
export function signIns(authentication) { if (S) S.authentication = authentication, signed = asked, nav(); }
export const svc = tag => S?.service_names[tag] || tag;
export function save(config, unit, edits, extra = {}) {
  const session = cache, units = typeof unit === 'string' ? { [unit]: edits } : unit, body = { changed: Object.keys(units), base: config.versions, ...extra };
  for (const [name, changes] of Object.entries(units)) {
    const [section, tvdb] = name.split(':');
    const replace = !tvdb && section === 'defaults';
    const value = Array.isArray(changes) || replace ? changes : changes && { ...(tvdb ? config.series[tvdb] : config[section]), ...changes };
    if (tvdb) (body.series ??= {})[tvdb] = value;
    else body[section] = value;
  }
  return api('/api/ui/config', body, 'PUT').then(config => {
    session.savedAt = asked;
    session.config = config;
    const last = session.settings;
    if (last) session.settings = { ...last, saved: { ...last.saved, config } };
    return config;
  });
}

export const afterPaint = () => new Promise(resolve => requestAnimationFrame(() => setTimeout(resolve)));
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
    d = app.appendChild(document.createElement('dialog'));
    d.className = kind;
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
  d.innerHTML = `<div class="grab"></div><form novalidate><div class="bar-h"><span>${cancel
    ? `<button class="btn sm" type="button" data-close>${esc(cancel)}</button>` : ''}</span><h2 tabindex="-1">${esc(title)}</h2>
    <span>${action ? `<button class="btn sm primary">${esc(action)}</button>` : ''}</span></div>${body}</form>`;
  seat();
  import('./drag.js').then(m => m?.drag?.(d), () => showStaleBanner());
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
    nav();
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
  const mine = asking = api('/api/counts').then(answer => { if (asking === mine) busyNow = answer, nav(); }, () => {})
    .finally(() => { if (asking !== mine) return; asking = null; if (again) again = false, ask(); });
}
export function nav(next = movies, { saved } = {}) {
  if (saved) savedAt = asked;
  const b = busyNow, waits = runs?.filter(c => c.prompt || b?.approvals.some(a => a.run === c.id)).length ?? 0;
  const used = new Set(Object.values(S?.config?.series || {}).flatMap(c => [c.service, c.fallback?.title && c.fallback.service,
    ...(c.sources || []).map(x => x.service), ...Object.values(c.season_pages || {}).map(p => p.service)]));
  const need = { '#/downloads': waits + (b?.audio_questions ?? 0),
    '#/services': Object.entries(S?.authentication || {}).filter(([t, a]) => a.needs_user_action && used.has(t)).length, '#/inbox': b?.unread,
    '#/downloads/languages': b?.audio_questions };
  const plain = { '#/series': S?.series?.length, '#/downloads': b && b.running + b.queued };
  for (const link of app.querySelectorAll(navLinks)) {
    const href = link.hash, name = link.querySelector('span').textContent, w = need[href], n = !w && link.closest('.side') && plain[href];
    const hidden = href === '#/movies' && !next, label = w ? href === INBOX[0] ? `${name}, ${w} unread` : needing(name, w) : n ? `${name}, ${n}` : null;
    if (link.hidden !== hidden) link.hidden = hidden;
    if (link.ariaLabel === label) continue;
    link.ariaLabel = label;
    link.querySelector('.dot, .n')?.remove();
    link.insertAdjacentHTML('beforeend', w ? badge(w) : n ? `<span class="n num" aria-hidden="true"> ${n}</span>` : '');
  }
  if (next !== movies) revealCurrentPlace();
  movies = next;
}
let checking, syncing = false, synced = false, syncPosting = false, syncTimer = 0, syncSeq = 0, syncPollTimer = 0;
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

function applySyncLog(log, seq) {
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
  if (checking) return checking;
  const mine = ++syncSeq;
  return checking = api('/api/log').then(log => { if (shown === 'app') applySyncLog(log, mine); }, () => {})
    .finally(() => { if (mine === syncSeq) checking = null; });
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
  checking = null;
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
let nextTurn = 0, mountedTurn = 0, navSeq = 0;
const bumpTurn = () => (turn = ++nextTurn);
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
const navLinks = ':is(.side, .tabbar, .mbar) a';
function shell(hash) {
  const old = app.querySelector('main.main');
  if (old) {
    old.replaceWith(Object.assign(document.createElement('main'), { id: 'main', className: 'main' }));
    app.querySelector('.scroll').scrollTop = 0;
    app.querySelectorAll(':scope > dialog').forEach(d => d.remove());
  } else app.innerHTML = layout();
  const within = ([h]) => hash === h || hash.startsWith(`${h}/`) || hash.startsWith(`${h}?`), tab = [...SECTIONS, INBOX].find(within), here = tab?.[3]?.find(within) || tab;
  for (const a of app.querySelectorAll(navLinks)) {
    const current = a.hash === (a.closest('.side') ? here : tab)?.[0] ? 'page' : null;
    if (a.ariaCurrent !== current) a.ariaCurrent = current;
  }
  if (!old) nav();
  revealCurrentPlace();
}

function layout() {
  const link = ([href, name, icon]) => `<a href="${href}">${ic(icon)}<span>${name}</span></a>`;
  const side = [...SECTIONS, INBOX].map(s => link(s) + (s[3] ? `<div class="kids" role="group" aria-label="${s[1]}">${
    s[3].map(link).join('')}</div>` : '')).join('');
  const tabs = SECTIONS.map(link).join('');
  return `<nav class="side material" aria-label="DownStream"><div class="brand" aria-hidden="true">${LOGO}</div>${side}
    <div class="side-foot">${syncMarkup('block')}</div></nav><div class="scroll"><header class="mbar narrow-only"><span class="mbrand" aria-hidden="true">${LOGO}</span>
    <span class="acts"><a class="icon-btn" href="${INBOX[0]}">${ic(INBOX[2])}<span class="sr">Inbox</span></a>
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
const screens = new Map(), actions = ['actions.css'];
const DEPS = { 'movies.css': ['series.css', 'detail.css'], 'detail.css': actions, 'downloads.css': actions,
  'catchup.css': actions, 'languages.css': actions, 'upgrades.css': actions }, stylesheets = new Map();
const styleNames = n => n ? [...(DEPS[n] || []), n] : [];
let staleDismissedNav = 0;
function dismissStaleBanner(userDismissed = false) {
  if (userDismissed) staleDismissedNav = navSeq;
  app?.querySelector('[data-stale-banner]')?.remove();
}
function showStaleBanner(message = 'DownStream was updated. Save any changes, then reload to load the latest files.') {
  dismissStaleBanner();
  const host = [...(app?.querySelectorAll(':scope > dialog[open]') ?? [])].at(-1) || app?.querySelector('.scroll');
  if (!host) return false;
  const wrap = document.createElement('div');
  wrap.className = 'stale-host';
  wrap.dataset.staleBanner = '';
  wrap.innerHTML = banner(
    'bad',
    'alert',
    'Update Available',
    esc(message),
    '<span class="acts"><button class="btn sm" type="button" data-dismiss-stale>Dismiss</button><button class="btn sm primary" type="button" data-reload>Reload</button></span>',
  );
  if (host.matches('dialog')) host.prepend(wrap);
  else host.insertBefore(wrap, host.querySelector('main'));
  say(`Update Available. ${message}`);
  return true;
}
function loadStyle(name) {
  if (!stylesheets.has(name)) {
    const href = STYLE_URLS[name];
    if (!href) return Promise.reject(new Error(`Unknown stylesheet ${name}`));
    const link = Object.assign(document.createElement('link'), { rel: 'stylesheet', media: 'not all', href });
    link.ready = new Promise((res, rej) => {
      link.onload = res;
      link.onerror = () => { stylesheets.delete(name); link.remove(); rej(new Error(`${name} did not load`)); };
    });
    stylesheets.set(name, link);
    document.head.append(link);
  }
  return stylesheets.get(name).ready;
}
const styles = n => Promise.all(styleNames(n).map(loadStyle));
const wear = n => { const on = new Set(styleNames(n)); stylesheets.forEach((l, k) => { if (on.has(k) !== (l.media === 'all')) l.media = on.has(k) ? 'all' : 'not all'; }); };
async function route(kbd = keyboard()) {
  const found = ROUTES.find(([pattern]) => pattern.test(location.hash));
  if (!found) {
    history.replaceState(history.state, '', '#/series');
    return route(kbd);
  }
  const [pattern, label, file, style] = found, hash = location.hash, match = hash.match(pattern), myNav = ++navSeq, mine = bumpTurn();
  syncErr = '';
  const badges = () => { if (myNav === navSeq) { ask(); if (file !== 'downloads.js') checkSync(); } };
  if (screens.has(file)) afterPaint().then(badges);
  else badges();
  let screen = screens.get(file), worn = style;
  if (!screen) try {
    [screen] = await Promise.all([SCREEN_LOADERS[file](), styles(style)]);
    if (!screen?.render) throw new Error(`${file} did not load`);
    screens.set(file, screen);
  } catch {
    const session = await api('/api/session').catch(e => ({ error: e.message }));
    if (myNav !== navSeq || shown !== 'app') return;
    if (session.logged_in === false) return signIn();
    const mounted = place && app.querySelector('main')?.childElementCount > 0;
    if (mounted) {
      turn = mountedTurn;
      if (staleDismissedNav !== myNav) {
        showStaleBanner(session.error || `Can’t load ${label}. Save any changes, then reload the page.`);
      }
      if (location.hash !== place) history.replaceState(history.state, '', place);
      return;
    }
    worn = null;
    screen = { render: root => { root.innerHTML = failed(label, `Can’t Load ${label}`, session.error || NOT_LOADED); } };
  }
  if (myNav !== navSeq || shown !== 'app') return;
  dismissStaleBanner();
  leave?.();  // before show() closes dialogs
  leave = null;
  show(changed => {
    if (myNav !== navSeq) return;
    mountedTurn = turn = mine;
    place = hash;
    shell(hash);
    wear(worn);
    document.title = `${label} – DownStream`;
    const main = app.querySelector('main');
    try {
      leave = screen.render(main, match.groups || {}) || (() => {});
    } catch {
      leave = () => {};
      main.innerHTML = failed(label, `Can’t Load ${label}`, NOT_LOADED);
    }
    if (changed) focusOn(main.querySelector('h1'));
    if (!S && asked === got) state().catch(() => {});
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
let pointer = false;
if (app) {
  addEventListener('keydown', () => { pointer = false; app.classList.add('kbd'); }, true);
  addEventListener('pointerdown', () => { pointer = true; app.classList.remove('kbd'); }, true);
  for (const type of ['pointerdown', 'pointerup', 'pointercancel']) app.addEventListener(type, e => {
    if (e.pointerType === 'touch' && e.isPrimary) e.target.closest('.tile')?.classList.toggle('pressed', type === 'pointerdown');
  });
  app.addEventListener('click', e => {
    if (!off(e.target.closest('button, a'))) return;
    e.preventDefault();
    e.stopImmediatePropagation();
  }, true);
  app.addEventListener('click', e => {
    const button = e.target.closest('[data-reload], [data-dismiss-stale], [data-signout], [data-sync]');
    if (button?.hasAttribute('data-dismiss-stale')) dismissStaleBanner(true);
    else if (button?.hasAttribute('data-reload')) location.reload();
    else if (button?.hasAttribute('data-sync')) { if (!off(button)) triggerSync(); }
    else if (button && !off(button)) signOut(button);
  });
  addEventListener('vite:preloadError', e => {
    e.preventDefault();
    showStaleBanner();
  });
}
addEventListener('hashchange', async () => {
  if (shown !== 'app') return;
  const myNav = ++navSeq, kbd = keyboard(), check = app.querySelector('dialog[open]')?.leave || guarded;
  if (check) {
    const ok = await check(location.hash);
    if (myNav !== navSeq || shown !== 'app') return;
    if (ok === false) history.replaceState(history.state, '', place);
    if (ok === LATE || location.hash === place && leave) return;
  }
  route(kbd);
});
function signIn(err = '', password = '', note) {
  shown = 'signin';
  place = '';
  navSeq++;
  mountedTurn = bumpTurn();
  onReset?.();
  syncing = synced = syncPosting = false, syncErr = '';
  clearTimeout(syncTimer);
  leave?.();
  leave = () => {};
  stopStream();
  retries = 0;
  S = runs = busyNow = asking = checking = null;
  cache = {};
  syncSeq++;
  got = ++asked;
  movies = false;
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

export async function start() {
  try {
    const session = await api('/api/session');
    if (!session.configured) {
      shown = 'setup';
      const mod = await import('./setup.js');
      if (!mod?.setUp) throw new Error(NOT_LOADED);
      mod.setUp(session.setup, { auth, enter, primary, LOGO });
    } else if (session.logged_in) enter();
    else signIn();
  } catch (e) {
    auth('DownStream', `${LOGO}<h1 id="view-h">Can’t Reach DownStream</h1><p>${esc(e.message)}</p>${primary('Try Again')}`,
      { submit: () => location.reload() });
  }
}
