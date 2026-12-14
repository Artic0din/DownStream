/* ---------- Icons: one inline sprite, stroked in currentColor ---------- */
const SPRITE = `<svg width="0" height="0" style="position:absolute" aria-hidden="true">
<symbol id="i-series" viewBox="0 0 24 24"><rect x="3.5" y="7" width="17" height="13" rx="2.5"/><path d="M6.5 4h11"/></symbol>
<symbol id="i-down" viewBox="0 0 24 24"><circle cx="12" cy="12" r="8.5"/><path d="M12 7.5v8M8.5 12.5 12 16l3.5-3.5"/></symbol>
<symbol id="i-key" viewBox="0 0 24 24"><circle cx="8" cy="15" r="4"/><path d="M11 12l8.5-8.5M16.5 6.5l2.5 2.5"/></symbol>
<symbol id="i-gear" viewBox="0 0 24 24"><path d="M4 7h9M17 7h3M4 17h3M11 17h9"/><circle cx="15" cy="7" r="2"/><circle cx="9" cy="17" r="2"/></symbol>
<symbol id="i-back" viewBox="0 0 24 24"><path d="M15 5l-7 7 7 7"/></symbol>
<symbol id="i-check" viewBox="0 0 24 24"><path d="M5 12.5l4.5 4.5L19 7.5"/></symbol>
<symbol id="i-x" viewBox="0 0 24 24"><path d="M7 7l10 10M17 7L7 17"/></symbol>
<symbol id="i-stop" viewBox="0 0 24 24"><rect x="6.5" y="6.5" width="11" height="11" rx="2"/></symbol>
<symbol id="i-play" viewBox="0 0 24 24"><path d="M8.5 5.8v12.4a.6.6 0 0 0 .9.5l9.6-6.2a.6.6 0 0 0 0-1L9.4 5.3a.6.6 0 0 0-.9.5z"/></symbol>
<symbol id="i-pause" viewBox="0 0 24 24"><path d="M9 6v12M15 6v12"/></symbol>
<symbol id="i-retry" viewBox="0 0 24 24"><path d="M4.5 12a7.5 7.5 0 1 0 2.2-5.3M4.5 4.5v4h4"/></symbol>
<symbol id="i-ask" viewBox="0 0 24 24"><path d="M9.2 9.3a2.9 2.9 0 0 1 5.6 1c0 2-2.8 2.4-2.8 4.3M12 18.2v.01"/></symbol>
<symbol id="i-search" viewBox="0 0 24 24"><circle cx="11" cy="11" r="6"/><path d="M20 20l-4.5-4.5"/></symbol>
<symbol id="i-up" viewBox="0 0 24 24"><path d="M12 19V6M6.5 11.5 12 6l5.5 5.5"/></symbol>
<symbol id="i-chev" viewBox="0 0 24 24"><path d="M9.5 6l6 6-6 6"/></symbol>
<symbol id="i-alert" viewBox="0 0 24 24"><path d="M12 4.5l8.5 15h-17z"/><path d="M12 10v4M12 17v.01"/></symbol>
<symbol id="i-bang" viewBox="0 0 24 24"><path d="M12 6.5v7M12 17.5v.01"/></symbol>
<symbol id="i-clock" viewBox="0 0 24 24"><circle cx="12" cy="12" r="8"/><path d="M12 8v4.5l3 2"/></symbol>
<symbol id="i-tray" viewBox="0 0 24 24"><path d="M4 13.5l2.5-8h11l2.5 8v5H4z"/><path d="M4 13.5h5l1 2h4l1-2h5"/></symbol>
<symbol id="i-shield" viewBox="0 0 24 24"><path d="M12 3.5l7 3v5c0 4.5-3 7.7-7 9-4-1.3-7-4.5-7-9v-5z"/></symbol>
<symbol id="i-sync" viewBox="0 0 24 24"><path d="M19.5 12a7.5 7.5 0 0 1-13 5.1M4.5 12a7.5 7.5 0 0 1 13-5.1M17.5 3.5v3.4h-3.4M6.5 20.5v-3.4h3.4"/></symbol>
<symbol id="i-trash" viewBox="0 0 24 24"><path d="M5 7h14M10 7V5h4v2M7 7l1 12.5h8L17 7"/></symbol>
<symbol id="i-copy" viewBox="0 0 24 24"><rect x="8.5" y="8.5" width="11" height="11" rx="2.5"/><path d="M15.5 5.5a2 2 0 0 0-2-2h-8a2 2 0 0 0-2 2v8a2 2 0 0 0 2 2"/></symbol>
<symbol id="i-mark" viewBox="0 0 24 24"><path d="M4 8.5c2.7-2 5.3-2 8 0s5.3 2 8 0M4 13.5c2.7-2 5.3-2 8 0s5.3 2 8 0"/><path d="M12 15.5v4.5M9.5 18 12 20.5 14.5 18"/></symbol>
</svg>`;

/* ---------- Helpers ---------- */
const ic = (n, c = '') => `<svg class="ic ${c}" aria-hidden="true"><use href="#i-${n}"/></svg>`;
const esc = v => String(v ?? '').replace(/[&<>"]/g, ch => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[ch]));
const S = DATA.state, NAMES = S.service_names, ZONE = 'Australia/Melbourne';
const svcName = t => NAMES[t] || t;
const fmtDate = iso => new Date(iso).toLocaleDateString('en-AU',
  { day: 'numeric', month: 'short', timeZone: ZONE, ...(iso.slice(0, 4) !== NOW.slice(0, 4) ? { year: 'numeric' } : {}) });
const fmtTime = iso => new Date(iso).toLocaleTimeString('en-AU', { hour: '2-digit', minute: '2-digit', hour12: false, timeZone: ZONE });
const when = iso => fmtDate(iso) === fmtDate(NOW) ? fmtTime(iso) : fmtDate(iso);
const epochIso = s => new Date(s * 1000).toISOString();
const gb = b => `${(b / 1e9).toFixed(1)} GB`;
const gb2 = b => (b / 1e9).toFixed(2);
const pct = p => `${Math.floor(p)}%`;  // floor: 99.6% is not done
const plural = (n, one, many) => `${n} ${n === 1 ? one : many}`;
const code = e => `S${String(e.seasonNumber).padStart(2, '0')}E${String(e.episodeNumber).padStart(2, '0')}`;
const seasonList = ss => { const n = ss.map(s => s.season); const run = n.every((v, i) => !i || v === n[i - 1] + 1);
  return n.length === 1 ? `Season ${n[0]}` : run ? `Seasons ${n[0]}–${n[n.length - 1]}` : `Seasons ${n.slice(0, -1).join(', ')} and ${n[n.length - 1]}`; };
const ymd = iso => new Date(iso).toLocaleDateString('en-CA', { timeZone: ZONE }).split('-').map(Number);
// When the service has an episode airing at iso: DownStream's release_time on the airing's local day + release_day
// (sync.py release_slot); without one, Sonarr's airing time. shortcut: ignores a `broadcast` schedule, which moves the day too.
function release(tvdbId, iso) {
  if (!iso) return null;
  const u = S.config.series[tvdbId] || {}, own = !!u.release_time || (u.release_day || 0) < 0, [y, m, d] = ymd(iso);
  return { date: Date.UTC(y, m - 1, d + (own ? u.release_day || 0 : 0)), time: own ? u.release_time || '00:00' : fmtTime(iso) };
}
const utcDay = (date, o) => new Date(date).toLocaleDateString('en-AU', { ...o, timeZone: 'UTC' });
const wdDate = date => `${utcDay(date, { weekday: 'short' })} ${utcDay(date, { day: 'numeric', month: 'short' })}`;
function nextShort(r) {
  const [y, m, d] = ymd(NOW), n = Math.round((r.date - Date.UTC(y, m - 1, d)) / 864e5);
  if (new Date(r.date).getUTCFullYear() !== y) return utcDay(r.date, { day: 'numeric', month: 'short', year: 'numeric' });
  if (n > 6) return wdDate(r.date);
  return `${n === 0 ? 'Today' : n === 1 ? 'Tomorrow' : utcDay(r.date, { weekday: 'short' })} ${r.time}`;
}
const nextLong = r => `${wdDate(r.date)} · ${r.time}`;
const byTvdb = id => S.series.find(s => s.tvdbId === id);
const managed = s => !!S.config.series[s.tvdbId];
const active = () => DATA.live.filter(c => !c.waiting), queued = () => DATA.live.filter(c => c.waiting);
const prompts = () => active().filter(c => c.prompt);
const needsSignIn = () => Object.entries(S.authentication).filter(([t, a]) => a.needs_user_action && DATA.cookies.used.includes(t)).length;
const glyph = (cls, icon, lg = false) => `<span class="glyph ${cls} ${lg ? 'lg' : ''}" aria-hidden="true">${ic(icon, /stop|play/.test(icon) ? 'fill' : '')}</span>`;
const img = (src, cls = '', alt = '') => src ? `<img src="${src}" alt="${esc(alt)}" class="${cls}" decoding="async">` : '';
const thumbOf = s => s && s.fanart ? s.fanart.replace('/f-', '/t-') : null;
const ko = s => s.language === 'Korean' ? 'lang="ko"' : '';
const isMux = c => String(c.live?.phase || '').startsWith('mux');
// An approval or a sign-in in the Open:/Code: lines sync.py approval_from_job writes: the link and the code apart
const activation = msg => ({ text: msg.split('\n')[0], url: (msg.match(/^Open: (\S+)/m) || [])[1], code: (msg.match(/^Code: (\S+)/m) || [])[1] });

/* ---------- Shell ---------- */
const NAV = () => [['series', 'Series', 'series', S.series.length, 0], ['schedule', 'Schedule', 'cal', 0, 0], ['downloads', 'Downloads', 'down', DATA.busy.running + DATA.busy.queued, dlNeeds()],
  ['services', 'Services', 'key', 0, needsSignIn()], ['settings', 'Settings', 'gear', 0, 0]];
const badge = n => n ? `<span class="dot" aria-hidden="true">${n}</span>` : '';
const needLabel = (l, w) => w ? `${l}, ${w === 1 ? '1 needs you' : `${w} need you`}` : l;
function shell(tab, body, { overlay = '', bar = '', counts = true, at = tab } = {}) {
  const nav = NAV(), cur = k => k === tab ? 'aria-current="page"' : '';
  const side = sideNav(at, counts);
  const tabs = nav.map(([k, l, i, , w]) => `<a href="#/${k}" data-nav="${k}" ${cur(k)} aria-label="${needLabel(l, w)}">${ic(i)}<span>${l}</span>${badge(w)}</a>`);
  return `<nav class="side material" aria-label="DownStream">${side}</nav>
    <div class="scroll"><main class="main" id="main">${body}</main></div>
    ${bar || `<nav class="tabbar material" aria-label="DownStream">${tabs.join('')}</nav>`}${overlay}`;
}
const empty = (icon, title, text = '', action = '', bad = false) => `<div class="empty"><span class="eicon ${bad ? 'bad' : ''}">${ic(icon)}</span>
  <h2>${title}</h2>${text ? `<p>${text}</p>` : ''}${action}</div>`;
const skLines = (w = [62, 40]) => `<div><div class="sk l" style="width:${w[0]}%"></div><div class="sk l" style="width:${w[1]}%"></div></div>`;
const skRows = n => `<div class="group" aria-hidden="true">${Array.from({ length: n }, (_, i) => `<div class="cell">${skLines([62 - (i * 7) % 20, 40])}
  <div class="sk l" style="width:56px"></div></div>`).join('')}</div>`;
const skEps = (n, pick = false) => `<div class="eps" aria-hidden="true">${Array.from({ length: n }, (_, i) => `<div class="ep">${pick ? '<span></span>' : ''}
  <div class="still sk"></div>${skLines([70 - i * 9, 42])}<span></span></div>`).join('')}</div>`;
let uid = 0;
// A real input with a visible label; err and note are linked to it
function field(label, value = '', { type = 'text', err = '', note = '', trail = '', attrs = '', area = false, by = '' } = {}) {
  const id = `f${++uid}`, d = err || note ? `aria-describedby="${id}n"` : '', inv = err ? 'aria-invalid="true"' : '';
  if (by) attrs += ` aria-labelledby="${by} ${id}l"`;  // names a repeated label by its section: Sonarr URL, Downloader URL
  const input = area ? `<textarea class="field" id="${id}" ${inv} ${d} ${attrs} spellcheck="false">${esc(value)}</textarea>`
    : `<input class="field" id="${id}" type="${type}" value="${esc(value)}" ${inv} ${d} ${attrs}>`;
  const sub = err ? `<p class="fnote bad" id="${id}n">${ic('alert')}${err}</p>` : note ? `<p class="fnote" id="${id}n">${note}</p>` : '';
  return `<div class="fcell"><label for="${id}" ${by ? `id="${id}l"` : ''}>${label}</label>${trail ? `<div class="frow">${input}${trail}</div>` : input}${sub}</div>`;
}
// A stored key: never sent back, so the field is empty; the placeholder says one is saved
const secret = (label, o = {}) => field(label, '', { type: 'password', attrs: 'placeholder="••••••••••" autocomplete="off"', ...o });
const pwField = label => field(label, '', { type: 'password', attrs: 'autocomplete="current-password"' });
const runsField = (local = false) => `<fieldset class="fcell"><legend>Runs</legend><div class="seg">${['Remote', 'Local'].map((l, i) =>
  `<label><input type="radio" name="runs" value="${l.toLowerCase()}" ${!!i === local ? 'checked' : ''}>${l}</label>`).join('')}</div></fieldset>`;
function sheet(title, body, { left = 'Cancel', right = '', rightOff = false } = {}) {
  return `<div class="scrim" data-close></div><div class="sheet" role="dialog" aria-modal="true" aria-labelledby="sheet-t"><div class="grab" aria-hidden="true"></div>
  <form><div class="bar-h"><span class="l">${left ? `<button class="btn sm" type="button" data-close>${left}</button>` : ''}</span><h2 id="sheet-t" tabindex="-1">${title}</h2>
  <span class="r">${right ? `<button class="btn sm primary" data-close ${rightOff ? 'disabled' : ''}>${right}</button>` : ''}</span></div>${body}</form></div>`;
}
const rowBtn = (label, attrs = '', trail = '') => `<button class="cell go" ${attrs}><span>${label}</span><span class="trail">${trail}${ic('chev', 'chev')}</span></button>`;

/* ---------- Series ---------- */
function tileState(s) {
  const cards = DATA.live.filter(c => c.tvdbId === s.tvdbId);
  const run = cards.find(c => !c.waiting && !c.prompt && c.step === 'downloading' && !isMux(c));
  if (cards.some(c => c.prompt)) return { flag: ['warn', 'ask', 'Question'] };
  if (S.health[s.tvdbId]) return { flag: ['bad', 'bang', 'Failing'] };
  if (run) return { line: run.live.progress, sub: `Downloading · ${pct(run.live.progress)}` };
  if (cards.some(c => !c.waiting)) return { line: 100, sub: 'Finishing' };
  if (cards.some(c => c.paused)) return { flag: ['neutral', 'pause', 'Paused'] };
  if (cards.length) return { sub: 'Queued' };
  return {};
}
// Status shows once: a flag on the poster or the line under it; a flagged tile's line says when or where
const typePoster = (s, attrs = '') => `<div class="poster type" ${attrs}><span class="k">${esc([s.network, s.year].filter(Boolean).join(' · '))}</span>
  <span class="pt" ${ko(s)}>${esc(s.title)}</span>`;
function tile(s) {
  const m = managed(s), st = m ? tileState(s) : {}, r = release(s.tvdbId, s.nextAiring);
  const sub = st.sub || (r ? nextShort(r) : m ? svcName(S.config.series[s.tvdbId].service) : s.network || '');
  const count = m && s.missing ? `<span class="count" aria-hidden="true">${s.missing}</span>` : '';
  const flag = st.flag ? `<span class="flag ${st.flag[0]}" aria-hidden="true">${ic(st.flag[1])}${st.flag[2]}</span>` : '';
  const line = st.line != null ? `<span class="line" aria-hidden="true"><i style="--p:${st.line}%"></i></span>` : '';
  const name = [s.title, m && s.missing ? plural(s.missing, 'missing episode', 'missing episodes') : '', st.flag ? st.flag[2] : '', sub].filter(Boolean).join(', ');
  return `<a class="tile" href="#/series/${s.tvdbId}" data-tvdb="${s.tvdbId}" aria-label="${esc(name)}" title="${esc(s.title)}">
    ${s.poster ? `<div class="poster">${img(s.poster)}` : typePoster(s, count ? `style="--cw:${String(s.missing).length}"` : '')}${count}${flag}${line}</div>
    ${s.poster ? `<div class="name ell" ${ko(s)}>${esc(s.title)}</div>` : ''}<div class="sub ell">${sub}</div></a>`;
}
function heroPick() {
  const mine = c => managed(byTvdb(c.tvdbId)), ask = prompts().find(mine);  // a run can outlive Stop Managing
  if (ask) return { kind: 'ask', s: byTvdb(ask.tvdbId), c: ask };
  const run = active().find(c => mine(c) && c.step === 'downloading' && !isMux(c));
  if (run) return { kind: 'run', s: byTvdb(run.tvdbId), c: run };
  const next = S.series.filter(s => managed(s) && s.nextAiring > NOW).sort((a, b) => a.nextAiring.localeCompare(b.nextAiring))[0];
  return next ? { kind: 'next', s: next } : null;
}
const logoOrTitle = (s, tag = 'h2', id = '') => `<${tag} class="logo" ${id ? `id="${id}"` : ''}>${s.clearlogo ? img(s.clearlogo, '', s.title)
  : `<span class="tt ${[...s.title].length > 24 ? 'long' : ''}" ${ko(s)}>${esc(s.title)}</span>`}</${tag}>`;
const amb = s => s && (s.fanart || s.poster) ? `<div class="amb" aria-hidden="true">${img(s.fanart || s.poster)}</div>` : '';
const band = s => s && s.fanart ? `<div class="band">${img(s.fanart)}</div>` : '';
const epLine = (sxxeyy, title) => [sxxeyy, title && title !== 'TBA' ? esc(title) : ''].filter(Boolean).join(' · ');
function feature(p) {
  const s = p.s, c = p.c, ne = s.nextEpisode, svc = svcName(S.config.series[s.tvdbId].service);
  const status = p.kind === 'ask' ? `<span class="status warn">${glyph('warn', 'ask')}Needs Your Answer</span>`
    : p.kind === 'run' ? `<span class="status">${glyph('', 'down')}Downloading · <span class="num">${pct(c.live.progress)}</span></span>`
    : `<span class="status">${glyph('', 'clock')}New Episode ${nextShort(release(s.tvdbId, s.nextAiring))}</span>`;
  const meta = c ? `${epLine(c.sxxeyy, c.title)} · ${svcName(c.service)}` : ne ? `${epLine(ne.sxxeyy, ne.title)} · ${svc}` : '';
  const acts = p.kind === 'ask' ? `<a class="btn primary" href="#/downloads">Answer</a><a class="btn" href="#/series/${s.tvdbId}">Open Series</a>`
    : `<a class="btn primary" href="#/series/${s.tvdbId}">Open Series</a>`;
  const bar = p.kind === 'run' ? `<div class="bar" style="max-width:320px;--p:${c.live.progress}%"><i></i></div>` : '';
  return `<section class="stage card feature" aria-labelledby="ft-h" data-tvdb="${s.tvdbId}"><div class="in">${amb(s)}${band(s)}<div class="copy">${status}
    ${logoOrTitle(s, 'h2', 'ft-h')}${meta ? `<div class="meta">${meta}</div>` : ''}${bar}<div class="acts">${acts}</div></div></div></section>`;
}
const seriesHead = (off = 0, q = '', open = false) => `<div class="titlebar"><h1 class="large" id="view-h">Series</h1><div class="tb-acts">
  ${off ? `<a class="jump" href="#not-managed">Available to Manage <span class="num">${off}</span>${ic('chev')}</a>` : ''}
  ${searchBox(q, 'wide-only')}<button class="icon-btn narrow-only" data-search aria-label="Search" aria-expanded="${open}">${ic('search')}</button></div></div>`;
const searchBox = (q, cls) => `<form class="search ${cls}" role="search">${ic('search')}<input type="search" aria-label="Search Series" placeholder="Search"
  value="${esc(q)}" autocomplete="off" spellcheck="false"></form>`;
// Search filters the shelf by title as it is typed (client-side); the hero steps aside while it does
function series({ list = S.series, pick = heroPick(), q = '', open = false } = {}) {
  if (q) { const k = q.toLocaleLowerCase(); list = list.filter(s => s.title.toLocaleLowerCase().includes(k)); pick = null; }
  const on = list.filter(managed), off = list.filter(s => !managed(s));
  const sec = (id, h, l) => `<section aria-labelledby="${id}"><div class="sec"><h2 id="${id}">${h} <span class="n num">${l.length}</span></h2></div>
    <div class="grid">${l.map(tile).join('')}</div></section>`;
  const box = open || q ? searchBox(q, 'narrow-only') : '';
  if (q && !list.length) return shell('series', `${seriesHead(0, q, true)}${box}${empty('search', `No Results for “${esc(q)}”`, '',
    '<button class="btn" data-clearsearch>Clear Search</button>')}`);
  return shell('series', `${seriesHead(off.length, q, !!box)}${box}${pick ? feature(pick) : ''}${on.length ? sec('managed', 'Managed', on) : ''}
    ${off.length ? sec('not-managed', 'Available to Manage', off) : ''}`);
}
const seriesLoading = () => shell('series', `${seriesHead()}<div class="sk feature-sk" aria-hidden="true"></div><div class="sec">
  <span class="sk l" style="width:120px;height:20px"></span></div><div class="grid" aria-hidden="true">${Array.from({ length: 9 }, () =>
  '<div><div class="poster sk"></div><div class="sk l" style="width:72%;margin-top:10px"></div></div>').join('')}</div>
  <span class="sr" role="status">Loading series</span>`, { counts: false });
const seriesEmpty = () => shell('series', `${seriesHead()}${empty('series', 'No Series in Sonarr', 'Add a series in Sonarr and it appears here.')}`);
const seriesError = () => shell('series', `${seriesHead()}${empty('alert', 'Can’t Reach Sonarr',
  'Check its address in Settings › Sonarr and that Sonarr is running, then try again. (Connection refused)',
  '<button class="btn primary">Try Again</button>', true)}`, { counts: false });
const seriesNoMatch = () => series({ q: 'Brokenwood' });

/* ---------- Series detail ---------- */
const liveFor = id => DATA.live.find(c => c.episodeId === id);
function metaLine(s) {
  return [s.year, s.certification ? `<span class="cert">${esc(s.certification)}</span>` : '', (s.genres || []).slice(0, 2).join(', '),
    s.seasonCount ? plural(s.seasonCount, 'Season', 'Seasons') : ''].filter(Boolean).join('<span aria-hidden="true">·</span>');
}
function detailHero(s, { acts = '', loading = false } = {}) {
  const over = loading ? '<div aria-hidden="true"><div class="sk l" style="width:96%"></div><div class="sk l" style="width:70%"></div></div>'
    : s.overview ? `<p class="over clamp3" id="ov-${s.tvdbId}">${esc(s.overview)}</p>
    <button class="more" aria-expanded="false" aria-controls="ov-${s.tvdbId}">More</button>` : '';
  const art = s.fanart ? `<div class="art">${img(s.fanart)}<div class="veil"></div></div>` : '';
  return `<div class="navrow wide-only"><a class="back" href="#/series">${ic('back')}Series</a></div>
    <section class="stage hero" aria-labelledby="view-h" data-hero="${s.tvdbId}"><div class="in">${amb(s)}${art}
    <a class="icon-btn glass backbtn narrow-only" href="#/series" aria-label="Back to Series">${ic('back', 'b')}</a>
    <div class="copy">${logoOrTitle(s, 'h1', 'view-h')}<div class="meta">${metaLine(s)}</div>${over}${acts ? `<div class="acts">${acts}</div>` : ''}</div></div></section>`;
}
// Missing: Slow Horses from its episode list; the rest from downloads, history and GET /api/missing
function missingFor(s) {
  if (s.tvdbId === 372264) return DATA.episodes.filter(e => !e.hasFile && e.airDateUtc && e.airDateUtc <= NOW).map(e => ({ ...e, sxxeyy: code(e) }));
  const out = new Map(), add = (x, extra) => out.has(x.sxxeyy) || out.set(x.sxxeyy, { sxxeyy: x.sxxeyy, title: x.title, ...extra });
  DATA.live.filter(c => c.tvdbId === s.tvdbId).forEach(c => add(c, { id: c.episodeId }));
  DATA.history.filter(h => h.tvdbId === s.tvdbId && h.outcome !== 'downloaded').forEach(h => add(h, { id: h.episodeId, hist: h }));
  (DATA.missingEps[s.tvdbId] || []).forEach(e => add(e));
  return [...out.values()].sort((a, b) => a.sxxeyy.localeCompare(b.sxxeyy));
}
// GET /api/upgrades?tvdb= (web.py upgrades); the check going on is GET /api/upgrades scan. noLadder: POST /api/upgrades/check
// answers 400 (sync.py unset_ladder), which only another Sonarr with no ladder can do, so the action is left out.
const upgradesOf = s => DATA.upgrades[s.tvdbId] || { scanned: false, items: [] };
const upgradeFor = (s, id) => upgradesOf(s).items.find(i => i.episodeId === id && !i.running && !liveFor(id));
function upgradeState(s, { noLadder = false } = {}) {
  const U = upgradesOf(s), scan = DATA.upgradeScan, n = U.items.filter(i => !i.running && !liveFor(i.episodeId)).length;
  if (scan.running && scan.series === s.title) return `<span class="sec-acts"><span class="status"><span class="spin" aria-hidden="true"></span>
    ${scan.stopping ? 'Stopping' : 'Checking for Upgrades'}</span><button class="btn sm" data-upstop ${scan.stopping ? 'disabled' : ''}>Stop</button></span>`;
  if (n) return `<a class="jump" href="#/series/${s.tvdbId}/episodes">${plural(n, 'Upgrade', 'Upgrades')}${ic('chev')}</a>`;
  if (!U.scanned && !noLadder) return '<button class="btn sm" data-upcheck>Check for Upgrades</button>';
  return '';
}
// No still: the series' art stands in, dimmed, else its mark (the episode number is in the line beside it)
const stillOf = (e, s) => e.still ? `<div class="still">${img(e.still)}</div>` : thumbOf(s) ? `<div class="still alt">${img(thumbOf(s))}</div>`
  : `<div class="still none" aria-hidden="true">${ic('series')}</div>`;
const epMeta = e => [e.sxxeyy || code(e), e.airDateUtc ? fmtDate(e.airDateUtc) : ''].filter(Boolean).join(' · ')
  + (e.runtime ? `<span class="wide-only"> · ${e.runtime} min</span>` : '');
function epTrail(e, series) {
  const c = liveFor(e.id), h = e.hist, name = `${series} ${e.sxxeyy}`;
  if (c && c.waiting) return `<span class="status">${c.paused ? 'Paused' : 'Queued'}</span>`;
  if (c && c.prompt) return `<span class="status warn">${glyph('warn', 'ask')}Needs your answer</span>`;
  if (c && (c.step !== 'downloading' || isMux(c))) return `<span class="status">${isMux(c) ? 'Muxing' : 'Finishing'}</span>`;
  if (c) return `<span class="num" data-pct="${c.id}">${pct(c.live.progress)}</span>
    <span class="ring" data-ring="${c.id}" style="--p:${c.live.progress}" role="img" aria-label="Downloading ${pct(c.live.progress)}"></span>`;
  const go = `data-dl="${e.id || ''}" data-sx="${e.sxxeyy}"`;
  if (h && OUT[h.outcome].retry) return `<button class="btn sm" ${go} aria-label="Retry ${esc(name)}">${ic('retry')}Retry</button>`;
  if (h) return `<span class="status ${OUT[h.outcome].cls}">${esc(OUT[h.outcome].text(h))}</span>`;
  return `<button class="btn sm" ${go} aria-label="Download ${esc(name)}">Download</button>`;
}
const missingRows = (s, rows) => `<div class="eps">${rows.map(e => `<div class="ep">${stillOf(e, s)}<div><div class="t">${esc(e.title)}</div>
  <div class="s">${epMeta(e)}</div></div><div class="trail">${epTrail(e, s.title)}</div></div>`).join('')}</div>`;
function serviceGroup(s, { check = '' } = {}) {
  const show = S.config.series[s.tvdbId], P = DATA.probe, own = s.tvdbId === 372264;
  const ck = check || (own ? `<div><div>${seasonList(P.seasons)} · ${P.count} episodes</div><div class="s">Checked ${when(P.checked)}</div></div>`
    : '<div><div>Listing</div><div class="s">Not checked yet</div></div>');
  return `<div class="group"><button class="cell" data-pick="${s.tvdbId}"><div><div class="t">Service</div><div class="s ell">${esc(show.title.replace('https://', ''))}</div>
    </div><span class="trail">${svcName(show.service)}${ic('chev', 'chev')}</span></button>
    <div class="cell">${ck}<div class="trail"><button class="btn sm" data-probe>Check Episodes</button></div></div></div>
    <div class="group"><button class="cell destructive" data-stop="${s.tvdbId}">Stop Managing</button></div>`;
}
const epLink = (s, primary = false) => `<a class="btn ${primary ? 'primary' : ''} lg" href="#/series/${s.tvdbId}/episodes">All Episodes</a>`;
function detail(s = byTvdb(372264), { loading = false, noLadder = false } = {}) {
  if (s.tvdbId === 397424 && !loading) return detailFailing(s);
  const up = loading ? '' : upgradeState(s, { noLadder });
  const rows = loading ? [] : missingFor(s), idle = rows.filter(e => !liveFor(e.id)).length;
  const acts = `${idle ? `<button class="btn primary lg" data-dlall>${ic('down')}Download ${plural(idle, 'Episode', 'Episodes')}</button>` : ''}${epLink(s, !idle && !loading)}`;
  const left = loading ? `<div class="sec"><h2>Missing</h2></div>${skEps(3)}<span class="sr" role="status">Loading episodes</span>`
    : rows.length ? `<div class="sec"><h2>Missing <span class="n num">${rows.length}</span></h2>${up}</div>${missingRows(s, rows)}`
    : `<div class="sec"><h2>Missing</h2>${up}</div><p class="quiet">Every aired episode is in Sonarr.</p>`;
  return shell('series', `${detailHero(s, { acts: loading ? epLink(s) : acts, loading })}<div class="after-hero"><div class="cols">
    <div>${left}</div><div><div class="sec"><h2>Service</h2></div>${serviceGroup(s)}</div></div></div>`);
}
function detailFailing(s = byTvdb(397424)) {
  const h = S.health[s.tvdbId], rows = missingFor(s), ne = s.nextEpisode, r = release(s.tvdbId, s.nextAiring);
  const acts = `<button class="btn primary lg" data-retry>${ic('retry')}Retry</button>${epLink(s)}`;
  const next = ne && r ? `<div class="sec"><h2>Next</h2></div><div class="group"><div class="cell"><div><div class="t">${epLine(ne.sxxeyy, ne.title)}</div>
    <div class="s">${nextLong(r)}</div></div></div></div>` : '';
  const failed = `<div><div class="status bad">${glyph('bad', 'x')}Check Failed</div><div class="s">${esc(h.cause)}</div></div>`;
  return shell('series', `${detailHero(s, { acts })}<div class="after-hero"><div class="cols"><div>
    <div class="group" style="margin-top:var(--s6)"><div class="banner">${glyph('bad', 'bang', true)}<div><div class="t">Last ${h.failing} Downloads Failed</div>
    <div class="s">${esc(h.cause)}</div></div><span></span></div></div>
    <div class="sec"><h2>Missing <span class="n num">${rows.length}</span></h2></div>${missingRows(s, rows)}${next}
    </div><div><div class="sec"><h2>Service</h2></div>${serviceGroup(s, { check: failed })}</div></div></div>`);
}

/* ---------- Set up a series ---------- */
function setupSeries(s = byTvdb(367506), { checked = false, err = false } = {}) {
  const svc = S.network_services[s.tvdbId], rings = s.tvdbId === 367506, R = rings ? DATA.search.results : [], P = DATA.setupProbe;
  const [from, to] = Object.entries(P.season_map)[0];
  const svcCell = `<button class="cell" data-pick="${s.tvdbId}"><span class="t">Service</span><span class="trail">${svc ? svcName(svc) : 'Choose'}${ic('chev', 'chev')}</span></button>`;
  const search = field('Series', checked ? R[0].url.replace('https://', '') : rings ? 'Rings of Power' : s.title,
    { trail: '<button class="btn sm" type="button">Search</button>', err: err ? `${svcName(svc)} can’t be searched: paste the series’ URL instead` : '' });
  const results = R.length && !err ? `<div class="sec"><h2>Results</h2></div><fieldset class="group"><legend class="sr">Results</legend>${R.map((r, i) =>
    `<label class="cell lead"><input class="tick" type="radio" name="res" ${i ? '' : 'checked'}><div><div class="t">${esc(r.title)}</div>
    <div class="s clamp2">${r.label} · ${esc(r.description)}</div></div><span></span></label>`).join('')}</fieldset>` : '';
  const right = checked ? `<div class="sec"><h2>On ${svcName(svc)}</h2></div><div class="group"><div class="cell"><div>
    <div class="t">${seasonList(P.seasons)} · ${P.count} episodes</div><div class="s">${esc(P.series)}</div></div>
    <div class="trail">${glyph('ok', 'check')}<span class="sr">Found</span></div></div></div>
    <div class="sec"><h2>Numbering</h2></div><div class="group"><div class="cell"><div>Sonarr season ${from} is season ${to} on ${svcName(svc)}</div>
    <div class="trail"><button class="btn sm">Accept</button></div></div></div>
    <div class="stack"><button class="btn primary block lg">Start Managing</button></div>`
    : results ? `${results}<div class="stack"><button class="btn primary block lg">Check Episodes</button></div>` : '';
  return shell('series', `${detailHero(s)}<div class="after-hero"><div class="cols"><div><div class="sec"><h2>Set Up</h2></div>
    <div class="group">${svcCell}${search}</div>${whereToWatch(s)}</div><div>${right}</div></div></div>`);
}
function servicePicker(s = byTvdb(367506)) {
  const cur = (S.config.series[s.tvdbId] || {}).service || S.network_services[s.tvdbId];
  const list = S.services.slice().sort((a, b) => svcName(a).localeCompare(svcName(b))).map(t => `<button class="cell" role="option"
    aria-selected="${t === cur}" data-close><span>${svcName(t)}</span><span class="trail">${t === cur ? ic('check', 'b') : ''}</span></button>`).join('');
  return sheet('Service', `<div class="group" role="listbox" aria-label="Service">${list}</div>`);
}

/* ---------- Episodes ---------- */
// Slow Horses has its whole list (GET /api/series/2/episodes); the others list what this mock knows of them
function episodesOf(s) {
  if (s.tvdbId === 372264) return DATA.episodes;
  const done = DATA.history.filter(h => h.tvdbId === s.tvdbId && h.outcome === 'downloaded')
    .map(h => ({ sxxeyy: h.sxxeyy, title: h.title, id: h.episodeId, hasFile: true }));
  return [...missingFor(s), ...done].map(e => ({ ...e, seasonNumber: +e.sxxeyy.slice(1, 3), episodeNumber: +e.sxxeyy.slice(4),
    airDateUtc: e.airDateUtc || null, aired: true })).sort((a, b) => a.sxxeyy.localeCompare(b.sxxeyy));
}
function epRow(s, e, sel) {
  const c = liveFor(e.id), future = !e.aired && (!e.airDateUtc || e.airDateUtc > NOW), x = { ...e, sxxeyy: e.sxxeyy || code(e) };
  const f = e.hasFile ? e.file ? `${e.file.height}p · ${gb(e.file.size)}` : 'On disk' : '';
  const body = `${stillOf(x, s)}<div><div class="t">${esc(e.title)}</div><div class="s">${epMeta(x)}</div>${f ? `<div class="s narrow-only">${f}</div>` : ''}</div>`;
  if (c) return `<div class="ep"><span></span>${body}<div class="trail">${epTrail(x, s.title)}</div></div>`;
  const u = e.hasFile && upgradeFor(s, e.id);
  if (u) return `<label class="ep pick upg"><input class="tick" type="checkbox" data-kind="up" ${sel ? 'checked' : ''}>${stillOf(x, s)}<div>
    <div class="t">${esc(e.title)}</div><div class="s">${epMeta(x)}</div><div class="up">${ic('up')}<span>${esc(u.file)} → ${esc(u.better)}</span></div></div><span></span></label>`;
  if (e.hasFile) return `<div class="ep disk"><span></span>${body}<div class="trail wide-only">${f}</div></div>`;
  if (future) return `<div class="ep dim"><span></span>${body}<div class="trail">${e.airDateUtc ? nextLong(release(s.tvdbId, e.airDateUtc)) : 'Not announced'}</div></div>`;
  return `<label class="ep pick"><input class="tick" type="checkbox" data-kind="miss" ${sel ? 'checked' : ''}>${body}<span></span></label>`;
}
const epTop = (s, n = 1, off = false) => { const dl = `<button class="btn primary" data-seldl ${n && !off ? '' : 'disabled'}>${ic('down')}Download</button>`;
  return `<div class="eptop"><div class="navrow"><a class="back" href="#/series/${s.tvdbId}">${ic('back')}${esc(s.title)}</a></div>
  <div class="titlebar"><h1 class="large" id="view-h">Episodes</h1><div class="wide-only" style="display:flex;gap:12px;align-items:center">
  <span class="quiet" data-selcount>${n ? `${n} Selected` : 'Select Episodes'}</span>${dl}</div></div></div>`; };
const selBar = (n, off = false) => `<div class="tabbar material selbar" role="toolbar" aria-label="Selection"><span data-selcount>${n ? `${n} Selected`
  : 'Select Episodes'}</span><button class="btn primary" data-seldl ${n && !off ? '' : 'disabled'}>${ic('down')}Download</button></div>`;
function episodes(s = byTvdb(372264), { only = [6, 5], loading = false, pick = null } = {}) {
  if (loading) return shell('series', `${epTop(s, 0, true)}<div class="eplist"><div class="sec"><span class="sk l" style="width:110px;height:20px"></span></div>
    ${skEps(6, true)}</div><span class="sr" role="status">Loading episodes</span>`, { bar: selBar(0, true) });
  const eps = episodesOf(s), nums = [...new Set(eps.map(e => e.seasonNumber))].sort((a, b) => b - a).filter(n => s.tvdbId !== 372264 || only.includes(n));
  const sel = new Set(pick || (s.tvdbId === 372264 ? [ep6(6)] : []));
  const groups = nums.map(n => { const list = eps.filter(e => e.seasonNumber === n);
    const miss = list.filter(e => !e.hasFile && !liveFor(e.id) && (e.aired || e.airDateUtc <= NOW)), ups = list.filter(e => e.hasFile && upgradeFor(s, e.id));
    const acts = [[miss, 'miss'], [ups, 'up']].filter(([l]) => l.length).map(([l, k]) => { const L = selLabel(k, l.every(e => sel.has(e.id)));
      return `<button class="btn sm" data-selall="${k}" aria-label="${L}, Season ${n}">${L}</button>`; }).join('');
    return `<section aria-labelledby="sn-${n}"><div class="sec"><h2 id="sn-${n}">Season ${n}</h2>${acts ? `<span class="sec-acts">${acts}</span>` : ''}</div>
    <div class="eps">${list.map(e => epRow(s, e, sel.has(e.id))).join('')}</div></section>`; });
  if (!groups.length) return epErr(s, empty('check', 'Nothing Missing', `Every aired episode of ${esc(s.title)} is in Sonarr.`));
  return shell('series', `${epTop(s, sel.size)}<div class="eplist">${groups.join('')}</div>`, { bar: selBar(sel.size) });
}
// Select Missing / Select Upgrades for a season, or Deselect once every one of them is picked
const selLabel = (k, all) => `${all ? 'Deselect' : 'Select'} ${k === 'up' ? 'Upgrades' : 'Missing'}`;
const ep6 = n => DATA.episodes.find(e => e.seasonNumber === 6 && e.episodeNumber === n).id;
const epErr = (s, body) => shell('series', `${epTop(s, 0, true)}${body}`, { bar: selBar(0, true) });
const episodesError = (s = byTvdb(372264)) => epErr(s, empty('alert', 'Can’t Load Episodes',
  'Sonarr answered with an error. Check its address and Sonarr’s log, then try again. (500 Internal Server Error)', '<button class="btn primary">Try Again</button>', true));
const episodesNone = (s = byTvdb(372264)) => epErr(s, empty('series', 'No Episodes in Sonarr', 'Sonarr hasn’t listed any episodes for this series yet.'));

/* ---------- Downloads ---------- */
const srcLine = (c, svc) => `<div class="ttl"><b>${esc(c.series)}</b> · ${epLine(c.sxxeyy, c.title)} · ${svcName(svc)}</div>`;
function askCard(c, { value = '', sending = false, gone = false } = {}) {
  const s = byTvdb(c.tvdbId), q = c.prompt, digits = /\b\d+-digit\b/i.test(q.text);
  const form = gone ? '<div class="wait" role="status"><span class="spin" aria-hidden="true"></span>No longer waiting for an answer</div>'
    : `<form data-answer="${c.id}" novalidate><input class="field" id="a-${q.id}" name="answer" aria-labelledby="q-${q.id}" value="${esc(value)}"
    autocomplete="one-time-code" ${digits ? 'inputmode="numeric"' : ''} ${sending ? 'readonly' : ''}>
    <button class="btn primary" ${sending ? 'aria-disabled="true" aria-label="Sending"' : ''}>${sending ? '<span class="spin"></span>' : 'Send'}</button></form>`;
  return `<section class="stage card ask" aria-labelledby="q-${q.id}" data-run="${c.id}"><div class="in">${amb(s)}${band(s)}<div class="copy">
    <div class="who">${glyph('warn', 'ask')}Needs Your Answer</div>${srcLine(c, q.service)}
    <h2 class="q ${[...q.text].length > 90 ? 'long' : ''}" id="q-${q.id}">${esc(q.text)}</h2>${form}</div></div></section>`;
}
// A run's approval goes on once approved elsewhere; Stop is POST /api/runs/{run}/stop (web.py stop_run)
function approvalCard(a) {
  const c = DATA.live.find(x => x.id === a.run), m = activation(a.message), s = byTvdb(c.tvdbId);
  return `<section class="stage card ask" aria-labelledby="ap-${c.id}"><div class="in">${amb(s)}${band(s)}<div class="copy"><div class="who">${glyph('warn', 'shield')}Needs Your Approval</div>
    ${srcLine(c, a.service)}<h2 class="q" id="ap-${c.id}">${esc(m.text)}</h2>${m.url ? activationBits(m) : ''}
    <div class="wait"><span class="spin" aria-hidden="true"></span>Waiting for approval</div>
    <div class="acts"><button class="btn" data-stoprun="${c.id}" aria-label="Stop ${esc(c.series)} ${c.sxxeyy}">${ic('stop', 'fill')}Stop</button></div></div></div></section>`;
}
const activationBits = m => `<div class="act-code"><a class="link" href="${esc(m.url)}" target="_blank" rel="noreferrer">${esc(m.url.replace(/^https?:\/\//, ''))}</a>
  ${m.code ? `<div class="code">${esc(m.code)}</div><div><button class="btn sm" data-copy="${esc(m.code)}">${ic('copy')}Copy Code</button></div>` : ''}</div>`;
function jobStat(c) {  // [left, right]: percent and tracks; speed. Nothing sends a time left, so none is shown.
  if (c.step === 'joining') return [`Joining ${c.parts} parts`, ''];
  if (c.step === 'renaming') return ['Renaming', ''];
  if (c.step === 'importing') return ['Importing', ''];
  if (isMux(c)) return [c.mux ? `Muxing · ${gb2(c.mux.done)} of ${gb2(c.mux.total)} GB` : 'Muxing', ''];
  const L = c.live;
  return [[pct(L.progress), L.total_tracks ? `${L.completed_tracks} of ${L.total_tracks} tracks` : ''].filter(Boolean).join(' · '), L.speed || ''];
}
// Muxing with no byte count (sync.py work_root unknown, so no c.mux) is busy, not 100%
const jobBusy = c => ['joining', 'renaming', 'importing'].includes(c.step) || (isMux(c) && !c.mux);
const jobPct = c => isMux(c) && c.mux ? 100 * c.mux.done / c.mux.total : c.live.progress;
const thumb = s => { const t = thumbOf(s); return t ? `<div class="thumb">${img(t)}</div>` : `<div class="thumb none">${ic('series')}</div>`; };
function jobRow(c) {
  const busy = jobBusy(c), s = byTvdb(c.tvdbId), p = jobPct(c);
  return `<div class="job" data-run="${c.id}">${thumb(s)}<div><div class="t">${esc(c.series)}</div><div class="s">${epLine(c.sxxeyy, c.title)}</div>
    <div class="bar ${busy ? 'busy' : ''}" role="progressbar" aria-label="${esc(c.series)} ${c.sxxeyy}"
    ${busy ? '' : `aria-valuenow="${Math.floor(p)}" aria-valuemin="0" aria-valuemax="100"`} style="--p:${p}%"><i></i></div>
    <div class="stat">${jobStat(c).map(x => `<span>${x}</span>`).join('')}</div></div>
    ${['joining', 'renaming', 'importing'].includes(c.step) ? '<span></span>'
    : `<button class="icon-btn" data-stoprun="${c.id}" aria-label="Stop ${esc(c.series)} ${c.sxxeyy}">${ic('stop', 'fill')}</button>`}</div>`;
}
const PAUSED_BY = { proxy: () => 'The proxy failed', provider_access: c => `${svcName(c.service)} refused access`, cdm_route: () => 'The CDM failed',
  storage: () => 'The downloads folder can’t be written', output_path: () => 'The episode file can’t be written' };
function queuedRows() {
  const plain = queued().filter(c => !c.paused), paused = queued().filter(c => c.paused), batches = [...new Set(paused.map(c => c.batch))];
  const q = plain.map(c => `<div class="job small">${thumb(byTvdb(c.tvdbId))}<div><div class="t">${esc(c.series)}</div><div class="s">${epLine(c.sxxeyy, c.title)}</div></div>
    <button class="icon-btn" data-stoprun="${c.id}" aria-label="Remove ${esc(c.series)} ${c.sxxeyy} from the queue">${ic('x', 'b')}</button></div>`).join('');
  const p = batches.map(b => { const cs = paused.filter(c => c.batch === b), ran = DATA.history.filter(h => h.batch === b);
    const done = ran.filter(h => h.outcome === 'downloaded').length, why = cs[0].pause ? PAUSED_BY[cs[0].pause.code](cs[0]) : '';
    return `<div class="job small">${thumb(byTvdb(cs[0].tvdbId))}<div><div class="t">${esc(cs[0].series)}</div>
      <div class="s">${cs.map(c => c.sxxeyy).join(', ')} · ${done} of ${ran.length + cs.length} done</div>
      ${why ? `<div class="status warn" style="margin-top:4px">${glyph('warn', 'pause')}${why}</div>` : ''}</div>
      <button class="btn sm" data-resume="${b}" aria-label="Resume ${esc(cs[0].series)}">${ic('play', 'fill')}Resume</button></div>`; }).join('');
  return `${q ? `<div class="sec"><h2>Queued</h2></div><div class="jobs">${q}</div>` : ''}${p ? `<div class="sec"><h2>Paused</h2></div><div class="jobs">${p}</div>` : ''}`;
}
const OUT = {
  downloaded: { icon: 'check', cls: 'ok', text: () => 'Imported' },
  failed: { icon: 'x', cls: 'bad', text: h => h.cause, retry: true },
  import: { icon: 'bang', cls: 'warn', text: () => 'Not imported' },
  kept: { icon: 'bang', cls: 'warn', text: h => h.cause },
  unavailable: { icon: 'clock', cls: '', text: h => h.cause },
  stopped: { icon: 'stop', cls: '', text: () => 'Stopped', retry: true },
  cancelled: { icon: 'x', cls: '', text: () => 'Cancelled' },
  interrupted: { icon: 'bang', cls: '', text: () => 'Interrupted', retry: true },
};
const retryBtn = h => `<button class="btn sm" data-hretry="${h.id}" aria-label="Retry ${esc(h.series)} ${h.sxxeyy}">${ic('retry')}Retry</button>`;
// A run's own log; without a saved one, the lines its history card accounts for (the start time is in its id)
const logStamp = iso => { const d = new Date(iso), o = { timeZone: ZONE };
  return `${d.toLocaleDateString('en-AU', { ...o, weekday: 'short' })} ${d.toLocaleDateString('en-AU', { ...o, day: '2-digit', month: 'short' })} ${d.toLocaleTimeString('en-AU', { ...o, hour12: false })}`; };
const ENDS = { downloaded: () => ['imported', '✓ Imported by Sonarr'], failed: h => ['failed', `✗ Download failed: ${h.cause}`], import: h => [`! Not imported: ${h.cause}`],
  kept: h => [`! ${h.cause}`], unavailable: h => [`! ${h.cause}`], stopped: () => ['stopped'], cancelled: () => ['cancelled'], interrupted: () => ['interrupted'] };
function logLines(h) {
  if (DATA.runLogs[h.id]) return DATA.runLogs[h.id];
  const t = h.id.match(/^(\d{4})(\d\d)(\d\d)-(\d\d)(\d\d)(\d\d)/), start = t ? `${t[1]}-${t[2]}-${t[3]}T${t[4]}:${t[5]}:${t[6]}Z` : h.ended;
  return [`── ${logStamp(start)} · auto ──`, `▸ ${h.series} ${h.sxxeyy} on ${h.service}`,
    ...(h.outcome === 'unavailable' ? [] : [`queued ${h.series}`, `downloading ${h.series} ${h.sxxeyy}`]), ...ENDS[h.outcome](h)];
}
const logText = h => logLines(h).map(l => /ERROR|✗|^failed/.test(l) ? `<span class="e">${esc(l)}</span>`
  : l.startsWith('──') ? `<span class="h">${esc(l)}</span>` : esc(l)).join('\n');
const logOf = h => `<pre class="log" role="log" aria-label="${esc(h.series)} ${h.sxxeyy} log">${logText(h)}</pre>`;
// Each row is a link to its run's log: pushed as a screen when narrow, opened under the row when wide
function historyRows(selected = '') {
  return DATA.history.map(h => { const o = OUT[h.outcome], sel = h.id === selected;
    const trail = `${o.retry && !sel ? retryBtn(h) : `<span class="num">${when(h.ended)}</span>`}${ic('chev', 'chev')}`;
    return `<div class="cell hrow ${sel ? 'sel' : ''}">${glyph(o.cls, o.icon, true)}<a class="t" href="#/log/${h.id}" ${sel ? 'aria-current="true"' : ''}>${esc(h.series)}
      <span class="s ${o.cls === 'bad' ? 'bad' : ''} clamp2">${h.sxxeyy} · ${esc(o.text(h))}</span></a><div class="trail">${trail}</div></div>
      ${sel ? `<div class="logp">${o.retry ? `<div class="acts">${retryBtn(h)}</div>` : ''}${logOf(h)}</div>` : ''}`; }).join('');
}
const leftoverRows = (items = DATA.leftovers.items, busy = '') => items.map(i => { const n = `${esc(i.series)} ${i.sxxeyy}`;
  return `<div class="leftrow"><div class="t">${esc(i.series)} <span class="code" style="font-weight:400;color:var(--label-2)">${i.sxxeyy}</span></div>
  <div class="s">${esc(i.cause)}</div><div class="s">${gb(i.size)} · ${fmtDate(epochIso(i.since))}</div>
  ${busy === i.sxxeyy ? `<p class="fnote bad" style="margin-top:10px">${ic('alert')}This episode is downloading now: try again once it is done</p>` : ''}
  <div class="btnrow"><button class="btn sm" data-import="${i.folder}" aria-label="Import ${n}">Import</button>
  <button class="btn sm danger" aria-label="Delete ${n}" data-del="${i.folder}" data-confirm="Delete ${n}?">${ic('trash')}Delete</button></div></div>`; }).join('');
const waitingRegion = (body, h = 'h2') => `<section aria-labelledby="wti"><${h === 'h1' ? 'div class="titlebar" style="padding-top:var(--s2)"'
  : 'div class="sec"'}><${h} id="wti" class="${h === 'h1' ? 'large' : ''}">Ready to Import</${h}></div>${body}</section>`;
const syncBtn = (sync = false) => `<button class="btn sync" data-state="${sync ? 'busy' : 'idle'}" ${sync ? 'aria-disabled="true"' : ''}>
  <span class="swap" aria-hidden="true">${ic('sync', 's-idle')}<span class="s-busy"><span class="spin"></span></span>${ic('check', 's-done')}</span>
  <span class="swap lbl"><span class="s-idle">Sync Now</span><span class="s-busy">Syncing</span><span class="s-done">Synced</span></span></button>`;
const dlHead = (sync = false) => `<div class="titlebar"><h1 class="large" id="view-h">Downloads</h1><div class="tb-acts">${dlJump()}${syncBtn(sync)}</div></div>`;
function downloads({ asks = prompts(), approval = null, sel = '', extra = '' } = {}) {
  const now = active().filter(c => !c.prompt && !(approval && c.id === approval.run));
  return shell('downloads', `${dlHead()}<div class="dl"><div>
      ${approval ? approvalCard(approval) : ''}${asks.map(c => askCard(c)).join('')}${extra}
      <div class="sec"><h2>Now</h2></div><div class="jobs">${now.map(jobRow).join('')}</div>${queuedRows()}
      ${dlMore()}
    </div><div>
      <div class="wide-only">${waitingRegion(`<div class="group">${leftoverRows()}</div>`)}</div>
      <section aria-labelledby="hist"><div class="sec"><h2 id="hist">History</h2></div><div class="group">${historyRows(sel)}</div></section>
    </div></div>`);
}
const subNav = `<div class="navrow"><a class="back" href="#/downloads">${ic('back')}Downloads</a></div>`;
const waiting = () => shell('downloads', `${subNav}${waitingRegion(`<div class="group">${leftoverRows()}</div>`, 'h1')}`);
const waitingEmpty = () => shell('downloads', `${subNav}${waitingRegion(empty('tray', 'Nothing Waiting',
  'Episodes that finish downloading but don’t import show up here.'), 'h1')}`);
function runLog(h = DATA.history[1]) {
  const o = OUT[h.outcome], what = h.outcome === 'failed' ? 'Failed' : o.text(h);
  return shell('downloads', `${subNav}<div class="titlebar" style="padding-top:var(--s2)"><div><h1 class="large" id="view-h">${esc(h.series)}</h1>
    <div class="status ${o.cls}" style="margin-top:6px">${glyph(o.cls, o.icon)}${h.sxxeyy} · ${esc(what)} · ${when(h.ended)}</div></div>${o.retry ? retryBtn(h) : ''}</div>
    <div class="group">${logOf(h)}</div>`);
}
const dlEmpty = () => shell('downloads', `${dlHead()}${empty('down', 'No Downloads', 'New episodes download here after they air.')}`);
const dlSyncing = () => shell('downloads', `${dlHead(true)}<div class="dl"><div><div class="sec"><h2>Now</h2></div>${skEps(2)}</div>
  <div><div class="sec"><h2>History</h2></div>${skRows(4)}</div></div><span class="sr" role="status">Syncing</span>`);
const dlError = () => shell('downloads', `${dlHead()}${empty('alert', 'Can’t Load Downloads', 'DownStream stopped answering. Check that it is running, then try again.',
  '<button class="btn primary">Try Again</button>', true)}`);

/* ---------- Services ---------- */
const USED = () => DATA.cookies.used.slice().sort((a, b) => svcName(a).localeCompare(svcName(b)));
const STAGE = { search: 'Search', list: 'Listing', tracks: 'Tracks' };
const initials = t => svcName(t).split(/\s+/).map(w => w[0]).join('').slice(0, 2).toUpperCase();
function svcStatus(t) {
  const a = S.authentication[t] || {}, chk = DATA.checks.services[t];
  const signed = a.state === 'validated' ? `Signed in ${fmtDate(a.validated_at)}` : a.state === 'anonymous' ? 'No sign-in needed' : '';
  if (chk && !chk.ok) { const st = chk.failed[0], m = (chk.stages[st] || Object.values(chk.stages)[0] || {}).message;
    return `<div class="status bad">${glyph('bad', 'x')}${STAGE[st]} Failed · ${when(chk.checked)}</div>${m ? `<div class="s">${esc(m)}</div>` : ''}`; }
  if (a.needs_user_action) return `<div class="status warn">${glyph('warn', 'bang')}Needs Sign-In</div>`;
  if (chk) return `<div class="status ok">${glyph('ok', 'check')}Passed · ${when(chk.checked)}</div>${signed ? `<div class="s">${signed}</div>` : ''}`;
  return '<div class="status">Not Checked</div>';
}
function serviceCard(t) {
  const files = DATA.cookies.files[t] || [], methods = S.authentication_methods[t] || [], n = svcName(t), a = S.authentication[t] || {};
  const waits = S.authentication_setups.some(x => x.service === t);
  const ck = files.map(f => `<div class="ck"><div><div>Cookies${f.profile ? ` · ${f.profile}` : ''}</div><div class="s ${f.expired ? 'bad' : ''}">${f.expired ? 'Expired'
    : f.expires ? `Expires ${fmtDate(epochIso(f.expires))}` : 'Session'}</div></div><button class="icon-btn" data-confirm="Delete ${esc(n)} cookies?"
    aria-label="Delete ${esc(n)} Cookies${f.profile ? ` (${esc(f.profile)})` : ''}">${ic('trash')}</button></div>`).join('');
  const wait = waits ? `<div class="ck"><div class="status warn">${glyph('warn', 'clock')}Sign-in waiting for you</div></div>` : '';
  const hot = a.needs_user_action || waits ? 'primary' : '';
  const acts = [methods.includes('cookies') ? `<button class="btn sm ${hot}" data-sheet="cookies:${t}" aria-label="Add Cookies for ${esc(n)}">Add Cookies</button>` : '',
    methods.some(m => /pairing|credentials/.test(m)) ? `<button class="btn sm ${hot}" data-sheet="signin:${t}" aria-label="Sign In to ${esc(n)}">Sign In</button>` : ''].join('');
  return `<section class="svc" aria-labelledby="svc-${t}"><div class="svc-h"><span class="mono" aria-hidden="true">${initials(t)}</span>
    <div><h2 id="svc-${t}">${n}</h2>${svcStatus(t)}</div></div>${ck}${wait}${acts ? `<div class="acts">${acts}</div>` : ''}</section>`;
}
const svcHead = (running = false) => `<div class="titlebar"><h1 class="large" id="view-h">Services</h1><button class="btn" data-checkall ${running ? 'disabled' : ''}>
  ${running ? '<span class="spin"></span>Checking' : 'Check All'}</button></div>`;
const proxyBanner = () => DATA.status.downloader.proxy_refused ? `<div class="group" style="margin-bottom:var(--s4)"><div class="banner">${glyph('warn', 'shield', true)}
  <div><div class="t">Downloader Refused Its Proxies</div><div class="s">${fmtTime(DATA.status.downloader.proxy_refused)}</div></div>
  <button class="btn sm" data-allow>Allow</button></div></div>` : '';
const services = (overlay = '') => shell('services', `${svcHead()}${proxyBanner()}<div class="svc-grid">${USED().map(serviceCard).join('')}</div>${svcMore()}`, { overlay });
function signInSheet(t = 'DSNP') {
  const st = S.authentication_setups.find(x => x.service === t);
  if (!st) return pairingSheet();
  return sheet(svcName(t), `<div class="group"><p class="msg" id="sp-${t}">${esc(st.prompt)}</p><div class="fcell" style="padding-top:0">
    <input class="field" id="si-${t}" aria-labelledby="sp-${t}" autocomplete="one-time-code"></div></div>
    <div class="stack"><button class="btn primary block lg" data-signin="${t}">Send</button></div>`);
}
function pairingSheet() {
  const p = S.pairing, m = activation(p.approval.message);
  return sheet(svcName(p.service), `<div class="group"><div class="msg">${esc(m.text)}</div><div class="cell" style="grid-template-columns:1fr">${activationBits(m)}</div>
    <div class="cell"><span class="status"><span class="spin" aria-hidden="true"></span>Waiting for approval</span></div></div>`);
}
const cookieSheet = (t = 'NF', err = false) => sheet(`${svcName(t)} Cookies`, `<div class="group">${field('Profile', '', { attrs: 'placeholder="Default"' })}
  ${field('Cookies', err ? 'NetflixId=v%3D3%26ct%3DBgjHlOvc' : DATA.cookieText, { area: true, err: err ? 'Neither a Netscape cookie file nor a JSON export' : '' })}</div>`,
  { right: 'Save' });
const svcEmpty = () => shell('services', `<div class="titlebar"><h1 class="large">Services</h1></div>${empty('key', 'No Services in Use',
  'Services appear here once a series is managed.', '<a class="btn primary" href="#/series">Go to Series</a>')}${svcMore()}`);
const svcLoading = () => shell('services', `${svcHead(true)}<div class="svc-grid">${skRows(3)}${skRows(3)}${skRows(2)}</div>${svcMore()}
  <span class="sr" role="status">Loading services</span>`);
const svcError = () => shell('services', `<div class="titlebar"><h1 class="large">Services</h1></div>${empty('alert', 'Can’t Reach Downloader',
  'Check that downstream-dl serve is running at http://downloader:8786, then try again. (Connection refused)', '<button class="btn primary">Try Again</button>', true)}${svcMore()}`);

/* ---------- Settings ---------- */
const testRow = (state, err, name) => `<div class="cell"><div>${state === 'testing' ? '<span class="status"><span class="spin" aria-hidden="true"></span>Testing</span>'
  : err ? `<div class="s bad" style="margin:0">${err}</div>` : state === 'ok' ? `<span class="status ok">${glyph('ok', 'check')}Connected</span>` : '<span class="quiet">Connection</span>'}</div>
  <div class="trail"><button class="btn sm" type="button" data-test="${name}" aria-label="Test ${name}" ${state === 'testing' ? 'disabled' : ''}>Test</button></div></div>`;
function settingsBody({ testing = false, dirty = false } = {}) {
  const C = DATA.settings, st = DATA.status, k = DATA.session.api_key;
  const head = (id, h, ok) => `<div class="sec"><h2 id="${id}">${h}</h2>${ok ? `<span class="status ok">${glyph('ok', 'check')}Connected · ${ok}</span>` : ''}</div>`;
  return `<form data-settings><div class="two"><div>
      <section aria-labelledby="set-sonarr">${head('set-sonarr', 'Sonarr', testing ? '' : st.sonarr.version.split('.').slice(0, 3).join('.'))}
      <div class="group">${field('URL', C.sonarr_url, { by: 'set-sonarr' })}${secret('API Key', { by: 'set-sonarr' })}${field('Downloads Folder', C.sonarr_downloads)}
      ${testRow(testing ? 'err' : '', testing ? 'Sonarr refused the API key. Copy it again from Sonarr’s Settings › General, then try again.' : '', 'Sonarr')}</div></section>
      <section aria-labelledby="set-un">${head('set-un', 'Downloader', testing ? '' : st.downloader.version)}
      <div class="group">${runsField()}${field('URL', C.downloader_url, { by: 'set-un' })}${secret('API Key', { by: 'set-un' })}${testRow(testing ? 'testing' : '', '', 'Downloader')}${downloaderRow()}</div></section>
      ${settingsMore()}
    </div><div>
      <section aria-labelledby="set-acct"><div class="sec"><h2 id="set-acct">Account</h2></div>
      <div class="group">${rowBtn('Password', 'type="button" data-sheet="password"', `Changed ${fmtDate(DATA.session.password_changed)}`)}
        <div class="cell"><span>API Key</span><span class="trail">${k.set ? `Created ${fmtDate(k.created)}` : 'None'}</span></div>
        ${rowBtn('New API Key', 'type="button" data-sheet="key"')}
        ${k.set ? '<button type="button" class="cell destructive" data-confirm="Delete the API key?">Delete API Key</button>' : ''}${signOutOthersRow()}</div></section>
      <section aria-labelledby="set-bk"><div class="sec"><h2 id="set-bk">Backup</h2></div>
      <div class="group">${rowBtn('Download Backup', 'type="button" data-sheet="backup"')}${rowBtn('Restore From Backup', 'type="button" data-sheet="restore"')}${backupsRow()}</div></section>
      <div class="group" style="margin-top:var(--s7)"><button type="button" class="cell destructive" data-signout>Sign Out</button></div>
    </div></div><div class="savebar"><button class="btn primary lg" ${dirty ? '' : 'disabled'}>Save</button></div></form>`;
}
const settings = (overlay = '', o = {}) => shell('settings', `<div class="titlebar"><h1 class="large" id="view-h">Settings</h1></div>${settingsBody(o)}`, { overlay });
const pwSheet = () => sheet('Change Password', `<div class="group">${pwField('Current Password')}
  ${field('New Password', 'abcd', { type: 'password', err: 'Use at least 8 characters', attrs: 'autocomplete="new-password"' })}</div>`, { right: 'Save', rightOff: true });
const keySheet = (shown = false) => sheet('New API Key', shown ? `<div class="group">${field('API Key', 'q7Xr2_9LmVb0tK3eYwHc8NfA4uJpZsD1oGi6RhEl5Wk',
  { attrs: 'readonly', trail: `<button class="btn sm" type="button" aria-label="Copy API Key">${ic('copy')}Copy</button>` })}</div>`
  : `<div class="group">${pwField('Password')}</div>`,
  shown ? { left: '', right: 'Done' } : { right: 'Create', rightOff: true });
const backupSheet = () => sheet('Download Backup', `<div class="group">${pwField('Password')}</div>
  <div class="stack"><button class="btn primary block lg">Download</button></div>`);
// The passphrase field appears only when the chosen backup is encrypted and none is saved (web.py backup_data)
const restoreSheet = (enc = true) => sheet('Restore From Backup', `<div class="group"><div class="cell"><div><div>downstream-2026-12-01.yaml</div><div class="s">18 KB</div>
  </div><div class="trail"><button class="btn sm" type="button">Choose File</button></div></div></div><div class="group" style="margin-top:var(--s4)">${pwField('Password')}
  ${enc ? field('Passphrase', '', { type: 'password', err: 'This backup is encrypted: type its passphrase' }) : ''}</div>`, { right: 'Restore', rightOff: enc });
const settingsLoading = () => shell('settings', `<div class="titlebar"><h1 class="large">Settings</h1></div><div class="two"><div><div class="sec"><h2>Sonarr</h2></div>
  ${skRows(3)}<div class="sec"><h2>Downloader</h2></div>${skRows(3)}</div><div><div class="sec"><h2>Account</h2></div>${skRows(2)}</div></div>
  <span class="sr" role="status">Loading settings</span>`);
const SHEETS = { password: pwSheet, key: () => keySheet(), backup: backupSheet, restore: () => restoreSheet(false), cookies: t => cookieSheet(t), signin: signInSheet };

/* ---------- Login and setup ---------- */
const authShell = (body, back = '') => `<div class="scroll"><main class="auth" id="main"><form class="col">
  ${back ? `<a class="back" href="${back}">${ic('back')}Back</a>` : ''}${body}</form></main></div>`;
const mark = `<div class="mark" aria-hidden="true">${ic('mark')}</div>`;
const steps = n => `<div class="steps" role="img" aria-label="Step ${n + 1} of 4">${[0, 1, 2, 3].map(i => `<i class="${i === n ? 'on' : ''}"></i>`).join('')}</div>`;
const primary = (l, off = false, busy = '') => `<button class="btn primary block lg" ${off ? 'disabled' : ''} ${busy ? `aria-label="${busy}"` : ''}>
  ${busy ? '<span class="spin"></span>' : l}</button>`;
const login = (err = false, busy = false) => authShell(`${mark}<h1 id="view-h">DownStream</h1>
  ${field('Password', err || busy ? 'abcdefghij' : '', { type: 'password', err: err ? 'Wrong password' : '', attrs: 'autocomplete="current-password"' })}
  ${primary('Sign In', false, busy ? 'Signing in' : '')}`);
const setupCode = (err = false) => authShell(`${steps(0)}<h1 id="view-h">Set Up DownStream</h1>
  ${field('Setup Code', err ? 'k3J9-xq2L' : '', { err: err ? 'Wrong setup code. Find it in DownStream’s startup log (docker logs downstream).' : '',
  attrs: 'autocomplete="off" spellcheck="false"' })}<div class="stack" style="margin:0">${primary('Continue')}
  <button class="btn block lg" type="button">Restore From Backup</button></div>`);
const setupPassword = () => authShell(`${steps(1)}<h1 id="view-h">Password</h1>${field('Password', 'abcdefghij', { type: 'password', attrs: 'autocomplete="new-password"' })}
  ${field('Confirm', 'abcdef', { type: 'password', attrs: 'autocomplete="new-password"' })}${primary('Continue')}`, '#');
const setupSonarr = (tested = true) => { const F = DATA.found; return authShell(`${steps(2)}<h1 id="view-h">Sonarr</h1>${field('URL', F.sonarr_url)}
  ${field('API Key', '', { type: 'password', note: 'Found in the environment' })}${field('Downloads Folder', F.sonarr_downloads)}
  <div class="frow" style="justify-content:space-between">${tested ? `<span class="ok-line">${glyph('ok', 'check')}Connected · 5.0.0</span>`
  : '<span class="status"><span class="spin" aria-hidden="true"></span>Testing</span>'}<button class="btn sm" type="button" ${tested ? '' : 'disabled'}>Test</button></div>
  ${primary('Continue', !tested)}`, '#'); };
const setupDownloader = (local = false) => { const F = DATA.found; return authShell(`${steps(3)}<h1 id="view-h">Downloader</h1>${runsField(local)}
  ${local ? field('Command', '', { attrs: 'placeholder="downloader"' }) : `${field('URL', F.downloader_url)}${field('API Key', '', { type: 'password',
  err: 'Downloader refused this API key. Check the key in downstream.yaml, then try again.' })}`}
  <div class="frow" style="justify-content:space-between">${local ? `<span class="ok-line">${glyph('ok', 'check')}Connected · 12 services</span>` : '<span></span>'}
  <button class="btn sm" type="button">Test</button></div>${primary('Finish Setup', !local)}`, '#'); };
const setupRestore = () => authShell(`<h1 id="view-h">Restore</h1><fieldset><legend class="sec"><h2>Saved Backups</h2></legend><div class="group">${DATA.backups.saved.map((b, i) =>
  `<label class="cell lead"><input class="tick" type="radio" name="bk" ${i ? '' : 'checked'}><div><div class="t">${fmtDate(b.at)}</div><div class="s">${b.name}</div>
  </div><span></span></label>`).join('')}${rowBtn('Choose File', 'type="button"')}</div></fieldset>
  ${field('Password', 'abcdefghij', { type: 'password', note: 'The new password for DownStream', attrs: 'autocomplete="new-password"' })}${primary('Restore')}`, '#');
const setupRestored = () => authShell(`${mark}<h1 id="view-h">Restored</h1><div class="group">
  <div class="cell"><span>Series</span><span class="trail num">9</span></div>
  <div class="cell"><span>Sonarr</span><span class="trail"><span class="status ok">${glyph('ok', 'check')}Connected</span></span></div>
  <div class="cell"><div><div>Downloader</div><div class="s bad">downstream-dl serve is unreachable at http://downloader:8786: Connection refused</div></div>
  <div class="trail"><span class="status bad">${glyph('bad', 'x')}Unreachable</span></div></div></div>${primary('Continue')}`);

/* ---------- After render: hide "More" when the overview fits ---------- */
function settle(root) {
  root.querySelectorAll('.hero .over').forEach(p => { if (p.scrollHeight <= p.clientHeight + 1) p.nextElementSibling?.remove(); });
}
