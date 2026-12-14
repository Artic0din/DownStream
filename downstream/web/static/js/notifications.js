// Notifications: this device's Web Push (POST /api/push/…), the Apprise destinations, which messages go out and when.
// Destinations come masked from /api/ui/config and go back masked when untouched: the server puts the real one back.
import { LATE, api, banner, busy, confirmed, esc, failed, field, glyph, ic, paint, save, say, sheet, skeleton } from 'app';

const head = `<div class="navrow"><a class="back" href="#/settings/automation">${ic('back')}Automation</a></div>
  <div class="titlebar"><h1 class="large" id="view-h">Notifications</h1></div>`;
const sec = (id, title, extra = '') => `<div class="sec"><h2 id="${id}">${title}</h2>${extra}</div>`;
const LEVELS = [['success', 'Downloaded'], ['warning', 'Warnings'], ['error', 'Failures']];
const EVENTS = [['down', 'Sonarr or Downloader Down'], ['cookies', 'Cookies Expiring'], ['cdm', 'CDM Devices'], ['precheck', 'Release Checks'],
  ['disk', 'Low Disk Space']];
const tog = (name, label, on) => `<label class="cell"><span>${label}</span><input class="switch" type="checkbox" role="switch" name="${name}" ${on ? 'checked' : ''}></label>`;
const shown = url => url.replace(/#\w+$/, '');  // the masked address without the reference the server finds it by
const allLevels = LEVELS.map(([k]) => k);
const targetLevels = t => Array.isArray(t?.levels) ? t.levels : allLevels;
const hhmm = v => typeof v === 'number' && Number.isFinite(v)
  ? `${String(Math.floor(v / 60) % 24).padStart(2, '0')}:${String(Math.trunc(v) % 60).padStart(2, '0')}` : v || '';
const which = levels => levels.length === LEVELS.length ? 'All' : levels.length ? LEVELS.filter(([k]) => levels.includes(k)).map(([, l]) => l).join(', ') : 'None';

/* ---------- This device: Web Push ---------- */
const SAID = { home: 'Add to Home Screen First', unsupported: 'Not Supported', blocked: 'Blocked in Browser Settings' };
const b64 = s => Uint8Array.from(atob(s.replace(/-/g, '+').replace(/_/g, '/') + '='.repeat((4 - s.length % 4) % 4)), c => c.charCodeAt(0));
const sameKey = (a, b) => a && a.byteLength === b.length && new Uint8Array(a).every((v, i) => v === b[i]);
const device = () => /iPhone|iPad/.test(navigator.userAgent) ? 'iPhone' : /Android/.test(navigator.userAgent) ? 'Android' : 'Computer';
const registration = () => navigator.serviceWorker.register('/sw.js', { updateViaCache: 'none' });

// On, off, or why it can't be: a subscription the server no longer has (a new password, Sign Out Other Devices) is off
async function pushState() {
  if (/iPhone|iPad|iPod/.test(navigator.userAgent) && !navigator.standalone && !matchMedia('(display-mode: standalone)').matches) return { state: 'home' };
  if (!('serviceWorker' in navigator && 'PushManager' in window && 'Notification' in window)) return { state: 'unsupported' };
  if (Notification.permission === 'denied') return { state: 'blocked' };
  const sub = await (await registration()).pushManager.getSubscription();
  if (!sub) return { state: 'off' };
  const { subscribed } = await api('/api/push/status', { endpoint: sub.endpoint });
  return { state: subscribed ? 'on' : 'off', sub };
}

async function turnOn() {
  if (await Notification.requestPermission() !== 'granted') throw new Error('Notifications weren’t allowed in this browser.');
  await registration();
  const reg = await navigator.serviceWorker.ready, { key } = await api('/api/push/key'), want = b64(key);
  let sub = await reg.pushManager.getSubscription();
  if (sub && !sameKey(sub.options?.applicationServerKey, want)) { await sub.unsubscribe().catch(() => {}); sub = null; }
  sub ||= await reg.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: want });
  await api('/api/push/subscribe', { subscription: sub.toJSON(), label: device() });
}

async function turnOff(sub) {
  sub ??= await (await registration()).pushManager.getSubscription();
  if (!sub) return;
  await api('/api/push/unsubscribe', { endpoint: sub.endpoint });
  await sub.unsubscribe();
}

export function render(root) {
  let config, push = { state: '' }, alive = true, edits = 0;
  root.innerHTML = `${head}<div class="two"><div>${sec('', 'This Device')}${skeleton(1)}${sec('', 'Destinations')}${skeleton(2)}</div>
    <div>${sec('', 'Messages')}${skeleton(3)}</div></div><span class="sr" role="status">Loading notifications</span>`;
  const N = () => config.notifications;

  const pushCells = () => SAID[push.state] ? `<div class="cell"><span>Notifications</span><span class="trail">${SAID[push.state]}</span></div>`
    : `${tog('push', 'Notifications', push.state === 'on')}${push.state === 'on'
      ? '<button class="cell go" type="button" data-push-test><span>Send a Test</span></button>' : ''}`;
  const targets = () => `${N().targets.map((t, i) => `<button class="cell go" type="button" data-target="${i}"><div><div class="t ell">${esc(shown(t.url))}</div>
    <div class="s" data-result="${i}">${esc(which(targetLevels(t)))}</div></div><span class="trail">${ic('chev', 'chev')}</span></button>`).join('')}
    <button class="cell go" type="button" data-target="-1"><span>Add Destination</span><span class="trail">${ic('plus')}</span></button>`;
  const testAll = () => N().targets.length ? '<button class="btn sm" type="button" data-test>Test</button>' : '';

  function draw() {
    const quiet = N().quiet || {}, events = N().events || {};
    paint(root, `${head}<div data-refused></div><div class="two"><div>
      <section aria-labelledby="nt-d">${sec('nt-d', 'This Device')}<div class="group" data-push>${pushCells()}</div></section>
      <section aria-labelledby="nt-t" data-targets>${sec('nt-t', 'Destinations', testAll())}<div class="group">${targets()}</div></section>
    </div><div><form data-messages novalidate>
      <section aria-labelledby="nt-m">${sec('nt-m', 'Messages')}<div class="group">${LEVELS.map(([k, l]) => tog(k, l, N()[k] !== false)).join('')}</div></section>
      <section aria-labelledby="nt-q">${sec('nt-q', 'Quiet Hours')}<div class="group">${field('quiet_from', 'From', { type: 'time', value: hhmm(quiet.from) })}
        ${field('quiet_to', 'To', { type: 'time', value: hhmm(quiet.to) })}</div></section>
      <section aria-labelledby="nt-a">${sec('nt-a', 'Alerts')}<div class="group">${EVENTS.map(([k, l]) => tog(`ev_${k}`, l, events[k] !== false)).join('')}</div></section>
      <div class="formfoot"><button class="btn primary" disabled>Save</button></div></form></div></div>`);
  }
  // The push rows alone, read again: the rest of the page, and what is typed in it, stays
  async function redrawPush() {
    let error;
    try { push = await pushState(); } catch (e) { push = { state: 'off' }, error = e; }
    if (!alive) return;
    if (error) refuse(error.message);
    const group = root.querySelector('[data-push]');
    if (group) group.innerHTML = pushCells();
  }
  function redrawTargets() {
    const part = root.querySelector('[data-targets]');
    part.querySelector('.sec').outerHTML = sec('nt-t', 'Destinations', testAll());
    part.querySelector('.group').innerHTML = targets();
  }
  function refuse(msg) {
    const slot = root.querySelector('[data-refused]');
    if (!slot) return;
    slot.innerHTML = msg ? banner('bad', 'x', 'Not Done', esc(msg)) : '';
    if (msg) say(msg);
  }

  async function load() {
    let pushErr;
    try {
      const [answer, state] = await Promise.all([
        api('/api/ui/config'),
        pushState().catch(e => { pushErr = e; return { state: 'off' }; }),
      ]);
      if (!alive) return;
      config = answer.config;
      const q = config.notifications?.quiet;
      if (q && (q.from != null || q.to != null)) config.notifications.quiet = { from: hhmm(q.from), to: hhmm(q.to) };
      push = state;
      draw();
      if (pushErr) refuse(pushErr.message);
    } catch (e) {
      if (alive) paint(root, failed('Notifications', 'Can’t Load Notifications', e.message));
    }
  }

  // One destination's sheet: an untouched address stays masked, and so is kept as saved
  function destination(i) {
    const t = N().targets[i], d = sheet(t ? 'Destination' : 'Add Destination', `<div class="group">${field('url', 'URL', { type: 'url',
      attrs: `autocomplete="off" spellcheck="false" autocapitalize="off" ${t ? `placeholder="${esc(shown(t.url))}"` : 'placeholder="tgram://"'}` })}
      ${LEVELS.map(([k, l]) => tog(k, l, !t || targetLevels(t).includes(k))).join('')}</div>${t
      ? '<div class="group out"><button class="cell destructive" type="button" data-remove>Remove Destination</button></div>' : ''}`, {
      action: t ? 'Save' : 'Add',
      submit: async form => {
        const url = form.url.value.trim() || t?.url;
        if (!url) throw new Error('Enter the destination’s Apprise URL.');
        const one = { url, levels: LEVELS.map(([k]) => k).filter(k => form[k].checked) };
        await keep(t ? N().targets.map((x, n) => n === i ? one : x) : [...N().targets, one]);
      } });
    d.querySelector('[data-remove]')?.addEventListener('click', async e => {
      const button = e.currentTarget;
      if (!await confirmed('Remove Destination?', 'Remove')) return;
      busy(button, 'Removing', async () => {
        try { await keep(N().targets.filter((_, n) => n !== i)); } catch (error) {
          d.querySelector('#sheet-err')?.remove();
          d.querySelector('form').insertAdjacentHTML('beforeend', `<p class="fnote bad" id="sheet-err" role="alert">${ic('alert')}${esc(error.message)}</p>`);
          return LATE;
        }
        d.close('ok');
      });
    });
  }
  async function keep(list) {
    config = await save(config, 'notifications', { targets: list });
    if (!alive) return;
    refuse('');
    redrawTargets();
    say('Saved');
  }

  root.addEventListener('click', e => {
    const b = e.target.closest('button');
    if (b?.dataset.target) destination(Number(b.dataset.target));
    else if (b?.hasAttribute('data-test')) busy(b, 'Testing', async () => {
      try {
        const { results } = await api('/api/notifications/test', { urls: N().targets.map(t => t.url) });
        if (!alive) return LATE;
        refuse('');
        results.forEach((r, i) => {
          const line = root.querySelector(`[data-result="${i}"]`);
          if (line) line.innerHTML = r.ok ? `<span class="status ok">${glyph('ok', 'check')}Sent</span>` : `<span class="status bad">${esc(r.error)}</span>`;
        });
        say(results.every(r => r.ok) ? 'Test sent' : 'Some tests failed');
      } catch (error) { if (alive) refuse(error.message); }
      return LATE;
    });
    else if (b?.hasAttribute('data-push-test')) busy(b, 'Sending', async () => {
      try { await api('/api/push/test', { endpoint: push.sub.endpoint }); if (alive) say('Test sent to this device'); } catch (error) {
        if (alive) refuse(error.message), redrawPush();
      }
      return LATE;
    });
  });
  root.addEventListener('change', async e => {
    if (e.target.name !== 'push' || !e.target.closest('[data-push]')) return;
    const toggle = e.target;
    toggle.disabled = true;
    try {
      await (toggle.checked ? turnOn() : turnOff(push.sub));
      if (alive) refuse(''), say(toggle.checked ? 'Notifications on for this device' : 'Notifications off for this device');
    } catch (error) { if (alive) refuse(error.message); }
    if (alive) redrawPush();
  });
  root.addEventListener('input', e => {
    const form = e.target.form;
    if (form?.matches('[data-messages]')) { edits++; form.querySelector('.formfoot .btn').disabled = false; }
  });
  root.addEventListener('submit', e => {
    e.preventDefault();
    const form = e.target, button = form.querySelector('.formfoot .btn'), at = edits, from = form.quiet_from.value, to = form.quiet_to.value;
    if (!from !== !to) return refuse('Quiet hours need both a start and an end.');
    busy(button, 'Saving', async () => {
      try {
        config = await save(config, 'notifications', { ...Object.fromEntries(LEVELS.map(([k]) => [k, form[k].checked])), quiet: from ? { from, to } : null,
          events: Object.fromEntries(EVENTS.map(([k]) => [k, form[`ev_${k}`].checked])) });
      } catch (error) {
        if (alive) refuse(error.message);
        return LATE;
      }
      if (!alive) return LATE;
      refuse('');
      if (edits === at) { say('Saved'); button.disabled = true; }
      return LATE;
    });
  });
  load();
  return () => { alive = false; };
}
