// Downloads (#452): the questions and approvals a download waits on, what downloads now, the queue and the paused jobs,
// what waits in the downloads folder, and the history with each run's log. The page is one view of the state S: each
// change draws it again and the page is morphed into it, so a typed answer, focus and a busy button stay as they are.
import { esc, ic, glyph, empty, failed, skeleton, api, busy, confirmed, live, activation, say, LATE, S as library, state, svc, day, when, img,
  epLine, goRow, badge, needing } from 'app';

// questions: the audio questions waiting (/api/busy), which Languages lists
const S = { runs: null, approvals: [], leftovers: [], questions: 0, live: [], syncing: false, synced: false, err: {} };
const LOG = { run: '', ws: null, done: '', tail: '' };
let root = null, params = {};

/* ---------- Words and figures ---------- */
const gb = (bytes, digits = 1) => (bytes / 1e9).toFixed(digits);
const name = c => `${c.series} ${c.sxxeyy}`;
const note = key => S.err[key] ? `<p class="fnote bad">${ic('alert')}${esc(S.err[key])}</p>` : '';
const lazy = src => img(src, '', 'decoding="async" loading="lazy"');
const art = c => library?.series.find(s => s.tvdbId === c.tvdbId) || {};
const thumb = c => art(c).fanart ? `<div class="thumb">${lazy(art(c).fanart)}</div>` : `<div class="thumb none">${ic('series')}</div>`;
const episode = c => `${c.instance || ''}:${c.tvdbId}:${c.sxxeyy}`;
// How a run ended: icon, colour, its line, and whether it can be tried again
const OUT = { downloaded: ['check', 'ok', () => 'Imported'], failed: ['x', 'bad', h => h.cause, true], import: ['bang', 'warn', () => 'Not imported'],
  kept: ['bang', 'warn', h => h.cause], unavailable: ['clock', '', h => h.cause], stopped: ['stop', '', () => 'Stopped', true],
  cancelled: ['x', '', () => 'Cancelled'], interrupted: ['bang', '', () => 'Interrupted', true] };
const out = h => OUT[h.outcome] || ['bang', '', () => h.outcome];
// Tried again only when its episode neither downloads nor waits in the queue
const again = h => out(h)[3] && h.episodeId && ![...S.live, ...S.runs.filter(c => c.waiting)].some(c => episode(c) === episode(h));
// Why a job paused itself (sync.py pause_job, from jobs.classify_failure)
const PAUSED_BY = { proxy: () => 'The proxy failed', provider_access: c => `${svc(c.service)} refused access`, cdm_route: () => 'The CDM failed',
  storage: () => 'The downloads folder can’t be written', output_path: () => 'The episode file can’t be written' };

/* ---------- Cards and rows ---------- */
// A download waiting on the user: dark in both themes, lit by its series' art, which can come after a typed answer
function stage(key, c, icon, who, service, text, rest) {
  const a = art(c), backdrop = a.fanart || a.poster;
  return `<section class="stage card ask" aria-labelledby="${key}" data-key="${key}">${backdrop
    ? `<div class="amb" aria-hidden="true" data-key="amb">${lazy(backdrop)}</div>` : ''}${a.fanart ? `<div class="band" data-key="band">${lazy(a.fanart)}</div>` : ''}
    <div class="copy" data-key="copy"><div class="who">${glyph('warn', icon)}${who}</div>
    <div class="ttl"><b>${esc(c.series)}</b> · ${epLine(c.sxxeyy, c.title)} · ${esc(svc(service))}</div>
    <h2 class="q ${[...text].length > 90 ? 'long' : ''}" id="${key}">${esc(text)}</h2>${rest}<div class="acts"><button class="btn" type="button"
    data-stop="${esc(c.id)}" aria-label="Stop ${esc(name(c))}">${ic('stop', 'fill')}Stop</button></div>${note(`s:${c.id}`)}</div></section>`;
}
const askCard = c => stage(`q-${c.prompt.id}`, c, 'ask', 'Needs Your Answer', c.prompt.service, c.prompt.text, `<form data-answer="${esc(c.id)}" novalidate>
  <input class="field" name="answer" aria-labelledby="q-${c.prompt.id}" autocomplete="one-time-code" ${/\b\d+-digit\b/i.test(c.prompt.text)
    ? 'inputmode="numeric"' : ''}><button class="btn primary">Send</button></form>${note(`a:${c.id}`)}`);
// A download's sign-in approval (/api/busy): it goes on once approved elsewhere. Its code shows with or without a link;
// Copy Code only where the browser can copy (https, or this machine): DownStream is often opened at http://<address>.
function approvalCard(a, c) {
  const m = activation(a.message), bits = (m.url ? `<a class="link" href="${esc(m.url)}" target="_blank" rel="noreferrer">${
    esc(m.url.replace(/^https?:\/\//, ''))}</a>` : '') + (m.code ? `<div class="code">${esc(m.code)}</div>` : '') + (m.code && navigator.clipboard?.writeText
    ? `<div><button class="btn sm" type="button" data-copy="${esc(m.code)}">${ic('copy')}Copy Code</button></div>` : '');
  return stage(`ap-${c.id}`, c, 'shield', 'Needs Your Approval', a.service, m.text, `${bits && `<div class="act-code">${bits}</div>`}
    <div class="wait"><span class="spin" aria-hidden="true"></span>Waiting for approval</div>`);
}
// Percent, tracks and serve's speed text, or the step after the download; nothing sends a time left, so none is shown
// (an audio track added to a file has one part, so none counted); mkvmerge's count can run past its total
const FINISHING = { joining: c => c.parts ? `Joining ${c.parts} parts` : 'Joining', renaming: () => 'Renaming', importing: () => 'Importing' };
function jobRow(c) {
  const L = c.live || {}, muxing = String(L.phase || '').startsWith('mux'), finishing = FINISHING[c.step]?.(c);
  const raw = muxing ? c.mux && 100 * c.mux.done / c.mux.total : L.progress, p = raw == null ? raw : Math.min(100, Math.max(0, raw));
  const moving = !finishing && p != null;
  const stat = finishing ? [finishing] : muxing ? [c.mux ? `Muxing · ${gb(Math.min(c.mux.done, c.mux.total), 2)} of ${gb(c.mux.total, 2)} GB` : 'Muxing']
    : moving ? [[`${Math.floor(p)}%`, L.total_tracks ? `${L.completed_tracks} of ${L.total_tracks} tracks` : ''].filter(Boolean).join(' · '), L.speed] : [];
  return `<div class="job" data-key="n:${esc(c.id)}">${thumb(c)}<div><div class="t">${esc(c.series)}</div><div class="s">${epLine(c.sxxeyy, c.title)}</div>
    <div class="bar ${moving ? '' : 'busy'}" role="progressbar" aria-label="${esc(name(c))}" ${moving
      ? `aria-valuenow="${Math.floor(p)}" aria-valuemin="0" aria-valuemax="100" style="--p:${p / 100}"` : ''}><i></i></div>
    <div class="stat">${stat.map(x => `<span>${esc(x)}</span>`).join('')}</div>${note(`s:${c.id}`)}</div>${finishing ? '<span></span>'
    : `<button class="icon-btn" type="button" data-stop="${esc(c.id)}" aria-label="Stop ${esc(name(c))}">${ic('stop', 'fill')}</button>`}</div>`;
}
const part = (key, title, rows) => rows ? `<div data-key="${key}"><div class="sec"><h2>${title}</h2></div><div class="jobs">${rows}</div></div>` : '';
function queue(waiting) {
  const held = waiting.filter(c => c.paused && c.batch), plain = waiting.filter(c => !held.includes(c));
  const rows = plain.map(c => `<div class="job small" data-key="w:${esc(c.id)}">${thumb(c)}<div><div class="t">${esc(c.series)}</div>
    <div class="s">${epLine(c.sxxeyy, c.title)}</div>${note(`q:${c.id}`)}</div><button class="icon-btn" type="button" data-unqueue="${esc(c.id)}"
    aria-label="Remove ${esc(name(c))} from the queue">${ic('x', 'b')}</button></div>`).join('');
  const jobs = [...new Set(held.map(c => c.batch))].map(batch => {  // N of M: of all the job's episodes, those downloaded
    const cs = held.filter(c => c.batch === batch), all = S.runs.filter(c => c.batch === batch), why = PAUSED_BY[cs[0].pause?.code]?.(cs[0]);
    return `<div class="job small" data-key="p:${esc(batch)}">${thumb(cs[0])}<div><div class="t">${esc(cs[0].series)}</div>
      <div class="s">${cs.map(c => esc(c.sxxeyy)).join(', ')} · ${all.filter(c => c.outcome === 'downloaded').length} of ${all.length} done</div>
      ${why ? `<div class="status warn">${glyph('warn', 'pause')}${esc(why)}</div>` : ''}${note(`r:${batch}`)}</div>
      <button class="btn sm" type="button" data-resume="${esc(batch)}" aria-label="Resume ${esc(cs[0].series)}">${ic('play', 'fill')}Resume</button></div>`;
  }).join('');
  return part('queued', 'Queued', rows) + part('paused', 'Paused', jobs);
}
const retryButton = h => `<button class="btn sm" type="button" data-retry="${esc(h.id)}" aria-label="Retry ${esc(name(h))}">${ic('retry')}Retry</button>`;
const logBox = h => `<pre class="log" role="log" aria-label="${esc(name(h))} log" data-own data-key="log:${esc(h.id)}"></pre>`;
// Each row links to its run's log: opened under the row when wide, a screen of its own when narrow
const historyRows = (history, open) => history.map(h => {
  const [icon, cls, text] = out(h), sel = h.id === open, retry = again(h);
  return `<div class="cell hrow ${sel ? 'sel' : ''}" data-key="h:${esc(h.id)}">${glyph(`${cls} lg`, icon)}<a class="t"
    href="#/downloads/log/${esc(h.id)}" ${sel ? 'aria-current="true"' : ''}>${esc(h.series)}
    <span class="s ${cls === 'bad' ? 'bad' : ''} clamp2">${esc(h.sxxeyy)} · ${esc(text(h))}</span></a><div class="trail">${retry && !sel
    ? retryButton(h) : `<span class="num">${when(h.ended || h.started)}</span>`}${ic('chev', 'chev')}</div>${note(`h:${h.id}`)}</div>${sel
    ? `<div class="logp" data-key="l:${esc(h.id)}">${retry ? `<div class="acts">${retryButton(h)}</div>` : ''}${logBox(h)}</div>` : ''}`;
}).join('');
const label = i => `${i.series || art(i).title || ''} ${i.sxxeyy}`.trim();
const leftoverRows = () => S.leftovers.map(i => `<div class="leftrow" data-key="f:${esc(i.folder)}"><div class="t">${esc(i.series || art(i).title)}
  <span class="code">${esc(i.sxxeyy)}</span></div>${i.cause ? `<div class="s">${esc(i.cause)}</div>` : ''}<div class="s">${gb(i.size)} GB ·
  ${day(i.since * 1000)}</div>${note(`f:${i.folder}`)}<div class="btnrow"><button class="btn sm" type="button" data-import="${esc(i.folder)}"
  aria-label="Import ${esc(label(i))}">Import</button><button class="btn sm danger" type="button" data-delete="${esc(i.folder)}"
  aria-label="Delete ${esc(label(i))}">${ic('trash')}Delete</button></div></div>`).join('');
const waitingRegion = (body, top) => `<section ${top ? '' : 'class="wide-only"'} aria-labelledby="wti" data-key="wait">${top
  ? '<div class="titlebar"><h1 class="large" id="wti" tabindex="-1">Waiting to Import</h1>' : '<div class="sec"><h2 id="wti">Waiting to Import</h2>'}</div>${body}</section>`;

/* ---------- Views ---------- */
// A phone's ways to the places inside Downloads (wide, the sidebar lists them); Languages with its audio questions waiting
const more = () => `<nav class="group ways narrow-only" aria-label="More downloads" data-key="more">${S.leftovers.length
  ? goRow('#/downloads/waiting', 'Waiting to Import', `<span class="num">${S.leftovers.length}</span>`) : ''}${goRow('#/downloads/catchup', 'Catch-Up')}
  ${goRow('#/downloads/upgrades', 'Upgrades')}${goRow('#/downloads/languages', 'Languages', badge(S.questions),
    S.questions ? `aria-label="${needing('Languages', S.questions)}"` : '')}${goRow('#/downloads/stats', 'Stats')}</nav>`;
// Wide, Languages is the one place inside Downloads the sidebar doesn't list: in the title bar, seen without scrolling
const jump = () => `<a class="jump fwd wide-only" href="#/downloads/languages" ${S.questions ? `aria-label="${needing('Languages', S.questions)}"` : ''}>
  ${ic('lang')}Languages${badge(S.questions)}${ic('chev')}</a>`;
function head() {
  const state = S.syncing ? 'busy' : S.synced ? 'done' : 'idle', on = s => s === state ? 'on' : '';
  return `<div class="titlebar"><h1 class="large" id="view-h" tabindex="-1">Downloads</h1><div class="tb-acts">${jump()}<button class="btn sync" type="button" data-sync
    ${S.syncing ? 'aria-disabled="true"' : ''}><span class="swap" aria-hidden="true">${ic('sync', on('idle'))}<span class="${on('busy')}"><span class="spin">
    </span></span>${ic('check', on('done'))}</span><span class="swap lbl"><span class="${on('idle')}">Sync Now</span><span class="${on('busy')}">Syncing</span>
    <span class="${on('done')}">Synced</span></span></button></div></div>${S.syncing ? '' : note('sync')}${note('load')}`;  // running after all: no error
}
const back = `<div class="navrow"><a class="back" href="#/downloads">${ic('back')}Downloads</a></div>`;
const loading = `<div class="dl" aria-hidden="true"><div><div class="sec"><h2>Now</h2></div><div class="jobs">${
  '<div class="job"><div class="thumb"></div><div><i class="sk"></i><i class="sk"></i></div></div>'.repeat(2)}</div></div>
  <div><div class="sec"><h2>History</h2></div>${skeleton(4)}</div></div>`;

function list(open) {
  if (!S.runs) return head() + loading + more();
  const asking = S.live.filter(c => c.prompt), waiting = S.runs.filter(c => c.waiting);
  const approvals = S.approvals.map(a => [a, S.live.find(c => c.id === a.run && !c.prompt)]).filter(([, c]) => c);
  const now = S.live.filter(c => !c.prompt && !approvals.some(([, a]) => a === c));
  const history = S.runs.filter(c => !c.waiting && c.outcome !== 'running');
  if (!S.live.length && !waiting.length && !history.length && !S.leftovers.length) {
    return head() + empty('down', 'No Downloads', 'New episodes download here after they air.') + more();
  }
  const cards = approvals.map(([a, c]) => approvalCard(a, c)).join('') + asking.map(askCard).join('');
  const left = [cards && `<div data-key="asks">${cards}</div>`, part('now', 'Now', now.map(jobRow).join('')), queue(waiting), more()];
  const right = [S.leftovers.length && waitingRegion(`<div class="group">${leftoverRows()}</div>`),
    history.length && `<section aria-labelledby="hist" data-key="hist"><div class="sec"><h2 id="hist">History</h2></div>
      <div class="group">${historyRows(history, open)}</div></section>`];
  return `${head()}<div class="dl" data-key="dl"><div>${left.filter(Boolean).join('')}</div><div>${right.filter(Boolean).join('')}</div></div>`;
}
function logScreen(h) {  // none: still loading, or a run no longer kept (folded into its retry, or cleared away)
  if (!h) return `${back}<div class="titlebar"><h1 class="large" id="view-h" tabindex="-1">Log</h1></div>${S.runs
    ? empty('down', 'No Log', 'This run is no longer in the history.') : skeleton(1)}`;
  const [icon, cls, text] = out(h);
  return `${back}<div class="titlebar"><div><h1 class="large" id="view-h" tabindex="-1">${esc(h.series)}</h1><div class="status ${cls}">
    ${glyph(cls, icon)}${esc(h.sxxeyy)} · ${esc(h.outcome === 'failed' ? 'Failed' : text(h))} · ${when(h.ended || h.started)}</div></div>
    ${again(h) ? retryButton(h) : ''}</div>${note(`h:${h.id}`)}<div class="group">${logBox(h)}</div>`;
}
const waitingScreen = () => back + waitingRegion(S.leftovers.length ? `<div class="group">${leftoverRows()}</div>`
  : S.runs ? empty('tray', 'Nothing Waiting', 'Episodes that finish downloading but don’t import show up here.') : skeleton(2), true);
const narrow = () => root?.closest('.app').clientWidth < 800;  // no root: the screen was left before an answer came
function view() {
  const pushed = params.view === 'waiting' ? 'Waiting to Import' : params.run && narrow() ? 'Log' : '';
  if (!S.runs && S.err.load) return pushed ? back + failed(pushed, 'Can’t Load Downloads', S.err.load) : failed('Downloads', 'Can’t Load Downloads', S.err.load) + more();
  if (params.view === 'waiting') return waitingScreen();
  const h = params.run && S.runs?.find(c => c.id === params.run);
  return pushed ? logScreen(h) : list(h?.id);
}

/* ---------- Drawing: the page morphed into the view, node by node ---------- */
// Children with a data-key are matched by it, the others by their place. A busy button stays as busy() left it, and a
// log being written (data-own) keeps what came down its socket.
function morph(a, b) {
  if (a.nodeName !== b.nodeName || a.dataset?.key !== b.dataset?.key) return a.replaceWith(b);
  if (a.nodeType !== 1) return void (a.nodeValue !== b.nodeValue && (a.nodeValue = b.nodeValue));
  if (a.getAttribute('aria-busy') === 'true') return;
  for (const { name: n } of [...a.attributes]) if (!b.hasAttribute(n)) a.removeAttribute(n);
  for (const { name: n, value } of b.attributes) if (a.getAttribute(n) !== value) a.setAttribute(n, value);
  if (!a.hasAttribute('data-own')) children(a, b);
}
// Each child's key: its data-key, or else its tag and its place among the children of that tag without one
const keys = nodes => {
  const seen = {};
  return nodes.map(n => n.dataset?.key ?? `${n.nodeName}${seen[n.nodeName] = (seen[n.nodeName] ?? 0) + 1}`);
};
function children(a, b) {
  const want = [...b.childNodes], keyed = want.some(n => n.dataset?.key);
  if (keyed) [...a.childNodes].forEach(n => n.nodeType !== 1 && n.remove());
  const had = [...a.childNodes], wanted = keys(want), old = keyed ? new Map(keys(had).map((k, i) => [k, had[i]])) : had;
  want.forEach((n, i) => {
    const at = a.childNodes[i] || null, was = keyed ? old.get(wanted[i]) : old[i];
    if (keyed) old.delete(wanted[i]);
    if (!was) return void a.insertBefore(n, at);
    if (keyed && was !== at) a.insertBefore(was, at);
    morph(was, n);
  });
  (keyed ? [...old.values()] : old.slice(want.length)).forEach(n => n.remove());
}
function draw() {
  if (!root) return;
  const fresh = document.createElement('template'), had = root.contains(document.activeElement);
  fresh.innerHTML = view();
  children(root, fresh.content);
  if (had && !root.contains(document.activeElement)) root.querySelector('h1')?.focus();  // what had focus left: the heading takes it
  showLog();
}

/* ---------- A run's log: /api/terminal's bytes as plain text ---------- */
const ANSI = /\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])/g;
// As a terminal leaves each line: after a \r the text that follows writes over its start, or over nothing once it erases
// the line (sync.py's \r\x1b[2K before a status or a progress redrawn), and escape codes are dropped
const ERASE = /^\x1b\[[02]?K/;
const plain = text => text.split('\n').map(line => line.split('\r').reduce((shown, part) => {
  const over = part.replace(ANSI, '');
  return ERASE.test(part) ? over : over + shown.slice(over.length);
}, ''));
const marked = lines => lines.map(l => /ERROR|✗|^failed/.test(l) ? `<span class="e">${esc(l)}</span>` : l.startsWith('──') ? `<span class="h">${esc(l)}</span>`
  : esc(l)).join('\n');
function showLog() {
  const el = root.querySelector('pre[data-own]');
  if (!el) return closeLog();
  if (LOG.run !== params.run) openLog(params.run);
  el.innerHTML = LOG.done + marked(plain(LOG.tail.replace(/\x1b(\[[0-?]*[ -/]*)?$/, '')));  // an escape code cut in two: its rest comes next
}
function openLog(run) {
  closeLog();
  const ws = LOG.ws = new WebSocket(`${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}/api/terminal?run=${encodeURIComponent(run)}`);
  const text = new TextDecoder();
  LOG.run = run;
  ws.binaryType = 'arraybuffer';
  ws.onmessage = e => {
    LOG.tail += text.decode(e.data, { stream: true });
    const cut = LOG.tail.lastIndexOf('\n') + 1;  // whole lines are final; the last one can still be written over
    LOG.done += cut ? `${marked(plain(LOG.tail.slice(0, cut - 1)))}\n` : '';
    LOG.tail = LOG.tail.slice(cut);
    root && showLog();
  };
  ws.onclose = e => {  // nothing came: no log was kept, so the lines its card accounts for
    const h = S.runs?.find(c => c.id === run);
    if (LOG.ws !== ws || LOG.done || LOG.tail || !h) return;
    LOG.done = e.wasClean ? marked([`▸ ${name(h)} on ${svc(h.service)}`, out(h)[2](h) || '']) : '<span class="e">The log didn’t load. Try again.</span>';
    root && showLog();
  };
}
function closeLog() {
  LOG.ws?.close();
  Object.assign(LOG, { run: '', ws: null, done: '', tail: '' });
}

/* ---------- The server ---------- */
// The read out (one asked before the screen was left, a session that ended say, is never the latest), the one asked
// for meanwhile, which runs after it, a sync asked for and not yet answered, and the timer that takes Synced away
let asking = null, rerun = null, posting = false, syncedTimer = 0;
function refresh() {  // ends once the screen shows what the server says now
  if (asking) return rerun ??= asking.then(() => { rerun = null; return root && refresh(); });
  const mine = asking = read(() => asking === mine).finally(() => { if (asking === mine) asking = null; });
  return mine;
}
async function read(latest) {
  try {
    const [runs, busyNow, waiting] = await Promise.all([api('/api/runs'), api('/api/busy'), api('/api/leftovers'),
      api('/api/log').then(log => latest() && syncState(log))]);  // a sync shows as soon as its answer comes
    if (!latest()) return;
    Object.assign(S, { runs, approvals: busyNow.approvals.filter(a => a.run), leftovers: waiting.items, questions: busyNow.audio_questions });
    delete S.err.load;
  } catch (e) {
    if (!latest()) return;
    S.err.load = e.message;  // shown under the heading, or as the whole screen while nothing has loaded
  }
  draw();
}
// Syncing while /api/log says so, then Synced for 2 s; not decided while a press of Sync Now waits for its answer
function syncState(log) {
  if (posting || S.syncing === log.running) return;
  if (S.syncing) {
    S.synced = true;
    say('Synced');
    clearTimeout(syncedTimer);
    syncedTimer = setTimeout(() => { S.synced = false; draw(); }, 2000);
  }
  S.syncing = log.running;
  draw();
}
// One action of a row or a card: its button busy meanwhile, and the server's words under it when refused. A row still
// there afterwards (the same question asked again, a job held by Pause All, a refresh refused) gives its button back.
const act = (button, label, key, call, done) => busy(button, label, async () => {
  const visit = root, error = await call().then(() => null, e => e);
  if (root !== visit) return LATE;  // the screen was left before the answer came, opened again or not: nothing to say or keep
  if (error) {
    S.err[key] = error.message;
    draw();
    say(error.message);
    return LATE;
  }
  delete S.err[key];
  done?.();  // what follows an answer: only one of this visit's, and not refused
  await refresh();
  if (button.isConnected) return LATE;
});
async function sync() {
  const visit = root;
  delete S.err.sync;
  posting = S.syncing = true;  // from the press: a second press asks for nothing
  draw();
  // 409: one is running already, which is what was asked for. Any answer, or none, is checked against /api/log.
  const error = await api('/api/sync', {}).then(() => null, e => e.status === 409 ? null : e);
  if (root !== visit) return;
  posting = false;
  asking = null;  // a read asked before the sync was says nothing of it: not that it is over
  S.syncing = !error;
  await refresh();  // Synced, said there, when it is over already
  if (root !== visit || !S.syncing && !error) return;
  if (!S.syncing) S.err.sync = error.message;  // shown only now: the answer lost, it can be running after all
  draw();
  say(S.syncing ? 'Syncing' : error.message);
}
function onClick(e) {
  const link = e.target.closest('.hrow a.t'), b = e.target.closest('button'), d = b?.dataset ?? {};
  // wide: the run's log opens or closes under its row, in place, and the address follows; a modified click opens a tab
  if (link && !narrow() && !(e.metaKey || e.ctrlKey || e.shiftKey || e.altKey)) {
    e.preventDefault();
    const run = link.hash.split('/log/')[1], open = run !== params.run;  // the open row's click closes it
    history.replaceState(null, '', open ? link.hash : '#/downloads');
    params = open ? { run } : {};
    draw();
    return link.focus({ preventScroll: true });
  }
  if (!b) return;
  const c = S.runs?.find(r => r.id === (d.unqueue || d.retry)), i = S.leftovers.find(f => f.folder === d.delete), inLog = params.run;
  if ('sync' in d) sync();
  if (d.stop) act(b, 'Stopping', `s:${d.stop}`, () => api(`/api/runs/${d.stop}/stop`, {}));
  if (d.resume) act(b, 'Resuming', `r:${d.resume}`, () => api(`/api/jobs/${d.resume}/resume`, {}));
  if (d.unqueue && c) act(b, 'Removing', `q:${c.id}`, () => api(`/api/queue/${c.episodeId}/remove${c.instance ? `?sonarr=${encodeURIComponent(c.instance)}` : ''}`, {}));
  if (d.retry && c) act(b, 'Retrying', `h:${c.id}`, () => api('/api/download', { episodeIds: [c.episodeId], retry: true,
    ...(c.batch ? { batch: c.batch } : {}), ...(c.instance ? { sonarr: c.instance } : {}) }),
    () => inLog && inLog === params.run && narrow() && location.replace('#/downloads'));  // its run folds into the retry: back to the list
  if (d.import) act(b, 'Importing', `f:${d.import}`, () => api('/api/leftovers/import', { folder: d.import }));
  if (i) confirmed(`Delete ${label(i)}?`, 'Delete').then(yes => yes && act(b, 'Deleting', `f:${i.folder}`, () => api('/api/leftovers/delete', { folder: i.folder })));
  if (d.copy) navigator.clipboard.writeText(d.copy).then(() => say('Code copied'), error => say(error.message));
}
function onSubmit(e) {
  e.preventDefault();
  const form = e.target, id = form.dataset.answer;
  if (id) act(form.querySelector('button'), 'Sending', `a:${id}`, () => api(`/api/runs/${id}/input`, { response: form.answer.value }));
}

export function render(main, p) {
  root = main;
  params = p;
  draw();
  main.addEventListener('click', onClick);
  main.addEventListener('submit', onSubmit);
  // service names and series art: without them, the tags and plain tiles show; refused, asked again on the next visit
  if (!library) state().then(draw, () => {});
  refresh();
  const stopLive = live(cards => {
    const changed = cards.map(c => c.id).join() !== S.live.map(c => c.id).join();
    S.live = cards;
    changed ? refresh() : draw();  // one started or ended: the queue, the history and the folder changed with it
  });
  const tick = setInterval(() => (S.syncing || S.live.length) && refresh(), 5000);  // approvals and a sync's end have no stream
  return () => {
    root = null;
    asking = rerun = null;  // what is still out is not the next visit's: it asks afresh
    posting = false;
    S.err = {};
    clearTimeout(syncedTimer);
    S.syncing = S.synced = false;  // the next visit asks /api/log: a sync asked for here may never have started
    stopLive();
    clearInterval(tick);
    closeLog();
  };
}
