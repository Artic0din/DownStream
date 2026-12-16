// Settings: the connections to Sonarr, Radarr and Downloader and the folders each sees, the account, and backups
import { LATE, api, busy, chosen, confirmed, connected, copy, day, esc, failed, field, glyph, goRow, guard, ic, language, nav, paint, save, say, sheet, skeleton, unmark, values,
  when, withPassword } from 'app';

const KEYS = ['sonarr_api_key', 'radarr_api_key', 'downloader_api_key', 'tmdb_api_key'];
const BOOLS = ['release_learn', 'download_window_bursts', 'download_only', 'debug'];
const NUMS = ['sync_every_hours', 'auto_days', 'burst_every_seconds', 'burst_minutes', 'late_warning_hours', 'downloads_at_once',
  'min_free_gb', 'leftovers_days', 'history_days', 'history_keep'];
const TESTED = { sonarr: ['sonarr_url', 'sonarr_api_key'], radarr: ['radarr_url', 'radarr_api_key'], downloader: ['downloader_mode', 'downloader_url', 'downloader_api_key', 'downloader_command'] };
const TEST_URL = { sonarr: '/api/sonarr/test', radarr: '/api/radarr/test', downloader: '/api/downloader/test' };
const MASK = '••••••••••';
const password = (label = 'Password') => field('password', label, { type: 'password', attrs: 'autocomplete="current-password"' });
const title = '<div class="titlebar"><h1 class="large" id="view-h" tabindex="-1">Settings</h1></div>';
const sec = (id, name, extra = '') => `<div class="sec"><h2 ${id ? `id="${id}"` : ''}>${name}</h2>${extra}</div>`;
const row = (act, label, trail = '') => `<button class="cell go" type="button" data-act="${act}"><span>${label}</span>
  <span class="trail">${trail}${ic('chev', 'chev')}</span></button>`;
// The fields of one way to run Downloader, shown and saved only while it is chosen
const MODES = { remote: ['downloader_url', 'downloader_api_key', 'downloader_downloads'], local: ['downloader_command'] };
const passed = a => `<span class="status ok">${glyph('ok', 'check')}${esc(connected(a))}</span>`;

const RECHECKS = '/api/availability/rechecks';
const LIBRARIES = [
  ['movies', 'Movies', 'movies_recheck_days', 'movies_recheck_mode', 'movies_recheck_scope', 'movies_recheck_services'],
  ['tv', 'TV Shows', 'tv_recheck_days', 'tv_recheck_mode', 'tv_recheck_scope', 'tv_recheck_services'],
];
const lists = ['service_priority', ...LIBRARIES.map(l => l[5])];
NUMS.push(...LIBRARIES.map(l => l[2]));
const PARTS = [['connections', 'Connections'], ['downloads', 'Downloads'], ['profiles', 'Download Profiles'], ['automation', 'Automation'],
  ['availability', 'Availability'], ['maintenance', 'Maintenance'], ['account', 'Account & Security']];

function modes(form) {
  if (!form.downloader_mode) return;
  for (const [mode, names] of Object.entries(MODES)) names.forEach(name => { form[name].closest('.fcell').hidden = form.downloader_mode.value !== mode; });
}

const prioOf = v => Array.isArray(v) ? v.filter(Boolean) : String(v || '').split(',').filter(Boolean);

function edits(form, C) {
  const v = values(form), hidden = MODES[v.downloader_mode === 'local' ? 'remote' : 'local'], out = {};
  for (const [k, x] of Object.entries(v)) {
    if (hidden.includes(k) || BOOLS.includes(k)) continue;
    if (lists.includes(k)) { const next = prioOf(x); if (next.join() !== prioOf(C[k]).join()) out[k] = next; }
    else if (KEYS.includes(k)) { if (x && x !== C[k]) out[k] = x; }  // C holds a key only while a save sends it
    else if (NUMS.includes(k)) { const n = Number(x); if (x !== '' && n !== Number(C[k] ?? 0)) out[k] = n; }
    else if (x !== String(C[k] ?? '')) out[k] = x;
  }
  for (const k of BOOLS) {
    const el = form.elements[k];
    if (el && el.checked !== !!C[k]) out[k] = el.checked;
  }
  return out;
}

// Each service's worker as chosen in the form, and those that differ from cfg as the service_defaults they save
const picks = form => Object.fromEntries([...form.querySelectorAll('[data-svc-worker]')].map(el => [el.dataset.svcWorker, el.value]));
function workerRoutes(chosen, cfg) {
  const out = {}, curMap = cfg.service_defaults || {};
  for (const [tag, val] of Object.entries(chosen)) {
    if (val === (curMap[tag]?.worker || '')) continue;
    const { worker: _, ...rest } = curMap[tag] || {};
    out[tag] = val ? { ...rest, worker: val } : { options: {}, service_options: {}, ...rest };
  }
  return out;
}
const units = (fields, routes) => ({ ...(Object.keys(fields).length ? { settings: fields } : {}),
  ...(Object.keys(routes).length ? { service_defaults: routes } : {}) });

// A sheet's action stays off until each password in it is typed, and what else it needs: every refused try counts toward the lockout
function needs(d, ready = () => true) {
  const form = d.querySelector('form'), go = form.querySelector('.primary');
  const check = () => go.setAttribute('aria-disabled', String(!ready() || [...form.querySelectorAll('[type="password"]')].some(f => !f.value)));
  form.addEventListener('input', check);
  check();
  return check;
}

// Edits not yet saved outlive a visit to another screen of Settings: what was typed, its refusal, the config it was typed over
const SECTION = /^#\/settings(\/|$)/;
let draft = null, shown = null, prompt = null, leaving = null, era = 0;  // shown: reads the draft from the Settings form while it is on screen
// A refused save's draft under the edits made since, which win; era: a sign-in's, so a save of one signed out since is forgotten
const over = (d, k) => k ? { ...d, fields: { ...d.fields, ...k.fields }, routes: { ...d.routes, ...k.routes } } : d;
// What of a draft the place drawn in form holds (at = true), or the other places do; a refusal not about one field goes with the place shown
const split = (d, form, at) => d && { ...d, fields: Object.fromEntries(Object.entries(d.fields).filter(([n]) => !!form.elements[n] === at)),
  routes: !!form.querySelector('[data-svc-worker]') === at ? d.routes : {}, fieldErrors: (d.fieldErrors || []).filter(([n]) => (!n || !!form.elements[n]) === at) };
const held = d => !!d && Object.keys({ ...d.fields, ...d.routes }).length > 0;
const pending = () => { const d = shown ? shown() : draft; return held(d) ? d : null; };

let saveOrder = 0, lastRadarrSave = 0;
async function saveSettings(before, changes, extra) {
  const mine = era, order = ++saveOrder;
  const config = await save(before, changes, undefined, extra);
  if (mine === era && changes.settings?.radarr_url !== undefined && order > lastRadarrSave) {
    lastRadarrSave = order;
    nav(!!config.settings?.radarr_url, { saved: true });
  }
  return config;
}

addEventListener('beforeunload', e => { if (pending()) e.preventDefault(); });
guard(async to => {
  while (leaving) await leaving;  // the prompt's Save on its way is answered first: a Discard asked after it can't be outrun by it
  if (prompt?.s.open) prompt.s.close();
  prompt = null;
  const d = pending();
  if (!d || SECTION.test(to)) return true;
  const pw = 'proxy_auth_header' in d.fields || 'proxy_auth_from' in d.fields;
  const s = sheet('Save Changes to Settings?', `${pw ? `<div class="group">${password()}</div>` : ''}<div class="stack">
    <button class="btn primary block lg">Save Changes</button>
    <button class="btn danger block lg" type="button" data-close value="discard">Discard Changes</button>
    <button class="btn block lg" type="button" data-close>Continue Editing</button></div>`, {
    cancel: '',
    submit: async f => {
      const extra = pw ? { password: f.password.value } : {}, mine = era;
      // the form on screen saves as its own Save does; a draft from before, over the config it was typed over
      const p = d.save ? d.save(extra) : saveSettings(d.baseConfig, units(d.fields, workerRoutes(d.routes, d.baseConfig)), extra)
        .then(() => { if (draft === d) draft = null; });
      const l = leaving = p.catch(() => {}).then(() => { if (leaving === l) leaving = null; });
      try {
        await p;
      } catch (err) {
        if (!(pw && err.status === 403) && mine === era) {
          const names = Object.keys(d.fields), at = err.status === 400 && names.length === 1 ? names[0] : '';
          const form = d.form?.isConnected ? d.form : shown?.()?.form;
          d.fieldErrors = [[at, err.message]];
          if (form) { unrefuse(form); refuse(form, err.message, at); }
          else draft = d;
        }
        throw err;
      }
    },
  });
  if (pw) needs(s);
  const token = {};
  prompt = { s, token };
  const choice = await new Promise(resolve => {
    const on = () => { if (!s.open) { s.removeEventListener('close', on); resolve(prompt?.token === token ? s.returnValue : ''); } };
    s.addEventListener('close', on);
  });
  if (prompt?.token === token) prompt = null;
  if (choice) draft = shown = null;
  return !!choice;
}, () => {
  draft = shown = leaving = null;  // a save of the prompt's lost to signing in again holds no place back
  era++;
  if (prompt?.s.open) prompt.s.close();
  prompt = null;
});

// What went wrong saving shows beside the one field it is about, else above Save
function refuse(form, message, name) {
  const el = name && form.querySelector(`.fcell [name="${name}"][id]`), note = id => `<p class="fnote bad" id="${id}">${ic('alert')}${esc(message)}</p>`;
  if (!el) return form.querySelector('.savebar').insertAdjacentHTML('beforebegin', note('settings-err'));
  if (el.hasAttribute('aria-invalid')) return;  // one note to a field
  el.setAttribute('aria-invalid', 'true');
  el.setAttribute('aria-describedby', `${el.id}n`);
  el.closest('.fcell').insertAdjacentHTML('beforeend', note(`${el.id}n`));
}
const unrefuse = form => {
  form.querySelector('#settings-err')?.remove();
  form.querySelectorAll('[aria-invalid]').forEach(unmark);
};

export function render(root, { part }) {
  // saving: what a save on its way sends; rest: the draft's edits of the other places, kept as they were while this one is open
  let config, session, services = [], serviceNames = {}, alive = true, kept = draft, saving = null, rest = null;
  let rechecks = {}, poll, revision = 0;
  const starting = new Set();
  draft = null;
  const svcLabel = tag => serviceNames[tag] || tag, name = PARTS.find(([p]) => p === part)?.[1] || 'Settings';
  if (part) document.title = `${name} – DownStream`;
  const back = part ? `<div class="navrow"><a class="back" href="#/settings">${ic('back')}Settings</a></div>` : '';
  const head = part ? `${back}<div class="titlebar"><h1 class="large" id="view-h" tabindex="-1">${esc(name)}</h1></div>` : title;
  root.innerHTML = `${head}${part ? `<div class="two"><div>${skeleton(4)}</div><div>${skeleton(2)}</div></div>` : skeleton(PARTS.length)}
    <span class="sr" role="status">Loading settings</span>`;
  // A failure under the heading, in the server's words: an alert, so it is heard
  const oops = error => { root.querySelector('[data-err]').innerHTML = `${ic('alert')}${esc(error.message)}`; };

  const account = () => {
    const key = session.api_key;
    return `${row('password', 'Password', session.password_changed ? `Changed ${day(session.password_changed)}` : '')}
      <div class="cell"><span>API Key</span><span class="trail">${key.set ? `Created ${day(key.created)}` : 'None'}</span></div>${row('key', 'New API Key')}
      ${key.set ? '<button class="cell destructive" type="button" data-act="unkey">Delete API Key</button>' : ''}
      <button class="cell destructive" type="button" data-act="others">Sign Out Other Devices</button>`;
  };
  // The account read again after a change and drawn afresh; focus stays on its row, or goes to the heading when the row went
  async function renew() {
    const me = await api('/api/session').catch(e => e);
    if (!alive) return;
    if (me instanceof Error) return oops(me);
    root.querySelector('[data-err]').replaceChildren();  // read again: what went wrong before is over
    session = me;
    const group = root.querySelector('[data-account]'), on = group.contains(document.activeElement) && document.activeElement.dataset.act;
    group.innerHTML = account();
    if (on) (group.querySelector(`[data-act="${on}"]`) || root.querySelector('h1')).focus();
  }

  // Save is on while the form differs from what is saved, and each section's heading marks the edits it holds
  function flag(form) {
    const changed = Object.keys(edits(form, config.settings)), routed = workerRoutes(picks(form), config);
    form.querySelector('.savebar .btn').disabled = !changed.length && !Object.keys(routed).length;
    for (const s of form.querySelectorAll('section')) s.querySelector('h2').toggleAttribute('data-edited', changed.some(n => s.querySelector(`[name="${n}"]`))
      || [...s.querySelectorAll('[data-svc-worker]')].some(el => el.dataset.svcWorker in routed));
    if (part === 'availability') showRuns(form);
  }
  // A draft typed over a value changed elsewhere since: its field says so, as the save it was kept from would have
  const norm = (name, v) => lists.includes(name) ? prioOf(v).join(',') : BOOLS.includes(name) ? !!v : NUMS.includes(name) ? Number(v ?? 0) : String(v ?? '');
  const moved = k => Object.keys(k?.fields || {}).filter(n => !KEYS.includes(n) && norm(n, config.settings[n]) !== norm(n, k.baseConfig.settings[n])
    && norm(n, config.settings[n]) !== norm(n, k.fields[n])).map(n => [n, 'Changed elsewhere since you typed this. Save puts yours in its place.']);
  const prioRows = list => {
    const avail = services.filter(t => !list.includes(t));
    const rows = list.length ? list.map((t, i) => `<div class="cell lead prio-row"><span class="prio-n num" aria-hidden="true">${i + 1}</span>
      <span class="t ell">${esc(svcLabel(t))}</span><div class="prio-a"><button type="button" class="icon-btn" data-prio-mv="-1" data-i="${i}"
        aria-label="Move ${esc(svcLabel(t))} Up" ${i ? '' : 'disabled'}>${ic('up', 'b')}</button><button type="button" class="icon-btn" data-prio-mv="1" data-i="${i}"
        aria-label="Move ${esc(svcLabel(t))} Down" ${i < list.length - 1 ? '' : 'disabled'}>${ic('up', 'b flip')}</button>
        <button type="button" class="icon-btn" data-prio-rm="${i}" aria-label="Remove ${esc(svcLabel(t))}">${ic('trash')}</button></div></div>`).join('')
      : '<div class="cell"><span class="quiet">No priority order set</span></div>';
    const add = avail.length ? `<div class="fcell"><label for="prio-add">Add Service</label><div class="frow">
      <select class="field" id="prio-add" data-prio-pick>${avail.map(t => `<option value="${esc(t)}">${esc(svcLabel(t))}</option>`).join('')}</select>
      <button class="btn sm" type="button" data-prio-add>Add</button></div></div>` : '';
    return rows + add;
  };
  const setPrio = (form, list, focus = '') => {
    const inp = form.elements.service_priority, box = form.querySelector('[data-prio]');
    if (!inp || !box) return;
    inp.value = list.join(',');
    box.innerHTML = prioRows(list);
    if (focus) (box.querySelector(focus) || box.querySelector('[data-prio-pick], button:not(:disabled)'))?.focus();
    unrefuse(form);
    flag(form);
  };
  const instances = () => (config.settings.sonarrs || []).map((inst, i) => `<button class="cell go" type="button" data-sonarr-edit="${i}"><div>
    <div class="t">${esc(inst.name)}</div><div class="s ell">${esc(inst.url)}</div></div><span class="trail">${ic('chev', 'chev')}</span></button>`).join('');

  const quality = C => C.quality_ladder && C.quality_ladder !== 'off' ? C.quality_ladder : 'Off';
  const audio = C => String(C.audio_accept || '').split(/[,\s]+/).filter(Boolean).map(language).join(', ');
  const backups = C => C.backup_every_days ? `Every ${C.backup_every_days} ${C.backup_every_days === 1 ? 'Day' : 'Days'}` : 'Off';

  function library(C, [id, label, days, mode, scope, tags]) {
    const select = (key, title, choices) => `<div class="fcell"><label for="${key}">${title}</label>
      <select class="field" id="${key}" name="${key}" aria-label="${label} ${title}">${choices.map(([v, t]) =>
        `<option value="${v}" ${C[key] === v ? 'selected' : ''}>${t}</option>`).join('')}</select></div>`;
    const eligible = rechecks[id]?.services || [], chosen = C[tags] || [];
    return `<section aria-labelledby="set-${id}" data-library="${id}">${sec('set-' + id, label)}<div class="group">
      ${field(days, 'Recheck Every (days, 0 for Off)', { type: 'number', value: C[days], attrs: `min="0" max="365" aria-label="${label} Recheck Every (days, 0 for Off)"` })}
      ${select(mode, 'Scheduled Recheck', [['partial', 'Partial (changes only)'], ['full', 'Full']])}
      ${select(scope, 'Titles', [['all', 'All'], ['monitored', 'Monitored'], ['missing', 'Missing']])}
      <details data-tags><summary class="cell go"><span>Services</span><span class="trail"><span data-selection></span>${ic('chev', 'chev')}</span></summary>
        <input type="hidden" name="${tags}" value="${esc(chosen.join(','))}">
        <button type="button" class="cell go" data-all>All Configured Services</button>
        ${[...new Set([...eligible, ...chosen])].map(tag => `<label class="cell"><span>${esc(svcLabel(tag))}${eligible.includes(tag) ? '' : ' (Unavailable)'}</span>
          <input type="checkbox" class="switch" value="${esc(tag)}"></label>`).join('')}</details>
      <div class="cell"><div class="s" role="status" aria-live="polite"></div></div>
      ${['full', 'partial'].map(m => `<button type="button" class="cell go" data-force="${m}">Force ${m} recheck</button>`).join('')}</div></section>`;
  }

  function showRuns(form) {
    for (const section of form.querySelectorAll('[data-library]')) {
      const id = section.dataset.library, state = rechecks[id], { running: run, last, connected, services = [] } = state || {};
      const selected = prioOf(section.querySelector('[type=hidden]').value), edited = section.querySelector('h2').hasAttribute('data-edited');
      section.querySelector('[data-selection]').textContent = selected.length ? `${selected.length} selected` : 'All configured';
      section.querySelectorAll('[type=checkbox]').forEach(input => { input.checked = selected.includes(input.value); });
      const issue = !state ? 'Status unavailable' : !connected ? `Set up ${id === 'movies' ? 'Radarr' : 'Sonarr'} in Connections`
        : !services.length || selected.length && !selected.some(t => services.includes(t)) ? 'No selected services available' : '';
      const message = [issue, starting.has(id) ? 'Starting recheck…' : run ? `Running ${run.mode} recheck · ${run.checked + run.skipped + run.failed} of ${run.total}`
        : edited ? 'Save changes before rechecking' : '',
        last ? `Last ${last.mode} recheck · ${when(last.finished_at * 1000)} · ${last.checked} checked · ${last.skipped} skipped · ${last.failed} failed`
        : 'No rechecks yet', last?.error].filter(Boolean).join(' · ');
      const status = section.querySelector('[role=status]');
      if (status.textContent !== message) status.textContent = message;
      status.classList.toggle('bad', !!(issue || last?.failed || last?.error));
      section.querySelectorAll('[data-force]').forEach(b => { b.disabled = !!(issue || edited || run || starting.has(id)); });
    }
  }

  async function refreshRuns() {
    const mine = ++revision;
    try {
      const latest = await api(RECHECKS);
      if (!alive || mine !== revision) return;
      for (const id in latest) Object.assign(rechecks[id], latest[id]);
      root.querySelector('[data-err]').replaceChildren();
      showRuns(root.querySelector('form.settings'));
    } catch (error) {
      if (alive) oops(error);
    } finally {
      if (alive && mine === revision) poll = setTimeout(refreshRuns, Object.values(rechecks).some(s => s.running) ? 1000 : 15000);
    }
  }

  function draw(health, k = null) {
    const C = { ...config.settings, ...k?.fields };
    const put = (name, label, { of = '', attrs = '', ...o } = {}) => field(name, label,
      { value: C[name] ?? '', attrs: `autocomplete="off" spellcheck="false" ${of ? `aria-label="${of} ${label}"` : ''} ${attrs}`, ...o });
    const key = (name, of, label = 'API Key') => put(name, label, { of, type: 'password', attrs: C[`${name}_set`] ? `placeholder="${MASK}"` : '' });
    const tog = (name, label) => `<label class="cell"><span>${label}</span><input class="switch" type="checkbox" role="switch" name="${name}" ${
      C[name] ? 'checked' : ''}></label>`;
    const test = (what, name) => `<div class="cell"><div data-tested>${health[what]?.ok === false ? `<div class="s bad">${esc(health[what].error)}</div>`
      : '<span class="quiet">Connection</span>'}</div><div class="trail"><button class="btn sm" type="button" data-test="${what}" aria-label="Test ${name}">Test</button></div></div>`;
    const ok = what => health[what]?.ok ? passed(health[what]) : '';
    const workers = (C.workers || []).map((w, i) => `<button class="cell go" type="button" data-worker-edit="${i}">
      <div><div class="t">${esc(w.name)}</div><div class="s ell">${esc(w.url)}${w.enabled === false ? ' · Disabled' : ''}</div></div>
      <span class="trail">${ic('chev', 'chev')}</span></button>`).join('');
    const workerOpts = (cur = '') => {
      const list = [['', 'Built-in'], ...(C.workers || []).map(w => [w.name, w.enabled === false ? `${w.name} (Disabled)` : w.name])];
      if (cur && !list.some(([v]) => v === cur)) list.push([cur, cur]);
      return list.map(([v, l]) => `<option value="${esc(v)}" ${v === cur ? 'selected' : ''}>${esc(l)}</option>`).join('');
    };
    const hasWorkers = (C.workers || []).length || Object.values(config.service_defaults || {}).some(d => d?.worker);
    const svcWorkers = hasWorkers && services.length ? services.map((t, i) => `<div class="fcell">
      <label for="wk-svc-${i}">${esc(svcLabel(t))}</label><select class="field" id="wk-svc-${i}"
      data-svc-worker="${esc(t)}">${workerOpts(k?.routes?.[t] ?? (config.service_defaults?.[t]?.worker || ''))}</select></div>`).join('') : '';
    const parts = {
      connections: [`<section aria-labelledby="set-sonarr">${sec('set-sonarr', 'Sonarr', ok('sonarr'))}<div class="group">
        ${put('sonarr_url', 'URL', { type: 'url', of: 'Sonarr' })}${key('sonarr_api_key', 'Sonarr')}${put('sonarr_downloads', 'Downloads Folder', { of: 'Sonarr' })}
        ${put('sonarr_name', 'Instance Name', { of: 'Sonarr' })}${put('sonarr_public_url', 'Browser Address', { type: 'url', of: 'Sonarr' })}
        ${test('sonarr', 'Sonarr')}<button class="cell go" type="button" data-connect-sonarr><span>Set Up Instant Updates</span>
        <span class="trail">${ic('chev', 'chev')}</span></button>${instances()}<button class="cell go" type="button" data-sonarr-edit="-1"><span>Add Sonarr Instance</span>
        <span class="trail">${ic('plus')}</span></button></div></section>
      <section aria-labelledby="set-radarr">${sec('set-radarr', 'Radarr', ok('radarr'))}<div class="group">${put('radarr_url', 'URL', { type: 'url', of: 'Radarr' })}
        ${key('radarr_api_key', 'Radarr')}${put('radarr_downloads', 'Downloads Folder', { of: 'Radarr' })}${test('radarr', 'Radarr')}</div></section>
      <section aria-labelledby="set-downloader">${sec('set-downloader', 'Downloader', ok('downloader'))}<div class="group"><fieldset class="fcell"><legend>Runs</legend>
        <div class="seg">${['Remote', 'Local'].map(l => `<label><input type="radio" name="downloader_mode" value="${l.toLowerCase()}"
          ${C.downloader_mode === l.toLowerCase() ? 'checked' : ''}>${l}</label>`).join('')}</div></fieldset>
        ${put('downloader_url', 'URL', { type: 'url', of: 'Downloader' })}${key('downloader_api_key', 'Downloader')}
        ${put('downloader_downloads', 'Downloads Folder', { of: 'Downloader', attrs: `placeholder="${esc(C.downloads)}"` })}
        ${put('downloader_command', 'Command', { attrs: 'placeholder="downloader"' })}
        ${put('cookies_dir', 'Cookies Folder')}${put('cache_dir', 'Cache Folder')}${put('downloader_config_dir', 'Config Folder')}
        ${test('downloader', 'Downloader')}${goRow('#/settings/downloader', 'Tools and Log')}</div></section>`,
      `<section aria-labelledby="set-workers">${sec('set-workers', 'Workers')}<div class="group">${workers}
        <button class="cell go" type="button" data-worker-edit="-1"><span>Add Worker</span><span class="trail">${ic('plus')}</span></button>
        </div></section>
      ${svcWorkers ? `<section aria-labelledby="set-wk-svc">${sec('set-wk-svc', 'Service Routing')}
        <div class="group">${svcWorkers}</div></section>` : ''}`],
      downloads: [`<section aria-labelledby="set-ds">${sec('set-ds', 'DownStream')}<div class="group">${put('downloads', 'Downloads Folder', { of: 'DownStream' })}
        ${put('min_free_gb', 'Minimum Free Disk (GB)', { type: 'number', attrs: 'min="0" max="100000"' })}
        ${key('tmdb_api_key', '', 'TMDB API Key')}${put('country', 'Country', { attrs: 'maxlength="2" placeholder="AU"' })}
        ${put('timezone', 'Time Zone', { attrs: 'placeholder="Australia/Melbourne"' })}</div></section>
      <section aria-labelledby="set-movies">${sec('set-movies', 'Movies')}<div class="group">
        ${put('movie_audio', 'Audio Languages', { attrs: 'placeholder="en, fr"' })}
        ${put('movie_subtitles', 'Subtitle Languages', { attrs: 'placeholder="en"' })}</div></section>`,
      `<section aria-labelledby="set-dl">${sec('set-dl', 'Downloading')}<div class="group">
        ${goRow('#/settings/quality', 'Quality', `<span class="ell">${esc(quality(C))}</span>`)}
        ${goRow('#/settings/audio', 'Audio', `<span class="ell">${esc(audio(C))}</span>`)}
        ${goRow('#/settings/options', 'Download Options', Object.keys(config.defaults || {}).length ? `${Object.keys(config.defaults).length} flags` : '')}</div></section>
      <section aria-labelledby="set-prio">${sec('set-prio', 'Service Priority')}
        <input type="hidden" name="service_priority" value="${esc(prioOf(C.service_priority).join(','))}">
        <div class="group" data-prio>${prioRows(prioOf(C.service_priority))}</div></section>`],
      automation: [`<section aria-labelledby="set-auto">${sec('set-auto', 'Syncing')}<div class="group">
        ${put('sync_every_hours', 'Sync Every (hours)', { type: 'number', attrs: 'min="1" max="24"' })}
        ${put('auto_days', 'Auto-Download Window (days)', { type: 'number', attrs: 'min="1" max="90"' })}
        ${put('burst_every_seconds', 'Frequent Release Checks (seconds)', { type: 'number', attrs: 'min="10" max="600"' })}
        ${put('burst_minutes', 'Frequent Release Checks For (minutes)', { type: 'number', attrs: 'min="1" max="120"' })}
        ${put('late_warning_hours', 'Late Warning (hours)', { type: 'number', attrs: 'min="0" max="720"' })}
        ${put('downloads_at_once', 'Downloads at Once', { type: 'number', attrs: 'min="0" max="10"' })}
        ${tog('release_learn', 'Learn Release Times')}</div></section>`,
      `<section aria-labelledby="set-win">${sec('set-win', 'Download Window')}<div class="group">
        ${put('download_from', 'Download Window Start', { attrs: 'placeholder="01:00"' })}
        ${put('download_to', 'Download Window End', { attrs: 'placeholder="06:00"' })}
        ${tog('download_window_bursts', 'Frequent Release Checks Inside Window Only')}</div></section>
      <section aria-labelledby="set-after">${sec('set-after', 'After Downloading')}<div class="group">
        ${tog('download_only', 'Download Only (Skip Sonarr Import)')}
        ${put('leftovers_days', 'Keep Unimported Downloads (days)', { type: 'number', attrs: 'min="0" max="365"' })}
        ${put('after_download_url', 'After-Download Webhook', { type: 'url', attrs: 'placeholder="https://"' })}
        ${goRow('#/settings/notifications', 'Notifications')}</div></section>`],
      availability: LIBRARIES.map(lib => library(C, lib)),
      maintenance: [`<section aria-labelledby="set-hist">${sec('set-hist', 'History')}<div class="group">
        ${put('history_days', 'History Days', { type: 'number', attrs: 'min="1" max="3650"' })}
        ${put('history_keep', 'History Keep', { type: 'number', attrs: 'min="10" max="5000"' })}
        ${tog('debug', 'Debug Mode')}</div></section>`,
      `<section aria-labelledby="set-bk">${sec('set-bk', 'Backup')}<div class="group">${row('backup', 'Download Backup')}${row('restore', 'Restore From Backup')}
        ${goRow('#/settings/backups', 'Automatic Backups', backups(C))}</div></section>
      <section aria-labelledby="set-about">${sec('set-about', 'About')}<div class="group">${row('news', 'What’s New')}</div></section>`],
      account: [`<section aria-labelledby="set-acct">${sec('set-acct', 'Account')}<div class="group" data-account>${account()}</div></section>`,
      `<section aria-labelledby="set-proxy">${sec('set-proxy', 'Reverse Proxy')}<div class="group">
        ${put('proxy_auth_header', 'Reverse-Proxy Auth Header', { attrs: 'placeholder="Remote-User"' })}
        ${put('proxy_auth_from', 'Trusted Proxy CIDRs', { attrs: 'placeholder="127.0.0.1/32"' })}</div></section>`],
    };
    if (!part) return index(health, parts);
    paint(root, `${head}<p class="fnote bad" data-err role="alert"></p><form class="settings" novalidate><div class="two"><div>${parts[part][0]}</div>
      <div>${parts[part][1]}</div></div><div class="savebar"><button class="btn primary lg" disabled>Save</button></div></form>`);
    const form = root.querySelector('form'), here = split(k, form, true);
    modes(form);
    for (const [name, message] of [...moved(here), ...here?.fieldErrors || []]) refuse(form, message, name);
    rest = split(k, form, false);
    kept = null;
    flag(form);
    if (part === 'availability') {
      clearTimeout(poll);
      poll = setTimeout(refreshRuns, Object.values(rechecks).some(s => s.running) ? 1000 : 15000);
    }
  }

  // The index: each place with what it holds now, and Unsaved where the draft has edits of it (#196)
  function index(health, parts) {
    const C = config.settings, key = session.api_key, link = what => health[what].ok ? 'Connected' : health[what].ok === false ? 'Not Connected' : 'Not Checked';
    const n = C.sync_every_hours, down = health.sonarr.ok === false || health.downloader.ok === false;
    const said = { connections: `Sonarr ${link('sonarr')} · Downloader ${link('downloader')}`, downloads: `Quality ${quality(C)}${audio(C) ? ` · ${audio(C)}` : ''}`,
      profiles: `${config.quality_ladders.filter(l => l.profile).length} Saved`,
      availability: LIBRARIES.map(([, label, days]) => `${label} ${C[days] ? `every ${C[days]}d` : 'Off'}`).join(' · '),
      automation: n ? `Sync Every ${n} ${n === 1 ? 'Hour' : 'Hours'}` : '', maintenance: `Automatic Backups ${backups(C)}`,
      account: [session.password_changed && `Password Changed ${day(session.password_changed)}`, key.set ? `API Key Created ${day(key.created)}` : 'No API Key']
        .filter(Boolean).join(' · ') };
    const edited = p => kept && parts[p] && (Object.keys(kept.fields).some(f => parts[p].join('').includes(` name="${f}"`))
      || Object.keys(kept.routes).length > 0 && parts[p].join('').includes('data-svc-worker'));
    paint(root, `${title}<p class="fnote bad" data-err role="alert"></p><div class="settings"><div class="group">${PARTS.map(([p, label]) =>
      `<a class="cell go" href="#/settings/${p}"><div><div class="t">${esc(label)}</div><div class="s ell ${p === 'connections' && down ? 'bad' : ''}">${esc(said[p])}</div></div>
      <span class="trail">${edited(p) ? '<span class="status warn">Unsaved</span>' : ''}${ic('chev', 'chev')}</span></a>`).join('')}</div>
      <div class="group out"><button type="button" class="cell destructive" data-signout>Sign Out</button></div></div>`);
  }

  // The saved config, not /api/state: that one asks Sonarr, and Settings is where a wrong Sonarr address is put right
  async function load() {
    try {
      const [saved, me, health] = await Promise.all([api('/api/ui/config'), api('/api/session'), api('/api/status')]);
      if (part === 'availability') rechecks = await api(RECHECKS + '?services=1');
      [config, session] = [saved.config, me];
      serviceNames = saved.service_names || {};
      const known = [...(saved.services || []), ...Object.keys(config.service_defaults || {}),
        ...Object.values(config.series || {}).flatMap(s => [s.service, ...(s.sources || []).map(x => x.service)]).filter(Boolean),
        ...(config.settings.service_priority || [])];
      services = [...new Set(known)].sort((a, b) => svcLabel(a).localeCompare(svcLabel(b)));
      if (alive) draw(health, kept);
    } catch (e) {
      if (alive) paint(root, back + failed(name, `Can’t Load ${name}`, e.message));
    }
  }

  // A test's result goes with an edit of what it tested: the heading's Connected, and the row's answer
  function untested(what) {
    root.querySelector(`#set-${what} + .status`)?.remove();
    root.querySelector(`[data-test="${what}"]`).closest('.cell').querySelector('[data-tested]').innerHTML = '<span class="quiet">Connection</span>';
  }

  // Whether the typed values reach Sonarr or Downloader: the section's heading says so, or the row says why not
  async function test(what, button) {
    const form = button.form, row = button.closest('.cell').querySelector('[data-tested]'), v = values(form);
    untested(what);
    row.innerHTML = '<span class="status"><span class="spin" aria-hidden="true"></span>Testing</span>';
    button.setAttribute('aria-disabled', 'true');
    const answer = await api(TEST_URL[what], Object.fromEntries(TESTED[what].map(k => [k, v[k] ?? '']))).catch(e => e);
    if (!alive) return;  // left meanwhile: nothing is said on the screen now shown
    button.removeAttribute('aria-disabled');
    if (TESTED[what].some(k => values(form)[k] !== v[k])) return;  // edited meanwhile: the answer is about values no longer there
    if (answer instanceof Error) {
      row.innerHTML = `<div class="s bad">${esc(answer.message)}</div>`;
      return say(answer.message);
    }
    row.innerHTML = '<span class="quiet">Connection</span>';
    form.querySelector(`#set-${what}`).insertAdjacentHTML('afterend', passed(answer));
    say(connected(answer));
  }

  function drawn(form, asked, askedRoutes = {}, mine = {}) {
    const C = config.settings, now = values(form);
    for (const name in asked) {
      if (BOOLS.includes(name) || name === 'service_priority' || name in mine) continue;
      if (form[name] && now[name] === asked[name]) form[name].value = KEYS.includes(name) ? '' : C[name] ?? '';
    }
    if (form.service_priority && !('service_priority' in mine) && now.service_priority === asked.service_priority) {
      const list = prioOf(C.service_priority), box = form.querySelector('[data-prio]');
      form.service_priority.value = list.join(',');
      if (box) box.innerHTML = prioRows(list);
    }
    for (const name of BOOLS) if (form[name] && !(name in mine) && form[name].checked === Boolean(asked[name])) form[name].checked = !!C[name];
    for (const name of KEYS) if (form[name]) form[name].placeholder = C[`${name}_set`] ? MASK : '';
    for (const el of form.querySelectorAll('[data-svc-worker]')) {
      const t = el.dataset.svcWorker;
      if (el.value === askedRoutes[t]) el.value = config.service_defaults?.[t]?.worker || '';
    }
    if (form.downloader_downloads) form.downloader_downloads.placeholder = C.downloads ?? '';
    modes(form);
  }

  // An instance saved or taken out: its rows drawn again from what the save answered, the form's own edits kept as typed
  async function saveSonarrs(sonarrs, said) {
    const form = root.querySelector('form.settings'), mine = edits(form, config.settings), asked = values(form);
    config = await save(config, 'settings', { sonarrs });
    if (!alive) return;
    say(said);
    root.querySelectorAll('[data-sonarr-edit]:not([data-sonarr-edit="-1"])').forEach(b => b.remove());
    root.querySelector('[data-sonarr-edit="-1"]').insertAdjacentHTML('beforebegin', instances());
    drawn(form, asked, {}, mine);
    flag(form);
  }

  // A worker saved or taken out: Settings read again, the form's own edits kept as typed, a service routed to it renamed or let go with it
  async function saveWorkers(units, said, was = '', now = '') {
    const keep = read();
    config = await save(config, units);
    if (was) for (const [t, w] of Object.entries(keep?.routes || {})) if (w === was) now ? keep.routes[t] = now : delete keep.routes[t];
    if (alive) { say(said); kept = keep; await load(); }
  }

  function workerSheet(idx) {
    const list = config.settings.workers || [], cur = idx >= 0 ? list[idx] : {};
    const d = sheet(idx >= 0 ? `Worker: ${cur.name}` : 'Add Worker', `<div class="group">
      ${field('name', 'Name', { value: cur.name || '', attrs: 'placeholder="eu-worker" autocomplete="off" spellcheck="false" required' })}
      ${field('url', 'URL', { value: cur.url || '', type: 'url', attrs: 'placeholder="http://worker:8788" autocomplete="off" spellcheck="false" required' })}
      ${field('api_key', 'API Key', { type: 'password', attrs: `autocomplete="off" ${cur.api_key_set ? `placeholder="${MASK}"` : ''}` })}
      ${field('downloads', 'Downloads Folder', { value: cur.downloads || '', attrs: `autocomplete="off" spellcheck="false" placeholder="${esc(config.settings.downloads || '')}"` })}
      ${field('max_concurrent', 'Max Concurrent', { value: cur.max_concurrent ?? 0, type: 'number', attrs: 'min="0" max="16"' })}
      <label class="cell"><span>Enabled</span><input class="switch" type="checkbox" role="switch" name="enabled" ${cur.enabled !== false ? 'checked' : ''}></label>
      <div class="cell"><div data-wk-tested><span class="quiet">Connection</span></div>
      <div class="trail"><button class="btn sm" type="button" data-wk-test>Test</button></div></div></div>
      ${idx >= 0 ? '<div class="stack"><button class="btn danger block" type="button" data-worker-del>Remove Worker</button></div>' : ''}`, {
      action: 'Save',
      submit: async form => {
        const v = values(form), key = v.api_key.trim();
        const maxC = v.max_concurrent.trim() === '' ? 0 : Number(v.max_concurrent);
        const item = { name: v.name.trim(), url: v.url.trim(), downloads: v.downloads.trim(),
          max_concurrent: maxC, enabled: form.elements.enabled.checked, ...(key ? { api_key: key } : {}) };
        const next = idx >= 0 ? list.map((x, j) => j === idx ? { ...x, ...item } : x) : [...list, item];
        const units = { settings: { workers: next } }, sd = {}, was = idx >= 0 && cur.name !== item.name ? cur.name || '' : '';
        if (was) for (const [t, ent] of Object.entries(config.service_defaults || {})) if (ent?.worker === was) sd[t] = { ...ent, worker: item.name };
        if (Object.keys(sd).length) units.service_defaults = sd;
        await saveWorkers(units, 'Worker saved', was, item.name);
      },
    });
    const wform = d.querySelector('form'), wrow = d.querySelector('[data-wk-tested]'), wbtn = d.querySelector('[data-wk-test]');
    wform.addEventListener('input', () => { wrow.innerHTML = '<span class="quiet">Connection</span>'; });
    wbtn.addEventListener('click', async () => {
      const v = values(wform), snap = [v.name, v.url, v.api_key, v.downloads];
      wrow.innerHTML = '<span class="status"><span class="spin" aria-hidden="true"></span>Testing</span>';
      wbtn.setAttribute('aria-disabled', 'true');
      const ans = await api('/api/workers/test', { name: v.name.trim(), url: v.url.trim(), api_key: v.api_key.trim(), downloads: v.downloads.trim() }).catch(err => err);
      wbtn.removeAttribute('aria-disabled');
      const now = values(wform);
      if (!alive || !d.isConnected || snap.some((val, j) => [now.name, now.url, now.api_key, now.downloads][j] !== val)) return;
      if (ans instanceof Error) { wrow.innerHTML = `<div class="s bad">${esc(ans.message)}</div>`; return say(ans.message); }
      if (!ans.ok) { const msg = (ans.errors || []).join('; ') || 'Worker check failed'; wrow.innerHTML = `<div class="s bad">${esc(msg)}</div>`; return say(msg); }
      const n = ans.services?.length, info = (n != null ? ` · ${n} service${n === 1 ? '' : 's'}` : '') + (ans.storage_identity === 'unsupported' ? ' · shared storage not checked' : '');
      wrow.innerHTML = `<span class="status ok">${glyph('ok', 'check')}Connected${esc(info)}</span>`;
      say(`Connected${info}`);
    });
    d.querySelector('[data-worker-del]')?.addEventListener('click', async e => {
      const btn = e.currentTarget, used = Object.values(config.service_defaults || {}).some(ent => ent?.worker === cur.name);
      const note = used ? 'Services using it will switch back to Built-in.' : '';
      if (!await confirmed(`Remove ${cur.name || 'this worker'}?`, 'Remove', note) || !alive) return;
      busy(btn, 'Removing', async () => {
        try {
          const sd = {}, units = { settings: { workers: list.filter((_, j) => j !== idx) } };
          for (const [t, ent] of Object.entries(config.service_defaults || {})) {
            if (ent?.worker === cur.name) { const { worker: _, ...rest } = ent; sd[t] = { options: {}, service_options: {}, ...rest }; }
          }
          if (Object.keys(sd).length) units.service_defaults = sd;
          await saveWorkers(units, 'Worker removed', cur.name);
          d.close('ok');
        } catch (err) {
          if (!alive) return;
          d.querySelector('#wk-del-err')?.remove();
          btn.insertAdjacentHTML('afterend', `<p class="fnote bad" id="wk-del-err">${ic('alert')}${esc(err.message)}</p>`);
          say(err.message);
        }
        return LATE;
      });
    });
  }

  function sonarrSheet(idx) {
    const list = config.settings.sonarrs || [], cur = idx >= 0 ? list[idx] : {};
    const ladders = [['', 'Not Chosen (Paused)'], ['off', 'Off'], ['series', 'Same as Each Series'], ...(config.quality_ladders || []).map(l => [l.name, l.name])];
    const d = sheet(idx >= 0 ? `Sonarr: ${cur.name}` : 'Add Sonarr Instance', `<div class="group">
      ${field('name', 'Name', { value: cur.name || '', attrs: 'placeholder="sonarr-4k" autocomplete="off"' })}
      ${field('url', 'URL', { value: cur.url || '', type: 'url', attrs: 'placeholder="http://sonarr:8989"' })}
      ${field('api_key', 'API Key', { type: 'password', attrs: cur.api_key_set ? `placeholder="${MASK}"` : '' })}
      ${field('downloads', 'Downloads Folder', { value: cur.downloads || '' })}
      <div class="fcell"><label for="sn-lad">Quality Priority</label><select class="field" id="sn-lad" name="quality_ladder">${ladders.map(([v, l]) =>
        `<option value="${esc(v)}" ${v === (cur.quality_ladder || '') ? 'selected' : ''}>${esc(l)}</option>`).join('')}</select></div>
      ${field('library_sonarr_root', 'Library Folder (Sonarr)', { value: cur.library_sonarr_root || '' })}
      ${field('library_local_root', 'Library Folder (DownStream)', { value: cur.library_local_root || '' })}</div>
      ${idx >= 0 ? '<div class="stack"><button class="btn danger block" type="button" data-sonarr-del>Remove Instance</button></div>' : ''}`, {
      action: 'Save',
      submit: async form => {
        const v = values(form);
        const item = { name: v.name.trim(), url: v.url.trim(), downloads: v.downloads.trim(), quality_ladder: v.quality_ladder,
          library_sonarr_root: v.library_sonarr_root.trim(), library_local_root: v.library_local_root.trim(), ...(v.api_key.trim() ? { api_key: v.api_key.trim() } : {}) };
        await saveSonarrs(idx >= 0 ? list.map((x, j) => j === idx ? { ...x, ...item } : x) : [...list, item], 'Sonarr saved');
      },
    });
    d.querySelector('[data-sonarr-del]')?.addEventListener('click', async e => {
      const btn = e.currentTarget;
      if (!await confirmed(`Remove ${cur.name || 'this Sonarr instance'}?`, 'Remove')) return;
      busy(btn, 'Removing', async () => {
        try {
          await saveSonarrs(list.filter((_, j) => j !== idx), 'Sonarr removed');
          d.close('ok');
        } catch (err) {
          d.querySelector('#sn-del-err')?.remove();
          btn.insertAdjacentHTML('afterend', `<p class="fnote bad" id="sn-del-err">${ic('alert')}${esc(err.message)}</p>`);
          say(err.message);
        }
        return LATE;
      });
    });
  }

  async function newsSheet() {
    const data = await api('/api/changelog').catch(e => e);
    if (!alive) return;
    if (data instanceof Error) return oops(data);
    const rels = (data.releases || []).slice(0, 8);
    if (rels[0]?.version) api('/api/news/seen', { ids: [rels[0].version] }).catch(() => {});
    const body = rels.length ? rels.map(r => `<div class="group"><div class="cell"><div><div class="t">v${esc(r.version)}</div>
      <div class="s">${esc(r.date || '')}</div></div></div>${(r.changes || []).slice(0, 6).map(it => `<div class="cell"><div class="s">${esc(it.text || it)}</div></div>`).join('')}</div>`).join('')
      : '<div class="group"><div class="cell"><span class="quiet">No release notes found.</span></div></div>';
    sheet(`What’s New · v${data.installed || ''}`, body, { cancel: '', action: 'Done' });
  }

  function restore() {
    let file = null, check, picks = 0;
    const d = sheet('Restore From Backup', `<input type="file" accept=".yaml,.yml,.enc" hidden><div class="group"><div class="cell"><div data-file>Backup</div>
      <div class="trail"><button class="btn sm" type="button" data-choose>Choose File</button></div></div></div>
      <div class="group" data-secrets>${password()}</div>`, {
      action: 'Restore',
      submit: async form => {
        try {
          await api('/api/restore', { ...values(form), text: file.text });
        } catch (e) {  // an encrypted backup asks for its passphrase: its field appears, with the server's words
          if (/passphrase/i.test(e.message) && !form.passphrase) {
            form.querySelector('[data-secrets]').insertAdjacentHTML('beforeend', field('passphrase', 'Passphrase', { type: 'password', attrs: 'autocomplete="off"' }));
            check();
          }
          throw e;
        }
        draft = null;  // every draft was typed over the config the backup replaced
        if (alive) say('Backup restored');
        await shown?.drop();
      },
    });
    const input = d.querySelector('[type="file"]');
    check = needs(d, () => file);
    d.querySelector('[data-choose]').addEventListener('click', () => input.click());
    input.addEventListener('change', async () => {  // another file starts afresh: no refusal or passphrase of the last
      const picked = input.files[0], mine = ++picks, reading = chosen(input).catch(e => e);
      input.value = '';  // taken: the same file chosen again, fixed on disk meanwhile, is read again
      const read = await reading;
      if (!read || mine !== picks) return;  // a read that ends after another file was chosen is not that file
      d.querySelector('#sheet-err')?.remove();
      d.querySelector('[name="passphrase"]')?.closest('.fcell').remove();
      file = read instanceof Error ? null : read;
      d.querySelector('[data-file]').innerHTML = `<div>${esc(picked.name)}</div>${file
        ? `<div class="s">${Math.ceil(file.size / 1024)} KB</div>` : `<div class="s bad">${esc(read.message)}</div>`}`;
      if (!file) say(read.message);
      check();
    });
  }

  // A sheet that changes the account: its action waits for the passwords, and the account is read again once it closes
  function change(heading, body, o) {
    let changed = false;
    const d = sheet(heading, body, { ...o, submit: async form => { await o.submit(form); changed = true; } });
    needs(d);
    d.addEventListener('close', () => changed && renew(), { once: true });
  }

  const SHEETS = {
    password: () => change('Change Password', `<div class="group">${password('Current Password')}
      ${field('new', 'New Password', { type: 'password', attrs: 'autocomplete="new-password"' })}</div>`, {
      action: 'Save',
      submit: async form => {
        await api('/api/password', { current: form.password.value, new: form.new.value });
        say('Password changed');
      },
    }),
    key: () => change('New API Key', `<div class="group">${password()}</div>`, {
      action: 'Create',
      submit: async form => {  // the key, shown once, before anything else is asked
        const { key } = await api('/api/api-key/new', values(form));
        const d = sheet('New API Key', `<div class="group">${field('key', 'API Key', { value: key, attrs: 'readonly',
          trail: `<button class="btn sm" type="button" aria-label="Copy API Key">${ic('copy')}Copy</button>` })}</div>`, { action: 'Done', cancel: '' });
        const shown = d.querySelector('[name="key"]');
        shown.nextElementSibling.addEventListener('click', () => copy(key).catch(() => shown.select()));
      },
    }),
    backup: () => needs(sheet('Download Backup', `<div class="group">${password()}</div><div class="stack"><button class="btn primary block lg">Download</button></div>`, {
      submit: async form => {
        const { name, text } = await api('/api/backup', values(form));
        const link = Object.assign(document.createElement('a'), { href: URL.createObjectURL(new Blob([text], { type: 'application/yaml' })), download: name });
        link.click();
        setTimeout(() => URL.revokeObjectURL(link.href), 1000);
      },
    })),
    restore,
    news: newsSheet,
  };

  root.addEventListener('click', async e => {
    const button = e.target.closest('button');
    if (button?.hasAttribute('data-all')) {
      button.closest('[data-tags]').querySelector('[type=hidden]').value = '';
      unrefuse(button.form);
      return flag(button.form);
    }
    if (button?.dataset.force) {
      const library = button.closest('[data-library]').dataset.library;
      clearTimeout(poll);
      revision++;
      starting.add(library);
      showRuns(button.form);
      try {
        const state = await api(RECHECKS, { library, mode: button.dataset.force });
        Object.assign(rechecks[library], state);
        if (alive) root.querySelector('[data-err]').replaceChildren();
      } catch (error) {
        if (alive) oops(error);
      } finally {
        starting.delete(library);
        if (alive) {
          showRuns(button.form);
          clearTimeout(poll);
          poll = setTimeout(refreshRuns, 1000);
        }
      }
      return;
    }
    if (button?.hasAttribute('data-connect-sonarr')) {
      const instances = (config.settings.sonarrs || []).map(i => `<option value="${esc(i.name)}">${esc(i.name)}</option>`).join('');
      return sheet('Instant Updates', `<div class="group"><label class="cell">Sonarr<select name="sonarr">
        <option value="">${esc(config.settings.sonarr_name || 'Main')}</option>${instances}</select></label>
        ${field('url', 'DownStream Address', { type: 'url', value: location.origin, attrs: 'required' })}</div>`, {
        action: 'Connect',
        submit: async form => {
          await api('/api/sonarr/connect', { sonarr: form.sonarr.value, url: form.url.value.trim() });
          say('Instant updates connected');
        },
      });
    }
    if (button?.dataset.prioMv) {
      const form = button.form, list = prioOf(form.elements.service_priority.value), k = +button.dataset.i, j = k + +button.dataset.prioMv;
      if (j >= 0 && j < list.length) {
        const tag = list[k];
        [list[k], list[j]] = [list[j], list[k]];
        setPrio(form, list, `[data-prio-mv="${button.dataset.prioMv}"][data-i="${j}"]:not(:disabled), [data-prio-mv][data-i="${j}"]:not(:disabled)`);
        say(`${svcLabel(tag)} moved to ${j + 1}`);
      }
      return;
    }
    if (button?.dataset.prioRm != null) {
      const form = button.form, list = prioOf(form.elements.service_priority.value), k = +button.dataset.prioRm, [tag] = list.splice(k, 1);
      setPrio(form, list, `[data-prio-rm="${Math.min(k, list.length - 1)}"], [data-prio-pick]`);
      if (tag) say(`${svcLabel(tag)} removed`);
      return;
    }
    if (button?.matches('[data-prio-add]')) {
      const form = button.form, tag = form.querySelector('[data-prio-pick]')?.value;
      if (tag) {
        const list = prioOf(form.elements.service_priority.value);
        if (!list.includes(tag)) list.push(tag);
        setPrio(form, list, '[data-prio-pick], [data-prio-mv]');
        say(`${svcLabel(tag)} added`);
      }
      return;
    }
    if (button?.dataset.sonarrEdit != null) return sonarrSheet(+button.dataset.sonarrEdit);
    if (button?.dataset.workerEdit != null) return workerSheet(+button.dataset.workerEdit);
    if (button?.dataset.test) test(button.dataset.test, button);
    if (SHEETS[button?.dataset.act]) SHEETS[button.dataset.act]();
    if (button?.dataset.act === 'unkey' && await confirmed('Delete the API key?', 'Delete')) {
      busy(button, 'Deleting', async () => {
        try {
          await api('/api/api-key/delete', {});
        } catch (error) {
          oops(error);
          return LATE;
        }
        say('API key deleted');
        await renew();
        return LATE;
      });
    }
    if (button?.dataset.act === 'others' && await confirmed('Sign Out Other Devices?', 'Sign Out', 'Every other browser signed in to DownStream has to sign in again.')) {
      busy(button, 'Signing Out', async () => {
        try {
          await api('/api/logout-others', {});
        } catch (error) {
          oops(error);
          return LATE;
        }
        if (alive) say('Other devices signed out');  // left meanwhile: nothing is said on the screen now shown
        return LATE;
      });
    }
  });
  // An edit takes back the last refusal and the test of what it changed; Save is on while the form differs from what is saved
  const onEdit = e => {
    const form = e.target.form;
    if (!form?.matches('.settings')) return;
    const tags = e.target.closest('[data-tags]');
    if (tags) tags.querySelector('[type=hidden]').value = [...tags.querySelectorAll(':checked')].map(el => el.value).join(',');
    flag(form);
    unrefuse(form);
    for (const what in TESTED) {
      if (TESTED[what].includes(e.target.name)) untested(what);
    }
    modes(form);
  };
  root.addEventListener('input', onEdit);
  root.addEventListener('change', onEdit);
  // The form's edits saved: the answer drawn in, edits made while it was on its way kept as typed. Refused once
  // Settings was left, what it sent is a draft again, its refusal beside it: in Settings open again, else for its return. also: other places' edits sent with it,
  // over the config they were typed over, so a change made elsewhere since is refused, not overwritten
  const commit = (form, extra = {}, also = null) => {
    const chosen = picks(form), asked = values(form), before = held(also) ? also.baseConfig : config;
    const changes = units({ ...also?.fields, ...edits(form, config.settings) }, workerRoutes({ ...also?.routes, ...chosen }, config));
    const mine = era, p = (async () => {
      try {
        config = await saveSettings(before, changes, extra);
      } catch (e) {
        const names = Object.keys(changes.settings || {}), sent = Object.entries(changes.service_defaults || {}).map(([t, v]) => [t, v.worker || '']);
        const d = { fields: { ...changes.settings }, routes: Object.fromEntries(sent), baseConfig: before,
          fieldErrors: [[e.status === 400 && names.length === 1 ? names[0] : '', e.message]] };
        if (!alive && mine === era) shown ? shown.take(d) : draft = over(d, draft);
        throw e;
      } finally {
        if (saving?.changes === changes) saving = null;
      }
      if (also) rest = null;
      drawn(form, asked, chosen);
      flag(form);
      if (alive) say('Saved');
    })();
    saving = { changes, done: p.catch(() => {}) };
    return p;
  };
  root.addEventListener('submit', e => {
    e.preventDefault();
    const form = e.target, button = form.querySelector('.savebar .btn'), changed = edits(form, config.settings);
    if ('proxy_auth_header' in changed || 'proxy_auth_from' in changed) {
      return withPassword('Confirm Password', 'Save', pw => commit(form, { password: pw }),
        '<p class="quiet">Type your password to change signing in through a reverse proxy.</p>');
    }
    busy(button, 'Saving', async () => {
      try {
        await commit(form);
      } catch (error) {
        const names = Object.keys(changed);
        unrefuse(form);
        refuse(form, error.message, error.status === 400 && names.length === 1 && names[0]);
        if (alive) say(error.message);
        return LATE;
      }
      return LATE;
    }).then(() => flag(form));
  });
  const read = () => {
    const form = root.querySelector('form.settings');
    if (!form) return kept;  // the index, or not drawn yet: the draft it came in with
    // a save on its way counts as made: what it sends is not asked about, what was typed over it since is
    const sent = saving?.changes || {}, after = { ...config, settings: { ...config.settings, ...sent.settings },
      service_defaults: { ...config.service_defaults, ...sent.service_defaults } };
    const chosen = picks(form), fieldErrors = [...form.querySelectorAll('.fnote.bad')]
      .map(p => [p.closest('.fcell')?.querySelector('[name]')?.name || '', p.textContent]);
    // another place's edits keep the config they were typed over: a change made elsewhere since is still seen as one
    const fields = edits(form, after.settings), routes = Object.fromEntries(Object.keys(workerRoutes(chosen, after)).map(t => [t, chosen[t]]));
    return { fields: { ...rest?.fields, ...fields }, routes: { ...rest?.routes, ...routes }, fieldErrors: [...rest?.fieldErrors || [], ...fieldErrors],
      baseConfig: held(rest) ? rest.baseConfig : after, form, save: async extra => { await saving?.done; return commit(root.querySelector('form.settings'), extra, rest); } };
  };
  // A save refused after this screen's last visit: what it sent comes back where nothing was typed since, its refusal beside it
  read.take = d => {
    const form = root.querySelector('form.settings');
    if (!form) return void ((kept = over(d, kept)) && !part && config && load());  // drawn with it: the index drawn again to mark it
    const here = split(d, form, true), typed = edits(form, config.settings), routed = workerRoutes(picks(form), config);
    for (const [n, v] of Object.entries(d.fields)) if (form[n] && !(n in typed)) {
      if (n === 'service_priority') setPrio(form, prioOf(v));
      else BOOLS.includes(n) ? form[n].checked = !!v : form[n].value = v;
    }
    for (const el of form.querySelectorAll('[data-svc-worker]')) if (el.dataset.svcWorker in d.routes && !(el.dataset.svcWorker in routed)) el.value = d.routes[el.dataset.svcWorker];
    for (const [name, message] of [...moved(here), ...here.fieldErrors]) refuse(form, message, name);
    rest = over(split(d, form, false), rest);
    modes(form);
    flag(form);
  };
  read.drop = () => { kept = rest = null; return config && load(); };  // drawn again without them
  shown = read;
  load();
  return () => {
    const d = shown && SECTION.test(location.hash) ? shown() : null;
    draft = d && { fields: d.fields, routes: d.routes, fieldErrors: d.fieldErrors, baseConfig: d.baseConfig };
    shown = null;
    alive = false;
    clearTimeout(poll);
  };
}
