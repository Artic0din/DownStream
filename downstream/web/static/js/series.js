import { S, api, day, empty, epLine, esc, failed, glyph, ic, img, live, paint, say, state, svc, turn } from 'app';

/* ---------- Words, dates and art ---------- */
export const plural = (n, one, many) => `${n} ${n === 1 ? one : many}`;
export const code = e => `S${String(e.seasonNumber).padStart(2, '0')}E${String(e.episodeNumber).padStart(2, '0')}`;
export const pct = p => `${Math.floor(p || 0)}%`;
export const mini = s => `<span class="thumb mini ${s?.poster ? '' : 'none'}" ${s?.poster ? '' : 'aria-hidden="true"'}>${s?.poster ? img(s.poster) : ic('series')}</span>`;
export function ladderOf(C, u = {}) {
  const name = u.ladder || C.service_defaults[u.service]?.ladder || C.settings.quality_ladder || '';
  return name !== 'off' && C.quality_ladders.some(l => l.name === name) ? name : '';
}
export const pages = u => [u, ...Object.values(u.season_pages || {}).filter(p => p.url).map(p => ({ ...u, service: p.service || u.service }))];
export const progress = c => Number(c.live?.progress) || 0;
export const aired = e => e.airDateUtc && new Date(e.airDateUtc) <= new Date();
export const hm = d => d.toLocaleTimeString('en-AU', { hour: '2-digit', minute: '2-digit', hourCycle: 'h23' });
export const thisYear = d => d.getFullYear() === new Date().getFullYear();
export const weekday = d => `${day(d, { weekday: 'short' })} ${day(d, { day: 'numeric', month: 'short' })}`;
export function release(tvdb, iso) {
  if (!iso) return null;
  const u = S.config.series[tvdb] || {}, own = !!u.release_time || (u.release_day || 0) < 0, d = new Date(iso);
  const date = new Date(d.getFullYear(), d.getMonth(), d.getDate() + (own ? u.release_day || 0 : 0)), time = own ? u.release_time || '00:00' : hm(d);
  const [h, m] = time.split(':').map(Number);
  return { date, time, at: new Date(date.getFullYear(), date.getMonth(), date.getDate(), h || 0, m || 0) };
}
export const upcoming = r => r?.at > new Date();
function soon({ date, time }) {
  const now = new Date(), n = Math.round((date - new Date(now.getFullYear(), now.getMonth(), now.getDate())) / 864e5);
  if (n >= 0 && n <= 6) return `${n === 0 ? 'Today' : n === 1 ? 'Tomorrow' : day(date, { weekday: 'short' })} ${time}`;
  return thisYear(date) ? weekday(date) : day(date);
}
export const nextEp = eps => eps.filter(e => e.seasonNumber > 0 && e.airDateUtc && !aired(e)).sort((a, b) => a.airDateUtc.localeCompare(b.airDateUtc))[0];
export const home = s => s.id != null ? { id: s.id, sonarr: '' } : { id: S.sonarrs_of[s.tvdbId][0].id, sonarr: S.sonarrs_of[s.tvdbId][0].name };
export function episodesOf(s) {
  const { id, sonarr } = home(s);
  const query = new URLSearchParams();
  if (sonarr) query.set('sonarr', sonarr);
  if (Object.keys(S.config.series[s.tvdbId]?.episode_map || {}).length) query.set('tvdb', s.tvdbId);
  return api(`/api/series/${id}/episodes${String(query) ? '?' + query : ''}`);
}
export async function ask(ids, { sonarr = '', retry = false, replace = false, files } = {}) {
  const queued = [];
  let refusal = '', job;
  for (const episodeIds of Array.isArray(ids[0]) ? ids : retry ? ids.map(id => [id]) : [ids]) {
    const error = await api('/api/ui/download', { episodeIds, ...(sonarr ? { sonarr } : {}), ...(retry ? { retry } : {}), ...(replace ? { replace } : {}),
      ...(files && { episodeFileIds: files(episodeIds) }) })
      .then(a => void (job = a?.job_id), e => e);
    if (error) { refusal = error.message; break; }
    queued.push(...episodeIds);
  }
  return { queued, job, refusal, words: [queued.length && `${plural(queued.length, 'episode', 'episodes')} queued`, refusal].filter(Boolean).join('. ') };
}
export const logo = (s, tag, art = true) => `<${tag} class="logo" id="${tag === 'h1' ? 'view-h' : 'ft-h'}">${art && s.clearlogo ? img(s.clearlogo, s.title)
  : `<span class="tt ${[...s.title].length > 24 ? 'long' : ''}">${esc(s.title)}</span>`}</${tag}>`;
const NUMBERING = ['season_map', 'season_offset', 'season_offset_from', 'episode_offset', 'episode_map'];
export const held = (s, u = S.config.series[s.tvdbId]) => !!u?.sonarr_order && (s.order || 'official') !== u.sonarr_order
  && NUMBERING.some(k => u[k] && (typeof u[k] !== 'object' || Object.keys(u[k]).length));
const proper = n => n === n.toUpperCase() ? n : n[0].toLowerCase() + n.slice(1);
export const orderName = (s, t) => s.orders?.[t] ? `${proper(s.orders[t])} order` : t === 'official' ? 'aired order' : `${t} order`;
export const unmonitored = s => s.monitored === false;
export const amb = s => s.fanart || s.poster ? `<div class="amb" aria-hidden="true">${img(s.fanart || s.poster)}</div>` : '';
/* ---------- Drawing ---------- */
const drawn = new WeakMap();
export function fill(el, html) {
  if (!el || drawn.get(el) === html && !el.querySelector('.fnote.bad')) return;
  const focused = el.contains(document.activeElement);
  drawn.set(el, html);
  el.innerHTML = html;
  if (focused) el.querySelector('a, button:not([disabled]), input')?.focus();
}
export const loadFailed = e => failed('Series', e.status === 502 ? 'Can’t Reach Sonarr' : 'Can’t Load Series', e.message);
export const mux = c => String(c.live?.phase || '').startsWith('mux');
export const running = c => !c.waiting && !c.prompt && c.step === 'downloading' && !mux(c);
export const queued = c => c.waiting || c.step === 'queued';
export function liveRuns(fn) {
  let streamed = [], waiting = [], left = [], ids = null, polls = 0, again = 0;
  const tell = () => fn([...streamed, ...waiting.filter(w => !streamed.some(c => c.id === w.id)),
    ...left.filter(w => !streamed.some(c => c.episodeId === w.episodeId && c.instance === w.instance))]);
  const poll = () => {
    const mine = ++polls, more = e => mine === polls && (e || waiting.length || left.length) && (again = setTimeout(poll, 3000));
    clearTimeout(again);
    api('/api/runs?live=1').then(cards => {
      if (mine !== polls) return;
      const now = cards.filter(c => c.waiting);
      left = waiting.filter(w => !now.some(c => c.id === w.id));
      waiting = now;
      tell();
      more();
    }, more);
  };
  const stop = live((cards, queue) => {
    const now = [queue, ...cards.map(c => c.id).sort()].join();
    streamed = cards;
    if (now !== ids) {
      ids = now;
      poll();
    }
    tell();
  });
  if (ids === null) poll();
  return () => { stop(); clearTimeout(again); polls++; };
}

/* ---------- The library ---------- */
function tileState(s, cards) {
  const mine = cards.filter(c => c.tvdbId === s.tvdbId), run = mine.find(running);
  if (mine.some(c => c.prompt)) return { flag: ['warn', 'ask', 'Question'] };
  if (S.health[s.tvdbId]) return { flag: ['bad', 'bang', 'Failing'] };
  if (held(s)) return { flag: ['warn', 'pause', 'Held'] };
  if (unmonitored(s)) return { flag: ['neutral', 'pause', 'Unmonitored'] };
  if (run) return { line: progress(run), sub: `Downloading · ${pct(progress(run))}` };
  if (mine.some(c => !queued(c))) return { line: 100, sub: 'Finishing' };
  if (mine.some(c => c.paused)) return { flag: ['neutral', 'pause', 'Paused'] };
  return mine.length ? { sub: 'Queued' } : {};
}
function tile(s, cards) {
  const u = S.config.series[s.tvdbId], st = u ? tileState(s, cards) : {}, r = release(s.tvdbId, s.nextAiring), n = u && !unmonitored(s) && s.missing;
  const sub = st.sub || (upcoming(r) ? soon(r) : u ? svc(u.service) : s.network || '');
  const name = [s.title, n && plural(n, 'missing episode', 'missing episodes'), st.flag?.[2], sub].filter(Boolean).join(', ');
  return `<a class="tile" href="#/series/${s.tvdbId}">${s.poster ? `<div class="poster" aria-hidden="true">${img(s.poster)}`
    : `<div class="poster type" style="--cw:${String(n || '').length}" aria-hidden="true"><span class="k">${esc([s.network, s.year].filter(Boolean)
    .join(' · '))}</span><span class="pt">${esc(s.title)}</span>`}${n ? `<span class="count">${n}</span>` : ''}
    ${st.flag ? `<span class="flag ${st.flag[0]}">${ic(st.flag[1])}${st.flag[2]}</span>` : ''}
    ${st.line == null ? '' : `<span class="line"><i style="--p:${st.line}%"></i></span>`}</div>
    ${s.poster ? `<div class="name ell" aria-hidden="true">${esc(s.title)}</div>` : ''}<span class="sr">${esc(name)}</span>
    <div class="sub ell" aria-hidden="true">${esc(sub)}</div></a>`;
}
function pick(cards) {
  const of = c => S.config.series[c.tvdbId] && S.series.find(s => s.tvdbId === c.tvdbId);
  const asking = cards.find(c => c.prompt && of(c)), hold = S.series.find(s => held(s));
  if (!asking && hold) return { kind: 'held', s: hold };
  const c = asking || cards.find(c => running(c) && of(c));
  if (c) return { kind: c.prompt ? 'ask' : 'run', s: of(c), c };
  const s = S.series.filter(s => S.config.series[s.tvdbId] && upcoming(release(s.tvdbId, s.nextAiring)))
    .sort((a, b) => a.nextAiring.localeCompare(b.nextAiring))[0];
  return s && { kind: 'next', s };
}
function feature({ kind, s, c }, next) {
  const status = kind === 'ask' ? `<span class="status warn">${glyph('warn', 'ask')}Needs Your Answer</span>`
    : kind === 'held' ? `<span class="status warn">${glyph('warn', 'pause')}New Episodes Held</span>`
    : kind === 'run' ? `<span class="status">${glyph('', 'down')}Downloading · <span class="num">${pct(progress(c))}</span></span>`
    : `<span class="status">${glyph('', 'clock')}New Episode ${esc(soon(release(s.tvdbId, s.nextAiring)))}</span>`;
  const e = next?.tvdb === s.tvdbId && next.e;
  const meta = kind === 'held' ? `Sonarr now numbers it in ${esc(orderName(s, s.order))}`
    : c ? `${epLine(c.sxxeyy, c.title)} · ${esc(svc(c.service))}` : e ? `${epLine(code(e), e.title)} · ${esc(svc(S.config.series[s.tvdbId].service))}` : '';
  return `<section class="stage card feature" aria-labelledby="ft-h"><div class="in">${amb(s)}${s.fanart ? `<div class="band">${img(s.fanart)}</div>` : ''}
    <div class="copy">${status}${logo(s, 'h2', s.fanart)}${meta ? `<div class="meta">${meta}</div>` : ''}
    ${kind === 'run' ? `<div class="bar"><i style="--p:${progress(c)}%"></i></div>` : ''}<div class="acts">
    ${kind === 'ask' ? '<a class="btn primary" href="#/downloads">Answer</a>' : ''}
    ${kind === 'next' && s.missing && !unmonitored(s) ? `<button class="btn" type="button" data-dl-series="${s.tvdbId}">${ic('down')}Download Missing</button>` : ''}
    <a class="btn ${kind === 'ask' ? '' : 'primary'}" href="#/series/${s.tvdbId}">${kind === 'held' ? 'Check Numbering' : 'Open Series'}</a>
    </div></div></div></section>`;
}
const searchBox = cls => `<form class="search ${cls}" role="search">${ic('search')}<input type="search" aria-label="Search Series" placeholder="Search"
  autocomplete="off" spellcheck="false"></form>`;

let nextOf = null, redraw = () => {};

export function render(root) {
  let q = '', cards = [];
  root.innerHTML = `<div class="titlebar"><h1 class="large" id="view-h">Series</h1><div class="tb-acts">
    <a class="jump" href="#not-managed" data-jump hidden></a>${searchBox('wide-only')}<button class="icon-btn narrow-only" type="button"
    data-open aria-label="Search" aria-expanded="false" aria-controls="series-box">${ic('search')}</button></div></div>
    <div id="series-box" class="narrow-only" hidden>${searchBox('')}</div><div data-body><div class="sk feature-sk" aria-hidden="true"></div>
    <div class="sec" aria-hidden="true"><i class="sk"></i></div><div class="grid" aria-hidden="true">${'<div><div class="poster sk"></div><i class="sk"></i></div>'.repeat(9)}</div>
    <span class="sr" role="status">Loading series</span></div>`;
  const body = root.querySelector('[data-body]'), jump = root.querySelector('[data-jump]'), mine = turn;
  const refresh = () => {
    const p = !q && pick(cards);
    if (p?.kind === 'next' && (nextOf?.tvdb !== p.s.tvdbId || nextOf.at !== p.s.nextAiring)) {
      const mine = nextOf = { tvdb: p.s.tvdbId, at: p.s.nextAiring };
      episodesOf(p.s).then(eps => {
        mine.e = nextEp(eps);
        if (nextOf === mine) redraw();
      }, () => {});
    }
    fill(body.querySelector('[data-k="ft"]'), p ? feature(p, nextOf) : '');
    body.querySelectorAll('[data-tvdb]').forEach(el => fill(el, tile(S.series.find(s => s.tvdbId === +el.dataset.tvdb), cards)));
  };
  redraw = refresh;
  const draw = () => {
    const k = q.toLocaleLowerCase(), list = S.series.filter(s => [s.title, ...s.altTitles || []].some(t => t.toLocaleLowerCase().includes(k)));
    const on = list.filter(s => S.config.series[s.tvdbId]), off = list.filter(s => !S.config.series[s.tvdbId]);
    const sec = (id, h, l) => l.length ? `<section aria-labelledby="${id}"><div class="sec"><h2 id="${id}" tabindex="-1">${h}
      <span class="n num" aria-hidden="true">${l.length}</span></h2></div><div class="grid">${l.map(s => `<div data-tvdb="${s.tvdbId}"></div>`).join('')}</div></section>` : '';
    body.innerHTML = !S.series.length ? empty('series', 'No Series in Sonarr', 'Add a series in Sonarr and it appears here.')
      : !list.length ? empty('search', `No Results for “${q}”`, '', '<button class="btn" type="button" data-clear>Clear Search</button>')
      : `<div data-k="ft"></div>${sec('managed', 'Managed', on)}${sec('not-managed', 'Not Managed', off)}`;
    if (S.series.length && !list.length) say(`No Results for “${q}”`);
    jump.hidden = !off.length || !on.length;
    jump.innerHTML = `Not Managed <span class="num">${off.length}</span>${ic('chev')}`;
    refresh();
  };
  root.addEventListener('submit', e => e.preventDefault());
  const search = value => {
    q = value.trim();
    root.querySelectorAll('.search input').forEach(input => { input.value = value; });
    if (S) draw();
  };
  root.addEventListener('input', e => search(e.target.value));
  root.addEventListener('click', e => {
    const t = e.target.closest('[data-open], [data-clear], [data-jump], [data-dl-series]');
    if (t?.dataset.dlSeries) {
      const s = S.series.find(x => x.tvdbId === +t.dataset.dlSeries);
      if (!s) return;
      t.setAttribute('aria-disabled', 'true');
      episodesOf(s).then(eps => {
        const sn = home(s).sonarr, active = new Set(cards.filter(c => (c.instance || '') === sn).map(c => c.episodeId));
        const ids = eps.filter(x => x.seasonNumber > 0 && x.monitored && !x.hasFile && aired(x) && !active.has(x.id)).map(x => x.id);
        return ids.length ? ask(ids, { sonarr: sn }).then(a => say(a.words)) : say('Nothing missing');
      }, err => say(err.message)).finally(() => t.isConnected && t.removeAttribute('aria-disabled'));
      return;
    }
    if (t?.matches('[data-jump]')) {
      e.preventDefault();
      const h = root.querySelector('#not-managed');
      h.scrollIntoView({ block: 'start' });
      h.focus({ preventScroll: true });
    } else if (t?.matches('[data-open]')) {
      const box = root.querySelector('#series-box'), open = box.hidden;
      box.hidden = !open, t.setAttribute('aria-expanded', open);
      if (open) box.querySelector('input').focus();
    } else if (t) {
      search('');
      [...root.querySelectorAll('.search input')].find(input => input.checkVisibility())?.focus();
    }
  });
  const stop = liveRuns(c => {
    cards = c;
    if (S) refresh();
  });
  state().then(() => root.isConnected && draw(), e => mine === turn && paint(root, loadFailed(e)));
  return stop;
}
