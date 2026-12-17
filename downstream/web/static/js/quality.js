import { afterPaint, LATE, S, cache, api, busy, confirmed, esc, failed, field, glyph, goRow, ic, paint, redraw, save, say, skeleton, state, svc } from 'app';
import { untouched } from './forms.js';
import { ladderOf, mini, plural } from './series.js';
const CODECS = [['', 'Any Codec'], ['AVC', 'H.264'], ['HEVC', 'H.265'], ['AV1', 'AV1'], ['VP9', 'VP9'], ['VP8', 'VP8'], ['VC1', 'VC-1']];
const RANGES = [['', 'Any Range'], ['SDR', 'SDR'], ['HDR10', 'HDR10'], ['HDR10P', 'HDR10+'], ['DV', 'Dolby Vision'], ['HLG', 'HLG'], ['HYBRID', 'Dolby Vision + HDR10']];
// The upgrade numbers, with the server's ranges (NUMBER_SETTINGS, web.py): an empty field is 0, which some read as a word
const NUMBERS = [['upgrade_check_days', 'Check Every', 'days', 365, 'Never'], ['upgrade_recheck_days', 'Ask Again After', 'days', 3650, 'Always'],
  ['upgrade_recheck_spread', 'Spread Rechecks', '%', 90, ''], ['upgrade_max_age_years', 'Aired Within', 'years', 100, 'Any']];
const TOGGLES = [['upgrade_check_new', 'Check New Series at Once'], ['upgrade_other_groups', 'Replace Other Groups’ Files'],
  ['upgrade_by_service_priority', 'Upgrade for Higher-Priority Service', true]];
const toggleOn = (C, k, def = false) => def ? C.settings[k] !== false : !!C.settings[k];
const STEP_NUMBERS = [['min', 'Lowest Height', 'p', 10000], ['max', 'Highest Height', 'p', 10000], ['max_kbps', 'Highest Bitrate', 'kbps', 1_000_000]];
const label = (list, v) => list.find(x => x[0] === (v || ''))?.[1] ?? v;
const height = st => !st.min && !st.max ? 'Any Height' : !st.max ? `${st.min}p and Up` : st.min === st.max ? `${st.min}p`
  : !st.min ? `Up to ${st.max}p` : `${st.min}p–${st.max}p`;
const stepLabel = st => [height(st), label(RANGES, st.range), label(CODECS, st.codec)].join(' · ') + (st.max_kbps ? ` · Up to ${st.max_kbps.toLocaleString('en-AU')} kbps` : '');
const norm = st => ({ codec: st.codec || '', range: st.range || '', min: +st.min || 0, max: +st.max || 0, ...(+st.max_kbps ? { max_kbps: +st.max_kbps } : {}) });
const list = a => new Intl.ListFormat('en', { type: 'conjunction' }).format(a);
const managed = C => (S.series || []).filter(s => C.series[s.tvdbId]?.service);
// Another Sonarr on that ladder; its "series" is Same as Each Series (sync.py SAME_AS_SERIES), never a ladder of that name
const onLadder = (o, name) => name !== 'series' && o.quality_ladder === name;
// Saving: focus leaves the form for its Save, so the redraw keeps it, and nothing typed meanwhile is drawn over
const hold = (form, button) => { if (form.contains(document.activeElement)) button.focus(); form.inert = true; };
let uid = 0;
function usedBy(C, name) {
  const n = Object.values(C.series).filter(u => u.ladder === name).length;
  const movies = Object.values(C.movies || {}).filter(f => f?.ladder === name).length;
  const seasons = Object.values(C.series).flatMap(s => Object.values(s.season_ladders || {})).filter(v => v === name).length;
  return [C.settings.quality_ladder === name && 'Default', C.settings.movie_quality_ladder === name && 'Movies',
    movies && plural(movies, 'Movie', 'Movies'), seasons && plural(seasons, 'Season', 'Seasons'), ...Object.entries(C.service_defaults).filter(([, d]) => d.ladder === name).map(([t]) => svc(t)),
    n && plural(n, 'Series', 'Series'), ...(C.settings.sonarrs || []).filter(o => onLadder(o, name)).map(o => `Sonarr ${o.name}`)].filter(Boolean);
}
// Every unit that names a ladder, naming another (to, '' for none) in the same save: the server refuses a name it doesn't have
function renamed(C, from, to) {
  const units = {}, set = {}, swap = (d, key) => { const { [key]: _, ...rest } = d; return to ? { ...rest, [key]: to } : rest; };
  if (C.settings.movie_quality_ladder === from) set.movie_quality_ladder = to;
  if (C.settings.quality_ladder === from) set.quality_ladder = to;
  if (C.settings.sonarrs?.some(o => onLadder(o, from))) set.sonarrs = C.settings.sonarrs.map(o => onLadder(o, from) ? { ...o, quality_ladder: to } : o);
  if (Object.keys(set).length) units.settings = set;
  const tags = Object.entries(C.service_defaults).filter(([, d]) => d.ladder === from);
  if (tags.length) units.service_defaults = Object.fromEntries(tags.map(([t, d]) => [t, swap(d, 'ladder')]));
  for (const [k, u] of Object.entries(C.series)) {
    const patch = {};
    if (u.ladder === from) patch.ladder = to;
    if (u.sources?.some(s => s.ladder === from)) patch.sources = u.sources.map(s => s.ladder === from ? swap(s, 'ladder') : s);
    if (Object.values(u.season_ladders || {}).includes(from)) {
      patch.season_ladders = Object.fromEntries(Object.entries(u.season_ladders).map(([s, n]) => [s, n === from ? to : n]));
    }
    if (Object.keys(patch).length) units[`series:${k}`] = patch;
  }
  return units;
}
// What Delete says: what stops using it, and another Sonarr left without one downloads nothing until one is chosen (sync.py)
function deleteText(C, name) {
  const who = usedBy(C, name).filter(x => !x.startsWith('Sonarr ')), other = (C.settings.sonarrs || []).filter(o => onLadder(o, name)).map(o => o.name);
  const many = who.length > 1 || /^([2-9]|\d{2,}) Series$/.test(who[0] || '');
  return [who.length && `${list(who)} ${many ? 'stop' : 'stops'} using it.`,
    other.length && `Sonarr ${list(other)} stops downloading until you choose another quality priority for it.`].filter(Boolean).join(' ');
}
/* ---------- Parts ---------- */
const back = (href, text) => `<div class="navrow"><a class="back" href="${href}">${ic('back')}${text}</a></div>`;
const head = (title, acts) => `<div class="titlebar pg sub"><h1 class="large" id="view-h">${esc(title)}</h1><div class="tb-acts">${acts}</div></div>`;
const sec = (id, h, n = null, acts = '') => `<div class="sec"><h2 id="${id}">${h}${n != null ? ` <span class="n num">${n}</span>` : ''}</h2>${acts}</div>`;
const opts = (choices, value) => choices.map(([v, l]) => `<option value="${esc(v)}" ${v === (value || '') ? 'selected' : ''}>${esc(l)}</option>`).join('');
const inline = (aria, choices, value, attrs) => `<select class="field inline" aria-label="${esc(aria)}" ${attrs}>${opts(choices, value)}</select>`;
function num(name, text, value, unit, max, zero = '') {
  const id = `q${++uid}`, shown = value || (value === 0 && !zero) ? value : '';
  return `<div class="cell"><label for="${id}">${text}</label><span class="numin"><input class="field" id="${id}" name="${name}" type="number" inputmode="numeric"
    min="0" max="${max}" value="${esc(shown)}" ${zero ? `placeholder="${esc(zero)}"` : ''}><span class="unit">${esc(unit)}</span></span></div>`;
}
const notSaved = e => `<div class="group callout" role="alert" tabindex="-1"><div class="banner">${glyph('bad lg', 'x')}<div><div class="t">Not Saved</div>
  <div class="s">${esc(e.message)}</div></div>${e.status === 409 ? '<button type="button" class="btn sm" data-reload>Reload</button>' : '<span></span>'}</div></div>`;
const rungs = steps => `<ol class="rungs">${steps.map((st, i) => `<li><span class="rn num" aria-hidden="true">${esc(st.tier || i + 1)}</span><span>${esc(stepLabel(st))}</span></li>`).join('')}</ol>`;
function ladderCard(C, l, i) {
  const u = usedBy(C, l.name);
  return `<a class="lad" href="#/settings/quality/${i}">
    <div class="lad-h"><h3>${esc(l.name)}</h3>${ic('chev', 'chev')}</div>${rungs(l.steps)}<div class="lad-u ${u.length ? '' : 'none'}">${u.length ? esc(u.join(' · ')) : 'Not Used'}</div></a>`;
}
function seasonRow(C, n = '', name = '') {
  return `<div class="cell"><input type="number" min="0" max="99999" aria-label="Season number" class="field inline" value="${esc(n)}">${inline('Season profile',
    [['', 'Same as Series'], ['off', 'Off'], ...C.quality_ladders.map(l => [l.name, l.name])], name, '')}</div>`;
}
function quality(C, groups) {
  const names = C.quality_ladders.map(l => [l.name, l.name]), choices = inherit => [['', inherit], ['off', 'Off'], ...names];
  const services = [...(S.services || [])].sort((a, b) => svc(a).localeCompare(svc(b))), series = managed(C);
  const titles = new Map(S.series.map(s => [s.tvdbId, s.title])), title = id => titles.get(id) ?? id;
  const svcRows = services.map(t => `<div class="cell"><span>${esc(svc(t))}</span>${inline(`Quality Priority for ${svc(t)}`, choices('Same as Default'),
    C.service_defaults[t]?.ladder, `data-svc="${esc(t)}"`)}</div>`).join('');
  const serRows = series.map(s => { const u = C.series[s.tvdbId], eff = ladderOf(C, u);
    return `<div class="cell lead serrow" style="content-visibility:auto;contain-intrinsic-block-size:auto 9rem">${mini(s)}
      <div><div class="t ell">${esc(s.title)}</div>${u.ladder ? '' : `<div class="s ell">${esc(eff || 'Off')}</div>`}
      <div class="ser-ctl">${inline(`Quality Priority for ${s.title}`, choices(u.sources?.length > 1 ? 'Same as Service / Default' : `Same as ${svc(u.service)}`),
        u.ladder, `data-ser="${s.tvdbId}"`)}<label class="chk"><input class="tick sm"
      type="checkbox" data-up="${s.tvdbId}" ${u.skip_upgrades ? '' : 'checked'}><span>Upgrades<span class="sr"> for ${esc(s.title)}</span></span></label></div>
        <details><summary>Season overrides</summary><div data-seasons="${s.tvdbId}">
          ${Object.entries(u.season_ladders || {}).map(([season, name]) => seasonRow(C, season, name)).join('')}</div>
          <button class="btn sm" type="button" data-season="${s.tvdbId}">Add Season</button></details></div></div>`; }).join('');
  const groupRows = groups.groups.map(g => `<div class="cell"><div><div class="t mt">${esc(g.group)}</div>${g.where ? `<div class="s">${esc(g.where)}</div>` : ''}
    <div class="s clamp2">${esc(g.series.map(title).join(', '))}</div></div><span class="trail num">${g.series.length}</span></div>`).join('')
    + (groups.none.length ? `<div class="cell"><div><div class="t">No Group</div><div class="s clamp2">${esc(groups.none.map(title).join(', '))}</div></div>
    <span class="trail num">${groups.none.length}</span></div>` : '');
  return `${back('#/settings/downloads', 'Downloads')}${head('Quality', `<a class="btn" href="#/settings/quality/new">${ic('plus')}New Quality Priority</a>
    <button class="btn primary" form="f-quality" disabled>Save</button>`)}<div data-refused></div><form id="f-quality" novalidate><div class="two"><div>
    <section aria-labelledby="q-l">${sec('q-l', 'Quality Priorities', names.length)}${names.length ? `<div class="ladders">${C.quality_ladders.map((l, i) => ladderCard(C, l, i)).join('')}</div>`
      : '<div class="group"><div class="cell"><span class="none-row">No Quality Priorities</span></div></div>'}</section>
    <section aria-labelledby="q-u">${sec('q-u', 'Upgrades')}<div class="group">${NUMBERS.map(([k, t, u, max, zero]) => num(k, t, C.settings[k], u, max, zero)).join('')}
      ${TOGGLES.map(([k, t, d]) => `<label class="cell tog"><span>${t}</span><input class="switch" type="checkbox" role="switch" name="${k}" ${
        toggleOn(C, k, d) ? 'checked' : ''}></label>`).join('')}
    </div></section></div><div>
    <section aria-labelledby="q-d">${sec('q-d', 'Used By')}<div class="group"><div class="fcell"><label for="q-def">Default</label><select class="field" id="q-def"
      name="quality_ladder">${opts([['', 'None'], ...names], C.settings.quality_ladder)}</select></div>
      <div class="fcell"><label for="q-film">Movies</label><select class="field" id="q-film" name="movie_quality_ladder">
        ${opts(choices('Same as TV Default'), C.settings.movie_quality_ladder)}</select></div></div>
      ${svcRows ? `<h3 class="subh" id="q-sv">Services</h3><div class="group" role="group" aria-labelledby="q-sv">${svcRows}</div>` : ''}
      ${serRows ? `<h3 class="subh" id="q-se">Series</h3><div class="group" role="group" aria-labelledby="q-se">${serRows}</div>` : ''}</section>
    ${groupRows ? `<section aria-labelledby="q-g">${sec('q-g', 'Release Groups')}<div class="group">${groupRows}</div></section>` : ''}</div></div></form>`;
}
function edits(form, C) {
  const units = {}, set = {}, defaults = {}, of = (d, v) => { const { ladder: _, ...rest } = d || {}; return v ? { ...rest, ladder: v } : rest; };
  for (const [k] of NUMBERS) if (+form[k].value !== +(C.settings[k] || 0)) set[k] = +form[k].value;
  for (const [k, , d] of TOGGLES) if (form[k].checked !== toggleOn(C, k, d)) set[k] = form[k].checked;
  if (form.movie_quality_ladder.value !== (C.settings.movie_quality_ladder || '')) set.movie_quality_ladder = form.movie_quality_ladder.value;
  if (form.quality_ladder.value !== (C.settings.quality_ladder || '')) set.quality_ladder = form.quality_ladder.value;
  if (Object.keys(set).length) units.settings = set;
  for (const el of form.querySelectorAll('[data-svc]')) if (el.value !== (C.service_defaults[el.dataset.svc]?.ladder || '')) {
    defaults[el.dataset.svc] = of(C.service_defaults[el.dataset.svc], el.value);
  }
  if (Object.keys(defaults).length) units.service_defaults = defaults;
  for (const el of form.querySelectorAll('[data-ser]')) {
    const k = el.dataset.ser, u = C.series[k], up = form.querySelector(`[data-up="${k}"]`).checked;
    const patch = {}, seasons = {};
    for (const row of form.querySelectorAll(`[data-seasons="${k}"] .cell`)) {
      const n = row.querySelector('input').value, name = row.querySelector('select').value;
      row.querySelector('input').setCustomValidity(name && n in seasons ? 'Choose each season once' : '');
      if (name) seasons[n] = name;
    }
    if (JSON.stringify(seasons) !== JSON.stringify(u.season_ladders || {})) patch.season_ladders = seasons;
    if (el.value !== (u.ladder || '') || up === !!u.skip_upgrades) Object.assign(patch, { ladder: el.value, skip_upgrades: !up });
    if (Object.keys(patch).length) units[`series:${k}`] = patch;
  }
  return units;
}
/* ---------- A ladder's editor ---------- */
function stepEditor(st, k, n) {
  const no = k + 1, sr = `<span class="sr">, Step ${no}</span>`, sel = (name, text, choices) => { const id = `q${++uid}`;
    return `<div class="cell"><label for="${id}">${text}${sr}</label><select class="field inline" id="${id}" name="${name}">${opts(choices, st[name])}</select></div>`; };
  return `<li class="step" data-i="${k}" aria-labelledby="st-${no}"><div class="step-h"><span class="rn num" aria-hidden="true">${no}</span>
    <div class="step-t"><h3 id="st-${no}">Step ${no}</h3><div class="s">${esc(stepLabel(st))}</div></div><div class="step-a">
    <button type="button" class="icon-btn" data-mv="-1" data-i="${k}" aria-label="Move Step ${no} Up" ${k ? '' : 'disabled'}>${ic('up', 'b')}</button>
    <button type="button" class="icon-btn" data-mv="1" data-i="${k}" aria-label="Move Step ${no} Down" ${k < n - 1 ? '' : 'disabled'}>${ic('up', 'b flip')}</button>
    <button type="button" class="icon-btn" data-rm="${k}" aria-label="Remove Step ${no}" ${n > 1 ? '' : 'disabled'}>${ic('trash')}</button></div></div>
    <div class="step-f">${sel('codec', 'Codec', CODECS)}${sel('range', 'Range', RANGES)}${STEP_NUMBERS.map(([key, text, unit, max]) =>
      num(key, `${text}${sr}`, st[key] || 0, unit, max, 'Any')).join('')}</div></li>`;
}
function ladderPage(C, i, was) {
  const fresh = i < 0, u = fresh ? [] : usedBy(C, was.name);
  const main = `<div class="group">${field('name', 'Name', { value: was.name, attrs: 'maxlength="40" autocomplete="off" spellcheck="false"' })}</div>
    <section aria-labelledby="st-h">${sec('st-h', 'Steps', `<span data-n>${was.steps.length}</span>`, `<button type="button" class="btn sm" data-add>${ic('plus')}Add Step</button>`)}
    <ol class="lsteps"></ol></section>`;
  return `${back('#/settings/quality', 'Quality')}${head(fresh ? 'New Quality Priority' : was.name, `<button class="btn primary" form="f-ladder" disabled>${fresh ? 'Create' : 'Save'}</button>`)}
    <div data-refused></div><form id="f-ladder" novalidate>${fresh ? `<div class="onecol">${main}</div>` : `<div class="cols flush"><div>${main}</div><div>
    <section aria-labelledby="ub-h">${sec('ub-h', 'Used By')}<div class="group">${u.length ? u.map(x => `<div class="cell"><span>${esc(x)}</span></div>`).join('')
      : '<div class="cell"><span class="quiet">Not Used</span></div>'}</div></section>
    <div class="group del"><button type="button" class="cell destructive" data-del>Delete Quality Priority</button></div></div></div>`}</form>`;
}

function profileList(C, presets) {
  const saved = C.quality_ladders.map((l, i) => l.profile ? goRow(`#/settings/profiles/${i}`, l.name) : '').join('');
  return `${back('#/settings', 'Settings')}${head('Download Profiles', '<a class="btn" href="#/settings/quality">Quality Assignments</a>')}
    <div class="two"><section aria-labelledby="presets">${sec('presets', 'Presets')}<div class="group">
      ${presets.map(l => goRow(`#/settings/profiles/new/${encodeURIComponent(l.name)}`, l.name)).join('')}</div></section>
    <section aria-labelledby="saved">${sec('saved', 'Saved Profiles')}<div class="group">
      ${saved || '<div class="cell"><span class="none-row">No Saved Profiles</span></div>'}</div></section></div>`;
}

export function render(root, { ladder, profiles, preset }) {
  let gone = false, C, presets;
  const templates = () => presets ??= api('/api/profiles/preview', { templates: true });
  const listHash = profiles ? '#/settings/profiles' : '#/settings/quality', title = profiles ? 'Download Profiles' : 'Quality';
  const up = ladder || preset ? back(listHash, title) : profiles ? back('#/settings', 'Settings') : back('#/settings/downloads', 'Downloads');
  root.innerHTML = `${up}${head(ladder === 'new' ? 'New Quality Priority' : title, '')}${skeleton(4)}<span class="sr" role="status">Loading ${title}</span>`;
  const loadError = e => { if (!gone) paint(root, up + failed(title, `Can’t Load ${title}`, e.message)); };
  const refuse = e => {
    if (gone) return;
    const slot = root.querySelector('[data-refused]');
    if (!slot) return loadError(e);
    slot.innerHTML = notSaved(e);
    slot.firstElementChild.focus();
  };
  const saving = (button, units, words, then, extra) => busy(button, words, async () => {
    const saved = await save(C, units, undefined, extra).catch(e => e);
    if (!(saved instanceof Error)) S.config = saved;  // saved, whether or not the screen is still open
    if (gone) return LATE;
    if (saved instanceof Error) {
      refuse(saved);
      return LATE;
    }
    C = saved;
    return then();
  });
  function page(groups) {
    paint(root, quality(C, groups));
    const form = root.querySelector('form'), button = root.querySelector('[form="f-quality"]');
    form.addEventListener('click', e => {
      if (e.target.matches('[data-season]')) {
        const list = e.target.previousElementSibling;
        list.insertAdjacentHTML('beforeend', seasonRow(C));
        list.lastElementChild.querySelector('input').focus();
      }
    });
    form.addEventListener('input', () => {
      root.querySelector('[data-refused]').replaceChildren();
      button.disabled = !Object.keys(edits(form, C)).length;
    });
    form.addEventListener('submit', e => {
      e.preventDefault();
      if ([...form.querySelectorAll('[data-seasons] input')].some(el => !el.reportValidity())) return;
      hold(form, button);
      saving(button, edits(form, C), 'Saving', () => {
        page(groups);
        say('Saved');
      }).finally(() => { form.inert = false; });
    });
  }
  function editor(i, choices) {
    const fresh = i < 0, was = fresh ? { name: '', steps: [{ codec: '', range: '', min: 0, max: 0 }] } : C.quality_ladders[i];
    const chosen = preset && choices.find(l => encodeURIComponent(l.name) === preset);
    if (!was || (profiles && !was.profile && !chosen)) {
      history.replaceState(history.state, '', listHash);
      return redraw();
    }
    const openProfile = name => import('./profiles.js').then(m => !gone && m?.editProfile?.(root, C, i, name,
      { CODECS, RANGES, saving, renamed, refuse, opts, head, up, listHash, templates, gone: () => gone })).catch(refuse);
    if (was.profile || chosen) return openProfile(chosen?.name);
    const steps = was.steps.map(norm), original = JSON.stringify(steps);
    paint(root, ladderPage(C, i, was));
    const form = root.querySelector('form'), button = root.querySelector('[form="f-ladder"]'), ol = form.querySelector('.lsteps');
    if (fresh) {
      templates().then(({ quality_ladders }) => {
        if (gone) return;
        form.querySelector('.group').insertAdjacentHTML('afterbegin', `<label class="cell">Start from${inline('Start from',
          [['', 'Empty Ladder'], ...quality_ladders.map(l => [l.name, l.name])], '', 'data-preset')}</label>`);
        form.querySelector('[data-preset]').onchange = e => openProfile(e.target.value);
      }).catch(refuse);
    } else {
      form.querySelector('.group').insertAdjacentHTML('beforeend', '<button type="button" class="cell" data-convert>Convert to Download Profile</button>');
      form.querySelector('[data-convert]').onclick = () => openProfile();
    }
    const name = () => form.elements.name.value.trim();
    const dirty = () => { button.disabled = !name() || !fresh && name() === was.name && JSON.stringify(steps.map(norm)) === original; };
    const draw = focus => {
      ol.innerHTML = steps.map((st, k) => stepEditor(st, k, steps.length)).join('');
      form.querySelector('[data-n]').textContent = steps.length;
      ol.querySelector(focus)?.focus();
      dirty();
    };
    draw();
    form.addEventListener('input', e => {
      root.querySelector('[data-refused]').replaceChildren();
      const li = e.target.closest('.step');
      if (li) {
        const st = steps[li.dataset.i];
        st[e.target.name] = e.target.matches('select') ? e.target.value : +e.target.value || 0;
        li.querySelector('.step-t .s').textContent = stepLabel(norm(st));
      }
      dirty();
    });
    form.addEventListener('click', async e => {
      const b = e.target.closest('button');
      if (!b || b.disabled) return;
      const k = +b.dataset.i;
      if (b.dataset.mv) {
        const j = k + +b.dataset.mv;
        [steps[k], steps[j]] = [steps[j], steps[k]];
        draw(`[data-mv="${b.dataset.mv}"][data-i="${j}"]:not(:disabled), [data-mv][data-i="${j}"]:not(:disabled)`);
        say(`Step ${k + 1} is now step ${j + 1}`);
      }
      if (b.dataset.rm) {
        steps.splice(+b.dataset.rm, 1);
        draw();
        form.querySelector('[data-add]').focus();
        say(`Step ${+b.dataset.rm + 1} removed`);
      }
      if (b.matches('[data-add]')) {
        steps.push({ codec: '', range: '', min: 0, max: 0 });
        draw(`[data-i="${steps.length - 1}"] select`);
        say(`Step ${steps.length} added`);
      }
      if (b.matches('[data-del]') && await confirmed(`Delete ${was.name}?`, 'Delete', deleteText(C, was.name)) && !gone) {
        saving(b, { ...renamed(C, was.name, ''), quality_ladders: C.quality_ladders.filter((_, k2) => k2 !== i) }, 'Deleting', () => {
          location.hash = '#/settings/quality';
          say(`${was.name} deleted`);
        }, { rename_ladder: [was.name, ''] });
      }
    });
    form.addEventListener('submit', e => {
      e.preventDefault();
      if (button.disabled) return;
      const mine = { ...was, name: name(), steps: steps.map(norm) }, ladders = fresh ? [...C.quality_ladders, mine] : C.quality_ladders.map((l, k) => k === i ? mine : l);
      hold(form, button);
      saving(button, { ...(fresh || mine.name === was.name ? {} : renamed(C, was.name, mine.name)), quality_ladders: ladders }, 'Saving', () => {
        location.hash = '#/settings/quality';
        say(`${mine.name} saved`);
      }, !fresh && mine.name !== was.name ? { rename_ladder: [was.name, mine.name] } : {}).finally(() => { form.inert = false; });
    });
  }
  const warm = !ladder && !profiles && !preset && S && cache.groups, clean = untouched(root);
  if (warm) {
    C = cache.settings?.saved.config || S.config;
    page(warm);
  }
  const fetchPage = () => Promise.all([S ? api('/api/ui/config') : state(), profiles ? templates() : ladder ? null : api('/api/upgrades/groups')]);
  (warm ? afterPaint().then(fetchPage) : fetchPage()).then(([saved, data]) => {
    if (gone) return;
    if (!profiles && !ladder && data) cache.groups = data;
    if (warm && !clean()) return;
    const config = saved?.config || S.config;
    if (saved) cache.settings = { ...cache.settings, saved };
    if (warm && JSON.stringify([C, warm]) === JSON.stringify([config, data])) return;
    C = config;
    if (ladder || preset) return editor(preset || ladder === 'new' ? -1 : +ladder, data?.quality_ladders);
    if (profiles) paint(root, profileList(C, data.quality_ladders));
    else page(data);
  }, e => {
    if (gone) return;
    if (!profiles && !ladder) delete cache.groups;
    if (warm && !clean()) return say(e.message);
    loadError(e);
  });
  return () => { gone = true; };
}
