// Services: each service a managed series uses, how its last check went, its sign-in and its cookies
import { LATE, activation, api, busy, confirmed, copy, day, empty, esc, failed, field, glyph, ic, say, sheet, skeleton, time } from 'app';

const STAGES = { search: 'Search', list: 'Listing', tracks: 'Tracks' };  // servicecheck.py STAGES
const ENDED = ['authenticated', 'timed_out', 'cancelled', 'error'];  // backend.py TERMINAL_AUTHENTICATION_STATES
const wait = ms => new Promise(go => setTimeout(go, ms));
const when = at => day(at) === day(Date.now()) ? time(at) : day(at);

export function render(root) {
  let S = null, alive = true, names = null;
  const name = t => S.names[t] || t;
  const head = (check = '') => `<div class="titlebar"><h1 class="large" id="view-h">Services</h1>${check}</div>`;
  const checkAll = off => `<button class="btn" type="button" data-checkall ${off ? 'aria-disabled="true"' : ''}>Check All</button>`;
  root.innerHTML = `${head(checkAll(true))}<div class="svc-grid">${skeleton(3)}${skeleton(3)}${skeleton(2)}</div>
    <span class="sr" role="status">Loading services</span>`;

  // A refusal of what was just pressed, in the server's words, under the heading: an alert, so it is heard
  function oops(error) {
    const note = root.querySelector('[data-err]');
    if (note) note.innerHTML = `${ic('alert')}${esc(error.message)}`;
  }

  function status(t) {
    const a = S.auth[t] || {}, check = S.checks.services[t];
    const line = text => text ? `<div class="s">${esc(text)}</div>` : '';
    const signed = a.state === 'validated' && a.validated_at ? `Signed in ${day(a.validated_at)}` : a.state === 'anonymous' ? 'No sign-in needed' : '';
    if (check?.ok === false) {
      const stage = check.failed[0];
      return `<div class="status bad">${glyph('bad', 'x')}${STAGES[stage]} Failed · ${when(check.checked)}</div>${line(check.stages[stage]?.message)}`;
    }
    if (a.needs_user_action) return `<div class="status warn">${glyph('warn', 'bang')}Needs Sign-In</div>`;
    if (check?.ok) return `<div class="status ok">${glyph('ok', 'check')}Passed · ${when(check.checked)}</div>${line(signed)}`;
    return `<div class="status">Not Checked</div>${line(signed)}`;
  }

  function card(t) {
    const n = esc(name(t)), methods = S.methods[t] || [];
    const waits = S.busy.authentication_setups.some(s => s.service === t) || S.busy.approvals.some(a => a.service === t && !a.run);
    const hot = S.auth[t]?.needs_user_action || waits ? 'primary' : '';
    const files = (S.cookies.files[t] || []).map(f => `<div class="ck"><div><div>Cookies${f.profile ? ` · ${esc(f.profile)}` : ''}</div>
      <div class="s ${f.expired ? 'bad' : ''}">${f.expired ? 'Expired' : f.expires ? `Expires ${day(f.expires * 1000)}` : 'Session'}</div></div>
      <button class="icon-btn" type="button" data-delete="${esc(f.profile)}" aria-label="Delete Cookies${f.profile ? ` (${esc(f.profile)})` : ''} for ${n}">
      ${ic('trash')}</button></div>`).join('');
    const acts = (methods.includes('cookies') ? `<button class="btn sm ${hot}" type="button" data-cookies aria-label="Add Cookies for ${n}">Add Cookies</button>` : '')
      + (methods.some(m => m !== 'cookies') ? `<button class="btn sm ${hot}" type="button" data-signin aria-label="Sign In to ${n}">Sign In</button>` : '');
    return `<section class="svc" aria-labelledby="svc-${esc(t)}" data-service="${esc(t)}"><div class="svc-h">
      <span class="mono" aria-hidden="true">${esc(name(t).split(/\s+/).map(w => w[0]).join('').slice(0, 2).toUpperCase())}</span>
      <div><h2 id="svc-${esc(t)}">${n}</h2>${status(t)}</div></div>${files}
      ${waits ? `<div class="ck"><div class="status warn">${glyph('warn', 'clock')}Sign-in waiting for you</div></div>` : ''}
      ${acts ? `<div class="acts">${acts}</div>` : ''}</section>`;
  }

  function draw() {
    if (!S.cookies.used.length) {
      root.innerHTML = `${head()}${empty('key', 'No Services in Use', 'Services appear here once a series is managed.',
        '<a class="btn primary" href="#/series">Go to Series</a>')}`;
      return;
    }
    const refused = S.unshackle.proxy_refused;
    root.innerHTML = `${head(checkAll(S.checks.running))}<p class="fnote bad" data-err role="alert"></p>${refused ? `<div class="group proxies"><div class="banner">
      ${glyph('warn lg', 'shield')}<div><div class="t">Unshackle Refused Its Proxies</div><div class="s">${when(refused)}</div></div>
      <button class="btn sm" type="button" data-allow>Allow</button></div></div>` : ''}
      <div class="svc-grid">${S.cookies.used.toSorted((a, b) => name(a).localeCompare(name(b))).map(card).join('')}</div>`;
  }

  // Everything the screen shows, drawn again; focus goes to what `at` names, if it is still there
  async function load(at = '') {
    names ??= api('/api/state').then(state => state.service_names, () => ({}));  // names only: Sonarr down leaves the tags
    let status, cookies, checks, now;
    try {
      [status, cookies, checks, now, S] = await Promise.all([api('/api/status?auth=1'), api('/api/cookies'), api('/api/service-checks'),
        api('/api/busy'), names.then(n => ({ names: n }))]);
    } catch (e) {
      if (alive) root.innerHTML = failed('Services', 'Can’t Load Services', e.message);
      return;
    }
    if (!alive) return;
    if (!status.unshackle.ok) return void (root.innerHTML = failed('Services', 'Can’t Reach Unshackle', status.unshackle.error));
    if (cookies.error) return void (root.innerHTML = failed('Services', 'Can’t Load Services', cookies.error));
    Object.assign(S, { unshackle: status.unshackle, auth: status.authentication, methods: status.authentication_methods, cookies, checks, busy: now });
    draw();
    const target = at ? root.querySelector(at) : null;
    if (target?.matches('h1')) target.tabIndex = -1;
    target?.focus();
    if (checks.running) follow();
  }

  // A check of every service at once: Checking until it ends, then its results
  async function follow() {
    const button = root.querySelector('[data-checkall]');
    button.setAttribute('aria-disabled', 'true');
    button.innerHTML = '<span class="spin" aria-hidden="true"></span>Checking';
    while (S.checks.running) {
      await wait(2000);
      if (!alive) return;
      try {
        S.checks = await api('/api/service-checks');
      } catch (e) {
        S.checks.running = false;
        draw();
        return oops(e);
      }
    }
    const focused = document.activeElement === button;
    draw();
    if (focused) root.querySelector('[data-checkall]').focus();
    say('Check finished');
  }

  function addCookies(t) {
    sheet(`${name(t)} Cookies`, `<div class="group">${field('profile', 'Profile', { attrs: 'placeholder="Default" autocomplete="off"' })}
      ${field('text', 'Cookies', { type: 'textarea' })}</div>`, {
      action: 'Save',
      submit: async form => {
        await api('/api/cookies', { service: t, profile: form.profile.value.trim(), text: form.text.value });
        await load();
      },
    });
  }

  // A sign-in started, then followed: its sheet shows what it asks (a code to type, or a device to approve) until it ends.
  // Cancel or Esc ends it on the server too.
  async function signIn(t, button) {
    const url = `/api/unshackle/authentication/${t}`;
    let shown = '', d = null, moved = () => {}, cancelled = null;
    const ask = (prompt, message) => {
      const m = message && activation(message);
      d = sheet(name(t), prompt ? `<div class="group signin">${field('response', prompt, { attrs: 'autocomplete="one-time-code"' })}</div>
        <div class="stack"><button class="btn primary block lg">Send</button></div>` : `<div class="group"><p class="msg">${esc(m.text)}</p>
        ${m.url || m.code ? `<div class="cell act-code">${m.url ? `<a class="link" href="${esc(m.url)}" target="_blank"
        rel="noreferrer">${esc(m.url.replace(/^https?:\/\//, ''))}</a>` : ''}${m.code ? `<div class="code">${esc(m.code)}</div>
        <div><button class="btn sm" type="button" data-copy>${ic('copy')}Copy Code</button></div>` : ''}</div>` : ''}
        <div class="cell"><span class="status"><span class="spin" aria-hidden="true"></span>Waiting for approval</span></div></div>`, {
        submit: async form => {  // answered: the sheet waits for what the sign-in does with it
          await api(`${url}/input`, { response: form.response.value });
          await new Promise(go => { moved = go; });
        },
      });
      const code = d.querySelector('.code');
      d.querySelector('[data-copy]')?.addEventListener('click', () => copy(m.code).catch(() => getSelection().selectAllChildren(code)));
    };
    await busy(button, 'Signing In', async () => {
      try {
        await api(url, {});
      } catch (e) {
        oops(e);
        return LATE;
      }
      while (alive) {
        const now = await api('/api/busy').catch(e => e);
        if (d && !d.open) {
          await cancelled?.catch(oops);
          break;
        }
        const setup = now.authentication_setups?.find(s => s.service === t), approval = now.approvals?.find(a => a.service === t && !a.run);
        if (now instanceof Error || !setup || ENDED.includes(setup.state)) {
          moved();
          d?.close('ok');
          if (now instanceof Error) oops(now);
          break;
        }
        const asked = setup.prompt || approval?.message || '';
        if (asked && asked !== shown) {
          const first = !d;
          shown = asked;
          ask(setup.prompt, approval?.message);
          moved();
          if (first) d.addEventListener('close', () => { if (d.returnValue !== 'ok') cancelled = api(url, {}, 'DELETE'); }, { once: true });
        }
        await wait(1000);
      }
      if (!alive && !d) api(url, {}, 'DELETE').catch(() => {});  // left before it asked anything: it ends with the screen
      await load(`[data-service="${t}"] [data-signin]`);
    });
  }

  root.addEventListener('click', async e => {
    const button = e.target.closest('button');
    const t = button?.closest('[data-service]')?.dataset.service;
    if (button?.matches('[data-checkall]')) {
      try {
        S.checks = await api('/api/service-checks', {});
      } catch (error) {
        return oops(error);
      }
      follow();
    }
    if (button?.matches('[data-allow]')) {
      busy(button, 'Allowing', () => api('/api/unshackle/allow-proxies', {}).then(() => load('#view-h'), error => {
        oops(error);
        return LATE;
      }));
    }
    if (button?.matches('[data-cookies]')) addCookies(t);
    if (button?.matches('[data-signin]')) signIn(t, button);
    if (button?.matches('[data-delete]') && await confirmed(`Delete ${name(t)} cookies?`, 'Delete')) {
      busy(button, 'Deleting', () => api('/api/cookies/delete', { service: t, profile: button.dataset.delete })
        .then(() => load(`[data-service="${t}"] .acts button`), error => {
          oops(error);
          return LATE;
        }));
    }
  });
  load();
  return () => { alive = false; };
}
