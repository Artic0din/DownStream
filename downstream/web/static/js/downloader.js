// Downloader: its version, jobs, upkeep, log, tools and features (GET /api/status?full=1); view "yaml", its downstream.yaml
import { LATE, S, api, banner, busy, confirmed, empty, esc, failed, field, glyph, ic, paint, registerResetHook, say, sheet, size, skeleton, state, svc, time, when } from 'app';
import { withPassword } from './forms.js';

const back = (href, label) => `<div class="navrow"><a class="back" href="${href}">${ic('back')}${label}</a></div>`;
const head = (title, acts = '') => `<div class="titlebar pg"><h1 class="large" id="view-h">${title}</h1>${acts && `<div class="tb-acts">${acts}</div>`}</div>`;
const sec = (id, title, n = null, acts = '') => `<div class="sec"><h2 id="${id}">${title}${n === null ? '' : ` <span class="n num">${n}</span>`}</h2>${acts}</div>`;
const working = word => `<span class="spin" aria-hidden="true"></span>${word}`;
const initials = tag => svc(tag).split(/\s+/).map(w => w[0]).join('').slice(0, 2).toUpperCase();
// [action, what it acts on, its verb]
const UPKEEP = [['clear-cache', 'Cache and Sign-Ins', 'Clear'], ['clear-temp', 'Temporary Files', 'Clear'],
  ['refresh-services', 'Service List', 'Refresh'], ['clear-finished', 'Finished Jobs', 'Clear']];
let restartNext = false;  // a yaml save that changed serve: asks for its restart here
registerResetHook(() => { restartNext = false; });

export function render(root, { view }) {
  return view === 'yaml' ? yaml(root) : tools(root);
}

function tools(root) {
  let U, DS = null, dsNote = null, log = '', logErr = '', used = [], restarting = false, restartErr = '', alive = true;
  root.innerHTML = `${back('#/settings/connections', 'Connections')}${head('Downloader')}<div class="two flush"><div>${skeleton(4)}${sec('', 'Jobs')}${skeleton(2)}</div>
    <div>${sec('', 'Log')}<div class="group sk ulog-sk" aria-hidden="true"></div></div></div><span class="sr" role="status">Checking Downloader</span>`;

  const row = (label, trail, cls = '') => `<div class="cell"><span>${label}</span><span class="trail ${cls}">${trail}</span></div>`;
  const job = j => {
    const [, name, code] = j.title.match(/^(.*?)\s+(S\d+E\d+)$/) || [, j.title, ''], on = j.status === 'downloading';
    const prog = Math.max(0, Math.min(100, Number(j.progress) || 0));
    return `<div class="cell lead ujob"><span class="mono sm" aria-hidden="true">${esc(initials(j.service))}</span><div><div class="t clamp2">${esc(name)}</div>
      ${on ? `<progress class="bar" value="${prog}" max="100" aria-label="${esc(j.title)}" aria-valuenow="${Math.floor(prog)}" aria-valuemin="0" aria-valuemax="100"></progress>` : ''}
      <div class="s">${code ? `<span class="num">${code}</span> · ` : ''}${esc(svc(j.service))} · ${on ? `<span class="num">${Math.floor(prog)}%</span>` : 'Queued'}</div></div>
      <button type="button" class="icon-btn" data-cancel="${esc(j.id)}" aria-label="Cancel ${esc(j.title)}">${ic('x')}</button></div>`;
  };
  // An action's row: its label, a note under it once it has answered, and its button
  const act = (label, attrs, verb, name, note = '') => `<div class="cell"><div><div>${esc(label)}</div><div class="s" data-note ${note ? '' : 'hidden'}>${note}</div></div>
    <span class="trail"><button type="button" class="btn sm" ${attrs} aria-label="${esc(name)}">${verb}</button></span></div>`;
  const tool = t => row(esc(t.name), t.installed ? `<span class="status ok">${glyph('ok', 'check')}Installed</span>`
    : t.required ? `<span class="status bad">${glyph('bad', 'x')}Missing</span>` : '<span class="status">Not Installed</span>');
  const cap = c => `<div class="cell"><div><div>${esc(c.name)}</div>${c.ok ? '' : `<div class="s">${esc(c.why)}</div>`}</div><span class="trail">${c.ok
    ? `<span class="status ok">${glyph('ok', 'check')}<span class="sr">Available</span></span>` : `<span class="status">${glyph('', 'x')}<span class="sr">Unavailable</span></span>`}</span></div>`;
  const logBox = () => logErr ? `<div class="group"><div class="inline-err">${ic('alert')}<span>${esc(logErr)}</span></div>
    <a class="cell go" href="#/settings/downloader/yaml"><span>Open downstream.yaml</span><span class="trail">${ic('chev', 'chev')}</span></a></div>`
    : `<div class="group"><pre class="log ulog" role="log" aria-label="Downloader log" tabindex="0">${esc(log)}</pre></div>`;

  const settingsForm = () => {
    if (!DS || !DS.exists || DS.read_only) return '';
    const s = DS.settings || {}, sv = DS.serve || {}, adv = new Set(DS.advanced || []);
    const tog = (k, lbl) => `<label class="cell"><span>${lbl}</span><input class="switch" type="checkbox" role="switch" name="${k}" ${s[k] ? 'checked' : ''}></label>`;
    const sel = (k, lbl, opts) => `<div class="fcell"><label for="ds-${k}">${lbl}</label><select class="field" id="ds-${k}" name="${k}">${opts.map(([v, l]) =>
      `<option value="${esc(v)}" ${v === String(s[k] ?? '') ? 'selected' : ''}>${esc(l)}</option>`).join('')}</select></div>`;
    const dec = adv.has('decryption') ? `<a class="cell go" href="#/settings/downloader/yaml"><div><div class="t">Decryption</div>
      <div class="s">Per-service map in downstream.yaml</div></div><span class="trail">Edit YAML${ic('chev', 'chev')}</span></a>`
      : sel('decryption', 'Decryption', [['shaka', 'Shaka Packager'], ['mp4decrypt', 'mp4decrypt']]);
    const note = dsNote ? `<p class="fnote ${dsNote.bad ? 'bad' : ''}" role="${dsNote.bad ? 'alert' : 'status'}">${dsNote.bad ? ic('alert') : ''}${esc(dsNote.text)}</p>` : '';
    return `<section aria-labelledby="un-s">${sec('un-s', 'Downloader Settings')}<form id="f-dlset" class="group" novalidate>
      ${field('tag', 'Group Tag', { value: s.tag || '', attrs: 'autocomplete="off" spellcheck="false"' })}
      ${tog('tag_group_name', 'Include Group Tag in Name')}${tog('tag_imdb_tmdb', 'Tag IMDb / TMDB IDs')}${dec}
      ${sel('existing_file_policy', 'Existing File Policy', [['replace', 'Replace'], ['skip', 'Skip'], ['keep_both', 'Keep Both']])}
      ${sel('tvdb_order', 'Default TVDB Order', [['', 'Default'], ['official', 'Official'], ['dvd', 'DVD'], ['absolute', 'Absolute'], ['alternate', 'Alternate'], ['regional', 'Regional']])}
      ${tog('decrypt_segments', 'Decrypt Segments')}${tog('merge_segments', 'Merge Segments')}${tog('verify_keys_before_download', 'Verify Keys Before Download')}
      ${tog('continue_downloads', 'Continue Interrupted Downloads')}${tog('title_cache_enabled', 'Title Cache Enabled')}
      ${field('title_cache_time', 'Title Cache TTL (seconds)', { type: 'number', value: String(s.title_cache_time ?? 1800), attrs: 'min="0" max="604800"' })}
      ${field('serve_max_concurrent_downloads', 'Max Concurrent Downloads', { type: 'number', value: String(sv.max_concurrent_downloads ?? 1), attrs: 'min="1" max="16"' })}
      ${field('serve_job_retention_hours', 'Job Retention (hours)', { type: 'number', value: String(sv.job_retention_hours ?? 24), attrs: 'min="1" max="720"' })}
      ${field('serve_history_limit', 'Serve History Limit', { type: 'number', value: String(sv.history_limit ?? 100), attrs: 'min="10" max="5000"' })}
      ${tog('update_checks', 'Update Checks')}${tog('debug', 'Downloader Debug')}${tog('debug_keys', 'Debug Keys')}${tog('debug_requests', 'Debug Requests')}
      <div class="cell"><span></span><button class="btn primary sm" type="submit">Save Settings</button></div></form>${note}</section>`;
  };

  function draw() {
    const local = U.mode === 'local';
    const top = `${back('#/settings/connections', 'Connections')}${head('Downloader', local ? `<button type="button" class="btn" data-restart ${restarting ? 'disabled' : ''}>${restarting
      ? working('Restarting') : `${ic('retry')}Restart`}</button>` : '')}${restartErr ? banner('bad', 'x', 'Not Restarted', esc(restartErr)) : ''}`;
    if (!U.ok || U.error) {
      return paint(root, `${top}${empty('alert', 'Can’t Reach Downloader', U.error, '<button type="button" class="btn primary" data-again>Try Again</button>', true)}`);
    }
    paint(root, `${top}<div class="two flush"><div>
      <div class="group">${restarting ? `<div class="cell"><span class="status">${working('Restarting Downloader')}</span></div>` : ''}
        ${row('Version', `<span class="num">${esc(U.version)}</span>${U.latest ? `<span class="status warn">${esc(U.latest)} Available</span>` : ''}`)}
        ${row('Runs', local ? 'Local' : `Remote · ${esc(String(U.address).replace(/^https?:\/\//, ''))}`, 'ell')}
        ${local && U.since ? row('Running Since', when(U.since), 'num') : ''}${row('Services', U.services, 'num')}
        <a class="cell go" href="#/settings/downloader/yaml"><span>downstream.yaml</span><span class="trail">${ic('chev', 'chev')}</span></a></div>
      ${settingsForm()}
      <section aria-labelledby="un-j">${sec('un-j', 'Jobs', U.jobs.length)}<div class="group">${U.jobs.map(job).join('')
        || '<div class="cell"><span class="quiet">No Jobs</span></div>'}</div></section>
      <section aria-labelledby="un-m">${sec('un-m', 'Maintenance')}<div class="group">${UPKEEP.map(([k, l, verb]) => act(l, `data-upkeep="${k}"`, verb, `${verb} ${l}`)).join('')}</div></section>
      ${used.length ? `<section aria-labelledby="un-c">${sec('un-c', 'Service Cache')}<div class="group">${used.map(t => act(svc(t), `data-cache="${esc(t)}"`, 'Clear', `Clear the ${svc(t)} cache`,
        U.errors[t] ? `${U.errors[t]} ${U.errors[t] === 1 ? 'error' : 'errors'} since serve started` : '')).join('')}</div></section>` : ''}
    </div><div>
      <section aria-labelledby="un-l">${sec('un-l', 'Log', null, logErr ? '' : '<button type="button" class="btn sm" data-log>Reload</button>')}${logBox()}</section>
      <section aria-labelledby="un-t">${sec('un-t', 'Tools')}<div class="group">${U.tools.map(tool).join('')}</div></section>
      <section aria-labelledby="un-f">${sec('un-f', 'Features')}<div class="group">${U.caps.map(cap).join('')}</div></section>
    </div></div>`);
  }

  async function load() {
    const ask = restartNext;
    restartNext = false;
    const [status, logs, cookies, dlset] = await Promise.all([api('/api/status?full=1'), api('/api/downloader/log').catch(e => e),
      api('/api/cookies').catch(() => ({ used: [] })), api('/api/downloader/settings').catch(() => null), S || state().catch(() => {})]).catch(e => [e]);
    if (!alive) return;
    if (status instanceof Error) return paint(root, failed('Downloader', 'Can’t Load Downloader', status.message));
    U = status.downloader;
    DS = dlset;
    [log, logErr] = logs instanceof Error ? ['', logs.message] : [logs.log, ''];
    used = [...cookies.used].sort((a, b) => svc(a).localeCompare(svc(b)));
    draw();
    if (ask && U.mode === 'local' && U.ok) restart();
  }

  async function restart() {
    if (!await confirmed('Restart Downloader?', 'Restart', 'Downloads running in Downloader stop.') || !alive) return;
    [restarting, restartErr] = [true, ''];
    draw();
    const answer = await api('/api/downloader/restart', {}).catch(e => e);
    if (!alive) return;
    restarting = false;
    if (!(answer instanceof Error)) return say('Downloader restarted'), load();
    restartErr = answer.message;
    draw();
    root.querySelector('.callout').focus();
  }

  // A row's action: its button says what it is doing, then the row's note says what came of it
  async function upkeep(button, path, word, done) {
    const label = button.innerHTML, name = button.getAttribute('aria-label'), note = button.closest('.cell').querySelector('[data-note]');
    Object.entries({ 'aria-disabled': 'true', 'aria-busy': 'true', 'aria-label': word }).forEach(([k, v]) => button.setAttribute(k, v));
    button.innerHTML = working(word);
    const answer = await api(path, {}).catch(e => e);
    if (!alive) return;
    button.removeAttribute('aria-disabled');
    button.removeAttribute('aria-busy');
    button.setAttribute('aria-label', name);
    button.innerHTML = label;
    const bad = answer instanceof Error, text = bad ? answer.message : answer?.freed_bytes ? `Freed ${size(answer.freed_bytes)}` : done;
    Object.assign(note, { hidden: false, className: `s ${bad ? 'bad' : 'ok-t'}`, textContent: text });
    say(text);
  }

  root.addEventListener('submit', e => {
    const form = e.target.closest('#f-dlset');
    if (!form) return;
    e.preventDefault();
    const btn = form.querySelector('[type="submit"]');
    busy(btn, 'Saving', async () => {
      const settings = {}, serve = {}, prevS = DS?.settings || {}, prevSv = DS?.serve || {};
      for (const el of form.elements) {
        if (!el.name) continue;
        if (el.name.startsWith('serve_')) {
          const k = el.name.slice(6), v = Number(el.value);
          if (v !== Number(prevSv[k])) serve[k] = v;
        } else {
          const v = el.type === 'checkbox' ? el.checked : el.type === 'number' ? Number(el.value) : el.value;
          if (v !== prevS[el.name]) settings[el.name] = v;
        }
      }
      const res = await api('/api/downloader/settings', { settings, serve, ...(DS?.base ? { base: DS.base } : {}) }, 'PUT').catch(err => err);
      if (!alive) return LATE;
      if (res instanceof Error) dsNote = { bad: true, text: res.message }, say(res.message);
      else DS = res, dsNote = { bad: false, text: res.restart ? 'Saved. Restart Downloader to apply serve changes.' : 'Saved and applied.' }, say('Downloader settings saved');
      draw();
      return LATE;
    });
  });
  root.addEventListener('click', async e => {
    const b = e.target.closest('button');
    if (!b) return;
    if (b.matches('[data-again]')) return busy(b, 'Trying Again', load);
    if (b.matches('[data-restart]')) return restart();
    const k = b.dataset.upkeep, t = b.dataset.cache;
    if (k === 'clear-cache' && !await confirmed('Clear Downloader’s Cache?', 'Clear Cache', 'Services sign in and fetch their keys again on the next download.')) return;
    if (k && alive) return upkeep(b, `/api/downloader/maintenance/${k}`, k === 'refresh-services' ? 'Refreshing' : 'Clearing', k === 'refresh-services' ? 'Reloaded' : 'Cleared');
    if (t) return upkeep(b, `/api/downloader/cache/${encodeURIComponent(t)}/clear`, 'Clearing', 'Cleared');
    if (b.matches('[data-log]')) {
      return busy(b, 'Reloading the log', async () => {
        const answer = await api('/api/downloader/log').catch(e => e);
        if (!alive) return;
        if (answer instanceof Error) [log, logErr] = ['', answer.message];
        else [log, logErr] = [answer.log, ''], say('Log reloaded');
        const box = root.querySelector('.ulog');  // gone if the screen was redrawn meanwhile
        if (logErr || !box) draw(); else box.textContent = log;  // the log is the server's plain text: never markup
        return LATE;
      });
    }
    if (b.dataset.cancel) {
      busy(b, 'Cancelling', async () => {
        const answer = await api(`/api/downloader/jobs/${encodeURIComponent(b.dataset.cancel)}/cancel`, {}).catch(e => e);
        if (!alive) return;
        if (!(answer instanceof Error)) return say('Cancelled'), load();
        b.closest('.cell').querySelector('.s.bad')?.remove();
        b.closest('.cell').querySelector('.s').insertAdjacentHTML('afterend', `<div class="s bad">${esc(answer.message)}</div>`);
        say(answer.message);
        return LATE;
      });
    }
  });
  load();
  return () => { alive = false; };
}

/* ---------- downstream.yaml: open, an earlier version, save; the password with each ---------- */
const DIFF_MAX = 6, more = n => `${n} more ${n === 1 ? 'line' : 'lines'}`;
// What a save changes, read back before the password: one block from the first changed line to the last
function changes(before, after) {
  const a = before.split('\n'), b = after.split('\n');
  let s = 0, e = 0;
  while (s < a.length && s < b.length && a[s] === b[s]) s++;
  while (e < a.length - s && e < b.length - s && a[a.length - 1 - e] === b[b.length - 1 - e]) e++;
  const was = a.slice(s, a.length - e), now = b.slice(s, b.length - e);
  if (!was.length && !now.length) return '<h3 class="subh">Changes</h3><div class="group"><div class="cell"><span class="quiet">Same as the saved file</span></div></div>';
  const block = (label, lines) => `<div class="cell"><div><div class="s">${label}</div><div class="mt diffl">${lines.length ? esc(lines.slice(0, DIFF_MAX).join('\n'))
    : '<span class="quiet">Nothing</span>'}</div>${lines.length > DIFF_MAX ? `<div class="s">and ${more(lines.length - DIFF_MAX)}</div>` : ''}</div></div>`;
  const n = Math.max(was.length, now.length);
  return `<h3 class="subh">Changes · ${n > 1 ? `Lines ${s + 1}–${s + n}` : `Line ${s + 1}`}</h3><div class="group">${block('Was', was)}${block('Now', now)}</div>`;
}

function yaml(root) {
  // Y: the file as opened or saved; shown: an earlier version on screen; note: what the last save or version answered
  let Y = null, shown = null, text = '', note = {}, alive = true;
  const reopen = { conflict: 'Changed Since You Opened It', gone: 'Version Not Available' };

  function top() {
    const { state: k, msg = '' } = note, line = (msg.match(/line (\d+)/) || [])[1], local = S?.config?.settings?.downloader_mode === 'local';
    if (k === 'invalid') return banner('bad', 'x', 'Not Saved', esc(msg), line ? `<button type="button" class="btn sm" data-line="${line}">Go to Line ${line}</button>` : '');
    if (reopen[k]) return banner('warn', 'bang', reopen[k], esc(msg), '<button type="button" class="btn sm" data-open>Reopen</button>');
    if (k === 'large') return banner('bad', 'x', 'Not Saved', esc(msg));
    if (k === 'saved') {
      return banner('ok', 'check', `Saved ${time(note.at)}`, note.restart && !local ? 'Restart Downloader where it runs to use the new serve: settings.' : '',
        note.restart && local ? '<button type="button" class="btn sm" data-restart>Restart</button>' : '');
    }
    return shown ? banner('', 'clock', `Version of ${when(shown.at)}`, 'Save to put it back.', '<button type="button" class="btn sm" data-open>Current</button>') : '';
  }
  const versions = () => `<div class="group" role="group" aria-label="Earlier versions">${Y.versions.map(v => `<button type="button" class="cell lead vrow ${shown?.id === v.id ? 'on' : ''}"
    data-version="${esc(v.id)}" ${shown?.id === v.id ? 'aria-current="true"' : ''}>${ic('clock')}<div><div class="t num">${when(v.at)}</div>
    <div class="s">${size(v.size)}</div></div></button>`).join('')}</div>`;

  function draw() {
    const locked = !Y, dirty = !locked && (text !== Y.text || !!shown);
    const acts = `<button type="button" class="btn yv-btn" data-versions ${locked ? 'disabled' : ''}>Versions</button>
      <button type="button" class="btn primary" data-save ${dirty ? '' : 'disabled'}>Save</button>`;
    const editor = locked ? '<div class="group sk editor-sk" aria-hidden="true"></div>' : `<div class="group edwrap"><textarea class="field mt editor" id="yaml-ed" spellcheck="false"
      autocapitalize="off" autocorrect="off" autocomplete="off" wrap="off" aria-label="downstream.yaml" ${note.state === 'invalid' ? 'aria-invalid="true"' : ''}>\n${esc(text)}</textarea>
      <div class="edbar"><span class="mt ell">${esc(Y.path)}</span><span class="num" data-caret>Line 1, Column 1</span>
      <span class="edited" ${text === Y.text ? 'hidden' : ''}>Edited</span></div></div>`;
    paint(root, `${back('#/settings/downloader', 'Downloader')}${head('downstream.yaml', acts)}${top()}<div class="yaml"><div>${editor}</div>
      <aside class="yv-side" aria-labelledby="yv-h"><div class="sec"><h2 id="yv-h">Versions</h2></div>${locked ? skeleton(3) : versions()}</aside></div>`);
  }
  // After a sheet that answered: a banner that needs acting on takes focus, else the editor; cancelled, focus stays on its opener
  const settle = d => d.addEventListener('close', () => alive && d.returnValue === 'ok'
    && (note.state !== 'saved' && root.querySelector('.callout') || root.querySelector('#yaml-ed'))?.focus(), { once: true });

  function open() {
    const d = withPassword('downstream.yaml', 'Open', async password => {
      let file;
      try {
        file = await api('/api/downloader/config-file/open', { password });
      } catch (e) {
        if (e.status !== 404 || !alive) throw e;
        return paint(root, `${back('#/settings/downloader', 'Downloader')}${head('downstream.yaml')}${empty('file', 'No downstream.yaml', e.message)}`);
      }
      if (!alive) return;
      [Y, text, shown, note] = [file, file.text, null, {}];
      draw();
    });
    // Cancelled before the file was ever opened: back where it was asked from
    d.addEventListener('close', () => { if (alive && !Y && d.returnValue !== 'ok') location.hash = '#/settings/downloader'; }, { once: true });
    settle(d);
  }

  function version(v) {
    settle(withPassword('Open This Version', 'Open', async password => {
      const answer = await api('/api/downloader/config-file/version', { password, id: v.id }).catch(e => e);
      if (!alive) return;
      if (answer instanceof Error && answer.status !== 404) throw answer;
      [shown, note] = answer instanceof Error ? [null, { state: 'gone', msg: answer.message }] : [{ ...v, text: answer.text }, {}];
      if (shown) text = shown.text;
      draw();
    }));
  }

  function store() {
    const typed = root.querySelector('#yaml-ed').value;
    settle(withPassword('Save downstream.yaml', 'Save', async password => {
      const answer = await api('/api/downloader/config-file/save', { password, text: typed, base: Y.base }).catch(e => e);
      if (!alive) return;
      if (answer instanceof Error) {
        if (answer.status === 403 || ![400, 409].includes(answer.status)) throw answer;
        [text, note] = [typed, { state: answer.status === 409 ? 'conflict' : /too large/.test(answer.message) ? 'large' : 'invalid', msg: answer.message }];
      } else {
        [Y, text, shown, note] = [{ ...Y, text: typed, base: answer.base, versions: answer.versions }, typed, null, { state: 'saved', at: Date.now(), restart: answer.restart }];
        say('downstream.yaml saved');
      }
      draw();
    }, changes(Y.text, typed)));
  }

  function goLine(n) {
    const ed = root.querySelector('#yaml-ed'), at = ed.value.split('\n').slice(0, n - 1).join('\n').length + (n > 1 ? 1 : 0);
    ed.focus();
    ed.setSelectionRange(at, at);
    ed.scrollTop = (n - 1) * parseFloat(getComputedStyle(ed).lineHeight) - ed.clientHeight / 3;
    caret(ed);
  }
  function caret(ed) {
    const before = ed.value.slice(0, ed.selectionStart).split('\n');
    root.querySelector('[data-caret]').textContent = `Line ${before.length}, Column ${before.at(-1).length + 1}`;
  }

  root.addEventListener('input', e => {
    if (e.target.id !== 'yaml-ed') return;
    text = e.target.value;
    root.querySelector('.edited').hidden = text === Y.text;
    root.querySelector('[data-save]').disabled = text === Y.text && !shown;
    caret(e.target);
  });
  for (const type of ['keyup', 'click']) root.addEventListener(type, e => e.target.id === 'yaml-ed' && caret(e.target));
  root.addEventListener('click', e => {
    const b = e.target.closest('button');
    if (!b) return;
    if (b.matches('[data-open]')) open();
    if (b.matches('[data-save]')) store();
    if (b.dataset.line) goLine(Number(b.dataset.line));
    if (b.dataset.version) version(Y.versions.find(v => v.id === b.dataset.version));
    if (b.matches('[data-restart]')) [restartNext, location.hash] = [true, '#/settings/downloader'];
    if (b.matches('[data-versions]')) {  // a phone's list of them: one picked asks for the password in the same sheet
      sheet('Versions', versions()).querySelector('form').addEventListener('click', e => {
        const v = e.target.closest('[data-version]');
        if (v) version(Y.versions.find(x => x.id === v.dataset.version));
      });
    }
  });
  draw();
  if (!S) state().catch(() => {});
  open();
  return () => { alive = false; };
}
