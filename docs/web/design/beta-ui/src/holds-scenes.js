/* ---------- What holds a series' downloads (#498): order changed, not monitored, a remote login's question ---------- */
// Order: GET /api/series gives a series' order and orders (web.py series_entry); /api/config its sonarr_order and numbering.
// Held when it has numbering of its own and the two differ (sync.py order_changed). Keep Numbering saves sonarr_order = order.
const NUMBERED = ['season_map', 'season_offset', 'episode_offset', 'episode_map', 'season_urls'];
const held = s => { const u = S.config.series[s.tvdbId]; return !!u?.sonarr_order && NUMBERED.some(k => u[k] && Object.keys(u[k]).length !== 0 || +u[k])
  && (s.order || 'official') !== u.sonarr_order; };
const proper = n => n === n.toUpperCase() ? n : n[0].toLowerCase() + n.slice(1);  // DVD stays, Aired reads as aired
const orderName = (s, t) => s.orders?.[t] ? `${proper(s.orders[t])} order` : t === 'official' ? 'aired order' : `${t} order`;
const quiet = s => s.monitored === false;  // Sonarr does not monitor it: the sync takes none of its episodes (sync.py)
const tileWas = tileState;
tileState = s => { const st = tileWas(s); if (st.flag) return st;  // a question or a failure first, then a hold over a run
  return held(s) ? { flag: ['warn', 'pause', 'Held'] } : quiet(s) ? { flag: ['neutral', 'pause', 'Unmonitored'] } : st; };
const tileWas2 = tile;
tile = s => quiet(s) && managed(s) ? tileWas2({ ...s, missing: 0 }) : tileWas2(s);

// The numbering a person keeps, said as Set-Up says it: a season moved, offsets, episodes placed by hand
function numberingLine(s) {
  const u = S.config.series[s.tvdbId], svc = svcName(u.service), out = [];
  for (const [from, to] of Object.entries(u.season_map || {})) out.push(`Sonarr season ${from} is season ${to} on ${svc}`);
  if (+u.season_offset) out.push(`Seasons moved by ${+u.season_offset > 0 ? '+' : ''}${+u.season_offset}`);
  if (+u.episode_offset) out.push(`Episodes moved by ${+u.episode_offset > 0 ? '+' : ''}${+u.episode_offset}`);
  const hand = Object.keys(u.episode_map || {}).length;
  if (hand) out.push(plural(hand, 'episode placed by hand', 'episodes placed by hand'));
  return out.map(esc).join(' · ');
}
// The library's hero: a question first, then a series held for its order, then a download, then the next airing
const heroWas = heroPick;
heroPick = () => { const p = heroWas(); if (p?.kind === 'ask') return p; const h = S.series.find(s => managed(s) && held(s)); return h ? { kind: 'held', s: h } : p; };
const featureWas = feature;
feature = p => p.kind !== 'held' ? featureWas(p) : `<section class="stage card feature" aria-labelledby="ft-h" data-tvdb="${p.s.tvdbId}"><div class="in">${amb(p.s)}${band(p.s)}
  <div class="copy"><span class="status warn">${glyph('warn', 'pause')}New Episodes Held</span>${logoOrTitle(p.s, 'h2', 'ft-h')}
  <div class="meta">Sonarr now numbers it in ${esc(orderName(p.s, p.s.order))}</div>
  <div class="acts"><a class="btn primary" href="#/series/${p.s.tvdbId}">Check Numbering</a></div></div></div></section>`;

function heldBanner(s, { saving = false, err = '' } = {}) {
  const u = S.config.series[s.tvdbId];
  return `<div class="group hold" style="margin-top:var(--s6)"><div class="banner">${glyph('warn', 'pause', true)}<div><div class="t">New Episodes Held</div>
    <div class="s">Sonarr now numbers ${esc(s.title)} in ${esc(orderName(s, s.order))}. Its numbering was set for ${esc(orderName(s, u.sonarr_order))}.</div></div><span></span></div>
    <div class="cell"><div><div class="t">Numbering</div><div class="s">${numberingLine(s)}</div></div></div>
    ${err ? `<div class="inline-err" role="alert">${ic('alert')}<span>${esc(err)}</span></div>` : ''}
    <button class="cell go" data-keeporder ${saving ? 'aria-disabled="true"' : ''}><span>Keep Numbering</span><span class="trail">${saving ? '<span class="spin" aria-hidden="true"></span><span class="sr">Saving</span>' : ''}</span></button>
    ${rowBtn('Set Up Numbering', 'data-pick')}</div>`;
}
const quietBanner = s => `<div class="group hold" style="margin-top:var(--s6)"><div class="banner">${glyph('', 'pause', true)}<div><div class="t">Not Monitored in Sonarr</div>
  <div class="s">No episode of it downloads by itself until Sonarr monitors it.</div></div><span></span></div>
  <a class="cell go" href="${esc(SET.sonarr_url)}/series/${esc(s.titleSlug || '')}" target="_blank" rel="noopener"><span>Open in Sonarr</span><span class="trail">${ic('chev', 'chev')}</span></a></div>`;

// Detail with a hold: the banner leads the left column; a series not monitored lists nothing as missing
function detailHeld(s, o = {}) {
  const page = detail(s);
  return page.replace('<div class="after-hero"><div class="cols">\n    <div>', `<div class="after-hero"><div class="cols">\n    <div>${heldBanner(s, o)}`);
}
function detailQuiet(s) {
  const page = shell('series', `${detailHero(s, { acts: epLink(s, true) })}<div class="after-hero"><div class="cols">
    <div>${quietBanner(s)}</div><div><div class="sec"><h2>Service</h2></div>${serviceGroup(s)}</div></div></div>`);
  return page;
}

// A remote server's login asks (web.py check_remote_logins: GET /api/inbox, action kind input, id rl-<login>); answered with
// POST /api/remote-logins/<login>/input. Shown where the listing was started: Set-Up's Check and the series' Check.
const RL = { id: 'rl-7f3a', login: '7f3a', service: 'AMZN', remote: 'vault', text: 'Enter the 6-digit code sent to your phone ending 42' };
function remoteAsk(s, { value = '', sending = false, err = '', gone = false } = {}) {
  const digits = /\b\d+-digit\b/i.test(RL.text);
  const form = gone ? '<div class="wait" role="status"><span class="spin" aria-hidden="true"></span>Listing episodes</div>'
    : `<form data-remote="${RL.login}" novalidate><input class="field" name="answer" aria-labelledby="rq-${RL.login}" value="${esc(value)}"
    autocomplete="one-time-code" ${digits ? 'inputmode="numeric"' : ''} ${sending ? 'readonly' : ''}>
    <button class="btn primary" ${sending ? 'aria-disabled="true" aria-label="Sending"' : ''}>${sending ? '<span class="spin"></span>' : 'Send'}</button></form>
    ${err ? `<div class="inline-err" role="alert">${ic('alert')}<span>${esc(err)}</span></div>` : ''}`;
  return `<section class="stage card ask" style="margin-bottom:var(--s5)" aria-labelledby="rq-${RL.login}"><div class="in">${amb(s)}${band(s)}<div class="copy">
    <div class="who">${glyph('warn', 'ask')}Needs Your Answer</div><div class="ttl"><b>${esc(svcName(RL.service))}</b> · Remote server ${esc(RL.remote)}</div>
    <h2 class="q" id="rq-${RL.login}">${esc(RL.text)}</h2>${form}</div></div></section>`;
}
function setupAsking(o = {}) {
  const s = byTvdb(367506), page = setupSeries(s);
  const right = `<div class="sec"><h2>On ${svcName('AMZN')}</h2></div>${remoteAsk(s, o)}`;
  return page.replace(/<div class="stack"><button class="btn primary block lg">Check Episodes<\/button><\/div>/, `<div class="stack"><button class="btn primary block lg" aria-disabled="true">
    <span class="spin" aria-hidden="true"></span>Checking</button></div></div><div>${right}`).replace(/<\/div><div><\/div><\/div><\/div>(?=[^]*$)/, '</div></div></div>');
}
function detailAsking(o = {}) {
  const s = byTvdb(371980), page = detail(s);
  return page.replace('<div><div class="sec"><h2>Service</h2></div>', `<div><div class="sec"><h2>Service</h2></div>${remoteAsk(s, o)}`)
    .replace('<button class="btn sm" data-probe>Check Episodes</button>', '<span class="status"><span class="spin" aria-hidden="true"></span>Checking</span>');
}

// Sample states: Slow Horses numbered for the aired order, Sonarr now on its DVD order; Ted Lasso no longer monitored
const HOLD_KEEP = f => { const ser = structuredClone(S.config.series), keep = S.series.map(s => ({ ...s }));
  const sh = byTvdb(372264), tl = byTvdb(383203);
  Object.assign(sh, { order: 'dvd', orders: { official: 'Aired', dvd: 'DVD' } }); Object.assign(S.config.series[372264], { season_map: { 3: 4 }, sonarr_order: 'official' });
  tl.monitored = false;
  try { return f(); } finally { restoreIn(S.config.series, ser); S.series.forEach((s, i) => { for (const k of Object.keys(s)) delete s[k]; Object.assign(s, keep[i]); }); } };
const HOLD_SCREENS = {
  'hold-library': ['Library: a series held, one not monitored', () => HOLD_KEEP(() => series({ pick: { kind: 'held', s: byTvdb(372264) } }))],
  'hold-order': ['Order changed: new episodes held', () => HOLD_KEEP(() => detailHeld(byTvdb(372264)))],
  'hold-order-saving': ['Order changed: keeping the numbering', () => HOLD_KEEP(() => detailHeld(byTvdb(372264), { saving: true }))],
  'hold-order-error': ['Order changed: save refused', () => HOLD_KEEP(() => detailHeld(byTvdb(372264), { err: 'Sonarr refused the API key.' }))],
  'hold-quiet': ['Not monitored in Sonarr', () => HOLD_KEEP(() => detailQuiet(byTvdb(383203)))],
  'hold-ask-setup': ['Set-Up: a remote server asks', () => setupAsking()],
  'hold-ask-sending': ['Set-Up: answer sending', () => setupAsking({ value: '481 207', sending: true })],
  'hold-ask-error': ['Set-Up: answer refused', () => setupAsking({ value: '481 207', err: 'HTTP 502: Bad Gateway' })],
  'hold-ask-answered': ['Set-Up: answered, listing goes on', () => setupAsking({ gone: true })],
  'hold-ask-detail': ['Series Check: a remote server asks', () => detailAsking()],
};
Object.assign(SCREENS, HOLD_SCREENS);
