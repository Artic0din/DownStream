import { afterPaint, esc, ic, glyph, empty, failed, field, skeleton, api, busy, confirmed, live, activation, say, sheet, LATE, S as library, state, svc, day, time, when, img,
  epLine, goRow, badge, needing, checkSync, onSync, syncErr, isSyncing, redraw, registerResetHook, session } from 'app';
import { createTerminalController } from '../../../../frontend/src/api/terminal.ts';
import { collectOpts, explicitEmptyFields, explicitEmptySpecs, fmtOpts, parseOpts, syncExplicitEmpty } from './options.js';
const PAGE_SIZE = 20, MAX_LOG_LINES = 2000, MAX_TAIL_CHARS = 32768;
const S = { runs: null, rawList: null, approvals: [], leftovers: [], questions: 0, live: [], filter: 'all', limit: PAGE_SIZE, pausedAll: false, details: '', err: {} };
const LOG = { lines: [], tail: '', err: false, el: null, tailEl: null, tailText: '' };
let root = null, params = {}, optsSeq = 0, moreSeq = 0, terminal = null;
const loadedRuns = () => S.rawList || [...(S.runs?.queued || []), ...(S.runs?.items || []), ...(S.runs?.selected ? [S.runs.selected] : [])];
const findRun = id => (id ? loadedRuns().find(r => r.id === id) || null : null);
const hasData = () => !!(S.runs || S.rawList);
const videoTag = v => v ? [v.quality && `${v.quality}p`, { AVC: 'H.264', HEVC: 'H.265' }[v.vcodec] || v.vcodec].filter(Boolean).join(' ') : '';
/* ---------- Words and figures ---------- */
const gb = (bytes, digits = 1) => (bytes / 1e9).toFixed(digits);
const name = c => `${c.series} ${c.sxxeyy}`.trim();  // a movie has no SxxEyy
const note = key => S.err[key] ? `<p class="fnote bad">${ic('alert')}${esc(S.err[key])}</p>` : '';
const lazy = src => img(src, '', 'decoding="async" loading="lazy"');
let seriesByTvdb, activeEpKeys, failures;
const art = c => seriesByTvdb.get(c.tvdbId) || {};
const thumb = c => art(c).fanart ? `<div class="thumb">${lazy(art(c).fanart)}</div>` : `<div class="thumb none">${ic('series')}</div>`;
const episode = c => `${c.instance || ''}:${c.tvdbId}:${c.sxxeyy}`;
const OUT = { downloaded: ['check', 'ok', () => 'Imported'], failed: ['x', 'bad', h => h.cause, true], import: ['bang', 'warn', () => 'Not imported'],
  kept: ['bang', 'warn', h => h.cause], unavailable: ['clock', '', h => h.cause], stopped: ['stop', '', () => 'Stopped', true],
  cancelled: ['x', '', () => 'Cancelled'], interrupted: ['bang', '', () => 'Interrupted', true] };
const out = h => OUT[h.outcome] || ['bang', '', () => h.outcome];
// Tried again only when its episode neither downloads nor waits in the queue
const free = h => h.episodeId && !activeEpKeys.has(episode(h));
const again = h => out(h)[3] && free(h);
// Why a job paused itself (sync.py pause_job, from jobs.classify_failure)
const PAUSED_BY = { proxy: () => 'The proxy failed', provider_access: c => `${svc(c.service)} refused access`, cdm_route: () => 'The CDM failed',
  storage: () => 'The downloads folder can’t be written', output_path: () => 'The episode file can’t be written' };
// A run that went wrong: the one step that puts it right, the first row its outcome, code and words fit (jobs.classify_failure)
const RECOVERY = [
  [/^import |not imported|import failed|waiting in downloads/, 'Review Import', () => '#/downloads/waiting'],
  [/storage|output_path|no space|disk full|enospc|read-only|not enough free space|make room|to keep free|room kept free|erofs|permission denied/, 'Review Storage', () => '#/settings/downloads'],
  [/wrong_number|numbering|unmatched|invalid_title|another episode, by its title/, 'Review Numbering', h => h.tvdbId ? `#/series/${h.tvdbId}/setup` : ''],
  [h => (!h.paused || h.pause?.code === 'provider_access') && h.outcome !== 'unavailable' && S.live.some(c => c.prompt && c.prompt.service === h.service), 'Enter Code', () => '#/downloads'],
  [/auth_failed|provider_access|unauthori[sz]ed|not logged|authenticat|sign ?in|log ?in|cookie|session expired|expired session|credentials/, 'Sign In', () => '#/services'],
  [/unavailable|timed? ?out|try again later/, 'Retry Later', null],
];
function recoveryAction(h) {
  if (h.paused ? !h.pause?.code : ['downloaded', 'stopped', 'cancelled', 'running'].includes(h.outcome)) return null;
  const auth = Object.keys(h.auth_failures || {}).length && 'auth_failed';
  const text = [h.outcome, h.failure_code, h.failure_stage, h.error_code, h.pause?.code, auth, h.cause, h.detail].filter(Boolean).join(' ').toLowerCase();
  const [, label, to] = RECOVERY.find(([test]) => typeof test === 'function' ? test(h) : test.test(text)) || [];
  return label ? { label, href: to?.(h) } : null;
}
function recovery(h) {
  const r = recoveryAction(h);
  if (r?.href) return `<a class="btn sm primary" href="${esc(r.href)}" ${r.label === 'Enter Code' ? `data-enter-code="${esc(h.service || '')}"` : ''}>${r.label}</a>`;
  if (!r || r.href !== undefined || !free(h) || again(h)) return '';  // a run Retry already offers to try again needs no second button
  return h.retry_at ? `<span class="status">${glyph('', 'clock')}${esc(retriesAt(h.retry_at))}</span>`  // put off already (POST /api/ui/download defer)
    : `<button class="btn sm primary" type="button" data-retry-later="${esc(h.id)}">${ic('retry')}${r.label}</button>`;
}
const retriesAt = at => `Retries at ${time(at * 1000)}`;
/* ---------- Cards and rows ---------- */
function stage(key, c, icon, who, service, text, rest) {
  const a = art(c), backdrop = a.fanart || a.poster, safeKey = esc(key);
  return `<section class="stage card ask" aria-labelledby="${safeKey}" data-key="${safeKey}">${backdrop
    ? `<div class="amb" aria-hidden="true" data-key="amb">${lazy(backdrop)}</div>` : ''}${a.fanart ? `<div class="band" data-key="band">${lazy(a.fanart)}</div>` : ''}
    <div class="copy" data-key="copy"><div class="who">${glyph('warn', icon)}${esc(who)}</div>
    <div class="ttl"><b>${esc(c.series)}</b> · ${[epLine(c.sxxeyy, c.title), esc(svc(service))].filter(Boolean).join(' · ')}</div>
    <h2 class="q ${[...text].length > 90 ? 'long' : ''}" id="${safeKey}">${esc(text)}</h2>${rest}<div class="acts"><button class="btn" type="button"
    data-stop="${esc(c.id)}" aria-label="Stop ${esc(name(c))}">${ic('stop', 'fill')}Stop</button></div>${note(`s:${c.id}`)}</div></section>`;
}
const askCard = c => stage(`q-${c.prompt.id}`, c, 'ask', 'Needs Your Answer', c.prompt.service, c.prompt.text, `<form data-answer="${esc(c.id)}" novalidate>
  <input class="field" name="answer" aria-labelledby="q-${esc(c.prompt.id)}" autocomplete="one-time-code" ${/\b\d+-digit\b/i.test(c.prompt.text)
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
  const raw = muxing ? c.mux && 100 * c.mux.done / c.mux.total : L.progress;
  const num = raw == null || raw === '' ? NaN : Number(raw), p = Number.isFinite(num) ? Math.min(100, Math.max(0, num)) : null;
  const moving = !finishing && p != null;
  const stat = finishing ? [finishing] : muxing ? [c.mux ? `Muxing · ${gb(Math.min(c.mux.done, c.mux.total), 2)} of ${gb(c.mux.total, 2)} GB` : 'Muxing']
    : moving ? [[`${Math.floor(p)}%`, L.total_tracks ? `${L.completed_tracks} of ${L.total_tracks} tracks` : ''].filter(Boolean).join(' · '), L.speed] : [];
  const vo = videoTag(c.video_override);
  const trks = (c.tracks || []).map(t => `<span class="trk">${esc(t.label)}${t.progress != null && t.progress < 100 ? ` · ${Math.floor(t.progress)}%` : ''}</span>`).join('');
  const batchActs = c.batch ? `<div class="job-acts"><button class="btn sm" type="button" data-job-pause="${esc(c.batch)}" aria-label="Pause Job, ${esc(c.series)}">${
    ic('pause')}Pause Job</button><button class="btn sm" type="button" data-job-opts="${esc(c.batch)}" data-job-svc="${esc(c.service || '')}">Options</button>
    <button class="btn sm danger" type="button" data-job-stop="${esc(c.batch)}" aria-label="Stop Job, ${esc(c.series)}">${ic('stop', 'fill')}Stop Job</button></div>` : '';
  return `<div class="job" data-key="n:${esc(c.id)}">${thumb(c)}<div><div class="t">${esc(c.series)}${vo ? ` <span class="trk">${esc(vo)}</span>` : ''}</div>
    <div class="s">${epLine(c.sxxeyy, c.title)}</div>${moving
      ? `<progress class="bar" value="${Math.max(0, Math.min(100, p))}" max="100" aria-label="${esc(name(c))}" aria-valuenow="${Math.floor(p)}" aria-valuemin="0" aria-valuemax="100"></progress>`
      : `<div class="bar busy" role="progressbar" aria-label="${esc(name(c))}"><i></i></div>`}
    <div class="stat">${stat.map(x => `<span>${esc(x)}</span>`).join('')}</div>${trks ? `<div class="tracks">${trks}</div>` : ''}${batchActs}${note(`s:${c.id}`)}${
      c.batch ? `${note(`jp:${c.batch}`)}${note(`js:${c.batch}`)}` : ''}</div>
    ${finishing ? '<span></span>' : `<button class="icon-btn" type="button" data-stop="${esc(c.id)}" aria-label="Stop ${esc(name(c))}">${ic('stop', 'fill')}</button>`}</div>`;
}
const part = (key, title, rows, acts = '') => rows ? `<div data-key="${esc(key)}"><div class="sec"><h2>${esc(title)}</h2>${acts}</div><div class="jobs">${rows}</div></div>` : '';
function queue(waiting) {
  const held = waiting.filter(c => c.paused && c.batch), plain = waiting.filter(c => !held.includes(c));
  const rows = plain.map(c => `<div class="job small" data-key="w:${esc(c.id)}">${thumb(c)}<div><div class="t">${esc(c.series)}</div>
    <div class="s">${epLine(c.sxxeyy, c.title)}</div>${note(`q:${c.id}`)}</div><button class="icon-btn" type="button" data-unqueue="${esc(c.id)}"
    aria-label="Remove ${esc(name(c))} from the queue">${ic('x', 'b')}</button></div>`).join('');
  const batches = [...new Set(held.map(c => c.batch))];
  const jobs = batches.map(batch => {
    const cs = held.filter(c => c.batch === batch), why = PAUSED_BY[cs[0].pause?.code]?.(cs[0]), rec = recovery(cs[0]);
    let doneCount = 0, totalCount = cs.length;
    if (S.rawList) {
      const all = S.rawList.filter(c => c.batch === batch);
      doneCount = all.filter(c => c.outcome === 'downloaded').length;
      totalCount = all.length;
    } else if (S.runs?.batch_progress?.[batch]) {
      doneCount = S.runs.batch_progress[batch].done;
      totalCount = S.runs.batch_progress[batch].total;
    }
    return `<div class="job small" data-key="p:${esc(batch)}">${thumb(cs[0])}<div><div class="t">${esc(cs[0].series)}</div>
      <div class="s">${epLine(cs.map(c => c.sxxeyy).filter(Boolean).join(', '), `${doneCount} of ${totalCount} done`)}</div>
      ${why ? `<div class="status warn">${glyph('warn', 'pause')}${esc(why)}</div>` : ''}${rec ? `<div class="job-acts">${rec}</div>` : ''}${note(`r:${batch}`)}${note(`js:${batch}`)}</div>
      <div class="tb-acts"><button class="btn sm" type="button" data-resume="${esc(batch)}" aria-label="Resume ${esc(cs[0].series)}">${ic('play', 'fill')}Resume</button>
      <button class="icon-btn" type="button" data-job-stop="${esc(batch)}" aria-label="Stop ${esc(cs[0].series)} job">${ic('stop', 'fill')}</button></div></div>`;
  }).join('');
  const qAct = plain.length > 1 ? '<button class="btn sm" type="button" data-pause-all>Pause All</button>' : '';
  const pAct = batches.length > 1 || S.pausedAll || held.some(c => c.pause_all) ? '<button class="btn sm" type="button" data-resume-all>Resume All</button>' : '';
  return part('queued', 'Queued', rows, qAct + note('pa')) + part('paused', 'Paused', jobs, pAct + note('ra'));
}
const retryButton = h => `<button class="btn sm" type="button" data-retry="${esc(h.id)}" aria-label="Retry ${esc(name(h))}">${ic('retry')}Retry</button>`;
const requeueButton = h => `<button class="btn sm" type="button" data-requeue="${esc(h.id)}" aria-label="Queue ${esc(name(h))} again">${ic('retry')}Queue Again</button>`;
const logBox = h => `<pre class="log" role="log" aria-label="${esc(name(h))} log" id="log-${esc(h.id)}" data-own data-key="log:${esc(h.id)}" ${
  S.details === h.id ? '' : 'hidden'}></pre>`;
const detailsButton = h => `<button class="btn sm" type="button" data-details="${esc(h.id)}" aria-expanded="${S.details === h.id}" aria-controls="log-${esc(h.id)}">${
  S.details === h.id ? 'Hide Details' : 'View Details'}</button>`;
const batchKey = h => JSON.stringify([h.batch, h.instance, h.service]);
const failedItems = h => {
  if (S.rawList) return failures.get(batchKey(h)) || [];
  const ids = (h.batch && S.runs?.batch_failures?.[h.batch]) || [];
  const inst = h.instance || '';
  return ids.filter(id => !S.live.some(c => (c.instance || '') === inst && c.episodeId === id));
};
function retryOptions(h) {
  if (!again(h)) return '';
  const ids = failedItems(h);
  const button = (attr, title) => `<button class="btn sm" type="button" data-${attr}="${esc(h.id)}">${title}</button>`;
  return button('retry-options', 'Retry With Options') + (ids.length > 1 ? button('retry-batch', `Retry ${ids.length} Failed With Options`) : '');
}
function reference(h) {
  const ref = /\(ref ([a-f0-9]{6,32})\)/.exec([h.cause, h.detail].join(' '))?.[1];
  return ref ? `<button class="btn sm" type="button" data-error-ref="${ref}">Error ref ${ref}</button>` : '';
}
async function showReference(ref) {
  const visit = root, d = sheet(`Error ref ${ref}`, '<pre class="log" role="log">Loading…</pre>', { cancel: 'Close' }), pre = d.querySelector('pre');
  const answer = await api(`/api/downloader/log?ref=${encodeURIComponent(ref)}`).catch(e => ({ log: e.message }));
  if (root !== visit || !d.open || !pre?.isConnected) return;
  pre.textContent = answer.log || 'This error is no longer in the recent log.';
}
const logActs = (h, showRetry = true) => `<div class="acts">${recovery(h)}${showRetry && again(h) ? retryButton(h) : ''}${
  h.outcome === 'cancelled' && h.episodeId ? requeueButton(h) : ''}${retryOptions(h)}${reference(h)}${detailsButton(h)}
  <a class="btn sm" href="/api/runs/${esc(encodeURIComponent(h.id))}/diagnostic" download>Download Diagnostic Report</a>
  ${h.batch ? `<button class="btn sm danger" type="button" data-job-del="${esc(h.batch)}">Delete Job</button>` : ''}</div>${h.batch ? note(`jd:${h.batch}`) : ''}${note(`rq:${h.id}`)}`;
const FILTERS = [['all', 'All', () => true], ['downloaded', 'Imported', h => h.outcome === 'downloaded'], ['failed', 'Failed', h => h.outcome === 'failed'],
  ['stopped', 'Stopped', h => ['stopped', 'cancelled', 'interrupted'].includes(h.outcome)],
  ['kept', 'Downloaded Only', h => ['kept', 'import'].includes(h.outcome)], ['unavailable', 'Unavailable', h => h.outcome === 'unavailable']];
const historyRows = (history, open) => history.map(h => {
  const [icon, cls, text] = out(h), sel = h.id === open, retry = again(h);
  const trailBtn = retry && !sel ? retryButton(h) : h.outcome === 'cancelled' && h.episodeId && !sel ? requeueButton(h)
    : `<span class="num">${when(h.ended || h.started)}</span>`;
  return `<div class="cell hrow ${sel ? 'sel' : ''}" data-key="h:${esc(h.id)}">${glyph(`${cls} lg`, icon)}<a class="t"
    href="#/downloads/log/${esc(h.id)}" ${sel ? 'aria-current="true"' : ''}>${esc(h.series)}
    <span class="s ${cls === 'bad' ? 'bad' : ''} clamp2">${epLine(h.sxxeyy, text(h))}</span></a><div class="trail">${trailBtn}${ic('chev', 'chev')}</div>
    ${note(`h:${h.id}`)}${note(`rq:${h.id}`)}</div>${sel ? `<div class="logp" data-key="l:${esc(h.id)}">${logActs(h)}${logBox(h)}</div>` : ''}`;
}).join('');
const label = i => `${i.series || art(i).title || ''} ${i.sxxeyy}`.trim();
const leftoverRows = () => S.leftovers.map(i => `<div class="leftrow" data-key="f:${esc(i.folder)}"><div class="t">${esc(i.series || art(i).title)}
  <span class="code">${esc(i.sxxeyy)}</span></div>${i.cause ? `<div class="s">${esc(i.cause)}</div>` : ''}<div class="s">${gb(i.size)} GB ·
  ${day(i.since * 1000)}</div>${note(`f:${i.folder}`)}<div class="btnrow"><button class="btn sm" type="button" data-import="${esc(i.folder)}"
  aria-label="Import ${esc(label(i))}">Import</button><button class="btn sm danger" type="button" data-delete="${esc(i.folder)}"
  aria-label="Delete ${esc(label(i))}">${ic('trash')}Delete</button></div></div>`).join('');
const waitingRegion = (body, top) => `<section ${top ? '' : 'class="wide-only"'} aria-labelledby="wti" data-key="wait">${top
  ? '<div class="titlebar"><h1 class="large" id="wti" tabindex="-1">Ready to Import</h1>' : '<div class="sec"><h2 id="wti">Ready to Import</h2>'}</div>${body}</section>`;

/* ---------- Views ---------- */
const attention = () => S.leftovers.length ? `<nav class="group ways narrow-only" aria-label="Needs attention" data-key="attn">${
  goRow('#/downloads/waiting', 'Ready to Import', `<span class="num">${S.leftovers.length}</span>`)}</nav>` : '';
const tools = () => `<nav class="group ways narrow-only" aria-label="More downloads" data-key="more">${goRow('#/downloads/catchup', 'Catch-Up')}
  ${goRow('#/downloads/upgrades', 'Upgrades')}${goRow('#/downloads/languages', 'Languages', badge(S.questions),
  S.questions ? `aria-label="${needing('Languages', S.questions)}"` : '')}${goRow('#/downloads/stats', 'Stats')}</nav>`;
const more = () => attention() + tools();
function head() {
  const errLine = syncErr ? `<p class="fnote bad">${ic('alert')}${esc(syncErr)}</p>` : '';
  return `<div class="titlebar"><h1 class="large" id="view-h" tabindex="-1">Downloads</h1></div>${errLine}${note('load')}${note('clear')}`;
}
const back = `<div class="navrow"><a class="back" href="#/downloads">${ic('back')}Downloads</a></div>`;
const loading = `<div class="dl" aria-hidden="true"><div><div class="sec"><h2>Now</h2></div><div class="jobs">${
  '<div class="job"><div class="thumb"></div><div><i class="sk"></i><i class="sk"></i></div></div>'.repeat(2)}</div></div>
  <div><div class="sec"><h2>History</h2></div>${skeleton(4)}</div></div>`;
function list(open) {
  if (!hasData()) return head() + loading + more();
  const asking = S.live.filter(c => c.prompt);
  const waiting = S.rawList ? S.rawList.filter(c => c.waiting) : (S.runs.queued || []);
  const approvals = S.approvals.map(a => [a, S.live.find(c => c.id === a.run && !c.prompt)]).filter(([, c]) => c);
  const now = S.live.filter(c => !c.prompt && !approvals.some(([, a]) => a === c));
  const fdef = FILTERS.find(([k]) => k === S.filter) || FILTERS[0];
  let counts, page, shownPage, rest, hasAnyHistory;
  if (S.rawList) {
    const history = S.rawList.filter(c => !c.waiting && c.outcome !== 'running');
    hasAnyHistory = history.length > 0;
    counts = Object.fromEntries(FILTERS.map(([k, , fn]) => [k, k === 'all' ? history.length : history.filter(fn).length]));
    const filtered = history.filter(fdef[2]), openIdx = open ? filtered.findIndex(h => h.id === open) : -1;
    page = filtered.slice(0, Math.max(S.limit, openIdx + 1));
    shownPage = page;
    rest = filtered.length - page.length;
  } else {
    counts = S.runs.counts || { all: 0 };
    page = S.runs.items || [];
    hasAnyHistory = (counts.all || 0) > 0 || page.length > 0;
    const sel = open && S.runs.selected?.id === open && !page.some(h => h.id === open) ? S.runs.selected : null;
    shownPage = sel ? [sel, ...page] : page;
    rest = Math.max(0, (S.runs.total || 0) - page.length);
  }
  if (!S.live.length && !waiting.length && !hasAnyHistory && !S.leftovers.length) {
    return head() + empty('down', 'No Downloads', 'New episodes download here after they air.') + more();
  }
  const cards = approvals.map(([a, c]) => approvalCard(a, c)).join('') + asking.map(askCard).join('');
  const idle = !cards && !now.length && !waiting.length;
  const filterBar = `<div class="hfilters" role="group" aria-label="Filter history" data-key="hflt">${FILTERS.map(([k, lbl]) => {
    const n = counts[k] || 0;
    return n || k === 'all' ? `<button class="btn sm ${S.filter === k ? 'on' : ''}" type="button" data-hfilter="${k}" aria-pressed="${S.filter === k}">${lbl}${
      k === 'all' ? '' : ` <span class="num">${n}</span>`}</button>` : '';
  }).join('')}</div>`;
  const histSec = hasAnyHistory ? `<section aria-labelledby="hist" data-key="hist"><div class="sec"><h2 id="hist">History</h2>
    <button class="btn sm" type="button" data-clear-hist>Clear History</button></div>${filterBar}<div class="group">${shownPage.length ? historyRows(shownPage, open)
    : '<div class="cell"><span class="quiet">No matching downloads</span></div>'}${rest > 0 ? `<button class="cell go" type="button" data-more><span>Show more (${rest})</span>
    <span class="trail">${ic('chev', 'chev')}</span></button>` : ''}</div></section>` : '';
  const right = [S.leftovers.length && waitingRegion(`<div class="group">${leftoverRows()}</div>`), histSec].filter(Boolean);
  const left = [cards && `<div data-key="asks">${cards}</div>`, attention(), part('now', 'Now', now.map(jobRow).join('')), queue(waiting), tools()];
  return `${head()}<div class="dl ${idle ? 'idle' : ''}" data-key="dl"><div data-key="leftcol">${left.join('')}</div>
    <div data-key="rightcol">${right.join('')}</div></div>`;
}
function logScreen(h) {
  if (!h) return `${back}<div class="titlebar"><h1 class="large" id="view-h" tabindex="-1">Log</h1></div>${hasData()
    ? empty('down', 'No Log', 'This run is no longer in the history.') : skeleton(1)}`;
  const [icon, cls, text] = out(h);
  return `${back}<div class="titlebar"><div><h1 class="large" id="view-h" tabindex="-1">${esc(h.series)}</h1><div class="status ${cls}">
    ${glyph(cls, icon)}${epLine(h.sxxeyy, h.outcome === 'failed' ? 'Failed' : text(h))} · ${when(h.ended || h.started)}</div></div>
    ${again(h) ? retryButton(h) : ''}</div>${note(`h:${h.id}`)}<div class="group">${logActs(h, false)}${logBox(h)}</div>`;
}
const waitingScreen = () => back + waitingRegion(S.leftovers.length ? `<div class="group">${leftoverRows()}</div>`
  : hasData() ? empty('tray', 'Nothing Waiting', 'Episodes that finish downloading but don’t import show up here.') : skeleton(2), true);
const narrow = () => root?.closest('.app').clientWidth < 800;  // no root: the screen was left before an answer came
function view() {
  const pushed = params.view === 'waiting' ? 'Ready to Import' : params.run && narrow() ? 'Log' : '';
  if (!hasData() && S.err.load) return pushed ? back + failed(pushed, 'Can’t Load Downloads', S.err.load) : failed('Downloads', 'Can’t Load Downloads', S.err.load) + more();
  if (params.view === 'waiting') return waitingScreen();
  const h = params.run && findRun(params.run);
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
  seriesByTvdb = new Map(library?.series.map(s => [s.tvdbId, s]));
  const queuedNow = S.rawList ? S.rawList.filter(c => c.waiting) : (S.runs?.queued || []);
  activeEpKeys = new Set([...S.live, ...queuedNow].map(episode));
  failures = new Map();
  if (S.rawList) {
    for (const [key, items] of Map.groupBy(S.rawList.filter(c => c.batch), batchKey)) {
      const first = [...Map.groupBy(items, c => c.episodeId).values()].map(group => group[0]);
      failures.set(key, first.filter(c => c.outcome === 'failed' && free(c)).map(c => c.episodeId));
    }
  }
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
const lineClass = l => /ERROR|✗|^failed/.test(l) ? 'e' : l.startsWith('──') ? 'h' : '';
const lineNode = l => {
  const cls = lineClass(l);
  return cls ? Object.assign(document.createElement('span'), { className: cls, textContent: `${l}\n` }) : document.createTextNode(`${l}\n`);
};
function syncTail() {
  if (!LOG.tailEl?.isConnected) return;
  const shown = plain(LOG.tail.replace(/\x1b(\[[0-?]*[ -/]*)?$/, ''))[0] || '';
  const cls = LOG.err ? 'e' : lineClass(shown);
  if (shown !== LOG.tailText || LOG.tailEl.className !== cls) {
    LOG.tailText = shown;
    LOG.tailEl.className = cls;
    LOG.tailEl.textContent = shown;
  }
}

function mountLog(el) {
  LOG.el = el;
  LOG.tailEl = document.createElement('span');
  LOG.tailText = '';
  const frag = document.createDocumentFragment();
  LOG.lines.forEach(l => frag.append(lineNode(l)));
  frag.append(LOG.tailEl);
  el.replaceChildren(frag);
  syncTail();
}

function appendLines(added) {
  if (!added.length) return;
  const keep = (added.length > MAX_LOG_LINES ? added.slice(-MAX_LOG_LINES) : added).map(l => l.length > MAX_TAIL_CHARS ? l.slice(-MAX_TAIL_CHARS) : l);
  const drop = Math.max(0, LOG.lines.length + keep.length - MAX_LOG_LINES);
  if (drop) LOG.lines.splice(0, drop);
  LOG.lines.push(...keep);
  if (!LOG.el?.isConnected || !LOG.tailEl) return;
  for (let i = 0; i < drop && LOG.el.firstChild && LOG.el.firstChild !== LOG.tailEl; i++) LOG.el.firstChild.remove();
  const frag = document.createDocumentFragment();
  keep.forEach(l => frag.append(lineNode(l)));
  LOG.el.insertBefore(frag, LOG.tailEl);
}

function resetLogBuffer(remount = false) {
  LOG.lines = [];
  LOG.tail = '';
  LOG.err = false;
  LOG.tailText = '';
  if (remount && LOG.el?.isConnected) {
    mountLog(LOG.el);
  } else {
    if (LOG.el?.isConnected) LOG.el.textContent = '';
    LOG.el = null;
    LOG.tailEl = null;
  }
}

function showLog() {
  const el = !document.hidden && root?.querySelector('pre[data-own]:not([hidden])');
  if (!el) return closeLog();
  if (terminal?.getRun() !== params.run) openLog(params.run);
  if (LOG.el !== el) mountLog(el);
}

function openLog(run) {
  closeLog();
  if (!terminal) return;
  terminal.open(run, {
    onChunk: chunk => {
      if (!root) return;
      LOG.tail += chunk;
      const cut = LOG.tail.lastIndexOf('\n') + 1;  // whole lines are final; the last one can still be written over
      if (cut) {
        const added = plain(LOG.tail.slice(0, cut - 1));
        LOG.tail = LOG.tail.slice(cut);
        appendLines(added);
      }
      const r = LOG.tail.lastIndexOf('\r');
      if (r > 0) {
        const prev = LOG.tail.slice(0, r);
        if (prev.includes('\r') || prev.length > 256) LOG.tail = `${plain(prev)[0]}\r${LOG.tail.slice(r + 1)}`;
      }
      if (LOG.tail.length > MAX_TAIL_CHARS) LOG.tail = LOG.tail.slice(-MAX_TAIL_CHARS);
      syncTail();
    },
    onClose: e => {  // nothing came: no log was kept, so the lines its card accounts for
      const h = findRun(run);
      if (LOG.lines.length || LOG.tail || !h) return;
      if (e.wasClean) {
        appendLines([`▸ ${name(h)} on ${svc(h.service)}`]);
        LOG.tail = (out(h)[2](h) || '').slice(0, MAX_TAIL_CHARS);
      } else {
        LOG.err = true;
        LOG.tail = 'The log didn’t load. Try again.';
      }
      if (root) syncTail();
    },
    onReset: () => {
      resetLogBuffer(true);
    },
  });
}

function closeLog() {
  terminal?.close();
  resetLogBuffer(false);
}

registerResetHook(() => {
  Object.assign(S, {
    runs: null,
    approvals: [],
    leftovers: [],
    questions: 0,
    live: [],
    filter: 'all',
    limit: PAGE_SIZE,
    pausedAll: false,
    details: '',
    err: {},
  });
  asking = rerun = null;
  optsSeq++;
  params = {};
  seriesByTvdb = activeEpKeys = failures = undefined;
  closeLog();
  terminal?.dispose();
  terminal = null;
});

/* ---------- The server ---------- */
let asking = null, rerun = null;
function runsUrl(limit, offset = 0) {
  const q = new URLSearchParams({ paginated: '1', limit: String(limit), offset: String(offset), outcome: S.filter });
  if (params.run) q.set('run_id', params.run);
  return `/api/runs?${q}`;
}
function refresh() {
  if (asking) return rerun ??= asking.then(() => { rerun = null; return root && refresh(); });
  const mine = asking = read(() => asking === mine).finally(() => { if (asking === mine) asking = null; });
  return mine;
}
async function read(latest) {
  const seq = ++moreSeq;
  try {
    const [runsResp, busyNow, waiting] = await Promise.all([api(runsUrl(Math.min(S.limit, 200), 0)), api('/api/busy'), api('/api/leftovers'),
      checkSync()]);
    if (!latest() || seq !== moreSeq) return;
    const runsState = Array.isArray(runsResp) ? { runs: null, rawList: runsResp } : { runs: runsResp, rawList: null };
    Object.assign(S, { ...runsState, approvals: busyNow.approvals.filter(a => a.run), leftovers: waiting.items, questions: busyNow.audio_questions });
    delete S.err.load;
  } catch (e) {
    if (!latest() || seq !== moreSeq) return;
    S.err.load = e.message;
  }
  draw();
}
async function loadMore() {
  if (!S.runs) return;
  const visit = root, seq = ++moreSeq, offset = S.runs.items.length, filter = S.filter;
  try {
    const next = await api(runsUrl(PAGE_SIZE, offset));
    if (root !== visit || seq !== moreSeq || S.filter !== filter || !S.runs || Array.isArray(next)) return;
    const seen = new Set(S.runs.items.map(r => r.id));
    const merged = [...S.runs.items, ...(next.items || []).filter(r => !seen.has(r.id))];
    S.runs = {
      ...next,
      items: merged,
      batch_failures: { ...(S.runs.batch_failures || {}), ...(next.batch_failures || {}) },
    };
    S.limit = Math.max(S.limit, merged.length);
  } catch (e) {
    if (root !== visit || seq !== moreSeq) return;
    S.err.load = e.message;
  }
  draw();
}
const act = (button, label, key, call, done) => busy(button, label, async () => {
  const visit = root, error = await call().then(() => null, e => e);
  if (root !== visit) return LATE;
  if (error) {
    S.err[key] = error.message;
    draw();
    say(error.message);
    return LATE;
  }
  delete S.err[key];
  done?.();
  await refresh();
  if (button.isConnected) return LATE;
});
async function openJobOpts(batch, service, retry = null) {
  const visit = root, seq = ++optsSeq;
  const [cur, cfg] = await Promise.all([
    retry ? { options: {}, service_options: {} } : api(`/api/jobs/${encodeURIComponent(batch)}/options`).catch(e => e),
    Array.isArray(library?.dl_options) ? null : api('/api/ui/config').catch(() => null),
  ]);
  if (root !== visit || seq !== optsSeq || !visit?.isConnected) return;
  if (cur instanceof Error) {
    S.err[`jp:${batch}`] = cur.message;
    draw();
    return say(cur.message);
  }
  const dlOpts = Array.isArray(library?.dl_options) ? library.dl_options : cfg?.dl_options;
  if (!Array.isArray(dlOpts)) {
    S.err[`jp:${batch}`] = 'Can’t load download option definitions. Try again.';
    draw();
    return say(S.err[`jp:${batch}`]);
  }
  if (S.err[`jp:${batch}`]) {
    delete S.err[`jp:${batch}`];
    draw();
  }
  const eeSpecs = explicitEmptySpecs(dlOpts), eeSkip = new Set(eeSpecs.map(o => o.flag));
  const d = sheet(retry ? 'Retry With Options' : 'Job Options', `<div class="group">${field('options', 'Download Options (--flag value)', { type: 'textarea', value: fmtOpts(cur.options, eeSkip) })}
    ${explicitEmptyFields('job', cur.options, eeSpecs)}
    ${field('service_options', 'Service Options (--flag value)', { type: 'textarea', value: fmtOpts(cur.service_options) })}</div>`, {
    action: retry ? 'Retry' : 'Save',
    submit: async form => {
      const opts = { service, options: collectOpts(form, form.options.value, 'job', eeSpecs), service_options: parseOpts(form.service_options.value) };
      if (retry) {
        await api('/api/ui/download', { ...opts, ...retry, retry: true });
        say('Retry queued');
        await refresh();
        return;
      }
      await api(`/api/jobs/${encodeURIComponent(batch)}/options`, opts);
      say('Job options saved');
    },
  });
  d.querySelector('form').addEventListener('change', e => syncExplicitEmpty(e.target));
}

function onClick(e) {
  const link = e.target.closest('.hrow a.t'), b = e.target.closest('button'), d = b?.dataset ?? {}, enter = e.target.closest('[data-enter-code]');
  if (enter) {
    const card = enter.dataset.enterCode && S.live.find(r => r.prompt && r.prompt.service === enter.dataset.enterCode);
    const code = (card && root.querySelector(`[data-answer="${CSS.escape(card.id)}"] input`)) || root.querySelector('[data-answer] input');
    if (code) {
      e.preventDefault();
      return code.focus();
    }
  }
  if (link && !narrow() && !(e.metaKey || e.ctrlKey || e.shiftKey || e.altKey)) {
    e.preventDefault();
    const run = link.hash.split('/log/')[1], open = run !== params.run;
    history.replaceState(history.state, '', open ? link.hash : '#/downloads');
    params = open ? { run } : {};
    draw();
    return link.focus({ preventScroll: true });
  }
  if (!b) return;
  const c = findRun(d.unqueue || d.retry || d.retryLater || d.requeue), i = S.leftovers.find(f => f.folder === d.delete);
  if (d.hfilter) {
    S.filter = d.hfilter; S.limit = PAGE_SIZE;
    const fdef = FILTERS.find(([k]) => k === S.filter) || FILTERS[0];
    if (params.run && !fdef[2](findRun(params.run) || {})) { history.replaceState(history.state, '', '#/downloads'); params = {}; }
    if (S.rawList) return draw();
    draw();
    return void refresh();
  }
  if ('more' in d) {
    if (S.rawList) { S.limit += PAGE_SIZE; return draw(); }
    return void loadMore();
  }
  if (d.details) { S.details = S.details === d.details ? '' : d.details; return draw(); }
  if ('clearHist' in d) {
    const what = S.filter === 'failed' ? 'failed' : 'all';
    confirmed(what === 'failed' ? 'Clear Failed History?' : 'Clear Download History?', what === 'failed' ? 'Clear Failed' : 'Clear All')
      .then(yes => yes && act(b, 'Clearing', 'clear', () => api('/api/runs/clear', { what }), () => say('History cleared')));
  }
  if ('pauseAll' in d) act(b, 'Pausing', 'pa', () => api('/api/jobs/pause-all', {}), () => { S.pausedAll = true; });
  if ('resumeAll' in d) act(b, 'Resuming', 'ra', () => api('/api/jobs/resume-all', {}), () => { S.pausedAll = false; });
  if (d.jobPause) act(b, 'Pausing', `jp:${d.jobPause}`, () => api(`/api/jobs/${encodeURIComponent(d.jobPause)}/pause`, {}));
  if (d.jobStop) act(b, 'Stopping', `js:${d.jobStop}`, () => api(`/api/jobs/${encodeURIComponent(d.jobStop)}/stop`, {}));
  if (d.jobDel) confirmed('Delete this job?', 'Delete').then(yes => yes && act(b, 'Deleting', `jd:${d.jobDel}`,
    () => api(`/api/jobs/${encodeURIComponent(d.jobDel)}`, undefined, 'DELETE')));
  if (d.errorRef) showReference(d.errorRef);
  if (d.retryOptions || d.retryBatch) {
    const h = findRun(d.retryOptions || d.retryBatch);
    if (h && again(h)) openJobOpts(h.batch, h.service, { episodeIds: d.retryBatch ? failedItems(h) : [h.episodeId],
      ...(h.batch ? { batch: h.batch } : {}), ...(h.instance ? { sonarr: h.instance } : {}) });
  }
  if (d.jobOpts) openJobOpts(d.jobOpts, d.jobSvc || '');
  if (d.stop) act(b, 'Stopping', `s:${d.stop}`, () => api(`/api/runs/${encodeURIComponent(d.stop)}/stop`, {}));
  if (d.resume) act(b, 'Resuming', `r:${d.resume}`, () => api(`/api/jobs/${encodeURIComponent(d.resume)}/resume`, {}));
  if (d.unqueue && c) act(b, 'Removing', `q:${c.id}`, () => api(`/api/queue/${c.episodeId}/remove${c.instance ? `?sonarr=${encodeURIComponent(c.instance)}` : ''}`, {}));
  if (d.requeue && c) act(b, 'Queueing', `rq:${c.id}`, () => api(`/api/queue/${c.episodeId}/add`, { batch: c.batch, run: c.id }));
  if (d.retry && c) act(b, 'Retrying', `h:${c.id}`, () => api('/api/ui/download', { episodeIds: [c.episodeId], retry: true,
    ...(c.batch ? { batch: c.batch } : {}), ...(c.instance ? { sonarr: c.instance } : {}) }),
    () => {
      if (location.hash !== `#/downloads/log/${c.id}` || !narrow()) return;
      history.replaceState(history.state, '', '#/downloads');
      redraw();
    });
  if (d.retryLater && c) act(b, 'Scheduling', `h:${c.id}`, () => api('/api/ui/download', { episodeIds: [c.episodeId], retry: true, defer: true,
    ...(c.batch ? { batch: c.batch } : {}), ...(c.instance ? { sonarr: c.instance } : {}) }).then(r => say(retriesAt(r.retry_at))));
  if (d.import) act(b, 'Importing', `f:${d.import}`, () => api('/api/leftovers/import', { folder: d.import }));
  if (i) confirmed(`Delete ${label(i)}?`, 'Delete').then(yes => yes && act(b, 'Deleting', `f:${i.folder}`, () => api('/api/leftovers/delete', { folder: i.folder })));
  if (d.copy) navigator.clipboard.writeText(d.copy).then(() => say('Code copied'), error => say(error.message));
}

function onSubmit(e) {
  e.preventDefault();
  const form = e.target, id = form.dataset.answer;
  if (id) act(form.querySelector('button'), 'Sending', `a:${id}`, () => api(`/api/runs/${encodeURIComponent(id)}/input`, { response: form.answer.value }));
}

export function render(main, p) {
  root = main;
  params = p;
  S.filter = 'all';
  S.limit = PAGE_SIZE;
  S.details = '';
  terminal?.dispose();
  terminal = createTerminalController({ session });
  let entering = true;
  main.addEventListener('click', onClick);
  main.addEventListener('submit', onSubmit);
  if (!library) state().then(draw, () => {});
  if (params.run && !findRun(params.run)) { S.runs = null; S.rawList = null; }
  if (hasData()) afterPaint().then(() => main === root && refresh());
  else refresh();
  let wasSyncing = isSyncing();
  const stopSync = onSync(st => {
    const done = wasSyncing && !st.syncing;
    wasSyncing = !!st.syncing;
    done ? refresh() : draw();
  });
  const stopLive = live(cards => {
    const changed = cards.map(c => c.id).join() !== S.live.map(c => c.id).join();
    S.live = cards;
    if (!entering) changed ? refresh() : draw();
  });
  entering = false;
  draw();
  const tick = setInterval(() => S.live.length && refresh(), 5000);
  const onVis = () => { if (!document.hidden) showLog(); };
  document.addEventListener('visibilitychange', onVis);
  return () => {
    root = null;
    optsSeq++;
    moreSeq++;
    asking = rerun = null;
    S.err = {};
    stopSync();
    stopLive();
    clearInterval(tick);
    document.removeEventListener('visibilitychange', onVis);
    closeLog();
    terminal?.dispose();
    terminal = null;
  };
}
