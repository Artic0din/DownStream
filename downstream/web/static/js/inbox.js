// Inbox: what waits for you first, each linked to the screen that answers it, then every notification, newest first
import { LATE, api, ask, busy, confirmed, empty, esc, failed, glyph, ic, live, paint, say, skeleton, when } from 'app';

const head = actions => `<div class="titlebar"><h1 class="large" id="view-h" tabindex="-1">Inbox</h1><div class="tb-acts">${actions}</div></div>`;
const LEVEL = { success: ['ok', 'check'], warning: ['warn', 'alert'], error: ['bad', 'x'] };
const sec = (id, name) => `<div class="sec"><h2 id="${id}">${name}</h2></div>`;
const pending = i => i.action && !i.action.done && !(i.action.expires_at && i.action.expires_at * 1000 < Date.now());
// Where an action is answered: a service's question on its download's log, an audio question in Downloads
const place = i => i.action?.kind === 'input'
  ? !i.action.run ? '#/services' : pending(i) ? '#/downloads' : `#/downloads/log/${encodeURIComponent(i.action.run)}`
  : i.action?.kind === 'confirm-audio' ? '#/downloads/languages' : i.service ? '#/services' : '';

function row(i, readAt) {
  const unread = i.at > readAt, [cls, icon] = LEVEL[i.level] || ['', 'bang'], href = place(i);
  const text = `<div><div class="t">${unread ? '<span class="sr">Unread: </span>' : ''}${esc(i.title)}</div>${
    i.message ? `<div class="s">${esc(i.message)}</div>` : ''}</div>`;
  const trail = `<span class="trail"><time class="num" datetime="${esc(i.at)}">${when(i.at)}</time>${href ? ic('chev', 'chev') : ''}</span>`;
  return href ? `<a class="cell lead go ${unread ? 'unread' : ''}" href="${href}">${glyph(cls, icon)}${text}${trail}</a>`
    : `<div class="cell lead ${unread ? 'unread' : ''}">${glyph(cls, icon)}${text}${trail}</div>`;
}

export function render(root) {
  let alive = true, loading = false, dirty = false, last = '', liveSig = null;
  const snap = box => JSON.stringify([box, box.items.map(pending)]);
  const sig = (cards, queue) => `${queue}|${cards.map(c => `${c.id}:${c.prompt?.id || ''}`).sort().join()}`;
  root.innerHTML = `${head('')}${skeleton(4)}<span class="sr" role="status">Loading the inbox</span>`;

  function draw(box, key = snap(box)) {
    last = key;
    const readAt = box.read_at || '', waiting = box.items.filter(pending), rest = box.items.filter(i => !pending(i));
    const acts = `${box.items.length ? `<button class="btn sm" type="button" data-read ${box.unread ? '' : 'aria-disabled="true"'}>Mark All Read</button>` : ''}${
      rest.length ? '<button class="btn sm danger" type="button" data-clear>Clear</button>' : ''}`;
    paint(root, `${head(acts)}<p class="fnote bad" data-err role="alert"></p><div class="inbox">${waiting.length ? `<section aria-labelledby="ib-w">${
      sec('ib-w', 'Waiting for You')}<div class="group">${waiting.map(i => row(i, readAt)).join('')}</div></section>` : ''}${rest.length
      ? `<section aria-labelledby="ib-n">${sec('ib-n', 'Notifications')}<div class="group">${rest.map(i => row(i, readAt)).join('')}</div></section>`
      : waiting.length ? '' : empty('tray', 'No Notifications', '')}</div>`);
  }

  async function load() {
    if (!alive) return;
    if (loading) { dirty = true; return; }
    loading = true;
    try {
      const box = await api('/api/inbox'), key = snap(box);
      if (alive && key !== last) draw(box, key);
    } catch (e) {
      if (alive) { last = ''; paint(root, failed('Inbox', 'Can’t Load the Inbox', e.message)); }
    } finally {
      loading = false;
      if (dirty && alive) { dirty = false; load(); }
    }
  }

  const act = (button, path, label, done) => busy(button, label, async () => {
    try {
      const box = await api(path, {});
      if (!alive) return;
      draw(box);
      ask();  // the navigation's badge
      say(done);
    } catch (e) {
      if (alive) root.querySelector('[data-err]').innerHTML = `${ic('alert')}${esc(e.message)}`;
      return LATE;
    }
  });
  root.addEventListener('click', async e => {
    const b = e.target.closest('button');
    if (b?.hasAttribute('data-read')) act(b, '/api/inbox/read', 'Marking all read', 'All marked read');
    if (b?.hasAttribute('data-clear') && await confirmed('Clear Notifications?', 'Clear')) {
      act(b, '/api/inbox/clear', 'Clearing', 'Notifications cleared');
    }
  });
  const stop = live((cards, queue) => {
    const next = sig(cards, queue);
    if (liveSig !== null ? next !== liveSig : loading && cards.some(c => c.prompt)) load();
    liveSig = next;
  });
  load();
  const timer = setInterval(() => load(), 15000);
  return () => { alive = false; stop(); clearInterval(timer); };
}
