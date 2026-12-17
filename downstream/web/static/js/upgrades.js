// Upgrades (#458): every episode whose file is below its ladder where the service now has better, across the series of the
// main Sonarr, and the check that finds them. The ticked ones download again, replacing their file.
import { S, LATE, api, busy, confirmed, empty, esc, failed, glyph, ic, img, live, say, skeleton, state, when } from 'app';
import { ask, decisionView } from './profile-preview.js';
import { resolutionOf, upgradeDescription } from './availability.js';
import { amb, fill, ladderOf, mini, pages, plural } from './series.js';

const BACK = `<div class="navrow narrow-only"><a class="back" href="#/downloads">${ic('back')}Downloads</a></div>`;
const head = (acts = '') => `<div class="titlebar pg sub"><h1 class="large" id="view-h" tabindex="-1">Upgrades</h1><div class="tb-acts" data-k="acts">${acts}</div></div>`;
const spin = text => `<span class="status"><span class="spin" aria-hidden="true"></span>${text}</span>`;

export function render(root) {
  let U = null, err = '', refused = '', asked = 0, timer = 0, gone = false;
  const picked = new Set(), sent = new Set();  // ticked; queued from here and not yet shown downloading by the server
  root.innerHTML = `${BACK}${head()}${skeleton(4)}<span class="sr" role="status">Loading upgrades</span>`;

  const series = tvdb => S?.series.find(s => s.tvdbId === tvdb);
  const free = i => !i.running && !sent.has(i.episodeId);
  function row(i) {
    const label = upgradeDescription(i);
    const disk = resolutionOf(i.file);
    const body = `<div><div class="t"><span class="sr">${esc(i.series)} </span>${esc(i.title || i.sxxeyy)}</div><div class="s">${esc(i.sxxeyy)}${disk ? ` · ${esc(disk)} on disk` : ''}</div>
      <div class="up"><span>${esc(label)}</span></div>${i.decision ? decisionView(i.decision) : ''}</div>`;
    return free(i) ? `<label class="cell lead pickrow"><input class="tick" type="checkbox" value="${i.episodeId}" ${picked.has(i.episodeId) ? 'checked' : ''}>${body}<span></span></label>`
      : `<div class="cell lead pickrow"><span class="tick-ph"></span>${body}<span class="trail">${i.running ? spin('Downloading') : '<span class="status">Queued</span>'}</span></div>`;
  }
  // A series' finds under its art; Select All once two or more can be ticked
  function card(list) {
    const s = series(list[0].tvdbId), art = !!s?.fanart, id = `up-${list[0].tvdbId}`, can = list.filter(free).length;
    return `<section class="scard" aria-labelledby="${id}"><div class="${art ? 'stage' : 'noart'} sc-h">${art ? `${amb(s)}<div class="sc-art">${img(s.fanart)}</div>` : ''}
      <div class="sc-in">${art ? '' : `<span class="thumb mini none sc-ph" aria-hidden="true">${ic('series')}</span>`}<div class="sc-name"><h2 class="sc-t" id="${id}">${s?.clearlogo
        ? img(s.clearlogo, list[0].series) : `<span class="tt">${esc(list[0].series)}</span>`}</h2>
      <div class="sc-n">${plural(list.length, 'Episode', 'Episodes')} · ${esc([...new Set(list.map(i => i.ladder))].join(', '))}</div></div>
      ${can > 1 ? `<button class="btn sm" type="button" data-all="${list[0].tvdbId}"
        aria-label="Select All of ${esc(list[0].series)}">Select All</button>` : ''}</div></div><div class="sc-rows">${list.map(row).join('')}</div></section>`;
  }
  const bySeries = () => [...Map.groupBy(U.items, i => i.tvdbId).values()];
  // The main Sonarr's series (another's only: no id) a check passes over, worked out from the config as upgrade_candidates does (web.py): upgrades off, or no ladder
  // for it nor for a season on a page of its own (pages)
  const skipped = () => (S?.series || []).filter(s => s.id != null).map(s => [s, S.config.series[s.tvdbId]]).filter(([, u]) => u?.service)
    .map(([s, u]) => [s, u.skip_upgrades ? 'Upgrades Off' : !pages(u).some(p => ladderOf(S.config, p)) && 'No Quality Priority']).filter(([, why]) => why);
  const never = () => !U.items.length && !U.checked && !U.stopped && !U.scan.running && !U.errors;

  function draw() {
    const sc = U.scan, list = skipped(), partial = U.errors;  // this Sonarr's last check, not another's that shares the scan
    if (!root.querySelector('[data-k="list"]')) {
      root.innerHTML = `${BACK}${head()}<div data-k="scan"></div><div data-k="refused"></div><div data-k="list"></div><div data-k="skipped"></div>`;
    }
    keep('acts', `${never() ? '' : sc.running ? `<button class="btn" type="button" data-stop ${sc.stopping ? 'disabled' : ''}>${ic('stop', 'fill')}Stop</button>`
      : `<button class="btn" type="button" data-check>${ic('sync')}Check</button>`}${U.items.length ? `<div class="selbar material" role="toolbar" aria-label="Selection">
      <span data-count role="status"></span><button class="btn primary" type="button" data-get>${ic('down')}Download</button></div>` : ''}`);
    const scTotal = Math.max(0, Number(sc.total) || 0), scDone = Math.max(0, Number(sc.done) || 0);
    const scMax = scTotal || 1, scVal = scTotal ? Math.min(scDone, scTotal) : 0;
    keep('scan', sc.running ? `<div class="scan" role="status"><div class="scan-t">${spin(sc.stopping ? 'Stopping' : `Checking ${esc(sc.series)}`)}
      <span class="num quiet">${scDone} of ${scTotal}</span></div><progress class="bar" value="${scVal}" max="${scMax}" aria-label="Upgrades check" aria-valuenow="${scVal}"
      aria-valuemin="0" aria-valuemax="${scMax}"></progress></div>`
      : `${err ? `<p class="fnote bad stamp">${ic('alert')}${esc(err)}</p>` : ''}${partial
        ? `<p class="fnote bad stamp">${ic('alert')}Some episodes couldn’t be checked.</p>` : ''}
      ${U.checked ? `<p class="quiet stamp">${U.stopped ? 'Stopped' : 'Checked'} ${when(U.checked)}</p>` : ''}`);
    keep('refused', refused ? `<div class="group callout"><div class="banner">${glyph('bad lg', 'x')}<div><div class="t">Not Queued</div>
      <div class="s">${esc(refused)}</div></div><span></span></div></div>` : '');
    keep('list', U.items.length ? `<div class="scards">${bySeries().map(card).join('')}</div>` : sc.running ? ''
      : U.stopped || partial ? empty('up', U.stopped ? 'Check Stopped' : 'Check Incomplete')  // not every file was asked
      : U.checked ? empty('check', 'No Upgrades', 'No confirmed improvements for the files checked.')
      : empty('up', 'Not Checked Yet', '', '<button class="btn primary" type="button" data-check>Check for Upgrades</button>'));
    keep('skipped', list.length ? `<section aria-labelledby="up-sk"><div class="sec"><h2 id="up-sk">Not Checked <span class="n num">${list.length}</span></h2></div>
      <div class="group">${list.map(([s, why]) => `<a class="cell lead go" href="#/settings/quality">${mini(s)}<div><div class="t ell">${esc(s.title)}</div>
      <div class="s">${why}</div></div>${ic('chev', 'chev')}</a>`).join('')}</div></section>` : '');
    count();
  }
  // Drawn again only where it changed; what had focus keeps it, found again by its value
  function keep(k, html) {
    const at = document.activeElement, slot = root.querySelector(`[data-k="${k}"]`), was = slot.contains(at) && (at.value || at.dataset.all);
    fill(slot, html);
    if (was) slot.querySelector(`[value="${was}"], [data-all="${was}"]`)?.focus();
  }
  // The count and Download follow the ticks; a series' Select All turns to Deselect All once all of it is ticked
  function count() {
    const n = picked.size, get = root.querySelector('[data-get]');
    if (!get) return;
    root.querySelector('[data-count]').textContent = n ? `${n} Selected` : 'Select Episodes';
    get.disabled = !n;
    for (const b of root.querySelectorAll('[data-all]')) {
      const ticks = [...b.closest('.scard').querySelectorAll('.tick')], words = `${ticks.every(t => t.checked) ? 'Deselect' : 'Select'} All`;
      b.textContent = words;
      b.setAttribute('aria-label', `${words} of ${b.closest('.scard').querySelector('h2').textContent.trim() || b.closest('.scard').querySelector('h2 img').alt}`);
    }
  }

  // The latest read wins; while a check runs it is read again, and its end is said
  function load() {
    const mine = ++asked, was = U?.scan.running;
    clearTimeout(timer);
    return Promise.all([api('/api/upgrades'), S ? null : state().catch(() => null)]).then(([answer]) => {
      if (gone || mine !== asked) return;
      U = answer, err = '';
      for (const i of U.items) if (!free(i) || i.running) picked.delete(i.episodeId);
      U.items.filter(i => i.running).forEach(i => sent.delete(i.episodeId));
      for (const id of picked) if (!U.items.some(i => i.episodeId === id)) picked.delete(id);
      draw();
      if (U.scan.running) timer = setTimeout(load, 1500);
      else if (was) say(U.stopped ? 'Check stopped' : U.items.length ? `${plural(U.items.length, 'upgrade', 'upgrades')} found`
        : U.errors ? 'Check incomplete' : 'No upgrades found');
    }, e => {
      if (gone || mine !== asked) return;
      if (!U) return root.innerHTML = `${BACK}${failed('Upgrades', 'Can’t Load Upgrades', e.message)}`;
      err = e.message;
      draw();
    });
  }
  // Check or Stop: asked, then read again; a check refused (one is running) says why under the title bar
  const act = (button, what) => busy(button, what === 'check' ? 'Checking' : 'Stopping', async () => {
    const error = await api(`/api/upgrades/${what}`, {}).then(() => null, e => e);
    if (!gone) await load();  // read first: a read clears the line below
    if (gone || !error) return LATE;
    err = error.message;
    say(err);
    draw();
    return LATE;
  });
  // One download per series, each replacing its files once the episodes it replaces are seen and confirmed; Cancel sends nothing (#248).
  // A refusal stops the rest, and what was queued before it stays queued. Each sends the file its finds were checked against, as
  // seen when asked: the server refuses to replace one Sonarr has changed since (#535)
  const download = async button => {
    const items = U.items, chosen = items.filter(i => picked.has(i.episodeId));
    const files = ids => Object.fromEntries(items.filter(i => i.episodeFileId && ids.includes(i.episodeId)).map(i => [i.episodeId, i.episodeFileId]));
    const groups = [...Map.groupBy(chosen, i => `${i.tvdbId}\0${i.decision ? 'profile' : i.service || ''}`).values()];
    const names = chosen.map(i => [i.series, i.sxxeyy, i.title].filter(Boolean).join(' '));
    if (!await confirmed(`Upgrade ${plural(chosen.length, 'Episode', 'Episodes')}?`, 'Upgrade', `Upgrades the file on disk of ${names.join(', ')}.`) || gone) return;
    return busy(button, 'Downloading', async () => {
      const queued = [];
      let refusal = '';
      for (const list of groups) {
        const svcTag = list[0].decision ? '' : list[0].service || '';
        const a = await ask(list.map(i => i.episodeId), { replace: true, files, upgrade: !!list[0].decision, ...(svcTag ? { service: svcTag } : {}) });
        queued.push(...a.queued);
        if ((refusal = a.refusal)) break;
      }
      if (gone) return LATE;
      queued.forEach(id => { sent.add(id); picked.delete(id); });
      refused = refusal;
      say([queued.length && `${plural(queued.length, 'episode', 'episodes')} queued`, refusal].filter(Boolean).join('. '));
      draw();
      const at = document.activeElement;
      if (!root.contains(at) || at.disabled) root.querySelector('h1').focus();  // Download gone or off with the last tick
      load();
      return LATE;
    });
  };

  root.addEventListener('change', e => {
    if (!e.target.matches('.tick')) return;
    e.target.checked ? picked.add(+e.target.value) : picked.delete(+e.target.value);
    count();
  });
  root.addEventListener('click', e => {
    const b = e.target.closest('button');
    if (b?.matches('[data-check]')) act(b, 'check');
    if (b?.matches('[data-stop]')) act(b, 'stop');
    if (b?.matches('[data-get]')) download(b);
    if (b?.dataset.all) {
      const ticks = [...b.closest('.scard').querySelectorAll('.tick')], on = !ticks.every(t => t.checked);
      ticks.forEach(t => { t.checked = on; on ? picked.add(+t.value) : picked.delete(+t.value); });
      count();
      say(`${picked.size} selected`);
    }
  });
  // A download that starts or ends changes what is listed: read again
  let runs = null;
  const stop = live(cards => {
    const now = cards.map(c => c.id).sort().join();
    if (runs !== null && now !== runs) load();
    runs = now;
  });
  load();
  return () => { gone = true; clearTimeout(timer); stop(); };
}
