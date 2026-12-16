import { LATE, S, api, busy, confirmed, esc, paint, say } from 'app';
import { code, episodesOf, home } from './series.js';
import { profileReport } from './profile-preview.js';

const fields = [['height', 'Resolution'], ['codec', 'Video codec'], ['range', 'Dynamic range'], ['above_kbps', 'Above kbps'], ['below_kbps', 'Below kbps'],
  ['audio_codec', 'Audio codec'], ['min_channels', 'Minimum channels'], ['channels', 'Channels'], ['atmos', 'Atmos'], ['language', 'Audio language'],
  ['original', 'Original audio'], ['subtitles', 'Subtitle language'], ['service', 'Service']];
const switches = [['dv_fallback', 'Require HDR fallback for Dolby Vision'], ['upgrades', 'Suggest upgrades'], ['audio_upgrades', 'Audio-only improvements'],
  ['service_upgrades', 'Service-only improvements']];
const numeric = [['min_score', 'Minimum score'], ['min_gain', 'Minimum gain'], ['target_tier', 'Target tier'], ['target_score', 'Target score']];
const dimensions = [['tier', 'Tier'], ['min', 'Lowest height'], ['max', 'Highest height'], ['min_kbps', 'Minimum kbps'], ['max_kbps', 'Maximum kbps']];
const input = (k, label, v, type = 'text', aria = label) => `<label class="cell">${esc(label)}<input class="field inline" name="${k}" type="${type}"
  value="${esc(v ?? '')}" aria-label="${esc(aria)}"></label>`;
const check = (k, label, on) => `<label class="cell tog">${esc(label)}<input type="checkbox" name="${k}" class="switch" ${on ? 'checked' : ''}></label>`;
const valueOf = (field, value) => ['atmos', 'original'].includes(field) ? ({ true: true, false: false })[value]
  : ['height', 'above_kbps', 'below_kbps', 'min_channels', 'channels'].includes(field) ? Number(value) : value.trim();
const button = (k, text) => `<button class="btn sm" type="button" data-act="${k}">${esc(text)}</button>`;

export async function editProfile(root, C, i, preset, helpers) {
  const { CODECS, RANGES, saving, renamed, refuse, opts, head, back, gone } = helpers;
  const templates = await api('/api/profiles/preview', { templates: true });
  if (gone()) return;
  const existing = C.quality_ladders[i], groups = templates.quality_ladders;
  const draft = structuredClone(existing || groups.find(l => l.name === preset));
  const rules = structuredClone(C.scoring_rules || []);
  if (!existing) for (const rule of templates.scoring_rules) if (!rules.some(r => r.id === rule.id)) rules.push(rule);
  if (!draft.profile) {
    delete draft.blind;
    draft.profile = { order: 'quality', rules: [], upgrades: true, min_gain: 1 };
    draft.steps.forEach((s, n) => s.tier = n + 1);
  }
  const p = draft.profile;
  const select = (k, label, choices, v) => `<label class="cell">${esc(label)}<select class="field inline" name="${k}">${opts(choices, v)}</select></label>`;
  const row = (s, n) => `<li class="step" data-format="${n}"><div class="step-h"><h3 class="step-t">Format ${n + 1}</h3>
    ${draft.steps.length > 1 ? button('remove', 'Remove') : ''}</div><div class="step-f">
    ${select('codec', 'Codec', CODECS, s.codec)}${select('range', 'Range', RANGES.filter(r => r[0] !== 'HYBRID'), s.range)}
    ${dimensions.map(([k, l]) => input(k, l, s[k], 'number', l + ' for format ' + (n + 1))).join('')}</div></li>`;
  const ruleRow = (r, n) => `<li class="step" data-rule="${n}"><div class="step-h">${check('used', r.name, p.rules.includes(r.id))}
    ${input('points', 'Points', r.points, 'number', r.name + ' points')}</div>
    <details><summary>Shared rule settings</summary><div class="step-f">${input('name', 'Rule name', r.name)}${select('field', 'Condition', fields, r.field)}
    ${input('value', 'Value', String(r.value))}${check('reject', 'Reject instead of scoring', r.reject)}
    ${input('height', 'Only at height', r.height, 'number')}${select('codec', 'Only for codec', CODECS, r.codec)}</div></details></li>`;
  const series = S.series.filter(s => C.series[s.tvdbId]);
  const targetList = [['', 'Choose a title'], ...series.map(s => ['s' + s.tvdbId, s.title])];
  const actions = existing ? button('duplicate', 'Duplicate') : '';
  paint(root, `${back('#/settings/quality', 'Quality')}${head(existing ? draft.name : 'New Download Profile',
    actions + `<button class="btn primary" form="f-profile">${existing ? 'Save' : 'Create'}</button>`)}
    <div data-refused></div><form id="f-profile" novalidate><div class="two"><div><div class="group">
    ${existing ? '' : select('preset', 'Start from', groups.map(g => [g.name, g.name]), preset)}${input('name', 'Name', draft.name)}
    ${select('order', 'Prefer', [['quality', 'Quality tier first'], ['score', 'Highest score']], p.order)}
    ${input('require_audio', 'Required audio', p.require_audio?.join(', '))}${input('require_subs', 'Required subtitles', p.require_subs?.join(', '))}
    ${switches.map(([k, l]) => check(k, l, p[k])).join('')}${numeric.map(([k, l]) => input(k, l, p[k], 'number')).join('')}</div>
    <div class="sec"><h2>Test profile</h2>${button('test', 'Test Profile')}</div><div class="group">
    ${select('title', 'Test title', targetList, '')}<div data-target></div></div><div data-results aria-live="polite"></div>
    <div class="sec"><h2>Video tiers</h2>${button('add', 'Add Format')}</div><ol class="lsteps" data-formats></ol>
    ${existing ? `<div class="group del">${button('delete', 'Delete Profile')}</div>` : ''}</div>
    <div><div class="sec"><h2>Shared rules</h2>${button('new', 'Add Rule')}</div><ol class="lsteps" data-rules></ol></div></div></form>`);
  const form = root.querySelector('form'), el = form.elements, output = form.querySelector('[data-results]'), target = form.querySelector('[data-target]');
  const redraw = () => {
    form.querySelector('[data-formats]').innerHTML = draft.steps.map(row).join('');
    form.querySelector('[data-rules]').innerHTML = rules.map(ruleRow).join('');
  };
  redraw();
  if (C.settings.radarr_url) api('/api/movies').then(a => {
    if (!gone()) for (const m of a.movies || []) el.title.add(new Option(m.title, 'm' + m.tmdbId));
  }).catch(refuse);
  if (!existing) el.preset.onchange = () => editProfile(root, C, i, el.preset.value, helpers).catch(refuse);
  const test = form.querySelector('[data-act=test]');
  test.disabled = true;
  const selected = () => series.find(s => 's' + s.tvdbId === el.title.value);
  el.title.onchange = async () => {
    target.replaceChildren();
    const s = selected();
    test.disabled = !el.title.value.startsWith('m');
    if (!s) return;
    try {
      const episodes = await episodesOf(s);
      if (selected() !== s) return;
      target.innerHTML = select('episode', 'Test episode', episodes.map(e => [String(e.id), code(e)]), '');
      test.disabled = !el.episode.value;
    } catch (e) { refuse(e); }
  };
  function read() {
    draft.name = form.querySelector('[name=name]').value.trim();
    p.order = el.order.value;
    for (const [k] of switches) p[k] = el[k].checked;
    for (const [k] of numeric) if (el[k].value) p[k] = +el[k].value; else delete p[k];
    for (const k of ['require_audio', 'require_subs']) p[k] = el[k].value.split(/[,\s]+/).filter(Boolean);
    p.rules = [];
    for (const row of form.querySelectorAll('[data-format], [data-rule]')) {
      const at = k => row.querySelector(`[name="${k}"]`), v = k => at(k).value.trim();
      if (row.hasAttribute('data-format')) {
        const step = draft.steps[row.dataset.format];
        for (const [k] of dimensions) step[k] = +v(k);
        Object.assign(step, { codec: v('codec'), range: v('range') });
      } else {
        const id = rules[row.dataset.rule].id, field = v('field');
        rules[row.dataset.rule] = { id, name: v('name'), field, value: valueOf(field, v('value')),
          ...(v('codec') && { codec: v('codec') }), ...(+v('height') && { height: +v('height') }),
          ...(at('reject').checked ? { reject: true } : { points: +v('points') }) };
        if (at('used').checked) p.rules.push(id);
      }
    }
  }
  function submit(b, duplicate = false, remove = false) {
    read();
    const name = draft.name, lists = [...C.quality_ladders];
    draft.steps.sort((a, b) => a.tier - b.tier);
    if (remove) lists.splice(i, 1);
    else if (duplicate || !existing) lists.push({ ...draft, name: duplicate ? name + ' Copy' : name });
    else lists[i] = draft;
    const rename = existing && !duplicate && (remove || name !== existing.name), to = remove ? '' : name;
    const units = { quality_ladders: lists, scoring_rules: rules, ...(rename ? renamed(C, existing.name, to) : {}) };
    saving(b, units, 'Saving', () => {
      location.hash = '#/settings/quality' + (duplicate ? '/' + (lists.length - 1) : '');
      say(remove ? 'Deleted' : 'Saved');
    }, rename ? { rename_ladder: [existing.name, to] } : {});
  }
  let revision = 0;
  form.oninput = () => { revision++; output.replaceChildren(); };
  form.onsubmit = e => { e.preventDefault(); submit(e.submitter || root.querySelector('[form=f-profile]')); };
  root.querySelector('[data-act=duplicate]')?.addEventListener('click', e => submit(e.currentTarget, true));
  form.onclick = async e => {
    const b = e.target.closest('[data-act]');
    if (!b) return;
    read();
    switch (b.dataset.act) {
      case 'remove': draft.steps.splice(+b.closest('[data-format]').dataset.format, 1); break;
      case 'add': draft.steps.push({ tier: draft.steps.at(-1).tier }); break;
      case 'new': {
        const id = Array.from(crypto.getRandomValues(new Uint32Array(4))).join('-');
        rules.unshift({ id, name: 'New rule', field: 'service', value: 'NF', points: 0 });
        p.rules.push(id);
        break;
      }
      case 'delete': if (await confirmed('Delete ' + existing.name + '?', 'Delete')) submit(b, false, true); return;
      case 'test': return busy(b, 'Testing', async () => {
        const at = revision;
        try {
          const s = selected(), title = s ? { episodeIds: [+el.episode?.value], sonarr: home(s).sonarr } : { tmdb: +el.title.value.slice(1) };
          const ladder = { ...draft, steps: [...draft.steps].sort((a, b) => a.tier - b.tier) };
          const reports = await api('/api/profiles/preview', { ...title, ladder, scoring_rules: rules });
          if (revision !== at || gone()) return LATE;
          output.innerHTML = reports.map(r => profileReport(r)).join('') || 'Title unavailable';
        } catch (err) { if (revision === at) output.textContent = err.message; }
        return LATE;
      });
    }
    form.oninput();
    redraw();
  };
}
