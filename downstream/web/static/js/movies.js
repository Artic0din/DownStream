// Radarr's movies (#132): the shelf, and one movie: the services that have it, best first, and its download (#273). Params: tmdb, for one movie.
import { S, cache, api, banner, busy, day, empty, esc, failed, ic, img, language, LATE, live, paint, registerResetHook, say, skeleton, state, svc, turn, values, when } from 'app';
import { fullFile, qualityName, serviceLogo, serviceLogos } from './availability.js';

import { decisionView } from './profile-preview.js';
const STATUS = { missing: 'Missing', downloading: 'Downloading', imported: 'On Disk' };
const word = m => m.why && m.status === 'missing' ? 'Failed' : STATUS[m.status];
const display = h => h.display_service || h.service;
const upgrade = hit => hit?.decision?.comparison?.upgrade;
const suggestion = search => search?.matches.find(h => h.ladder_fit && upgrade(h));
const best = m => m.status !== 'downloading' && (suggestion(m.search) || m.search?.matches.find(h => h.ladder_fit));
const noRadarr = () => `<div class="titlebar"><h1 class="large" id="view-h">Movies</h1></div>${empty('play', 'Radarr Isn’t Set Up', '',
  '<a class="btn primary" href="#/settings/connections">Set Up Radarr</a>')}`;
const cantLoad = e => failed('Movies', e.status === 502 ? 'Can’t Reach Radarr' : 'Can’t Load Movies', e.message);
const ended = queue => queue.split('~')[1] || '';  // the imports ended, after the stream's mark of its queue (#257)
const movieIds = (cards, tmdb = '') => cards
  .filter(c => c.tvdbId == null && c.episodeId == null
    && (!tmdb || !c.childId || c.childId === `tmdb-${tmdb}` || c.childId.endsWith(`:tmdb-${tmdb}`)))
  .map(c => c.id).sort().join();

/* ---------- The shelf ---------- */

function tile(m) {
  const hit = best(m), sub = [upgrade(hit) ? 'Upgrade available' : word(m), hit && svc(display(hit)), hit?.height && `${hit.height}p`].filter(Boolean).join(' · ');
  return `<a class="tile" href="#/movies/${m.tmdbId}">${m.poster ? `<div class="poster" aria-hidden="true">${img(m.poster)}`
    : `<div class="poster type" data-hue="${Math.abs((Number(m.tmdbId) || 0) * 47) % 18}" aria-hidden="true"><span class="k">${esc(m.year || '')}</span><span class="pt">${esc(m.title)}</span>`}
    ${word(m) === 'Failed' ? `<span class="flag bad">${ic('bang')}Failed</span>` : ''}</div>${m.poster ? `<div class="name ell" aria-hidden="true">${esc(m.title)}</div>` : ''}
    <span class="sr">${esc([m.title, m.year, sub].filter(Boolean).join(', '))}</span><div class="sub ell" aria-hidden="true">${esc(sub)}</div></a>`;
}
function shelf(root) {
  const savedShelf = cache.shelf || { query: '', status: '', scroll: 0 };
  let movies = null, asked = 0, seen = null, last = 0;  // seen: the imports ended as /api/movies answered; last: as the stream has them
  root.innerHTML = `<div class="titlebar"><h1 class="large" id="view-h">Movies</h1></div><div class="fbar"><form class="search" role="search">${ic('search')}
    <input type="search" aria-label="Search Movies" placeholder="Search" autocomplete="off" spellcheck="false"></form><select class="btn sm" data-f aria-label="Show">
    ${Object.entries({ '': 'All', ...STATUS }).map(([k, l]) => `<option value="${k}">${l}</option>`).join('')}</select></div><div data-body>${skeleton(3)}</div>`;
  const body = root.querySelector('[data-body]'), mine = turn, sc = root.closest('.scroll');
  const search = root.querySelector('input'), show = root.querySelector('select');
  search.value = savedShelf.query, show.value = savedShelf.status;
  const draw = () => {
    const q = search.value.trim(), status = show.value;
    const k = q.toLocaleLowerCase(), shown = movies.filter(m => m.title.toLocaleLowerCase().includes(k) && (!status || m.status === status));
    body.innerHTML = !movies.length ? empty('play', 'No Movies in Radarr', 'Add a movie in Radarr and it appears here.')
      : !shown.length ? empty('search', q ? `No Results for “${q}”` : 'No Matching Movies', '', '<button class="btn" type="button" data-clear>Clear</button>')
      : `<div class="grid">${shown.map(tile).join('')}</div>`;
  };
  const load = (snapshot = null) => {
    const now = ++asked;
    (snapshot ? Promise.resolve(snapshot) : api('/api/movies')).then(a => {
      if (now !== asked || !root.isConnected) return;
      cache.movies = a;
      if (!a.radarr) return paint(root, noRadarr());
      const first = seen === null, heading = !movies && root.querySelector('h1:focus');
      const href = heading ? savedShelf.href : body.querySelector('a:focus')?.hash;
      if (!snapshot) seen = a.ended;
      const same = movies && JSON.stringify(movies) === JSON.stringify(a.movies);
      movies = a.movies;
      if (!same) draw();
      if (heading) sc.scrollTop = savedShelf.scroll;
      const link = href && body.querySelector(`a[href="${href}"]`);
      if (link) link.focus({ preventScroll: !heading });
      else if (href || (heading && heading.getBoundingClientRect().bottom <= 0)) {
        const style = getComputedStyle(sc), start = parseFloat(style.scrollPaddingTop), end = innerHeight - parseFloat(style.scrollPaddingBottom);
        let visible, partial;
        const target = [search, ...body.querySelectorAll('a')].find(el => {
          const { top, bottom } = el.getBoundingClientRect();
          if (top < innerHeight && bottom > 0) partial ??= el;
          if (top >= 0 && bottom <= innerHeight) visible ??= el;
          return visible === search || (top >= start && bottom <= end);
        });
        (target || visible || partial || search).focus({ preventScroll: true });
      }
      if (snapshot) return load();
      if (first && last > seen) seen = last, load();  // an import that ended as /api/movies answered, told by the stream first (#257)
    }, e => now === asked && mine === turn && !movies && paint(root, cantLoad(e)));  // a refresh that fails keeps what shows
  };
  root.addEventListener('submit', e => e.preventDefault());
  root.addEventListener('input', () => { if (movies) draw(); });
  root.addEventListener('click', e => {
    if (!e.target.closest('[data-clear]')) return;
    search.value = show.value = '';
    draw();
    search.focus();
  });
  let ids = null;  // the movie runs' ids: a download that starts or ends changes where a movie stands, as does an import that ends
  const stop = live((cards, queue) => { const now = movieIds(cards), more = (last = +ended(queue)) !== (seen ?? last);
    if (more || ids !== null && now !== ids) { if (more) seen = last; load(); } ids = now; });
  load(cache.movies?.radarr ? cache.movies : null);
  return () => {
    const opened = body.querySelector(`a[href="${CSS.escape(location.hash)}"]`);
    cache.shelf = { query: search.value, status: show.value, scroll: sc.scrollTop, href: opened?.hash };
    stop();
  };
}

/* ---------- One movie ---------- */
const stands = m => JSON.stringify([m.status, m.why, m.waiting, m.search?.searched_at, m.inCinemas, m.digitalRelease, m.physicalRelease, m.file]);
const spoken = (label, codes) => codes.length ? `${label}: ${codes.slice(0, 4).map(language).join(', ')}${codes.length > 4 ? ` +${codes.length - 4}` : ''}` : '';
function available({ search, status, waiting }, verb = status === 'imported' ? 'Redownload' : 'Download') {
  if (!search) return '';
  const recommended = status === 'imported' ? suggestion(search) : search.matches.find(h => h.ladder_fit);
  const label = h => upgrade(h) ? 'Upgrade' : verb;
  const n = search.searched.length, rows = search.matches.map((h, i) => `<div class="cell lead" role="listitem">${serviceLogo(display(h))}<div><div class="t">${esc(svc(display(h)))}</div>${
    h.quality ? `<div class="s">${esc(qualityName(h.quality))}</div>` : ''}${h.track_error ? `<div class="s bad">${esc(h.track_error)}</div>`
    : h.decision ? decisionView(h.decision, h === recommended) : h.step_label
      ? `<div class="s"><span class="qpill">Step ${esc(h.ladder_step)}: ${esc(qualityName(h.step_label))}</span></div>` : ''}${
    [spoken('Audio', h.audio), spoken('Subtitles', h.subtitles)].filter(Boolean).map(l => `<div class="s">${esc(l)}</div>`).join('')}</div><button class="btn sm"
    type="button" data-get="${i}" aria-label="${label(h)} from ${esc(svc(display(h)))}"
    ${status !== 'downloading' && !waiting && h.ladder_fit ? '' : 'disabled'}>${label(h)}</button></div>`).join('');
  return `<section data-found aria-labelledby="mv-found"><div class="sec"><h2 id="mv-found">Available On</h2></div>${rows ? `<div class="group" role="list">${rows}</div>`
    : n ? empty('search', 'Not Found on Configured Services', '')
    : empty('key', 'No Services to Search', '', '<a class="btn primary" href="#/services">Connect a Service</a>')}${
    n ? `<p class="fnote">Searched ${esc(n)} service${n === 1 ? '' : 's'} · ${esc(when(search.searched_at * 1000))}</p>` : ''}${
    search.failures.map(f => `<p class="fnote bad">${ic('alert')}<span>${esc(svc(f.service))}: ${esc(f.reason)}</span></p>`).join('')}</section>`;
}
function movie(root, m, u = m.setup) {  // u: the preferences shown, what was typed when the movie is drawn again
  const at = turn, imported = m.status === 'imported', top = best(m), retry = m.status !== 'downloading' && m.waiting;
  const disk = fullFile(m.file);
  root.dataset.was = stands(m), root.dataset.prefs = JSON.stringify(m.setup);
  const ladders = [['', 'Default'], ['off', 'Off'], ...(S?.config?.quality_ladders || []).map(l => [l.name, l.name])];
  const act = (attr, cls, icon, label) => `<button class="btn ${cls}" type="button" ${attr}>${ic(icon)}${label}</button>`;
  const search = m.search ? `<button class="icon-btn" type="button" data-search aria-label="Search Again" title="Search Again">${ic('search')}</button>`
    : act('data-search', 'primary', 'search', 'Search Services');
  paint(root, `<div class="navrow wide-only"><a class="back" href="#/movies">${ic('back')}Movies</a></div>
    <section class="stage hero" aria-labelledby="view-h"><div class="in">${m.fanart ? `<div class="art">${img(m.fanart)}</div>` : ''}
    <a class="icon-btn glass backbtn narrow-only" href="#/movies" aria-label="Back to Movies">${ic('back')}</a><div class="copy">
    <h1 class="logo" id="view-h"><span class="tt ${[...m.title].length > 24 ? 'long' : ''}">${esc(m.title)}</span></h1>
    <div class="meta">${[m.year, !(imported && disk) && word(m)].filter(Boolean).map(esc).join('<span aria-hidden="true">·</span>')}</div>
    ${m.overview ? `<p class="over clamp3">${esc(m.overview)}</p>` : ''}<div class="acts">${m.status === 'downloading' ? '<a class="btn" href="#/downloads">Open Downloads</a>'
    : retry ? act('data-dl', 'primary', 'retry', 'Retry Import') : top ? act('data-dl', 'primary', 'down',
      upgrade(top) ? 'Upgrade' : imported ? 'Redownload Best' : 'Download Best') + search : search}
    ${serviceLogos(m.search?.matches.map(display) || [])}</div></div></div></section>
    ${m.why ? banner('bad', 'bang', m.waiting ? 'Last Import Failed' : 'Last Download Failed', esc(m.why)) : ''}
    ${disk ? `<p class="sec qmeta"><strong>On disk</strong> · ${esc(disk)}</p>` : ''}${available(m)}
    <section aria-labelledby="mv-dates"><div class="sec"><h2 id="mv-dates">Release Dates</h2></div><div class="group">${[
      ['Theatrical', m.inCinemas], ['Digital', m.digitalRelease], ['Physical', m.physicalRelease]
    ].map(([label, date]) => `<div class="cell"><span>${label}</span>
      <span class="trail num">${date ? day(date, { timeZone: 'UTC', dateStyle: 'medium' }) : 'Unknown'}</span></div>`).join('')}</div></section>
    <form data-setup novalidate><div class="sec"><h2 id="mv-setup">Preferences</h2></div><div class="group" role="group" aria-labelledby="mv-setup">
    <div class="fcell"><label for="mv-ladder">Quality</label><select class="field" id="mv-ladder" name="ladder">${
    ladders.map(([v, l]) => `<option value="${esc(v)}" ${v === (u.ladder || '') ? 'selected' : ''}>${esc(l)}</option>`).join('')}</select></div></div>
    <div class="stack"><button class="btn primary block lg">Save</button></div></form>`);
  const form = root.querySelector('form'), refuse = (where, message) => {
    root.querySelector('[data-err]')?.remove();
    (root.querySelector(where) || root.querySelector('.hero'))?.insertAdjacentHTML('afterend', `<p class="fnote bad" data-err role="alert">${ic('alert')}${esc(message)}</p>`);
    return LATE;
  };
  // asks the server, then draws the movie as it stands now; refused, says why after `where`
  const ask = (button, doing, where, url, body, done, method, keep = true) => busy(button, doing, async () => {
    let answer;
    try { answer = await api(url, body, method); } catch (error) { return refuse(where, error.message); }
    say(done(answer));
    open(root, m.tmdbId, false, at, keep);
  });
  const get = (button, where, hit) => ask(button, retry ? 'Importing' : 'Downloading', where, `/api/movies/${m.tmdbId}/download`,
    { ...(hit ? { service: hit.service, title: hit.title, ...(hit.catalog && { catalog: hit.catalog }),
      profile_stamp: hit.decision?.stamp, movieFileId: hit.decision?.movieFileId, ...(upgrade(hit) && { profile_upgrade: true }) }
      : imported && { retry: true }), ...(imported && { replace: true }) },
    () => `${m.title} ${retry ? 'handed to Radarr' : 'queued'}`);
  form.addEventListener('submit', e => {
    e.preventDefault();
    const button = form.querySelector('.primary');
    ask(button, 'Saving', '[data-setup] .stack', `/api/movies/${m.tmdbId}`, values(form), () => 'Saved', 'PUT', false);
  });
  root.querySelector('.hero').addEventListener('click', e => {
    const button = e.target.closest('button');
    if (button?.matches('[data-dl]')) get(button, '.hero', retry ? null : top);
    if (button?.matches('[data-search]')) ask(button, 'Searching', '.hero', `/api/movies/${m.tmdbId}/search`, {}, ({ matches: { length } }) =>
      length ? `Found on ${length} service${length === 1 ? '' : 's'}` : 'Not found');
  });
  root.querySelector('[data-found]')?.addEventListener('click', e => {
    const button = e.target.closest('[data-get]');
    if (button) get(button, '[data-found] .group', m.search.matches[button.dataset.get]);
  });
}
let asked = 0, seen = null, last = 0;  // seen: the imports ended as /api/movies answered; last: as the stream has them
registerResetHook(() => { asked = 0; seen = null; last = 0; });
function open(root, tmdb, again, mine = turn, keep = again) {  // mine: the screen's turn, not the one its Save or Download ends in; keep: what is typed
  const now = mine === turn ? ++asked : -1;
  return Promise.all([api('/api/movies'), S ? Promise.resolve() : state().catch(() => {})]).then(([a]) => {
    if (mine !== turn || now !== asked || !root.isConnected) return;
    cache.movies = a;
    const m = a.movies.find(x => x.tmdbId === +tmdb), form = root.querySelector('[data-setup]'), first = seen === null;
    seen = a.ended;
    const hold = typeof keep === 'function' ? keep() : keep;
    if (again && m && root.dataset.was === stands(m) && (hold || root.dataset.prefs === JSON.stringify(m.setup))) { if (first && last > seen) open(root, tmdb, true); return; }
    !a.radarr ? paint(root, noRadarr()) : m ? movie(root, m, hold && form ? values(form) : m.setup)
      : paint(root, failed('Movies', 'Can’t Find This Movie', 'Radarr doesn’t list it any more.'));
    if (first && last > seen) seen = last, open(root, tmdb, true);  // an import that ended as /api/movies answered, told by the stream first (#257)
  }, e => mine === turn && now === asked && !again && paint(root, cantLoad(e)));  // a refresh that fails keeps what shows
}

export function render(root, { tmdb }) {
  if (!tmdb) return shelf(root);
  const m = cache.movies?.radarr && cache.movies.movies.find(x => x.tmdbId === +tmdb);
  if (m) movie(root, m);
  else root.innerHTML = `<h1 class="sr" id="view-h">Movies</h1><div class="sk feature-sk" aria-hidden="true"></div>${skeleton(3)}`;
  let ids = seen = null, dirty = false;
  if (m) root.addEventListener('input', () => { dirty = true; }, { capture: true, once: true });
  last = 0;
  open(root, tmdb, !!m, turn, () => dirty || !!root.querySelector('form:focus-within'));
  // that, or an import that ends after /api/movies answered: the movie shown as it stands now, without leaving (#257)
  return live((cards, queue) => { const now = movieIds(cards, tmdb), more = (last = +ended(queue)) !== (seen ?? last);
    if (more || ids !== null && now !== ids) { if (more) seen = last; open(root, tmdb, true); } ids = now; });
}
