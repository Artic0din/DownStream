// Download Options (#/settings/options): global defaults and per-service options & service_options.
import { LATE, S, api, busy, esc, failed, field, glyph, ic, paint, save, say, skeleton, state, svc, unmark } from 'app';

const back = `<div class="navrow"><a class="back" href="#/settings/downloads">${ic('back')}Downloads</a></div>`;
const head = (dirty = false) => `${back}<div class="titlebar pg"><h1 class="large" id="view-h" tabindex="-1">Download Options</h1>
  <button class="btn primary" form="f-opts" ${dirty ? '' : 'disabled'}>Save</button></div>`;
const CLEAR_META = {
  '--range-priority': ['Range Priority', 'DV,HDR10,SDR'],
  '--vcodec-priority': ['Video Codec Priority', 'HEVC,AVC,OTHER'],
  '--acodec-priority': ['Audio Codec Priority', 'ATMOS,EC3,AC3,AAC'],
  '--audio-quality-priority': ['Channel Priority', '7.1,5.1,2.0'],
  '--sub-track-name-template': ['Subtitle Track Template', '{name} [{variant}]'],
  '--sub-file-name-template': ['Subtitle File Template', '{base}.{tag}{flag}'],
};
const eeLabel = flag => CLEAR_META[flag]?.[0] || flag.slice(2).replace(/-/g, ' ').replace(/\b\w/g, c => c.toUpperCase());

export const isExplicitEmpty = v => !!v && typeof v === 'object' && !Array.isArray(v) && v.clear === true && Object.keys(v).length === 1;
export const explicitEmptySpecs = list => (Array.isArray(list) ? list : []).filter(s => s && s.explicit_empty);
export const fmtOpts = (obj, skip = null) => Object.entries(obj || {})
  .filter(([k, v]) => (!skip || !skip.has(k)) && v !== null && v !== undefined && v !== '' && !isExplicitEmpty(v))
  .map(([k, v]) => v === true ? k : `${k} ${v}`).join('\n');
export const parseOpts = text => Object.fromEntries(String(text || '').split(/\n/).map(l => l.trim()).filter(Boolean).map(l => {
  const [k, ...rest] = l.split(/\s+/), v = rest.join(' ').trim();
  return k.startsWith('-') ? [k, v === '' ? true : v] : null;
}).filter(Boolean));

function eeStateFromOptions(obj, specs) {
  const out = {};
  for (const s of specs) {
    const raw = obj?.[s.flag];
    const isList = s.kind === 'list' || s.kind === 'int_list';
    if (isExplicitEmpty(raw) || (isList && ((Array.isArray(raw) && !raw.length)
      || (typeof raw === 'string' && raw.trim() !== '' && !raw.split(',').some(x => x.trim()))))) {
      out[s.flag] = { mode: 'clear', val: '' };
    } else if (Array.isArray(raw) ? raw.length > 0 : typeof raw === 'string' ? raw.trim() !== '' : raw !== undefined && raw !== null && raw !== false) {
      out[s.flag] = { mode: 'custom', val: Array.isArray(raw) ? raw.join(',') : String(raw) };
    } else out[s.flag] = { mode: 'inherit', val: '' };
  }
  return out;
}

export function explicitEmptyFields(prefix, source, specs, isDraft = false) {
  if (!specs.length) return '';
  const map = isDraft ? source : eeStateFromOptions(source, specs);
  return specs.map(s => {
    const key = s.flag.slice(2), id = `ee-${prefix}-${key}`, label = eeLabel(s.flag), ph = CLEAR_META[s.flag]?.[1] || '';
    const cur = map?.[s.flag] || { mode: 'inherit', val: '' }, custom = cur.mode === 'custom';
    return `<div class="fcell" data-ee="${esc(s.flag)}"><label for="${id}-m">${esc(label)}</label>`
      + `<select class="field" id="${id}-m" name="${prefix}_m_${key}" data-ee-mode="${esc(s.flag)}">`
      + `<option value="inherit"${cur.mode === 'inherit' ? ' selected' : ''}>Inherit default</option>`
      + `<option value="clear"${cur.mode === 'clear' ? ' selected' : ''}>Clear (empty)</option>`
      + `<option value="custom"${custom ? ' selected' : ''}>Custom</option></select>`
      + `<input class="field" id="${id}-v" name="${prefix}_v_${key}" data-ee-val="${esc(s.flag)}" aria-label="${esc(label)} value"`
      + ` value="${esc(cur.val)}" placeholder="${esc(ph)}"${custom ? '' : ' hidden disabled'}></div>`;
  }).join('');
}

export function syncExplicitEmpty(el) {
  if (!el?.dataset?.eeMode) return false;
  const input = el.closest('.fcell')?.querySelector('[data-ee-val]');
  if (!input) return true;
  const custom = el.value === 'custom';
  input.hidden = !custom;
  input.disabled = !custom;
  if (custom) input.focus();
  else unmark(input);
  return true;
}

function readExplicitEmpty(container, prefix, specs) {
  const out = {};
  for (const s of specs) {
    const k = s.flag.slice(2);
    const mode = container.querySelector(`[name="${prefix}_m_${k}"]`)?.value || 'inherit';
    const val = container.querySelector(`[name="${prefix}_v_${k}"]`)?.value || '';
    out[s.flag] = { mode, val };
  }
  return out;
}

export function mergeOpts(text, eeMap, specs, invalid = message => { throw new Error(message); }) {
  const parsed = parseOpts(text);
  for (const s of specs) {
    if (Object.hasOwn(parsed, s.flag)) invalid(`Use the ${eeLabel(s.flag)} control instead of typing ${s.flag} here`);
    const st = eeMap?.[s.flag];
    if (!st || st.mode === 'inherit') continue;
    if (st.mode === 'clear') parsed[s.flag] = { clear: true };
    else if (st.mode === 'custom') {
      const v = st.val.trim();
      const emptyList = (s.kind === 'list' || s.kind === 'int_list') && !v.split(',').some(x => x.trim());
      if (!v || emptyList) invalid(`${eeLabel(s.flag)} needs a value, or choose Clear (empty)`, s.flag);
      else parsed[s.flag] = v;
    }
  }
  return parsed;
}

export function collectOpts(container, text, prefix, specs, invalid) {
  return mergeOpts(text, readExplicitEmpty(container, prefix, specs), specs,
    invalid && ((message, flag) => invalid(container.elements[flag ? `${prefix}_v_${flag.slice(2)}` : 'options'], message)));
}

export function render(root) {
  let config = null, tag = '', dlOpts = [], hints = '', alive = true, dirty = false;
  let draftDef = null, draftSvc = {}, dirtySvc = new Set(), defRev = 0, svcRev = {};  // edits counted, so a save tells those made while it was on its way
  root.innerHTML = `${head()}${skeleton(3)}<span class="sr" role="status">Loading download options</span>`;
  const eeSpecs = () => explicitEmptySpecs(dlOpts.length ? dlOpts : S?.dl_options);

  function snap() {
    const f = root.querySelector('#f-opts'), ee = eeSpecs();
    if (!f) return;
    if (f.defaults) draftDef = { text: f.defaults.value, ee: readExplicitEmpty(f, 'def', ee) };
    if (tag && dirtySvc.has(tag) && f.svc_options && f.svc_own) {
      draftSvc[tag] = { opt: f.svc_options.value, ee: readExplicitEmpty(f, 'svc', ee), own: f.svc_own.value };
    }
  }

  async function loadSvc(next) {
    snap();
    tag = next;
    hints = '';
    draw();
    if (!tag) return;
    const [sp, pr] = await Promise.all([
      api(`/api/services/${encodeURIComponent(tag)}`).catch(() => []),
      api(`/api/profiles/${encodeURIComponent(tag)}`).catch(() => ({ profiles: [] })),
    ]);
    if (!alive || tag !== next) return;
    const specs = Array.isArray(sp) ? sp : [], profiles = pr.profiles || [];
    hints = [
      specs.length && `Service flags: ${specs.slice(0, 10).map(o => `<code>${esc(o.flag)}</code>`).join(', ')}`,
      profiles.length && `Profiles: ${profiles.map(p => `<code>${esc(p)}</code>`).join(', ')}`,
    ].filter(Boolean).join('<br>');
    const panel = root.querySelector('.opt-hints');
    panel.innerHTML = hints;
    panel.hidden = !hints;
  }

  function draw(err = '') {
    const services = [...new Set([...(S?.services || []), ...Object.keys(config.service_defaults || {})])].sort((a, b) => svc(a).localeCompare(svc(b)));
    const cur = (tag && config.service_defaults?.[tag]) || { options: {}, service_options: {} };
    const ee = eeSpecs(), skip = new Set(ee.map(s => s.flag));
    const defVal = draftDef ? draftDef.text : fmtOpts(config.defaults, skip);
    const sOptVal = draftSvc[tag] ? draftSvc[tag].opt : fmtOpts(cur.options, skip);
    const sOwnVal = draftSvc[tag] ? draftSvc[tag].own : fmtOpts(cur.service_options);
    paint(root, `${head(dirty)}${err ? `<div class="group callout" role="alert"><div class="banner">${glyph('bad lg', 'x')}<div><div class="t">Not Saved</div>
      <div class="s">${esc(err)}</div></div><span></span></div></div>` : ''}<form id="f-opts" class="two" novalidate><div>
      <section aria-labelledby="opt-g"><div class="sec"><h2 id="opt-g">Global Defaults</h2></div><div class="group">
      ${field('defaults', 'Download Options (--flag value, one per line)', { type: 'textarea', value: defVal, attrs: 'placeholder="--quality 1080\n--best-available"' })}
      ${explicitEmptyFields('def', draftDef ? draftDef.ee : config.defaults, ee, !!draftDef)}
      </div></section></div><div>
      <section aria-labelledby="opt-s"><div class="sec"><h2 id="opt-s">Per-Service Options</h2></div><div class="group">
      <div class="fcell"><label for="opt-svc">Service</label><select class="field" id="opt-svc" name="service"><option value="">Choose a service</option>
        ${services.map(t => `<option value="${esc(t)}" ${t === tag ? 'selected' : ''}>${esc(svc(t))}</option>`).join('')}</select></div>
      ${tag ? `${field('svc_options', `${svc(tag)} Download Options`, { type: 'textarea', value: sOptVal })}
        ${explicitEmptyFields('svc', draftSvc[tag] ? draftSvc[tag].ee : cur.options, ee, !!draftSvc[tag])}
        ${field('svc_own', `${svc(tag)} Service Options`, { type: 'textarea', value: sOwnVal })}
        <div class="opt-hints"${hints ? '' : ' hidden'}>${hints}</div>` : '<div class="cell"><span class="quiet">Pick a service to override its flags</span></div>'}
      </div></section></div></form>`);
  }

  function markDirty(target) {
    if (target.form?.id !== 'f-opts' || target.id === 'opt-svc') return;
    if (tag && target.name?.startsWith('svc')) dirtySvc.add(tag), svcRev[tag] = (svcRev[tag] || 0) + 1;
    else defRev++;
    dirty = true;
    snap();
    root.querySelector('[form="f-opts"]').disabled = false;
  }

  root.addEventListener('change', e => {
    if (e.target.id === 'opt-svc') return loadSvc(e.target.value);
    syncExplicitEmpty(e.target);
    markDirty(e.target);
  });
  root.addEventListener('input', e => markDirty(e.target));
  root.addEventListener('submit', e => {
    e.preventDefault();
    const form = e.target, btn = root.querySelector('[form="f-opts"]'), ee = eeSpecs();
    busy(btn, 'Saving', async () => {
      snap();
      const defSent = defRev, svcSent = { ...svcRev };
      let units;
      try {
        const def = draftDef || { text: form.defaults.value, ee: readExplicitEmpty(form, 'def', ee) };
        units = { defaults: mergeOpts(def.text, def.ee, ee) };
        if (dirtySvc.size) {
          const nextMap = {};
          for (const t of dirtySvc) {
            const d = draftSvc[t], prev = config.service_defaults?.[t] || {};
            if (d) nextMap[t] = { ...prev, options: mergeOpts(d.opt, d.ee, ee), service_options: parseOpts(d.own) };
          }
          if (Object.keys(nextMap).length) units.service_defaults = nextMap;
        }
      } catch (err) {
        draw(err.message);
        say(err.message);
        return LATE;
      }
      const saved = await save(config, units).catch(err => err);
      if (!alive) return LATE;
      if (saved instanceof Error) {
        draw(saved.message);
        say(saved.message);
        return LATE;
      }
      config = saved;
      if (S) S.config = saved;
      // What was edited again meanwhile is still to save and stays as typed, the rest drawn from what the save answered, focus where it was
      if (defRev === defSent) draftDef = null;
      for (const t of dirtySvc) if (svcRev[t] === svcSent[t]) dirtySvc.delete(t), delete draftSvc[t];
      dirty = defRev !== defSent || dirtySvc.size > 0;
      const was = root.contains(document.activeElement) ? document.activeElement : null, [from, to] = [was?.selectionStart, was?.selectionEnd];
      draw();
      const again = was?.name && root.querySelector(`#f-opts [name="${was.name}"]`);
      if (again) { again.focus(); if (from != null) again.setSelectionRange?.(from, to); }
      say('Saved');
      return LATE;
    });
  });

  Promise.all([api('/api/ui/config'), S ? null : state().catch(() => null)]).then(([ans]) => {
    config = ans.config;
    if (Array.isArray(ans.dl_options)) dlOpts = ans.dl_options;
    if (alive) draw();
  }, e => alive && paint(root, back + failed('Download Options', 'Can’t Load Options', e.message)));
  return () => { alive = false; };
}
