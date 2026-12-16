// Services: those connected (in use, with cookies or signed in), how their last check went, their sign-in and cookies; then the rest, to connect
import { LATE, activation, api, busy, confirmed, copy, day, empty, esc, failed, field, glyph, goRow, ic, paint, say, sheet, signIns, skeleton, when } from 'app';

const STAGES = { search: 'Search', list: 'Listing', tracks: 'Tracks' };  // servicecheck.py STAGES
const ENDED = ['authenticated', 'timed_out', 'cancelled', 'error'];  // backend.py TERMINAL_AUTHENTICATION_STATES
const wait = ms => new Promise(go => setTimeout(go, ms));
// How a sign-in ended, as the server words it: a code, such as authentication_rejected
const ending = s => (s.failure || s.state).replace(/_/g, ' ').replace(/^./, c => c.toUpperCase());
// A sheet that only tells: the server's words, and Done
const told = (title, text) => sheet(title, `<p class="fnote bad" role="alert">${ic('alert')}${esc(text)}</p>`, { cancel: '', action: 'Done' });
// A phone's way to Devices, at the end of Services in every state: wide, the sidebar lists it
const more = `<nav class="group ways narrow-only" aria-label="More services">${goRow('#/services/devices', 'Devices')}</nav>`;
const kept = f => f.unreadable ? 'Unreadable' : f.expired ? 'Expired' : f.expires ? `Expires ${day(f.expires * 1000)}` : 'Session';

export function render(root, { query = '' } = {}) {
  let S = null, alive = true, names = null, following = false, signing = '';  // signing: the one service signing in
  // A sign-in asked for elsewhere (#/services?signin=<tag>&return=<hash>), opened once loaded; signed in, the screen
  // goes back where it was asked. Asked once: the address drops it, so a reload does not ask again
  const asked = new URLSearchParams(query);
  if (query) history.replaceState(history.state, '', '#/services');
  let start = asked.get('signin') || '', back = { service: start, returnHash: asked.get('return') };
  if (!start || !/^#\/[\w/-]*$/.test(back.returnHash)) back = null;
  const parts = t => { const i = t.indexOf('@'); return i < 0 ? [t, ''] : [t.slice(0, i), t.slice(i + 1)]; };
  const name = t => { const [tag, b] = parts(t); return b ? `${S.names[tag] || tag} (${b})` : S.names[tag] || tag; };
  const on = t => { const [tag] = parts(t); return S.cookies.used.includes(tag) || S.cookies.files[tag]?.length || S.auth[t]?.state === 'validated'; };
  // The way back, for the service just connected: kept until sign-in or cookie save completes
  const home = t => back && (back.service === t || back.service === parts(t)[0]) ? back.returnHash : '';
  const head = (check = '') => `<div class="titlebar"><h1 class="large" id="view-h">Services</h1>${check}</div>`;
  // Check All: off until the screen loads and while no service has managed series, and at work, named Checking, while a check runs
  const checkAll = (state = '') => state === 'running'
    ? '<button class="btn" type="button" data-checkall aria-busy="true"><span class="spin" aria-hidden="true"></span>Checking</button>'
    : `<button class="btn" type="button" data-checkall ${state === 'off' ? 'aria-disabled="true"' : ''}>Check All</button>`;
  root.innerHTML = `${head(checkAll('off'))}<div class="svc-grid">${skeleton(3)}${skeleton(3)}${skeleton(2)}</div>${more}
    <span class="sr" role="status">Loading services</span>`;

  // A refusal of what was just pressed, in the server's words, under the heading: an alert, so it is heard
  function oops(error) {
    const note = root.querySelector('[data-err]');
    if (note) note.innerHTML = `${ic('alert')}${esc(error.message)}`;
  }

  function status(t) {
    const [tag] = parts(t), a = S.auth[t] || {}, check = S.checks.services[tag], used = S.cookies.used.includes(tag);
    const line = text => text ? `<div class="s">${esc(text)}</div>` : '';
    const signed = a.state === 'validated' && a.validated_at ? `Signed in ${day(a.validated_at)}` : a.state === 'anonymous' ? 'No sign-in needed' : '';
    if (!on(t)) return a.needs_user_action ? `<div class="status warn">${glyph('warn', 'bang')}Needs Sign-In</div>` : line(signed);
    if (check?.ok === false) {
      const stage = check.failed[0];
      return `<div class="status bad">${glyph('bad', 'x')}${STAGES[stage]} Failed · ${when(check.checked)}</div>${line(check.stages[stage]?.message)}`;
    }
    if (a.needs_user_action) return `<div class="status warn">${glyph('warn', 'bang')}Needs Sign-In</div>`;
    if (check?.ok) return `<div class="status ok">${glyph('ok', 'check')}Passed · ${when(check.checked)}</div>${line(signed)}`;
    if (!used) return `<div class="status ok">${glyph('ok', 'check')}Connected</div>${line(signed)}`;
    return `<div class="status">Not Checked</div>${line(signed)}`;
  }

  function card(t) {
    const [tag, backend] = parts(t), n = esc(name(t)), methods = S.methods[t] || [];
    const waits = S.busy.authentication_setups.some(s => s.service === tag && (s.backend || '') === backend && !ENDED.includes(s.state))
      || S.busy.approvals.some(a => a.service === tag && !a.run);
    const hot = S.auth[t]?.needs_user_action || waits ? 'primary' : '';
    const files = (S.cookies.files[tag] || []).map(f => `<div class="ck"><div><div>Cookies${f.profile ? ` · ${esc(f.profile)}` : ''}</div>
      <div class="s ${f.unreadable || f.expired ? 'bad' : ''}">${kept(f)}</div></div>
      <button class="icon-btn" type="button" data-delete="${esc(f.profile)}" aria-label="Delete Cookies${f.profile ? ` (${esc(f.profile)})` : ''} for ${n}">
      ${ic('trash')}</button></div>`).join('');
    const sign = signing === t ? 'aria-busy="true"' : signing ? 'aria-disabled="true"' : '';
    const acts = (methods.includes('cookies') ? `<button class="btn sm ${hot}" type="button" data-cookies aria-label="Add Cookies for ${n}">Add Cookies</button>` : '')
      + (methods.some(m => m !== 'cookies') ? `<button class="btn sm ${hot}" type="button" data-signin aria-label="Sign In to ${n}" ${sign}>${
        signing === t ? '<span class="spin"></span>' : 'Sign In'}</button>` : '');
    return `<section class="svc" aria-labelledby="svc-${esc(t)}" data-service="${esc(t)}"><div class="svc-h">
      <span class="mono" aria-hidden="true">${esc(name(t).split(/\s+/).map(w => w[0]).join('').slice(0, 2).toUpperCase())}</span>
      <div><h3 id="svc-${esc(t)}">${n}</h3>${status(t)}</div></div>${files}
      ${waits ? `<div class="ck"><div class="status warn">${glyph('warn', 'clock')}Sign-in waiting for you</div></div>` : ''}
      ${acts ? `<div class="acts">${acts}</div>` : ''}</section>`;
  }

  // The screen as S has it; focus goes to what `at` names, if it is there
  function draw(at = '') {
    const all = [...new Set([...S.cookies.used, ...Object.keys({ ...S.methods, ...S.auth, ...S.cookies.files })])].toSorted((a, b) => name(a).localeCompare(name(b)));
    if (!all.length) return paint(root, `${head()}${empty('key', 'No Services', '')}${more}`);
    const group = (id, h, list) => list.length ? `<section aria-labelledby="${id}"><div class="sec"><h2 id="${id}">${h}</h2></div>
      <div class="svc-grid">${list.map(card).join('')}</div></section>` : '';
    const refused = S.downloader.proxy_refused;
    paint(root, `${head(checkAll(S.checks.running ? 'running' : S.cookies.used.length ? '' : 'off'))}<p class="fnote bad" data-err role="alert"></p>${refused ? `<div class="group proxies">
      <div class="banner">${glyph('warn lg', 'shield')}<div><div class="t">Downloader Refused Its Proxies</div><div class="s">${when(refused)}</div></div>
      <button class="btn sm" type="button" data-allow>Allow</button></div></div>` : ''}
      ${group('connected', 'Connected', all.filter(on))}${group('available', 'Available Services', all.filter(t => !on(t)))}${more}`);
    const target = at ? root.querySelector(at) : null;
    if (target?.matches('h1')) target.tabIndex = -1;
    target?.focus();
  }

  // Everything the screen shows, asked again and drawn; nothing once the screen has gone
  async function load(at = '') {
    if (!alive) return;
    names ??= api('/api/state').then(state => state.service_names, () => ({}));  // names only: Sonarr down leaves the tags
    let status, cookies, checks, now;
    try {
      [status, cookies, checks, now, S] = await Promise.all([api('/api/status?auth=1'), api('/api/cookies'), api('/api/service-checks'),
        api('/api/busy'), names.then(n => ({ names: n }))]);
    } catch (e) {
      if (alive) paint(root, failed('Services', 'Can’t Load Services', e.message) + more);
      return;
    }
    if (!alive) return;
    if (!status.downloader.ok) return paint(root, failed('Services', 'Can’t Reach Downloader', status.downloader.error) + more);
    Object.assign(S, { downloader: status.downloader, auth: status.authentication, methods: status.authentication_methods, cookies, checks, busy: now });
    signIns(status.authentication);
    draw(at);
    if (checks.running) follow();
    // Of the keys asked for (the service, or one backend), the one that needs a sign-in, the very key asked first
    const keys = start ? Object.keys(S.methods).filter(k => k === start || k.startsWith(`${start}@`)).sort((a, b) => (b === start) - (a === start)) : [],
      t = keys.find(k => S.auth[k]?.needs_user_action) || keys[0] || start;
    start = '';
    if (parts(t)[1] || S.methods[t]?.some(m => m !== 'cookies')) signIn(t);
    else if (S.methods[t]?.includes('cookies')) addCookies(t);
    else if (t) told(name(t), `${name(t)} has no sign-in here.`);
  }

  // A check running, followed until the server says it ended (a poll that fails is asked again), then what it found
  async function follow() {
    if (following) return;
    following = true;
    while (S.checks.running) {
      await wait(2000);
      if (!alive) return;
      S.checks = await api('/api/service-checks').catch(() => S.checks);
    }
    following = false;
    await load(document.activeElement === root.querySelector('[data-checkall]') ? '[data-checkall]' : '');
    say('Check finished');
  }

  function addCookies(t) {
    if (S.cookies.error) return told(`${name(t)} Cookies`, S.cookies.error);  // its folder unseen: the server says why
    const [tag] = parts(t), d = sheet(`${name(t)} Cookies`, `<div class="group">${field('profile', 'Profile', { attrs: 'placeholder="Default" autocomplete="off"' })}
      ${field('text', 'Cookies', { type: 'textarea' })}</div>`, {
      action: 'Save',
      submit: pasted => api('/api/cookies', { service: tag, profile: pasted.profile.value.trim(), text: pasted.text.value }),
    });
    const form = d.querySelector('form');
    d.addEventListener('close', async () => {
      if (d.returnValue !== 'ok' || !form.isConnected) return;
      say('Cookies saved');
      const to = home(t);
      if (to) { back = null; return void (location.hash = to); }
      await load(`[data-service="${CSS.escape(t)}"] [data-cookies]`);
    }, { once: true });
  }

  // A sign-in, one at a time, followed until it ends. Its sheet shows what it asks (a code to type, or a device to
  // approve) while it asks; Cancel, Esc or leaving the screen ends it on the server too. Any end but signed in shows why.
  async function signIn(t) {
    if (signing) return;
    const [tag, backend] = parts(t);
    // A worker signs in on its own machine: this server's sign-in starts only its own downloader's (sync.py refuses a backend)
    if (backend) return told(name(t), `Sign in to ${S.names[tag] || tag} on the ${backend} worker. This server signs in only its own downloader.`);
    const url = `/api/downloader/authentication/${encodeURIComponent(tag)}`, at = `[data-service="${CSS.escape(t)}"] [data-signin]`;
    let d = null, form = null, shown = '', sent = 0, quit = false, end = null, wake = () => {}, moved = () => {};
    const closed = () => {
      if (d.returnValue === 'ok') return;
      quit = true;
      wake();
    };
    const ask = (prompt, message) => {
      const m = message ? activation(message) : {};
      d = sheet(name(t), prompt ? `<div class="group signin">${field('response', prompt, { attrs: 'autocomplete="one-time-code"' })}</div>
        <div class="stack"><button class="btn primary block lg">Send</button></div>` : `<div class="group">${message ? `<p class="msg">${esc(m.text)}</p>` : ''}
        ${m.url || m.code ? `<div class="cell act-code">${m.url ? `<a class="link" href="${esc(m.url)}" target="_blank"
        rel="noreferrer">${esc(m.url.replace(/^https?:\/\//, ''))}</a>` : ''}${m.code ? `<div class="code">${esc(m.code)}</div>
        <div><button class="btn sm" type="button" data-copy>${ic('copy')}Copy Code</button></div>` : ''}</div>` : ''}
        <div class="cell"><span class="status"><span class="spin" aria-hidden="true"></span>${message ? 'Waiting for approval' : 'Signing in'}</span></div></div>`, {
        submit: async answer => {  // accepted, the sheet shows what the sign-in does next: asks again, goes on (it can be cancelled) or ends
          await api(`/api/downloader/authentication/${encodeURIComponent(tag)}/input`, { response: answer.response.value });
          shown = null;
          sent++;
          await new Promise(go => { moved = go; });
        },
      });
      form = d.querySelector('form');
      d.removeEventListener('close', closed);
      d.addEventListener('close', closed, { once: true });
      const code = d.querySelector('.code');
      d.querySelector('[data-copy]')?.addEventListener('click', () => copy(m.code).catch(() => getSelection().selectAllChildren(code)));
    };
    signing = t;
    draw(at);
    try {
      await api(url, {});
    } catch (e) {
      signing = '';
      draw(at);
      return oops(e);
    }
    while (!end && alive && !quit) {
      const n = sent, now = await api('/api/busy').catch(() => null);
      if (!alive || quit) break;
      if (now) {  // a poll that failed is asked again
        const setup = now.authentication_setups.find(s => s.service === tag && (s.backend || '') === backend),
          approval = now.approvals.find(a => a.service === tag && !a.run);
        const asked = setup?.prompt || approval?.message || '';
        if (!setup || ENDED.includes(setup.state)) end = setup || {};  // said once, so heard even by a poll that crossed an answer
        else if (n === sent && asked !== shown && (asked || d)) {  // what such a poll asks may be the question just answered
          shown = asked;
          ask(setup.prompt, approval?.message);
        }
        if (end || n === sent) moved();
      }
      if (!end) await new Promise(go => { wake = go; setTimeout(go, 1000); });
    }
    moved();
    d?.removeEventListener('close', closed);
    signing = '';
    if (!alive) return void api(url, {}, 'DELETE').catch(() => {});  // left: it ends with the screen
    if (quit) {
      const refused = await api(url, {}, 'DELETE').then(() => null, e => e);
      await load(at);
      return refused && oops(refused);
    }
    if (end.state && end.state !== 'authenticated') return told(name(t), ending(end)).addEventListener('close', () => load(at), { once: true });
    if (form?.isConnected) d.close('ok');  // signed in, or its end seen elsewhere: the status says how it went
    if (end.state) say('Signed in');
    const to = home(t);
    if (to) { back = null; return void (location.hash = to); }
    return load(at);
  }

  root.addEventListener('click', async e => {
    const button = e.target.closest('button');
    const t = button?.closest('[data-service]')?.dataset.service;
    if (button?.matches('[data-checkall]')) {
      if (!S.cookies.used.length) return;
      busy(button, 'Checking', async () => {
        try {
          S.checks = await api('/api/service-checks', {});
        } catch (error) {
          oops(error);
          return LATE;
        }
        draw(document.activeElement === button ? '[data-checkall]' : '');
        follow();
      });
    }
    if (button?.matches('[data-allow]')) {
      busy(button, 'Allowing', () => api('/api/downloader/allow-proxies', {}).then(async () => {
        await load('#view-h');
        say('Proxies allowed');
      }, error => {
        oops(error);
        return LATE;
      }));
    }
    if (button?.matches('[data-cookies]')) addCookies(t);
    if (button?.matches('[data-signin]')) signIn(t);
    if (button?.matches('[data-delete]') && await confirmed(`Delete ${name(t)} cookies?`, 'Delete')) {
      busy(button, 'Deleting', () => api('/api/cookies/delete', { service: parts(t)[0], profile: button.dataset.delete }).then(async () => {
        await load('#view-h');  // its row is gone
        say('Cookies deleted');
      }, error => {
        oops(error);
        return LATE;
      }));
    }
  });
  load();
  return () => { alive = false; };
}
