// Series (#451): every Sonarr series, managed and not, with what each is doing. detail.js draws one of them;
// the words, dates and art the two share are here.
import { api, empty, esc, failed, glyph, ic, live } from 'app';

export let S = null;  // /api/state as last loaded: a series' screen draws from it at once while a fresh one loads
export const state = () => api('/api/state').then(answer => { S = answer; });

/* ---------- Words, dates and art ---------- */
export const plural = (n, one, many) => `${n} ${n === 1 ? one : many}`;
export const code = e => `S${String(e.seasonNumber).padStart(2, '0')}E${String(e.episodeNumber).padStart(2, '0')}`;
export const pct = p => `${Math.floor(p || 0)}%`;  // floor: 99.6% is not done
export const svc = tag => S.service_names[tag] || tag;
export const aired = e => e.airDateUtc && new Date(e.airDateUtc) <= new Date();
export const img = (src, alt = '') => src ? `<img src="${esc(src)}" alt="${esc(alt)}">` : '';
export const day = (d, o) => d.toLocaleDateString('en-AU', o);
const hm = d => d.toLocaleTimeString('en-AU', { hour: '2-digit', minute: '2-digit', hourCycle: 'h23' });
export const thisYear = d => d.getFullYear() === new Date().getFullYear();
export const weekday = d => `${day(d, { weekday: 'short' })} ${day(d, { day: 'numeric', month: 'short' })}`;
export const clock = iso => new Date(iso).toDateString() === new Date().toDateString() && hm(new Date(iso));
// When an episode airing at iso reaches the service: a managed series' release_time on its airing day plus release_day
// (sync.py release_slot), else Sonarr's airing. shortcut: ignores broadcast and release_gap, which move it further.
export function release(tvdb, iso) {
  if (!iso) return null;
  const u = S.config.series[tvdb] || {}, own = !!u.release_time || (u.release_day || 0) < 0, d = new Date(iso);
  return { date: new Date(d.getFullYear(), d.getMonth(), d.getDate() + (own ? u.release_day || 0 : 0)), time: own ? u.release_time || '00:00' : hm(d) };
}
function soon({ date, time }) {
  const now = new Date(), n = Math.round((date - new Date(now.getFullYear(), now.getMonth(), now.getDate())) / 864e5);
  if (!thisYear(date)) return day(date, { day: 'numeric', month: 'short', year: 'numeric' });
  return n > 6 ? weekday(date) : `${n < 1 ? 'Today' : n === 1 ? 'Tomorrow' : day(date, { weekday: 'short' })} ${time}`;
}
export const epLine = (sxxeyy, title) => [sxxeyy, title && title !== 'TBA' ? title : ''].filter(Boolean).map(esc).join(' · ');
export const logo = (s, tag) => `<${tag} class="logo" id="${tag === 'h1' ? 'view-h' : 'ft-h'}">${s.clearlogo ? img(s.clearlogo, s.title)
  : `<span class="tt ${[...s.title].length > 24 ? 'long' : ''}">${esc(s.title)}</span>`}</${tag}>`;
export const amb = s => s.fanart || s.poster ? `<div class="amb" aria-hidden="true">${img(s.fanart || s.poster)}</div>` : '';

/* ---------- Drawing ---------- */
const drawn = new WeakMap();  // each slot's markup: a live change redraws only the slots it changed, keeping focus in them
export function fill(el, html) {
  if (!el || drawn.get(el) === html) return;
  const focused = el.contains(document.activeElement);
  drawn.set(el, html);
  el.innerHTML = html;
  if (focused) el.querySelector('a, button:not([disabled]), input')?.focus();
}
// A whole view drawn again: focus stays on its heading when the heading had it
export function paint(root, html) {
  const focused = document.activeElement?.matches('main h1');
  root.innerHTML = html;
  const h = root.querySelector('h1');
  if (focused && h) h.tabIndex = -1, h.focus({ preventScroll: true });
}
export const loadFailed = e => failed('Series', e.status === 502 ? 'Can’t Reach Sonarr' : 'Can’t Load Series', e.message);
export const mux = c => String(c.live?.phase || '').startsWith('mux');
export const running = c => !c.waiting && !c.prompt && c.step === 'downloading' && !mux(c);

/* ---------- The library ---------- */
function tileState(s, cards) {
  const mine = cards.filter(c => c.tvdbId === s.tvdbId), run = mine.find(running);
  if (mine.some(c => c.prompt)) return { flag: ['warn', 'ask', 'Question'] };
  if (S.health[s.tvdbId]) return { flag: ['bad', 'bang', 'Failing'] };
  if (run) return { line: run.live.progress, sub: `Downloading · ${pct(run.live.progress)}` };
  if (mine.some(c => !c.waiting)) return { line: 100, sub: 'Finishing' };
  if (mine.some(c => c.paused)) return { flag: ['neutral', 'pause', 'Paused'] };
  return mine.length ? { sub: 'Queued' } : {};
}
// Its status shows once: a flag on the poster, or the line under it; else when its next episode comes, or where from
function tile(s, cards) {
  const u = S.config.series[s.tvdbId], st = u ? tileState(s, cards) : {}, r = release(s.tvdbId, s.nextAiring), n = u && s.missing;
  const sub = st.sub || (r ? soon(r) : u ? svc(u.service) : s.network || '');
  const more = [n && plural(n, 'missing episode', 'missing episodes'), st.flag?.[2]].filter(Boolean).map(t => `, ${t}`).join('');
  return `<a class="tile" href="#/series/${s.tvdbId}">${s.poster ? `<div class="poster">${img(s.poster)}`
    : `<div class="poster type" style="--cw:${String(n || '').length}"><span class="k" aria-hidden="true">${esc([s.network, s.year].filter(Boolean)
    .join(' · '))}</span><span class="pt">${esc(s.title)}</span>`}${n ? `<span class="count" aria-hidden="true">${n}</span>` : ''}
    ${st.flag ? `<span class="flag ${st.flag[0]}" aria-hidden="true">${ic(st.flag[1])}${st.flag[2]}</span>` : ''}
    ${st.line == null ? '' : `<span class="line" aria-hidden="true"><i style="--p:${st.line}%"></i></span>`}</div>
    ${s.poster ? `<div class="name ell">${esc(s.title)}</div>` : ''}<span class="sr">${more}, </span><div class="sub ell">${esc(sub)}</div></a>`;
}
// The feature: a question waiting, else a download running, else the next episode to come, of a managed series
function pick(cards) {
  const of = c => S.config.series[c.tvdbId] && S.series.find(s => s.tvdbId === c.tvdbId);
  const c = cards.find(c => c.prompt && of(c)) || cards.find(c => running(c) && of(c));
  if (c) return { kind: c.prompt ? 'ask' : 'run', s: of(c), c };
  const now = new Date().toISOString();
  const s = S.series.filter(s => S.config.series[s.tvdbId] && s.nextAiring > now).sort((a, b) => a.nextAiring.localeCompare(b.nextAiring))[0];
  return s && { kind: 'next', s };
}
function feature({ kind, s, c }, next) {
  const status = kind === 'ask' ? `<span class="status warn">${glyph('warn', 'ask')}Needs Your Answer</span>`
    : kind === 'run' ? `<span class="status">${glyph('', 'down')}Downloading · <span class="num">${pct(c.live.progress)}</span></span>`
    : `<span class="status">${glyph('', 'clock')}New Episode ${soon(release(s.tvdbId, s.nextAiring))}</span>`;
  const e = next?.tvdb === s.tvdbId && next.e;
  const meta = c ? `${epLine(c.sxxeyy, c.title)} · ${esc(svc(c.service))}` : e ? `${epLine(code(e), e.title)} · ${esc(svc(S.config.series[s.tvdbId].service))}` : '';
  return `<section class="stage card feature" aria-labelledby="ft-h"><div class="in">${amb(s)}${s.fanart ? `<div class="band">${img(s.fanart)}</div>` : ''}
    <div class="copy">${status}${logo(s, 'h2')}${meta ? `<div class="meta">${meta}</div>` : ''}
    ${kind === 'run' ? `<div class="bar"><i style="--p:${c.live.progress}%"></i></div>` : ''}<div class="acts">
    ${kind === 'ask' ? '<a class="btn primary" href="#/downloads">Answer</a>' : ''}
    <a class="btn ${kind === 'ask' ? '' : 'primary'}" href="#/series/${s.tvdbId}">Open Series</a></div></div></div></section>`;
}
const searchBox = cls => `<form class="search ${cls}" role="search">${ic('search')}<input type="search" aria-label="Search Series" placeholder="Search"
  autocomplete="off" spellcheck="false"></form>`;

export function render(root) {
  let q = '', cards = [], next = null;
  root.innerHTML = `<div class="titlebar"><h1 class="large" id="view-h">Series</h1><div class="tb-acts">
    <a class="jump" href="#not-managed" data-jump hidden></a>${searchBox('wide-only')}<button class="icon-btn narrow-only" type="button"
    data-open aria-label="Search" aria-expanded="false" aria-controls="series-box">${ic('search')}</button></div></div>
    <div id="series-box" class="narrow-only" hidden>${searchBox('')}</div><div data-body><div class="sk feature-sk" aria-hidden="true"></div>
    <div class="sec" aria-hidden="true"><i class="sk"></i></div><div class="grid" aria-hidden="true">${'<div><div class="poster sk"></div><i class="sk"></i></div>'.repeat(9)}</div>
    <span class="sr" role="status">Loading series</span></div>`;
  const body = root.querySelector('[data-body]'), jump = root.querySelector('[data-jump]');
  const refresh = () => {
    const p = !q && pick(cards);
    if (p?.kind === 'next' && next?.tvdb !== p.s.tvdbId) {
      next = { tvdb: p.s.tvdbId };  // its next episode is not on the series: asked once, and the feature reads well without it
      api(`/api/series/${p.s.id}/episodes`).then(eps => { next.e = eps.find(e => e.airDateUtc && !aired(e)); refresh(); }, () => {});
    }
    fill(body.querySelector('[data-k="ft"]'), p ? feature(p, next) : '');
    body.querySelectorAll('[data-tvdb]').forEach(el => fill(el, tile(S.series.find(s => s.tvdbId === +el.dataset.tvdb), cards)));
  };
  const draw = () => {
    const k = q.toLocaleLowerCase(), list = S.series.filter(s => s.title.toLocaleLowerCase().includes(k));
    const on = list.filter(s => S.config.series[s.tvdbId]), off = list.filter(s => !S.config.series[s.tvdbId]);
    const sec = (id, h, l) => l.length ? `<section aria-labelledby="${id}"><div class="sec"><h2 id="${id}" tabindex="-1">${h}
      <span class="n num" aria-hidden="true">${l.length}</span></h2></div><div class="grid">${l.map(s => `<div data-tvdb="${s.tvdbId}"></div>`).join('')}</div></section>` : '';
    body.innerHTML = !S.series.length ? empty('series', 'No Series in Sonarr', 'Add a series in Sonarr and it appears here.')
      : !list.length ? empty('search', `No Results for “${q}”`, '', '<button class="btn" type="button" data-clear>Clear Search</button>')
      : `<div data-k="ft"></div>${sec('managed', 'Managed', on)}${sec('not-managed', 'Not Managed', off)}`;
    jump.hidden = !off.length || !on.length;
    jump.innerHTML = `Not Managed <span class="num">${off.length}</span>${ic('chev')}`;
    refresh();
  };
  root.addEventListener('submit', e => e.preventDefault());
  const search = value => {  // the wide box and the phone's, one search
    q = value.trim();
    root.querySelectorAll('.search input').forEach(input => { input.value = value; });
    if (S) draw();
  };
  root.addEventListener('input', e => search(e.target.value));
  root.addEventListener('click', e => {
    const t = e.target.closest('[data-open], [data-clear], [data-jump]');
    if (t?.matches('[data-jump]')) {
      e.preventDefault();  // a place on this page, not a route
      const h = root.querySelector('#not-managed');
      h.scrollIntoView({ block: 'start' });
      h.focus({ preventScroll: true });
    } else if (t?.matches('[data-open]')) {
      const box = root.querySelector('#series-box'), open = box.hidden;
      box.hidden = !open, t.setAttribute('aria-expanded', open);
      if (open) box.querySelector('input').focus();
    } else if (t) {
      search('');
      [...root.querySelectorAll('.search input')].find(input => input.checkVisibility())?.focus();  // where Clear Search was
    }
  });
  const stop = live(c => { cards = c; if (S) refresh(); });
  state().then(() => root.isConnected && draw(), e => paint(root, loadFailed(e)));
  return stop;
}
