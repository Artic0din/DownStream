// One series (#451): its detail, its set-up (all a series not managed shows) and its episodes. Params: tvdb, and view
// 'setup' or 'episodes'.
import { S, api, busy, confirmed, day, empty, epLine, esc, failed, field, glyph, ic, img, LATE, paint, save, say, sheet, skeleton, state, svc,
  turn, unmark, when } from 'app';
import { aired, amb, ask, code, episodesOf, fill, held, home, ladderOf, liveRuns, loadFailed, logo, mux, nextEp, orderName, pages, pct, plural, progress,
  queued, release, running, thisYear, unmonitored, weekday } from './series.js';

const later = r => `${weekday(r.date)}${thisYear(r.date) ? '' : ` ${r.date.getFullYear()}`} · ${esc(r.time)}`;
// What the service lists, from a check's titles ({key: "S01E02"}, and the season of a page of its own): "Seasons 1–3 · 24 episodes"
function listed(titles) {
  const n = [...new Set(titles.map(t => t.page ?? +t.key.match(/^S(\d+)/)[1]))].sort((a, b) => a - b), last = n.at(-1);
  const seasons = n.length < 2 ? n.map(x => `Season ${x}`) : n.every((x, i) => !i || x === n[i - 1] + 1) ? `Seasons ${n[0]}–${last}`
    : `Seasons ${n.slice(0, -1).join(', ')} and ${last}`;
  return [seasons, plural(titles.length, 'episode', 'episodes')].filter(String).join(' · ');
}
// The server's words for what was refused, under what refused it; the next try takes them back first
const unoops = after => after.parentElement.querySelector(':scope > .fnote.bad')?.remove();
function oops(after, message, from) {
  unoops(after);
  after.insertAdjacentHTML('afterend', `<p class="fnote bad">${ic('alert')}${esc(message)}</p>`);
  say(message, from);
}
const skEps = (n, pick = '') => `<div class="eps" aria-hidden="true">${Array.from({ length: n }, (_, i) => `<div class="ep">${pick}<div class="thumb sk"></div>
  <div><i class="sk" style="width:${70 - i * 9}%"></i><i class="sk" style="width:42%"></i></div><span></span></div>`).join('')}</div>
  <span class="sr" role="status">Loading episodes</span>`;
const skHead = '<div class="sec" aria-hidden="true"><i class="sk"></i></div>';  // a heading still loading

/* ---------- Its hero, and what each view shares ---------- */
function hero(s, acts, back = ['#/series', 'Series']) {
  const meta = [esc(s.year), s.certification && `<span class="cert">${esc(s.certification)}</span>`, esc((s.genres || []).slice(0, 2).join(', ')),
    s.seasonCount && plural(s.seasonCount, 'Season', 'Seasons')].filter(Boolean).join('<span aria-hidden="true">·</span>');
  return `<div class="navrow wide-only"><a class="back" href="${back[0]}">${ic('back')}${esc(back[1])}</a></div>
    <section class="stage hero" aria-labelledby="view-h"><div class="in">${amb(s)}${s.fanart ? `<div class="art">${img(s.fanart)}<div class="veil"></div></div>` : ''}
    <a class="icon-btn glass backbtn narrow-only" href="${back[0]}" aria-label="Back to ${esc(back[1])}">${ic('back')}</a><div class="copy">${logo(s, 'h1')}
    <div class="meta">${meta}</div>${s.overview ? `<p class="over clamp3" id="over">${esc(s.overview)}</p>
    <button class="more" type="button" aria-expanded="false" aria-controls="over">More</button>` : ''}
    ${acts == null ? '' : `<div class="acts" data-k="acts">${acts}</div>`}</div></div></section>`;
}
// More shows only while the overview is cut short; it opens it in place
function more(root) {
  const p = root.querySelector('.over'), button = root.querySelector('.more');
  if (p?.scrollHeight <= p?.clientHeight) button.remove();
  button?.addEventListener('click', () => { p.classList.remove('clamp3'); p.tabIndex = -1; button.remove(); p.focus(); });
}
const still = (e, s) => e.still ? `<div class="thumb">${img(e.still)}</div>` : s.fanart ? `<div class="thumb alt">${img(s.fanart)}</div>`
  : `<div class="thumb none" aria-hidden="true">${ic('series')}</div>`;
const epMeta = e => `${code(e)}${e.airDateUtc ? ` · ${day(e.airDateUtc)}` : ''}${e.runtime ? `<span class="wide-only"> · ${esc(e.runtime)} min</span>` : ''}`;
// A download going on for an episode, or sent from this screen: what its row says instead of offering it
function trail(e, cards, sent) {
  const c = cards.find(c => c.episodeId === e.id);
  if (c?.prompt) return `<span class="status warn">${glyph('warn', 'ask')}Needs your answer</span>`;
  if (c && running(c)) return `<span class="num">${pct(progress(c))}</span>
    <span class="ring" style="--p:${progress(c)}" role="img" aria-label="Downloading ${pct(progress(c))}"></span>`;
  if (c) return `<span class="status">${queued(c) ? c.paused ? 'Paused' : 'Queued' : mux(c) ? 'Muxing' : 'Finishing'}</span>`;
  return sent.has(e.id) ? '<span class="status">Queued</span>' : '';
}
// The runs of the series in the Sonarr its episodes come from (episode ids are each Sonarr's own). Each run that ends may
// have filed an episode: its list is read again (ended); fn redraws the rest
function follow(watch, s, sent, fn) {
  const { sonarr } = home(s);
  let cards = [];
  watch(all => {
    const c = all.filter(card => (card.instance || '') === sonarr);
    const ended = cards.some(o => !o.waiting && o.tvdbId === s.tvdbId && !c.some(n => n.id === o.id));
    c.forEach(card => sent.delete(card.episodeId));  // shown by its card from now on
    fn(cards = c, ended);
  });
}
// asks: [ids, options] in turn (Episodes: the missing, then the upgrades replacing their files); a refusal stops the rest
const download = (asks, button, sent, done) => busy(button, 'Downloading', async () => {
  const at = button.closest('.acts, .titlebar, .ep') || button, root = button.closest('main'), queued = [];
  let refusal = '';
  unoops(at);
  for (const [ids, options] of asks.filter(([ids]) => ids.length)) {
    const a = await ask(ids, options);
    queued.push(...a.queued), refusal = a.refusal;
    if (refusal) break;
  }
  if (!root.isConnected) return LATE;  // left since: nothing to draw or say (its button may be redrawn while it is shown)
  if (refusal) oops(at, refusal, root);
  queued.forEach(id => sent.add(id));
  if (queued.length) { say([`${plural(queued.length, 'episode', 'episodes')} queued`, refusal].filter(Boolean).join('. '), root); done(); }
  return LATE;
});
// A series' upgrades (GET /api/upgrades?tvdb=: its finds, and whether a check covered it) and the check going on (GET
// /api/upgrades scan, which only the whole list gives); fn draws them. Read again every 1.5 s while a check runs, and after a
// read that failed during one. The scan first: a check marks itself ended only once its finds are written (web.py scan_upgrades_in)
function upgradesOf(root, s, fn) {
  const q = home(s).sonarr ? `sonarr=${encodeURIComponent(home(s).sonarr)}` : '';
  let asked = 0, timer = 0, running = false;
  const read = () => {
    const mine = ++asked;
    clearTimeout(timer);
    return api(`/api/upgrades${q && `?${q}`}`).then(all => api(`/api/upgrades?tvdb=${s.tvdbId}${q && `&${q}`}`).then(U => [U, all])).then(([U, all]) => {
      if (mine !== asked || !root.isConnected) return;
      fn(U, all);
      if ((running = all.scan.running)) timer = setTimeout(read, 1500);
    }, () => { if (running && mine === asked && root.isConnected) timer = setTimeout(read, 1500); });  // else nothing drawn of them
  };
  return read;
}
// No ladder, as the server finds it (web.py upgrade_candidates): upgrades off for the series, or no ladder for it nor a season
// on a page of its own, by its own, its service's, then Settings'; in another Sonarr, its ladder first, and none chosen: no check
function noLadder(s, u) {
  const { sonarr } = home(s), o = sonarr && S.config.settings.sonarrs?.find(x => x.name === sonarr);
  if (o && !o.quality_ladder) return true;  // sync.py unset_ladder: a check is refused
  const own = o && o.quality_ladder !== 'series' ? { ladder: o.quality_ladder } : {};  // sync.py instance_config
  return !!u.skip_upgrades || !pages(u).some(p => ladderOf(S.config, { ...p, ...own }));
}
let recheck = 0;  // a series saved from set-up after a check: its Detail checks it once, as now numbered
// A save, then where it leads, unless the screen was left meanwhile; refused, the server's words under what was pressed
const saved = (button, tvdb, edits, words, to, check = false) => busy(button, 'Saving', async () => {
  unoops(button.parentElement);
  const config = await save(S.config, `series:${tvdb}`, edits).catch(e => e);
  if (config instanceof Error) {
    oops(button.parentElement, config.message);
    return LATE;
  }
  S.config = config;
  say(words);
  if (!button.isConnected) return LATE;
  recheck = check ? tvdb : 0;
  if (location.hash === to) dispatchEvent(new HashChangeEvent('hashchange'));  // set up from its own address: drawn again
  else location.hash = to;
});

/* ---------- What holds its downloads (#498) ---------- */
// The numbering a person keeps, as Set-Up says it
function numbering(u) {
  const name = esc(svc(u.service)), moved = (what, n) => +n ? [`${what} moved by ${+n > 0 ? '+' : ''}${+n}`] : [];
  const hand = Object.keys(u.episode_map || {}).length;
  return [...Object.entries(u.season_map || {}).map(([a, b]) => `Sonarr season ${esc(a)} is season ${esc(b)} on ${name}`),
    ...moved('Seasons', u.season_offset).map(m => u.season_offset_from > 1 ? `${m} from season ${esc(u.season_offset_from)}` : m),
    ...moved('Episodes', u.episode_offset),
    ...hand ? [plural(hand, 'episode placed by hand', 'episodes placed by hand')] : []].join(' · ');
}
const holdOf = (s, u) => (held(s, u) ? `<div class="group"><div class="banner">${glyph('warn lg', 'pause')}<div><div class="t">New Episodes Held</div>
  <div class="s">Sonarr now numbers ${esc(s.title)} in ${esc(orderName(s, s.order))}. Its numbering was set for ${esc(orderName(s, u.sonarr_order))}.</div></div>
  <span></span></div><div class="cell"><div><div class="t">Numbering</div><div class="s">${numbering(u)}</div></div></div>
  <button class="cell go" type="button" data-keep>Keep Numbering</button><a class="cell go" href="#/series/${s.tvdbId}/setup"><span>Set Up Numbering</span>
  ${ic('chev', 'chev')}</a></div>` : '') + (unmonitored(s) ? `<div class="group"><div class="banner">${glyph('lg', 'pause')}<div><div class="t">Not Monitored in Sonarr</div>
  <div class="s">No episode of it downloads by itself until Sonarr monitors it.</div></div><span></span></div>${sonarrPage(s)}</div>` : '');  // both, when both hold it
// Its page in the Sonarr its episodes come from: /series/<slug> (web.py series_entry)
function sonarrPage(s) {
  const { sonarr } = home(s), o = S.config.settings;  // the main one's address in a browser first; the others have only one
  const url = sonarr ? o.sonarrs?.find(x => x.name === sonarr)?.url : o.sonarr_public_url || o.sonarr_url;
  return url && s.titleSlug ? `<a class="cell go" href="${esc(url.replace(/\/+$/, ''))}/series/${esc(s.titleSlug)}" target="_blank" rel="noreferrer">
    <span>Open in Sonarr</span>${ic('chev', 'chev')}</a>` : '';
}
// A remote server's login question (web.py check_remote_logins, in GET /api/inbox) while a search or check waits on it: drawn
// in slot and answered there (POST /api/remote-logins/<login>/input). Only the services listed: an older question left open (a
// restart forgets which were told) is another's. Asked every 2 s; the call returned, or the screen left, stops it.
function remoteAsks(slot, s, services, waiting) {
  let timer = 0, sent = '', on = true, shown = null;  // shown, sent: inbox items; asked again after an answer, a new item
  const card = a => `<section class="stage card ask" aria-labelledby="rq-${esc(a.login)}">${amb(s)}${s.fanart ? `<div class="band">${img(s.fanart)}</div>` : ''}
    <div class="copy"><div class="who">${glyph('warn', 'ask')}Needs Your Answer</div><div class="ttl"><b>${esc(svc(a.service))}</b>${a.remote
    ? ` · Remote server ${esc(a.remote)}` : ''}</div><h2 class="q ${[...a.text].length > 90 ? 'long' : ''}" id="rq-${esc(a.login)}">${esc(a.text)}</h2>
    ${sent === shown?.id ? `<div class="wait" role="status"><span class="spin" aria-hidden="true"></span>${waiting}</div>`
    : `<form data-remote="${esc(a.login)}" novalidate><input class="field" name="answer" aria-labelledby="rq-${esc(a.login)}" autocomplete="one-time-code"
    ${/\b\d+-digit\b/i.test(a.text) ? 'inputmode="numeric"' : ''}><button class="btn primary">Send</button></form>`}</div></section>`;
  const read = () => api('/api/inbox').then(box => {
    if (!slot.isConnected) on = false;
    if (!on) return;
    const open = box.items.filter(i => i.action?.kind === 'input' && i.action.id?.startsWith('rl-') && !i.action.done);
    // its own service's question first; one whose service it can't name only when none is: maybe ours
    const item = open.find(i => services.includes(i.action.service)) || open.find(i => !S.services.includes(i.action.service));
    if (item && item.id !== shown?.id && item.id !== sent) say(item.action.text);
    fill(slot, (shown = item) ? card(item.action) : '');
  }, () => {}).finally(() => { if (on) timer = setTimeout(read, 2000); });
  const submit = e => {
    const form = e.target.closest('[data-remote]');
    if (!form) return;
    e.preventDefault();
    const login = form.dataset.remote, answer = form.answer.value.trim(), item = shown;
    busy(form.querySelector('button'), 'Sending', async () => {
      unoops(form);
      const error = await api(`/api/remote-logins/${encodeURIComponent(login)}/input`, { response: answer }).then(() => null, e => e);
      if (!on || !slot.isConnected) return LATE;
      if (error) { oops(form, error.message); return LATE; }
      sent = item.id;  // the next read, already timed, shows the question gone or asked again
      if (shown === item) fill(slot, card(item.action));
      say('Sent');
      return LATE;
    });
  };
  slot.addEventListener('submit', submit);
  read();
  return () => { on = false; clearTimeout(timer); slot.removeEventListener('submit', submit); fill(slot, ''); };
}

/* ---------- Detail: what is missing, and where it comes from ---------- */
function detail(root, s, u, watch) {
  const sent = new Set(), where = home(s);
  let h = S.health[s.tvdbId], eps = null, err = '', cards = [], asked = 0, U = null, all = null, scan = null, ours = false;
  // as the server counts what is missing (web.py missing_of_managed): specials and episodes not monitored are not
  const missing = () => unmonitored(s) ? [] : (eps || []).filter(e => e.seasonNumber > 0 && e.monitored && !e.hasFile && aired(e));
  const idle = () => missing().filter(e => !trail(e, cards, sent));
  const checked = p => p ? `<div><div>${listed(p.titles)}</div><div class="s">Checked ${when(p.checked)}</div></div>`
    : '<div><div>Listing</div><div class="s">Not checked yet</div></div>';
  const refused = message => `<div><div class="status bad">${glyph('bad', 'x')}Check Failed</div><div class="s">${esc(message)}</div></div>`;
  const banner = () => (h ? `<div class="group"><div class="banner">${glyph('bad lg', 'bang')}
    <div><div class="t">Last ${h.failing} Downloads Failed</div><div class="s">${esc(h.cause)}</div></div><span></span></div></div>` : '') + holdOf(s, u);
  paint(root, `${hero(s, '')}<div class="cols"><div><div data-k="health">${banner()}</div><div data-k="missing"></div><div data-k="next"></div></div>
    <div><div class="sec"><h2>Service</h2></div><div data-ask></div><div class="group">
    <a class="cell" href="#/series/${s.tvdbId}/setup"><div><div class="t">Service</div><div class="s ell">${esc(String(u.title).replace(/^https?:\/\//, ''))}</div></div>
    <span class="trail">${esc(svc(u.service))}${ic('chev', 'chev')}</span></a><div class="cell"><div data-listing><i class="sk"></i><i class="sk"></i></div>
    <div class="trail"><button class="btn sm" type="button" data-check>Check</button></div></div></div>
    <div class="group"><button class="cell destructive" type="button" data-stop>Stop Managing</button></div></div></div>`);
  more(root);
  const at = k => root.querySelector(`[data-k="${k}"]`), listing = root.querySelector('[data-listing]');
  const retry = () => ({ sonarr: where.sonarr, retry: !!h });
  const refresh = () => {
    const n = idle().length, act = h ? `${ic('retry')}Retry` : `${ic('down')}Download ${plural(n, 'Episode', 'Episodes')}`;
    fill(at('acts'), `${n ? `<button class="btn primary lg" type="button" data-all>${act}</button>` : ''}
      <a class="btn lg ${n || !eps ? '' : 'primary'}" href="#/series/${s.tvdbId}/episodes">All Episodes</a>`);
    fill(at('up'), up());
    root.querySelectorAll('[data-ep]').forEach(el => fill(el, trail(eps.find(e => e.id === +el.dataset.ep), cards, sent)
      || `<button class="btn sm" type="button" data-dl="${el.dataset.ep}" aria-label="${h ? 'Retry' : 'Download'} ${esc(s.title)} ${el.dataset.sx}">${
        h ? `${ic('retry')}Retry` : 'Download'}</button>`));
  };
  // Its upgrades beside Missing: the check going on with Stop, how many (opening Episodes), Check for Upgrades when never
  // checked and it has a ladder, else nothing
  const up = () => {
    // this Sonarr's check of it: by name, or the one asked from here before it names a series
    if (scan?.running && scan.sonarr === where.sonarr && (scan.series === s.title || ours && !scan.series)) return `<span class="sec-acts">
      <span class="status"><span class="spin" aria-hidden="true"></span>${scan.stopping ? 'Stopping' : 'Checking for Upgrades'}</span>
      <button class="btn sm" type="button" data-upstop ${scan.stopping ? 'disabled' : ''}>Stop</button></span>`;
    const n = (U?.items || []).filter(i => !i.running && !sent.has(i.episodeId) && !cards.some(c => c.episodeId === i.episodeId)).length;
    if (n) return `<a class="jump" href="#/series/${s.tvdbId}/episodes">${plural(n, 'Upgrade', 'Upgrades')}${ic('chev')}</a>`;
    // never checked: not by its own check, nor a full check since it was set up (one with nothing to better leaves it unlisted)
    const never = U && !U.scanned && (!all?.checked || (u.since || '') > all.checked);
    return never && !noLadder(s, u) ? '<button class="btn sm" type="button" data-upcheck>Check for Upgrades</button>' : '';
  };
  const upgrades = upgradesOf(root, s, (answer, whole) => {
    // a check asked from here: its end is said; stopped if it was seen stopping (the file's stopped may be an older check's)
    const ended = ours && !whole.scan.running, stopped = scan?.stopping;
    U = answer, all = whole, scan = whole.scan, ours = ours && !ended;
    fill(at('up'), up());
    if (ended) say(stopped ? 'Check stopped' : U.items.length ? `${plural(U.items.length, 'upgrade', 'upgrades')} found`
      : whole.errors ? 'Check incomplete' : 'No upgrades found');  // as Upgrades says it
  });
  const draw = () => {
    const rows = missing(), e = eps && nextEp(eps), r = e && release(s.tvdbId, e.airDateUtc);
    fill(at('missing'), unmonitored(s) ? '' : err ? `<div class="sec"><h2>Missing</h2></div><div class="group"><div class="inline-err">${ic('alert')}<span>${esc(err)}</span></div>
      <button class="cell go" type="button" data-again>Try Again</button></div>`
      : !eps ? `<div class="sec"><h2>Missing</h2></div>${skEps(3)}`
      : rows.length ? `<div class="sec"><h2>Missing <span class="n num" aria-hidden="true">${rows.length}</span></h2><span data-k="up"></span></div><div class="eps">${rows.map(e =>
        `<div class="ep">${still(e, s)}<div><div class="t">${esc(e.title)}</div><div class="s">${epMeta(e)}</div></div>
        <div class="trail" data-ep="${e.id}" data-sx="${code(e)}"></div></div>`).join('')}</div>`
      : `<div class="sec"><h2>Missing</h2><span data-k="up"></span></div><p class="quiet">${!eps.length ? 'No Episodes in Sonarr'
        : eps.some(aired) ? 'Every aired episode is in Sonarr.' : 'No episodes have aired'}</p>`);
    fill(at('next'), r ? `<div class="sec"><h2>Next</h2></div><div class="group"><div class="cell"><div><div class="t">${epLine(code(e), e.title)}</div>
      <div class="s">${later(r)}</div></div></div></div>` : '');
    refresh();
  };
  const load = () => {
    const mine = ++asked;  // the latest read wins: an older list answered late is dropped
    err = '';
    draw();
    episodesOf(s).then(answer => mine === asked && (eps = answer), e => mine === asked && (err = e.message))
      .then(() => mine === asked && root.isConnected && draw());
  };
  // A run that ended may have ended a failing streak: the failures are read again
  const healthy = () => api('/api/ui/health').then(all => {
    S.health = all;
    h = all[s.tvdbId];
    fill(at('health'), banner());
    refresh();
  }, () => {});
  follow(watch, s, sent, (c, ended) => {
    cards = c;
    if (!ended) return refresh();
    load();
    healthy();
    upgrades();  // a file replaced is no longer an upgrade
  });
  load();
  upgrades();
  root.addEventListener('click', async e => {
    const t = e.target.closest('button');
    if (t?.matches('[data-again]')) eps = null, load();
    if (t?.matches('[data-dl]')) download([[[+t.dataset.dl], retry()]], t, sent, refresh);
    if (t?.matches('[data-all]')) download([[idle().map(e => e.id), retry()]], t, sent, refresh);
    // A check of this series alone, or Stop; refused (one is running), the server's words under Missing
    for (const [k, path] of [['upcheck', 'check'], ['upstop', 'stop']]) if (t?.matches(`[data-${k}]`)) busy(t, k === 'upcheck' ? 'Checking' : 'Stopping', async () => {
      const sec = t.closest('.sec');
      unoops(sec);
      const error = await api(`/api/upgrades/${path}`, path === 'stop' ? {} : { series: [s.tvdbId], ...(where.sonarr ? { sonarr: where.sonarr } : {}) })
        .then(() => null, e => e);
      if (!root.isConnected) return LATE;
      if (error) oops(sec, error.message);
      else ours = ours || path === 'check';
      await upgrades();
      return LATE;
    });
    if (t?.matches('[data-check]')) busy(t, 'Checking', async () => {
      const ask = { show: u, seriesId: where.id, title: s.title, tvdbId: s.tvdbId, ...(where.sonarr ? { sonarr: where.sonarr } : {}) };
      const stop = remoteAsks(root.querySelector('[data-ask]'), s, pages(u).map(p => p.service), 'Listing episodes');
      const p = await api('/api/probe', ask).catch(e => e).finally(stop);
      if (!root.isConnected) return LATE;  // left since: another screen is not told of it
      listing.innerHTML = p instanceof Error ? refused(p.message) : checked(p);
      say(p instanceof Error ? `Check Failed: ${p.message}` : listed(p.titles));
      return LATE;
    });
    if (t?.matches('[data-keep]')) saved(t, s.tvdbId, { sonarr_order: s.order || 'official' }, 'Numbering kept', `#/series/${s.tvdbId}`);
    if (t?.matches('[data-stop]') && await confirmed(`Stop Managing ${s.title}?`, 'Stop Managing',
      `DownStream forgets its ${svc(u.service)} link and stops downloading new episodes. Episodes already in Sonarr stay.`)) {
      saved(t, s.tvdbId, null, `Stopped managing ${s.title}`, '#/series');
    }
  });
  if (recheck !== s.tvdbId) api(`/api/probe/${s.tvdbId}`).then(checked, e => refused(e.message)).then(html => { listing.innerHTML = html; });
  else {
    recheck = 0;
    root.querySelector('[data-check]').click();
  }
}

/* ---------- Where to watch, on setting up a series (GET /api/suggest/{tmdbId}) ---------- */
// links: what TMDB's page links of the services installed, in its Stream, Free or Ads sections; brands: installed services
// a Channel names, to find the series on by hand. Use fills the form's service and address: nothing is saved until it is.
const SECTION = { stream: 'Stream', free: 'Free', ads: 'Free With Ads' };
const regionName = new Intl.DisplayNames(['en'], { type: 'region' });
const regionOf = () => S.config.tmdb_countries.map(c => regionName.of(c)).join(', ');
const initials = tag => svc(tag).split(/\s+/).map(w => w[0]).join('').slice(0, 2).toUpperCase();
// name: the service's own for one of several titles it lists (named_titles), told apart by it
const watchRow = (tag, url, sub, name = '') => `<div class="cell lead wrow"><span class="mono sm" aria-hidden="true">${esc(initials(tag))}</span>
  <div><div class="t">${esc(svc(tag))}</div><div class="s">${name ? `${esc(name)} · ` : ''}${sub}</div></div><span class="trail"><button type="button"
  class="btn sm" data-use="${esc(url)}" data-svc="${esc(tag)}" aria-label="Use ${esc(svc(tag))}${name ? `: ${esc(name)}` : ''}">Use</button></span></div>`;
// W: the lookup's answer, null while it is asked, an Error when refused
function whereToWatch(s, W) {
  const region = esc(regionOf()), net = s.network ? `<div class="cell"><span>Network</span><span class="trail">${esc(s.network)}</span></div>` : '';
  const rows = !W ? `${'<div class="cell" aria-hidden="true"><div><i class="sk"></i><i class="sk"></i></div></div>'.repeat(2)}
    <span class="sr" role="status">Loading where to watch</span>`
    : W instanceof Error ? `<div class="inline-err">${ic('alert')}<span>${esc(W.message)}</span></div>
      <button type="button" class="cell go" data-look><span>Try Again</span>${ic('chev', 'chev')}</button>`
    : !W.links.length && !W.brands.length ? `<div class="cell"><span class="quiet">No Service in ${region}</span></div>`
    // needs_series_url: an episode's link (Crave's) whose series the server could not find: its address is left to paste
    : W.links.map(l => watchRow(l.service, l.needs_series_url ? '' : l.url, `${esc((l.site || '').replace(/^www\./, ''))} · ${SECTION[l.section] || 'Stream'}`,
      l.name)).join('')
      + W.brands.map(tag => watchRow(tag, '', 'No link: find the series there')).join('');
  return `<div class="sec"><h2 id="ww-h">Where to Watch</h2><button type="button" class="jump" data-region aria-label="Region: ${region}">${region}${ic('chev')}</button></div>
    <div class="group">${net}${rows}</div>`;
}
// Every country the server takes (any two capitals) that has a name, once: an old code (UK, DY) only as the one it became.
// Those chosen first, a saved old code as the one it became; Save is off with none chosen.
const canon = c => Intl.getCanonicalLocales(`und-${c}`)[0].slice(4);
const current = c => canon(c) === c && !/^(EU|EZ|UN|QO|XA|XB|ZZ)$/.test(c);
function regionSheet(done) {
  const all = [], A = 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', on = [...new Set(S.config.tmdb_countries.map(canon))];
  for (const a of A) for (const b of A) { const c = a + b, n = regionName.of(c); if (n !== c && current(c)) all.push([c, n]); }
  on.forEach(c => all.some(([x]) => x === c) || all.push([c, regionName.of(c)]));  // one the list leaves out stays chosen
  all.sort((x, y) => x[1].localeCompare(y[1]));
  const row = ([c, n]) => `<label class="cell lead"><input class="tick" type="checkbox" value="${c}" ${on.includes(c) ? 'checked' : ''}><span>${esc(n)}</span></label>`;
  const chosen = all.filter(([c]) => on.includes(c));
  const d = sheet('Region', `<div class="regfind"><input class="field" type="search" aria-label="Find a Country" placeholder="Find a Country" autocomplete="off"></div>
    ${chosen.length ? `<h3 class="subh" id="rg-on">Chosen</h3><div class="group" role="group" aria-labelledby="rg-on">${chosen.map(row).join('')}</div>` : ''}
    <h3 class="subh" id="rg-all">All Countries</h3><div class="group" role="group" aria-labelledby="rg-all" data-regions>${all.filter(([c]) => !on.includes(c))
    .map(row).join('')}</div>`, { action: 'Save', submit: async form => {
    S.config = await save(S.config, 'tmdb_countries', [...form.querySelectorAll('.tick:checked')].map(x => x.value));
  } });
  const form = d.querySelector('form');
  form.addEventListener('keydown', e => e.key === 'Enter' && e.target.type === 'search' && e.preventDefault());  // finds: never Save
  form.addEventListener('input', e => {
    const q = e.target.type === 'search' && e.target.value.trim().toLowerCase();
    if (q !== false) form.querySelectorAll('[data-regions] label').forEach(l => { l.hidden = !!q && !l.textContent.toLowerCase().includes(q); });
    else form.querySelector('.bar-h .primary').disabled = !form.querySelector('.tick:checked');
  });
  d.addEventListener('close', () => d.returnValue === 'ok' && done(), { once: true });
}

/* ---------- Set up a series: its service, its page there, what the service has, its numbering ---------- */
function setUp(root, s, u) {
  const st = { service: u?.service || S.network_services[s.tvdbId] || '', title: u?.title || s.title, results: null, probe: null, accept: false };
  const where = home(s), checkable = () => !!(st.title.trim() || st.results?.length);
  // A search or a check is of the form as it was: once the form changes its answer is not waited for, and its button is as it was
  let drop = () => {};
  const answered = asking => Promise.race([asking.catch(e => e), new Promise(done => { drop = () => done(LATE); })]);
  // Another page or service: the old one's season map is not its, in a check as in a save (a check suggests the new one's)
  const moved = () => (st.service !== u?.service || st.title.trim() !== u?.title) && { season_map: {} };
  const idle = () => !root.querySelector('[aria-busy="true"]');  // one at a time: a check and a search would answer over each other
  const left = (err = '') => `<button class="cell" type="button" data-pick><span class="t">Service</span><span class="trail">${st.service
    ? esc(svc(st.service)) : 'Choose'}${ic('chev', 'chev')}</span></button>${field('title', 'Series', { value: st.title, err,
    attrs: 'autocomplete="off" spellcheck="false"', trail: '<button class="btn sm">Search</button>' })}`;
  paint(root, `${hero(s, null, u ? [`#/series/${s.tvdbId}`, s.title] : undefined)}<div class="cols"><div><div class="sec"><h2>Set Up</h2></div>
    <form class="group" novalidate>${left()}</form>${s.tmdbId ? `<section aria-labelledby="ww-h" data-where>${whereToWatch(s, null)}</section>` : ''}</div>
    <div><div data-right></div><div data-ask></div></div></div>`);
  more(root);
  const form = root.querySelector('form'), right = root.querySelector('[data-right]'), on = () => esc(svc(st.service));
  let looks = 0;  // the latest lookup wins: one asked again (Try Again, a new region) answers over an older one
  const look = () => {
    const mine = ++looks, at = root.querySelector('[data-where]');
    fill(at, whereToWatch(s, null));
    api(`/api/suggest/${s.tmdbId}?network=${encodeURIComponent(s.network || '')}`).catch(e => e)
      .then(W => mine === looks && (fill(at, whereToWatch(s, W)), W instanceof Error && say(W.message)));
  };
  if (s.tmdbId) look();
  const draw = () => {
    const p = st.probe, pairs = Object.entries(p?.season_map || {}), R = st.results;
    const results = !R ? '' : `<div class="sec"><h2>Results</h2></div>${R.length ? `<fieldset class="group"><legend class="sr">Results</legend>${R.map(r =>
      `<label class="cell lead"><input class="tick" type="radio" name="pick" value="${esc(r.url || r.id)}" ${st.title === (r.url || r.id) ? 'checked' : ''}>
      <div><div class="t">${esc(r.title)}</div><div class="s clamp2">${esc([r.label, r.description].filter(Boolean).join(' · '))}</div></div><span></span></label>`)
      .join('')}</fieldset>` : `<p class="quiet">No Results for “${esc(st.query)}”</p>`}`;
    const found = p?.titles.length ? `<div class="t">${listed(p.titles)}</div>` : `<div class="status warn">${glyph('warn', 'alert')}No Episodes Found</div>`;
    fill(right, !p ? `${results}${checkable() ? '<div class="stack"><button class="btn primary block lg" type="button" data-check>Check</button></div>' : ''}`
      : `<div class="sec"><h2>On ${on()}</h2></div><div class="group"><div class="cell"><div>${found}
      <div class="s">${esc(p.series || '')}</div></div>${p.titles.length ? `<div class="trail">${glyph('ok', 'check')}<span class="sr">Found</span></div>` : ''}</div></div>
      ${pairs.length ? `<div class="sec"><h2>Numbering</h2></div><div class="group"><div class="cell"><div>${pairs.map(([a, b]) =>
        `Sonarr season ${esc(a)} is season ${esc(b)} on ${on()}`).join('<br>')}</div><div class="trail">${st.accept ? `<span class="status ok">${glyph('ok', 'check')}Accepted</span>`
        : '<button class="btn sm" type="button" data-accept>Accept</button>'}</div></div></div>` : ''}
      <div class="stack"><button class="btn primary block lg" type="button" data-save>${u ? 'Save' : 'Manage Series'}</button></div>`);
  };
  const changed = () => { st.probe = null; draw(); };  // a check is of the service and page it asked about
  draw();
  form.addEventListener('submit', e => {
    e.preventDefault();
    if (!idle()) return;
    st.query = st.title.trim();
    busy(form.querySelector('.frow .btn'), 'Searching', async () => {
      const stop = remoteAsks(root.querySelector('[data-ask]'), s, [st.service], 'Searching');
      const answer = await answered(api('/api/series/search', { show: { service: st.service }, query: st.query })).finally(stop);
      if (answer === LATE) return LATE;
      if (answer instanceof Error) {  // refused: why, under the field; typing takes it back
        form.innerHTML = left(answer.message);
        form.querySelector('input').focus();
      } else st.results = answer.results, changed(), say(plural(st.results.length, 'result', 'results'));
      return LATE;
    });
  });
  root.addEventListener('input', e => {
    if (e.target.closest('[data-ask]')) return;  // an answer to a remote's question: the check it holds goes on
    if (e.target.name === 'pick') form.querySelector('input').value = e.target.value;
    unmark(form.querySelector('input'));
    drop();
    const could = checkable();
    st.title = form.querySelector('input').value;
    if (st.probe || could !== checkable()) changed();  // else the results stay as drawn: a redraw would take focus off the one picked
  });
  root.addEventListener('click', e => {
    const t = e.target.closest('button');
    if (t?.matches('[data-pick]')) {
      const list = [...S.services].sort((a, b) => svc(a).localeCompare(svc(b))).map(tag => `<button class="cell" type="button"
        aria-pressed="${tag === st.service}" data-close value="${esc(tag)}"><span>${esc(svc(tag))}</span><span class="trail">${tag === st.service
        ? ic('check') : ''}</span></button>`).join('');
      const d = sheet('Service', list || !S.downloader_error ? `<div class="group">${list}</div>`
        : `<p class="fnote bad">${ic('alert')}${esc(S.downloader_error)}</p>`);  // Downloader down: why it lists none
      d.addEventListener('close', () => {
        if (!d.returnValue || d.returnValue === st.service) return;
        st.service = d.returnValue, st.results = null, drop(), changed();
        t.querySelector('.trail').innerHTML = `${on()}${ic('chev', 'chev')}`;
      }, { once: true });
    }
    if (t?.matches('[data-look]')) look();
    if (t?.matches('[data-region]')) regionSheet(() => { look(); say(`Region: ${regionOf()}`); root.querySelector('[data-region]').focus(); });
    if (t?.matches('[data-use]')) {  // as picked and typed: a search or check under way is of the form as it was
      const input = form.querySelector('input'), url = t.dataset.use, name = svc(t.dataset.svc);
      st.service = t.dataset.svc, st.title = input.value = url, st.results = null, drop(), unmark(input), changed();
      form.querySelector('[data-pick] .trail').innerHTML = `${on()}${ic('chev', 'chev')}`;
      input.focus();
      say(url ? `Series URL from ${name}` : `${name}: paste the series’ address from it`);
    }
    if (t?.matches('[data-accept]')) st.accept = true, draw();  // else saved as it was: the next check suggests it again
    if (t?.matches('[data-check]') && idle()) busy(t, 'Checking', async () => {  // a preview: no tvdbId, so nothing is kept until it is saved
      unoops(t.parentElement);
      const show = { ...u, service: st.service, title: st.title.trim(), ...moved() };
      const stop = remoteAsks(root.querySelector('[data-ask]'), s, pages({ ...u, service: st.service }).map(p => p.service), 'Listing episodes');
      const p = await answered(api('/api/probe', { show, seriesId: where.id, title: s.title, savedTvdbId: s.tvdbId, ...(where.sonarr ? { sonarr: where.sonarr } : {}) }))
        .finally(stop);
      if (p === LATE) return LATE;
      if (p instanceof Error) oops(t.parentElement, p.message);
      else st.probe = p, st.accept = false, draw(), say(p.titles.length ? listed(p.titles) : 'No Episodes Found');
      return LATE;
    });
    if (t?.matches('[data-save]')) {
      // Accepted: the numbering, stamped with the episode order Sonarr numbers in now (sync.py order_changed) unless episode
      // numbering stays that set-up never showed: its order stays the one to check
      const unseen = u?.season_offset || u?.episode_offset || Object.keys(u?.episode_map || {}).length;
      const numbering = { ...moved(), ...(st.accept ? { season_map: { ...(moved() ? {} : u?.season_map), ...st.probe.season_map },
        ...(unseen ? {} : { sonarr_order: s.order }) } : {}) };
      const hour = st.service !== u?.service ? { release_time: '', release_day: 0 } : {};
      saved(t, s.tvdbId, { service: st.service, title: st.title.trim(), ...numbering, ...hour }, u ? 'Saved' : `Managing ${s.title}`,
        `#/series/${s.tvdbId}`, true);
    }
  });
}

/* ---------- Episodes: pick the missing ones and the upgrades, and download them ---------- */
const epTop = (tvdb, title = 'Series') => `<div class="eptop"><div class="navrow"><a class="back" href="#/series/${tvdb}">${ic('back')}${esc(title)}</a></div>
  <div class="titlebar"><h1 class="large" id="view-h">Episodes</h1><div class="selbar material" role="toolbar" aria-label="Selection">
  <span data-count role="status">Select Episodes</span><button class="btn primary" type="button" data-get disabled>${ic('down')}Download</button></div></div></div>`;
function episodes(root, s, u, watch) {
  const sent = new Set(), where = home(s);
  let eps = null, cards = [], asked = 0, U = null;
  const size = f => (f && [f.height && `${f.height}p`, f.size && `${(f.size / 1e9).toFixed(1)} GB`].filter(Boolean).join(' · ')) || 'On disk';
  // An episode whose file the service has better (an upgrade found): ticked, it downloads again replacing its file
  function row(e) {
    const t = trail(e, cards, sent), f = e.hasFile && size(e.file), up = !t && e.hasFile && U?.items.find(i => i.episodeId === e.id && !i.running);
    const body = `${still(e, s)}<div><div class="t">${esc(e.title)}</div><div class="s">${epMeta(e)}</div>${up ? `<div class="up">${ic('up')}<span>${esc(up.file)} → ${
      esc(up.better)}</span></div>` : f ? `<div class="s narrow-only">${f}</div>` : ''}</div>`;
    if (t) return `<div class="ep"><span></span>${body}<div class="trail">${t}</div></div>`;
    if (up) return `<label class="ep pick upg"><input class="tick" type="checkbox" value="${e.id}" data-kind="up">${body}<span></span></label>`;
    if (f) return `<div class="ep disk"><span></span>${body}<div class="trail wide-only">${f}</div></div>`;
    if (!aired(e)) return `<div class="ep dim"><span></span>${body}<div class="trail">${e.airDateUtc ? later(release(s.tvdbId, e.airDateUtc)) : 'Not announced'}</div></div>`;
    return `<label class="ep pick"><input class="tick" type="checkbox" value="${e.id}" data-kind="miss">${body}<span></span></label>`;
  }
  // The count and Download follow the ticks; a season's Select Missing (Upgrades) turns to Deselect once all of them are ticked
  const ticksOf = b => [...b.closest('section').querySelectorAll(`.tick[data-kind="${b.dataset.kind}"]`)];
  const count = () => {
    const n = root.querySelectorAll('.tick:checked').length;
    root.querySelector('[data-count]').textContent = n ? `${n} Selected` : 'Select Episodes';
    root.querySelector('[data-get]').disabled = !n;
    for (const b of root.querySelectorAll('[data-season]')) {
      const ticks = ticksOf(b), label = `${ticks.every(x => x.checked) ? 'Deselect' : 'Select'} ${b.dataset.kind === 'up' ? 'Upgrades' : 'Missing'}`;
      b.hidden = !ticks.length, b.textContent = label, b.setAttribute('aria-label', `${label}, ${b.dataset.season}`);
    }
  };
  const refresh = () => {
    root.querySelectorAll('[data-ep]').forEach(el => { const e = eps.find(e => e.id === +el.dataset.ep); if (e) fill(el, row(e)); }), count();
  };
  const load = () => {
    const mine = ++asked;  // the latest read wins
    return episodesOf(s).then(answer => mine === asked && show(answer), e => mine === asked && root.isConnected && !eps
      && paint(root, `${epTop(s.tvdbId, s.title)}${empty('alert', 'Can’t Load Episodes', e.message,
        '<button class="btn primary" type="button" data-reload>Try Again</button>', true)}`));
  };
  function show(answer) {
    const seasons = [...new Set(answer.map(e => e.seasonNumber))].sort((a, b) => b - a), again = eps;
    eps = answer;
    if (!root.isConnected) return;
    if (!again) paint(root, `${epTop(s.tvdbId, s.title)}${!eps.length ? empty('series', 'No Episodes in Sonarr', 'Sonarr hasn’t listed any episodes for this series yet.')
      : `<div class="eplist">${seasons.map(n => `<section aria-labelledby="sn-${n}"><div class="sec"><h2 id="sn-${n}">${n ? `Season ${n}` : 'Specials'}</h2>
      <span class="sec-acts">${['miss', 'up'].map(k => `<button class="btn sm" type="button" data-season="${n ? `Season ${n}` : 'Specials'}" data-kind="${k}" hidden>
      </button>`).join('')}</span></div><div class="eps">${eps.filter(e => e.seasonNumber === n)
        .map(e => `<div data-ep="${e.id}"></div>`).join('')}</div></section>`).join('')}</div>`}`);
    refresh();
  }
  const upgrades = upgradesOf(root, s, answer => { U = answer; if (eps) refresh(); });
  follow(watch, s, sent, (c, ended) => { cards = c; if (ended) load(), upgrades(); else if (eps) refresh(); });
  load();
  upgrades();
  root.addEventListener('change', count);
  root.addEventListener('click', e => {
    const t = e.target.closest('button');
    if (t?.dataset.season) {
      const ticks = ticksOf(t), all = ticks.every(x => x.checked);
      ticks.forEach(x => { x.checked = !all; }), count();
    }
    if (t?.matches('[data-get]')) {
      const of = k => [...root.querySelectorAll(`.tick[data-kind="${k}"]:checked`)].map(x => +x.value);
      // the file each upgrade was found for: the server refuses to replace one Sonarr has changed since (#535)
      const files = ids => Object.fromEntries((U?.items || []).filter(i => i.episodeFileId && ids.includes(i.episodeId)).map(i => [i.episodeId, i.episodeFileId]));
      download([[of('miss'), { sonarr: where.sonarr }], [of('up'), { sonarr: where.sonarr, replace: true, files }]], t, sent, refresh);
    }
  });
}

export function render(root, { tvdb, view }) {
  const stops = [], watch = fn => stops.push(liveRuns(fn)), seen = S?.series.find(s => s.tvdbId === +tvdb), mine = turn;
  root.innerHTML = view === 'episodes' ? `${epTop(tvdb, seen?.title)}<div class="eplist">${skHead}${skEps(6, '<span></span>')}</div>`
    : `${seen ? hero(seen, '') : '<h1 class="sr" id="view-h">Series</h1><div class="sk feature-sk" aria-hidden="true"></div>'}${skHead}${skeleton(3)}`;
  state().then(() => {
    const s = S.series.find(s => s.tvdbId === +tvdb), u = s && S.config.series[tvdb];
    if (!root.isConnected) return;
    if (!s) return mine === turn && paint(root, failed('Series', 'Can’t Find This Series', 'Sonarr doesn’t list it any more.'));
    (!u || view === 'setup' ? setUp : view === 'episodes' ? episodes : detail)(root, s, u, watch);
  }, e => mine === turn && paint(root, loadFailed(e)));
  return () => stops.forEach(stop => stop());
}
