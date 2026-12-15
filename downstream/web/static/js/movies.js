// Radarr's movies (#132): the shelf, and one movie's setup and download. Params: tmdb, for one movie.
import { S, api, banner, busy, empty, esc, failed, field, ic, img, LATE, live, paint, say, skeleton, state, svc, turn, values } from 'app';

const STATUS = { missing: 'Missing', downloading: 'Downloading', imported: 'On Disk', held: 'Held' };
const word = m => m.why && m.status === 'missing' ? 'Failed' : STATUS[m.status];
const noRadarr = () => `<div class="titlebar"><h1 class="large" id="view-h">Movies</h1></div>${empty('play', 'Radarr Isn’t Set Up', '',
  '<a class="btn primary" href="#/settings/connections">Set Up Radarr</a>')}`;
const cantLoad = e => failed('Movies', e.status === 502 ? 'Can’t Reach Radarr' : 'Can’t Load Movies', e.message);
const ended = queue => queue.split('~')[1] || '';  // the imports ended, after the stream's mark of its queue (#257)

/* ---------- The shelf ---------- */
function tile(m) {
  const flag = m.status === 'held' ? ['warn', 'pause'] : word(m) === 'Failed' ? ['bad', 'bang'] : null;
  const sub = [word(m), m.setup.service && svc(m.setup.service)].filter(Boolean).join(' · ');
  return `<a class="tile" href="#/movies/${m.tmdbId}">${m.poster ? `<div class="poster" aria-hidden="true">${img(m.poster)}`
    : `<div class="poster type" style="--hue:${m.tmdbId * 47}" aria-hidden="true"><span class="k">${esc(m.year || '')}</span><span class="pt">${esc(m.title)}</span>`}
    ${flag ? `<span class="flag ${flag[0]}">${ic(flag[1])}${word(m)}</span>` : ''}</div>${m.poster ? `<div class="name ell" aria-hidden="true">${esc(m.title)}</div>` : ''}
    <span class="sr">${esc([m.title, m.year, sub].filter(Boolean).join(', '))}</span><div class="sub ell" aria-hidden="true">${esc(sub)}</div></a>`;
}
function shelf(root) {
  let q = '', status = '', movies = null, asked = 0, seen = null, last = 0;  // seen: the imports ended as /api/movies answered; last: as the stream has them
  root.innerHTML = `<div class="titlebar"><h1 class="large" id="view-h">Movies</h1></div><div class="fbar"><form class="search" role="search">${ic('search')}
    <input type="search" aria-label="Search Movies" placeholder="Search" autocomplete="off" spellcheck="false"></form><select class="btn sm" data-f aria-label="Show">
    ${Object.entries({ '': 'All', ...STATUS }).map(([k, l]) => `<option value="${k}">${l}</option>`).join('')}</select></div><div data-body>${skeleton(3)}</div>`;
  const body = root.querySelector('[data-body]'), mine = turn;
  const draw = () => {
    const k = q.toLocaleLowerCase(), shown = movies.filter(m => m.title.toLocaleLowerCase().includes(k) && (!status || m.status === status));
    const sec = (id, h, l) => l.length ? `<section aria-labelledby="${id}"><div class="sec"><h2 id="${id}">${h} <span class="n num" aria-hidden="true">${l.length}</span>
      </h2></div><div class="grid">${l.map(tile).join('')}</div></section>` : '';
    body.innerHTML = !movies.length ? empty('play', 'No Movies in Radarr', 'Add a movie in Radarr and it appears here.')
      : !shown.length ? empty('search', q ? `No Results for “${q}”` : 'No Matching Movies', '', '<button class="btn" type="button" data-clear>Clear</button>')
      : sec('managed', 'Managed', shown.filter(m => m.setup.service)) + sec('not-managed', 'Available to Manage', shown.filter(m => !m.setup.service));
  };
  const load = () => {
    const now = ++asked;
    api('/api/movies').then(a => {
      if (now !== asked || !root.isConnected) return;
      if (!a.radarr) return paint(root, noRadarr());
      const first = seen === null;
      seen = a.ended, movies = a.movies;
      draw();
      if (first && last > seen) seen = last, load();  // an import that ended as /api/movies answered, told by the stream first (#257)
    }, e => now === asked && mine === turn && !movies && paint(root, cantLoad(e)));  // a refresh that fails keeps what shows
  };
  root.addEventListener('submit', e => e.preventDefault());
  root.addEventListener('input', e => {
    e.target.type === 'search' ? q = e.target.value.trim() : status = e.target.value;
    if (movies) draw();
  });
  root.addEventListener('click', e => {
    if (!e.target.closest('[data-clear]')) return;
    q = status = '';
    root.querySelector('input').value = root.querySelector('select').value = '';
    draw();
    root.querySelector('input').focus();
  });
  let ids = null;  // the runs' ids: a download that starts or ends changes where a movie stands, as does an import that ends
  const stop = live((cards, queue) => { const now = cards.map(c => c.id).join(), more = (last = +ended(queue)) !== (seen ?? last);
    if (more || ids !== null && now !== ids) { if (more) seen = last; load(); } ids = now; });
  load();
  return stop;
}

/* ---------- One movie ---------- */
const qualText = q => [q?.video, q?.audio].filter(Boolean).join(' · ');
const qualPill = (m, q, checking = false) => {
  const t = qualText(q);
  return t ? `<span class="qpill">${esc(svc(m.setup.service))}: ${esc(t)}</span>` : checking ? '<span class="qpill muted">Checking quality…</span>' : '';
};
function movie(root, m, u = m.setup, probed = { gen: 0, entries: new Map() }) {  // u: the setup shown, what was typed when an import's end draws it again
  const can = ['missing', 'held'].includes(m.status) && m.setup.service, retry = !!m.why, at = turn;
  const qKey = `${m.tmdbId}|${m.setup.service || ''}|${m.setup.title || ''}`, entry = probed.entries.get(qKey);
  const knownQ = m.quality || entry?.value, pending = Boolean(!knownQ && entry?.pending);
  const needProbe = Boolean(m.setup.service && !knownQ && m.status !== 'imported' && !entry);
  root.dataset.was = m.status + m.why;
  root.dataset.qkey = qKey;
  const myGen = probed.gen;
  const svcs = [['', 'None'], ...[...new Set([...(S?.services || []), u.service].filter(Boolean))].sort().map(t => [t, svc(t)])];
  const ladders = [['', 'Same as Service'], ['off', 'Off'], ...(S?.config?.quality_ladders || []).map(l => [l.name, l.name])];
  const sel = (name, label, choices) => `<div class="fcell"><label for="mv-${name}">${label}</label><select class="field" id="mv-${name}" name="${name}">${
    choices.map(([v, l]) => `<option value="${esc(v)}" ${v === (u[name] || '') ? 'selected' : ''}>${esc(l)}</option>`).join('')}</select></div>`;
  const tog = (name, label) => `<label class="cell"><span>${label}</span><input class="switch" type="checkbox" role="switch" name="${name}" ${u[name] ? 'checked' : ''}></label>`;
  const langs = name => [u[name] || []].flat().join(', ');  // a language alone in YAML (audio: en) is a list of one
  paint(root, `<div class="navrow wide-only"><a class="back" href="#/movies">${ic('back')}Movies</a></div>
    <section class="stage hero" aria-labelledby="view-h"><div class="in">${m.fanart ? `<div class="art">${img(m.fanart)}</div>` : ''}
    <a class="icon-btn glass backbtn narrow-only" href="#/movies" aria-label="Back to Movies">${ic('back')}</a><div class="copy">
    <h1 class="logo" id="view-h"><span class="tt ${[...m.title].length > 24 ? 'long' : ''}">${esc(m.title)}</span></h1>
    <div class="meta">${[m.year, word(m)].filter(Boolean).map(esc).join('<span aria-hidden="true">·</span>')}</div>
    ${m.overview ? `<p class="over clamp3">${esc(m.overview)}</p>` : ''}${m.setup.service ? `<div class="mq" data-mq>${qualPill(m, knownQ, needProbe || pending)}</div>` : ''}
    <div class="acts">${can ? `<button class="btn primary" type="button" data-dl>${
    ic(retry ? 'retry' : 'down')}${retry ? 'Retry' : 'Download'}</button>` : ''}${m.status === 'downloading' ? '<a class="btn" href="#/downloads">Open Downloads</a>' : ''}
    </div></div></div></section>${m.why ? banner('bad', 'bang', 'Last Download Failed', esc(m.why)) : ''}
    <form data-setup novalidate><div class="sec"><h2 id="mv-setup">Setup</h2></div><div class="group" role="group" aria-labelledby="mv-setup">
    ${sel('service', 'Service', svcs)}${field('title', 'Movie URL', { value: u.title || '', type: 'url', attrs: 'autocapitalize="off" spellcheck="false"' })}
    ${sel('ladder', 'Quality', ladders)}${field('audio', 'Audio Languages', { value: langs('audio'), attrs: 'placeholder="en, fr"' })}
    ${field('subtitles', 'Subtitle Languages', { value: langs('subtitles'), attrs: 'placeholder="en"' })}${tog('hold', 'Hold')}${tog('skip', 'Skip')}</div>
    <div class="stack"><button class="btn primary block lg">Save</button></div></form>`);
  if (needProbe) {
    probed.entries.set(qKey, { pending: true, value: null });
    api(`/api/movies/${m.tmdbId}/quality`, {}).then(q => {
      if (myGen === probed.gen) probed.entries.set(qKey, { pending: false, value: q });
      if (at !== turn || myGen !== probed.gen || root.dataset.qkey !== qKey || !root.isConnected) return;
      const slot = root.querySelector('[data-mq]');
      if (slot) slot.innerHTML = qualPill(m, q);
    }, () => {
      if (myGen === probed.gen) probed.entries.set(qKey, { pending: false, value: null });
      if (at !== turn || myGen !== probed.gen || root.dataset.qkey !== qKey || !root.isConnected) return;
      const slot = root.querySelector('[data-mq]');
      if (slot) slot.innerHTML = '';
    });
  }
  const form = root.querySelector('form'), refuse = (after, message) => {
    root.querySelector('[data-err]')?.remove();
    after.insertAdjacentHTML('afterend', `<p class="fnote bad" data-err role="alert">${ic('alert')}${esc(message)}</p>`);
    return LATE;
  };
  form.addEventListener('submit', e => {
    e.preventDefault();
    const button = form.querySelector('.primary'), v = values(form);
    busy(button, 'Saving', async () => {
      try {
        m.setup = await api(`/api/movies/${m.tmdbId}`, { ...v, hold: form.hold.checked, skip: form.skip.checked }, 'PUT');
      } catch (error) { return refuse(button.parentElement, error.message); }
      say('Saved');
      probed.gen++;
      probed.entries.clear();
      open(root, m.tmdbId, false, at, probed);
    });
  });
  root.querySelector('[data-dl]')?.addEventListener('click', e => busy(e.currentTarget, 'Downloading', async () => {
    try { await api(`/api/movies/${m.tmdbId}/download`, {}); } catch (error) { return refuse(root.querySelector('.hero'), error.message); }
    say(`${m.title} queued`);
    open(root, m.tmdbId, false, at, probed);
  }));
}
let asked = 0, seen = null, last = 0;  // seen: the imports ended as /api/movies answered; last: as the stream has them
function open(root, tmdb, again, mine = turn, probed = { gen: 0, entries: new Map() }) {  // mine: the screen's turn, not the one its Save or Download ends in
  const now = mine === turn ? ++asked : -1;
  return Promise.all([api('/api/movies'), state().catch(() => {})]).then(([a]) => {
    if (mine !== turn || now !== asked || !root.isConnected) return;
    const m = a.movies.find(x => x.tmdbId === +tmdb), form = root.querySelector('[data-setup]'), first = seen === null;
    seen = a.ended;
    if (again && m && root.dataset.was === m.status + m.why) return;  // another movie's import: nothing here changed
    const typed = again && form && { ...values(form), hold: form.hold.checked, skip: form.skip.checked };
    !a.radarr ? paint(root, noRadarr()) : m ? movie(root, m, typed || m.setup, probed)
      : paint(root, failed('Movies', 'Can’t Find This Movie', 'Radarr doesn’t list it any more.'));
    if (first && last > seen) seen = last, open(root, tmdb, true, mine, probed);  // an import that ended as /api/movies answered, told by the stream first (#257)
  }, e => mine === turn && now === asked && !again && paint(root, cantLoad(e)));  // a refresh that fails keeps what shows
}

export function render(root, { tmdb }) {
  if (!tmdb) return shelf(root);
  root.innerHTML = `<h1 class="sr" id="view-h">Movies</h1><div class="sk feature-sk" aria-hidden="true"></div>${skeleton(3)}`;
  const probed = { gen: 0, entries: new Map() };
  let ids = seen = null;  // ids: the runs', as the shelf has them: a download that starts, ends or fails changes where it stands (#259)
  open(root, tmdb, false, turn, probed);
  // that, or an import that ends after /api/movies answered: the movie shown as it stands now, without leaving (#257)
  return live((cards, queue) => { const now = cards.map(c => c.id).join(), more = (last = +ended(queue)) !== (seen ?? last);
    if (more || ids !== null && now !== ids) { if (more) seen = last; open(root, tmdb, true, turn, probed); } ids = now; });
}
