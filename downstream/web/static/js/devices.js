// Decryption devices (GET /api/cdm): the device files on this server, the remote ones, and which device each service uses.
// A device file goes up as base64 read by the browser and is never kept by the page; a remote device's secret is never shown.
import { S, api, banner, busy, confirmed, day, empty, esc, failed, field, glyph, ic, paint, say, sheet, skeleton, state, svc, values, when } from 'app';

const back = `<div class="navrow narrow-only"><a class="back" href="#/services">${ic('back')}Services</a></div>`;
const head = (acts = '') => `${back}<div class="titlebar pg"><h1 class="large" id="view-h">Devices</h1>${acts && `<div class="tb-acts">${acts}</div>`}</div>`;
const sec = (id, title, n = null) => `<div class="sec"><h2 id="${id}">${title}${n === null ? '' : ` <span class="n num">${n}</span>`}</h2></div>`;
const NAME = /^[A-Za-z0-9][\p{L}\p{N}_.@ -]{0,150}$/u;  // cdm.NAME: Python's \w takes any letter or digit, not only ASCII
const KINDS = [['decrypt_labs', 'Decrypt Labs'], ['widevine', 'Widevine, pywidevine serve'], ['playready', 'PlayReady, remote']];
const key = d => `${d.kind}:${d.name}`;
const find = (o, tag) => o?.[Object.keys(o || {}).find(k => k.toLowerCase() === tag.toLowerCase())];
const option = (v, l, cur) => `<option value="${esc(v)}" ${v === cur ? 'selected' : ''}>${esc(l)}</option>`;
// The file as base64, read here: its bytes go to the server once and are not kept
const base64 = file => new Promise((resolve, reject) => {
  const r = new FileReader();
  r.onload = () => resolve(String(r.result).split(',')[1] || '');
  r.onerror = () => reject(new Error('The file could not be read: pick it again'));
  r.readAsDataURL(file);
});

export function render(root) {
  let D, R = null, alive = true, tab = 'devices', q = '', st = {}, errs = {}, addErr = '', refused = '', asked = 0, took = 0, testingAll = false;
  const take = (answer, mine) => { if (mine > took) [D, took] = [answer, mine]; };
  const named = tag => tag === 'default' ? 'Default' : svc(D?.services.find(t => t.toLowerCase() === tag.toLowerCase()) || tag);
  const users = used => used.length ? esc(used.map(named).join(', ')) : 'Nothing';
  root.innerHTML = `${head()}${skeleton(3)}${skeleton(2)}<span class="sr" role="status">Loading devices</span>`;

  const test = (d, busyNow) => {
    if (busyNow) return `<span class="status"><span class="spin" aria-hidden="true"></span>${busyNow}</span>`;
    const t = d.test;
    if (!t) return '<div class="status">Not Tested</div>';
    if (t.ok) return `<div class="status ok">${glyph('ok', 'check')}Passed · ${when(t.at)} · ${esc(t.keys)} ${t.keys === 1 ? 'key' : 'keys'}</div>`;
    return `<div class="status bad">${glyph('bad', 'x')}${t.revoked ? 'Revoked' : 'Failed'} · ${when(t.at)}</div>${t.error ? `<div class="s">${esc(t.error)}</div>` : ''}`;
  };
  const card = (d, i, ro) => {
    const info = d.info || {}, k = key(d), on = st[k], off = on || ro ? 'disabled' : '';
    const what = [d.kind, d.type, d.level].filter(Boolean).join(' · '), model = [info.company, info.model].filter(Boolean).join(' ');
    return `<section class="svc dev" aria-labelledby="dv-${i}"><div class="svc-h"><span class="mono" aria-hidden="true">${d.kind === 'PlayReady' ? 'PR' : 'WV'}</span>
      <div><h2 id="dv-${i}" class="mt">${esc(d.name)}</h2><div class="s">${esc(what)}${model ? ` · ${esc(model)}` : ''}</div>${test(d, on)}</div></div>
      <div class="ck"><div><div>Used By</div><div class="s">${users(d.used_by)}</div></div></div>
      ${info.expires ? `<div class="ck"><div><div>Certificate</div><div class="s">Expires ${day(info.expires)}</div></div></div>` : ''}
      ${errs[k] ? `<p class="fnote bad" role="alert">${ic('alert')}${esc(errs[k])}</p>` : ''}
      <div class="acts"><button type="button" class="btn sm" data-test="${i}" aria-label="Test ${esc(d.name)}" ${off}>Test</button>
      ${info.reprovisionable ? `<button type="button" class="btn sm" data-reprov="${i}" aria-label="Reprovision ${esc(d.name)}" ${off}>Reprovision</button>` : ''}
      <button type="button" class="icon-btn trash" data-del="${i}" aria-label="Delete ${esc(d.name)}" ${off}>${ic('trash')}</button></div></section>`;
  };
  const remote = (r, i, ro) => `<section class="svc dev" aria-labelledby="rm-${i}"><div class="svc-h"><span class="mono" aria-hidden="true">${ic('cloud')}</span>
    <div><h2 id="rm-${i}" class="mt">${esc(r.name)}</h2><div class="s">${esc(r.label || r.type)}${r.device_name ? ` · ${esc(r.device_name)}` : ''}</div>
    ${r.host ? `<div class="s mt">${esc(r.host.replace(/^https?:\/\//, ''))}</div>` : ''}</div></div>
    <div class="ck"><div><div>Used By</div><div class="s">${users(r.used_by)}</div></div><div class="trail">${r.has_secret ? 'Secret Saved' : 'No Secret'}</div></div>
    <div class="acts"><button type="button" class="btn sm" data-remote="${i}" aria-label="Edit ${esc(r.name)}" ${ro || !r.editable ? 'disabled' : ''}>Edit</button>
    <button type="button" class="icon-btn trash" data-remdel="${i}" aria-label="Delete ${esc(r.name)}" ${ro ? 'disabled' : ''}>${ic('trash')}</button></div></section>`;
  // Dual-DRM routing: Widevine + PlayReady slots, preferred order, No CDM, Default fallback.
  // Only truly advanced nested CDM dicts (r.advanced) stay read-only via downstream.yaml.
  const routes = ro => {
    const routable = [...D.devices, ...D.remote].filter(d => d.routable !== false && NAME.test(d.name) && d.name !== 'none');
    const byKind = kind => [...new Set(routable.filter(d => String(d.kind || d.type || '').toLowerCase().includes(kind)).map(d => d.name))];
    const wvNames = byKind('widevine'), prNames = byKind('playready');
    const otherNames = [...new Set(routable.map(d => d.name).filter(n => !wvNames.includes(n) && !prNames.includes(n)))];
    const wvPool = [...wvNames, ...otherNames], prPool = [...prNames, ...otherNames];
    const row = tag => {
      const r = find(R?.routes || D.routes, tag);
      if (r?.advanced) {
        return `<a class="cell go" href="#/settings/downloader/yaml"><div><div>${esc(named(tag))}</div><div class="s">${esc((r.devices || []).join(' or '))}</div></div>
          <span class="trail">In downstream.yaml${ic('chev', 'chev')}</span></a>`;
      }
      const wv = r?.widevine || '', pr = r?.playready || '', pref = r?.preferred || (wv ? 'widevine' : pr ? 'playready' : 'widevine');
      const noCdm = !!r?.no_cdm, dis = ro || noCdm ? 'disabled' : '', blank = tag === 'default' ? 'Not Set' : 'Default';
      const mkOpts = (pool, cur) => {
        const list = [['', blank], ...pool.map(n => [n, n])];
        if (cur && !list.some(([v]) => v === cur)) list.push([cur, cur]);
        return list.map(([v, l]) => option(v, l, cur)).join('');
      };
      const id = esc(tag.toLowerCase().replace(/[^a-z0-9_-]/g, '_')), nm = esc(named(tag));
      return `<div class="rrow" data-rrow="${esc(tag)}"><div class="rrow-h"><span class="t">${nm}</span>
        ${tag === 'default' ? '' : `<label class="rrow-nocdm"><input class="tick" type="checkbox" data-r-nocdm="${esc(tag)}" aria-label="No CDM for ${nm}" ${
          noCdm ? 'checked' : ''} ${ro ? 'disabled' : ''}><span>No CDM</span></label>`}</div>
        <div class="rrow-grid"><div class="rrow-f"><label for="rw-${id}">Widevine</label><select class="field inline" id="rw-${id}" data-r-wv="${esc(tag)}"
          aria-label="Widevine for ${nm}" ${dis}>${mkOpts(wvPool, wv)}</select></div>
        <div class="rrow-f"><label for="rp-${id}">PlayReady</label><select class="field inline" id="rp-${id}" data-r-pr="${esc(tag)}"
          aria-label="PlayReady for ${nm}" ${dis}>${mkOpts(prPool, pr)}</select></div>
        <div class="rrow-f"><label for="ro-${id}">Preferred</label><select class="field inline" id="ro-${id}" data-r-pref="${esc(tag)}"
          aria-label="Preferred DRM for ${nm}" ${dis}>${option('widevine', 'Widevine', pref)}${option('playready', 'PlayReady', pref)}</select></div></div></div>`;
    };
    return ['default', ...[...D.services].sort((a, b) => svc(a).localeCompare(svc(b)))].map(row).join('');
  };

  function draw() {
    const ro = D.read_only, n = D.devices.length + D.remote.length, k = q.trim().toLowerCase();
    const match = x => !k || [x.name, x.kind, x.type, x.level, x.host, ...(x.used_by || []).map(named)].filter(Boolean).some(v => String(v).toLowerCase().includes(k));
    const local = D.devices.map((d, i) => [d, i]).filter(([d]) => match(d));
    const rem = D.remote.map((r, i) => [r, i]).filter(([r]) => match(r));
    const acts = `${D.devices.length ? `<button type="button" class="btn" data-test-all ${testingAll ? 'disabled' : ''}>${testingAll ? 'Testing…' : 'Test All'}</button>` : ''}
      <label class="btn ${ro ? 'off' : ''}">${ic('plus')}Add Device<input type="file" class="sr" accept=".wvd,.prd" data-add ${ro ? 'disabled' : ''}></label>
      <button type="button" class="btn" data-remote="" ${ro ? 'disabled' : ''}>Add Remote</button>`;
    const notes = `${addErr ? banner('bad', 'x', 'Not Added', esc(addErr)) : ''}${refused ? banner('bad', 'x', 'Not Saved', esc(refused)) : ''}`;
    if (!n) return paint(root, `${head(acts)}${notes}${empty('chip', 'No Decryption Devices', 'Add a Widevine .wvd or PlayReady .prd file, or a remote device.')}`);
    const seg = `<fieldset class="dv-seg"><legend class="sr">Show</legend><div class="seg">${[['devices', `Devices <span class="n num">${n}</span>`], ['use', 'In Use']]
      .map(([v, l]) => `<label><input type="radio" name="dvtab" value="${v}" data-tab ${v === tab ? 'checked' : ''}><span>${l}</span></label>`).join('')}</div></fieldset>`;
    const readOnly = banner('warn', 'bang', 'Read Only', 'DownStream can’t change the devices in downstream.yaml safely: change them there by hand.',
      '<a class="btn sm" href="#/settings/downloader/yaml">Open</a>');
    const searchBox = `<div class="dv-find"><input class="field" type="search" data-dev-search aria-label="Filter devices" placeholder="Filter devices" value="${esc(q)}"
      autocomplete="off" spellcheck="false"></div>`;
    paint(root, `${head(acts)}${ro ? readOnly : ''}${D.details_error ? banner('warn', 'bang', 'Not Described or Tested', esc(D.details_error)) : ''}
      ${notes}${seg}<div class="devcols"><div class="dv-list">${searchBox}<section aria-labelledby="dv-l">${sec('dv-l', 'On This Server', local.length)}
      <div class="svc-grid one">${local.map(([d, i]) => card(d, i, ro)).join('') || '<div class="group"><div class="cell"><span class="quiet">No matching devices</span></div></div>'}
      </div></section>${D.remote.length ? `<section aria-labelledby="dv-r">${sec('dv-r', 'Remote', rem.length)}
        <div class="svc-grid one">${rem.map(([r, i]) => remote(r, i, ro)).join('') || '<div class="group"><div class="cell"><span class="quiet">No matching remote devices</span></div></div>'}
        </div></section>` : ''}</div><div class="dv-use"><section aria-labelledby="dv-u">${sec('dv-u', 'In Use')}<div class="group">${routes(ro)}</div></section></div></div>`);
  }
  function redraw(at = '') {
    const selStart = root.querySelector('[data-dev-search]') === document.activeElement ? document.activeElement.selectionStart : null;
    draw();
    const el = at ? root.querySelector(at) : null;
    if (selStart != null && !at) {
      const box = root.querySelector('[data-dev-search]');
      box?.focus();
      box?.setSelectionRange(selStart, selStart);
      return;
    }
    (el || ((addErr || refused) ? root.querySelector('.callout') : null))?.focus();
  }

  async function load() {
    const [answer, routeAns] = await Promise.all([api('/api/cdm').catch(e => e), api('/api/cdm/routes').catch(() => null), S || state().catch(() => {})]);
    if (!alive) return;
    if (answer instanceof Error) return paint(root, failed('Devices', 'Can’t Load Devices', answer.message));
    if (!answer.folder) {
      return paint(root, `${head()}${empty('alert', 'Can’t Read the Devices', answer.error, '<button type="button" class="btn primary" data-again>Try Again</button>', true)}`);
    }
    D = answer, R = routeAns;
    draw();
  }

  async function change(path, body, { ok, bad, at = '', okAt = at }) {
    const mine = ++asked, answer = await api(path, body).catch(e => e);
    if (!alive) return;
    if (answer instanceof Error) return bad(answer.message), say(answer.message), redraw(at);
    if (path === '/api/cdm/route') {
      if (mine > took) R = answer;
      const fresh = await api('/api/cdm').catch(() => null);
      if (!alive) return;
      if (fresh) take(fresh, mine);
      else if (mine > took && answer.routes) [D, took] = [{ ...D, routes: answer.routes, map: answer.map ?? D.map }, mine];
    } else {
      if (mine > took) R = null;
      take(answer, mine);
    }
    say(ok);
    redraw(okAt);
  }

  async function add(input) {
    const file = input.files[0];
    if (!file) return;
    input.value = '';  // the same file can be picked again; the page keeps nothing of it
    [addErr, refused] = ['', ''];
    try {
      await change('/api/cdm/add', { filename: file.name, data: await base64(file) }, { ok: `${file.name} added`, bad: m => { addErr = m; } });
    } catch (e) {
      if (alive) addErr = e.message, redraw();
    }
  }

  // A device's own action: its card waits; the answer goes to the device as now listed, which another action may have redrawn
  async function run(attr, d, word, path, body, ok) {
    const k = key(d), at = () => `[${attr}="${D.devices.findIndex(x => key(x) === k)}"]`;
    st[k] = word;
    delete errs[k];
    redraw(at());
    say(`${word} ${d.name}`);
    const mine = ++asked, answer = await api(path, body).catch(e => e);
    if (!alive) return;
    delete st[k];
    if (answer instanceof Error) errs[k] = answer.message, say(answer.message);
    else ok(answer, D.devices.find(x => key(x) === k), mine);
    redraw(at());
  }

  function remoteSheet(r) {
    const kind = r ? r.type : 'decrypt_labs';
    const d = sheet(r ? r.name : 'Remote Device', `<div class="group">${field('name', 'Name', { value: r?.name, attrs: 'autocomplete="off" spellcheck="false" required' })}
      <div class="fcell"><label for="rm-kind">Kind</label><select class="field" id="rm-kind" name="type">${KINDS.map(([v, l]) => option(v, l, kind)).join('')}</select></div>
      ${field('host', 'Host', { value: r?.host, type: 'url', attrs: 'autocomplete="off" spellcheck="false" placeholder="https://"' })}
      ${field('secret', 'Secret', { type: 'password', attrs: `autocomplete="off" ${r?.has_secret ? 'placeholder="••••••••••"' : ''}` })}
      ${field('device_name', 'Device Name', { value: r?.device_name, attrs: 'autocomplete="off" spellcheck="false" placeholder="L1"' })}</div>`, {
      action: 'Save',
      submit: async form => {
        // what the form does not show of an edited one goes back as it was, unless its kind changed: a save never resets it
        const v = values(form), same = r && v.type === r.type;
        const kept = Object.fromEntries(['device_type', 'system_id', 'security_level'].filter(k => same && r[k] !== undefined).map(k => [k, r[k]]));
        const mine = ++asked, answer = await api('/api/cdm/remote-save', { form: { ...kept, ...v }, was: r?.name || null });
        if (!alive) return;
        take(answer, mine);
        R = null;
        [refused, addErr] = ['', ''];
        say(`${values(form).name} saved`);
        draw();
      } });
    const form = d.querySelector('form'), save = d.querySelector('.primary');
    const check = () => { const v = values(form);  // form.name is the form's own name: its fields are read by values()
      save.setAttribute('aria-disabled', String(!v.name.trim() || (!v.host.trim() && v.type !== 'decrypt_labs'))); };
    form.addEventListener('input', check);
    check();
  }

  root.addEventListener('input', e => {
    if (e.target.matches('[data-dev-search]')) {
      q = e.target.value;
      redraw();
    }
  });
  root.addEventListener('change', e => {
    const t = e.target;
    if (t.matches('[data-tab]')) tab = t.value;
    if (t.matches('[data-add]')) add(t);
    const rrow = t.closest('[data-rrow]');
    if (rrow && t.matches('[data-r-wv], [data-r-pr], [data-r-pref], [data-r-nocdm]')) {
      const tag = rrow.dataset.rrow;
      const noCdm = !!rrow.querySelector('[data-r-nocdm]')?.checked;
      const wv = rrow.querySelector('[data-r-wv]').value || null;
      const pr = rrow.querySelector('[data-r-pr]').value || null;
      const pref = rrow.querySelector('[data-r-pref]').value || null;
      [refused, addErr] = ['', ''];
      t.disabled = true;
      const at = `[data-rrow="${CSS.escape(tag)}"] select, [data-rrow="${CSS.escape(tag)}"] input`;
      if (!noCdm && !wv && !pr) {
        change('/api/cdm/choose', { service: tag, device: null }, { ok: `${named(tag)}: Default`, bad: m => { refused = m; }, at });
      } else {
        const body = noCdm ? { service: tag, no_cdm: true } : { service: tag, widevine: wv, playready: pr, preferred: wv && pr ? pref : (wv ? 'widevine' : 'playready'), no_cdm: false };
        change('/api/cdm/route', body, { ok: `${named(tag)} updated`, bad: m => { refused = m; }, at });
      }
    }
  });
  root.addEventListener('click', async e => {
    const b = e.target.closest('button');
    if (!b || b.disabled) return;
    if (b.matches('[data-again]')) return busy(b, 'Trying Again', load);
    if (b.matches('[data-test-all]')) {
      testingAll = true;
      draw();
      for (const dev of [...D.devices]) {
        if (!alive) break;
        await run('data-test', dev, 'Testing', '/api/cdm/test', { kind: dev.kind, name: dev.name }, (t, now) => { if (now) now.test = t; });
      }
      testingAll = false;
      if (alive) say('All devices tested'), draw();
      return;
    }
    if ('remote' in b.dataset) return remoteSheet(D.remote[b.dataset.remote] || null);
    const d = D.devices[b.dataset.test ?? b.dataset.reprov ?? b.dataset.del], r = D.remote[b.dataset.remdel];
    if (b.dataset.test) {
      return run('data-test', d, 'Testing', '/api/cdm/test', { kind: d.kind, name: d.name }, (t, now) => {
        if (now) now.test = t;
        say(t.ok ? `${d.name} passed` : `${d.name}: ${t.revoked ? 'revoked' : 'failed'}`);
      });
    }
    if (b.dataset.reprov) {
      if (!await confirmed(`Reprovision ${d.name}?`, 'Reprovision', 'DownStream keeps a copy of the current file first.', false) || !alive) return;
      return run('data-reprov', d, 'Reprovisioning', '/api/cdm/reprovision', { name: d.name }, (answer, now, mine) => {
        take(answer.state, mine);
        say(`${d.name} reprovisioned; the old file is kept`);
      });
    }
    if (d || r) {
      const name = (d || r).name;
      if (!await confirmed(`Delete ${name}?`, 'Delete') || !alive) return;
      [refused, addErr] = ['', ''];
      if (d) delete errs[key(d)];
      const bad = d ? m => { errs[key(d)] = m; } : m => { refused = m; };
      return change(d ? '/api/cdm/delete' : '/api/cdm/remote-delete', d ? { name, kind: d.kind, folder: d.folder } : { name },
        { ok: `${name} deleted`, bad, at: d ? `[data-del="${b.dataset.del}"]` : '', okAt: '' });
    }
  });
  load();
  return () => { alive = false; };
}
