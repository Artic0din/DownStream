import { S, cache, api, busy, confirmed, day, empty, epLine, esc, failed, field, glyph, ic, img, LATE, paint, redraw, save, say, sheet, skeleton, state, svc,
  turn, unmark, values, when } from 'app';
import { untouched } from './forms.js';
import { ask } from './profile-preview.js';
import { aired, amb, code, episodesOf, fill, held, home, ladderOf, liveRuns, loadFailed, logo, mux, nextEp, orderName, pages, pct, plural, progress,
  queued, release, running, thisYear, unmonitored, upcoming, weekday } from './series.js';
import { collectOpts, explicitEmptyFields, explicitEmptySpecs, fmtOpts, syncExplicitEmpty } from './options.js';
import { availLine, fullFile, qualityName, seasonPills, seriesAvailability, serviceLogo, serviceLogos, upgradeDescription } from './availability.js';
import { formatEpisodeSpans, openTrackPicker, parseRangeExpr } from './tracks.js';
// Out: aired and its release time gone (aired 07:00 but out 09:30 is still next, not missing)
const due = (tvdb, e) => aired(e) && !upcoming(release(tvdb, e.airDateUtc));
const later = r => `${weekday(r.date)}${thisYear(r.date) ? '' : ` ${r.date.getFullYear()}`} · ${esc(r.time)}`;
function listed(titles) {
  const n = [...new Set(titles.map(t => t.page != null ? +t.page : +t.key?.match(/^S(\d+)/)?.[1]).filter(Number.isFinite))].sort((a, b) => a - b), last = n.at(-1);
  const seasons = !n.length ? '' : n.length === 1 ? `Season ${n[0]}` : n.every((x, i) => !i || x === n[i - 1] + 1) ? `Seasons ${n[0]}–${last}`
    : `Seasons ${n.slice(0, -1).join(', ')} and ${last}`;
  return [seasons, plural(titles.length, 'episode', 'episodes')].filter(Boolean).join(' · ');
}
const unoops = after => after.parentElement.querySelector(':scope > .fnote.bad')?.remove();
function oops(after, message, from) {
  unoops(after);
  after.insertAdjacentHTML('afterend', `<p class="fnote bad">${ic('alert')}${esc(message)}</p>`);
  say(message, from);
}
const skEps = (n, pick = '') => `<div class="eps" aria-hidden="true">${Array.from({ length: n }, () => `<div class="ep">${pick}<div class="thumb sk"></div>
  <div><i class="sk sk-t"></i><i class="sk sk-s"></i></div><span></span></div>`).join('')}</div>
  <span class="sr" role="status">Loading episodes</span>`;
const skHead = '<div class="sec" aria-hidden="true"><i class="sk"></i></div>';  // a heading still loading
/* ---------- Its hero, and what each view shares ---------- */
function hero(s, acts, back = ['#/series', 'Series']) {
  const meta = [esc(s.year), s.certification && `<span class="cert">${esc(s.certification)}</span>`, esc((s.genres || []).slice(0, 2).join(', ')),
    s.seasonCount && plural(s.seasonCount, 'Season', 'Seasons')].filter(Boolean).join('<span aria-hidden="true">·</span>');
  return `<div class="navrow wide-only"><a class="back" href="${back[0]}">${ic('back')}${esc(back[1])}</a></div>
    <section class="stage hero" aria-labelledby="view-h"><div class="in">${amb(s)}${s.fanart ? `<div class="art">${img(s.fanart)}</div>` : ''}
    <a class="icon-btn glass backbtn narrow-only" href="${back[0]}" aria-label="Back to ${esc(back[1])}">${ic('back')}</a><div class="copy">${logo(s, 'h1')}
    <div class="meta">${meta}</div>${s.overview ? `<p class="over clamp3" id="over">${esc(s.overview)}</p>
    <button class="more" type="button" aria-expanded="false" aria-controls="over">More</button>` : ''}
    ${acts == null ? '' : `<div class="acts" data-k="acts">${acts}</div>`}</div></div></section>`;
}
function more(root) {
  const p = root.querySelector('.over'), button = root.querySelector('.more');
  if (p?.scrollHeight <= p?.clientHeight) button.remove();
  button?.addEventListener('click', () => { p.classList.remove('clamp3'); p.tabIndex = -1; button.remove(); p.focus(); });
}
const still = (e, s) => e.still ? `<div class="thumb">${img(e.still)}</div>` : s.fanart ? `<div class="thumb alt">${img(s.fanart)}</div>`
  : `<div class="thumb none" aria-hidden="true">${ic('series')}</div>`;
const epMeta = e => `${esc(e.combined || code(e))}${e.airDateUtc ? ` · ${day(e.airDateUtc)}` : ''}${e.runtime ? `<span class="wide-only"> · ${esc(e.runtime)} min</span>` : ''}`;
function effectiveOrder(list, prio = []) {
  const order = prio?.length ? prio : S.config.settings.service_priority || [];
  const rank = tag => { const i = order.indexOf(tag); return i >= 0 ? i : order.length; };
  return [...list].sort((a, b) => rank(a.service) - rank(b.service));
}
function onDisk(e, hasPill = false) {
  const details = fullFile(e.file);
  if (!e.hasFile || hasPill && !details) return '';
  return `<span class="qmeta"><strong>On disk</strong>${details ? ` · ${esc(details)}` : ''}</span>`;
}
const sameUpgrade = (a, b) => !b?.running && a?.service === b?.service && a?.better === b?.better && a?.episodeFileId === b?.episodeFileId;
const upgradeLabel = (up, u, e) => upgradeDescription(up, u.season_pages?.[e.seasonNumber]?.service || u.service);
function missingQualSeasons(probe, eps, trusty) {
  if (!probe) return [];
  const quals = probe.qualities || {}, avail = probe.available || {};
  const nums = trusty
    ? new Set((eps || []).filter(e => e.seasonNumber > 0 && String(e.id) in avail).map(e => e.seasonNumber))
    : new Set((probe.titles || []).map(t => t.page ?? +t.key?.match(/^S(\d+)/)?.[1]).filter(n => n > 0));
  return [...nums].filter(n => !(String(n) in quals)).sort((a, b) => a - b);
}
function qualityTracker(root, s, u, where, getEps, onChange, { probeIfMissing = false } = {}) {
  const checking = new Set();
  let seq = 0, autoDone = false, probeLoaded = false;
  let probe = null, cached = null, upgrades = [], listing;
  const rebuild = () => { listing = seriesAvailability(u, getEps(), probe, cached, upgrades); };
  const update = () => { rebuild(); if (getEps()) onChange(); };
  rebuild();
  let lookup = 0;
  const loadServices = (query = '') => {
    const mine = ++lookup;
    api(`/api/series/${s.tvdbId}/availability${query}`).then(a => {
      if (!root.isConnected || mine !== lookup || !a?.services) return;
      cached = a;
      update();
    }, () => {});
  };
  loadServices('?cached=1');
  const fetch = (seasons = [], refresh = false) => {
    const p = probe, eps = getEps();
    if (!p && !probeIfMissing) return;
    const avail = p?.available;
    const targets = seasons.length ? seasons : eps ? [...new Set(eps.filter(e => e.seasonNumber > 0 && (!avail || String(e.id) in avail)).map(e => e.seasonNumber))]
      : [...new Set((p?.titles || []).map(t => t.page ?? +t.key?.match(/^S(\d+)/)?.[1]).filter(n => n > 0))];
    const mySeq = ++seq;
    checking.clear();
    targets.forEach(n => checking.add(n));
    if (eps) onChange();
    api('/api/probe/qualities', {
      tvdbId: s.tvdbId, show: u, seriesId: where.id, title: s.title,
      ...(where.sonarr ? { sonarr: where.sonarr, available: avail } : {}),
      ...(seasons.length ? { seasons } : {}), ...(refresh ? { refresh: true } : {}),
    }).then(res => {
      if (mySeq !== seq || !root.isConnected) return;
      probe = probe?.available ? { ...probe, qualities: res.qualities || {} } : { ...probe, ...res };
    }, () => {}).finally(() => {
      if (mySeq !== seq || !root.isConnected) return;
      checking.clear();
      update();
    });
  };
  const auto = () => {
    const p = probe, eps = getEps();
    if (autoDone || !eps || !probeLoaded) return;
    if (!p) {
      if (!probeIfMissing || !eps.some(e => e.seasonNumber > 0 && aired(e))) return;
      autoDone = true;
      fetch([], false);
      return;
    }
    const miss = missingQualSeasons(p, eps, !!p.available);
    if (!miss.length) return;
    autoDone = true;
    fetch(miss, false);
  };
  return {
    checking, auto, rebuild, get listing() { return listing; },
    readMainListing: () => where.sonarr ? Promise.resolve(null) : api(`/api/probe/${s.tvdbId}`),
    setUpgrades(items) { upgrades = items; update(); },
    loaded(p) { probeLoaded = true; probe = p; update(); auto(); },
    checked(p) {
      autoDone = probeLoaded = true;
      probe = { ...p, qualities: p.qualities || probe?.qualities };
      update();
      fetch([], true);
      loadServices();
    },
  };
}
function replaceNote(listing, list) {
  const disk = list.length === 1 && fullFile(list[0].file);
  const options = list.map(ep => listing.episodes.get(ep.id).services.map(({ service, resolution, sample }) =>
    `${svc(service)}${resolution ? ` ${resolution}${sample ? ' (season sample)' : ''}` : ''}`).join(' · '));
  const summary = new Set(options).size === 1 ? options[0] && `\n${options[0]}`
    : options.map((labels, i) => labels && `\n${code(list[i])} · ${labels}`).join('');
  return `${disk ? `\nOn disk: ${disk}` : ''}${summary}`;
}
const firstCards = list => { const m = new Map(); for (const c of list) if (!m.has(c.episodeId)) m.set(c.episodeId, c); return m; };
function trail(e, cards, sent) {
  const c = cards.get(e.id);
  if (c?.prompt) return `<span class="status warn">${glyph('warn', 'ask')}Needs your answer</span>`;
  if (c && running(c)) {
    const p = Math.max(0, Math.min(100, progress(c)));
    return `<span class="num">${pct(p)}</span>
    <svg class="ring" viewBox="0 0 24 24" role="img" aria-label="Downloading ${pct(p)}"><circle class="ring-track" cx="12" cy="12" r="9.5"/><circle class="ring-fill" cx="12" cy="12" r="9.5" pathLength="100" stroke-dasharray="${p} 100"/></svg>`;
  }
  if (c) return `<span class="status">${queued(c) ? c.paused ? 'Paused' : 'Queued' : mux(c) ? 'Muxing' : 'Finishing'}</span>`;
  return sent.has(e.id) ? '<span class="status">Queued</span>' : '';
}
// The runs of the series in the Sonarr its episodes come from (episode ids are each Sonarr's own). Each run that ends may
// have filed an episode: its list is read again (ended); fn redraws the rest
function follow(watch, s, sent, fn) {
  const { sonarr } = home(s);
  let cards = [];
  watch(all => {
    const c = all.filter(card => (card.instance || '') === sonarr && card.tvdbId === s.tvdbId);
    const ids = new Set(c.map(n => n.id));
    const ended = cards.some(o => !o.waiting && !ids.has(o.id));
    c.forEach(card => sent.delete(card.episodeId));  // shown by its card from now on
    if (!ended && !c.length && !cards.length) return;
    fn(cards = c, ended);
  });
}
// asks: [ids, options] in turn (Episodes: the missing, then the upgrades replacing their files); a refusal stops the rest
const download = (asks, button, sent, done, fallbackRoot = null) => {
  const run = async () => {
    const root = button?.closest('main') || fallbackRoot;
    const at = button?.closest('.acts, .titlebar, .ep') || (button?.closest('.selbar') && root?.querySelector('.eptop .titlebar')) || button || root?.querySelector('[data-k="seasons"]');
    const queued = [];
    let refusal = '';
    if (at) unoops(at);
    for (const [ids, options] of asks.filter(([ids]) => ids.length)) {
      const a = await ask(ids, options);
      queued.push(...a.queued), refusal = a.refusal;
      if (refusal) break;
    }
    if (!root?.isConnected) return LATE;  // left since: nothing to draw or say (its button may be redrawn while it is shown)
    if (refusal && at?.isConnected) oops(at, refusal, root);
    queued.forEach(id => sent.add(id));
    if (queued.length) { say([`${plural(queued.length, 'episode', 'episodes')} queued`, refusal].filter(Boolean).join('. '), root); done(); }
    return LATE;
  };
  return button ? busy(button, 'Downloading', run) : run();
};
function upgradesOf(root, s, fn, onLeave) {
  const q = home(s).sonarr ? `sonarr=${encodeURIComponent(home(s).sonarr)}` : '';
  let asked = 0, timer = 0, running = false;
  const stop = () => { asked++; clearTimeout(timer); timer = 0; running = false; };
  onLeave?.(stop);
  const read = () => {
    const mine = ++asked;
    clearTimeout(timer);
    if (!root.isConnected) return Promise.resolve();
    return api(`/api/upgrades${q && `?${q}`}`).then(all => api(`/api/upgrades?tvdb=${s.tvdbId}${q && `&${q}`}`).then(U => {
      if (mine !== asked || !root.isConnected) return;
      fn(U, all);
      if ((running = all.scan.running)) timer = setTimeout(read, 1500);
    })).catch(() => { if (running && mine === asked && root.isConnected) timer = setTimeout(read, 1500); });  // else nothing drawn of them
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
const saved = (button, tvdb, edits, words, to, check = false, base = S.config) => busy(button, 'Saving', async () => {
  unoops(button.parentElement);
  const config = await save(base, `series:${tvdb}`, edits).catch(e => e);
  if (config instanceof Error) {
    oops(button.parentElement, config.message);
    return LATE;
  }
  S.config = config;
  say(words);
  if (!button.isConnected) return LATE;
  recheck = check ? tvdb : 0;
  if (location.hash === to) redraw();  // set up from its own address: drawn again
  else location.hash = to;
});
/* ---------- What holds its downloads (#498) ---------- */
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
function sonarrPage(s) {
  const { sonarr } = home(s), o = S.config.settings;  // the main one's address in a browser first; the others have only one
  const raw = (sonarr ? o.sonarrs?.find(x => x.name === sonarr)?.url : o.sonarr_public_url || o.sonarr_url)?.trim() || '';
  const url = /^https?:\/\//i.test(raw) ? raw : '';
  return url && s.titleSlug ? `<a class="cell go" href="${esc(url.replace(/\/+$/, ''))}/series/${esc(encodeURIComponent(s.titleSlug))}" target="_blank" rel="noreferrer">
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
  const read = () => {
    if (!on || !slot.isConnected) { on = false; return; }
    api('/api/inbox').then(box => {
      if (!slot.isConnected) on = false;
      if (!on) return;
      const open = box.items.filter(i => i.action?.kind === 'input' && i.action.id?.startsWith('rl-') && !i.action.done);
      // its own service's question first; one whose service it can't name only when none is: maybe ours
      const item = open.find(i => services.includes(i.action.service)) || open.find(i => !S.services.includes(i.action.service));
      if (item && item.id !== shown?.id && item.id !== sent) say(item.action.text);
      fill(slot, (shown = item) ? card(item.action) : '');
    }, () => {}).finally(() => { if (on && slot.isConnected) timer = setTimeout(read, 2000); });
  };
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
/* ---------- Per-series GUI settings: Timing, Broadcast, Quality, Numbering, Options, Hide ---------- */
const parseKV = text => Object.fromEntries(String(text || '').split(/\n/).map(l => l.trim()).filter(Boolean)
  .map(l => { const i = l.search(/[:=]/); return i > 0 ? [l.slice(0, i).trim(), l.slice(i + 1).trim()] : null; }).filter(Boolean));
const fmtKV = obj => Object.entries(obj || {}).map(([k, v]) => `${k}: ${typeof v === 'object' ? JSON.stringify(v) : v}`).join('\n');
function protectSeriesSettings(d, form, saveChanges, dirty) {
  const from = location.hash;
  const position = () => window.navigation?.currentEntry?.index ?? history.state.index;
  const entry = position();
  let lastField, decision, savingChanges = false;
  form.addEventListener('focusin', e => { if (e.target.name || e.target.matches('summary')) lastField = e.target; });
  const prompt = d.appendChild(document.createElement('dialog'));
  prompt.className = 'sheet';
  prompt.setAttribute('aria-labelledby', 'changes-t');
  prompt.innerHTML = `<div class="bar-h"><span></span><h2 id="changes-t">Save Changes to Series Settings?</h2></div>
    <form method="dialog" class="stack">
      <button class="btn primary block lg" value="save">Save Changes</button>
      <button class="btn danger block lg" value="discard">Discard Changes</button>
      <button class="btn block lg" autofocus>Continue Editing</button>
    </form>`;
  async function finish(choice) {
    if (!choice && dirty(form)) {
      prompt.returnValue = '';
      prompt.showModal();
      await new Promise(resolve => prompt.addEventListener('close', resolve, { once: true }));
      choice = prompt.returnValue;
      if (!choice) { lastField?.focus(); return false; }
    }
    if (choice === 'save') {
      savingChanges = dirty(form);
      await saveChanges();
    } else d.close();
    return !d.open;
  }
  const dismiss = choice => decision ??= finish(choice).finally(() => { decision = null; savingChanges = false; });
  d.leave = async next => {
    if (next === from && position() === entry) return LATE;
    const mine = turn;
    if (await dismiss()) return true;
    if (mine !== turn) return LATE;
    const steps = entry - position();
    if (steps) history.go(steps);
    else history.replaceState(history.state, '', from);
    return LATE;
  };
  const warn = e => { if (d.open && (savingChanges || dirty(form))) e.preventDefault(); };
  addEventListener('beforeunload', warn);
  d.addEventListener('close', () => {
    removeEventListener('beforeunload', warn);
    d.oncancel = d.leave = null;
  }, { once: true });
  d.oncancel = e => {
    if (e.defaultPrevented) return;
    e.preventDefault();
    dismiss();
  };
  return dismiss;
}
let settingsSeq = 0;
async function seriesSettingsSheet(root, s, u, onSaved) {
  const seq = ++settingsSeq;
  const [rel, profs, svcOpts] = await Promise.all([
    api(`/api/series/${s.tvdbId}/release`).catch(() => null),
    u.service ? api(`/api/profiles/${encodeURIComponent(u.service)}`).catch(() => ({ profiles: [] })) : { profiles: [] },
    u.service ? api(`/api/services/${encodeURIComponent(u.service)}`).catch(() => []) : [],
  ]);
  if (!root.isConnected || seq !== settingsSeq) return;
  const eeSpecs = explicitEmptySpecs(S?.dl_options), eeSkip = new Set(eeSpecs.map(o => o.flag));
  const hidden = () => (S.config.hidden_series || []).includes(s.tvdbId);
  const ladders = [['', 'Same as Service / Default'], ['off', 'Off'], ...(S.config.quality_ladders || []).map(l => [l.name, l.name])];
  const svcs = [['', 'None'], ...[...(S.services || [])].sort((a, b) => svc(a).localeCompare(svc(b))).map(t => [t, svc(t)])];
  const sel = (name, label, choices, cur) => `<div class="fcell"><label for="ss-${name}">${label}</label><select class="field" id="ss-${name}" name="${name}">${
    choices.map(([v, l]) => `<option value="${esc(v)}" ${v === (cur || '') ? 'selected' : ''}>${esc(l)}</option>`).join('')}</select></div>`;
  const tog = (name, label, checked) => `<label class="cell"><span>${label}</span><input class="switch" type="checkbox" role="switch" name="${name}" ${checked ? 'checked' : ''}></label>`;
  const bc = u.broadcast || {}, fb = u.fallback || {};
  const sug = rel?.suggestion ? `<div class="cell"><div><div class="t">Learned Release Time</div><div class="s">${esc(rel.suggestion.time)} (day ${
    esc(rel.suggestion.day ?? 0)}, ${rel.seen} seen)</div></div><button class="btn sm" type="button" data-apply-rel>Apply</button></div>` : '';
  const profNote = profs.profiles?.length ? `Known: ${profs.profiles.join(', ')}` : '';
  const svcOptNote = Array.isArray(svcOpts) && svcOpts.length ? `Flags: ${svcOpts.slice(0, 6).map(o => o.flag).join(', ')}` : '';
  const origSince = (u.since || '').slice(0, 10), dayNames = ['monday', 'tuesday', 'wednesday', 'thursday', 'friday', 'saturday', 'sunday'];
  const bcDaysVal = Array.isArray(bc.days) ? bc.days.map(x => dayNames[x]?.slice(0, 3) ?? x).join(', ') : '';
  const dlOnlyVal = u.download_only === true ? 'true' : u.download_only === false ? 'false' : '';
  const upPrioVal = u.upgrade_by_service_priority === true ? 'true' : u.upgrade_by_service_priority === false ? 'false' : '';
  const section = title => `<details class="group"><summary class="cell go">${title}${ic('chev', 'chev')}</summary>`;
  const body = `<div class="group">${tog('hide_schedule', 'Hide from Schedule', hidden())}
    ${field('since', 'Download Since', { value: origSince, attrs: 'placeholder="YYYY-MM-DD"' })}
    ${sel('ladder', 'Quality Priority', ladders, u.ladder)}
    ${tog('skip_upgrades', 'Skip Quality Upgrades', !!u.skip_upgrades)}
    ${sel('upgrade_by_service_priority', 'Upgrade for Higher-Priority Service', [['', 'Inherit Global'], ['true', 'On'], ['false', 'Off']], upPrioVal)}
    ${sel('download_only', 'Download Only', [['', 'Inherit Global'], ['true', 'Download Only'], ['false', 'Import to Sonarr']], dlOnlyVal)}</div>
    ${section('Audio & Subtitles')}
    ${field('audio_accept', 'Accepted Audio Languages', { value: u.audio_accept || '', attrs: 'placeholder="en, fr"' })}
    ${field('audio_prefer', 'Preferred Audio Language', { value: u.audio_prefer || '', attrs: 'placeholder="en"' })}
    ${field('subs_accept', 'Accepted Subtitles', { value: u.subs_accept || '', attrs: 'placeholder="en"' })}</details>
    ${section('Release Schedule')}
    ${field('release_time', 'Release Time', { value: u.release_time || '', attrs: 'placeholder="23:30"' })}
    ${field('release_zone', 'Release Time Zone', { value: u.release_zone || '', attrs: 'placeholder="Local" autocapitalize="off" spellcheck="false"' })}
    ${field('release_day', 'Release Day Offset', { value: String(u.release_day ?? 0), type: 'number', attrs: 'min="-14" max="1"' })}
    ${field('release_gap', 'Gap Between Episodes (min)', { value: String(u.release_gap ?? 0), type: 'number', attrs: 'min="0" max="600"' })}${sug}</details>
    ${section('Broadcast Schedule')}
    ${field('bc_start', 'First Episode Date', { value: bc.start || '', attrs: 'placeholder="YYYY-MM-DD"' })}
    ${field('bc_from', 'First Episode Code', { value: bc.from || '', attrs: 'placeholder="S01E01"' })}
    ${field('bc_time', 'Broadcast Time', { value: bc.time || '', attrs: 'placeholder="20:00"' })}
    ${sel('bc_every', 'Cadence', [['weekly', 'Weekly'], ['daily', 'Daily']], bc.every || 'weekly')}
    ${field('bc_days', 'Days (mon, tue...)', { value: bcDaysVal, attrs: 'placeholder="mon, thu"' })}
    ${field('bc_per', 'Episodes per Evening', { value: bc.per_evening ? String(bc.per_evening) : '', type: 'number', attrs: 'min="1" max="9"' })}
    ${field('bc_gap', 'Minutes Between Episodes', { value: bc.gap ? String(bc.gap) : '', type: 'number', attrs: 'min="0" max="600"' })}</details>
    ${section('Episode Numbering')}
    ${field('season_offset', 'Season Offset', { value: String(u.season_offset ?? 0), type: 'number' })}
    ${field('season_offset_from', 'Season Offset From', { value: String(u.season_offset_from ?? 1), type: 'number', attrs: 'min="1"' })}
    ${field('episode_offset', 'Episode Offset', { value: String(u.episode_offset ?? 0), type: 'number' })}
    ${field('season_map', 'Season Map (sonarr: service)', { type: 'textarea', value: fmtKV(u.season_map) })}
    ${field('episode_map', 'Episode Map (S01E01: S01E02)', { type: 'textarea', value: fmtKV(u.episode_map) })}
    ${field('parts', 'Parts per Episode', { value: u.parts ? String(u.parts) : '', type: 'number', attrs: 'min="0" max="4"' })}
    ${tog('join_parts', 'Join Multi-Part Episodes', u.join_parts !== false)}
    ${tog('programmes', 'Each Episode Is Own Programme', !!u.programmes)}
    ${field('programme_map', 'Programme Map (S01E01: url)', { type: 'textarea', value: fmtKV(u.programme_map) })}
    ${field('season_pages', 'Season Pages (season: service|url)', { type: 'textarea',
      value: Object.entries(u.season_pages || {}).map(([k, v]) => `${k}: ${v.service ? `${v.service}|` : ''}${v.url || ''}`).join('\n') })}
    </details>
    ${section('Naming')}
    ${sel('episode_name', 'Episode Title Mode', [['joined', 'Joined Parts'], ['keep', 'Keep Service Title'], ['always', 'Always Service Title']], u.episode_name || 'joined')}
    ${field('file_name', 'File Name Pattern', { value: u.file_name || '' })}
    <div class="cell"><div><div class="t">Sonarr Episode Titles</div><div class="s">Switch titles to your country language</div></div>
      <button class="btn sm" type="button" data-local-lang>Use Local Titles</button></div></details>
    ${section('Download Options')}
    ${field('options', 'Download Options (--flag value)', { type: 'textarea', value: fmtOpts(u.options, eeSkip) })}
    ${explicitEmptyFields('ser', u.options, eeSpecs)}</details>
    ${section('Service Overrides')}
    ${field('service_options', 'Service Options (--flag value)', { type: 'textarea', value: fmtOpts(u.service_options), note: svcOptNote })}
    ${field('fallback_profiles', 'Fallback Profiles', { value: u.fallback_profiles || '', note: profNote })}
    ${sel('fb_service', 'Fallback Service', svcs, fb.service)}
    ${field('fb_title', 'Fallback Title / URL', { value: fb.title || '' })}</details>
    ${section('Sonarr Overrides')}
    ${tog('main_off', 'Skip Main Sonarr (Extra Sonarrs Only)', !!u.main_off)}
    ${field('ser_sonarrs', 'Per-Sonarr Overrides (JSON)', { type: 'textarea', value: u.sonarrs ? JSON.stringify(u.sonarrs, null, 2) : '' })}</details>`;
  const from = location.hash;
  const changedFields = current => Object.keys({ ...saved, ...current }).filter(name => name !== 'hide_schedule' && saved[name] !== current[name]);
  const dirty = form => form.elements.hide_schedule.checked !== hidden() || changedFields(values(form)).length;
  const d = sheet(`${s.title} Settings`, `<div class="series-settings">${body}</div>`, {
    action: 'Save',
    protect: (d, form, send) => protectSeriesSettings(d, form, send, dirty),
    submit: async () => {
      const g = n => form.elements[n]?.value ?? '';
      form.querySelectorAll('[aria-invalid="true"]').forEach(unmark);
      const invalid = (el, message) => {
        if (el.hasAttribute('aria-invalid')) return;
        const group = el.closest('details'), id = `${el.id}-error`;
        if (group) group.open = true;
        el.setAttribute('aria-invalid', 'true');
        el.setAttribute('aria-describedby', id);
        el.closest('.fcell').insertAdjacentHTML('beforeend', `<p class="fnote bad" role="alert" id="${esc(id)}">${ic('alert')}${esc(message)}</p>`);
      };
      const reveal = el => {
        el.focus({ preventScroll: true });
        el.closest('.fcell').scrollIntoView({ block: 'center' });
        return LATE;
      };
      for (const el of form.querySelectorAll(':invalid')) invalid(el, el.validationMessage);
      const options = collectOpts(form, g('options'), 'ser', eeSpecs, invalid);
      const hideNow = form.elements.hide_schedule.checked;
      const season_pages = {};
      for (const [k, raw] of Object.entries(parseKV(g('season_pages')))) {
        const [p1, p2] = raw.split('|').map(x => x.trim()), prevSp = u.season_pages?.[k];
        season_pages[k] = { ...(prevSp?.season ? { season: prevSp.season } : {}), ...(p2 ? { service: p1, url: p2 } : { url: p1 }) };
      }
      const current = values(form), changes = {};
      const changed = changedFields(current);
      const bcStart = g('bc_start').trim(), bcTime = g('bc_time').trim(), days = g('bc_days').trim().toLowerCase();
      const bcDays = days.split(/[,\s]+/).filter(Boolean).map(token =>
        /^[0-6]$/.test(token) ? Number(token) : dayNames.findIndex(day => day === token || day.slice(0, 3) === token));
      const scheduling = bcStart || bcTime || days || changed.some(name => name.startsWith('bc_') && g(name).trim());
      const broadcast = scheduling ? { ...bc, start: bcStart, from: g('bc_from').trim() || bc.from || 'S01E01',
        time: bcTime, every: g('bc_every') || 'weekly', days: bcDays, per_evening: Number(g('bc_per') || 1), gap: Number(g('bc_gap') || 0) } : null;
      if (broadcast && !bcStart) invalid(form.elements.bc_start, 'Enter the first episode date.');
      if (broadcast && !bcTime) invalid(form.elements.bc_time, 'Enter the broadcast time.');
      if (days && (!bcDays.length || bcDays.includes(-1))) invalid(form.elements.bc_days, 'Enter days such as mon, thu or numbers from 0 to 6.');
      const fallback = g('fb_service') || g('fb_title').trim() ? { ...fb, service: g('fb_service'), title: g('fb_title').trim(),
        options: fb.options || {}, service_options: fb.service_options || {} } : null;
      if (fallback && !fallback.service) invalid(form.elements.fb_service, 'Choose a fallback service.');
      if (fallback && !fallback.title) invalid(form.elements.fb_title, 'Enter the fallback title or URL.');
      let sonarrs = null;
      if (g('ser_sonarrs').trim()) {
        try {
          sonarrs = JSON.parse(g('ser_sonarrs'));
          const isMap = v => v && typeof v === 'object' && !Array.isArray(v);
          if (!isMap(sonarrs) || !Object.values(sonarrs).every(isMap)) invalid(form.elements.ser_sonarrs, 'Use a JSON object with settings for each Sonarr.');
        } catch { invalid(form.elements.ser_sonarrs, 'Per-Sonarr Overrides must be valid JSON'); }
      }
      const dlOnly = g('download_only'), upPrio = g('upgrade_by_service_priority'), sinceIn = g('since').trim();
      const edits = {
        since: sinceIn === origSince ? u.since : sinceIn,
        release_time: g('release_time').trim(),
        release_zone: g('release_zone').trim(),
        release_day: Number(g('release_day') || 0),
        release_gap: Number(g('release_gap') || 0),
        broadcast,
        ladder: g('ladder'),
        skip_upgrades: form.elements.skip_upgrades.checked,
        upgrade_by_service_priority: upPrio === 'true' ? true : upPrio === 'false' ? false : null,
        download_only: dlOnly === 'true' ? true : dlOnly === 'false' ? false : null,
        audio_accept: g('audio_accept').trim(),
        audio_prefer: g('audio_prefer').trim(),
        subs_accept: g('subs_accept').trim(),
        season_offset: Number(g('season_offset') || 0),
        season_offset_from: Number(g('season_offset_from') || 1),
        episode_offset: Number(g('episode_offset') || 0),
        season_map: parseKV(g('season_map')),
        episode_map: parseKV(g('episode_map')),
        parts: Number(g('parts') || 0) || null,
        join_parts: form.elements.join_parts.checked,
        episode_name: g('episode_name') || 'joined',
        file_name: g('file_name').trim(),
        programmes: form.elements.programmes.checked,
        programme_map: parseKV(g('programme_map')),
        season_pages,
        options,
        service_options: {},
        fallback_profiles: g('fallback_profiles').trim(),
        fallback,
        main_off: form.elements.main_off.checked,
        sonarrs,
      };
      for (const name of changed) {
        const key = name.startsWith('bc_') ? 'broadcast' : name.startsWith('fb_') ? 'fallback'
          : name === 'ser_sonarrs' ? 'sonarrs' : name.startsWith('ser_') ? 'options' : name;
        changes[key] = edits[key];
      }
      if ('release_zone' in changes || 'release_time' in changes) {
        changes.release_time = edits.release_time;
        changes.release_zone = edits.release_zone;
      }
      for (const input of form.querySelectorAll('[data-ee-val]:enabled')) {
        const flag = input.dataset.eeVal;
        if (initial[input.name] === input.value) options[flag] = u.options[flag];
      }
      for (const name of Object.keys(changes)) {
        if (name === 'options' || name === 'service_options') {
          for (const [flag, value] of Object.entries(u[name] || {})) {
            if (value === '' && !Object.hasOwn(changes[name], flag)) changes[name][flag] = value;
          }
          const original = new Set(initial[name].split('\n')), seen = new Set();
          for (const line of current[name].split('\n')) {
            if (!line.trim()) continue;
            const [, flag, value] = line.trim().match(/^(-\S+)(?:\s+(.*))?$/) || [];
            if (!flag || seen.has(flag)) {
              invalid(form.elements[name], 'Use one distinct flag per line, starting with a dash.');
              break;
            }
            seen.add(flag);
            changes[name][flag] = original.has(line) ? u[name][flag] : value ?? true;
          }
        } else if (name.endsWith('_map') || name === 'season_pages') {
          const lines = current[name].split('\n').filter(line => line.trim());
          if (Object.keys(changes[name]).length !== lines.length) invalid(form.elements[name], 'Use one key and value per line, separated by a colon or equals sign.');
        }
      }
      const first = form.querySelector('[aria-invalid="true"]');
      if (first) return reveal(first);
      const panel = form.querySelector('.series-settings');
      form.querySelector('.primary').focus();
      panel.inert = true;
      try { S.config = await save(S.config, `series:${s.tvdbId}`, changes); }
      catch (error) {
        panel.inert = false;
        if (error.status !== 400 || !form.isConnected || !d.open) throw error;
        const fields = changed.map(name => form.elements[name]).filter(el => !el.disabled && el.type !== 'checkbox');
        const subject = error.message.toLowerCase().replace(/^the /, '').split(' of ')[0];
        const aliases = {
          'audio upgrade language': 'audio_prefer', 'required subtitle languages': 'subs_accept', 'start date': 'since',
          'episode table': 'episode_map', 'season numbers': 'season_map', 'programme urls': 'programme_map', 'fallback url': 'fb_title',
        };
        if (subject === 'broadcast schedule') {
          const reason = error.message.split(': ')[1] || '';
          if (reason.startsWith('its time')) aliases[subject] = 'bc_time';
          else if (reason.startsWith('pick the day')) aliases[subject] = 'bc_start';
          else if (reason.startsWith('its first episode')) aliases[subject] = 'bc_from';
        }
        const named = fields.find(el => el.name === aliases[subject] || el.labels[0]?.textContent.toLowerCase() === subject);
        const typed = fields.filter(el => el.localName !== 'select');
        const target = named || (fields.length === 1 ? fields[0] : typed.length === 1 && typed[0]);
        if (target) {
          invalid(target, error.message);
          return reveal(target);
        }
        for (const input of fields) {
          const group = input.closest('details');
          if (group) group.open = true;
        }
        throw error;
      }
      saved = current;
      if (hideNow !== hidden()) {
        try {
          S.config.hidden_series = await api('/api/hidden', { tvdbId: s.tvdbId, hidden: hideNow });
        } catch (err) {
          panel.inert = false;
          const message = `Series settings saved, but Hide from Schedule failed: ${err.message}`;
          panel.insertAdjacentHTML('beforebegin', `<p class="fnote bad" id="sheet-err" role="alert">${ic('alert')}${esc(message)}</p>`);
          form.elements.hide_schedule.focus();
          return LATE;
        }
      }
      if (dirty(form)) {
        panel.inert = false;
        return LATE;
      }
      if (root.isConnected && d.open) say('Saved');
    },
  });
  const form = d.querySelector('form'), initial = values(form);
  let saved = initial, applies = 0;
  d.addEventListener('close', () => { if (saved !== initial && root.isConnected && location.hash === from) onSaved(); }, { once: true });
  form.addEventListener('change', e => syncExplicitEmpty(e.target));
  form.addEventListener('click', async e => {
    const b = e.target.closest('button');
    if (b?.matches('[data-apply-rel]')) {  // learnt on the saved zone's clock: on one typed since, asked again on that one
      const field = d.querySelector('[name="release_zone"]'), zone = field.value.trim(), n = ++applies;
      const ask = `/api/series/${s.tvdbId}/release?zone=${encodeURIComponent(zone)}`;
      const got = zone === (u.release_zone || '') ? rel.suggestion : (await api(ask).catch(err => say(err.message)))?.suggestion;
      if (!got || n !== applies || !d.open || !field.isConnected || zone !== field.value.trim()) return;  // a later Apply, closed sheet, or zone typed since wins
      d.querySelector('[name="release_time"]').value = got.time;
      d.querySelector('[name="release_day"]').value = String(got.day ?? 0);
      say('Applied learned release time');
    }
    if (b?.matches('[data-local-lang]')) {
      busy(b, 'Updating', async () => {
        try {
          const r = await api(`/api/series/${s.tvdbId}/language`, {});
          if (d.open && b.isConnected) say(`Sonarr language set to ${r.language}`);
        } catch (err) { if (root.isConnected) say(err.message); }
        return LATE;
      });
    }
  });
}
/* ---------- Detail: Next + collapsed Seasons left; Service (+ Stop Managing) + Missing right ---------- */
function detail(root, s, u, watch, onLeave) {
  const sent = new Set(), where = home(s), openSeasons = new Set();
  let h = S.health[s.tvdbId], eps = null, epMap = new Map(), err = '', cardMap = new Map(), asked = 0, U = null, all = null, scan = null, ours = false;
  let scanError = '';
  const key = JSON.stringify([s.tvdbId, where, u]), snapshot = cache.detail?.key === key ? cache.detail : { key };
  const qt = qualityTracker(root, s, u, where, () => eps, () => draw());
  const missing = () => unmonitored(s) ? [] : (eps || []).filter(e => e.seasonNumber > 0 && e.monitored && !e.hasFile && due(s.tvdbId, e));
  const idle = () => missing().filter(e => !trail(e, cardMap, sent));
  const checked = p => p ? `<div><div>${listed(p.titles)}</div><div class="s">Checked ${when(p.checked)}</div></div>`
    : '<div><div>Listing</div><div class="s">Not checked yet</div></div>';
  const refused = message => `<div><div class="status bad">${glyph('bad', 'x')}Check Failed</div><div class="s">${esc(message)}</div></div>`;
  const banner = () => (h ? `<div class="group"><div class="banner">${glyph('bad lg', 'bang')}
    <div><div class="t">Last ${h.failing} Downloads Failed</div><div class="s">${esc(h.cause)}</div></div><span></span></div></div>` : '') + holdOf(s, u);
  const multiSrc = u.sources?.length > 1;
  const svcSub = multiSrc ? effectiveOrder(u.sources, u.service_priority).map(x => svc(x.service)).join(' · ')
    : String(u.title).replace(/^https?:\/\//, '');
  const svcTrail = multiSrc ? plural(u.sources.length, 'service', 'services') : svc(u.service);
  paint(root, `${hero(s, '')}<div class="cols"><div data-col="left"><div data-k="health">${banner()}</div><div data-k="next"></div><div data-k="seasons"></div></div>
    <div data-col="right"><div class="sec"><h2>Service</h2></div><div data-ask></div><div class="group">
    <a class="cell" href="#/series/${s.tvdbId}/setup"><div><div class="t">${multiSrc ? 'Services' : 'Service'}</div><div class="s ell">${esc(svcSub)}</div></div>
    <span class="trail">${esc(svcTrail)}${ic('chev', 'chev')}</span></a><div class="cell"><div data-listing><i class="sk"></i><i class="sk"></i></div>
    <div class="trail svc-acts"><button class="btn sm" type="button" data-check>Check Episodes</button>
    <button class="btn sm danger" type="button" data-stop>Stop Managing</button></div></div>
    <button class="cell go" type="button" data-ser-settings><span>Series Settings</span><span class="trail">${ic('chev', 'chev')}</span></button></div>
    <div data-k="missing"></div></div></div>`);
  more(root);
  const at = k => root.querySelector(`[data-k="${k}"]`), listing = root.querySelector('[data-listing]');
  const retry = () => ({ sonarr: where.sonarr, retry: !!h });
  const seasonTrail = e => {
    const up = qt.listing.episodes.get(e.id).upgrade;
    const verb = up ? 'Upgrade' : 'Redownload';
    return trail(e, cardMap, sent) || (up?.running ? '<span class="status">Downloading</span>' : e.hasFile
      ? `<button class="btn sm" type="button" data-redl="${e.id}" aria-label="${verb} ${esc(s.title)} ${code(e)}">${verb}</button>`
      : aired(e) ? `<button class="btn sm" type="button" data-dl="${e.id}" aria-label="Download ${esc(s.title)} ${code(e)}">Download</button>`
      : `<span class="quiet">${e.airDateUtc ? later(release(s.tvdbId, e.airDateUtc)) : 'TBA'}</span>`);
  };
  const seasonRow = e => {
    const { services } = qt.listing.episodes.get(e.id);
    return `<div class="ep ${e.hasFile ? 'disk' : !aired(e) ? 'dim' : ''}">${still(e, s)}<div><div class="t">${esc(e.title)}</div><div class="s">${epMeta(e)}</div>
      ${onDisk(e)}<span data-offers>${availLine(services, e.file?.height, trail(e, cardMap, sent))}</span></div>
      <div class="trail" data-sep="${e.id}">${seasonTrail(e)}</div></div>`;
  };
  const drawSeasons = () => {
    if (!eps) return fill(at('seasons'), `<div class="sec"><h2>Seasons</h2></div>${skeleton(3)}`);
    const bySeason = Map.groupBy(eps, e => e.seasonNumber), nums = [...bySeason.keys()].sort((a, b) => b - a);
    if (!nums.length) return fill(at('seasons'), '');
    const blocks = nums.map(n => {
      const list = bySeason.get(n), onDisk = list.filter(e => e.hasFile).length;
      const missIds = list.filter(e => e.monitored && !e.hasFile && due(s.tvdbId, e) && !trail(e, cardMap, sent)).map(e => e.id);
      const isOpen = openSeasons.has(n), label = n ? `Season ${n}` : 'Specials';
      const season = qt.listing.seasons.get(n), badge = seasonPills(season, qt.checking.has(n));
      return `<div class="group"><button class="cell s-head" type="button" data-season-toggle="${n}" aria-expanded="${isOpen}" aria-controls="sp-${n}">
        <div><div class="t">${label}</div><div class="s">${onDisk} of ${list.length} on disk</div></div>
        <span class="trail">${serviceLogos(season.services)}${ic('chev', 'chev')}</span>${badge}</button>
        <div class="s-panel" id="sp-${n}" data-season-panel="${n}" ${isOpen ? '' : 'hidden'}>
        ${missIds.length ? `<div class="s-bar"><span class="quiet">${plural(missIds.length, 'missing episode', 'missing episodes')}</span>
          <button class="btn sm primary" type="button" data-dl-season="${n}">${ic('down')}Download Missing</button></div>` : ''}
        <div class="eps">${list.map(seasonRow).join('')}</div></div></div>`;
    }).join('');
    fill(at('seasons'), `<div class="sec"><h2>Seasons</h2></div>${blocks}`);
  };
  const refresh = () => {
    if (!root.isConnected) return;
    const n = idle().length, act = h ? `${ic('retry')}Retry` : `${ic('down')}Download ${plural(n, 'Episode', 'Episodes')}`;
    fill(at('acts'), `${n ? `<button class="btn primary lg" type="button" data-all>${act}</button>` : ''}
      <a class="btn lg ${n || !eps ? '' : 'primary'}" href="#/series/${s.tvdbId}/episodes">All Episodes</a>${serviceLogos(qt.listing.services)}`);
    fill(at('up'), up());
    root.querySelectorAll('[data-ep]').forEach(el => {
      const ep = epMap.get(+el.dataset.ep);
      if (ep) fill(el, trail(ep, cardMap, sent) || `<button class="btn sm" type="button" data-dl="${el.dataset.ep}" aria-label="${h ? 'Retry' : 'Download'} ${esc(s.title)} ${el.dataset.sx}">${
        h ? `${ic('retry')}Retry` : 'Download'}</button>`);
    });
    if (eps) root.querySelectorAll('[data-sep]').forEach(el => {
      const ep = epMap.get(+el.dataset.sep);
      if (!ep) return;
      const { services, upgrade } = qt.listing.episodes.get(ep.id);
      if (upgrade) fill(el.previousElementSibling.querySelector('[data-offers]'), availLine(services, ep.file?.height, trail(ep, cardMap, sent)));
      fill(el, seasonTrail(ep));
    });
  };
  const up = () => {
    // this Sonarr's check of it: by name, or the one asked from here before it names a series
    if (scan?.running && scan.sonarr === where.sonarr && (scan.series === s.title || ours && !scan.series)) return `<span class="sec-acts">
      <span class="status"><span class="spin" aria-hidden="true"></span>${scan.stopping ? 'Stopping' : 'Checking for Upgrades'}</span>
      <button class="btn sm" type="button" data-upstop ${scan.stopping ? 'disabled' : ''}>Stop</button></span>`;
    const n = (U?.items || []).filter(i => qt.listing.episodes.get(i.episodeId)?.upgrade && !i.running && !sent.has(i.episodeId) && !cardMap.has(i.episodeId)).length;
    if (n) return `<a class="jump" href="#/series/${s.tvdbId}/episodes">${plural(n, 'Upgrade', 'Upgrades')}${ic('chev')}</a>`;
    // never checked: not by its own check, nor a full check since it was set up (one with nothing to better leaves it unlisted)
    const never = U && !U.scanned && (!all?.checked || (u.since || '') > all.checked);
    return never && !noLadder(s, u) ? '<button class="btn sm" type="button" data-upcheck>Check for Upgrades</button>' : '';
  };
  const upgrades = upgradesOf(root, s, (answer, whole) => {
    // a check asked from here: its end is said; stopped if it was seen stopping (the file's stopped may be an older check's)
    const ended = ours && !whole.scan.running, stopped = scan?.stopping;
    U = answer, all = whole, scan = whole.scan, ours = ours && !ended;
    qt.setUpgrades(U.items);
    if (ended) say(stopped ? 'Check stopped' : U.items.length ? `${plural(U.items.length, 'upgrade', 'upgrades')} found`
      : whole.errors ? 'Check incomplete' : 'No upgrades found');  // as Upgrades says it
  }, onLeave);
  const draw = () => {
    const rows = missing(), e = eps && nextEp(eps, s.tvdbId), r = e && release(s.tvdbId, e.airDateUtc);
    const issue = scanError ? `<p class="fnote bad">${ic('alert')}${esc(scanError)}</p>` : '';
    fill(at('missing'), unmonitored(s) ? '' : err ? `<div class="sec"><h2>Missing</h2></div><div class="group"><div class="inline-err">${ic('alert')}<span>${esc(err)}</span></div>
      <button class="cell go" type="button" data-again>Try Again</button></div>`
      : !eps ? `<div class="sec"><h2>Missing</h2></div>${skEps(3)}`
      : rows.length ? `<div class="sec"><h2>Missing <span class="n num" aria-hidden="true">${rows.length}</span></h2><span data-k="up"></span></div>${issue}<div class="eps">${rows.map(e => {
        const av = qt.listing.episodes.get(e.id).services;
        return `<div class="ep">${still(e, s)}<div><div class="t">${esc(e.title)}</div><div class="s">${epMeta(e)}</div>${availLine(av)}</div>
        <div class="trail" data-ep="${e.id}" data-sx="${code(e)}"></div></div>`;
      }).join('')}</div>`
      : `<div class="sec"><h2>Missing</h2><span data-k="up"></span></div>${issue}<p class="quiet">${!eps.length ? 'No Episodes in Sonarr'
        : eps.some(aired) ? 'Every aired episode is in Sonarr.' : 'No episodes have aired'}</p>`);
    fill(at('next'), r ? `<div class="sec"><h2>Next</h2></div><div class="group"><div class="cell"><div><div class="t">${epLine(code(e), e.title)}</div>
      <div class="s">${later(r)}</div></div></div></div>` : '');
    drawSeasons();
    refresh();
  };
  const setEpisodes = answer => {
    eps = answer;
    epMap = new Map(answer.map(e => [e.id, e]));
    qt.rebuild();
  };
  const load = () => {
    const mine = ++asked;  // the latest read wins: an older list answered late is dropped
    err = '';
    draw();
    episodesOf(s).then(answer => {
      if (mine !== asked || !root.isConnected) return;
      setEpisodes(answer);
      snapshot.eps = answer;
      cache.detail = snapshot;
    }, e => { if (mine === asked) { err = e.message; eps = null; delete snapshot.eps; } })
      .then(() => { if (mine === asked && root.isConnected) { draw(); qt.auto(); } });
  };
  // A run that ended may have ended a failing streak: the failures are read again
  const healthy = () => api('/api/ui/health').then(all => {
    if (!root.isConnected) return;
    S.health = all;
    h = all[s.tvdbId];
    fill(at('health'), banner());
    refresh();
  }, () => {});
  follow(watch, s, sent, (c, ended) => {
    cardMap = firstCards(c);
    if (!ended) return refresh();
    load();
    healthy();
    upgrades();  // a file replaced is no longer an upgrade
  });
  if (snapshot.eps) setEpisodes(snapshot.eps);
  load();
  upgrades();
  root.addEventListener('click', async e => {
    const t = e.target.closest('button');
    if (t?.matches('[data-again]')) eps = null, load();
    if (t?.matches('[data-dl]')) download([[[+t.dataset.dl], retry()]], t, sent, refresh);
    if (t?.matches('[data-redl]')) {
      const id = +t.dataset.redl, ep = epMap.get(id), up = qt.listing.episodes.get(id).upgrade;
      const fid = up?.episodeFileId || ep.episodeFileId, verb = up ? 'Upgrade' : 'Replace';
      const note = up ? `\n${upgradeLabel(up, u, ep)}` : replaceNote(qt.listing, [ep]);
      if (!await confirmed(`${verb} ${code(ep)}?`, verb, `Replaces the file on disk of ${code(ep)} ${ep.title}.${note}`) || !root.isConnected) return;
      const current = qt.listing.episodes.get(id)?.upgrade;
      if (!sameUpgrade(up, current) || trail(ep, cardMap, sent) || !epMap.get(id)?.hasFile || epMap.get(id).episodeFileId !== ep.episodeFileId) {
        say(`${code(ep)} changed. Review it again before replacing it.`, root);
        return;
      }
      const btn = t.isConnected ? t : root.querySelector(`[data-redl="${id}"]`);
      const options = { sonarr: where.sonarr, replace: true, service: up?.decision ? '' : up?.service, upgrade: !!up?.decision, ...(fid ? { files: () => ({ [id]: fid }) } : {}) };
      download([[[id], options]], btn, sent, refresh, root);
    }
    if (t?.dataset.dlSeason != null) {
      const n = +t.dataset.dlSeason;
      const ids = (eps || []).filter(x => x.seasonNumber === n && x.monitored && !x.hasFile && due(s.tvdbId, x) && !trail(x, cardMap, sent)).map(x => x.id);
      download([[ids, retry()]], t, sent, refresh);
    }
    if (t?.dataset.seasonToggle != null) {
      const n = +t.dataset.seasonToggle;
      openSeasons.has(n) ? openSeasons.delete(n) : openSeasons.add(n);
      drawSeasons();
      root.querySelector(`[data-season-toggle="${n}"]`)?.focus();
    }
    if (t?.matches('[data-ser-settings]')) seriesSettingsSheet(root, s, S.config.series[s.tvdbId] || u, redraw);
    if (t?.matches('[data-all]')) download([[idle().map(e => e.id), retry()]], t, sent, refresh);
    for (const [k, path] of [['upcheck', 'check'], ['upstop', 'stop']]) if (t?.matches(`[data-${k}]`)) busy(t, k === 'upcheck' ? 'Checking' : 'Stopping', async () => {
      scanError = '';
      unoops(t.closest('.sec'));
      const error = await api(`/api/upgrades/${path}`, path === 'stop' ? {} : { series: [s.tvdbId], ...(where.sonarr ? { sonarr: where.sonarr } : {}) })
        .then(() => null, e => e);
      if (!root.isConnected) return LATE;
      if (error) { scanError = error.message; say(scanError); draw(); }
      else ours = ours || path === 'check';
      await upgrades();
      return LATE;
    });
    if (t?.matches('[data-check]')) busy(t, 'Checking', async () => {
      const myProbe = ++probeSeq;
      const ask = { show: u, seriesId: where.id, title: s.title, tvdbId: s.tvdbId, ...(where.sonarr ? { sonarr: where.sonarr } : {}) };
      const stop = remoteAsks(root.querySelector('[data-ask]'), s, pages(u).map(p => p.service), 'Listing episodes');
      const p = await api('/api/probe', ask).catch(e => e).finally(stop);
      if (!root.isConnected || myProbe !== probeSeq) return LATE;  // left or superseded since
      listing.innerHTML = p instanceof Error ? refused(p.message) : checked(p);
      if (!(p instanceof Error)) { snapshot.probe = p; qt.checked(p); }
      say(p instanceof Error ? `Check Failed: ${p.message}` : listed(p.titles));
      return LATE;
    });
    if (t?.matches('[data-keep]')) saved(t, s.tvdbId, { sonarr_order: s.order || 'official' }, 'Numbering kept', `#/series/${s.tvdbId}`);
    if (t?.matches('[data-stop]') && await confirmed(`Stop Managing ${s.title}?`, 'Stop Managing',
      `DownStream forgets ${multiSrc ? 'its service links' : `its ${svc(u.service)} link`} and stops downloading new episodes. Episodes already in Sonarr stay.`)) {
      saved(t, s.tvdbId, null, `Stopped managing ${s.title}`, '#/series');
    }
  });
  let probeSeq = 0;
  if (recheck !== s.tvdbId) {
    const myProbe = ++probeSeq;
    if ('probe' in snapshot) listing.innerHTML = checked(snapshot.probe);
    qt.readMainListing().then(p => {
      if (!root.isConnected || myProbe !== probeSeq) return '';
      snapshot.probe = p;
      qt.loaded(p);
      return checked(p);
    }, e => myProbe === probeSeq ? refused(e.message) : '').then(html => { if (root.isConnected && myProbe === probeSeq && html) listing.innerHTML = html; });
  } else {
    recheck = 0;
    root.querySelector('[data-check]').click();
  }
}
/* ---------- Live availability across configured services (GET /api/series/{tvdb}/availability) ---------- */
function seasonRange(nums) {
  const n = [...new Set(nums.map(Number).filter(x => x > 0))].sort((a, b) => a - b), runs = [];
  for (const x of n) { const r = runs.at(-1); r && x === r[1] + 1 ? r[1] = x : runs.push([x, x]); }
  return runs.length ? `${n.length > 1 ? 'Seasons' : 'Season'} ${runs.map(([a, b]) => a === b ? a : `${a}–${b}`).join(', ')}` : '';
}
function bestVideo(seasons) {
  const qs = Object.values(seasons || {}).map(x => x?.quality).filter(q => q?.video);
  qs.sort((a, b) => (a.step ?? 999) - (b.step ?? 999) || (b.height || 0) - (a.height || 0));
  return qualityName(qs[0]?.video);
}
function availBlock(s, A, st) {
  const attached = new Set(st.sources.map(x => x.service));
  const shown = A && !(A instanceof Error) ? (A.services || []).filter(r => ['found', 'needs_auth', 'error'].includes(r.status)) : [];
  const refBtn = (tag, name, retry = false) => {
    const busySvc = st.refreshSvc === tag || st.svcQueue.includes(tag), lbl = `${retry ? 'Retry' : 'Refresh'} ${name}`;
    const body = busySvc ? `<span class="spin" aria-hidden="true"></span>${retry ? 'Retry' : ''}` : retry ? 'Retry' : ic('sync');
    return `<button type="button" class="${retry ? 'btn sm' : 'icon-btn'}" data-refresh-svc="${esc(tag)}" aria-label="${esc(lbl)}"${
      busySvc ? ' aria-busy="true" disabled' : ''}>${body}</button>`;
  };
  const row = r => {
    const tag = r.service, display = r.display_service || tag, name = r.name || svc(display);
    const err = st.rowErr[tag] || (r.status === 'found' && r.error) || '';
    const errLine = err ? `<div class="s bad">${esc(err)}</div>` : '';
    if (r.status === 'needs_auth') return `<div class="cell lead wrow">${serviceLogo(display)}
      <div><div class="t">${esc(name)}</div><div class="s">Sign in required</div>${errLine}</div><span class="trail">${refBtn(tag, name)}<a class="btn sm" data-signin
      href="#/services?signin=${encodeURIComponent(tag)}&return=${encodeURIComponent(`#/series/${s.tvdbId}/setup`)}">Sign In</a></span></div>`;
    if (r.status === 'error') return `<div class="cell lead wrow">${serviceLogo(display)}
      <div><div class="t">${esc(name)}</div><div class="s bad">${esc(err || r.error || 'Check failed')}</div></div><span class="trail">${refBtn(tag, name, true)}</span></div>`;
    const on = attached.has(tag), sub = [seasonRange(Object.keys(r.seasons || {})), bestVideo(r.seasons)].filter(Boolean).join(' · ');
    return `<div class="cell lead wrow">${serviceLogo(display)}<div><div class="t">${esc(name)}${
      r.label ? ` <span class="qpill">${esc(r.label)}</span>` : ''}</div><div class="s">${esc(sub)}</div>${errLine}</div><span class="trail">${refBtn(tag, name)}<button
      type="button" class="btn sm" data-toggle-src="${esc(tag)}" data-url="${esc(r.url || '')}" aria-pressed="${on}" aria-label="${on ? 'Added' : 'Add'} ${
      esc(name)}">${on ? `${ic('check')}Added` : 'Add'}</button></span></div>`;
  };
  const rows = !A ? `${'<div class="cell" aria-hidden="true"><div><i class="sk"></i><i class="sk"></i></div></div>'.repeat(2)}
    <span class="sr" role="status">Checking configured services</span>`
    : A instanceof Error ? `<div class="inline-err">${ic('alert')}<span>${esc(A.message)}</span></div>
      <button type="button" class="cell go" data-look><span>Try Again</span>${ic('chev', 'chev')}</button>`
    : !shown.length ? '<div class="cell"><span class="quiet">No Configured Services Found</span></div>'
    : shown.map(row).join('');
  return `<div class="sec"><h2 id="av-h">Available On</h2><button type="button" class="btn sm" data-refresh-avail ${!A ? 'disabled' : ''}>${
    ic('sync')}Refresh</button></div><div class="group">${rows}</div>`;
}
function seasonPlan(A, st) {
  if (!A || A instanceof Error) return '';
  const foundCount = (A.services || []).filter(r => r.status === 'found').length;
  if (st.sources.length < 2 && foundCount < 2) return '';
  const raw = A.winners || A.configured_winners || {};
  const attached = st.sources.length >= 2 ? new Set(st.sources.map(x => x.service)) : null;
  const nums = Object.keys(raw).map(Number).filter(n => n > 0).sort((a, b) => a - b), groups = [];
  for (const n of nums) {
    const entry = raw[String(n)];
    const w = attached ? [entry, ...(entry?.alternatives || [])].find(c => c && attached.has(c.service)) : entry;
    if (!w?.service) continue;
    const last = groups.at(-1), display = w.display_service || '', name = w.name || svc(display || w.service), video = qualityName(w.video);
    if (last && n === last.to + 1 && w.service === last.service && display === last.display && video === last.video) last.to = n;
    else groups.push({ from: n, to: n, service: w.service, display, name, video });
  }
  if (!groups.length) return '';
  return `<div class="sec"><h2 id="sp-h">Season Plan</h2></div><div class="group">${groups.map(g => {
    const range = g.from === g.to ? `Season ${g.from}` : `Seasons ${g.from}–${g.to}`;
    return `<div class="cell"><div class="t">${esc(range)}: ${esc(g.name)}${g.video ? ` · ${esc(g.video)}` : ''}</div></div>`;
  }).join('')}</div>`;
}
/* ---------- Set up a series in four steps: its service, its page there, what the service lists, then managing it ---------- */
const URLISH = /^https?:\/\//i;
const SRC_OWN = ['service', 'title', 'service_options', 'season_map', 'season_offset', 'season_offset_from',
  'episode_offset', 'episode_map', 'season_pages', 'programmes', 'programme_map', 'fallback_profiles', 'ladder'];
const pickSrc = o => Object.fromEntries(SRC_OWN.filter(k => {
  const v = o?.[k];
  return v != null && v !== '' && v !== false && (typeof v !== 'object' || Object.keys(v).length > 0);
}).map(k => [k, structuredClone(o[k])]));
function setUp(root, s, u) {
  const base = S.config;
  const hadFallback = !u?.sources?.length && !!(u?.fallback?.service && u?.fallback?.title);
  const initSources = u?.sources?.length ? u.sources.map(x => structuredClone(x))
    : u?.service && u?.title ? [pickSrc(u), ...(hadFallback
      && (u.fallback.service !== u.service || u.fallback.title !== u.title) ? [pickSrc(u.fallback)] : [])] : [];
  const st = { service: u?.service || S.network_services[s.tvdbId] || '', title: u?.title || s.title, sources: initSources,
    priority: [...(u?.service_priority || [])], results: null, probe: null, numbering: '', map: '', avail: null,
    refreshSvc: '', svcQueue: [], rowErr: {}, prioPending: false, prioDirty: false, srcDirty: false };
  const kept = `ds:setup:${s.tvdbId}`;  // the form as it was when Sign In left for Services, which returns here
  try {
    const b = JSON.parse(sessionStorage.getItem(kept));
    if (typeof b?.service === 'string' && typeof b.title === 'string') st.service = b.service, st.title = b.title;
    if (Array.isArray(b?.sources)) st.sources = b.sources;
    if (Array.isArray(b?.priority)) st.priority = b.priority;
    if (b?.srcDirty) st.srcDirty = true;
    sessionStorage.removeItem(kept);
  } catch {}
  const where = home(s), checkable = () => !!(st.title.trim() || st.results?.length);
  // A search or a check is of the form as it was: once the form changes its answer is not waited for, and its button is as it was
  let drop = () => {};
  const answered = asking => Promise.race([asking.catch(e => e), new Promise(done => { drop = () => done(LATE); })]);
  const origUrls = new Map(initSources.map(x => [x.service, x.title]));
  const origUrl = tag => origUrls.get(tag) || '';
  const dropMap = x => Object.fromEntries(Object.entries(x).filter(([k]) => k !== 'season_map'));
  // Another page or service: the old one's season map is not its, in a check as in a save (a check suggests the new one's)
  const moved = () => (st.service !== u?.service || st.title.trim() !== u?.title) && { season_map: {} };
  const idle = () => !root.querySelector('[aria-busy="true"]:not([data-refresh-svc])');  // one at a time: a check and a search would answer over each other
  // The sign-in its service waits on, or '': this server's own downloader's (a bare tag), which searches and checks; a worker's signs in on its machine
  const signIn = () => S.authentication?.[st.service]?.needs_user_action ? st.service : '';
  const on = () => esc(svc(st.service)), sec = (id, h) => `<div class="sec"><h2 id="${id}">${h}</h2></div>`;
  const multi = () => (st.sources.length > 1 && !hadFallback) || (hadFallback && st.srcDirty)
    || !!u?.sources?.length || st.priority.length > 0 || !!u?.service_priority?.length;
  const canSave = () => !!st.probe || (st.sources.length > 1 && (!hadFallback || st.srcDirty))
    || ((!!u?.sources?.length || (hadFallback && st.srcDirty)) && st.sources.length >= 1)
    || (!!u && st.priority.length > 0 && st.sources.length >= 1);
  const match = (err = '') => field('title', 'Series', { value: st.title, err, attrs: 'autocomplete="off" spellcheck="false" placeholder="Title or URL"',
    trail: '<button class="btn sm">Search</button>' });
  paint(root, `${hero(s, null, u ? [`#/series/${s.tvdbId}`, s.title] : undefined)}<div class="cols"><div><section aria-labelledby="su-svc">
    ${sec('su-svc', 'Choose Service')}<div data-svc></div></section><section aria-labelledby="su-prio" data-prio hidden></section>
    <section aria-labelledby="av-h" data-where>${availBlock(s, null, st)}</section><section aria-labelledby="sp-h" data-plan hidden></section></div>
    <div><section aria-labelledby="su-match" data-match>${sec('su-match', 'Match Series')}<form class="group" novalidate>${match()}</form><div data-results></div></section>
    <div data-ask></div><div data-review></div></div></div>`);
  more(root);
  const form = root.querySelector('form'), review = root.querySelector('[data-review]');
  const drawAvail = () => {
    fill(root.querySelector('[data-where]'), availBlock(s, st.avail, st));
    const plan = root.querySelector('[data-plan]'), html = seasonPlan(st.avail, st);
    plan.hidden = !html;
    fill(plan, html);
  };
  let looks = 0;  // the latest lookup wins: row refreshes serialize through svcQueue so concurrent clicks never drop updates
  const look = (refresh = false, preview = false, service = '') => {
    if (service && st.refreshSvc) {
      if (st.refreshSvc !== service && !st.svcQueue.includes(service)) st.svcQueue.push(service), drawAvail();
      return;
    }
    if (preview && st.refreshSvc) { st.prioPending = true; return; }
    const mine = ++looks, qs = new URLSearchParams();
    if (refresh) qs.set('refresh', '1');
    if (service) qs.set('service', service);
    if (preview || st.prioDirty) qs.set('priority', st.priority.join(','));
    if (!service && !preview) st.svcQueue = [], st.rowErr = {}, st.prioPending = false, st.avail = null;
    if (service) delete st.rowErr[service];
    st.refreshSvc = service;
    if (!preview) drawAvail();
    const base = `/api/series/${s.tvdbId}/availability`;
    api(String(qs) ? `${base}?${qs}` : base).catch(e => e).then(A => {
      if (mine !== looks || !root.isConnected) return;
      st.refreshSvc = '';
      if (A instanceof Error) {
        if (service) st.rowErr[service] = A.message;
        else st.avail = A;
        say(A.message);
      } else {
        const prev = service && st.avail && !(st.avail instanceof Error) ? (st.avail.services || []).find(r => r.service === service) : null;
        const next = service ? (A?.services || []).find(r => r.service === service) : null;
        if (service && prev?.status === 'found' && next?.status === 'error') {
          st.rowErr[service] = next.error || 'Check failed';
          say(st.rowErr[service]);
        } else {
          st.avail = A;
          if (service && next?.status === 'found' && next.error) st.rowErr[service] = next.error, say(next.error);
        }
      }
      drawAvail();
      if (st.svcQueue.length) look(false, false, st.svcQueue.shift());
      else if (st.prioPending) st.prioPending = false, look(false, true);
    });
  };
  look();
  // What Save keeps of the numbering: the map suggested, typed or as it was (another page or service: none), stamped with the episode
  // order Sonarr numbers in now (sync.py order_changed) unless episode numbering stays that set-up never showed: its order stays the one to check
  const typed = () => Object.entries(parseKV(st.map)), whole = kv => kv.every(x => /^\d+$/.test(x));
  const fits = () => typed().every(whole) && typed().length === st.map.split('\n').filter(l => l.trim()).length;  // each line one season, once
  const numbered = () => {
    const unseen = u?.season_offset || u?.episode_offset || Object.keys(u?.episode_map || {}).length;
    const map = st.numbering === 'suggested' ? { ...(moved() ? {} : u?.season_map), ...st.probe.season_map }
      : st.numbering === 'edit' ? Object.fromEntries(typed().filter(whole).map(([a, b]) => [a, +b])) : null;
    return { ...moved(), ...(map ? { season_map: map, ...(unseen ? {} : { sonarr_order: s.order }) } : {}) };
  };
  const pairs = () => Object.entries(st.probe?.season_map || {});
  const summary = () => {
    const rows = st.sources.length > 1
      ? [['Services', esc(effectiveOrder(st.sources, st.priority).map(x => svc(x.service)).join(' · '))],
        ...(st.probe ? [['Numbering', pairs().length && !st.numbering ? 'Not Chosen' : numbering({ ...u, service: st.service, ...numbered() }) || 'Same as Sonarr']] : [])]
      : [['Service', on()], ['Series', esc(st.title.trim())],
        ['Numbering', pairs().length && !st.numbering ? 'Not Chosen' : numbering({ ...u, service: st.service, ...numbered() }) || 'Same as Sonarr']];
    return rows.map(([k, v]) => `<div class="cell"><div><div class="t">${k}</div><div class="s ${k === 'Series' ? 'ell' : ''}">${v}</div></div></div>`).join('');
  };
  const choice = (v, t, sub = '') => `<label class="cell lead"><input class="tick" type="radio" name="numbering" value="${v}" ${st.numbering === v ? 'checked' : ''}>
    <div><div class="t">${t}</div>${sub && `<div class="s">${sub}</div>`}</div><span></span></label>`;
  const draw = () => {
    const p = st.probe, R = st.results, k = signIn(), ordered = effectiveOrder(st.sources, st.priority);
    fill(root.querySelector('[data-svc]'), `<div class="group"><button class="cell" type="button" data-pick><span class="t">Service</span><span class="trail">${st.service
      ? on() : 'Choose'}${ic('chev', 'chev')}</span></button></div>${!st.service ? '<div class="stack"><button class="btn primary block lg" type="button" data-pick>Choose Service</button></div>'
      : k ? `<div class="stack"><a class="btn primary block lg" data-signin href="#/services?signin=${encodeURIComponent(k)}&return=${encodeURIComponent(`#/series/${s.tvdbId}/setup`)}">
      Sign In to ${on()}</a></div>` : ''}`);
    const prioEl = root.querySelector('[data-prio]');
    prioEl.hidden = st.sources.length < 2;
    fill(prioEl, st.sources.length < 2 ? '' : `<div class="sec"><h2 id="su-prio">Priority Order</h2>${st.priority.length
      ? '<button type="button" class="btn sm" data-sp-reset>Use Default Order</button>' : ''}</div><div class="group">${ordered.map((src, i) =>
      `<div class="cell lead prio-row"><span class="prio-n num" aria-hidden="true">${i + 1}</span><div><div class="t">${esc(svc(src.service))}</div>
      <div class="s ell">${esc(String(src.title).replace(/^https?:\/\//, ''))}</div></div><div class="prio-a"><button type="button" class="icon-btn"
      data-sp-mv="-1" data-i="${i}" aria-label="Move ${esc(svc(src.service))} Up" ${i ? '' : 'disabled'}>${ic('up', 'b')}</button><button type="button"
      class="icon-btn" data-sp-mv="1" data-i="${i}" aria-label="Move ${esc(svc(src.service))} Down" ${i < ordered.length - 1 ? '' : 'disabled'}>${ic('up', 'b flip')}</button>
      <button type="button" class="icon-btn" data-sp-rm="${esc(src.service)}" aria-label="Remove ${esc(svc(src.service))}">${ic('trash')}</button></div></div>`).join('')}</div>`);
    root.querySelector('[data-match]').hidden = !st.service || !!k;
    const grouped = R?.some(r => r.display_service), tags = new Set([st.service, ...(R || []).map(r => r.display_service).filter(Boolean)]);
    const results = tag => {
      const hits = R.filter(r => (r.display_service || st.service) === tag);
      if (!hits.length) return '';
      const legend = grouped ? `<legend class="subh res-h">${serviceLogo(tag, '', true)}<span>${esc(svc(tag))}</span></legend>` : '<legend class="sr">Results</legend>';
      return `<fieldset class="group">${legend}${hits.map(r =>
        `<label class="cell lead"><input class="tick" type="radio" name="pick" value="${esc(r.url || r.id)}" data-result="${R.indexOf(r)}" ${st.picked === r ? 'checked' : ''}>
        <div><div class="t">${esc(r.title)}</div><div class="s clamp2">${esc([r.label, r.description].filter(Boolean).join(' · '))}</div></div><span></span></label>`).join('')}</fieldset>`;
    };
    fill(root.querySelector('[data-results]'), `${!R ? '' : R.length ? [...tags].map(results).join('') : `<p class="quiet">No Results for “${esc(st.query)}”</p>`}${!p && checkable()
      ? `<div class="stack"><button class="btn ${st.sources.length > 1 ? '' : 'primary '}block lg" type="button" data-check>Check Episodes</button></div>` : ''}`);
    const found = p?.titles.length ? `<div class="t">${listed(p.titles)}</div>` : `<div class="status warn">${glyph('warn', 'alert')}No Episodes Found</div>`;
    fill(review, !canSave() ? '' : `${p ? `<section aria-labelledby="su-review">${sec('su-review', 'Review Episodes')}<div class="group"><div class="cell"><div>${found}
      <div class="s">${esc(p.series || '')}</div></div>${p.titles.length ? `<div class="trail">${glyph('ok', 'check')}<span class="sr">Found</span></div>` : ''}</div></div>
      ${pairs().length ? `<fieldset class="group" data-numbering><legend class="subh">Numbering</legend>${choice('suggested', 'Use Suggested Numbering',
        pairs().map(([a, b]) => `Sonarr season ${esc(a)} is season ${esc(b)} on ${on()}`).join('<br>'))}
      ${choice('original', 'Keep Original Numbering', numbering({ ...u, service: st.service, ...moved() }) || 'Same as Sonarr')}${choice('edit', 'Edit Numbering')}</fieldset>
      <div class="group" data-edit ${st.numbering === 'edit' ? '' : 'hidden'}>${field('season_map', 'Season Map (sonarr: service)', { type: 'textarea', value: st.map })}</div>` : ''}
      </section>` : ''}<section aria-labelledby="su-start">${sec('su-start', 'Start Managing')}<div class="group" data-summary>${summary()}</div>
      <div class="stack"><button class="btn primary block lg" type="button" data-save>${u ? 'Save' : 'Start Managing'}</button></div></section>`);
  };
  const changed = () => { st.probe = null; draw(); };  // a check is of the service and page it asked about
  // Matched by name: asked by itself once a service is chosen for a series named, not a page's address
  const search = () => {
    if (!idle()) return;
    st.query = st.title.trim();
    busy(form.querySelector('.frow .btn'), 'Searching', async () => {
      const stop = remoteAsks(root.querySelector('[data-ask]'), s, [st.service], 'Searching');
      const answer = await answered(api('/api/series/search', { show: { service: st.service }, query: st.query })).finally(stop);
      if (answer === LATE) return LATE;
      if (answer instanceof Error) {  // refused: why, under the field; typing takes it back
        form.innerHTML = match(answer.message);
        form.querySelector('input').focus();
      } else st.results = answer.results, changed(), form.scrollIntoView({ block: 'nearest' }), say(plural(st.results.length, 'result', 'results'));
      return LATE;
    });
  };
  const named = () => root.isConnected && st.service && !signIn() && st.title.trim() && !URLISH.test(st.title.trim()) && search();
  draw();
  if (!u) named();
  form.addEventListener('submit', e => {
    e.preventDefault();
    search();
  });
  root.addEventListener('input', e => {
    if (e.target.closest('[data-ask]')) return;  // an answer to a remote's question: the check it holds goes on
    if (e.target.closest('[data-review]')) {  // the numbering chosen, or typed: what Save keeps, said above it
      if (e.target.name === 'numbering') st.numbering = e.target.value, unoops(root.querySelector('[data-numbering]'));
      else st.map = e.target.value, unoops(root.querySelector('[data-edit]'));
      root.querySelector('[data-edit]').hidden = st.numbering !== 'edit';
      return fill(root.querySelector('[data-summary]'), summary());
    }
    const pick = e.target.name === 'pick';
    st.picked = pick ? st.results[e.target.dataset.result] : null;
    if (pick) form.querySelector('input').value = e.target.value;
    unmark(form.querySelector('input'));
    drop();
    const could = checkable();
    st.title = form.querySelector('input').value;
    const mine = st.sources.find(x => x.service === st.service);
    if (mine) mine.title = st.title.trim();
    if (st.probe || could !== checkable()) changed();  // else the results stay as drawn: a redraw would take focus off the one picked
    if (pick) root.querySelector('[name="pick"]:checked').focus(), root.querySelector('[data-check]').scrollIntoView({ block: 'nearest' });
  });
  const removeSource = tag => {
    st.sources = st.sources.filter(x => x.service !== tag);
    st.priority = st.priority.filter(x => x !== tag);
    st.srcDirty = true;
    if (st.service === tag) {
      const next = effectiveOrder(st.sources, st.priority)[0];
      st.service = next?.service || '', st.title = form.querySelector('input').value = next?.title || s.title;
    }
    st.results = null, drop(), changed(), drawAvail();
    say(`${svc(tag)} removed`);
  };
  root.addEventListener('click', e => {
    const t = e.target.closest('button');
    if (e.target.closest('[data-signin]')) try {
      sessionStorage.setItem(kept, JSON.stringify({ service: st.service, title: st.title, sources: st.sources, priority: st.priority, srcDirty: st.srcDirty }));
    } catch {}
    if (t?.matches('[data-pick]')) {
      const list = [...S.services].sort((a, b) => svc(a).localeCompare(svc(b))).map(tag => `<button class="cell" type="button"
        aria-pressed="${tag === st.service}" data-close value="${esc(tag)}"><span>${esc(svc(tag))}</span><span class="trail">${tag === st.service
        ? ic('check') : ''}</span></button>`).join('');
      const d = sheet('Service', list || !S.downloader_error ? `<div class="group">${list}</div>`
        : `<p class="fnote bad">${ic('alert')}${esc(S.downloader_error)}</p>`);  // Downloader down: why it lists none
      d.addEventListener('close', () => {
        if (!d.returnValue || d.returnValue === st.service) return;
        st.service = d.returnValue, st.results = null, drop();
        if (st.sources.length === 1) st.sources[0] = { service: st.service, title: st.title.trim() };
        changed(), drawAvail();
        setTimeout(named);  // once a search given up has let go of its button: idle() would drop this one
      }, { once: true });
    }
    if (t?.matches('[data-look]')) look();
    if (t?.matches('[data-refresh-avail]')) look(true);
    if (t?.dataset.refreshSvc) look(false, false, t.dataset.refreshSvc);
    if (t?.dataset.toggleSrc) {
      const tag = t.dataset.toggleSrc, url = t.dataset.url || '', input = form.querySelector('input');
      if (st.sources.some(x => x.service === tag)) return removeSource(tag);
      if (!st.sources.length && st.service && URLISH.test(st.title.trim()) && st.service !== tag) st.sources.push({ service: st.service, title: st.title.trim() });
      const first = !st.sources.length;
      st.sources.push({ service: tag, title: url });
      st.srcDirty = true;
      if (st.priority.length && !st.priority.includes(tag)) st.priority.push(tag);
      if (first) {
        st.service = tag, st.title = input.value = url, st.results = null, drop(), unmark(input), changed();
        input.focus();
      } else { drop(); draw(); }
      drawAvail();
      say(`${svc(tag)} added`);
    }
    if (t?.dataset.spMv) {
      const tags = effectiveOrder(st.sources, st.priority).map(x => x.service), k = +t.dataset.i, j = k + +t.dataset.spMv;
      if (j >= 0 && j < tags.length) {
        const tag = tags[k];
        [tags[k], tags[j]] = [tags[j], tags[k]];
        st.priority = tags, st.prioDirty = true, st.srcDirty = true;
        draw();
        root.querySelector(`[data-sp-mv="${t.dataset.spMv}"][data-i="${j}"]:not(:disabled), [data-sp-mv][data-i="${j}"]:not(:disabled)`)?.focus();
        say(`${svc(tag)} moved to ${j + 1}`);
        look(false, true);
      }
    }
    if (t?.matches('[data-sp-reset]')) {
      st.priority = [], st.prioDirty = true;
      draw();
      say('Using default order');
      look(false, true);
    }
    if (t?.dataset.spRm) removeSource(t.dataset.spRm);
    if (t?.matches('[data-check]') && idle()) busy(t, 'Checking', async () => {  // a preview: no tvdbId, so nothing is kept until it is saved
      unoops(t.parentElement);
      const probeSrcs = st.sources.map(x => x.title !== origUrl(x.service) ? dropMap(x) : x);
      const show = { ...u, service: st.service, title: st.title.trim(), ...moved(),
        ...(multi() ? { sources: probeSrcs, service_priority: st.priority, ...(hadFallback && st.srcDirty ? { fallback: null } : {}) } : {}) };
      const stop = remoteAsks(root.querySelector('[data-ask]'), s, pages(show).map(p => p.service), 'Listing episodes');
      const p = await answered(api('/api/probe', { show, seriesId: where.id, title: s.title, savedTvdbId: s.tvdbId, ...(where.sonarr ? { sonarr: where.sonarr } : {}) }))
        .finally(stop);
      if (p === LATE) return LATE;
      if (p instanceof Error) oops(t.parentElement, p.message);
      else {
        st.probe = p, st.numbering = '', st.map = fmtKV({ ...(moved() ? {} : u?.season_map), ...p.season_map }), draw();  // the whole map, as Suggested keeps
        root.querySelector('[data-numbering], [data-save]').scrollIntoView({ block: 'nearest' });  // the choice it asks for, else Save
        say(p.titles.length ? listed(p.titles) : 'No Episodes Found');
      }
      return LATE;
    });
    if (t?.matches('[data-save]')) {
      const set = root.querySelector('[data-numbering]');
      if (set && !st.numbering) return oops(set, 'Choose how its seasons are numbered'), set.querySelector('input').focus();  // nothing saved until then
      const edit = root.querySelector('[data-edit]');
      if (st.numbering === 'edit' && !fits()) return oops(edit, 'Write each season as sonarr: service, such as 1: 2'), edit.querySelector('textarea').focus();
      if (!multi()) {
        const hour = st.service !== u?.service ? { release_time: '', release_day: 0, release_zone: '' } : {};
        return saved(t, s.tvdbId, { service: st.service, title: st.title.trim(), ...numbered(), ...hour }, u ? 'Saved' : `Managing ${s.title}`,
          `#/series/${s.tvdbId}`, true, base);
      }
      const ordered = effectiveOrder(st.sources, st.priority), primary = ordered[0] || { service: st.service, title: st.title.trim() };
      const hour = primary.service !== u?.service ? { release_time: '', release_day: 0, release_zone: '' } : {};
      const survMoved = st.sources.length === 1 && primary.title !== origUrl(primary.service);
      const num = st.probe && (st.numbering === 'suggested' || st.numbering === 'edit') ? numbered()
        : st.probe && (!st.sources.length || survMoved) ? { season_map: {} } : {};
      const surv = num.season_map ? (Object.keys(num.season_map).length ? { ...primary, season_map: num.season_map } : dropMap(primary)) : primary;
      const topOwn = st.sources.length === 1 ? {
        service_options: surv.service_options || {}, season_map: surv.season_map || {}, season_offset: surv.season_offset || 0,
        season_offset_from: surv.season_offset_from || 1, episode_offset: surv.episode_offset || 0, episode_map: surv.episode_map || {},
        season_pages: surv.season_pages || {}, programmes: !!surv.programmes, programme_map: surv.programme_map || {},
        fallback_profiles: surv.fallback_profiles || '', ...(surv.ladder ? { ladder: surv.ladder } : {}),
      } : {};
      const cleanSrcs = st.sources.map(x => x.title !== origUrl(x.service) ? dropMap(x) : x);
      const hasOwn = cleanSrcs.length === 1 && Object.keys(surv).some(k => k !== 'service' && k !== 'title');
      const saveSources = cleanSrcs.length > 1 ? cleanSrcs : cleanSrcs.length === 1 && hasOwn ? [surv] : [];
      const edits = { service: surv.service, title: surv.title, ...topOwn, sources: saveSources, service_priority: st.priority,
        ...(hadFallback && st.srcDirty ? { fallback: null } : {}), ...num, ...hour };
      saved(t, s.tvdbId, edits, u ? 'Saved' : `Managing ${s.title}`, `#/series/${s.tvdbId}`, true, base);
    }
  });
}
/* ---------- Episodes: fast bulk selection, filtering, ranges, and optional Choose Tracks ---------- */
// The selection bar follows the list, so Tab reaches it from the last episode; it is drawn beside the heading or at the foot
const epPage = (tvdb, title = 'Series', list) => `<div class="eptop"><div class="navrow"><a class="back" href="#/series/${esc(tvdb)}">${ic('back')}${esc(title)}</a></div>
  <div class="titlebar"><h1 class="large" id="view-h">Episodes</h1></div></div>${list}<div class="selbar material" role="toolbar" aria-label="Selection">
  <span class="sel-info"><span data-count role="status">Select Episodes</span><span class="sel-spans num" data-spans hidden></span></span>
  <span class="sel-acts"><button class="btn primary" type="button" data-get disabled>${ic('down')}Download</button>
  <button class="btn" type="button" data-tracks disabled>Choose Tracks</button>
  <button class="btn sm" type="button" data-clear-sel aria-label="Clear selection" hidden>Clear</button></span></div>`;
const VERBS = { miss: ['Download', 'Downloads'], disk: ['Replace', 'Replaces the file on disk of'], up: ['Upgrade', 'Upgrades the file on disk of'] };
const EP_FILTERS = [['all', 'All'], ['miss', 'Missing'], ['disk', 'On Disk'], ['up', 'Upgrades'], ['avail', 'Available']];
function episodes(root, s, u, watch, onLeave) {
  const sent = new Set(), selected = new Set(), collapsed = new Set(), where = home(s);
  let eps = null, epMap = new Map(), bySeason = new Map(), epEls = new Map(), cardMap = new Map();
  let asked = 0, statusFilter = 'all', query = '', lastClickedId = null, shiftHeld = false, epSig = '';
  const qt = qualityTracker(root, s, u, where, () => eps, () => refresh(), { probeIfMissing: true });
  const infoOf = e => {
    const { services, upgrade } = qt.listing.episodes.get(e.id);
    const t = trail(e, cardMap, sent) || (upgrade?.running ? '<span class="status">Downloading</span>' : '');
    const kind = t ? 'busy' : upgrade ? 'up' : e.hasFile ? 'disk' : !aired(e) ? 'unaired' : 'miss';
    const selectable = kind === 'miss' || kind === 'disk' || kind === 'up';
    return { t, up: upgrade, kind, selectable, services, available: !!services.length };
  };
  const epSeasons = () => [...bySeason.keys()].sort((a, b) => b - a);
  const matchesStatus = (e, info) => statusFilter === 'all' ? true : statusFilter === 'miss' ? info.kind === 'miss'
    : statusFilter === 'disk' ? Boolean(e.hasFile) : statusFilter === 'up' ? info.kind === 'up' : info.available;
  const currentRange = infos => parseRangeExpr(query, (eps || []).filter(e => { const info = infos ? infos.get(e.id) : infoOf(e); return info.selectable && matchesStatus(e, info); }));
  const matchesText = (e, hasRange) => {
    const q = query.trim().toLocaleLowerCase();
    if (!q || hasRange) return true;
    return [e.title, code(e), e.combined || '', e.seasonNumber ? `Season ${e.seasonNumber}` : 'Specials']
      .some(v => String(v || '').toLocaleLowerCase().includes(q));
  };
  function row(e, info = infoOf(e)) {
    const { t, kind, selectable, services } = info;
    const dateStr = e.airDateUtc ? day(e.airDateUtc) : '';
    const rtStr = e.runtime ? `<span class="wide-only"> · ${esc(e.runtime)} min</span>` : '';
    const meta = [dateStr && `<span class="ep-date">${dateStr}${rtStr}</span>`, onDisk(e, kind === 'disk'),
      availLine(services, e.file?.height, t)].filter(Boolean).join('');
    const epCode = `<span class="ep-code num">${esc(e.combined || code(e))}</span>`;
    const main = `<span class="ep-main"><span class="t">${esc(e.title)}</span>${meta ? `<span class="ep-meta">${meta}</span>` : ''}</span>`;
    if (t) return `<div class="ep-row busy"><span class="ep-pad" aria-hidden="true"></span>${epCode}${main}<span class="trail">${t}</span></div>`;
    if (!selectable) return `<div class="ep-row dim"><span class="ep-pad" aria-hidden="true"></span>${epCode}${main}
      <span class="ep-pill dim">${e.airDateUtc ? later(release(s.tvdbId, e.airDateUtc)) : 'Not announced'}</span></div>`;
    const on = selected.has(e.id);
    const pill = kind === 'up' ? '<span class="ep-pill up">Upgrade</span>'
      : kind === 'disk' ? '<span class="ep-pill disk">On disk</span>' : '<span class="ep-pill miss">Missing</span>';
    return `<label class="ep-row pick ${kind}${on ? ' on' : ''}"><input class="tick" type="checkbox" value="${e.id}" data-kind="${kind}"${
      on ? ' checked' : ''}>${epCode}${main}${pill}</label>`;
  }
  const of = (k, infos) => (eps || []).filter(e => selected.has(e.id) && (infos ? infos.get(e.id) : infoOf(e)).kind === k).map(e => e.id);
  const verb = infos => { const k = Object.keys(VERBS).filter(k => of(k, infos).length); return k.length > 1 ? 'Review' : VERBS[k[0]]?.[0] || 'Download'; };
  const visibleSelectableIds = () => [...root.querySelectorAll('.ep-sec:not([hidden]) .ep-list:not([hidden]) > [data-ep]:not([hidden]) .tick[data-kind]')].map(x => +x.value);
  const visibleSeasonIds = (sn, kind = '') => {
    const rangeActive = currentRange() !== null;
    return (bySeason.get(sn) || []).filter(x => {
      const info = infoOf(x);
      return (kind ? info.kind === kind : info.selectable) && matchesStatus(x, info) && matchesText(x, rangeActive);
    }).map(x => x.id);
  };
  const pruneSelected = infos => {
    for (const id of [...selected]) if (!infos?.get(id)?.selectable) selected.delete(id);
  };
  const syncControls = (infos = eps?.length ? new Map(eps.map(e => [e.id, infoOf(e)])) : null) => {
    const picked = (eps || []).filter(e => selected.has(e.id)), n = picked.length;
    const get = root.querySelector('[data-get]'), trk = root.querySelector('[data-tracks]'), clr = root.querySelector('[data-clear-sel]');
    const cnt = root.querySelector('[data-count]'), sp = root.querySelector('[data-spans]');
    if (cnt) cnt.textContent = n ? `${n} Selected` : 'Select Episodes';
    if (sp) { const text = formatEpisodeSpans(picked); sp.textContent = text; sp.hidden = !text; }
    if (clr) clr.hidden = !n;
    if (trk) trk.disabled = !n;
    if (get) { get.disabled = !n; get.innerHTML = `${ic('down')}${n ? `${verb(infos)} ${plural(n, 'Episode', 'Episodes')}` : 'Download'}`; }
    const range = currentRange(infos), applyBtn = root.querySelector('[data-apply-range]');
    if (applyBtn) {
      applyBtn.hidden = !range;
      if (range) { applyBtn.disabled = !range.size; applyBtn.textContent = range.size ? `Select ${range.size} matching` : 'No matches'; }
    }
    const vis = visibleSelectableIds();
    const bulkAll = root.querySelector('[data-bulk-all]'), bulkInv = root.querySelector('[data-bulk-invert]');
    const bulkClr = root.querySelector('[data-bulk-clear]'), bulkFold = root.querySelector('[data-bulk-fold]');
    if (bulkAll) {
      const allOn = vis.length > 0 && vis.every(id => selected.has(id));
      bulkAll.disabled = !vis.length;
      bulkAll.textContent = allOn ? 'Deselect All' : 'Select All';
    }
    if (bulkInv) bulkInv.disabled = !vis.length;
    if (bulkClr) bulkClr.disabled = !n;
    if (bulkFold) {
      const shownSecs = [...root.querySelectorAll('.ep-sec:not([hidden])')].map(el => +el.dataset.seasonSec);
      bulkFold.hidden = epSeasons().length < 2;
      const allFolded = shownSecs.length > 0 && shownSecs.every(x => collapsed.has(x));
      bulkFold.textContent = allFolded ? 'Expand All' : 'Collapse All';
    }
    if (eps?.length && infos) {
      const counts = { all: eps.length, miss: 0, disk: 0, up: 0, avail: 0 };
      for (const e of eps) {
        const info = infos.get(e.id);
        if (info.kind === 'miss') counts.miss++;
        if (e.hasFile) counts.disk++;
        if (info.kind === 'up') counts.up++;
        if (info.available) counts.avail++;
      }
      for (const b of root.querySelectorAll('[data-ep-filter]')) {
        const k = b.dataset.epFilter;
        b.setAttribute('aria-pressed', String(k === statusFilter));
        const cEl = b.querySelector('.ep-fc');
        if (cEl) cEl.textContent = String(counts[k] ?? 0);
      }
      const rangeActive = range !== null;
      for (const secEl of root.querySelectorAll('.ep-sec')) {
        const sn = +secEl.dataset.seasonSec, sEps = bySeason.get(sn) || [], sLbl = sn ? `Season ${sn}` : 'Specials';
        const visEps = sEps.filter(e => matchesStatus(e, infos.get(e.id)) && matchesText(e, rangeActive));
        const selIds = visEps.filter(e => infos.get(e.id).selectable).map(e => e.id);
        const allBtn = secEl.querySelector('[data-season-all]');
        if (allBtn) {
          const on = selIds.length > 0 && selIds.every(id => selected.has(id));
          allBtn.hidden = !selIds.length;
          allBtn.textContent = on ? 'Deselect All' : 'Select All';
          allBtn.setAttribute('aria-label', `${on ? 'Deselect All' : 'Select All'}, ${sLbl}`);
        }
        for (const b of secEl.querySelectorAll('[data-season]')) {
          const kIds = visEps.filter(e => infos.get(e.id).kind === b.dataset.kind).map(e => e.id);
          const on = kIds.length > 0 && kIds.every(id => selected.has(id));
          const lbl = `${on ? 'Deselect' : 'Select'} ${b.dataset.kind === 'up' ? 'Upgrades' : 'Missing'}`;
          b.hidden = !kIds.length;
          b.textContent = lbl;
          b.setAttribute('aria-label', `${lbl}, ${b.dataset.season}`);
        }
      }
    }
  };
  const syncCheckedDom = infos => {
    root.querySelectorAll('.tick[data-kind]').forEach(x => {
      const on = selected.has(+x.value);
      x.checked = on;
      x.closest('.ep-row')?.classList.toggle('on', on);
    });
    syncControls(infos);
  };
  const buildListMarkup = () => epSeasons().map(n => {
    const label = n ? `Season ${n}` : 'Specials', list = bySeason.get(n) || [], isCol = collapsed.has(n);
    return `<section class="ep-sec" data-season-sec="${n}" aria-labelledby="sn-${n}"><div class="sec ep-sec-head"><div class="sec-h">
      <h2 id="sn-${n}">${label}</h2><span class="ep-scount num" data-sc="${n}">${list.length}</span>
      <span data-sq="${n}"></span></div><div class="ep-services"><span data-logos></span>
      <button class="ep-col-btn" type="button" data-ep-season-toggle="${n}" aria-expanded="${!isCol}" aria-controls="ep-s-${n}"
        aria-label="${isCol ? 'Expand' : 'Collapse'} ${label}">${ic('chev', 'chev')}</button></div><span class="sec-acts">
      <button class="btn sm" type="button" data-season-all="${n}" hidden></button>${
      ['miss', 'up'].map(k => `<button class="btn sm" type="button" data-season="${label}" data-kind="${k}" hidden></button>`).join('')}</span></div>
      <div class="group ep-list" id="ep-s-${n}"${isCol ? ' hidden' : ''}>${list.map(e => `<div data-ep="${e.id}"></div>`).join('')}</div></section>`;
  }).join('') + `<div class="ep-fempty" data-ep-empty hidden><p class="quiet">No episodes match this filter.</p>
    <button class="btn sm" type="button" data-ep-reset-filter>Clear Filters</button></div>`;
  const barMarkup = () => `<div class="ep-bar"><div class="ep-bar-top"><div class="ep-search">${ic('search')}
    <input type="search" data-ep-q aria-label="Filter episodes or enter range" placeholder="Filter or range (S01-S02, S01E01-E05, all)"
      autocomplete="off" spellcheck="false"><button class="btn sm primary" type="button" data-apply-range hidden></button></div>
    <div class="ep-bulk-acts" role="group" aria-label="Bulk selection">
      <button class="btn sm" type="button" data-bulk-all>Select All</button>
      <button class="btn sm" type="button" data-bulk-invert>Invert</button>
      <button class="btn sm" type="button" data-bulk-clear disabled>Clear</button>
      <button class="btn sm" type="button" data-bulk-fold hidden>Collapse All</button></div></div>
    <div class="ep-filters" role="group" aria-label="Filter by status">${EP_FILTERS.map(([k, lbl]) =>
      `<button class="btn sm ep-pill-btn" type="button" data-ep-filter="${k}" aria-pressed="${k === statusFilter}">${lbl} <span class="ep-fc num">0</span></button>`).join('')}
    </div></div>`;
  const indexEpEls = () => { epEls = new Map([...root.querySelectorAll('[data-ep]')].map(el => [+el.dataset.ep, el])); };
  const refresh = () => {
    if (!root.isConnected) return;
    const infos = eps?.length ? new Map(eps.map(e => [e.id, infoOf(e)])) : null;
    pruneSelected(infos);
    if (!eps?.length) return syncControls(infos);
    const hasRange = currentRange(infos) !== null;
    let totalShown = 0;
    for (const secEl of root.querySelectorAll('.ep-sec')) {
      const sn = +secEl.dataset.seasonSec, list = bySeason.get(sn) || [], isCol = collapsed.has(sn), label = sn ? `Season ${sn}` : 'Specials';
      let shown = 0;
      for (const e of list) {
        const el = epEls.get(e.id);
        if (!el) continue;
        const info = infos.get(e.id), vis = matchesStatus(e, info) && matchesText(e, hasRange);
        el.hidden = !vis;
        if (vis) { shown++; fill(el, row(e, info)); }
      }
      secEl.hidden = !shown;
      totalShown += shown;
      const sc = secEl.querySelector(`[data-sc="${sn}"]`);
      if (sc) sc.textContent = shown === list.length ? String(list.length) : `${shown}/${list.length}`;
      const listEl = secEl.querySelector('.ep-list'), tog = secEl.querySelector('[data-ep-season-toggle]');
      if (listEl) listEl.hidden = isCol;
      if (tog) { tog.setAttribute('aria-expanded', String(!isCol)); tog.setAttribute('aria-label', `${isCol ? 'Expand' : 'Collapse'} ${label}`); }
      const sq = secEl.querySelector(`[data-sq="${sn}"]`);
      const season = qt.listing.seasons.get(sn);
      fill(sq, seasonPills(season, qt.checking.has(sn)));
      fill(secEl.querySelector('[data-logos]'), serviceLogos(season.services));
    }
    const fempty = root.querySelector('[data-ep-empty]');
    if (fempty) fempty.hidden = totalShown > 0;
    syncCheckedDom(infos);
  };
  const load = () => {
    const mine = ++asked;
    return episodesOf(s).then(answer => mine === asked && show(answer), e => mine === asked && root.isConnected && !eps
      && paint(root, epPage(s.tvdbId, s.title, empty('alert', 'Can’t Load Episodes', e.message,
        '<button class="btn primary" type="button" data-reload>Try Again</button>', true))));
  };
  function show(answer) {
    const again = eps;
    eps = answer;
    qt.rebuild();
    epMap = new Map(eps.map(e => [e.id, e]));
    bySeason = Map.groupBy(eps, e => e.seasonNumber);
    if (!root.isConnected) return;
    const sig = eps.map(e => e.id).join(',');
    if (!eps.length) {
      selected.clear();
      epEls = new Map();
      if (!again || sig !== epSig) {
        epSig = '';
        paint(root, epPage(s.tvdbId, s.title, empty('series', 'No Episodes in Sonarr', 'Sonarr hasn’t listed any episodes for this series yet.')));
      }
    } else if (!again || !root.querySelector('.eplist')) {
      epSig = sig;
      paint(root, epPage(s.tvdbId, s.title, `${barMarkup()}<div class="eplist">${buildListMarkup()}</div>`));
      indexEpEls();
    } else if (sig !== epSig) {
      epSig = sig;
      root.querySelector('.eplist').innerHTML = buildListMarkup();
      indexEpEls();
    }
    refresh();
    qt.auto();
  }
  const applyRange = () => {
    const m = currentRange();
    if (!m || !m.size) return;
    selected.clear();
    m.forEach(id => selected.add(id));
    query = '';
    const inp = root.querySelector('[data-ep-q]');
    if (inp) inp.value = '';
    refresh();
    say(`${m.size} selected`, root);
  };
  async function confirmSelection(sel, manual = false) {
    const picked = Object.entries(sel).filter(([, ids]) => ids.length);
    const total = picked.reduce((acc, [, ids]) => acc + ids.length, 0);
    const kList = picked.map(([k]) => k), v = kList.length > 1 ? 'Review' : VERBS[kList[0]]?.[0] || 'Download';
    const snapshot = epMap;
    const diskEps = sel.disk.map(id => snapshot.get(id));
    const upgrades = new Map(sel.up.map(id => [id, qt.listing.episodes.get(id)?.upgrade]));
    if (picked.some(([, ids]) => ids.some(id => !snapshot.has(id))) || sel.up.some(id => !upgrades.get(id))) return null;
    const note = manual ? '' : replaceNote(qt.listing, diskEps) + sel.up.map(id => {
      const ep = epMap.get(id);
      return `\n${code(ep)} · ${upgradeLabel(upgrades.get(id), u, ep)}`;
    }).join('');
    const text = picked.map(([k, ids]) => `${VERBS[k][1]} ${ids.map(id => epMap.get(id)).map(e => `${code(e)} ${e.title}`).join(', ')}.`).join('\n') + note;
    const diskSet = new Set(sel.disk);
    const up = Object.fromEntries(sel.up.map(id => [id, upgrades.get(id).episodeFileId || epMap.get(id).episodeFileId]).filter(([, fid]) => fid));
    const disk = Object.fromEntries((eps || []).filter(e => e.episodeFileId && diskSet.has(e.id)).map(e => [e.id, e.episodeFileId]));
    const w = v === 'Review' ? 'Download' : v;
    if (v !== 'Download' && !await confirmed(`${w} ${plural(total, 'Episode', 'Episodes')}?`, w, text)) return null;
    if (!root.isConnected) return null;
    for (const [id, offer] of upgrades) {
      const ep = epMap.get(id), info = ep && infoOf(ep);
      if (info?.kind !== 'up' || !sameUpgrade(offer, info.up) || snapshot.get(id).episodeFileId !== ep.episodeFileId) {
        say('Episodes changed. Review your selection before replacing files.', root);
        return null;
      }
    }
    return { up, disk, groups: Map.groupBy(sel.up, id => upgrades.get(id).decision ? null : upgrades.get(id).service || '') };
  }
  const upgrades = upgradesOf(root, s, answer => qt.setUpgrades(answer.items), onLeave);
  follow(watch, s, sent, (c, ended) => {
    cardMap = firstCards(c);
    if (ended) load(), upgrades();
    else if (eps) refresh();
  });
  qt.readMainListing().catch(() => null).then(p => { if (root.isConnected) qt.loaded(p); });
  load();
  upgrades();
  root.addEventListener('pointerdown', e => { shiftHeld = e.shiftKey; });
  root.addEventListener('mousedown', e => { if (e.shiftKey && e.target.closest('label.ep-row')) e.preventDefault(); });
  root.addEventListener('keydown', e => {
    if (e.target.matches?.('[data-ep-q]') && e.key === 'Enter' && currentRange()?.size) {
      e.preventDefault();
      applyRange();
      return;
    }
    if (e.target.matches?.('.tick')) shiftHeld = e.shiftKey;
  });
  root.addEventListener('input', e => {
    if (!e.target.matches?.('[data-ep-q]')) return;
    query = e.target.value;
    refresh();
  });
  root.addEventListener('change', e => {
    const x = e.target;
    if (!x.matches?.('.tick[data-kind]')) return;
    const id = +x.value, want = x.checked;
    if (shiftHeld && lastClickedId != null) {
      const vis = visibleSelectableIds(), i1 = vis.indexOf(lastClickedId), i2 = vis.indexOf(id);
      if (i1 >= 0 && i2 >= 0) {
        for (let i = Math.min(i1, i2); i <= Math.max(i1, i2); i++) want ? selected.add(vis[i]) : selected.delete(vis[i]);
      } else want ? selected.add(id) : selected.delete(id);
    } else want ? selected.add(id) : selected.delete(id);
    lastClickedId = id;
    shiftHeld = false;
    syncCheckedDom();
  });
  root.addEventListener('click', async e => {
    if (e.target.matches?.('.tick')) shiftHeld = shiftHeld || e.shiftKey;
    const t = e.target.closest('button');
    if (!t) return;
    if (t.matches('[data-reload]')) return eps = null, load();
    if (t.matches('[data-apply-range]')) return applyRange();
    if (t.matches('[data-ep-reset-filter]')) {
      statusFilter = 'all';
      query = '';
      const inp = root.querySelector('[data-ep-q]');
      if (inp) inp.value = '';
      return refresh();
    }
    if (t.dataset.epFilter) {
      statusFilter = t.dataset.epFilter;
      return refresh();
    }
    if (t.dataset.epSeasonToggle != null) {
      const n = +t.dataset.epSeasonToggle;
      collapsed.has(n) ? collapsed.delete(n) : collapsed.add(n);
      refresh();
      return;
    }
    if (t.matches('[data-bulk-fold]')) {
      const shown = [...root.querySelectorAll('.ep-sec:not([hidden])')].map(el => +el.dataset.seasonSec);
      const allFolded = shown.length > 0 && shown.every(x => collapsed.has(x));
      shown.forEach(x => allFolded ? collapsed.delete(x) : collapsed.add(x));
      return refresh();
    }
    if (t.matches('[data-bulk-all]')) {
      const vis = visibleSelectableIds(), allOn = vis.length > 0 && vis.every(id => selected.has(id));
      vis.forEach(id => allOn ? selected.delete(id) : selected.add(id));
      return syncCheckedDom();
    }
    if (t.matches('[data-bulk-invert]')) {
      for (const id of visibleSelectableIds()) selected.has(id) ? selected.delete(id) : selected.add(id);
      return syncCheckedDom();
    }
    if (t.matches('[data-bulk-clear], [data-clear-sel]')) {
      selected.clear();
      return syncCheckedDom();
    }
    if (t.dataset.seasonAll != null) {
      const ids = visibleSeasonIds(+t.dataset.seasonAll);
      const allOn = ids.length > 0 && ids.every(id => selected.has(id));
      ids.forEach(id => allOn ? selected.delete(id) : selected.add(id));
      return syncCheckedDom();
    }
    if (t.dataset.season) {
      const ids = visibleSeasonIds(+t.closest('[data-season-sec]').dataset.seasonSec, t.dataset.kind);
      const allOn = ids.length > 0 && ids.every(id => selected.has(id));
      ids.forEach(id => allOn ? selected.delete(id) : selected.add(id));
      return syncCheckedDom();
    }
    if (t.matches('[data-tracks]')) {
      const pickedEps = (eps || []).filter(x => selected.has(x.id) && infoOf(x).selectable);
      if (!pickedEps.length) return;
      openTrackPicker({
        s, u, where, selectedEps: pickedEps,
        onConfirm: async plans => {
          if (!root.isConnected) return;
          const allIds = plans.flatMap(p => p.episodeIds);
          const sel = { miss: [], disk: [], up: [] };
          for (const id of allIds) {
            const ep = epMap.get(id);
            if (!ep) continue;
            const k = infoOf(ep).kind;
            if (sel[k]) sel[k].push(id);
          }
          const files = await confirmSelection(sel, true);
          if (!files || !root.isConnected) return;
          const fileMap = { ...files.disk, ...files.up };
          const missSet = new Set(sel.miss), repSet = new Set([...sel.disk, ...sel.up]);
          const merged = new Map();
          for (const plan of plans) {
            const opts = plan.options || {};
            const key = `${plan.service || ''}\0${JSON.stringify(Object.entries(opts).sort(([a], [b]) => a.localeCompare(b)))}`;
            const cur = merged.get(key);
            if (cur) cur.episodeIds.push(...plan.episodeIds);
            else merged.set(key, { service: plan.service || '', options: opts, episodeIds: [...plan.episodeIds] });
          }
          const asks = [];
          for (const plan of merged.values()) {
            const hasOpts = Object.keys(plan.options).length > 0;
            const base = { sonarr: where.sonarr, ...(plan.service ? { service: plan.service } : {}), ...(hasOpts ? { options: plan.options, bypassLadder: true } : {}) };
            const pMiss = plan.episodeIds.filter(id => missSet.has(id));
            const pRep = plan.episodeIds.filter(id => repSet.has(id));
            if (pMiss.length) asks.push([pMiss, base]);
            if (pRep.length) {
              asks.push([pRep, { ...base, replace: true, files: ids => Object.fromEntries(ids.map(id => [id, fileMap[id]]).filter(([, fid]) => fid)) }]);
            }
          }
          download(asks, root.querySelector('[data-get]'), sent, refresh, root);
        },
      });
      return;
    }
    if (t.matches('[data-get]')) {
      const sel = Object.fromEntries(Object.keys(VERBS).map(k => [k, of(k)]));
      const files = await confirmSelection(sel);
      if (!files || !root.isConnected) return;
      const upAsks = [...files.groups]
        .map(([service, ids]) => [ids, { sonarr: where.sonarr, replace: true, service, upgrade: service === null,
          files: selected => Object.fromEntries(selected.map(id => [id, files.up[id]])) }]);
      download([[sel.miss, { sonarr: where.sonarr }], [sel.disk, { sonarr: where.sonarr, replace: true, files: () => files.disk }], ...upAsks], t, sent, refresh, root);
    }
  });
}

export function render(root, { tvdb, view }) {
  const stops = [], onLeave = fn => stops.push(fn), watch = fn => onLeave(liveRuns(fn)), seen = S?.series.find(s => s.tvdbId === +tvdb), mine = turn;
  const stop = () => stops.splice(0).forEach(fn => fn());
  const show = (s, target = root) => {
    const u = S.config.series[tvdb];
    (!u || view === 'setup' ? setUp : view === 'episodes' ? episodes : detail)(target, s, u, watch, onLeave);
  };
  const inputs = s => JSON.stringify([s, S.config.series[tvdb], S.config.settings, S.config.service_defaults]);
  const clean = untouched(root), before = seen && inputs(seen);
  const replace = (html, series) => {
    if (mine !== turn || !root.isConnected) return;
    stop();
    const next = root.cloneNode(), focused = root.contains(document.activeElement);
    root.replaceWith(next);
    if (series) show(series, next);
    else next.innerHTML = html;
    if (focused) Object.assign(next.querySelector('h1'), { tabIndex: -1 }).focus();
  };
  if (view === 'episodes' || !seen) root.innerHTML = view === 'episodes' ? epPage(tvdb, seen?.title, `<div class="eplist">${skHead}${skEps(6, '<span></span>')}</div>`)
    : `<h1 class="sr" id="view-h">Series</h1><div class="sk feature-sk" aria-hidden="true"></div>${skHead}${skeleton(3)}`;
  if (seen) show(seen);
  state().then(() => {
    if (!root.isConnected || !S) return;
    const s = S.series.find(s => s.tvdbId === +tvdb);
    if (!s) return seen && !clean() ? say('Sonarr doesn’t list this series any more.') : replace(failed('Series', 'Can’t Find This Series', 'Sonarr doesn’t list it any more.'));
    if (!seen) show(s);
    else if (clean() && before !== inputs(s)) replace('', s);
  }, e => { if (seen && !clean()) say(e.message); else replace(loadFailed(e)); });
  return stop;
}
