// Settings: the connections to Sonarr and Downloader and the folders each sees, the account, and backups
import { LATE, api, busy, chosen, confirmed, connected, copy, day, esc, failed, field, glyph, goRow, ic, language, paint, save, say, sheet, skeleton, signOuts, values, withPassword } from 'app';

const KEYS = ['sonarr_api_key', 'downloader_api_key', 'tmdb_api_key'];
const BOOLS = ['release_learn', 'download_window_bursts', 'download_only', 'debug'];
const NUMS = ['sync_every_hours', 'auto_days', 'burst_every_seconds', 'burst_minutes', 'late_warning_hours', 'downloads_at_once',
  'min_free_gb', 'leftovers_days', 'history_days', 'history_keep'];
const TESTED = { sonarr: ['sonarr_url', 'sonarr_api_key'], downloader: ['downloader_mode', 'downloader_url', 'downloader_api_key', 'downloader_command'] };
const TEST_URL = { sonarr: '/api/sonarr/test', downloader: '/api/downloader/test' };
const MASK = '••••••••••';
const password = (label = 'Password') => field('password', label, { type: 'password', attrs: 'autocomplete="current-password"' });
const title = '<div class="titlebar"><h1 class="large" id="view-h" tabindex="-1">Settings</h1></div>';
const sec = (id, name, extra = '') => `<div class="sec"><h2 ${id ? `id="${id}"` : ''}>${name}</h2>${extra}</div>`;
const row = (act, label, trail = '') => `<button class="cell go" type="button" data-act="${act}"><span>${label}</span>
  <span class="trail">${trail}${ic('chev', 'chev')}</span></button>`;
// The fields of one way to run Downloader, shown and saved only while it is chosen
const MODES = { remote: ['downloader_url', 'downloader_api_key', 'downloader_downloads'], local: ['downloader_command'] };
const passed = a => `<span class="status ok">${glyph('ok', 'check')}${esc(connected(a))}</span>`;

// The index's five places (#196): each draws its own sections only when opened
const PARTS = [['connections', 'Connections'], ['downloads', 'Downloads'], ['automation', 'Automation'], ['maintenance', 'Maintenance'],
  ['account', 'Account & Security']];
const drafts = {};  // a place's unsaved edits while the user is elsewhere: the index marks it, and opening it again puts them back
let draftsFrom = 0;  // the sign-in they were typed in: another one never sees them

function modes(form) {
  if (!form.downloader_mode) return;
  for (const [mode, names] of Object.entries(MODES)) names.forEach(name => { form[name].closest('.fcell').hidden = form.downloader_mode.value !== mode; });
}

function edits(form, C) {
  const v = values(form), hidden = MODES[v.downloader_mode === 'local' ? 'remote' : 'local'], out = {};
  for (const [k, x] of Object.entries(v)) {
    if (hidden.includes(k) || BOOLS.includes(k)) continue;
    if (KEYS.includes(k)) { if (x) out[k] = x; }
    else if (NUMS.includes(k)) { const n = Number(x); if (x !== '' && n !== Number(C[k] ?? 0)) out[k] = n; }
    else if (x !== String(C[k] ?? '')) out[k] = x;
  }
  for (const k of BOOLS) {
    const el = form.elements[k];
    if (el && el.checked !== !!C[k]) out[k] = el.checked;
  }
  return out;
}

function workerRoutes(form, cfg) {
  const out = {}, curMap = cfg.service_defaults || {};
  for (const el of form.querySelectorAll('[data-svc-worker]')) {
    const tag = el.dataset.svcWorker, val = el.value;
    if (val === (curMap[tag]?.worker || '')) continue;
    const { worker: _, ...rest } = curMap[tag] || {};
    out[tag] = val ? { ...rest, worker: val } : { options: {}, service_options: {}, ...rest };
  }
  return out;
}

const hasChanges = (form, cfg) =>
  Boolean(Object.keys(edits(form, cfg.settings)).length || Object.keys(workerRoutes(form, cfg)).length);

// A sheet's action stays off until each password in it is typed, and what else it needs: every refused try counts toward the lockout
function needs(d, ready = () => true) {
  const form = d.querySelector('form'), go = form.querySelector('.primary');
  const check = () => go.setAttribute('aria-disabled', String(!ready() || [...form.querySelectorAll('[type="password"]')].some(f => !f.value)));
  form.addEventListener('input', check);
  check();
  return check;
}

export function render(root, { part }) {
  if (draftsFrom !== signOuts) for (const p in drafts) delete drafts[p];
  draftsFrom = signOuts;
  let config, session, services = [], serviceNames = {}, alive = true, pending = drafts[part], left = null;
  delete drafts[part];
  const svcLabel = tag => serviceNames[tag] || tag, name = PARTS.find(([p]) => p === part)?.[1] || 'Settings';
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

  const quality = C => C.quality_ladder && C.quality_ladder !== 'off' ? C.quality_ladder : 'Off';
  const audio = C => String(C.audio_accept || '').split(/[,\s]+/).filter(Boolean).map(language).join(', ');
  const backups = C => C.backup_every_days ? `Every ${C.backup_every_days} ${C.backup_every_days === 1 ? 'Day' : 'Days'}` : 'Off';
  // What differs from the saved config, to keep while the user is elsewhere; null when nothing does
  function draft(form) {
    const fields = edits(form, config.settings), routes = workerRoutes(form, config);
    return Object.keys(fields).length || Object.keys(routes).length ? { fields, base: config.versions, routes: Object.fromEntries([...form.querySelectorAll('[data-svc-worker]')]
      .filter(el => el.dataset.svcWorker in routes).map(el => [el.dataset.svcWorker, el.value])) } : null;
  }

  function draw(health) {
    if (!part) return index(health);
    const C = config.settings;
    const put = (name, label, { of = '', attrs = '', ...o } = {}) => field(name, label,
      { value: C[name] ?? '', attrs: `autocomplete="off" spellcheck="false" ${of ? `aria-label="${of} ${label}"` : ''} ${attrs}`, ...o });
    const key = (name, of, label = 'API Key') => put(name, label, { of, type: 'password', attrs: C[`${name}_set`] ? `placeholder="${MASK}"` : '' });
    const tog = (name, label) => `<label class="cell"><span>${label}</span><input class="switch" type="checkbox" role="switch" name="${name}" ${
      C[name] ? 'checked' : ''}></label>`;
    const test = (what, name) => `<div class="cell"><div data-tested>${health[what].ok === false ? `<div class="s bad">${esc(health[what].error)}</div>`
      : '<span class="quiet">Connection</span>'}</div><div class="trail"><button class="btn sm" type="button" data-test="${what}" aria-label="Test ${name}">Test</button></div></div>`;
    const ok = what => health[what].ok ? passed(health[what]) : '';
    const extraSonarrs = (C.sonarrs || []).map((inst, i) => `<button class="cell go" type="button" data-sonarr-edit="${i}"><div><div class="t">${esc(inst.name)}</div>
      <div class="s ell">${esc(inst.url)}</div></div><span class="trail">${ic('chev', 'chev')}</span></button>`).join('');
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
      data-svc-worker="${esc(t)}">${workerOpts(config.service_defaults?.[t]?.worker || '')}</select></div>`).join('') : '';
    const parts = {
      connections: [`<section aria-labelledby="set-sonarr">${sec('set-sonarr', 'Sonarr', ok('sonarr'))}<div class="group">
        ${put('sonarr_url', 'URL', { type: 'url', of: 'Sonarr' })}${key('sonarr_api_key', 'Sonarr')}${put('sonarr_downloads', 'Downloads Folder', { of: 'Sonarr' })}
        ${put('sonarr_name', 'Instance Name', { of: 'Sonarr' })}${put('sonarr_public_url', 'Browser Address', { type: 'url', of: 'Sonarr' })}
        ${test('sonarr', 'Sonarr')}<button class="cell go" type="button" data-connect-sonarr><span>Set Up Instant Updates</span>
        <span class="trail">${ic('chev', 'chev')}</span></button>${extraSonarrs}<button class="cell go" type="button" data-sonarr-edit="-1"><span>Add Sonarr Instance</span>
        <span class="trail">${ic('plus')}</span></button></div></section>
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
        ${put('timezone', 'Time Zone', { attrs: 'placeholder="Australia/Melbourne"' })}</div></section>`,
      `<section aria-labelledby="set-dl">${sec('set-dl', 'Downloading')}<div class="group">
        ${goRow('#/settings/quality', 'Quality', `<span class="ell">${esc(quality(C))}</span>`)}
        ${goRow('#/settings/audio', 'Audio', `<span class="ell">${esc(audio(C))}</span>`)}
        ${goRow('#/settings/options', 'Download Options', Object.keys(config.defaults || {}).length ? `${Object.keys(config.defaults).length} flags` : '')}</div></section>`],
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
    paint(root, `${head}<p class="fnote bad" data-err role="alert"></p><form class="settings" novalidate><div class="two"><div>${parts[part][0]}</div>
      <div>${parts[part][1]}</div></div><div class="savebar"><button class="btn primary lg" disabled>Save</button></div></form>`);
    const form = root.querySelector('form');
    modes(form);
    if (pending) {  // what was typed here before leaving, back in its fields
      for (const [k, x] of Object.entries(pending.fields)) if (form.elements[k]) form.elements[k][BOOLS.includes(k) ? 'checked' : 'value'] = x;
      for (const el of form.querySelectorAll('[data-svc-worker]')) if (el.dataset.svcWorker in pending.routes) el.value = pending.routes[el.dataset.svcWorker];
      config.versions = pending.base;  // saved against what the draft was typed over: a change made elsewhere since is a conflict, not lost
      pending = null;
      modes(form);
      form.querySelector('.savebar .btn').disabled = !hasChanges(form, config);
    }
  }

  // The index: each place with what it holds now, and Unsaved where edits wait (#196)
  function index(health) {
    const C = config.settings, key = session.api_key, link = what => health[what].ok ? 'Connected' : health[what].ok === false ? 'Not Connected' : 'Not Checked';
    const n = C.sync_every_hours, down = health.sonarr.ok === false || health.downloader.ok === false;
    const said = { connections: `Sonarr ${link('sonarr')} · Downloader ${link('downloader')}`, downloads: `Quality ${quality(C)}${audio(C) ? ` · ${audio(C)}` : ''}`,
      automation: n ? `Sync Every ${n} ${n === 1 ? 'Hour' : 'Hours'}` : '', maintenance: `Automatic Backups ${backups(C)}`,
      account: [session.password_changed && `Password Changed ${day(session.password_changed)}`, key.set ? `API Key Created ${day(key.created)}` : 'No API Key']
        .filter(Boolean).join(' · ') };
    paint(root, `${title}<p class="fnote bad" data-err role="alert"></p><div class="settings"><div class="group">${PARTS.map(([p, label]) =>
      `<a class="cell go" href="#/settings/${p}"><div><div class="t">${esc(label)}</div><div class="s ell ${p === 'connections' && down ? 'bad' : ''}">${esc(said[p])}</div></div>
      <span class="trail">${drafts[p] ? '<span class="status warn">Unsaved</span>' : ''}${ic('chev', 'chev')}</span></a>`).join('')}</div>
      <div class="group out"><button type="button" class="cell destructive" data-signout>Sign Out</button></div></div>`);
  }

  // The saved config, not /api/state: that one asks Sonarr, and Settings is where a wrong Sonarr address is put right
  async function load() {
    try {
      const [saved, me, health] = await Promise.all([api('/api/ui/config'), api('/api/session'), api('/api/status')]);
      [config, session] = [saved.config, me];
      serviceNames = saved.service_names || {};
      const known = [...(saved.services || []), ...Object.keys(config.service_defaults || {}),
        ...Object.values(config.series || {}).map(s => s.service).filter(Boolean)];
      services = [...new Set(known)].sort((a, b) => svcLabel(a).localeCompare(svcLabel(b)));
      if (alive) draw(health);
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

  function drawn(form, asked, askedRoutes = {}) {
    const C = config.settings, now = values(form);
    for (const name in asked) {
      if (BOOLS.includes(name)) continue;
      if (form[name] && now[name] === asked[name]) form[name].value = KEYS.includes(name) ? '' : C[name] ?? '';
    }
    for (const name of BOOLS) if (form[name] && form[name].checked === Boolean(asked[name])) form[name].checked = !!C[name];
    for (const name of KEYS) if (form[name]) form[name].placeholder = C[`${name}_set`] ? MASK : '';
    for (const el of form.querySelectorAll('[data-svc-worker]')) {
      const t = el.dataset.svcWorker;
      if (el.value === askedRoutes[t]) el.value = config.service_defaults?.[t]?.worker || '';
    }
    if (form.downloader_downloads) form.downloader_downloads.placeholder = C.downloads ?? '';
    modes(form);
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
        const units = { settings: { workers: next } }, sd = {};
        if (idx >= 0 && cur.name && cur.name !== item.name) {
          for (const [t, ent] of Object.entries(config.service_defaults || {})) if (ent?.worker === cur.name) sd[t] = { ...ent, worker: item.name };
        }
        if (Object.keys(sd).length) units.service_defaults = sd;
        config = await save(config, units);
        if (alive) { say('Worker saved'); await load(); }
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
      const info = ans.services?.length != null ? ` · ${ans.services.length} service${ans.services.length === 1 ? '' : 's'}` : '';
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
          config = await save(config, units);
          d.close('ok');
          if (alive) { say('Worker removed'); await load(); }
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
        const next = idx >= 0 ? list.map((x, j) => j === idx ? { ...x, ...item } : x) : [...list, item];
        config = await save(config, 'settings', { sonarrs: next });
        say('Sonarr saved');
        await load();
      },
    });
    d.querySelector('[data-sonarr-del]')?.addEventListener('click', async e => {
      const btn = e.currentTarget;
      if (!await confirmed(`Remove ${cur.name || 'this Sonarr instance'}?`, 'Remove')) return;
      busy(btn, 'Removing', async () => {
        try {
          config = await save(config, 'settings', { sonarrs: list.filter((_, j) => j !== idx) });
          d.close('ok');
          say('Sonarr removed');
          await load();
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
        say('Backup restored');
        for (const p in drafts) delete drafts[p];  // typed over the settings the backup replaced
        await load();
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
    form.querySelector('.savebar .btn').disabled = !hasChanges(form, config);
    form.querySelector('#settings-err')?.remove();
    for (const what in TESTED) {
      if (TESTED[what].includes(e.target.name)) untested(what);
    }
    modes(form);
  };
  root.addEventListener('input', onEdit);
  root.addEventListener('change', onEdit);
  root.addEventListener('submit', e => {
    e.preventDefault();
    const form = e.target, button = form.querySelector('.savebar .btn');
    const changed = edits(form, config.settings), routes = workerRoutes(form, config), asked = values(form);
    const askedRoutes = Object.fromEntries([...form.querySelectorAll('[data-svc-worker]')].map(el => [el.dataset.svcWorker, el.value]));
    const units = { ...(Object.keys(changed).length ? { settings: changed } : {}), ...(Object.keys(routes).length ? { service_defaults: routes } : {}) };
    const finish = async (extra = {}) => {
      config = await save(config, units, undefined, extra);
      drawn(form, asked, askedRoutes);
      button.disabled = !hasChanges(form, config);
      if (alive) say('Saved');
      else if (drafts[part] === left && signOuts === draftsFrom) {  // left before it was saved: the draft keeps only what still differs
        if ((left = draft(form))) drafts[part] = left; else delete drafts[part];
      }
    };
    if ('proxy_auth_header' in changed || 'proxy_auth_from' in changed) {
      return withPassword('Confirm Password', 'Save', pw => finish({ password: pw }),
        '<p class="quiet">Type your password to change signing in through a reverse proxy.</p>');
    }
    busy(button, 'Saving', async () => {
      try {
        await finish();
      } catch (error) {
        form.querySelector('#settings-err')?.remove();
        form.querySelector('.savebar').insertAdjacentHTML('beforebegin', `<p class="fnote bad" id="settings-err">${ic('alert')}${esc(error.message)}</p>`);
        if (alive) say(error.message);
        return LATE;
      }
      return LATE;
    }).then(() => { button.disabled = !hasChanges(form, config); });
  });
  load();
  return () => {  // what is typed and not saved stays for the next visit
    alive = false;
    const form = root.querySelector('form.settings');
    left = form && config ? draft(form) : pending;
    if (left && signOuts === draftsFrom) drafts[part] = left;
  };
}
