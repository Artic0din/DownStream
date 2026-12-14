/* ===== Brought-back screens, in the Shelf language: Schedule, Catch-Up, Upgrades, Languages, Stats, Quality, Audio,
   Devices, Downloader, downstream.yaml, Backups, Where to Watch. Renderers only; app.js supplies the shell and parts. ===== */
const ADDED_SPRITE = `<svg width="0" height="0" style="position:absolute" aria-hidden="true">
<symbol id="i-cal" viewBox="0 0 24 24"><rect x="4" y="5.5" width="16" height="14.5" rx="2.5"/><path d="M4 10h16M8.5 3.5v4M15.5 3.5v4"/></symbol>
<symbol id="i-plus" viewBox="0 0 24 24"><path d="M12 5.5v13M5.5 12h13"/></symbol>
<symbol id="i-arrdown" viewBox="0 0 24 24"><path d="M12 5v13M6.5 12.5 12 18l5.5-5.5"/></symbol>
<symbol id="i-fwd" viewBox="0 0 24 24"><path d="M9 5l7 7-7 7"/></symbol>
<symbol id="i-folder" viewBox="0 0 24 24"><path d="M3.5 7.5a2 2 0 0 1 2-2h4l2 2.5h7a2 2 0 0 1 2 2v7.5a2 2 0 0 1-2 2h-13a2 2 0 0 1-2-2z"/></symbol>
<symbol id="i-file" viewBox="0 0 24 24"><path d="M6.5 3.5h7l4 4v13h-11z"/><path d="M13.5 3.5v4h4"/></symbol>
<symbol id="i-chip" viewBox="0 0 24 24"><rect x="6.5" y="6.5" width="11" height="11" rx="2"/><path d="M10 3.5v3M14 3.5v3M10 17.5v3M14 17.5v3M3.5 10h3M3.5 14h3M17.5 10h3M17.5 14h3"/></symbol>
<symbol id="i-cloud" viewBox="0 0 24 24"><path d="M7 18.5h10.5a4 4 0 0 0 .6-7.95A6 6 0 0 0 6.6 9.1 4.75 4.75 0 0 0 7 18.5z"/></symbol>
<symbol id="i-sliders" viewBox="0 0 24 24"><path d="M4 7h9M17 7h3M4 17h3M11 17h9"/><circle cx="15" cy="7" r="2"/><circle cx="9" cy="17" r="2"/></symbol>
<symbol id="i-catchup" viewBox="0 0 24 24"><path d="M4.5 12a7.5 7.5 0 1 0 2.2-5.3"/><path d="M4.5 4.5v3.5H8"/><path d="M12 8v4.25l2.75 1.75"/></symbol>
<symbol id="i-lang" viewBox="0 0 24 24"><path d="M5 5.5h9.5a1.5 1.5 0 0 1 1.5 1.5v5.5a1.5 1.5 0 0 1-1.5 1.5H10l-3.5 3v-3H5a1.5 1.5 0 0 1-1.5-1.5V7A1.5 1.5 0 0 1 5 5.5z"/><path d="M16 9.5h3a1.5 1.5 0 0 1 1.5 1.5v5a1.5 1.5 0 0 1-1.5 1.5h-1v2.5l-3-2.5h-2.5"/></symbol>
<symbol id="i-stats" viewBox="0 0 24 24"><path d="M5 19.5V13M10 19.5V6M15 19.5v-9M20 19.5V9.5"/></symbol>
</svg>`;
document.body.insertAdjacentHTML('afterbegin', ADDED_SPRITE);

/* ---------- Parts ---------- */
const C = DATA.config, SET = C.settings;
const page = (at, body, o = {}) => shell(at.split('/')[0], body, { ...o, at });
// On a phone these pages are pushed from their tab; wide, the sidebar is their home and has no back (narrow = true)
const backTo = (href, label, narrow = false) => `<div class="navrow ${narrow ? 'narrow-only' : ''}"><a class="back" href="${href}">${ic('back')}${label}</a></div>`;
const pageHead = (title, acts = '', top = false) => `<div class="titlebar pg ${top ? '' : 'sub'}"><h1 class="large" id="view-h">${title}</h1>${acts ? `<div class="tb-acts">${acts}</div>` : ''}</div>`;
const secH = (id, h, n = null, acts = '') => `<div class="sec"><h2 id="${id}">${h}${n != null ? ` <span class="n num">${n}</span>` : ''}</h2>${acts}</div>`;
const unit = u => `<span class="unit">${u}</span>`;
// A number as the ladder editor draws it: label leading, field and unit on the trailing edge. min and max are the server's
// (NUMBER_SETTINGS, web.py:1673; ladder steps, check_ladders web.py:1565); zero: what an empty field means
const num = (label, v, u, { min = 0, max, zero = '' } = {}) => { const id = `f${++uid}`;
  return `<div class="cell"><label for="${id}">${label}</label><span class="numin"><input class="field" id="${id}" type="number" inputmode="numeric" min="${min}"
    ${max != null ? `max="${max}"` : ''} value="${v || v === 0 && !zero ? v : ''}" ${zero ? `placeholder="${zero}"` : ''}>${unit(u)}</span></div>`; };
// A real select with a visible label; opts are [value, label]
function choose(label, opts, value, { attrs = '', err = '' } = {}) {
  const id = `f${++uid}`;
  return `<div class="fcell"><label for="${id}">${label}</label><select class="field" id="${id}" ${err ? `aria-invalid="true" aria-describedby="${id}n"` : ''} ${attrs}>${opts.map(([v, l]) =>
    `<option value="${esc(v)}" ${v === value ? 'selected' : ''}>${esc(l)}</option>`).join('')}</select>${err ? `<p class="fnote bad" id="${id}n">${ic('alert')}${err}</p>` : ''}</div>`;
}
const inlineSel = (aria, opts, value, attrs = '') => `<select class="field inline" aria-label="${esc(aria)}" ${attrs}>${opts.map(([v, l]) =>
  `<option value="${esc(v)}" ${v === value ? 'selected' : ''}>${esc(l)}</option>`).join('')}</select>`;
const toggle = (label, on, attrs = '') => `<label class="cell tog"><span>${label}</span><input class="switch" type="checkbox" role="switch" ${on ? 'checked' : ''} ${attrs}></label>`;
const segField = (legend, name, opts, value) => `<fieldset class="fcell"><legend>${legend}</legend><div class="seg ${opts.length === 3 ? 'three' : ''}">${opts.map(([v, l]) =>
  `<label><input type="radio" name="${name}" value="${v}" ${v === value ? 'checked' : ''}>${l}</label>`).join('')}</div></fieldset>`;
// A stored secret: an empty field that says one is saved; typing replaces it (never the secret, never literal bullets)
const stored = (label, set, o = {}) => field(label, '', { type: 'password', attrs: `autocomplete="off" ${set ? 'placeholder="••••••••••"' : ''}`, ...o });
const pwOne = (o = {}) => field('Password', o.value || '', { type: 'password', attrs: 'autocomplete="current-password"', err: o.err || '' });
// Save sits in the title bar, tied to its form by id: a floating pill covered the controls under it on wide pages
const saveBtn = (form, dirty = false, label = 'Save') => `<button class="btn primary" form="${form}" ${dirty ? '' : 'disabled'}>${label}</button>`;
const banner = (cls, icon, t, s = '', act = '') => `<div class="group callout" role="${cls === 'bad' ? 'alert' : 'status'}" tabindex="-1"><div class="banner">${glyph(cls, icon, true)}<div><div class="t">${t}</div>
  ${s ? `<div class="s">${s}</div>` : ''}</div>${act || '<span></span>'}</div></div>`;
// A refused save: the server names one setting and the page can't tell which field, so its sentence goes over the form as it is
const STALE = 'These settings were changed elsewhere since this page was loaded. Reload the page, then make your change again.';
const notSaved = msg => msg ? banner('bad', 'x', 'Not Saved', esc(msg), msg === STALE ? '<button type="button" class="btn sm" data-reload>Reload</button>' : '') : '';
const spinStatus = t => `<span class="status"><span class="spin" aria-hidden="true"></span>${t}</span>`;
const busyIn = t => `<span class="spin" aria-hidden="true"></span>${t}`;  // a busy button keeps its word beside the spinner
// sheet() already wraps its body in a <form>: a sheet that submits names that form instead of nesting another
const sheetF = (formAttr, title, body, o) => sheet(title, body, o).replace('<form>', `<form ${formAttr}>`);
const listOf = a => new Intl.ListFormat('en', { type: 'conjunction' }).format(a);
// Settings › Connections › Sonarr in the server's words is Settings › Sonarr in this interface (#465)
const SONARR_DOWN = 'Can\'t reach Sonarr. Check its address in Settings › Sonarr and that Sonarr is running, then try again. (Connection refused)';
const langNames = new Intl.DisplayNames(['en'], { type: 'language' });
const lang = c => c === 'orig' ? 'Original' : (() => { try { return langNames.of(c); } catch { return c; } })();
const langList = s => s.split(/[,\s]+/).filter(Boolean).map(lang).join(', ');
// The names of the codes in a field, or nothing while one of them is no known language (one: the field takes a single code)
const langNote = (s, one = false) => { const c = s.split(/[,\s]+/).filter(Boolean), n = c.map(lang);
  return c.length && (!one || c.length === 1) && n.every((x, i) => x !== c[i]) ? n.join(', ') : ''; };
const kb = b => b < 1e6 ? `${Math.max(1, Math.round(b / 1e3))} KB` : `${(b / 1e6).toFixed(1)} MB`;
const dur = sec => sec == null ? '—' : sec < 60 ? `${sec} s` : `${Math.floor(sec / 60)} min ${String(sec % 60).padStart(2, '0')} s`;
const mini = s => s && s.poster ? `<span class="mini">${img(s.poster)}</span>` : `<span class="mini none" aria-hidden="true">${ic('series')}</span>`;
const thumbArt = s => { const t = thumbOf(s); return t ? `<div class="thumb">${img(t)}</div>` : `<div class="thumb none" aria-hidden="true">${ic('series')}</div>`; };

/* ---------- Series card: art across the top, the series' rows under it (Catch-Up, Upgrades, Languages) ---------- */
// all: how many rows can be picked (Select All shows from two); on: every one of them is picked, so it reads Deselect All
function scard(tvdb, title, rows, { all = 0, on = false, n = 0, sub = '' } = {}) {
  const s = byTvdb(tvdb), k = s ? ko(s) : '', id = `sc-${tvdb}-${++uid}`, art = !!(s && s.fanart);
  const name = s && s.clearlogo ? img(s.clearlogo, '', title) : `<span class="tt" ${art ? k : ''}>${esc(title)}</span>`;
  // no artwork: a quiet header in the page's own colours, not a dark stage with nothing on it
  return `<section class="scard" aria-labelledby="${id}"><div class="${art ? 'stage ' : 'noart '}sc-h">${art ? `${amb(s)}<div class="sc-art">${img(s.fanart)}</div>` : ''}
    <div class="sc-in">${art ? '' : `<span class="mini none sc-ph" aria-hidden="true">${ic('series')}</span>`}<div class="sc-name"><h2 class="sc-t" id="${id}">${name}</h2>${sub || n ? `<div class="sc-n">${sub || plural(n, 'Episode', 'Episodes')}</div>` : ''}</div>
    ${all > 1 ? `<button type="button" class="btn sm" data-cardall="${on ? 'off' : 'on'}" data-tv="${tvdb}" aria-label="${on ? 'Deselect' : 'Select'} All of ${esc(title)}">${on ? 'Deselect All' : 'Select All'}</button>` : ''}</div></div>
    <div class="sc-rows">${rows}</div></section>`;
}
const cardPick = (list, sel, can = () => true) => { const free = list.filter(can); return { all: free.length, on: free.length > 1 && free.every(i => sel.has(i.episodeId)) }; };
const pickRow = (series, id, t, s, extra = '', on = false) => `<label class="cell lead pickrow"><input class="tick" type="checkbox" data-pk="${id}" ${on ? 'checked' : ''}>
  <div><div class="t"><span class="sr">${esc(series)} </span>${t}</div><div class="s">${s}</div>${extra}</div><span></span></label>`;
const pickCount = n => n ? `${n} Selected` : 'Select Episodes';
const pickTop = (n, off = false, label = 'Download') => `<div class="wide-only pick-acts"><span class="quiet" data-pickcount>${pickCount(n)}</span>
  <button class="btn primary" type="button" data-pickdl ${n && !off ? '' : 'disabled'}>${ic('down')}${label}</button></div>`;
const pickBar = (n, off = false, label = 'Download') => `<div class="tabbar material selbar" role="toolbar" aria-label="Selection"><span data-pickcount>${pickCount(n)}</span>
  <button class="btn primary" type="button" data-pickdl ${n && !off ? '' : 'disabled'}>${ic('down')}${label}</button></div>`;
const bySeries = items => [...items.reduce((m, i) => m.set(i.tvdbId, [...(m.get(i.tvdbId) || []), i]), new Map())];

/* ---------- Downloads: the ways out, under what is downloading now ---------- */
// The questions themselves: Languages lists them from GET /api/inbox (its own call)
const langWaiting = () => DATA.inbox.items.filter(i => i.action?.kind === 'confirm-audio' && !i.action.done);
// How many wait: GET /api/busy, which every screen already asks for, returns the count (audio_questions, the batch's one backend addition, #459)
const audioQs = () => DATA.busy.audio_questions || 0;
// What needs you in Downloads: questions and approvals of runs, and audio questions waiting (the tab bar's and the sidebar's badge)
const dlNeeds = () => prompts().length + (DATA.busy.approvals || []).filter(a => a.run).length + audioQs();
function dlMore() {
  const up = DATA.upgradesAll.items.filter(i => !i.running).length, lg = DATA.languages.items.filter(i => !i.waiting).length, q = audioQs();
  // a phone's only: wide, the sidebar holds Catch-Up, Upgrades and Stats, and Languages is the title bar's jump (dlJump)
  const row = (href, label, trail = '', aria = '') => `<a class="cell go" href="${href}" ${aria ? `aria-label="${aria}"` : ''}>
    <span>${label}</span><span class="trail">${trail}${ic('chev', 'chev')}</span></a>`;
  return `<nav class="group dlmore narrow-only" aria-label="More downloads" style="margin-top:var(--s7)">
    ${row('#/waiting', 'Ready to Import', `<span class="num">${DATA.leftovers.items.length}</span>`)}
    ${row('#/downloads/catchup', 'Catch-Up')}
    ${row('#/downloads/upgrades', 'Upgrades', up ? `<span class="num">${up}</span>` : '')}
    ${row('#/downloads/languages', 'Languages', q ? `<span class="dot-in" aria-hidden="true">${q}</span>` : lg ? `<span class="num">${lg}</span>` : '',
      q ? `Languages, ${q === 1 ? '1 needs you' : `${q} need you`}` : '')}
    ${row('#/downloads/stats', 'Stats')}</nav>`;
}
// Wide, Languages is the one place inside Downloads the sidebar doesn't hold: in the title bar, seen without scrolling
function dlJump() {
  const q = audioQs(), lg = DATA.languages.items.filter(i => !i.waiting).length;
  return `<a class="jump fwd wide-only" href="#/downloads/languages" ${q ? `aria-label="Languages, ${q === 1 ? '1 needs you' : `${q} need you`}"` : ''}>${ic('lang')}Languages
    ${q ? `<span class="dot-in" aria-hidden="true">${q}</span>` : lg ? `<span class="num">${lg}</span>` : ''}${ic('chev')}</a>`;
}

/* ---------- Schedule (GET /api/calendar, GET /api/schedule, POST /api/hidden) ---------- */
const dayKey = iso => new Date(iso).toLocaleDateString('en-CA', { timeZone: ZONE });
const keyDate = k => { const [y, m, d] = k.split('-').map(Number); return Date.UTC(y, m - 1, d); };
function dayLabel(k) {
  const n = Math.round((keyDate(k) - keyDate(dayKey(NOW))) / 864e5);
  return n === 0 ? 'Today' : n === 1 ? 'Tomorrow' : n === -1 ? 'Yesterday' : utcDay(keyDate(k), { weekday: 'long', day: 'numeric', month: 'long' });
}
const slotOf = e => e.release || e.airDateUtc;
const weekSpan = start => { const a = keyDate(start), b = a + 6 * 864e5;
  return `${utcDay(a, { day: 'numeric' })}${utcDay(a, { month: 'short' }) === utcDay(b, { month: 'short' }) ? '' : ` ${utcDay(a, { month: 'short' })}`}–${utcDay(b, { day: 'numeric', month: 'short' })}`; };
const shownCal = list => list.filter(e => !C.hidden_series.includes(e.tvdbId));
const FINALE = { season: 'Season Finale', series: 'Series Finale', midseason: 'Mid-Season Finale' };  // describe_episode, web.py:4415
function airCard(e) {
  const s = byTvdb(e.tvdbId), t = fmtTime(slotOf(e)), past = slotOf(e) <= NOW;
  const state = e.hasFile ? `<span class="status ok">${glyph('ok', 'check')}Downloaded</span>`
    : e.waitingImport ? `<span class="status warn">${glyph('warn', 'tray')}Ready to Import</span>`
    : !e.managed ? '<span class="status">Available to Manage</span>' : e.finale ? `<span class="status">${FINALE[e.finale]}</span>` : '';
  const name = [s.title, epLine(e.sxxeyy, e.title), `${dayLabel(dayKey(slotOf(e)))} ${t}`, e.hasFile ? 'Downloaded' : '', !e.managed ? 'Available to Manage' : '',
    e.finale ? FINALE[e.finale] : ''].filter(Boolean).join(', ');
  return `<a class="air ${!e.managed || e.hasFile ? 'dim' : ''}" href="#/series/${e.tvdbId}" aria-label="${esc(name)}">
    <div class="ashot">${s.fanart ? img(thumbOf(s) || s.fanart) : `<span class="none">${ic('series')}</span>`}
    <span class="time num ${past ? 'past' : ''}">${t}</span></div>
    <div class="atext"><div class="t ell" ${ko(s)}>${esc(s.title)}</div><div class="s clamp2">${epLine(e.sxxeyy, e.title)}</div>${state ? `<div class="ast">${state}</div>` : ''}</div></a>`;
}
const nextOf = list => list.filter(x => x.managed && !x.hasFile && slotOf(x) > NOW).sort((a, b) => slotOf(a).localeCompare(slotOf(b)))[0];
function upNext(e) {
  if (!e) return '';
  const s = byTvdb(e.tvdbId), k = dayKey(slotOf(e)), today = dayLabel(k) === 'Today', hour = +fmtTime(slotOf(e)).slice(0, 2);
  const when = `${today && hour >= 17 ? 'Tonight' : dayLabel(k)} ${fmtTime(slotOf(e))}`;
  return `<section class="stage card feature upnext" aria-labelledby="un-h" data-tvdb="${s.tvdbId}"><div class="in">${amb(s)}${band(s)}<div class="copy">
    <span class="status">${glyph('', 'clock')}Up Next · ${when}</span>${logoOrTitle(s, 'h2', 'un-h')}<div class="meta">${epLine(e.sxxeyy, e.title)}</div>
    <div class="acts"><a class="btn primary" href="#/series/${s.tvdbId}">Open Series</a></div></div></div></section>`;
}
function lateRows(sch) {
  if (!sch.missing.length) return '<div class="group"><div class="cell"><span class="quiet">Nothing is late</span></div></div>';
  return `<div class="group">${sch.missing.map(e => { const s = byTvdb(e.tvdbId);
    return `<a class="cell lead late" href="${e.run ? `#/log/${e.run}` : `#/series/${e.tvdbId}`}">${thumbArt(s)}<div><div class="t ell">${esc(e.series)}</div>
      <div class="s clamp2">${epLine(e.sxxeyy, e.title)}</div><div class="s warn">Late since <span class="when">${wdDate(keyDate(dayKey(slotOf(e))))}</span></div></div>${ic('chev', 'chev')}</a>`; }).join('')}</div>`;
}
// The week pager has a row of its own under the title, so at 390 nothing wraps above the heading
const schedHead = (start, { later = false, off = false } = {}) => `${pageHead('Schedule', `<button type="button" class="btn" data-sheet2="hidden" ${off ? 'disabled' : ''}>
  Hidden Series <span class="num">${C.hidden_series.length}</span></button>`, true)}<div class="weekbar"><div class="pager" role="group" aria-label="Week">
  <button type="button" class="icon-btn" data-week="-1" aria-label="Earlier Week" ${off ? 'disabled' : ''}>${ic('back', 'b')}</button>
  <span class="pg num" aria-live="polite">${weekSpan(start)}</span>
  <button type="button" class="icon-btn" data-week="1" aria-label="Later Week" ${off ? 'disabled' : ''}>${ic('fwd', 'b')}</button></div>
  ${later ? '<button type="button" class="btn sm" data-week="0">This Week</button>' : ''}</div>`;
function schedule({ list = DATA.calendar, start = dayKey(NOW), sch = DATA.schedule, later = false, overlay = '' } = {}) {
  // Up Next is this week's only: its episode leaves the day list, and a day with nothing else goes with it
  const next = later ? null : nextOf(shownCal(list)), shown = shownCal(list).filter(e => e !== next), days = [...new Set(shown.map(e => dayKey(slotOf(e))))].sort();
  const daysHtml = days.length ? days.map(k => { const these = shown.filter(e => dayKey(slotOf(e)) === k).sort((a, b) => slotOf(a).localeCompare(slotOf(b)));
    return `<section class="day" aria-labelledby="d-${k}"><div class="sec"><h2 id="d-${k}">${dayLabel(k)}${dayLabel(k).includes(' ') ? '' : ` <span class="n">${utcDay(keyDate(k), { day: 'numeric', month: 'short' })}</span>`}</h2></div>
      <div class="airs">${these.map(airCard).join('')}</div></section>`; }).join('')
    : next ? '<section class="day" aria-labelledby="d-rest"><div class="sec"><h2 id="d-rest">Also This Week</h2></div><div class="group"><div class="cell"><span class="quiet">' + (C.hidden_series.length ? 'Nothing else shown' : 'Nothing else airs') + '</span></div></div></section>' : empty('cal', `Nothing Airs ${later ? 'That Week' : 'This Week'}`, '', '<button type="button" class="btn" data-week="1">Later Week</button>');
  const sync = `<section class="sync" aria-labelledby="ns-h"><div class="sec"><h2 id="ns-h">Next Sync</h2><span class="status">${glyph('', 'sync')}<span class="num">${fmtTime(sch.nextSync)}</span></span></div>${lateRows(sch)}</section>`;
  return shell('schedule', `${schedHead(start, { later })}${upNext(next)}<div class="sched"><div class="days">${daysHtml}</div>${sync}</div>`, { overlay });
}
// The days first and Next Sync after, as the loaded page has them below 760 (wide, Next Sync takes the right column either way)
const scheduleLoading = () => shell('schedule', `${schedHead(dayKey(NOW), { off: true })}<div class="sk feature-sk" aria-hidden="true"></div><div class="sched">
  <div class="days"><div class="sec"><span class="sk l" style="width:90px;height:20px"></span></div>
  <div class="airs" aria-hidden="true">${Array.from({ length: 4 }, () => '<div class="air"><div class="ashot sk"></div><div>' + skLines([70, 50]) + '</div></div>').join('')}</div></div>
  <div class="sync"><div class="sec"><h2>Next Sync</h2></div>${skRows(2)}</div></div>
  <span class="sr" role="status">Loading the schedule</span>`);
const scheduleError = () => shell('schedule', `${schedHead(dayKey(NOW), { off: true })}${empty('alert', 'Can’t Load the Schedule',
  SONARR_DOWN, '<button type="button" class="btn primary">Try Again</button>', true)}`);
function hiddenSheet() {
  const list = S.series.slice().sort((a, b) => a.title.localeCompare(b.title));
  return sheet('Shown in Schedule', `<div class="group">${list.map(s => `<label class="cell lead tog">${mini(s)}<span class="ell" ${ko(s)}>${esc(s.title)}</span>
    <input class="switch" type="checkbox" role="switch" data-hide="${s.tvdbId}" ${C.hidden_series.includes(s.tvdbId) ? '' : 'checked'}></label>`).join('')}</div>`,
    { left: '', right: 'Done' });
}

/* ---------- Catch-Up (GET /api/missing?days=, POST /api/download) ---------- */
const DAYS = [['', 'All Time'], ['7', 'Last 7 Days'], ['30', 'Last 30 Days'], ['90', 'Last 90 Days']];
const airedLabel = iso => `Aired ${fmtDate(iso)}`;
function catchupBody(items, sel) {
  return `<div class="scards picklist">${bySeries(items).map(([tvdb, eps]) => scard(tvdb, eps[0].series,
    eps.map(e => pickRow(e.series, e.episodeId, esc(e.title || 'TBA'), `${e.sxxeyy} · ${airedLabel(e.aired)}`, '', sel.has(e.episodeId))).join(''), { n: eps.length, ...cardPick(eps, sel) })).join('')}</div>`;
}
const cuFilter = (days, off = false) => `<div class="filter">${choose('Aired', DAYS, days, { attrs: `data-days ${off ? 'disabled' : ''}` })}</div>`;
function catchup({ items = DATA.missing, days = '', sel = [], refused = '', loading = false } = {}) {
  const set = new Set(sel), n = loading ? 0 : set.size, some = loading || items.length > 0;
  const body = loading ? `<div class="scards" aria-hidden="true">${[3, 2].map(k => `<div class="scard"><div class="sc-h sk"></div>${skRows(k).replace('class="group"', 'class="sc-rows"')}</div>`).join('')}</div>
    <span class="sr" role="status">Loading missing episodes</span>`
    : items.length ? catchupBody(items, set)
    : days ? empty('check', 'Nothing Missing', `Nothing aired in the ${DAYS.find(d => d[0] === days)[1].toLowerCase()} is missing.`, '<button type="button" class="btn" data-alltime>Show All Time</button>')
    : empty('check', 'Caught Up', 'Every aired episode of the series DownStream manages is in Sonarr.');
  // nothing to pick, nothing to download: the selection controls go with the rows
  return page('downloads/catchup', `${backTo('#/downloads', 'Downloads', true)}${pageHead('Catch-Up', some ? pickTop(n, loading) : '')}${cuFilter(days, loading)}
    ${refused ? banner('bad', 'x', 'Not Queued', esc(refused)) : ''}${body}`, { bar: some ? pickBar(n, loading) : '' });
}
const catchupError = () => page('downloads/catchup', `${backTo('#/downloads', 'Downloads', true)}${pageHead('Catch-Up')}${empty('alert', 'Can’t Load Missing Episodes',
  SONARR_DOWN, '<button type="button" class="btn primary">Try Again</button>', true)}`);

/* ---------- Upgrades (GET /api/upgrades, POST /api/upgrades/check|stop, POST /api/download replace) ---------- */
function upScanLine(U, { refused = '' } = {}) {
  const sc = U.scan;
  if (sc.running) return `<div class="scan" role="status"><div class="scan-t">${spinStatus(sc.stopping ? 'Stopping' : `Checking ${esc(sc.series)}`)}<span class="num quiet">${sc.done} of ${sc.total}</span></div>
    <div class="bar" role="progressbar" aria-label="Upgrades check" aria-valuenow="${sc.done}" aria-valuemin="0" aria-valuemax="${sc.total}" style="--p:${100 * sc.done / sc.total}%"><i></i></div></div>`;
  return `${refused ? `<p class="fnote bad" role="alert">${ic('alert')}${esc(refused)}</p>` : ''}${U.checked ? `<p class="quiet">${U.stopped ? 'Stopped' : 'Checked'} ${when(U.checked)}</p>` : ''}`;
}
const upCheckBtn = sc => sc.running ? `<button type="button" class="btn" data-upstop2 ${sc.stopping ? 'disabled' : ''}>${ic('stop', 'fill')}Stop</button>`
  : `<button type="button" class="btn" data-upcheck2>${ic('sync')}Check</button>`;
function upgradeRows(items, sel) {
  return `<div class="scards picklist">${bySeries(items).map(([tvdb, list]) => scard(tvdb, list[0].series, list.map(i => {
    const delta = `<div class="up">${ic('up')}<span>${esc(i.file)} → ${esc(i.better)}</span></div>`;
    return i.running ? `<div class="cell lead pickrow"><span class="tick-ph" aria-hidden="true"></span><div><div class="t">${esc(i.title)}</div><div class="s">${i.sxxeyy}</div>${delta}</div>
      <span class="trail">${spinStatus('Downloading')}</span></div>`
      : pickRow(i.series, i.episodeId, esc(i.title), i.sxxeyy, delta, sel.has(i.episodeId)); }).join(''),
    { n: list.length, sub: `${plural(list.length, 'Episode', 'Episodes')} · ${esc(list[0].ladder)}`, ...cardPick(list, sel, i => !i.running) })).join('')}</div>`;
}
// The series a check passes over, worked out from the config as scan_upgrades does (web.py:6818): no ladder at any level, or upgrades off
const skippedSeries = () => S.series.filter(managed).map(s => ({ s, why: (S.config.series[s.tvdbId] || {}).skip_upgrades ? 'Upgrades Off' : !ladderOf(s.tvdbId).name ? 'No Quality Priority' : '' }))
  .filter(x => x.why).sort((a, b) => a.s.title.localeCompare(b.s.title));
function skippedRows() {
  const list = skippedSeries();
  return list.length ? `<section aria-labelledby="up-sk">${secH('up-sk', 'Not Checked', list.length)}<div class="group">${list.map(({ s, why }) =>
    `<a class="cell lead go" href="#/settings/quality">${mini(s)}<div><div class="t ell" ${ko(s)}>${esc(s.title)}</div><div class="s">${why}</div></div>${ic('chev', 'chev')}</a>`).join('')}</div></section>` : '';
}
function upgrades({ U = DATA.upgradesAll, sel = [], refused = '', checkRefused = '' } = {}) {
  const set = new Set(sel), n = set.size, any = U.items.length, never = !any && !U.checked && !U.scan.running;
  // never checked: the empty state's button is the one Check on the page
  const head = `${backTo('#/downloads', 'Downloads', true)}${pageHead('Upgrades', `${never ? '' : upCheckBtn(U.scan)}${any ? pickTop(n) : ''}`)}`;
  const body = any ? upgradeRows(U.items, set) : U.scan.running ? '' : U.checked
    ? empty('check', 'No Upgrades', 'Every file is on the best step its service has.') : empty('up', 'Not Checked Yet', '', '<button type="button" class="btn primary" data-upcheck2>Check for Upgrades</button>');
  return page('downloads/upgrades', `${head}${upScanLine(U, { refused: checkRefused })}${refused ? banner('bad', 'x', 'Not Queued', esc(refused)) : ''}${body}${skippedRows()}`,
    { bar: any ? pickBar(n) : '' });
}
const withU = (o, f) => { const keep = DATA.upgradesAll; DATA.upgradesAll = { ...keep, ...o, scan: { ...keep.scan, ...(o.scan || {}) } }; try { return f(); } finally { DATA.upgradesAll = keep; } };
const upgradesError = () => page('downloads/upgrades', `${backTo('#/downloads', 'Downloads', true)}${pageHead('Upgrades')}${empty('alert', 'Can’t Load Upgrades',
  'DownStream stopped answering. Check that it is running, then try again.', '<button type="button" class="btn primary">Try Again</button>', true)}`);

/* ---------- Languages (GET /api/languages, check|stop, wait; inbox confirm-audio; POST /api/audio-upgrade/{id}) ---------- */
// ask_audio's question (sync.py:4367) as the server writes it, with two words the issue that builds this screen changes on the server:
// the language and the service by name, not by code ("The en audio is on iP" reads badly here)
const askText = a => a.text.replace(/^The (\S+) audio/, (m, c) => `The ${lang(c)} audio`).replace(new RegExp(`\\b${a.service}\\b`, 'g'), svcName(a.service));
function audioCard(item, { state = '', gone = false, err = '' } = {}) {
  const a = item.action, label = a.label, sx = label.match(/S\d+E\d+$/)[0], series = label.slice(0, -sx.length - 1), s = S.series.find(x => x.title === series);
  const busy = state === 'add' || state === 'whole', btn = (k, word, doing, aria) => `<button type="button" class="btn ${k === 'add' ? 'primary' : ''}" data-aq="${k}" data-ep="${a.episode}"
    ${busy ? 'aria-disabled="true"' : ''} ${state === k ? '' : `aria-label="${aria}"`}>${state === k ? busyIn(doing) : word}</button>`;
  // as v6's ask card: an answer no longer wanted says so in place of the buttons, then the card goes
  const acts = gone ? '<div class="wait" role="status"><span class="spin" aria-hidden="true"></span>That episode no longer waits for an answer</div>'
    : `<div class="acts">${btn('add', 'Add the Audio', 'Adding', `Add the Audio to ${esc(label)}`)}${btn('whole', 'Download Again', 'Queuing', `Download ${esc(label)} Again`)}</div>`;
  return `<section class="stage card ask" aria-labelledby="aq-${a.episode}" data-audio="${a.episode}"><div class="in">${amb(s)}${band(s)}<div class="copy">
    <div class="who">${glyph('warn', 'ask')}Needs Your Answer</div><div class="ttl"><b>${esc(series)}</b> · ${sx} · ${svcName(a.service)}</div>
    <h2 class="q long" id="aq-${a.episode}">${esc(askText(a))}</h2>
    ${err ? `<p class="fnote bad" role="alert">${ic('alert')}${esc(err)}</p>` : ''}${acts}</div></div></section>`;
}
function langRow(i, sel) {
  const has = `${i.audio.map(lang).join(', ')}${i.forced.length ? ` · Forced ${i.forced.map(lang).join(', ')}` : ''}`;
  const extra = `<div class="langs"><span class="has">${esc(has)}</span>${ic('fwd')}<span class="want">${esc(langList(i.want))}</span></div>`;
  if (i.waiting) return `<div class="cell lead pickrow"><span class="tick-ph" aria-hidden="true"></span><div><div class="t">${i.sxxeyy}</div><div class="s ell" title="${esc(i.file)}">${esc(i.file)}</div>${extra}</div>
    <span class="trail"><span class="status">${glyph('', 'clock')}Watching</span></span></div>`;
  return pickRow(i.series, i.episodeId, i.sxxeyy, `<span class="ell-f">${esc(i.file)}</span>`, extra, sel.has(i.episodeId));
}
function langSection(kind, items, sel) {
  if (!items.length) return '';
  const pref = kind === 'preferred', id = `lg-${kind}`, picked = items.filter(i => sel.has(i.episodeId)).length;
  const h = pref ? `Without ${lang(SET.audio_prefer)}` : 'Without an Accepted Language';
  const act = pref ? `Watch for ${lang(SET.audio_prefer)}` : 'Download Again';
  return `<section class="lsec" aria-labelledby="${id}" data-kind="${kind}">${secH(id, h, items.length,
    `<button type="button" class="btn sm ${picked ? 'primary' : ''}" data-langgo="${kind}" ${picked ? '' : 'disabled'}>${act}${picked ? ` <span class="num">${picked}</span>` : ''}</button>`)}
    <div class="scards picklist">${bySeries(items).map(([tvdb, list]) => scard(tvdb, list[0].series, list.map(i => langRow(i, sel)).join(''),
      { n: list.length, ...cardPick(list, sel, i => !i.waiting) })).join('')}</div></section>`;
}
// checkRefused: a check Sonarr refused (sonarr_failure); refused: Watch or Download Again refused (409, 429, 503 on POST /api/download)
function languages({ L = DATA.languages, sel = [], qs = langWaiting(), q = {}, noSetting = false, checkRefused = '', refused = '' } = {}) {
  const set = new Set(sel), sc = L.scan, never = !L.items.length && !L.checked && !sc.running;
  const btn = noSetting || never ? '' : sc.running ? `<button type="button" class="btn" data-langstop>${ic('stop', 'fill')}Stop</button>` : `<button type="button" class="btn" data-langcheck>${ic('sync')}Check</button>`;
  const head = `${backTo('#/downloads', 'Downloads')}${pageHead('Languages', btn)}`;
  if (noSetting) return shell('downloads', `${head}${empty('sliders', 'No Languages Set', 'Languages checks each file’s audio against the languages in Settings › Audio.',
    '<a class="btn primary" href="#/settings/audio">Open Audio</a>')}`);
  const line = sc.running ? `<div class="scan" role="status"><div class="scan-t">${spinStatus(`Checking ${esc(sc.series)}`)}<span class="num quiet">${sc.done} of ${sc.total}</span></div>
    <div class="bar" role="progressbar" aria-label="Languages check" aria-valuenow="${sc.done}" aria-valuemin="0" aria-valuemax="${sc.total}" style="--p:${100 * sc.done / sc.total}%"><i></i></div></div>`
    : `${checkRefused ? `<p class="fnote bad" role="alert">${ic('alert')}${esc(checkRefused)}</p>` : ''}${L.checked ? `<p class="quiet">${L.stopped ? 'Stopped' : 'Checked'} ${when(L.checked)}</p>` : ''}
      ${refused ? banner('bad', 'x', 'Not Queued', esc(refused)) : ''}`;
  const pref = L.items.filter(i => i.lacks === 'preferred'), acc = L.items.filter(i => i.lacks === 'accepted');
  const body = L.items.length ? `${langSection('accepted', acc, set)}${langSection('preferred', pref, set)}`
    : sc.running ? '' : L.checked ? empty('check', 'Every File Has Its Audio', `Each file has an accepted language and ${lang(SET.audio_prefer)}.`)
    : empty('lang', 'Not Checked Yet', '', '<button type="button" class="btn primary" data-langcheck>Check Languages</button>');
  return shell('downloads', `${head}${line}${qs.map(x => audioCard(x, q[x.action.episode] || {})).join('')}${body}`);
}
const withL = (o, f) => { const keep = DATA.languages; DATA.languages = { ...keep, ...o, scan: { ...keep.scan, ...(o.scan || {}) } }; try { return f(); } finally { DATA.languages = keep; } };

/* ---------- Stats (GET /api/stats) ---------- */
const sbar = (w, max) => { const t = w.downloaded + w.failed + w.kept;
  return `<div class="sbar" aria-hidden="true" style="--w:${max ? 100 * t / max : 0}%">${[['ok', w.downloaded], ['bad', w.failed], ['warn', w.kept]].filter(([, v]) => v)
    .map(([c, v]) => `<i class="${c}" style="flex:${v}"></i>`).join('')}</div>`; };
// A column's word with the bar colour it keys; the swatch never wraps away from the first word
const key = (cls, words) => { const [first, ...rest] = words.split(' ');
  return `<span class="hk"><span class="sw ${cls}" aria-hidden="true"></span>${first}</span>${rest.length ? ` ${rest.join(' ')}` : ''}`; };
function stats(St = DATA.stats) {
  const head = `${backTo('#/downloads', 'Downloads', true)}${pageHead('Stats')}`;
  if (!St.since) return page('downloads/stats', `${head}${empty('down', 'No Downloads Yet', 'Stats add up the download history once episodes have downloaded.')}`);
  const M = St.month, max = Math.max(...St.weeks.map(w => w.downloaded + w.failed + w.kept));
  const kpi = (v, l, cls = '') => `<div class="kpi"><div class="v num ${cls}">${v}</div><div class="l">${l}</div></div>`;
  // below 560 the bar moves under the week's date, where it gets the free width (it is aria-hidden in both places)
  const weeks = St.weeks.slice().reverse().map(w => `<tr><th scope="row" class="num">${utcDay(keyDate(w.start), { day: 'numeric', month: 'short' })}${sbar(w, max)}</th><td class="barc">${sbar(w, max)}</td>
    <td class="num">${w.downloaded}</td><td class="num ${w.failed ? 'bad' : 'z'}">${w.failed}</td><td class="num ${w.kept ? '' : 'z'}">${w.kept}</td></tr>`).join('');
  const svc = St.services.map(v => `<tr><th scope="row"><span class="svc-n">${svcName(v.service)}</span></th><td class="num">${v.success == null ? '—' : `${v.success}%`}</td>
    <td class="num">${v.downloaded}</td><td class="num ${v.failed ? 'bad' : 'z'}">${v.failed}</td><td class="num wide-col ${v.kept ? '' : 'z'}">${v.kept}</td>
    <td class="num wide-col">${dur(v.average)}</td><td class="num wide-col">${v.last_success ? when(v.last_success) : '—'}</td></tr>`).join('');
  return page('downloads/stats', `${head}<section aria-labelledby="st-m">${secH('st-m', 'Last 30 Days')}
    <div class="group kpis">${kpi(M.downloaded, 'Downloaded')}${kpi(M.failed, 'Failed', M.failed ? 'bad' : '')}${kpi(M.kept, 'Not Imported')}
    ${kpi(M.success == null ? '—' : `${M.success}%`, 'Succeeded')}${kpi(dur(M.average), 'Average Time')}</div></section>
    <div class="stk"><section aria-labelledby="st-w">${secH('st-w', 'By Week')}<div class="group tblw"><table class="tbl">
      <thead><tr><th scope="col">Week</th><th scope="col" class="barc"><span class="sr">Share</span></th><th scope="col">${key('ok', 'Downloaded')}</th>
      <th scope="col">${key('bad', 'Failed')}</th><th scope="col">${key('warn', 'Not Imported')}</th></tr></thead><tbody>${weeks}</tbody></table></div></section>
    <section aria-labelledby="st-s">${secH('st-s', 'By Service', null, `<span class="quiet">Since ${fmtDate(St.since)}</span>`)}<div class="group tblw"><table class="tbl svc-t">
      <thead><tr><th scope="col">Service</th><th scope="col">Succeeded</th><th scope="col">Downloaded</th><th scope="col">Failed</th>
      <th scope="col" class="wide-col">Not Imported</th><th scope="col" class="wide-col">Average</th><th scope="col" class="wide-col">Last Downloaded</th></tr></thead><tbody>${svc}</tbody></table></div></section></div>`);
}
const statsLoading = () => page('downloads/stats', `${backTo('#/downloads', 'Downloads', true)}${pageHead('Stats')}<div class="sec"><h2>Last 30 Days</h2></div>
  <div class="group kpis" aria-hidden="true">${Array.from({ length: 5 }, () => `<div class="kpi">${skLines([60, 80])}</div>`).join('')}</div>
  <div class="stk"><section><div class="sec"><h2>By Week</h2></div>${skRows(5)}</section><section><div class="sec"><h2>By Service</h2></div>${skRows(4)}</section></div>
  <span class="sr" role="status">Loading stats</span>`);
const statsError = () => page('downloads/stats', `${backTo('#/downloads', 'Downloads', true)}${pageHead('Stats')}${empty('alert', 'Can’t Load Stats',
  'DownStream stopped answering. Check that it is running, then try again.', '<button type="button" class="btn primary">Try Again</button>', true)}`);

/* ---------- Quality (config.quality_ladders and who uses which, upgrade settings, GET /api/upgrades/groups) ---------- */
const CODECS = [['', 'Any Codec'], ['AVC', 'H.264'], ['HEVC', 'H.265'], ['AV1', 'AV1'], ['VP9', 'VP9'], ['VP8', 'VP8'], ['VC1', 'VC-1']];
const RANGES = [['', 'Any Range'], ['SDR', 'SDR'], ['HDR10', 'HDR10'], ['HDR10P', 'HDR10+'], ['DV', 'Dolby Vision'], ['HLG', 'HLG'], ['HYBRID', 'Dolby Vision + HDR10']];
const optLabel = (list, v) => list.find(x => x[0] === (v || ''))[1];
const heightLabel = st => !st.min && !st.max ? 'Any Height' : !st.max ? `${st.min}p and Up` : st.min === st.max ? `${st.min}p` : !st.min ? `Up to ${st.max}p` : `${st.min}p–${st.max}p`;
const stepLabel = st => [heightLabel(st), optLabel(RANGES, st.range), optLabel(CODECS, st.codec)].join(' · ')
  + (st.max_kbps ? ` · Up to ${st.max_kbps.toLocaleString('en-AU')} kbps` : '');
const LAD = () => C.quality_ladders;
function usedBy(name) {
  const out = [];
  if (SET.quality_ladder === name) out.push('Default');
  Object.entries(C.service_defaults).forEach(([t, d]) => { if (d.ladder === name) out.push(svcName(t)); });
  const ser = Object.values(S.config.series).filter(u => u.ladder === name).length;
  if (ser) out.push(plural(ser, 'Series', 'Series'));
  SET.sonarrs.forEach(o => { if (o.quality_ladder === name) out.push(`Sonarr ${o.name}`); });  // settings.sonarrs[].quality_ladder
  return out;
}
const ladderOpts = (inherit) => [['', inherit], ['off', 'Off'], ...LAD().map(l => [l.name, l.name])];
function ladderOf(tvdb) {
  const u = S.config.series[tvdb] || {};
  for (const [v, from] of [[u.ladder, ''], [(C.service_defaults[u.service] || {}).ladder, svcName(u.service)], [SET.quality_ladder, 'Default']]) if (v) return v === 'off' ? { name: '', from } : { name: v, from };
  return { name: '', from: '' };
}
const rungs = steps => `<ol class="rungs">${steps.map((st, i) => `<li><span class="rn num" aria-hidden="true">${i + 1}</span><span>${stepLabel(st)}</span></li>`).join('')}</ol>`;
function ladderCard(l, i) {
  const u = usedBy(l.name);
  return `<a class="lad" href="#/settings/quality/${i}" aria-label="${esc(l.name)}, ${plural(l.steps.length, 'step', 'steps')}, ${u.length ? `used by ${u.join(', ')}` : 'not used'}">
    <div class="lad-h"><h3>${esc(l.name)}</h3>${ic('chev', 'chev')}</div>${rungs(l.steps)}<div class="lad-u ${u.length ? '' : 'none'}">${u.length ? u.join(' · ') : 'Not Used'}</div></a>`;
}
function quality({ dirty = false, refused = '' } = {}) {
  const services = S.services.slice().sort((a, b) => svcName(a).localeCompare(svcName(b)));
  const series = S.series.filter(managed);
  const svcRows = services.map(t => `<div class="cell"><span>${svcName(t)}</span>${inlineSel(`Quality Priority for ${svcName(t)}`, ladderOpts('Same as Default'), (C.service_defaults[t] || {}).ladder || '')}</div>`).join('');
  const serRows = series.map(s => { const u = S.config.series[s.tvdbId], eff = ladderOf(s.tvdbId);
    return `<div class="cell lead serrow">${mini(s)}<div><div class="t ell" ${ko(s)}>${esc(s.title)}</div>${u.ladder ? '' : `<div class="s ell">${eff.name ? esc(eff.name) : 'Off'}</div>`}
      <div class="ser-ctl">${inlineSel(`Quality Priority for ${s.title}`, ladderOpts(`Same as ${svcName(u.service)}`), u.ladder || '')}
      <label class="chk"><input class="tick sm" type="checkbox" ${u.skip_upgrades ? '' : 'checked'}><span>Upgrades<span class="sr"> for ${esc(s.title)}</span></span></label></div></div></div>`; }).join('');
  const G = DATA.groups, groups = G.groups.map(g => `<div class="cell"><div><div class="t mt">${esc(g.group)}</div><div class="s">${esc(g.where)}</div>
    <div class="s clamp2">${g.series.map(id => esc(byTvdb(id).title)).join(', ')}</div></div><span class="trail num">${g.series.length}</span></div>`).join('')
    + (G.none.length ? `<div class="cell"><div><div class="t">No Group</div><div class="s clamp2">${G.none.map(id => esc(byTvdb(id).title)).join(', ')}</div></div><span class="trail num">${G.none.length}</span></div>` : '');
  return shell('settings', `${backTo('#/settings', 'Settings')}${pageHead('Quality', `<a class="btn" href="#/settings/quality/new">${ic('plus')}New Quality Priority</a>${saveBtn('f-quality', dirty)}`)}
    ${notSaved(refused)}<form data-settings data-quality id="f-quality"><div class="two"><div>
      <section aria-labelledby="q-l">${secH('q-l', 'Quality Priorities', LAD().length)}${LAD().length ? `<div class="ladders">${LAD().map(ladderCard).join('')}</div>`
        : '<div class="group"><div class="cell"><span class="none-row">No Quality Priorities</span></div></div>'}</section>
      <section aria-labelledby="q-u">${secH('q-u', 'Upgrades')}<div class="group">
        ${num('Check Every', SET.upgrade_check_days, 'days', { max: 365, zero: 'Never' })}${num('Ask Again After', SET.upgrade_recheck_days, 'days', { max: 3650, zero: 'Always' })}
        ${num('Spread Rechecks', SET.upgrade_recheck_spread, '%', { max: 90 })}${num('Aired Within', SET.upgrade_max_age_years, 'years', { max: 100, zero: 'Any' })}
        ${toggle('Check New Series at Once', SET.upgrade_check_new)}${toggle('Replace Other Groups’ Files', SET.upgrade_other_groups)}</div></section>
    </div><div>
      <section aria-labelledby="q-d">${secH('q-d', 'Used By')}<div class="group">${choose('Default', [['', 'None'], ...LAD().map(l => [l.name, l.name])], SET.quality_ladder)}</div>
        <h3 class="subh" id="q-sv">Services</h3><div class="group" role="group" aria-labelledby="q-sv">${svcRows}</div>
        <h3 class="subh" id="q-se">Series</h3><div class="group" role="group" aria-labelledby="q-se">${serRows}</div></section>
      <section aria-labelledby="q-g">${secH('q-g', 'Release Groups')}<div class="group">${groups}</div></section>
    </div></div></form>`);
}
// A step's fields as rows, label on the left and the control on the right edge: every control lines up, and the longest range fits
const opts = (list, value) => list.map(([v, l]) => `<option value="${esc(v)}" ${v === (value || '') ? 'selected' : ''}>${esc(l)}</option>`).join('');
const rowSel = (label, list, value) => { const id = `f${++uid}`; return `<div class="cell"><label for="${id}">${label}</label><select class="field inline" id="${id}">${opts(list, value)}</select></div>`; };
const rowNum = (label, v, u, max) => num(label, v, u, { max, zero: 'Any' });
function stepEditor(st, i, n) {
  const no = i + 1, sr = `<span class="sr">, Step ${no}</span>`;
  return `<li class="step" aria-labelledby="st-${no}"><div class="step-h"><span class="rn num" aria-hidden="true">${no}</span>
    <div class="step-t"><h3 id="st-${no}">Step ${no}</h3><div class="s">${stepLabel(st)}</div></div><div class="step-a">
    <button type="button" class="icon-btn" data-mv="-1" data-i="${i}" aria-label="Move Step ${no} Up" ${i ? '' : 'disabled'}>${ic('up', 'b')}</button>
    <button type="button" class="icon-btn" data-mv="1" data-i="${i}" aria-label="Move Step ${no} Down" ${i < n - 1 ? '' : 'disabled'}>${ic('arrdown', 'b')}</button>
    <button type="button" class="icon-btn" data-rmstep="${i}" aria-label="Remove Step ${no}" ${n > 1 ? '' : 'disabled'}>${ic('trash')}</button></div></div>
    <div class="step-f">${rowSel(`Codec${sr}`, CODECS, st.codec)}${rowSel(`Range${sr}`, RANGES, st.range)}
    ${rowNum(`Lowest Height${sr}`, st.min, 'p', 10000)}${rowNum(`Highest Height${sr}`, st.max, 'p', 10000)}${rowNum(`Highest Bitrate${sr}`, st.max_kbps, 'kbps', 1000000)}</div></li>`;
}
// refused: the server's 400 or 409 for the save (check_ladders, web.py:1532), over the form; a new ladder is one column (nothing uses it yet)
function ladderEdit(i = 0, { refused = '', steps = null, name = null, dirty = false, fresh = false } = {}) {
  const l = fresh ? { name: '', steps: [{ codec: '', range: '', min: 0, max: 0 }] } : LAD()[i], list = steps || l.steps, u = fresh ? [] : usedBy(l.name);
  const title = fresh ? 'New Quality Priority' : esc(l.name), named = !!(name ?? l.name).trim();
  const main = `<div class="group">${field('Name', name ?? l.name, { attrs: 'maxlength="40" autocomplete="off" data-ladname' })}</div>
    <section aria-labelledby="st-h">${secH('st-h', 'Steps', list.length, `<button type="button" class="btn sm" data-addstep>${ic('plus')}Add Step</button>`)}
    <ol class="lsteps">${list.map((st, k) => stepEditor(st, k, list.length)).join('')}</ol></section>`;
  return shell('settings', `${backTo('#/settings/quality', 'Quality')}${pageHead(title, saveBtn('f-ladder', (dirty || fresh) && named, fresh ? 'Create' : 'Save'))}${notSaved(refused)}
    <form data-settings data-ladder="${fresh ? 'new' : i}" id="f-ladder">${fresh ? `<div class="onecol">${main}</div>` : `<div class="cols flush"><div>${main}</div><div>
    <section aria-labelledby="ub-h">${secH('ub-h', 'Used By')}<div class="group">${u.length ? u.map(x => `<div class="cell"><span>${esc(x)}</span></div>`).join('')
      : '<div class="cell"><span class="quiet">Not Used</span></div>'}</div></section>
    <div class="group" style="margin-top:var(--s6)"><button type="button" class="cell destructive" data-delladder="${i}">Delete Quality Priority</button></div></div></div>`}</form>`);
}
// What Delete says: units that name it are emptied in the same save; an extra Sonarr left without one downloads nothing until
// another is chosen (sync.py:5458)
function ladderDeleteText(name) {
  const u = usedBy(name).filter(x => x !== 'Default' && !x.startsWith('Sonarr ')), dflt = SET.quality_ladder === name, other = SET.sonarrs.filter(o => o.quality_ladder === name).map(o => o.name);
  const who = [dflt ? 'Default' : '', ...u].filter(Boolean), parts = [];
  const many = who.length > 1 || /^([2-9]|\d{2,}) Series$/.test(who[0] || '');
  if (who.length) parts.push(`${listOf(who)} ${many ? 'stop' : 'stops'} using it.`);
  if (other.length) parts.push(`Sonarr ${listOf(other)} stops downloading until you choose another ladder for it.`);
  return parts.join(' ');
}

/* ---------- Audio (settings; GET /api/library/browse and /api/library/check) ---------- */
function libCheck(r) {
  if (!r) return `<div class="cell"><span class="quiet">Not Checked</span><span class="trail"><button type="button" class="btn sm" data-libcheck>Check</button></span></div>`;
  if (r === 'busy') return `<div class="cell">${spinStatus('Checking')}<span class="trail"><button type="button" class="btn sm" disabled>Check</button></span></div>`;
  if (r.ok) return `<div class="cell"><div><div class="status ok">${glyph('ok', 'check')}Found an Episode File</div><div class="s path">${esc(r.local_path)}</div></div>
    <span class="trail"><button type="button" class="btn sm" data-libcheck>Check</button></span></div>`;
  const g = r.guess;
  return `<div class="cell"><div><div class="status bad">${glyph('bad', 'x')}${r.why ? esc(r.why) : 'No File There'}</div>${r.local_path ? `<div class="s path">${esc(r.local_path)}</div>` : ''}</div>
    <span class="trail"><button type="button" class="btn sm" data-libcheck>Check</button></span></div>
    ${g ? `<div class="cell"><div><div class="t">Found It Under <span class="mt">${esc(g.local_root)}</span></div><div class="s">Sonarr’s <span class="mt">${esc(g.sonarr_root)}</span> is <span class="mt">${esc(g.local_root)}</span> here</div></div>
    <span class="trail"><button type="button" class="btn sm primary" data-libuse>Use These</button></span></div>` : ''}`;
}
// refused: the server's 400 (check_audio_accept, web.py:1799, :1807) or the stale page's 409, over the form.
// typed: what the form holds now ({accept, prefer, days, other, sonarr, local}), so a redraw keeps it; unset keys show the saved values
function audio({ mode = SET.upgrade_mode, check = null, refused = '', accept = null, prefer = null, typed = {}, dirty = false, overlay = '' } = {}) {
  accept ??= typed.accept ?? null; prefer ??= typed.prefer ?? null;
  const lib = mode === 'add_track' ? `<section aria-labelledby="au-lib">${secH('au-lib', 'Library Folders')}<div class="group">
    ${field('As Sonarr Sees It', typed.sonarr ?? SET.library_sonarr_root, { trail: '<button type="button" class="btn sm" data-browse="sonarr" aria-label="Browse Sonarr’s folders">Browse</button>', attrs: 'spellcheck="false" autocapitalize="off"' })}
    ${field('As DownStream Sees It', typed.local ?? SET.library_local_root, { trail: '<button type="button" class="btn sm" data-browse="local" aria-label="Browse DownStream’s folders">Browse</button>', attrs: 'spellcheck="false" autocapitalize="off"' })}
    ${libCheck(check)}</div></section>` : '';
  return shell('settings', `${backTo('#/settings', 'Settings')}${pageHead('Audio', saveBtn('f-audio', dirty))}${notSaved(refused)}<form data-settings data-audioform class="two" id="f-audio"><div>
    <section aria-labelledby="au-l">${secH('au-l', 'Languages')}<div class="group">
      ${field('Accepted', accept ?? SET.audio_accept, { attrs: 'spellcheck="false" autocapitalize="off" autocomplete="off" placeholder="en, fr" data-accept', note: esc(langNote(accept ?? SET.audio_accept)) })}
      ${field('Preferred', prefer ?? SET.audio_prefer, { attrs: 'spellcheck="false" autocapitalize="off" autocomplete="off" placeholder="en" data-prefer', note: esc(langNote(prefer ?? SET.audio_prefer, true)) })}</div></section></div><div>
    <section aria-labelledby="au-u">${secH('au-u', `When ${esc(langNote(prefer ?? SET.audio_prefer, true) || lang(SET.audio_prefer))} Is Missing`)}<div class="group">
      ${num('Watch For It', typed.days ?? SET.upgrade_days, 'days', { min: 1, max: 365 })}
      ${segField('Once It Comes', 'mode', [['redownload', 'Download Again'], ['add_track', 'Add the Track']], mode)}
      ${mode === 'add_track' ? segField('File From Another Source', 'other', [['ask', 'Ask Me'], ['add', 'Add Anyway']], typed.other ?? SET.add_track_other_source) : ''}</div></section>
    ${lib}</div></form>`, { overlay });
}
function folderSheet(side = 'local', { B = DATA.browse, err = '', loading = false } = {}) {
  const title = side === 'sonarr' ? 'As Sonarr Sees It' : 'As DownStream Sees It';
  const list = loading ? skRows(4) : err ? `<div class="group"><div class="inline-err">${ic('alert')}<span>${esc(err)}</span></div><button type="button" class="cell go" data-browseto="${esc(B.path)}">Try Again</button></div>`
    : B.dirs.length ? `<div class="group">${B.dirs.map(d => `<button type="button" class="cell lead go" data-browseto="${esc(d)}">${ic('folder', 'fold')}<span class="ell">${esc(d.split('/').pop())}</span>${ic('chev', 'chev')}</button>`).join('')}</div>`
    : '<div class="group"><div class="cell"><span class="quiet">No Folders Here</span></div></div>';
  return sheet(title, `<div class="pathbar">${B.parent ? `<button type="button" class="icon-btn" data-browseto="${esc(B.parent)}" aria-label="Up to ${esc(B.parent)}">${ic('back', 'b')}</button>` : ''}
    <span class="mt ell" title="${esc(B.path)}">${esc(B.path)}</span></div>${list}`, { right: 'Choose', rightOff: loading || !!err });
}

/* ---------- Decryption devices (GET /api/cdm, POST /api/cdm/{action}, test, reprovision) ---------- */
const kindTile = k => `<span class="mono" aria-hidden="true">${k === 'PlayReady' ? 'PR' : 'WV'}</span>`;
const svcList = used => used.map(u => u === 'default' ? 'Default' : svcName(u)).join(', ');
function devTest(d, st) {
  if (st === 'testing') return spinStatus('Testing');
  const t = d.test;
  if (!t) return '<div class="status">Not Tested</div>';
  if (t.ok) return `<div class="status ok">${glyph('ok', 'check')}Passed · ${when(t.at)} · ${plural(t.keys, 'key', 'keys')}</div>`;
  return `<div class="status bad">${glyph('bad', 'x')}${t.revoked ? 'Revoked' : 'Failed'} · ${when(t.at)}</div>${t.error ? `<div class="s">${esc(t.error)}</div>` : ''}`;
}
function deviceCard(d, { st = '', err = '', ro = false } = {}) {
  const info = d.info || {}, what = [d.kind, d.type, d.level].filter(Boolean).join(' · '), model = [info.company, info.model].filter(Boolean).join(' ');
  return `<section class="svc dev" aria-labelledby="dv-${d.name}"><div class="svc-h">${kindTile(d.kind)}<div><h2 id="dv-${d.name}" class="mt">${esc(d.name)}</h2>
    <div class="s">${esc(what)}${model ? ` · ${esc(model)}` : ''}</div>${devTest(d, st)}</div></div>
    <div class="ck"><div><div>Used By</div><div class="s">${d.used_by.length ? esc(svcList(d.used_by)) : 'Nothing'}</div></div></div>
    ${info.expires ? `<div class="ck"><div><div>Certificate</div><div class="s">Expires ${fmtDate(info.expires)}</div></div></div>` : ''}
    ${err ? `<p class="fnote bad" role="alert">${ic('alert')}${esc(err)}</p>` : ''}
    <div class="acts"><button type="button" class="btn sm" data-cdmtest="${esc(d.name)}" aria-label="Test ${esc(d.name)}" ${st || ro ? 'disabled' : ''}>Test</button>
    ${info.reprovisionable ? `<button type="button" class="btn sm" data-reprov="${esc(d.name)}" aria-label="Reprovision ${esc(d.name)}" ${st || ro ? 'disabled' : ''}>Reprovision</button>` : ''}
    <button type="button" class="icon-btn trash" data-cdmdel="${esc(d.name)}" aria-label="Delete ${esc(d.name)}" ${ro ? 'disabled' : ''}>${ic('trash')}</button></div></section>`;
}
function remoteCard(r, ro = false) {
  return `<section class="svc dev" aria-labelledby="rm-${r.name}"><div class="svc-h"><span class="mono" aria-hidden="true">${ic('cloud')}</span><div><h2 id="rm-${r.name}" class="mt">${esc(r.name)}</h2>
    <div class="s">${esc(r.label)}${r.device_name ? ` · ${esc(r.device_name)}` : ''}</div>${r.host ? `<div class="s path">${esc(r.host.replace(/^https?:\/\//, ''))}</div>` : ''}</div></div>
    <div class="ck"><div><div>Used By</div><div class="s">${r.used_by.length ? esc(svcList(r.used_by)) : 'Nothing'}</div></div><div class="trail">${r.has_secret ? 'Secret Saved' : 'No Secret'}</div></div>
    <div class="acts"><button type="button" class="btn sm" data-remote="${esc(r.name)}" aria-label="Edit ${esc(r.name)}" ${ro || !r.editable ? 'disabled' : ''}>Edit</button>
    <button type="button" class="icon-btn trash" data-remdel="${esc(r.name)}" aria-label="Delete ${esc(r.name)}" ${ro ? 'disabled' : ''}>${ic('trash')}</button></div></section>`;
}
function routeRows(D, ro) {
  const names = [...D.devices.filter(d => d.routable).map(d => d.name), ...D.remote.map(r => r.name)];
  const opts = svc => [...(svc === 'default' ? [] : [['', 'Default']]), ...names.map(n => [n, n]), ['none', 'No Device']];
  const row = (svc, label) => { const r = D.routes[svc], cur = !r ? '' : r.no_cdm ? 'none' : r.devices[0] || '';
    return r && r.advanced ? `<a class="cell go" href="#/settings/downloader/yaml"><div><div>${label}</div><div class="s">${esc(r.devices.join(' or '))}</div></div><span class="trail">In downstream.yaml${ic('chev', 'chev')}</span></a>`
      : `<div class="cell"><span>${label}</span>${inlineSel(`Device for ${label}`, opts(svc), cur, ro ? 'disabled' : '')}</div>`; };
  return `${row('default', 'Default')}${D.services.slice().sort((a, b) => svcName(a).localeCompare(svcName(b))).map(t => row(t, svcName(t))).join('')}`;
}
// read_only (cdm.py:565) only says the devices can't be changed in place; details_error (web.py:3333) says why none could be described
// or tested; refused: a change the server refused (CdmError, e.g. UNSAFE_EDIT cdm.py:42), shown as it comes
function devices({ D = DATA.cdm, st = {}, errs = {}, addErr = '', refused = '', overlay = '', tab = 'devices' } = {}) {
  const ro = D.read_only, add = `<label class="btn ${ro ? 'off' : ''}">${ic('plus')}Add Device<input type="file" class="sr" accept=".wvd,.prd" data-cdmadd ${ro ? 'disabled' : ''}></label>`;
  const head = `${backTo('#/services', 'Services', true)}${pageHead('Devices', `${add}<button type="button" class="btn" data-remote="" ${ro ? 'disabled' : ''}>Add Remote</button>`)}`;
  if (!D.folder) return page('services/devices', `${backTo('#/services', 'Services', true)}${pageHead('Devices')}${empty('alert', 'Can’t Read the Devices', esc(D.error), '<button type="button" class="btn primary">Try Again</button>', true)}`);
  if (!D.devices.length && !D.remote.length) return page('services/devices', `${head}${addErr ? banner('bad', 'x', 'Not Added', esc(addErr)) : ''}${empty('chip', 'No Decryption Devices',
    'Add a Widevine .wvd or PlayReady .prd file, or a remote device.')}`, { overlay });
  return page('services/devices', `${head}${ro ? banner('warn', 'bang', 'Read Only', 'DownStream can’t change the devices in downstream.yaml safely: change them there by hand.', '<a class="btn sm" href="#/settings/downloader/yaml">Open</a>') : ''}
    ${D.details_error ? banner('warn', 'bang', 'Not Described or Tested', esc(D.details_error)) : ''}
    ${refused ? banner('bad', 'x', 'Not Saved', esc(refused)) : ''}${addErr ? banner('bad', 'x', 'Not Added', esc(addErr)) : ''}${devBody(D, { st, errs, ro, tab })}`, { overlay });
}
// Narrower than 680 px of main width, a switch shows the devices or what uses them, so neither waits below the other (variant, G11)
function devBody(D, { st, errs, ro, tab }) {
  const list = `<div class="dv-list"><section aria-labelledby="dv-l">${secH('dv-l', 'On This Server', D.devices.length)}<div class="svc-grid one">${D.devices.map(d => deviceCard(d, { st: st[d.name], err: errs[d.name], ro })).join('')}</div></section>
    ${D.remote.length ? `<section aria-labelledby="dv-r">${secH('dv-r', 'Remote', D.remote.length)}<div class="svc-grid one">${D.remote.map(r => remoteCard(r, ro)).join('')}</div></section>` : ''}</div>`;
  const use = `<div class="dv-use"><section aria-labelledby="dv-u">${secH('dv-u', 'In Use')}<div class="group">${routeRows(D, ro)}</div></section></div>`;
  const n = D.devices.length + D.remote.length;
  const seg = `<fieldset class="dv-seg"><legend class="sr">Show</legend><div class="seg">${[['devices', `Devices <span class="n num">${n}</span>`], ['use', 'In Use']].map(([v, l]) =>
    `<label><input type="radio" name="dvtab" value="${v}" data-dvtab ${v === tab ? 'checked' : ''}><span>${l}</span></label>`).join('')}</div></fieldset>`;
  return `${seg}<div class="cols devcols">${list}${use}</div>`;
}
function remoteSheet(r = null, err = '') {
  const kind = r ? r.type : 'decrypt_labs';
  // Save stays off while Host is empty (the prototype turns it on as Host is typed)
  return sheetF('data-remoteform', r ? esc(r.name) : 'Remote Device', `<div class="group">${field('Name', r ? r.name : '', { attrs: 'autocomplete="off" spellcheck="false"' })}
    ${choose('Kind', [['decrypt_labs', 'Decrypt Labs'], ['widevine', 'Widevine, pywidevine serve'], ['playready', 'PlayReady, remote']], kind)}
    ${field('Host', r ? r.host || '' : '', { type: 'url', err, attrs: 'autocomplete="off" spellcheck="false" placeholder="https://" data-host' })}
    ${stored('Secret', r ? r.has_secret : false)}${field('Device Name', r ? r.device_name || '' : '', { attrs: 'autocomplete="off" placeholder="L1"' })}</div>`, { right: 'Save', rightOff: !(r && r.host) });
}
const withCdm = (o, f) => { const keep = DATA.cdm; DATA.cdm = { ...keep, ...o }; try { return f(); } finally { DATA.cdm = keep; } };

/* ---------- Downloader (GET /api/status?full=1, restart, log, maintenance, cache, jobs) ---------- */
// [action, what it acts on, its verb]: each row acts through a pill, as Service Cache's rows do
const MAINT = [['clear-cache', 'Cache and Sign-Ins', 'Clear'], ['clear-temp', 'Temporary Files', 'Clear'], ['refresh-services', 'Service List', 'Refresh'], ['clear-finished', 'Finished Jobs', 'Clear']];
// maint[k]: 'busy', {freed} (serve's freed_bytes), {ok} (serve answered, nothing to count) or {err} (502, no_credentials of serve's error)
const maintNote = (k, m) => !m || m === 'busy' ? '' : m.err ? `<div class="s bad">${esc(m.err)}</div>` : m.freed ? `<div class="s ok-t">Freed ${kb(m.freed)}</div>`
  : `<div class="s ok-t">${k === 'refresh-services' ? 'Reloaded' : 'Cleared'}</div>`;
function downloader({ U = DATA.downloaderFull, log = DATA.downloaderLog, logErr = '', cache = {}, maint = {}, restarting = false, restartErr = '' } = {}) {
  const local = U.mode === 'local', head = `${backTo('#/settings', 'Settings')}${pageHead('Downloader', local
    ? `<button type="button" class="btn" data-restart ${restarting ? 'disabled' : ''}>${restarting ? busyIn('Restarting') : `${ic('retry')}Restart`}</button>` : '')}
    ${restartErr ? banner('bad', 'x', 'Not Restarted', esc(restartErr)) : ''}`;
  if (!U.ok) return shell('settings', `${head}${empty('alert', 'Can’t Reach Downloader', esc(U.error),
    '<button type="button" class="btn primary">Try Again</button>', true)}`);
  // the series may take two lines; its episode code goes under it, so a long name never hides which episode Cancel stops
  const jobs = U.jobs.length ? `<div class="group">${U.jobs.map(j => { const [, name, code] = j.title.match(/^(.*?)\s+(S\d+E\d+)$/) || [, j.title, ''];
    return `<div class="cell lead ujob"><span class="mono sm" aria-hidden="true">${initials(j.service)}</span><div>
    <div class="t clamp2">${esc(name)}</div>${j.status === 'downloading' ? `<div class="bar" role="progressbar" aria-label="${esc(j.title)}" aria-valuenow="${j.progress}" aria-valuemin="0" aria-valuemax="100" style="--p:${j.progress}%"><i></i></div>` : ''}
    <div class="s">${code ? `<span class="num">${code}</span> · ` : ''}${svcName(j.service)} · ${j.status === 'downloading' ? `<span class="num">${j.progress}%</span>` : 'Queued'}</div></div>
    <button type="button" class="icon-btn" data-canceljob="${j.id}" aria-label="Cancel ${esc(j.title)}">${ic('x', 'b')}</button></div>`; }).join('')}</div>`
    : '<div class="group"><div class="cell"><span class="quiet">No Jobs</span></div></div>';
  const mrows = MAINT.map(([k, l, verb]) => `<div class="cell"><div><div>${l}</div>${maintNote(k, maint[k])}</div><span class="trail">
    <button type="button" class="btn sm" data-maint="${k}" aria-label="${verb} ${l}" ${maint[k] === 'busy' ? 'disabled' : ''}>${maint[k] === 'busy' ? busyIn(verb === 'Refresh' ? 'Refreshing' : 'Clearing') : verb}</button></span></div>`).join('');
  const crow = t => { const c = cache[t], e = U.errors[t];
    return `<div class="cell"><div><div>${svcName(t)}</div>${c && c.err ? `<div class="s bad">${esc(c.err)}</div>` : c && c.freed != null ? `<div class="s ok-t">Freed ${kb(c.freed)}</div>`
      : e ? `<div class="s">${plural(e, 'error', 'errors')} since serve started</div>` : ''}</div>
      <span class="trail"><button type="button" class="btn sm" data-cache="${t}" aria-label="Clear the ${svcName(t)} cache" ${c && c.busy ? 'disabled' : ''}>${c && c.busy ? busyIn('Clearing') : 'Clear'}</button></span></div>`; };
  const logBox = logErr ? `<div class="group"><div class="inline-err">${ic('alert')}<span>${esc(logErr)}</span></div><a class="cell go" href="#/settings/downloader/yaml"><span>Open downstream.yaml</span>${ic('chev', 'chev')}</a></div>`
    : `<div class="group"><pre class="log ulog" role="log" aria-label="Downloader log" tabindex="0">${esc(log)}</pre></div>`;
  return shell('settings', `${head}<div class="two flush"><div>
    <div class="group">${restarting ? `<div class="cell">${spinStatus('Restarting Downloader')}</div>` : ''}
      <div class="cell"><span>Version</span><span class="trail"><span class="num">${esc(U.version)}</span>${U.latest ? `<span class="status warn">${esc(U.latest)} Available</span>` : ''}</span></div>
      <div class="cell"><span>Runs</span><span class="trail ell">${local ? 'Local' : `Remote · ${esc(U.address.replace(/^https?:\/\//, ''))}`}</span></div>
      ${local && U.since ? `<div class="cell"><span>Running Since</span><span class="trail num">${when(U.since)}</span></div>` : ''}
      <div class="cell"><span>Services</span><span class="trail num">${U.services}</span></div>
      <a class="cell go" href="#/settings/downloader/yaml"><span>downstream.yaml</span><span class="trail">${ic('chev', 'chev')}</span></a></div>
    <section aria-labelledby="un-j">${secH('un-j', 'Jobs', U.jobs.length)}${jobs}</section>
    <section aria-labelledby="un-m">${secH('un-m', 'Maintenance')}<div class="group">${mrows}</div></section>
    <section aria-labelledby="un-c">${secH('un-c', 'Service Cache')}<div class="group">${USED().map(crow).join('')}</div></section>
  </div><div>
    <section aria-labelledby="un-l">${secH('un-l', 'Log', null, logErr ? '' : '<button type="button" class="btn sm" data-reloadlog>Reload</button>')}${logBox}</section>
    <section aria-labelledby="un-t">${secH('un-t', 'Tools')}<div class="group">${U.tools.map(t => `<div class="cell"><span>${esc(t.name)}</span><span class="trail">${t.installed
      ? `<span class="status ok">${glyph('ok', 'check')}Installed</span>` : t.required ? `<span class="status bad">${glyph('bad', 'x')}Missing</span>` : '<span class="status">Not Installed</span>'}</span></div>`).join('')}</div></section>
    <section aria-labelledby="un-f">${secH('un-f', 'Features')}<div class="group">${U.caps.map(c => `<div class="cell"><div><div>${esc(c.name)}</div>${c.ok ? '' : `<div class="s">${esc(c.why)}</div>`}</div>
      <span class="trail">${c.ok ? `<span class="status ok">${glyph('ok', 'check')}<span class="sr">Available</span></span>` : `<span class="status">${glyph('', 'x')}<span class="sr">Unavailable</span></span>`}</span></div>`).join('')}</div></section>
  </div></div>`);
}
const downloaderLoading = () => shell('settings', `${backTo('#/settings', 'Settings')}${pageHead('Downloader')}<div class="two"><div>${skRows(4)}
  <div class="sec"><h2>Jobs</h2></div>${skRows(2)}</div><div><div class="sec"><h2>Log</h2></div><div class="group sk" style="height:220px"></div></div></div><span class="sr" role="status">Checking Downloader</span>`);

/* ---------- downstream.yaml (POST /api/downloader/config-file/open|version|save, each with the password) ---------- */
// downloader_yaml (web.py:3739): the password goes with every open, version and save (403 Wrong password each time).
// state: saving | invalid | conflict | large (400) | gone (404 version) | saved; restart: the save's restart flag (serve: changed, or the old file was broken)
const YAML_STATE = {
  conflict: ['warn', 'bang', 'Changed Since You Opened It', '<button type="button" class="btn sm" data-reopen>Reopen</button>'],
  large: ['bad', 'x', 'Not Saved', ''],
  gone: ['warn', 'bang', 'Version Not Available', '<button type="button" class="btn sm" data-reopen>Reopen</button>'],
};
function yamlPage({ Y = DATA.yaml, text = null, state = '', msg = '', version = null, caret = [1, 1], overlay = '', locked = false, restart = false } = {}) {
  const shown = text ?? (version ? version.text : Y.text), edited = shown !== Y.text, dirty = edited || !!version, line = (msg.match(/line (\d+)/) || [])[1];
  const local = DATA.downloaderFull.mode === 'local', S_ = YAML_STATE[state];
  const top = state === 'invalid' ? banner('bad', 'x', 'Not Saved', esc(msg), line ? `<button type="button" class="btn sm" data-goline="${line}">Go to Line ${line}</button>` : '')
    : S_ ? banner(S_[0], S_[1], S_[2], esc(msg), S_[3])
    // Restart only when the save says serve: changed, and only where DownStream can restart it (a remote serve restarts where it runs)
    : state === 'saved' ? banner('ok', 'check', `Saved ${fmtTime(NOW)}`, restart && !local ? 'Restart Downloader where it runs to use the new serve: settings.' : '',
      restart && local ? '<button type="button" class="btn sm" data-restart>Restart</button>' : '')
    : version ? banner('', 'clock', `Version of ${when(version.at)}`, 'Save to put it back.', '<button type="button" class="btn sm" data-reopen>Current</button>') : '';
  const vers = `<div class="group" role="group" aria-label="Earlier versions">${Y.versions.map(v => `<button type="button" class="cell lead vrow ${version && version.id === v.id ? 'on' : ''}" data-yver="${v.id}"
    ${version && version.id === v.id ? 'aria-current="true"' : ''}>${ic('clock', 'fold')}<div><div class="t num">${when(v.at)}</div><div class="s">${kb(v.size)}</div></div></button>`).join('')}</div>`;
  const acts = `<button type="button" class="btn yv-btn" data-sheet2="versions" ${locked ? 'disabled' : ''}>Versions</button>
    <button type="button" class="btn primary" data-ysave ${dirty && !locked && state !== 'saving' ? '' : 'disabled'}>${state === 'saving' ? busyIn('Saving') : 'Save'}</button>`;
  const ed = locked ? `<div class="group sk editor-sk" aria-hidden="true"></div>`
    : `<div class="group edwrap"><textarea class="field mt editor" id="yaml-ed" spellcheck="false" autocapitalize="off" autocorrect="off" autocomplete="off" wrap="off"
      aria-label="downstream.yaml" ${state === 'invalid' ? 'aria-invalid="true"' : ''}>${esc(shown)}</textarea>
      <div class="edbar"><span class="mt ell">${esc(Y.path)}</span><span class="num" data-caret aria-live="off">Line ${caret[0]}, Column ${caret[1]}</span>${edited ? '<span class="edited">Edited</span>' : ''}</div></div>`;
  return shell('settings', `${backTo('#/settings/downloader', 'Downloader')}${pageHead('downstream.yaml', acts)}${top}
    <div class="yaml"><div>${ed}</div><aside class="yv-side" aria-labelledby="yv-h"><div class="sec" style="margin-top:0"><h2 id="yv-h">Versions</h2></div>${locked ? skRows(3) : vers}</aside></div>`, { overlay });
}
const yamlLocked = (err = '') => yamlPage({ locked: true, overlay: sheetF('data-yopen', 'downstream.yaml', `<div class="group">${pwOne({ value: err ? 'abcdefghij' : '', err })}</div>
  <div class="stack"><button class="btn primary block lg">Open</button></div>`, { left: 'Cancel' }) });
const yamlVersions = () => yamlPage({ overlay: sheet('Versions', `<div class="group">${DATA.yaml.versions.map(v => `<button type="button" class="cell lead vrow" data-yver="${v.id}">${ic('clock', 'fold')}
  <div><div class="t num">${when(v.at)}</div><div class="s">${kb(v.size)}</div></div></button>`).join('')}</div>`, { left: 'Cancel' }) });

/* ---------- Backups (PUT /api/config, POST /api/backup/offsite, POST /api/backups/download) ---------- */
// Two saves, as the server has them (web.py:3636): Every and Keep with PUT /api/config, no password, nothing sent; where backups go with
// POST /api/backup/offsite, the password, and a backup sent there at once to test it. Fields read the saved settings; another kind starts empty.
// refused: either save's 400 (check_offsite, web.py:1849-1868; NUMBER_SETTINGS) or the stale page's 409, over both forms
function backups({ B = DATA.backupsInfo, kind = SET.backup_remote, refused = '', autoDirty = false, offDirty = false, overlay = '' } = {}) {
  const off = B.offsite, same = kind === SET.backup_remote, s3 = kind === 's3', v = k => same ? SET[k] || '' : '';
  const sent = !SET.backup_remote ? '' : !off.at ? '<span class="status">Nothing Sent Yet</span>'
    : off.ok ? `<span class="status ok">${glyph('ok', 'check')}Sent ${when(off.at)}</span>` : `<span class="status bad">${glyph('bad', 'x')}Failed ${when(off.at)}</span>`;
  const f = (label, k, o = {}) => field(label, v(k), { attrs: `autocomplete="off" spellcheck="false" autocapitalize="off" ${o.attrs || ''}`, type: o.type || 'text' });
  const where = !kind ? '' : s3 ? `${f('Endpoint', 'backup_remote_url', { type: 'url', attrs: 'placeholder="https://"' })}${f('Bucket', 'backup_remote_bucket')}
      ${f('Region', 'backup_remote_region', { attrs: 'placeholder="us-east-1"' })}${f('Access Key', 'backup_remote_user')}${stored('Secret Key', same && SET.backup_remote_secret_set)}`
    : `${f('Folder URL', 'backup_remote_url', { type: 'url', attrs: 'placeholder="https://"' })}${f('User', 'backup_remote_user')}${stored('Password', same && SET.backup_remote_secret_set)}`;
  const failed = SET.backup_remote && off.at && !off.ok ? `<div class="group callout"><div class="inline-err">${ic('alert')}<span>${esc(off.error)}</span></div>
    <button type="button" class="cell go" data-bksend><span>Send a Backup Now</span>${ic('chev', 'chev')}</button></div>` : '';
  const saved = B.saved.length ? `<div class="group">${B.saved.map(b => `<div class="cell"><div><div class="t num">${fmtDate(b.at)} · ${fmtTime(b.at)}</div><div class="s mt bkname">${esc(b.name)}</div></div>
    <span class="trail"><span class="num quiet">${kb(b.size)}</span><button type="button" class="btn sm" data-bkdl="${esc(b.name)}" aria-label="Download the backup of ${fmtDate(b.at)} ${fmtTime(b.at)}">Download</button></span></div>`).join('')}</div>`
    : '<div class="group"><div class="cell"><span class="quiet">No Backups Yet</span></div></div>';
  return shell('settings', `${backTo('#/settings', 'Settings')}${pageHead('Backups')}${notSaved(refused)}<div class="two"><div>
    <form data-settings data-bkauto aria-labelledby="bk-a">${secH('bk-a', 'Automatic')}<div class="group">${num('Every', SET.backup_every_days, 'days', { max: 30, zero: 'Never' })}${num('Keep', SET.backup_keep, 'backups', { min: 1, max: 365 })}</div>
      <div class="formfoot"><button class="btn primary" ${autoDirty ? '' : 'disabled'}>Save</button></div></form>
    <form data-bkoff aria-labelledby="bk-o">${secH('bk-o', 'Offsite', null, sent)}${failed}
      <div class="group">${segField('Send To', 'remote', [['', 'Off'], ['webdav', 'WebDAV'], ['s3', 'S3']], kind)}${where}
      ${kind ? stored('Passphrase', SET.backup_passphrase_set) : ''}</div>
      <div class="formfoot"><button class="btn primary" ${offDirty ? '' : 'disabled'}>${kind ? 'Save and Send' : 'Save'}</button></div></form>
  </div><div>
    <section aria-labelledby="bk-s">${secH('bk-s', 'Saved', B.saved.length)}${saved}</section>
  </div></div>`, { overlay });
}
// What a save changes, read back before the password: on a phone the edited line is usually scrolled away, and a stray key is easy.
// One block from the first changed line to the last (common lines at both ends are left out); long blocks show their first lines.
const DIFF_MAX = 6;
function yamlChanges(before, after) {
  const a = before.split('\n'), b = after.split('\n'); let s = 0, e = 0;
  while (s < a.length && s < b.length && a[s] === b[s]) s++;
  while (e < a.length - s && e < b.length - s && a[a.length - 1 - e] === b[b.length - 1 - e]) e++;
  const was = a.slice(s, a.length - e), now = b.slice(s, b.length - e);
  if (!was.length && !now.length) return '<h3 class="subh">Changes</h3><div class="group"><div class="cell"><span class="quiet">Same as the saved file</span></div></div>';
  const block = (label, lines) => `<div class="cell"><div style="min-width:0"><div class="s">${label}</div><div class="mt diffl">${lines.length
    ? esc(lines.slice(0, DIFF_MAX).join('\n')) : '<span class="quiet">Nothing</span>'}</div>${lines.length > DIFF_MAX ? `<div class="s">and ${plural(lines.length - DIFF_MAX, 'more line', 'more lines')}</div>` : ''}</div></div>`;
  const where = now.length > 1 || was.length > 1 ? `Lines ${s + 1}–${s + Math.max(was.length, now.length)}` : `Line ${s + 1}`;
  return `<h3 class="subh">Changes · ${where}</h3><div class="group">${block('Was', was)}${block('Now', now)}</div>`;
}
const pwSheet2 = (title, action, { err = '', busy = '', changes = '' } = {}) => sheetF('data-pwform', title, `${changes}<div class="group">${pwOne({ value: err || busy ? 'abcdefghij' : '', err })}</div>
  <div class="stack"><button class="btn primary block lg" ${busy ? 'aria-disabled="true"' : ''}>${busy ? busyIn(busy) : action}</button></div>`);

/* ---------- Where to watch, on setting up a series (GET /api/suggest/{tmdb_id}; tmdb_countries via PUT /api/config) ---------- */
// The page lists only links to installed services (installed_links, web.py:2195); section is stream, free or ads. brands: installed
// services a Channel listing names, to find by hand. A failed first lookup is 502 with tmdb_error's text (web.py:979); with a list kept, it stays.
const regionNames = new Intl.DisplayNames(['en'], { type: 'region' });
// Any two-letter code the server takes (web.py:1438) that has a name: every country, not a short list
const REGIONS = (() => { const A = 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', out = [];
  for (const a of A) for (const b of A) { const c = a + b, n = regionNames.of(c); if (n && n !== c && !/^(EU|EZ|UN|QO|XA|XB|ZZ)$/.test(c)) out.push([c, n]); }
  return out.sort((x, y) => x[1].localeCompare(y[1])); })();
const SECTION = { stream: 'Stream', free: 'Free', ads: 'Free With Ads' };
function whereToWatch(s, { state = WW_STATE, W = DATA.suggest } = {}) {
  const region = C.tmdb_countries.map(c => regionNames.of(c)).join(', ');
  const head = secH('ww-h', 'Where to Watch', null, `<button type="button" class="jump" data-sheet2="region" aria-label="Region: ${esc(region)}">${esc(region)}${ic('chev')}</button>`);
  const net = s.network ? `<div class="cell"><span>Network</span><span class="trail">${esc(s.network)}</span></div>` : '';
  const brands = (W.brands || []).map(t => `<div class="cell lead wrow"><span class="mono sm" aria-hidden="true">${initials(t)}</span>
      <div><div class="t">${svcName(t)}</div><div class="s">No link: find the series there</div></div>
      <span class="trail"><button type="button" class="btn sm" data-usewatch="" data-svc="${t}" aria-label="Use ${svcName(t)}">Use</button></span></div>`).join('');
  const rows = state === 'loading' ? `<div class="cell" aria-hidden="true">${skLines([50, 30])}</div><div class="cell" aria-hidden="true">${skLines([40, 26])}</div><span class="sr" role="status">Loading where to watch</span>`
    : state === 'error' ? `<div class="inline-err">${ic('alert')}<span>TMDB answered 503</span></div><button type="button" class="cell go"><span>Try Again</span>${ic('chev', 'chev')}</button>`
    : !W.links.length && !brands ? `<div class="cell"><span class="quiet">No Service in ${esc(region)}</span></div>`
    : W.links.map(l => `<div class="cell lead wrow"><span class="mono sm" aria-hidden="true">${initials(l.service)}</span>
      <div><div class="t">${svcName(l.service)}</div><div class="s">${esc(l.site.replace(/^www\./, ''))} · ${SECTION[l.section] || 'Stream'}</div></div>
      <span class="trail"><button type="button" class="btn sm" data-usewatch="${esc(l.url)}" data-svc="${l.service}" aria-label="Use ${svcName(l.service)}">Use</button></span></div>`).join('') + brands;
  return `<section aria-labelledby="ww-h">${head}<div class="group">${net}${rows}</div></section>`;
}
// Ticks on the leading edge; the chosen countries first; Save off with none chosen (the prototype keeps it so)
const regionSheet = () => { const on = REGIONS.filter(([c]) => C.tmdb_countries.includes(c)), rest = REGIONS.filter(([c]) => !C.tmdb_countries.includes(c));
  const row = ([c, n]) => `<label class="cell lead"><input class="tick" type="checkbox" value="${c}" ${C.tmdb_countries.includes(c) ? 'checked' : ''}><span>${n}</span></label>`;
  return sheet('Region', `<div class="regfind"><input class="field" type="search" aria-label="Find a Country" placeholder="Find a Country" data-regionfind autocomplete="off"></div>
    ${on.length ? `<h3 class="subh" id="rg-on">Chosen</h3><div class="group" role="group" aria-labelledby="rg-on">${on.map(row).join('')}</div>` : ''}
    <h3 class="subh" id="rg-all">All Countries</h3><div class="group" role="group" aria-labelledby="rg-all" data-regions>${rest.map(row).join('')}</div>`,
    { right: 'Save', rightOff: !on.length }); };

/* ---------- The wide sidebar: the tab bar's five, and under Downloads and Services the places a phone reaches from inside them ----------
   Counts only where a call every screen already makes has the number: Series (GET /api/state), Downloads and its badge
   (GET /api/busy, with the audio questions waiting: audio_questions, #459), Services' badge (GET /api/state authentication).
   Catch-Up, Upgrades, Stats and Devices have none: their numbers need calls only their own pages make. */
function sideNav(at, counts = true) {
  const item = ([k, l, i, n = 0, w = 0], kid = false) => `<a href="#/${k}" ${kid ? 'class="kid"' : ''} data-nav="${k}" ${k === at ? 'aria-current="page"' : ''}
    aria-label="${needLabel(l, w)}${!w && n && counts ? `, ${n}` : ''}">${ic(i)}<span class="lb">${l}</span>${w ? badge(w) : n && counts ? `<span class="n num" aria-hidden="true">${n}</span>` : ''}</a>`;
  const kids = (label, list) => `<div class="kids" role="group" aria-label="${label}">${list.map(x => item(x, true)).join('')}</div>`;
  return `<div class="brand"><span class="mark">${ic('mark')}</span>DownStream</div>${item(['series', 'Series', 'series', S.series.length])}${item(['schedule', 'Schedule', 'cal'])}
    ${item(['downloads', 'Downloads', 'down', DATA.busy.running + DATA.busy.queued, dlNeeds()])}
    ${kids('Downloads', [['downloads/catchup', 'Catch-Up', 'catchup'], ['downloads/upgrades', 'Upgrades', 'up'], ['downloads/stats', 'Stats', 'stats']])}
    ${item(['services', 'Services', 'key', 0, needsSignIn()])}${kids('Services', [['services/devices', 'Devices', 'chip']])}${item(['settings', 'Settings', 'gear'])}`;
}

/* ---------- Hooks the base screens call ---------- */
let WW_STATE = '';  // Where to Watch on the set-up screen: '' | loading | error | none
// A phone's way to Devices, as Downloads' rows: at the end of Services in every state (wide, the sidebar holds it). No count:
// Services doesn't load GET /api/cdm.
const svcMore = () => `<nav class="group narrow-only" aria-label="More services" style="margin-top:var(--s7)"><a class="cell go" href="#/services/devices">
  <span>Devices</span><span class="trail">${ic('chev', 'chev')}</span></a></nav>`;
const settingsMore = () => `<section aria-labelledby="set-dl"><div class="sec"><h2 id="set-dl">Downloading</h2></div><div class="group">
  <a class="cell go" href="#/settings/quality"><span>Quality</span><span class="trail"><span class="ell">${esc(SET.quality_ladder || 'Off')}</span>${ic('chev', 'chev')}</span></a>
  <a class="cell go" href="#/settings/audio"><span>Audio</span><span class="trail"><span class="ell">${esc(langList(SET.audio_accept))}</span>${ic('chev', 'chev')}</span></a></div></section>`;
const downloaderRow = () => `<a class="cell go" href="#/settings/downloader"><span>Tools and Log</span><span class="trail">${ic('chev', 'chev')}</span></a>`;
const backupsRow = () => `<a class="cell go" href="#/settings/backups"><span>Automatic Backups</span><span class="trail">${SET.backup_every_days
  ? `Every ${plural(SET.backup_every_days, 'Day', 'Days')}` : 'Off'}${ic('chev', 'chev')}</span></a>`;
const signOutOthersRow = () => '<button type="button" class="cell destructive" data-others>Sign Out Other Devices</button>';
// A confirmation drawn in place for the boards; the prototype opens the real <dialog> (prototype.html confirmBox)
const confirmStatic = (title, body, action, danger = true) => `<div class="scrim"></div><div class="confirm cf-static" role="alertdialog" aria-modal="true" aria-labelledby="cf-t" ${body ? 'aria-describedby="cf-d"' : ''}>
  <h2 id="cf-t">${title}</h2>${body ? `<p id="cf-d">${body}</p>` : ''}<div class="cf-acts"><button type="button" class="btn lg">Cancel</button><button type="button" class="btn lg ${danger ? 'danger' : 'primary'}">${action}</button></div></div>`;
