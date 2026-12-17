// Languages (#459): the files the last check found without an accepted audio language or without the preferred one,
// with Check and Stop; and the audio questions waiting on a file from another source (the inbox's confirm-audio items).
import { LATE, S as library, api, ask, busy, confirmed, empty, esc, failed, glyph, ic, img, language, say, skeleton, state, svc, when } from 'app';

const plural = (n, one, many) => `${n} ${n === 1 ? one : many}`;
const names = codes => codes.map(language).join(', ');
const wants = items => names([...new Set(items.map(i => i.want))]);  // each file's own preferred: a series' rule beats the settings'
const pause = ms => new Promise(resolve => setTimeout(resolve, ms));
const show = test => library?.series.find(test) || {};
const back = `<div class="navrow"><a class="back" href="#/downloads">${ic('back')}Downloads</a></div>`;
const note = text => text ? `<p class="fnote bad" role="alert">${ic('alert')}${esc(text)}</p>` : '';
// What has focus, by its data attributes: found again in the screen drawn afresh
const key = el => [...el.attributes].filter(a => a.name.startsWith('data-')).map(a => `[${a.name}="${CSS.escape(a.value)}"]`).join('');

export function render(root) {
  let L = null, questions = [], prefer = '', set = true, alive = true, poll = 0, loads = 0;
  const sel = new Set(), asked = {}, err = {};  // asked: an answer's outcome by episode, { gone } or { error }

  const head = () => `${back}<div class="titlebar"><h1 class="large" id="view-h" tabindex="-1">Languages</h1>${!L || !set || never() ? ''
    : L.scan.running ? `<button class="btn" type="button" data-stop>${ic('stop', 'fill')}Stop</button>`
    : `<button class="btn" type="button" data-check>${ic('sync')}Check</button>`}</div>`;
  const never = () => !L.items.length && !L.checked && !L.scan.running;
  const scan = () => {
    const total = Math.max(0, Number(L.scan.total) || 0), done = Math.max(0, Number(L.scan.done) || 0);
    const max = total || 1, val = total ? Math.min(done, total) : 0;
    return `<div class="scan" role="status"><div class="scan-t"><span class="status"><span class="spin" aria-hidden="true"></span>Checking${
      L.scan.series ? ` ${esc(L.scan.series)}` : ''}</span><span class="num quiet">${done} of ${total}</span></div><progress class="bar"
      value="${val}" max="${max}" aria-label="Languages check" aria-valuenow="${val}" aria-valuemin="0" aria-valuemax="${max}"></progress></div>`;
  };
  const line = () => note(err.poll) + (L.scan.running ? scan() : `${note(err.check)}${note(L.scan.errors && 'Not every series could be checked')}
    ${L.checked ? `<p class="quiet">${L.stopped ? 'Stopped' : 'Checked'} ${when(L.checked)}</p>` : ''}
    ${err.go ? `<div class="group callout" role="alert" tabindex="-1"><div class="banner">${glyph('bad lg', 'x')}<div><div class="t">${err.go.title}</div>
    <div class="s">${esc(err.go.text)}</div></div><span></span></div></div>` : ''}`);

  // A file from another source: add the preferred audio to it anyway, or download the whole episode again
  function question({ action: a }) {
    const sx = a.label.match(/S\d+E\d+$/)?.[0] || '', title = a.label.slice(0, a.label.length - sx.length).trim(), s = show(x => x.title === title);
    const at = asked[a.episode] || {}, button = (choice, word, primary = '') => `<button class="btn ${primary}" type="button" data-aq="${choice}"
      data-ep="${a.episode}" aria-label="${word}, ${esc(a.label)}">${word}</button>`;
    return `<section class="stage card ask" aria-labelledby="aq-${a.episode}" data-audio="${a.episode}">${s.fanart || s.poster
      ? `<div class="amb" aria-hidden="true">${img(s.fanart || s.poster)}</div>` : ''}${s.fanart ? `<div class="band">${img(s.fanart)}</div>` : ''}
      <div class="copy"><div class="who">${glyph('warn', 'ask')}Needs Your Answer</div><div class="ttl"><b>${esc(title)}</b> · ${sx} · ${esc(svc(a.service))}</div>
      <h2 class="q long" id="aq-${a.episode}" tabindex="-1">${esc(a.text)}</h2>${note(at.error)}${at.gone
        ? `<div class="wait" role="status"><span class="spin" aria-hidden="true"></span>${esc(at.gone)}</div>`
        : `<form class="acts">${button('add', 'Add the Audio', 'primary')}${button('whole', 'Download Again')}</form>`}</div></section>`;
  }

  function row(i) {
    const has = names(i.audio) + (i.forced.length ? ` · Forced ${names(i.forced)}` : '');
    const langs = `<div class="langs"><span class="has">${esc(has)}</span>${ic('chev')}<span>${esc(names(i.want.split(/[,\s]+/).filter(Boolean)))}</span></div>`;
    if (i.waiting) {
      return `<div class="cell lead pickrow"><span class="tick-ph"></span><div><div class="t">${esc(i.sxxeyy)}</div><div class="s ell" title="${esc(i.file)}">${esc(i.file)}</div>
        ${langs}</div><span class="trail"><span class="status">${glyph('', 'clock')}Watching</span></span></div>`;
    }
    return `<label class="cell lead pickrow"><input class="tick" type="checkbox" data-pick="${i.episodeId}" ${sel.has(i.episodeId) ? 'checked' : ''}>
      <div><div class="t"><span class="sr">${esc(i.series)} </span>${esc(i.sxxeyy)}</div><div class="s"><span class="ell-f">${esc(i.file)}</span></div>${langs}</div><span></span></label>`;
  }

  // One series' rows under its art; Select All once two or more can be picked
  function card(kind, tvdb, rows) {
    const s = show(x => x.tvdbId === tvdb), title = rows[0].series, free = rows.filter(i => !i.waiting), on = free.every(i => sel.has(i.episodeId));
    const name = s.fanart && s.clearlogo ? img(s.clearlogo, title) : `<span class="tt">${esc(title)}</span>`;
    return `<div class="scard" role="group" aria-labelledby="sc-${kind}-${tvdb}"><div class="sc-h ${s.fanart ? 'stage' : 'noart'}">${s.fanart ? `<div class="sc-art">${img(s.fanart)}</div>` : ''}
      <div class="sc-in">${s.fanart ? '' : `<span class="mini" aria-hidden="true">${ic('series')}</span>`}<div class="sc-name"><h3 class="sc-t" id="sc-${kind}-${tvdb}">${name}</h3>
      <div class="sc-n">${plural(rows.length, 'Episode', 'Episodes')}</div></div>${free.length > 1 ? `<button class="btn sm" type="button" data-all="${kind}:${tvdb}"
      aria-label="${on ? 'Deselect' : 'Select'} All of ${esc(title)}">${on ? 'Deselect All' : 'Select All'}</button>` : ''}</div></div>
      <div class="sc-rows">${rows.map(row).join('')}</div></div>`;
  }

  function part(kind) {
    const items = L.items.filter(i => i.lacks === kind), chosen = items.filter(i => sel.has(i.episodeId)), picked = chosen.length;
    if (!items.length) return '';
    // Watch for what is picked; the heading, all it lists
    const [title, act] = kind === 'preferred' ? [`Without ${wants(items)}`, `Watch for ${wants(picked ? chosen : items)}`] : ['Without an Accepted Language', 'Download Again'];
    return `<section class="lsec" aria-labelledby="lg-${kind}"><div class="sec"><h2 id="lg-${kind}">${esc(title)} <span class="n num">${items.length}</span></h2>
      <button class="btn sm ${picked ? 'primary' : ''}" type="button" data-go="${kind}" ${picked ? '' : 'disabled'}>${esc(act)}${picked ? ` <span class="num">${picked}</span>` : ''}</button></div>
      <div class="scards">${[...Map.groupBy(items, i => i.tvdbId)].map(([tvdb, rows]) => card(kind, tvdb, rows)).join('')}</div></section>`;
  }

  function view() {
    if (!L) return err.load ? back + failed('Languages', 'Can’t Load Languages', err.load) : head() + skeleton(4) + '<span class="sr" role="status">Loading languages</span>';
    const asks = questions.map(question).join('');
    if (!set) {
      return head() + asks + empty('gear', 'No Languages Set', 'Languages checks each file’s audio against the languages in Settings › Audio.',
        '<a class="btn primary" href="#/settings/audio">Open Audio</a>');
    }
    const body = L.items.length ? part('accepted') + part('preferred') : L.scan.running ? '' : !L.checked
      ? empty('lang', 'Not Checked Yet', '', '<button class="btn primary" type="button" data-check>Check Languages</button>')
      : L.stopped || L.scan.errors ? ''  // not every series was looked at: no all clear
      : empty('check', 'Every File Has Its Audio', `Each file has an accepted language${prefer ? ` and ${language(prefer)}` : ''}.`);
    return head() + line() + asks + body;
  }

  // Drawn afresh: focus goes where `at` says, else back to what had it, else to the heading
  function draw(at = '') {
    if (!alive) return;
    const had = root.contains(document.activeElement) && document.activeElement, again = had && !had.matches('h1') && key(had);
    root.innerHTML = view();
    const next = had && (at ? root.querySelector(at) : again && root.querySelector(again));
    if (had) (next && !next.disabled ? next : root.querySelector('h1')).focus();
  }

  // The last check, and while one runs, its progress each second: only its line changes until it ends
  async function load(at = '') {
    clearTimeout(poll);
    const mine = ++loads, was = L?.scan.running, got = await api('/api/languages').catch(e => e);
    if (!alive || mine !== loads) return;  // an older answer than the last one asked for
    const missed = err.poll;
    err.poll = got instanceof Error && got.message;  // shown, and while a check runs, asked again
    if (!err.poll) L = got;
    if (was && L.scan.running && !err.poll && !missed && root.querySelector('.scan')) root.querySelector('.scan').outerHTML = scan();
    else draw(at || (document.activeElement?.matches('[data-stop]') ? '[data-stop], [data-check]' : ''));
    if (L.scan.running) poll = setTimeout(load, 1000);
    else if (was) say(L.stopped ? 'Check stopped' : L.scan.errors && !L.items.length ? 'Not every series could be checked' : `${plural(L.items.length, 'episode', 'episodes')} without their audio`);
  }

  // A press that asks the server: its button busy, and the server's words when it refuses
  const press = (button, label, call, then) => busy(button, label, async () => {
    const error = await call().then(() => null, e => e);
    return alive ? then(error) : LATE;
  });

  // A check refused, or its stop: the server's words under the heading
  function refused(error) {
    err.check = error.message;
    draw();
    say(error.message);
    return LATE;
  }

  function check(button) {
    press(button, 'Checking', () => api('/api/languages/check', {}), async error => {
      delete err.check;
      delete err.go;
      if (error) return refused(error);
      say('Checking');
      L.scan.running = true;  // a small library's check may be done before it is first asked: still said, and focus kept
      await load('[data-stop], [data-check]');
    });
  }

  // Download Again replaces the files on disk: only once the episodes picked, as seen when asked, are confirmed; Cancel sends nothing (#248)
  async function go(button) {
    const kind = button.dataset.go, picked = L.items.filter(i => i.lacks === kind && sel.has(i.episodeId)), episodeIds = picked.map(i => i.episodeId);
    const episodeFileIds = Object.fromEntries(picked.filter(i => i.episodeFileId).map(i => [i.episodeId, i.episodeFileId]));  // the files seen: none newer replaced
    if (kind !== 'preferred' && (!await confirmed(`Replace ${plural(picked.length, 'Episode', 'Episodes')}?`, 'Replace',
      `Replaces the file on disk of ${picked.map(i => `${i.series} ${i.sxxeyy}`).join(', ')}.`) || !alive)) return;
    let groups = [{ episodeIds, replace: true, episodeFileIds }];
    if (kind !== 'preferred' && library?.config.quality_ladders.some(l => l.profile)) {
      try {
        const mod = await import('./profile-preview.js');
        if (!mod?.reviewDownload) return;
        groups = await mod.reviewDownload(groups[0]);
      } catch (e) { return say(e.message); }
      if (!groups.length || !alive) return;
    }
    const call = kind === 'preferred' ? () => api('/api/languages/wait', { episodeIds }) : async () => {
      for (const group of groups) await api('/api/ui/download', group);
    };
    press(button, kind === 'preferred' ? 'Watching' : 'Queuing', call, error => {
      if (error) {
        err.go = { title: kind === 'preferred' ? 'Not Watched' : 'Not Queued', text: error.message };
        draw('.callout');
        say(error.message);
        return LATE;
      }
      delete err.go;
      episodeIds.forEach(id => sel.delete(id));
      // shortcut: the list is the last check's; downloaded again, an episode shows there until the next check
      if (kind === 'preferred') picked.forEach(i => { i.waiting = true; });
      else L.items = L.items.filter(i => !episodeIds.includes(i.episodeId));  // read again while it asked: the same episodes
      draw('h1');
      say(kind === 'preferred' ? `Watching ${plural(picked.length, 'episode', 'episodes')} for ${wants(picked)}` : `${plural(picked.length, 'episode', 'episodes')} queued`);
    });
  }

  // An answer: its card goes, and the Downloads badge counts one fewer. One no longer wanted says so, then goes.
  function answer(button) {
    const episode = +button.dataset.ep, choice = button.dataset.aq, item = questions.find(x => x.action.episode === episode), label = item.action.label;
    press(button, choice === 'add' ? 'Adding' : 'Queuing', () => api(`/api/audio-upgrade/${episode}`, { choice }), async error => {
      ask();
      asked[episode] = error && (error.status === 404 ? { gone: error.message } : { error: error.message });
      if (error) {
        draw(`#aq-${episode}`);
        say(error.message);
        if (error.status !== 404) return LATE;
        await pause(1800);
      }
      root.querySelector(`[data-audio="${episode}"]`)?.classList.add('leaving');
      await pause(200);
      if (!alive) return LATE;
      questions = questions.filter(x => x !== item);
      delete asked[episode];
      draw('h1');
      if (!error) say(choice === 'add' ? `Adding the audio to ${label}` : `${label} queued to download again`);
    });
  }

  root.addEventListener('click', e => {
    const b = e.target.closest('button'), d = b?.dataset ?? {};
    if ('check' in d) check(b);
    if ('stop' in d) press(b, 'Stopping', () => api('/api/languages/stop', {}), error => error ? refused(error) : load());
    if (d.go) go(b);
    if (d.aq) answer(b);
    if (d.all) {
      const [kind, tvdb] = d.all.split(':'), free = L.items.filter(i => i.lacks === kind && i.tvdbId === +tvdb && !i.waiting);
      const on = !free.every(i => sel.has(i.episodeId));
      free.forEach(i => (on ? sel.add(i.episodeId) : sel.delete(i.episodeId)));
      draw();
    }
  });
  root.addEventListener('change', e => {
    const id = +e.target.dataset.pick;
    if (!id) return;
    e.target.checked ? sel.add(id) : sel.delete(id);
    draw();
  });

  draw();
  Promise.all([api('/api/languages'), api('/api/inbox'), api('/api/ui/config')]).then(([found, inbox, { config }]) => {
    questions = inbox.items.filter(i => i.action?.kind === 'confirm-audio' && !i.action.done);
    prefer = config.settings.audio_prefer;
    L = found;
    // the check follows a series' own languages too (a season page takes its series'), and what it found stays shown
    set = !never() || [config.settings, ...Object.values(config.series)].some(r => r.audio_accept || r.audio_prefer);
    draw();
    if (L.scan.running) poll = setTimeout(load, 1000);
  }, e => {
    err.load = e.message;
    draw();
  });
  // series' art and services' names: without them, plain cards and the services' tags
  if (!library) state().then(() => draw(), () => {});
  return () => {
    alive = false;
    clearTimeout(poll);
  };
}
