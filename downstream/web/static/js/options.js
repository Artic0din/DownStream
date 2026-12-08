// Download Options (#/settings/options): global defaults and per-service options & service_options.
import { LATE, S, api, busy, esc, failed, field, glyph, ic, paint, save, say, skeleton, state, svc } from 'app';

const back = `<div class="navrow"><a class="back" href="#/settings">${ic('back')}Settings</a></div>`;
const head = (dirty = false) => `${back}<div class="titlebar pg"><h1 class="large" id="view-h" tabindex="-1">Download Options</h1>
  <button class="btn primary" form="f-opts" ${dirty ? '' : 'disabled'}>Save</button></div>`;
const fmtOpts = obj => Object.entries(obj || {}).map(([k, v]) => v === true ? k : `${k} ${v}`).join('\n');
const parseOpts = text => Object.fromEntries(String(text || '').split(/\n/).map(l => l.trim()).filter(Boolean).map(l => {
  const [k, ...rest] = l.split(/\s+/), v = rest.join(' ').trim();
  return k.startsWith('-') ? [k, v === '' ? true : v] : null;
}).filter(Boolean));

export function render(root) {
  let config = null, tag = '', specs = [], profiles = [], alive = true, dirty = false;
  let draftDef = null, draftSvc = {};
  root.innerHTML = `${head()}${skeleton(3)}<span class="sr" role="status">Loading download options</span>`;

  function snap() {
    const f = root.querySelector('#f-opts');
    if (!f) return;
    if (f.defaults) draftDef = f.defaults.value;
    if (tag && f.svc_options && f.svc_own) draftSvc[tag] = { opt: f.svc_options.value, own: f.svc_own.value };
  }

  async function loadSvc(next) {
    snap();
    tag = next;
    specs = [], profiles = [];
    draw();
    if (!tag) return;
    const [sp, pr] = await Promise.all([
      api(`/api/services/${encodeURIComponent(tag)}`).catch(() => []),
      api(`/api/profiles/${encodeURIComponent(tag)}`).catch(() => ({ profiles: [] })),
    ]);
    if (!alive || tag !== next) return;
    snap();
    specs = Array.isArray(sp) ? sp : [];
    profiles = pr.profiles || [];
    draw();
  }

  function draw(err = '') {
    const services = [...new Set([...(S?.services || []), ...Object.keys(config.service_defaults || {})])].sort((a, b) => svc(a).localeCompare(svc(b)));
    const cur = (tag && config.service_defaults?.[tag]) || { options: {}, service_options: {} };
    const hints = [
      specs.length && `Service flags: ${specs.slice(0, 10).map(o => `<code>${esc(o.flag)}</code>`).join(', ')}`,
      profiles.length && `Profiles: ${profiles.map(p => `<code>${esc(p)}</code>`).join(', ')}`,
    ].filter(Boolean).join('<br>');
    const defVal = draftDef ?? fmtOpts(config.defaults);
    const sOptVal = draftSvc[tag]?.opt ?? fmtOpts(cur.options);
    const sOwnVal = draftSvc[tag]?.own ?? fmtOpts(cur.service_options);
    paint(root, `${head(dirty)}${err ? `<div class="group callout" role="alert"><div class="banner">${glyph('bad lg', 'x')}<div><div class="t">Not Saved</div>
      <div class="s">${esc(err)}</div></div><span></span></div></div>` : ''}<form id="f-opts" class="two" novalidate><div>
      <section aria-labelledby="opt-g"><div class="sec"><h2 id="opt-g">Global Defaults</h2></div><div class="group">
      ${field('defaults', 'Download Options (--flag value, one per line)', { type: 'textarea', value: defVal, attrs: 'placeholder="--quality 1080\n--best-available"' })}
      </div></section></div><div>
      <section aria-labelledby="opt-s"><div class="sec"><h2 id="opt-s">Per-Service Options</h2></div><div class="group">
      <div class="fcell"><label for="opt-svc">Service</label><select class="field" id="opt-svc" name="service"><option value="">Choose a service</option>
        ${services.map(t => `<option value="${esc(t)}" ${t === tag ? 'selected' : ''}>${esc(svc(t))}</option>`).join('')}</select></div>
      ${tag ? `${field('svc_options', `${svc(tag)} Download Options`, { type: 'textarea', value: sOptVal })}
        ${field('svc_own', `${svc(tag)} Service Options`, { type: 'textarea', value: sOwnVal })}
        ${hints ? `<div class="opt-hints">${hints}</div>` : ''}` : '<div class="cell"><span class="quiet">Pick a service to override its flags</span></div>'}
      </div></section></div></form>`);
  }

  root.addEventListener('change', e => {
    if (e.target.id === 'opt-svc') loadSvc(e.target.value);
  });
  root.addEventListener('input', e => {
    if (e.target.form?.id === 'f-opts' && e.target.id !== 'opt-svc') {
      dirty = true;
      snap();
      root.querySelector('[form="f-opts"]').disabled = false;
    }
  });
  root.addEventListener('submit', e => {
    e.preventDefault();
    const form = e.target, btn = root.querySelector('[form="f-opts"]');
    busy(btn, 'Saving', async () => {
      snap();
      const units = { defaults: parseOpts(form.defaults.value) };
      if (Object.keys(draftSvc).length) {
        const nextMap = {};
        for (const [t, d] of Object.entries(draftSvc)) {
          const prev = config.service_defaults?.[t] || {};
          nextMap[t] = { ...prev, options: parseOpts(d.opt), service_options: parseOpts(d.own) };
        }
        units.service_defaults = nextMap;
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
      dirty = false, draftDef = null, draftSvc = {};
      draw();
      say('Saved');
      return LATE;
    });
  });

  Promise.all([api('/api/ui/config'), S ? null : state().catch(() => null)]).then(([ans]) => {
    config = ans.config;
    if (alive) draw();
  }, e => alive && paint(root, back + failed('Download Options', 'Can’t Load Options', e.message)));
  return () => { alive = false; };
}
