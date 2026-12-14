/* ---------- Brought-back screens in the prototype: routes and actions. Query flags: refuse=1 (the server refuses: 429 on a download,
   502 on maintenance and cache, CdmError on a device change), busy=1 (409 on a check, 502 on a restart while downloading),
   conflict=1 (409 on saving downstream.yaml), stale=1 (409 on a settings save; the audio question gone), gone=1 (a yaml version gone),
   local=1 (local Downloader). The password "wrong" is refused (403) wherever one is asked. ---------- */
const PS = { week: 0, days: '', sel: new Set(), q: {}, mode: SET.upgrade_mode, lib: null, refused: '', checkRefused: '', setRef: '', devRef: '',
  cdmSt: {}, cdmErr: {}, addErr: '', cache: {}, maint: {}, restarting: false, restartErr: '', bk: SET.backup_remote, bkAuto: false, bkOff: false, lad: null,
  yaml: { open: false, pwErr: '', text: null, state: '', msg: '', version: null, caret: [1, 1], restart: false }, afterClose: null, pwFor: null, browse: null };
if (Q.get('local') === '1') { DATA.downloaderFull.mode = 'local'; DATA.downloaderFull.address = ''; DATA.downloaderFull.since = '2026-12-05T01:12:00Z'; }
const nowIso = () => NOW;  // the mock's clock: 5 Dec 15:00 in Melbourne, as every other time on screen
const flag = k => Q.get(k) === '1';
const addDays = (k, n) => new Date(keyDate(k) + n * 864e5).toISOString().slice(0, 10);
const schedArgs = () => ({ list: PS.week === 0 ? DATA.calendar : PS.week === 1 ? DATA.calendarNext : [], start: addDays(dayKey(NOW), PS.week * 7), later: PS.week !== 0 });
const cuItems = () => PS.days ? DATA.missing.filter(m => Date.parse(m.aired) >= Date.parse(NOW) - PS.days * 864e5) : DATA.missing;
const busyOn = (b, t) => { b.disabled = true; b.innerHTML = busyIn(t); };
function ladderView(k) {
  const fresh = k === 'new', i = fresh ? 0 : +k;
  if (!PS.lad || PS.lad.k !== k) { const l = fresh ? null : C.quality_ladders[i];
    PS.lad = { k, name: l ? l.name : '', steps: structuredClone(l ? l.steps : [{ codec: '', range: '', min: 0, max: 0 }]), refused: '', dirty: false }; }
  const L = PS.lad;
  return ladderEdit(i, { fresh, name: L.name, steps: L.steps, refused: L.refused, dirty: L.dirty });
}
const yamlView = () => { const Y = PS.yaml; return Y.open ? yamlPage({ text: Y.text, state: Y.state, msg: Y.msg, version: Y.version, caret: Y.caret, restart: Y.restart }) : yamlLocked(Y.pwErr); };
const ADDED_ROUTES = [
  [/^#\/schedule$/, 0, () => [schedule(schedArgs()), 'Schedule']],
  [/^#\/downloads\/catchup$/, 1, () => [catchup({ items: cuItems(), days: PS.days, sel: [...PS.sel], refused: PS.refused }), 'Catch-Up']],
  [/^#\/downloads\/upgrades$/, 1, () => [upgrades({ sel: [...PS.sel], refused: PS.refused, checkRefused: PS.checkRefused }), 'Upgrades']],
  [/^#\/downloads\/languages$/, 1, () => [languages({ sel: [...PS.sel], q: PS.q, checkRefused: PS.checkRefused, refused: PS.refused }), 'Languages']],
  [/^#\/downloads\/stats$/, 1, () => [stats(), 'Stats']],
  [/^#\/settings\/quality$/, 1, () => [quality(), 'Quality']],
  [/^#\/settings\/quality\/(new|\d+)$/, 2, m => [ladderView(m[1]), m[1] === 'new' ? 'New Quality Priority' : C.quality_ladders[+m[1]]?.name || 'Quality Priority']],
  [/^#\/settings\/audio$/, 1, () => [audio({ mode: PS.mode, check: PS.lib, typed: PS.au || {}, dirty: !!PS.au }), 'Audio']],
  [/^#\/settings\/downloader$/, 1, () => [downloader({ cache: PS.cache, maint: PS.maint, restarting: PS.restarting, restartErr: PS.restartErr }), 'Downloader']],
  [/^#\/settings\/downloader\/yaml$/, 2, () => [yamlView(), 'downstream.yaml']],
  [/^#\/settings\/backups$/, 1, () => [backups({ kind: PS.bk, autoDirty: PS.bkAuto, offDirty: PS.bkOff || PS.bk !== SET.backup_remote }), 'Backups']],
  [/^#\/services\/devices$/, 1, () => [devices({ st: PS.cdmSt, errs: PS.cdmErr, addErr: PS.addErr, refused: PS.devRef, tab: PS.dvtab }), 'Devices']],
];
// Page state belongs to one page: arriving on another clears selections, refusals and unsaved choices
ROUTES.splice(ROUTES.length - 1, 0, ...ADDED_ROUTES.map(([re, d, view]) => [re, d, m => {
  if (PS.page !== m.input) { PS.sel.clear(); Object.assign(PS, { refused: '', checkRefused: '', devRef: '', restartErr: '', bk: SET.backup_remote, bkAuto: false, bkOff: false, au: null, mode: SET.upgrade_mode, dvtab: 'devices', page: m.input }); }
  return view(m); }]));
const goPage = h => go(h);
const refocus = sel => { const el = app.querySelector(sel); if (!el) return false; if (el.matches('h1, h2, section')) el.tabIndex = -1; el.focus({ preventScroll: !el.matches('.callout') }); return true; };
// Redraw and put focus back on the same control (found again by its data attributes or id)
function redraw() {
  const a = document.activeElement, key = a && a !== document.body && (a.id ? `#${a.id}` : [...a.attributes].filter(x => x.name.startsWith('data-') || x.name === 'aria-label')
    .map(x => `[${x.name}="${CSS.escape(x.value)}"]`).join(''));
  rerender(); if (key) refocus(key);
}
// A refused save: the server's sentence over the form, focus on it, and what was typed stays where it was
function refuseSave(anchor, msg) {
  app.querySelector('.callout[data-ref]')?.remove();
  anchor.insertAdjacentHTML('beforebegin', notSaved(msg).replace('class="group callout"', 'class="group callout" data-ref'));
  refocus('.callout[data-ref]'); say(`Not saved. ${msg}`);
}
// A field by its visible label, in a field cell or a number row
const fieldOf = (f, label) => [...f.querySelectorAll('label')].find(l => l.textContent === label)?.closest('.fcell, .cell')?.querySelector('input');
// What the Audio form holds now (fields the current mode doesn't show keep their earlier value)
const audioTyped = f => { const v = l => fieldOf(f, l)?.value, o = {
  accept: f.querySelector('[data-accept]').value, prefer: f.querySelector('[data-prefer]').value, days: v('Watch For It'),
  other: f.querySelector('input[name="other"]:checked')?.value, sonarr: v('As Sonarr Sees It'), local: v('As DownStream Sees It') };
  return Object.fromEntries(Object.entries(o).filter(([, x]) => x != null)); };

/* Checks that run on the server: Upgrades and Languages share the shape (scan.running, done, total, series) */
async function runCheck(D, names, foundMsg) {
  if (flag('busy')) { PS.checkRefused = D === DATA.languages ? SONARR_DOWN : 'A check of 4K is running: Severance. Try again once it ends.';
    rerender(); refocus('[data-upcheck2], [data-langcheck]'); return; }
  PS.checkRefused = '';
  Object.assign(D.scan, { running: true, stopping: false, done: 0, total: names.length, series: names[0] }); rerender(); refocus('[data-upstop2], [data-langstop]'); say('Checking');
  for (let i = 1; i <= names.length; i++) {
    await wait(700); if (!D.scan.running || D.scan.stopping) return;
    Object.assign(D.scan, { done: i, series: names[Math.min(i, names.length - 1)] }); redraw();
  }
  Object.assign(D.scan, { running: false }); D.checked = nowIso(); D.stopped = false; rerender(); refocus('[data-upcheck2], [data-langcheck]'); say(foundMsg());
}
async function stopCheck(D) { D.scan.stopping = true; rerender(); say('Stopping'); await wait(800);
  Object.assign(D.scan, { running: false, stopping: false }); D.stopped = true; D.checked = nowIso(); rerender(); refocus('[data-upcheck2], [data-langcheck]'); say('Check stopped'); }
const SERIES_NAMES = () => S.series.filter(managed).map(s => s.title);

/* Downloads chosen on a page: POST /api/download { episodeIds, replace } */
async function pickDownload(b) {
  const ids = [...PS.sel], n = ids.length; if (!n) return;
  busyOn(b, 'Queuing'); await wait(600);
  if (flag('refuse')) { PS.refused = R429; rerender(); refocus('.callout'); say(R429); return; }
  const page = current.hash;
  if (/catchup/.test(page)) DATA.missing = DATA.missing.filter(m => !PS.sel.has(m.episodeId));
  if (/upgrades/.test(page)) DATA.upgradesAll.items.forEach(i => { if (PS.sel.has(i.episodeId)) i.running = true; });
  PS.sel.clear(); PS.refused = ''; rerender(); refocus('#view-h'); say(`${plural(n, 'episode', 'episodes')} queued`);
}
async function loadDays() { PS.sel.clear(); uid = 0; app.innerHTML = catchup({ loading: true, days: PS.days }); settle(app); await wait(500);
  rerender(); refocus('select[data-days]'); say(plural(cuItems().length, 'missing episode', 'missing episodes')); }

/* The ladder editor reads its fields back before every change, so typing survives a move; keys it doesn't show stay on the step */
function readLadder() {
  const L = PS.lad, f = app.querySelector('form[data-ladder]'); if (!f) return;
  L.name = f.querySelector('[data-ladname]').value;
  f.querySelectorAll('.step').forEach((li, k) => { const sel = li.querySelectorAll('select'), nums = li.querySelectorAll('input[type="number"]');
    const st = { ...L.steps[k], codec: sel[0].value, range: sel[1].value, min: +nums[0].value || 0, max: +nums[1].value || 0 };
    if (+nums[2].value) st.max_kbps = +nums[2].value; else delete st.max_kbps;
    L.steps[k] = st; });
}
function saveLadder() {
  readLadder(); const L = PS.lad, name = L.name.trim(), i = L.k === 'new' ? -1 : +L.k;
  // stands in for check_ladders (web.py:1541, :1552): its sentences, over the form
  L.refused = flag('stale') ? STALE : C.quality_ladders.some((l, k) => k !== i && l.name === name) ? `Two quality ladders are named ${name}`
    : L.steps.some(st => st.max && st.min > st.max) ? `The quality ladder ${name}: a step's lowest height is above its highest` : '';
  if (L.refused) { L.dirty = true; rerender(); refocus('.callout'); say(`Not saved. ${L.refused}`); return; }
  const was = i < 0 ? null : C.quality_ladders[i], next = { ...(was || {}), name, steps: L.steps };  // audio, subtitles, blind kept (web.py:1558)
  if (i < 0) C.quality_ladders.push(next); else { C.quality_ladders[i] = next; if (was.name !== name) renameLadder(was.name, name); }
  PS.lad = null; goPage('#/settings/quality'); say(`${name} saved`);
}
function renameLadder(was, to) {
  if (SET.quality_ladder === was) SET.quality_ladder = to;
  Object.values(C.service_defaults).forEach(d => { if (d.ladder === was) d.ladder = to; });
  Object.values(S.config.series).forEach(u => { if (u.ladder === was) u.ladder = to; });
  SET.sonarrs.forEach(o => { if (o.quality_ladder === was) o.quality_ladder = to; });
}

/* downstream.yaml: the editor patches its own status line; open, a version and save each ask for the password */
const caretOf = ta => { const before = ta.value.slice(0, ta.selectionStart).split('\n'); return [before.length, before.at(-1).length + 1]; };
function syncEditor() {
  const ta = app.querySelector('#yaml-ed'); if (!ta) return;
  const Y = PS.yaml; Y.text = ta.value; Y.caret = caretOf(ta);
  const c = app.querySelector('[data-caret]'); if (c) c.textContent = `Line ${Y.caret[0]}, Column ${Y.caret[1]}`;
  const edited = Y.text !== DATA.yaml.text, save = app.querySelector('[data-ysave]'); if (save) save.disabled = !(edited || Y.version);  // an opened version saves as is
  const bar = app.querySelector('.edbar'), ed = bar?.querySelector('.edited');
  if (edited && !ed) bar.insertAdjacentHTML('beforeend', '<span class="edited">Edited</span>'); if (!edited && ed) ed.remove();
}
// Stands in for yaml_problem (web.py:3717) for one mistake, an unclosed quote: PyYAML scans to the end of the file and the
// message is its problem at the end's mark (checked against PyYAML). shortcut: only that mistake; the real check is the server's.
function yamlProblem(text) {
  const lines = text.split('\n');
  if (!lines.some(l => (l.replace(/#.*$/, '').match(/"/g) || []).length % 2)) return '';
  return `Not valid YAML, line ${lines.length}, column ${lines.at(-1).length + 1}: found unexpected end of stream`;
}
const serveOf = t => (t.match(/^serve:[\s\S]*?(?=^\S|$(?![\s\S]))/m) || [''])[0];
async function saveYaml() {
  const Y = PS.yaml; Y.state = 'saving'; rerender(); await wait(800);
  const bad = yamlProblem(Y.text);
  if (bad) { Object.assign(Y, { state: 'invalid', msg: bad }); rerender(); refocus('[data-goline]'); say('Not saved'); return; }
  if (flag('conflict')) { Object.assign(Y, { state: 'conflict', msg: YAML_CHANGED }); rerender(); refocus('[data-reopen]'); say('Not saved: changed since you opened it'); return; }
  const restart = serveOf(Y.text) !== serveOf(DATA.yaml.text);  // the save's restart flag: serve: changed
  DATA.yaml.versions.unshift({ id: `v${Date.now()}`, at: nowIso(), size: DATA.yaml.text.length }); DATA.yaml.text = Y.text;
  Object.assign(Y, { state: 'saved', msg: '', version: null, text: null, restart }); rerender(); refocus('#yaml-ed'); say('downstream.yaml saved');
}
function goLine(n) { const ta = app.querySelector('#yaml-ed'), lines = ta.value.split('\n'); const at = lines.slice(0, n - 1).join('\n').length + (n > 1 ? 1 : 0);
  ta.focus(); ta.setSelectionRange(at, at + lines[n - 1].length); const lh = parseFloat(getComputedStyle(ta).lineHeight); ta.scrollTop = Math.max(0, (n - 4) * lh); syncEditor(); }

/* Sheets that change the page under them: the page redraws once the sheet has gone */
async function closeThen(f) { await closeSheet(); f(); }
function sheetPassword(title, action, onOk, busy = 'Sending', changes = '') {
  PS.pwFor = { title, action, onOk, busy, changes }; openSheet(pwSheet2(title, action, { changes }), document.activeElement); refocus('.sheet input[type="password"]');
}
// Reprovision keeps a copy of the file: its confirm is not a red one (confirmBox draws every confirm as destructive)
const confirmSafe = (...a) => { confirmBox(...a); app.querySelector('#confirm .btn.danger')?.classList.replace('danger', 'primary'); };
const sendOffsite = () => { DATA.backupsInfo.offsite = { ok: true, name: 'downstream-2026-12-05-1500.yaml', at: nowIso() }; };

const ADDED_ACTIONS = {
  async week(b) { const w = +b.dataset.week; PS.week = w === 0 ? 0 : PS.week + w;
    uid = 0; app.innerHTML = scheduleLoading(); settle(app); await wait(450); rerender();
    refocus(w === 0 ? '[data-week="1"]' : `[data-week="${w}"]:not(:disabled)`); say(`Schedule for ${weekSpan(schedArgs().start)}`); },
  sheet2(b) { const k = b.dataset.sheet2;
    if (k === 'hidden') { PS.afterClose = 'redraw'; openSheet(hiddenSheet(), b); }
    if (k === 'region') { PS.afterClose = 'region'; openSheet(regionSheet(), b); }
    if (k === 'versions') openSheet(sheet('Versions', `<div class="group">${DATA.yaml.versions.map(v => `<button type="button" class="cell lead vrow" data-yver="${v.id}">${ic('clock', 'fold')}
      <div><div class="t num">${when(v.at)}</div><div class="s">${kb(v.size)}</div></div></button>`).join('')}</div>`, { left: 'Cancel' }), b); },
  cardall(b) { const on = b.dataset.cardall === 'on', tv = b.dataset.tv;
    b.closest('.scard').querySelectorAll('.tick[data-pk]').forEach(t => on ? PS.sel.add(+t.dataset.pk) : PS.sel.delete(+t.dataset.pk)); rerender();
    refocus(`[data-cardall][data-tv="${tv}"]`); say(`${PS.sel.size} selected`); },
  alltime() { PS.days = ''; loadDays(); },
  pickdl: pickDownload,
  upcheck2() { runCheck(DATA.upgradesAll, SERIES_NAMES(), () => { const n = DATA.upgradesAll.items.filter(i => !i.running).length; return n ? `${plural(n, 'upgrade', 'upgrades')} found` : 'No upgrades found'; }); },
  upstop2() { stopCheck(DATA.upgradesAll); },
  langcheck() { runCheck(DATA.languages, SERIES_NAMES(), () => `${plural(DATA.languages.items.length, 'episode', 'episodes')} without their audio`); },
  langstop() { stopCheck(DATA.languages); },
  async langgo(b) { const kind = b.dataset.langgo, picked = DATA.languages.items.filter(i => i.lacks === kind && PS.sel.has(i.episodeId));
    busyOn(b, kind === 'preferred' ? 'Watching' : 'Queuing'); await wait(600);
    if (kind === 'accepted' && flag('refuse')) { PS.refused = R429; rerender(); refocus('.callout'); say(R429); return; }
    if (kind === 'preferred') picked.forEach(i => { i.waiting = true; }); else DATA.languages.items = DATA.languages.items.filter(i => !picked.includes(i));
    picked.forEach(i => PS.sel.delete(i.episodeId)); PS.refused = ''; rerender(); refocus('#view-h');
    say(kind === 'preferred' ? `Watching ${plural(picked.length, 'episode', 'episodes')} for ${lang(SET.audio_prefer)}` : `${plural(picked.length, 'episode', 'episodes')} queued`); },
  async aq(b) { const ep = +b.dataset.ep, choice = b.dataset.aq; if (b.getAttribute('aria-disabled') === 'true') return;
    PS.q[ep] = { state: choice }; rerender(); refocus(`[data-aq="${choice}"][data-ep="${ep}"]`); say(choice === 'add' ? 'Adding the audio' : 'Queuing');
    await wait(900);
    const leave = async () => { app.querySelector(`[data-audio="${ep}"]`)?.classList.add('leaving'); await wait(RM() ? 120 : 200);
      DATA.inbox.items.find(i => i.action.episode === ep).action.done = true; DATA.busy.audio_questions = Math.max(0, DATA.busy.audio_questions - 1);
      delete PS.q[ep]; rerender(); refocus('#view-h'); };
    // as v6's ask card: no longer wanted says so where the buttons were, then the card goes
    if (flag('stale')) { PS.q[ep] = { gone: true }; rerender(); refocus(`#aq-${ep}`); say('That episode no longer waits for an answer'); await wait(1800); return leave(); }
    await leave(); say(choice === 'add' ? 'Adding the audio to Blue Lights S04E02' : 'Blue Lights S04E02 queued to download again'); },
  // Quality
  mv(b) { readLadder(); const L = PS.lad, i = +b.dataset.i, d = +b.dataset.mv, j = i + d; [L.steps[i], L.steps[j]] = [L.steps[j], L.steps[i]]; L.dirty = true; rerender();
    refocus(`[data-mv="${d}"][data-i="${j}"]:not(:disabled)`) || refocus(`[data-mv="${-d}"][data-i="${j}"]`); say(`Step ${i + 1} is now step ${j + 1}`); },
  rmstep(b) { readLadder(); const L = PS.lad, i = +b.dataset.rmstep; L.steps.splice(i, 1); L.dirty = true; rerender(); refocus(`[data-rmstep="${Math.min(i, L.steps.length - 1)}"]`);
    say(`Step ${i + 1} removed`); },
  addstep() { readLadder(); const L = PS.lad; L.steps.push({ codec: '', range: '', min: 0, max: 0 }); L.dirty = true; rerender();
    refocus('.step:last-child select'); say(`Step ${L.steps.length} added`); },
  delladder(b) { const l = C.quality_ladders[+b.dataset.delladder];
    confirmBox(`Delete ${esc(l.name)}?`, esc(ladderDeleteText(l.name)), 'Delete', () => {
      C.quality_ladders.splice(+b.dataset.delladder, 1); renameLadder(l.name, ''); PS.lad = null; goPage('#/settings/quality'); say(`${l.name} deleted`); }, b); },
  reload() { app.querySelector('.callout[data-ref]')?.remove(); if (PS.lad) PS.lad.refused = ''; PS.lad = null; rerender(); refocus('#view-h'); say('Reloaded'); },
  // Audio
  async libcheck() { PS.lib = 'busy'; rerender(); say('Checking the library folders'); await wait(900);
    PS.lib = SET.library_local_root === DATA.libraryBad.guess.local_root ? DATA.libraryOk : DATA.libraryBad; rerender(); refocus('[data-libuse], [data-libcheck]');
    say(PS.lib.ok ? 'Found an episode file' : 'No file there'); },
  libuse() { const g = DATA.libraryBad.guess; SET.library_sonarr_root = g.sonarr_root; SET.library_local_root = g.local_root; PS.lib = DATA.libraryOk;
    if (PS.au) Object.assign(PS.au, { sonarr: g.sonarr_root, local: g.local_root }); rerender();
    refocus('[data-libcheck]'); say('Library folders set'); },
  browse(b) { PS.browse = { side: b.dataset.browse, from: b }; PS.afterClose = 'browse';
    const err = b.dataset.browse === 'sonarr' && flag('sonarrdown') ? LIB_FAIL : '';
    openSheet(folderSheet(b.dataset.browse, { B: err ? { path: '/tv', parent: '/', dirs: [] } : DATA.browse, err }), b); },
  async browseto(b) { const p = b.dataset.browseto, side = PS.browse.side;
    const B = { path: p, parent: p === '/' ? '' : p.replace(/\/[^/]+$/, '') || '/', dirs: p === '/' ? ['/library', '/tv', '/downloads'] : p === '/library' ? DATA.browse.dirs
      : p === '/library/TV' ? ['/library/TV/Andor', '/library/TV/Blue Lights', '/library/TV/Slow Horses'] : [] };
    const keep = PS.browse.from; openSheet(folderSheet(side, { B }), keep); PS.browse.path = p; refocus('.sheet .cell.go, .sheet .icon-btn'); say(p); },
  // Devices
  async cdmtest(b) { const n = b.dataset.cdmtest; PS.cdmSt[n] = 'testing'; rerender(); say(`Testing ${n}`); await wait(1200);
    const d = DATA.cdm.devices.find(x => x.name === n); d.test = n === 'chromecast_l3' ? { ok: false, revoked: true, error: 'The device is revoked: the licence server refused it', keys: 0, at: nowIso() }
      : { ok: true, revoked: false, error: '', keys: 4, at: nowIso() };
    delete PS.cdmSt[n]; rerender(); refocus(`[data-cdmtest="${n}"]`); say(d.test.ok ? `${n} passed` : `${n} is revoked`); },
  reprov(b) { const n = b.dataset.reprov; confirmSafe(`Reprovision ${esc(n)}?`, 'DownStream keeps a copy of the current file first.', 'Reprovision', async () => {
    PS.cdmSt[n] = 'testing'; rerender(); await wait(1400); delete PS.cdmSt[n]; rerender(); refocus(`[data-reprov="${n}"]`); say(`${n} reprovisioned; the old file is kept`); }, b); },
  // the server names the services by their keys (cdm.py:1204)
  cdmdel(b) { const n = b.dataset.cdmdel, d = DATA.cdm.devices.find(x => x.name === n);
    if (d.used_by.length) { PS.cdmErr[n] = `${n} is used by ${[...d.used_by].sort().join(', ')}: pick another device for them first`; rerender(); refocus(`[data-cdmdel="${n}"]`); say(PS.cdmErr[n]); return; }
    confirmBox(`Delete ${esc(n)}?`, '', 'Delete', () => { DATA.cdm.devices = DATA.cdm.devices.filter(x => x !== d); rerender(); refocus('#view-h'); say(`${n} deleted`); }, b); },
  remote(b) { const r = DATA.cdm.remote.find(x => x.name === b.dataset.remote) || null; PS.afterClose = 'remote'; openSheet(remoteSheet(r), b); },
  remdel(b) { const n = b.dataset.remdel; confirmBox(`Delete ${esc(n)}?`, '', 'Delete', () => { DATA.cdm.remote = DATA.cdm.remote.filter(x => x.name !== n); rerender(); refocus('#view-h'); say(`${n} deleted`); }, b); },
  // Downloader: serve's answer, or its 502
  async maint(b) { const k = b.dataset.maint, l = MAINT.find(m => m[0] === k);
    const run = async () => { PS.maint[k] = 'busy'; rerender(); refocus(`[data-maint="${k}"]`); say('Working'); await wait(900);
      PS.maint[k] = flag('refuse') ? { err: UNREACHABLE } : k === 'clear-temp' ? { freed: 340e6 } : { ok: true }; rerender(); refocus(`[data-maint="${k}"]`);
      say(PS.maint[k].err || `${l[1]}: ${k === 'refresh-services' ? 'reloaded' : 'cleared'}`); };
    if (k === 'clear-cache') confirmBox('Clear Downloader’s Cache?', 'Services sign in and fetch their keys again on the next download.', 'Clear Cache', run, b); else run(); },
  async cache(b) { const t = b.dataset.cache; PS.cache[t] = { busy: true }; rerender(); refocus(`[data-cache="${t}"]`); await wait(800);
    PS.cache[t] = flag('refuse') ? { err: CACHE_UNMOUNTED } : t === 'ATVP' ? { err: CACHE_RUNNING() } : { freed: 12.4e6 }; rerender(); refocus(`[data-cache="${t}"]`);
    say(PS.cache[t].err || `Freed ${kb(12.4e6)}`); },
  async canceljob(b) { const id = b.dataset.canceljob, j = DATA.downloaderFull.jobs.find(x => x.id === id); busyOn(b, ''); b.setAttribute('aria-label', 'Cancelling'); await wait(600);
    DATA.downloaderFull.jobs = DATA.downloaderFull.jobs.filter(x => x !== j); rerender(); refocus('#un-j'); say(`${j.title} cancelled`); },
  async reloadlog(b) { busyOn(b, 'Reloading'); await wait(600); rerender(); refocus('[data-reloadlog]'); say('Log reloaded'); },
  restart(b) { confirmBox('Restart Downloader?', 'Downloads running in Downloader stop.', 'Restart', async () => {
    if (/yaml/.test(current.hash)) goPage('#/settings/downloader');
    PS.restartErr = ''; PS.restarting = true; rerender(); say('Restarting Downloader'); await wait(flag('busy') ? 900 : 2400); PS.restarting = false;
    if (flag('busy')) { PS.restartErr = 'Downloader is still downloading: restart it once it is done'; rerender(); refocus('.callout'); say(PS.restartErr); return; }
    DATA.downloaderFull.since = nowIso(); rerender(); refocus('[data-restart]'); say('Downloader restarted'); }, b); },
  // downstream.yaml
  ysave() { syncEditor(); sheetPassword('Save downstream.yaml', 'Save', saveYaml, 'Saving', yamlChanges(DATA.yaml.text, PS.yaml.text ?? DATA.yaml.text)); },
  goline(b) { goLine(+b.dataset.goline); },
  reopen() { sheetPassword('Open downstream.yaml', 'Open', () => { Object.assign(PS.yaml, { text: null, state: '', msg: '', version: null, caret: [1, 1] });
    rerender(); refocus('#yaml-ed'); say('downstream.yaml reopened'); }, 'Opening'); },
  async yver(b) { const v = DATA.yaml.versions.find(x => x.id === b.dataset.yver), i = DATA.yaml.versions.indexOf(v);
    if (app.querySelector('.sheet')) await closeSheet(true);
    sheetPassword('Open This Version', 'Open', () => {
      if (flag('gone')) { Object.assign(PS.yaml, { state: 'gone', msg: 'That saved version is no longer available. Reopen downstream.yaml to refresh the list.' });
        rerender(); refocus('[data-reopen]'); say(PS.yaml.msg); return; }
      const text = DATA.yaml.text.replace('workers: 4', `workers: ${Math.max(1, 3 - i)}`);
      Object.assign(PS.yaml, { version: { ...v, text }, text, state: '' }); rerender(); refocus(`[data-yver="${v.id}"]`) || refocus('#yaml-ed'); say(`Version of ${when(v.at)}`); }, 'Opening'); },
  // Backups, settings, set up
  bkdl(b) { const name = b.dataset.bkdl; sheetPassword('Download Backup', 'Download', () => say(`${name} downloaded`), 'Downloading'); },
  bksend() { sheetPassword('Send a Backup', 'Send', () => { sendOffsite(); rerender(); refocus('#bk-o'); say(`A backup reached ${SET.backup_remote === 's3' ? 'S3' : 'WebDAV'}`); }); },
  others(b) { confirmBox('Sign Out Other Devices?', 'Every other browser signed in to DownStream has to sign in again.', 'Sign Out', () => say('Other devices signed out'), b); },
  usewatch(b) { const f = [...app.querySelectorAll('.fcell')].find(c => c.querySelector('label')?.textContent === 'Series')?.querySelector('input');
    if (f) f.value = b.dataset.usewatch.replace('https://', '');
    const trail = app.querySelector('[data-pick] .trail'); if (trail) trail.firstChild.replaceWith(svcName(b.dataset.svc));
    f?.focus(); say(b.dataset.usewatch ? `Series URL from ${svcName(b.dataset.svc)}` : `${svcName(b.dataset.svc)}: paste the series’ address from it`); },
};

/* Listeners: capture on the app, so these run before the base prototype's and stop it where they handle the event */
app.addEventListener('click', e => {
  const t = e.target.closest('button, [data-close]'); if (!t || t.disabled) return;
  const ds = t.dataset, title = app.querySelector('#sheet-t')?.textContent;
  if (t.closest('form[data-pwform], form[data-yopen]') && t.type === 'submit') { e.stopPropagation(); return; }  // the submit handler takes it
  if ('close' in ds && PS.afterClose) {
    e.stopPropagation(); const k = PS.afterClose; PS.afterClose = null;
    if (k === 'region' && t.matches('.bar-h .r .btn')) { C.tmdb_countries = [...app.querySelectorAll('.sheet .tick:checked')].map(x => x.value);
      return closeThen(() => { rerender(); refocus('[data-sheet2="region"]'); say(`Region: ${C.tmdb_countries.map(c => regionNames.of(c)).join(', ')}`); }); }
    if (k === 'browse' && t.matches('.bar-h .r .btn') && PS.browse.path) { const side = PS.browse.side, p = PS.browse.path;
      return closeThen(() => { const i = side === 'sonarr' ? 0 : 1, f = app.querySelectorAll('section[aria-labelledby="au-lib"] input.field')[i];
        f.value = p; f.dispatchEvent(new Event('input', { bubbles: true })); PS.browse.from.focus(); say(`${title}: ${p}`); }); }
    if (k === 'remote' && t.matches('.bar-h .r .btn')) return closeThen(() => say('Remote device saved'));
    if (k === 'redraw') return closeThen(() => { const keep = scroller()?.scrollTop || 0; rerender(); scroller().scrollTop = keep; refocus('[data-sheet2="hidden"]'); });
    return void closeSheet();
  }
  if (PS.yaml && /yaml$/.test(current?.hash || '') && !PS.yaml.open && 'close' in ds) { e.stopPropagation(); goPage('#/settings/downloader'); return; }
  for (const k of Object.keys(ADDED_ACTIONS)) if (k in ds) { e.stopPropagation(); ADDED_ACTIONS[k](t); return; }
}, true);
app.addEventListener('change', e => {
  const t = e.target, ds = t.dataset;
  if ('pk' in ds) { const id = +ds.pk; t.checked ? PS.sel.add(id) : PS.sel.delete(id); rerender(); refocus(`[data-pk="${id}"]`); return; }
  if ('hide' in ds) { const id = +ds.hide; C.hidden_series = t.checked ? C.hidden_series.filter(x => x !== id) : [...C.hidden_series, id];
    say(`${byTvdb(id).title} ${t.checked ? 'shown' : 'hidden'}`); return; }  // POST /api/hidden saves at once
  if ('days' in ds) { PS.days = t.value; loadDays(); return; }
  if (t.name === 'mode' && t.closest('[data-audioform]')) { PS.au = { ...(PS.au || {}), ...audioTyped(t.form) }; PS.mode = t.value; PS.lib = null; rerender();
    refocus(`input[name="mode"][value="${t.value}"]`); return; }
  if ('dvtab' in ds) { PS.dvtab = t.value; return; }  // the switch itself shows the other list (CSS); kept for redraws
  if (t.name === 'remote' && t.closest('[data-bkoff]')) { PS.bk = t.value; rerender(); refocus(`input[name="remote"][value="${t.value}"]`); return; }
  if ('cdmadd' in ds && t.files[0]) { const f = t.files[0], m = f.name.match(/^(.+)\.(wvd|prd)$/i);
    if (!m) { PS.addErr = 'Choose a .wvd or .prd file'; rerender(); return; }
    PS.addErr = ''; DATA.cdm.devices.push({ name: m[1], kind: /prd/i.test(m[2]) ? 'PlayReady' : 'Widevine', level: '', type: '', folder: '', size: f.size, routable: true, used_by: [], info: null, test: null });
    rerender(); say(`${m[1]} added`); return; }
  if (t.matches('select.inline') && /devices/.test(current.hash)) {
    if (flag('refuse')) { PS.devRef = 'Could not change downstream.yaml safely: change it by hand'; rerender(); refocus('.callout'); say(`Not saved. ${PS.devRef}`); return; }
    say(`${t.getAttribute('aria-label').replace('Device for ', '')}: ${t.selectedOptions[0].text}`); }
}, true);
// Typing in these forms turns their own Save on (in the title bar or under the group); the base prototype's floating Save isn't on these pages
app.addEventListener('input', e => {
  const t = e.target;
  if (t.id === 'yaml-ed') { syncEditor(); return; }
  if (t.matches('[data-regionfind]')) { e.stopPropagation(); const q = t.value.trim().toLowerCase();
    app.querySelectorAll('.sheet [data-regions] label').forEach(l => { l.hidden = !!q && !l.textContent.toLowerCase().includes(q); }); return; }
  if (t.matches('.sheet .tick') && app.querySelector('.sheet [data-regions]')) { e.stopPropagation();
    app.querySelector('.sheet .bar-h .r .btn').disabled = !app.querySelectorAll('.sheet .tick:checked').length; return; }
  if (t.matches('[data-host]')) { e.stopPropagation(); app.querySelector('.sheet .bar-h .r .btn').disabled = !t.value.trim(); return; }
  const f = t.closest('form[data-settings], form[data-bkoff]'); if (!f || t.closest('.sheet')) return;
  e.stopPropagation();
  const btn = f.id ? app.querySelector(`[form="${f.id}"]`) : f.querySelector('.formfoot .btn');
  if (btn) btn.disabled = f.matches('[data-ladder]') && !f.querySelector('[data-ladname]').value.trim();
  if (f.matches('[data-bkauto]')) PS.bkAuto = true; if (f.matches('[data-bkoff]')) PS.bkOff = true;
  if (f.matches('[data-audioform]')) { PS.au = { ...(PS.au || {}), ...audioTyped(f) };  // every redraw of Audio draws what was typed
    if (t.matches('[data-accept], [data-prefer]')) { const n = t.closest('.fcell').querySelector('.fnote'); if (n) n.textContent = langNote(t.value, t.matches('[data-prefer]')); } }
}, true);
app.addEventListener('submit', async e => {
  const f = e.target, stop = () => { e.preventDefault(); e.stopPropagation(); };
  if (f.matches('[data-ladder]')) { stop(); saveLadder(); return; }
  if (f.matches('[data-quality]')) { stop();
    const every = +fieldOf(f, 'Check Every')?.value || 0, keep = +fieldOf(f, 'Ask Again After')?.value || 0, spread = +fieldOf(f, 'Spread Rechecks')?.value || 0;
    const msg = flag('stale') ? STALE : spread > 90 ? SPREAD_RANGE : every && keep && every >= keep
      ? `Check automatically every ${every} days is not shorter than Ask again after (${keep} days): each check would ask the service about every episode again. Use fewer days.` : '';
    if (msg) return refuseSave(f, msg);
    SET.upgrade_check_days = every; SET.upgrade_recheck_days = keep; SET.upgrade_recheck_spread = spread;
    app.querySelector('.callout[data-ref]')?.remove(); app.querySelector('[form="f-quality"]').disabled = true; say('Settings saved'); return; }
  if (f.matches('[data-audioform]')) { stop();
    const acc = f.querySelector('[data-accept]').value, pref = f.querySelector('[data-prefer]').value;
    const bad = acc.split(/[,\s]+/).filter(Boolean).find(c => !/^(orig|[a-z]{2,3}(-[A-Z]{2})?)$/.test(c));
    const msg = flag('stale') ? STALE : bad ? `Accepted audio languages of the settings: '${bad}' is not a language code like fr or en-US`
      : pref.split(/[,\s]+/).filter(Boolean).length > 1 ? 'The audio upgrade language of the settings must be one language, like fr' : '';
    if (msg) return refuseSave(f, msg);
    const T = { ...(PS.au || {}), ...audioTyped(f) };
    Object.assign(SET, { audio_accept: acc, audio_prefer: pref, upgrade_mode: PS.mode, upgrade_days: +T.days || SET.upgrade_days, add_track_other_source: T.other || SET.add_track_other_source,
      library_sonarr_root: T.sonarr ?? SET.library_sonarr_root, library_local_root: T.local ?? SET.library_local_root });
    PS.au = null; rerender(); say('Settings saved'); return; }
  if (f.matches('[data-bkauto]')) { stop();
    if (flag('stale')) return refuseSave(f.closest('.two'), STALE);
    SET.backup_every_days = +fieldOf(f, 'Every').value || 0; SET.backup_keep = +fieldOf(f, 'Keep').value || 1; PS.bkAuto = false;
    app.querySelector('.callout[data-ref]')?.remove(); f.querySelector('.formfoot .btn').disabled = true; say('Saved'); return; }
  if (f.matches('[data-bkoff]')) { stop();
    const pass = fieldOf(f, 'Passphrase')?.value || '', kind = PS.bk, two = f.closest('.two');
    sheetPassword(kind ? 'Save and Send a Backup' : 'Save Offsite', kind ? 'Save and Send' : 'Save', () => {
      // check_offsite's refusals arrive after the password (web.py:1864-1866)
      if (kind && !/^https?:\/\/\S+$/.test((fieldOf(f, kind === 's3' ? 'Endpoint' : 'Folder URL')?.value || '').trim())) return refuseSave(two, `The ${kind === 's3' ? 'S3 endpoint' : 'WebDAV folder'} URL must start with http:// or https://`);
      if (kind && !pass && !SET.backup_passphrase_set) return refuseSave(two, 'Set a passphrase: a backup never leaves the server unencrypted');
      if (kind && pass && pass.length < 12) return refuseSave(two, 'The passphrase must be at least 12 characters: a few words are easy to remember');
      if (!kind) Object.assign(SET, { backup_passphrase_set: false, backup_remote_secret_set: false });  // off: nothing kept (web.py:1869)
      if (kind && pass) SET.backup_passphrase_set = true;
      SET.backup_remote = kind; PS.bkOff = false; if (kind) sendOffsite(); rerender(); refocus('#bk-o');
      say(kind ? `Saved. A backup reached ${kind === 's3' ? 'S3' : 'WebDAV'}` : 'Offsite backups off'); }, kind ? 'Sending' : 'Saving'); return; }
  if (f.matches('[data-pwform]')) { stop();
    const input = f.querySelector('input'), btn = f.querySelector('.stack .btn');
    if (!input.value) { input.setAttribute('aria-invalid', 'true'); input.focus(); return; }
    btn.setAttribute('aria-disabled', 'true'); btn.innerHTML = busyIn(PS.pwFor.busy); await wait(1000);
    if (input.value === 'wrong') { const P = PS.pwFor; closeSheet(true); openSheet(pwSheet2(P.title, P.action, { err: 'Wrong password', changes: P.changes }), null); refocus('.sheet input'); say('Wrong password'); return; }
    const ok = PS.pwFor.onOk; PS.pwFor = null; await closeSheet(); ok(); return; }
  if (f.matches('[data-yopen]')) { stop();
    const input = f.querySelector('input'); if (!input.value) { input.setAttribute('aria-invalid', 'true'); input.focus(); return; }
    if (input.value === 'wrong') { PS.yaml.pwErr = 'Wrong password'; rerender(); refocus('.sheet input'); say('Wrong password'); return; }
    Object.assign(PS.yaml, { open: true, pwErr: '' }); rerender(); refocus('#yaml-ed'); say('downstream.yaml open'); return; }
  if (f.matches('[data-remoteform]')) { stop(); PS.afterClose = null; await closeSheet(); say('Remote device saved'); }
}, true);
['keyup', 'click', 'select'].forEach(ev => app.addEventListener(ev, e => { if (e.target.id === 'yaml-ed') syncEditor(); }));
document.addEventListener('keydown', e => { if (e.key === 'Escape' && PS.afterClose && app.querySelector('.sheet')) { const k = PS.afterClose; PS.afterClose = null;
  if (k === 'redraw') setTimeout(() => rerender(), 200); } });
// A locked downstream.yaml asks for the password as it opens
new MutationObserver(() => { const pw = app.querySelector('form[data-yopen] input'); if (pw && !pw.dataset.f) { pw.dataset.f = 1; pw.focus(); } }).observe(app, { childList: true });
