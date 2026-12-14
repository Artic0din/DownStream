// Audio (#459): the audio languages accepted and the one preferred, what is done once the preferred one comes, and the
// library's folder as the main Sonarr and as DownStream see it, for adding a track to the file there
import { LATE, api, busy, esc, failed, field, glyph, ic, language, paint, save, say, sheet, skeleton, values } from 'app';

const codes = text => text.split(/[,\s]+/).filter(Boolean);
// The names of the codes typed, or nothing while one of them is no language (one: the field takes a single code)
const named = (text, one = false) => {
  const typed = codes(text), names = typed.map(language);
  return typed.length && (!one || typed.length === 1) && names.every((name, i) => name !== typed[i]) ? names.join(', ') : '';
};
const missing = prefer => `When ${esc(named(prefer, true) || codes(prefer).join(', ') || 'Preferred Audio')} Is Missing`;
const back = `<div class="navrow"><a class="back" href="#/settings/downloads">${ic('back')}Downloads</a></div>`;
const head = () => `${back}<div class="titlebar"><h1 class="large" id="view-h" tabindex="-1">Audio</h1>
  <button class="btn primary" form="f-audio" disabled>Save</button></div>`;
const sec = (id, title) => `<div class="sec"><h2 id="${id}">${title}</h2></div>`;
const seg = (legend, name, choices, value, attrs = '') => `<fieldset class="fcell" ${attrs}><legend>${legend}</legend><div class="seg">${choices.map(([v, label]) =>
  `<label><input type="radio" name="${name}" value="${v}" ${v === value ? 'checked' : ''}>${label}</label>`).join('')}</div></fieldset>`;
const CODE = 'spellcheck="false" autocapitalize="off" autocomplete="off"';
const TRACK = ['add_track_other_source', 'library_sonarr_root', 'library_local_root'];  // shown with Add the Track only
const ROOTS = { sonarr: ['library_sonarr_root', 'As Sonarr Sees It', 'Sonarr’s'], local: ['library_local_root', 'As DownStream Sees It', 'DownStream’s'] };
const checkButton = (off = false) => `<span class="trail"><button class="btn sm" type="button" data-libcheck ${off ? 'disabled' : ''}>Check</button></span>`;

// GET /api/library/check's answer as rows: not checked, checking, a file found, or why not and the folders that would do
function checked(r) {
  if (!r) return `<div class="cell" data-lib><span class="quiet">Not Checked</span>${checkButton()}</div>`;
  if (r === 'busy') return `<div class="cell" data-lib><span class="status"><span class="spin" aria-hidden="true"></span>Checking</span>${checkButton(true)}</div>`;
  const g = r.guess, mt = text => `<span class="mt">${esc(text)}</span>`;
  return `<div class="cell" data-lib><div><div class="status ${r.ok ? 'ok' : 'bad'}">${r.ok ? `${glyph('ok', 'check')}Found an Episode File`
    : `${glyph('bad', 'x')}${esc(r.why || 'No File There')}`}</div>${r.local_path ? `<div class="s path">${esc(r.local_path)}</div>` : ''}</div>${checkButton()}</div>
    ${g ? `<div class="cell" data-lib><div><div class="t">Found It Under ${mt(g.local_root)}</div><div class="s">Sonarr’s ${mt(g.sonarr_root)} is ${mt(g.local_root)} here</div></div>
    <span class="trail"><button class="btn sm primary" type="button" data-libuse>Use These</button></span></div>` : ''}`;
}

export function render(root) {
  let config = null, form = null, alive = true, checks = 0, guess = null;
  root.innerHTML = `${head()}${skeleton(2)}${skeleton(3)}<span class="sr" role="status">Loading audio settings</span>`;

  function draw() {
    const C = config.settings, track = C.upgrade_mode === 'add_track';
    const folder = side => {
      const [name, label, whose] = ROOTS[side];
      return field(name, label, { value: C[name], attrs: CODE, trail: `<button class="btn sm" type="button" data-browse="${side}" aria-label="Browse ${whose} folders">Browse</button>` });
    };
    paint(root, `${head()}<div data-refused></div><form class="two" id="f-audio" novalidate><div><section aria-labelledby="au-l">${sec('au-l', 'Languages')}<div class="group">
      ${field('audio_accept', 'Accepted', { value: C.audio_accept, note: named(C.audio_accept), attrs: `${CODE} placeholder="en, fr" data-names` })}
      ${field('audio_prefer', 'Preferred', { value: C.audio_prefer, note: named(C.audio_prefer, true), attrs: `${CODE} placeholder="en" data-names="one"` })}
      ${field('subs_accept', 'Accepted Subtitles', { value: C.subs_accept, note: named(C.subs_accept), attrs: `${CODE} placeholder="en" data-names` })}</div></section></div>
      <div><section aria-labelledby="au-u">${sec('au-u', missing(C.audio_prefer))}<div class="group"><div class="cell"><label for="au-days">Watch For It</label><span class="numin">
        <input class="field" id="au-days" name="upgrade_days" type="number" inputmode="numeric" min="1" max="365" value="${esc(C.upgrade_days)}"><span class="unit">days</span></span></div>
        ${seg('Once It Comes', 'upgrade_mode', [['redownload', 'Download Again'], ['add_track', 'Add the Track']], C.upgrade_mode)}
        ${seg('File From Another Source', 'add_track_other_source', [['ask', 'Ask Me'], ['add', 'Add Anyway']], C.add_track_other_source, `data-track ${track ? '' : 'hidden'}`)}</div></section>
      <section aria-labelledby="au-lib" data-track ${track ? '' : 'hidden'}>${sec('au-lib', 'Library Folders')}<div class="group" data-libs>${folder('sonarr')}${folder('local')}
        ${checked(null)}</div></section></div></form>`);
    form = root.querySelector('form');
  }

  // What Save sends: every setting shown, as typed; on while one differs from what is saved
  const edits = () => {
    const v = values(form);
    if (v.upgrade_mode !== 'add_track') TRACK.forEach(k => delete v[k]);
    return v;
  };
  const changed = () => Object.entries(edits()).some(([k, v]) => v !== String(config.settings[k] ?? ''));
  const ready = () => { root.querySelector('[form="f-audio"]').disabled = !changed(); };

  function library(r) {
    form.querySelectorAll('[data-lib]').forEach(cell => cell.remove());
    form.querySelector('[data-libs]').insertAdjacentHTML('beforeend', checked(r));
  }
  // Whether DownStream finds a real episode file of Sonarr's with the folders typed; an edit meanwhile makes the answer late
  async function check(had = root.contains(document.activeElement)) {
    const mine = ++checks, v = values(form);
    library('busy');
    say('Checking the library folders');
    const r = await api(`/api/library/check?${new URLSearchParams({ sonarr_root: v.library_sonarr_root, local_root: v.library_local_root })}`).catch(e => e);
    if (!alive || mine !== checks) return;
    const answer = r instanceof Error ? { why: r.message } : r;
    guess = answer.guess;
    library(answer);
    say(answer.ok ? 'Found an episode file' : answer.why || 'No file there');
    if (had) form.querySelector('[data-libuse], [data-libcheck]').focus();
  }

  // The folders of one side, a folder at a time; Choose puts the one shown in its field
  function browse(side) {
    const [name, title] = ROOTS[side], input = form[name];
    let turn = 0, shown = null, last = null;  // last: the folder listed last, the way back from one that can't be
    const open = (body, path, parent = null) => {  // parent: the server's, once it has listed the folder
      const d = sheet(title, `<div class="pathbar">${parent ? `<button class="icon-btn" type="button" data-to="${esc(parent)}"
        aria-label="Up a folder">${ic('back', 'b')}</button>` : ''}<span class="mt ell" title="${esc(path)}">${esc(path || '/')}</span></div>${body}`, {
        action: 'Choose',
        submit: () => {
          input.value = shown;
          input.dispatchEvent(new Event('input', { bubbles: true }));
          say(`${title}: ${shown}`);
        },
      });
      d.querySelector('.bar-h .primary').setAttribute('aria-disabled', String(!shown));
      d.querySelector('form').addEventListener('click', e => {
        const to = e.target.closest('[data-to]');
        if (to) go(to.dataset.to);
      });
      return d;
    };
    async function go(path) {
      const mine = ++turn;
      shown = null;
      const d = open(skeleton(4), path);
      const got = await api(`/api/library/browse?${new URLSearchParams({ side, path })}`).catch(e => e);
      if (!alive || mine !== turn || !d.open) return;
      if (got instanceof Error) {
        open(`<div class="group"><div class="inline-err">${ic('alert')}<span>${esc(got.message)}</span></div>
          <button class="cell go" type="button" data-to="${esc(path)}">Try Again</button></div>`, path, last === path ? null : last);
        return say(got.message);
      }
      shown = last = got.path;
      open(`<div class="group">${got.dirs.map(dir => `<button class="cell lead go" type="button" data-to="${esc(dir)}">${ic('folder', 'fold')}
        <span class="ell">${esc(dir.split(/[\\/]/).pop() || dir)}</span>${ic('chev', 'chev')}</button>`).join('') || '<div class="cell"><span class="quiet">No Folders Here</span></div>'}</div>`,
        got.path, got.parent);
      d.querySelector('.group .cell.go, .pathbar .icon-btn')?.focus();
    }
    go(input.value.trim());
  }

  function refused(error) {
    root.querySelector('[data-refused]').innerHTML = `<div class="group callout" role="alert"><div class="banner">${glyph('bad lg', 'x')}<div>
      <div class="t">Not Saved</div><div class="s">${esc(error.message)}</div></div>${error.status === 409
      ? '<button class="btn sm" type="button" data-reload>Reload</button>' : '<span></span>'}</div></div>`;
    say(error.message);
  }

  root.addEventListener('submit', e => {
    e.preventDefault();
    busy(e.submitter || root.querySelector('[form="f-audio"]'), 'Saving', async () => {
      const error = await save(config, 'settings', edits()).then(saved => { config = saved; }, e => e);
      if (!alive) return LATE;
      root.querySelector('[data-refused]').replaceChildren();
      if (error) refused(error);
      else say('Settings saved');
      return LATE;
    }).then(() => alive && ready());
  });
  root.addEventListener('input', e => {
    const t = e.target;
    if (!form?.contains(t)) return;
    root.querySelector('[data-refused]').replaceChildren();  // an edit takes back the last refusal
    if (t.name === 'upgrade_mode') form.querySelectorAll('[data-track]').forEach(el => { el.hidden = t.value !== 'add_track'; });
    if (t.name?.startsWith('library_')) {  // a check's answer is about the folders it was asked with
      checks++;
      library(null);
    }
    if (t.matches('[data-names]')) {  // the names follow what is typed now
      const names = named(t.value, t.dataset.names === 'one'), id = `${t.id}n`;
      if (!document.getElementById(id)) {
        t.insertAdjacentHTML('afterend', `<p class="fnote" id="${id}"></p>`);
        t.setAttribute('aria-describedby', id);
      }
      Object.assign(document.getElementById(id), { textContent: names, hidden: !names });
      if (t.name === 'audio_prefer') root.querySelector('#au-u').innerHTML = missing(t.value);
    }
    ready();
  });
  root.addEventListener('click', e => {
    const b = e.target.closest('button'), d = b?.dataset ?? {};
    if (d.browse) browse(d.browse);
    if ('libcheck' in d) check();
    if ('libuse' in d && guess) {
      form.library_sonarr_root.value = guess.sonarr_root;
      form.library_local_root.value = guess.local_root;
      const had = root.contains(document.activeElement);  // before the input below takes the focused button away
      form.library_local_root.dispatchEvent(new Event('input', { bubbles: true }));
      check(had);
    }
  });

  api('/api/ui/config').then(answer => {
    config = answer.config;
    for (const k of ['audio_accept', 'audio_prefer', 'subs_accept']) config.settings[k] ||= '';  // a restored backup can hold false
    if (alive) draw();
  }, e => alive && paint(root, back + failed('Audio', 'Can’t Load Audio', e.message)));
  return () => { alive = false; };
}
