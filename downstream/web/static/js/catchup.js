// Catch-Up (#461): the missing episodes of the series DownStream manages, in the main Sonarr (GET /api/missing), by series,
// aired within some days or ever; the picked ones downloaded together.
import { S, api, busy, day, empty, esc, failed, glyph, ic, img, LATE, paint, say, skeleton, state } from 'app';
import { ask } from './profile-preview.js';
import { amb, fill, liveRuns, plural } from './series.js';
const DAYS = [['', 'All Time'], ['7', 'Last 7 Days'], ['30', 'Last 30 Days'], ['90', 'Last 90 Days']];
const back = `<div class="navrow narrow-only"><a class="back" href="#/downloads">${ic('back')}Downloads</a></div>`;
const bar = `<div class="selbar material" role="toolbar" aria-label="Selection"><span data-count role="status">Select Episodes</span>
  <button class="btn primary" type="button" data-get disabled>${ic('down')}Download</button></div>`;
const loading = `<div class="scards" aria-hidden="true">${[3, 2].map(n => `<div class="scard"><div class="sc-h sk"></div>${skeleton(n)
  .replace('class="group"', 'class="sc-rows"')}</div>`).join('')}</div><span class="sr" role="status">Loading missing episodes</span>`;
// The rows of a series by its art: its logo on a dark stage, or without art its name on the page's own quiet fill
function card(eps, sel, expanded) {
  const { tvdbId, series: title } = eps[0], s = S?.series.find(s => s.tvdbId === tvdbId), art = !!s?.fanart;
  const all = eps.every(e => sel.has(e.episodeId)), open = expanded.has(tvdbId);
  return `<section class="scard" aria-labelledby="sc-${tvdbId}" data-tvdb="${tvdbId}"><div class="${art ? 'stage' : 'noart'} sc-h">${art ? `${amb(s)}<div class="sc-art">${
    img(s.fanart)}</div>` : ''}<div class="sc-in">${art ? '' : `<span class="sc-ph" aria-hidden="true">${ic('series')}</span>`}<div class="sc-name"><h2 class="sc-t" id="sc-${tvdbId}">${
    art && s.clearlogo ? img(s.clearlogo, title) : `<span class="tt">${esc(title)}</span>`}</h2><div class="sc-n">${plural(eps.length, 'Episode', 'Episodes')}</div></div>
    <div class="sc-acts"><button class="btn sm" type="button" data-expand="${tvdbId}" aria-expanded="${open}" aria-controls="cu-${tvdbId}">
      <span class="swap lbl"><span class="${open ? '' : 'on'}">Episodes</span><span class="${open ? 'on' : ''}">Hide</span></span>${
    ic('chev', 'chev')}</button>${eps.length > 1 ? `<button class="btn sm" type="button" data-all="${esc(title)}" aria-label="${all ? 'Deselect' : 'Select'} All of ${
    esc(title)}">${all ? 'Deselect' : 'Select'} All</button>` : ''}</div></div></div><div class="sc-rows" id="cu-${tvdbId}" ${open ? '' : 'hidden'}>${eps.map(e =>
    `<label class="cell lead pickrow"><input class="tick" type="checkbox" value="${e.episodeId}" ${sel.has(e.episodeId) ? 'checked' : ''}><div><div class="t"><span class="sr">${
      esc(title)} </span>${esc(e.title || 'TBA')}</div><div class="s">${esc(e.sxxeyy)} · Aired ${day(e.aired)}</div></div><span></span></label>`).join('')}</div></section>`;
}

export function render(root) {
  const sel = new Set(), sent = new Map(), expanded = new Set();
  let items = null, days = '', refusal = '', going = new Set(), asked = 0, stale = false, seen = null;
  root.innerHTML = `${back}<div class="titlebar"><h1 class="large" id="view-h" tabindex="-1">Catch-Up</h1><div data-k="bar">${bar}</div></div>
    <div class="filter fcell"><label for="cu-days">Aired</label><select class="field" id="cu-days" disabled>${DAYS.map(([v, l]) =>
      `<option value="${v}">${l}</option>`).join('')}</select></div><div data-k="note"></div><div data-k="list">${loading}</div>`;
  const at = k => root.querySelector(`[data-k="${k}"]`), filter = root.querySelector('select');
  // The count, Download and each series' Select All follow the ticks
  const count = () => {
    const n = sel.size, get = root.querySelector('[data-get]');
    if (!get) return;
    root.querySelector('[data-count]').textContent = n ? `${n} Selected` : 'Select Episodes';
    get.disabled = !n && !seen;  // while a download is asked, the busy button stays: a second press is ignored
    for (const b of root.querySelectorAll('[data-all]')) {
      const label = [...b.closest('section').querySelectorAll('.tick')].every(x => x.checked) ? 'Deselect All' : 'Select All';
      b.textContent = label, b.setAttribute('aria-label', `${label} of ${b.dataset.all}`);
    }
  };
  // What is downloading or queued already is not offered again; nothing to pick, and the selection goes with the rows
  const offered = () => items?.filter(e => !sent.has(e.episodeId) && !going.has(e.episodeId));
  const draw = () => {
    const shown = offered(), cards = Map.groupBy(shown || [], e => e.tvdbId), ids = new Set(shown?.map(e => e.episodeId));
    for (const id of sel) if (shown && !ids.has(id)) sel.delete(id);
    fill(at('bar'), !shown || shown.length || seen ? bar : '');
    fill(at('note'), refusal ? `<div class="group callout"><div class="banner">${glyph('bad lg', 'x')}<div><div class="t">Not Queued</div>
      <div class="s">${esc(refusal)}</div></div><span></span></div></div>` : '');
    fill(at('list'), !shown ? loading : shown.length ? `<div class="scards">${[...cards.values()].map(eps => card(eps, sel, expanded)).join('')}</div>`
      : days ? empty('check', 'Nothing Missing', `Nothing aired in the ${DAYS.find(d => d[0] === days)[1].toLowerCase()} is missing.`,
        '<button class="btn" type="button" data-alltime>Show All Time</button>')
      : empty('check', 'Caught Up', 'Every aired episode of the series DownStream manages is in Sonarr.'));
    count();
  };
  // The latest read wins; the filter waits for it, and has focus back if it had it. quiet: the list stays until the answer
  const load = (told = false, quiet = false, focused = !quiet && document.activeElement === filter) => {
    const mine = ++asked;
    stale = false;
    if (!quiet) items = null, refusal = '', filter.disabled = true, draw();
    Promise.all([api(`/api/missing${days ? `?days=${days}` : ''}`), S || state().catch(() => {})]).then(([answer]) => {
      if (mine !== asked || !root.isConnected) return;
      if (stale) return load(told, true, focused);  // a run ended while it was read: what Sonarr said may be older than it
      items = answer.items, filter.disabled = false;
      draw();
      if (focused) filter.focus();
      if (told) say(plural(offered().length, 'missing episode', 'missing episodes'));
    }, e => mine === asked && root.isConnected && paint(root, `${back}${failed('Catch-Up', 'Can’t Load Missing Episodes', e.message)}`));
  };
  // The main Sonarr's runs (an episode id is each Sonarr's own). One that ends may have filed its episode, or failed: the list
  // is read again, or once the list being read has come
  const stop = liveRuns(cards => {
    const now = new Set(cards.filter(c => !c.instance).map(c => c.episodeId)), ended = [...going].some(id => !now.has(id));
    now.forEach(id => { sent.delete(id); seen?.add(id); });  // listed by the live downloads from now on
    if ([...now].join() === [...going].join()) return;
    going = now;
    if (ended && !items) stale = true;
    else if (items) ended ? load(false, true) : draw();
  });
  // One the live downloads never listed (failed between two of their looks, never started, taken out of the queue
  // elsewhere) is over once its job's card in the history no longer runs: ended or cut off (#509)
  let checking = 0;
  const check = () => {
    if (checking || !sent.size || !root.isConnected) return;
    checking = setTimeout(() => {
      if (!root.isConnected) { checking = 0; return; }
      const batches = [...new Set(sent.values())].filter(Boolean);
      api(batches.length ? `/api/runs?batch=${batches.map(encodeURIComponent).join(',')}` : '/api/runs').then(cards => {
        if (!root.isConnected) return;
        const of = ([id, job]) => cards.filter(c => c.batch === job && c.episodeId === id && !c.instance);  // a try before may have left its card
        const over = [...sent].filter(s => of(s).length && !of(s).some(c => c.outcome === 'running'));
        over.forEach(([id]) => sent.delete(id));
        if (over.length) items ? load(false, true) : stale = true;
      }, () => {}).finally(() => { checking = 0; check(); });
    }, 2000);
  };
  filter.addEventListener('change', () => { days = filter.value; sel.clear(); load(true); });
  root.addEventListener('change', e => {
    if (!e.target.matches('.tick')) return;
    e.target.checked ? sel.add(+e.target.value) : sel.delete(+e.target.value);
    count();
  });
  root.addEventListener('click', e => {
    const t = e.target.closest('button');
    if (t?.matches('[data-alltime]')) filter.value = days = '', filter.focus(), load(true);
    if (t?.dataset.expand) {
      const id = +t.dataset.expand;
      expanded.has(id) ? expanded.delete(id) : expanded.add(id);
      draw();
      root.querySelector(`[data-expand="${id}"]`)?.focus();
    }
    if (t?.dataset.all) {
      const ticks = [...t.closest('section').querySelectorAll('.tick')], on = !ticks.every(x => x.checked);
      ticks.forEach(x => { x.checked = on; on ? sel.add(+x.value) : sel.delete(+x.value); });
      count();
      say(`${sel.size} selected`);
    }
    if (t?.matches('[data-get]')) busy(t, 'Downloading', async () => {
      const ran = seen = new Set(going), { queued, job, refusal: no, words } = await ask([...sel]);
      seen = null;
      if (!root.isConnected) return LATE;  // left since: nothing to draw or say
      queued.forEach(id => ran.has(id) || sent.set(id, job));  // listed already, maybe ended: the live downloads say when
      check();
      refusal = no;
      draw();
      if (!sel.size) root.querySelector('h1').focus();  // Download is off now, or gone with the rows
      say(words);
      return LATE;
    });
  });
  load();
  return () => { stop(); clearTimeout(checking); checking = 0; };
}
