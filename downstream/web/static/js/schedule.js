import { afterPaint, S, cache, api, banner, busy, day, empty, epLine, esc, glyph, ic, img, LATE, say, sheet, skeleton, state, time } from 'app';
import { ask } from './profile-preview.js';
import { amb, logo, weekday } from './series.js';
/* ---------- Days ---------- */
// A day's key, YYYY-MM-DD in local time; a key's own moment is UTC midnight, formatted in UTC so offsets never drift
const key = at => day(at, { year: 'numeric', month: '2-digit', day: '2-digit' }).split('/').reverse().join('-');
const date = (k, n = 0) => Date.parse(k) + n * 864e5;
const shift = (k, n = 0) => new Date(date(k, n)).toISOString().slice(0, 10);
const at = e => Date.parse(e.release || e.airDateUtc);  // a managed series' release time (web.py describe_episode), else the airing
const named = k => {
  const n = (date(k) - date(key(Date.now()))) / 864e5;
  return ['Yesterday', 'Today', 'Tomorrow'][n + 1];
};
const UTC = { timeZone: 'UTC' };
const long = k => day(date(k), { ...UTC, weekday: 'long', day: 'numeric', month: 'long' });
const heading = k => named(k) ? `${named(k)} <span class="n">${day(date(k), { ...UTC, day: 'numeric', month: 'short' })}</span>` : long(k);
function span(k) {  // 5–11 Dec, or 29 Dec–4 Jan
  const a = date(k), b = date(k, 6), month = day(a, { ...UTC, month: 'short' });
  return `${day(a, { ...UTC, day: 'numeric' })}${month === day(b, { ...UTC, month: 'short' }) ? '' : ` ${month}`}–${day(b, { ...UTC, day: 'numeric', month: 'short' })}`;
}
/* ---------- Cards and rows ---------- */
const LAZY = 'decoding="async" loading="lazy"';
const EARLY = 14;  // the most days a service has an episode before it airs (sync.py EARLY_DAYS_MAX)
const FINALE = { season: 'Season Finale', series: 'Series Finale', midseason: 'Mid-Season Finale' };  // TVDB's finaleType
const series = e => S?.series.find(s => s.tvdbId === e.tvdbId) || { title: e.series };
const thumb = (s, icon = 'series') => s.fanart ? `<div class="thumb">${img(s.fanart, '', LAZY)}</div>` : `<div class="thumb none">${ic(icon)}</div>`;
const film = m => `<a class="air" href="#/movies/${m.tmdbId}">${thumb(m, 'play')}<div class="atext"><div class="t ell">${esc(m.title)}</div><div class="s">Digital Release</div></div></a>`;
const mark = e => e.hasFile ? ['ok', 'check', 'Downloaded'] : e.waitingImport ? ['warn', 'tray', 'Ready to Import']
  : !e.managed ? ['', '', 'Available to Manage'] : FINALE[e.finale] ? ['', '', FINALE[e.finale]] : null;
function air(e, nets) {
  const s = series(e), m = mark(e), entry = nets?.[s.tmdbId];
  const provs = (entry?.providers || []).slice(0, 2).map(p => p.name).filter(Boolean).join(' · ') || entry?.name || '';
  return `<a class="air ${!e.managed || e.hasFile ? 'dim' : ''}" href="#/series/${e.tvdbId}"><div class="shot">${thumb(s)}
    <span class="time num">${time(at(e))}</span></div><div class="atext"><div class="t ell">${esc(s.title)}</div>
    <div class="s clamp2">${epLine(e.sxxeyy, e.title)}${provs ? ` · ${esc(provs)}` : ''}</div>${m ? `<div class="ast"><span class="status ${m[0]}">${
      m[1] ? glyph(m[0], m[1]) : ''}${m[2]}</span></div>` : ''}</div></a>`;
}
function upNext(e) {
  const s = series(e), k = key(at(e)), t = time(at(e)), tonight = named(k) === 'Today' && +t.slice(0, 2) >= 17;
  return `<section class="stage card feature upnext" aria-labelledby="ft-h"><div class="in">${amb(s)}${s.fanart ? `<div class="band">${img(s.fanart)}</div>` : ''}
    <div class="copy"><span class="status">${glyph('', 'clock')}Up Next · ${tonight ? 'Tonight' : named(k) || long(k)} ${t}</span>
    ${logo(s, 'h2', s.fanart)}<div class="meta">${epLine(e.sxxeyy, e.title)}</div>
    <div class="acts"><a class="btn primary" href="#/series/${e.tvdbId}">Open Series</a></div></div></div></section>`;
}
const lateSonarr = e => e.instance || e.sonarr || (series(e).id == null ? S?.sonarrs_of?.[e.tvdbId]?.[0]?.name || '' : '');
const late = (list, sent) => `<div class="group">${list.length ? list.map(e => {
  const sn = lateSonarr(e), k = `${sn}:${e.episodeId}`;
  return `<div class="cell lead late">
  <a class="late-go" href="${e.run ? `#/downloads/log/${esc(e.run)}` : `#/series/${e.tvdbId}`}">${thumb(series(e))}<div><div class="t clamp2">${esc(e.series)}</div>
  <div class="s clamp2">${epLine(e.sxxeyy, e.title)}</div><div class="s warn">Late since <span class="when">${weekday(at(e))}</span></div></div></a>
  ${e.episodeId ? (sent.has(k) ? '<span class="status">Queued</span>' : `<button class="btn sm" type="button" data-dl="${e.episodeId}" data-sonarr="${esc(sn)}" aria-label="Download ${
    esc(e.series)} ${esc(e.sxxeyy)}">Download</button>`) : ic('chev', 'chev')}</div>`;
}).join('')
  : '<div class="cell"><span class="quiet">Nothing is late</span></div>'}</div>`;
const sync = (when, rows) => `<section class="sync" aria-labelledby="ns-h"><div class="sec"><h2 id="ns-h">Next Sync</h2>${when}</div>${rows}</section>`;
const overdue = n => n ? `<span class="status warn">${glyph('warn', 'bang')}<span class="num">${n} Late</span></span>` : '';

/* ---------- Views ---------- */
const loading = thisWeek => `${thisWeek ? '<div class="sk feature-sk" aria-hidden="true"></div>' : ''}<div class="sched" aria-hidden="true"><div class="days">
  <div class="sec"><i class="sk"></i></div><div class="airs">${'<div class="air"><div class="thumb sk"></div><div><i class="sk"></i><i class="sk"></i></div></div>'
  .repeat(4)}</div></div>${sync('', skeleton(2))}</div><span class="sr" role="status">Loading the schedule</span>`;
const releasesIn = (start, end = shift(start, 7)) => m => m.digitalRelease >= start && m.digitalRelease < end;
function week({ cal, sch, nets }, movies, start, thisWeek, sent) {
  const hidden = S.config.hidden_series, end = shift(start, 7);
  const shown = cal.filter(e => at(e) && key(at(e)) >= start && key(at(e)) < end && !hidden.includes(e.tvdbId)).sort((a, b) => at(a) - at(b));
  const next = thisWeek && shown.find(e => e.managed && !e.hasFile && !e.waitingImport && at(e) > Date.now());
  const days = {};
  for (const m of movies.filter(releasesIn(start, end))) (days[m.digitalRelease] ??= []).push(film(m));
  for (const e of shown) if (e !== next) (days[key(at(e))] ??= []).push(air(e, nets));
  const body = Object.keys(days).sort().map(k => `<section class="day" aria-labelledby="d-${k}"><div class="sec"><h2 id="d-${k}">${heading(k)}</h2></div>
    <div class="airs">${days[k].join('')}</div></section>`).join('')
    || (next ? `<section class="day" aria-labelledby="d-rest"><div class="sec"><h2 id="d-rest">Also This Week</h2></div><div class="group"><div class="cell">
      <span class="quiet">${hidden.length ? 'Nothing else shown' : 'Nothing else airs'}</span></div></div></section>`
    : empty('cal', `Nothing Airs ${thisWeek ? 'This' : 'That'} Week`, '', '<button class="btn" type="button" data-week="1">Later Week</button>'));
  return `${next ? upNext(next) : ''}<div class="sched"><div class="days">${body}</div>
    ${sync(`${overdue(sch.missing.length)}<span class="status">${glyph('', 'sync')}<span class="num">${time(sch.nextSync)}</span></span>`, late(sch.missing, sent))}</div>`;
}

export function render(root) {
  const today = key(Date.now()), sent = new Set();
  let start = today, data = null, movies = [], error = '', asked = 0, saving = Promise.resolve(), last = new Map(), gone = false;
  root.innerHTML = `<div class="titlebar"><h1 class="large" id="view-h" tabindex="-1">Schedule</h1><button class="btn" type="button" data-sheet disabled>
    Hidden Series <span class="num" data-n></span></button></div><div class="weekbar"><div class="pager" role="group" aria-label="Week">
    <button class="icon-btn" type="button" data-week="-1" aria-label="Earlier Week">${ic('back', 'b')}</button><span class="pg num" aria-live="polite" data-span></span>
    <button class="icon-btn" type="button" data-week="1" aria-label="Later Week">${ic('back', 'b fwd')}</button></div>
    <button class="btn sm" type="button" data-week="0">This Week</button></div><div data-body></div>`;
  const body = root.querySelector('[data-body]');
  const tvControls = () => body.querySelectorAll('a:not([href^="#/movies/"]), [data-dl]');
  const draw = (addingMovies = false) => {
    const had = root.contains(document.activeElement);
    const focused = addingMovies && had ? [...tvControls()].indexOf(document.activeElement) : -1;
    root.querySelector('[data-span]').textContent = span(start);
    root.querySelector('[data-week="0"]').hidden = start === today;
    root.querySelectorAll('.pager button').forEach(b => { b.disabled = !!error; });
    if (S) root.querySelector('[data-n]').textContent = S.config.hidden_series.length;
    root.querySelector('[data-sheet]').disabled = !S;
    body.innerHTML = error ? empty('alert', 'Can’t Load the Schedule', error, '<button class="btn primary" type="button" data-again>Try Again</button>', true)
      : data ? week(data, movies, start, start === today, sent) : loading(start === today);
    if (focused >= 0) tvControls()[focused]?.focus();
    else if (had && (!root.contains(document.activeElement) || document.activeElement.disabled)) root.querySelector('h1').focus();
  };
  // The server's days are its own zone's, by airing, and a release is from the day after its airing to EARLY days before
  // it: the week by release is in the airings from two days before it to EARLY and a day after it
  async function load() {
    const mine = ++asked;
    data = cache.week?.start === start && S ? cache.week : null, error = '';
    draw();
    try {
      if (data) await afterPaint();
      if (mine !== asked || gone) return;
      const [cal, sch] = await Promise.all([api(`/api/calendar?start=${shift(start, -2)}&days=${10 + EARLY}`), api('/api/schedule'), S || state()]);
      if (mine === asked && !gone) {
        data = cache.week = { start, cal, sch, nets: data?.nets || {} };
        const ids = [...new Set(cal.map(e => series(e).tmdbId).filter(Boolean))].slice(0, 50);
        if (ids.length) api(`/api/networks?tmdb=${ids.join(',')}`).then(r => {
          if (mine === asked && !gone && data) { data.nets = r || {}; draw(true); }
        }).catch(() => {});
      }
    } catch (e) {
      if (mine !== asked || gone) return;
      say(error = e.message);  // the heading that takes the focus is the screen's own
    }
    if (mine === asked && !gone) draw(true);
  }
  function hide(input) {
    const tvdbId = +input.dataset.tvdb, hidden = !input.checked, mine = (last.get(tvdbId) || 0) + 1;
    last.set(tvdbId, mine);
    input.form.querySelector('#sheet-err')?.remove();
    saving = saving.then(async () => {
      const error = await api('/api/hidden', { tvdbId, hidden }).then(list => { S.config.hidden_series = list; }, e => e);
      if (gone) return;
      if (!error && data) draw();
      if (mine !== last.get(tvdbId)) return;  // a later save of this switch has its say
      const now = document.querySelector(`dialog.sheet input[data-tvdb="${tvdbId}"]`), form = now?.form;
      if (now) now.checked = !S.config.hidden_series.includes(tvdbId);
      form?.querySelector('#sheet-err')?.remove();
      if (error && form?.closest('dialog').open) form.insertAdjacentHTML('beforeend', `<p class="fnote bad" id="sheet-err" role="alert">${ic('alert')}${esc(error.message)}</p>`);
      else if (error) say(error.message);
    });
  }
  function shown() {
    const list = [...S.series].sort((a, b) => a.title.localeCompare(b.title)), hidden = S.config.hidden_series;
    const d = sheet('Shown in Schedule', `<div class="group">${list.map(s => `<label class="cell lead"><span class="thumb mini ${s.poster ? '' : 'none'}"
      aria-hidden="true">${s.poster ? img(s.poster, '', LAZY) : ic('series')}</span><span class="ell">${esc(s.title)}</span>
      <input class="switch" type="checkbox" role="switch" data-tvdb="${s.tvdbId}" ${hidden.includes(s.tvdbId) ? '' : 'checked'}></label>`).join('')}</div>`,
    { action: 'Done', cancel: '' });
    d.querySelector('form').addEventListener('change', e => hide(e.target));
  }
  root.addEventListener('click', e => {
    const b = e.target.closest('button');
    if (b?.dataset.week) {
      start = b.dataset.week === '0' ? today : shift(start, 7 * b.dataset.week);
      load();
      if (b.hidden || !b.isConnected) root.querySelector('[data-week="1"]').focus();  // This Week or the empty week's own, gone once pressed
    }
    if (b?.hasAttribute('data-again')) load();
    if (b?.hasAttribute('data-sheet')) shown();
    if (b?.dataset.dl) {
      const id = +b.dataset.dl, sn = b.dataset.sonarr || '';
      busy(b, 'Downloading', async () => {
        const res = await ask([id], sn ? { sonarr: sn } : {});
        if (gone) return LATE;
        if (res.queued.length) sent.add(`${sn}:${id}`), draw();
        say(res.words);
        return LATE;
      });
    }
  });
  load();
  const films = () => api('/api/movies');
  (data ? afterPaint().then(films) : films()).then(a => {
    movies = a.movies.filter(m => m.digitalRelease);
    if (!gone && data && movies.some(releasesIn(start))) draw(true);
  }, e => { if (!gone) body.insertAdjacentHTML('beforebegin', banner('bad', 'bang', 'Can’t Load Movie Releases', esc(e.message))); });
  return () => { gone = true; };
}
