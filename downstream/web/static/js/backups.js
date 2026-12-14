// Backups: how often and how many are kept (PUT /api/config), where they are sent (POST /api/backup/offsite, the password,
// then one sent at once to test it), and those saved, each downloaded with the password. Read from GET /api/config, which
// answers without Sonarr: a backup is what puts things right when they broke.
import { LATE, api, banner, busy, day, esc, failed, field, glyph, ic, paint, save, say, size, skeleton, time, values, when, withPassword } from 'app';

const STALE = 'These settings were changed elsewhere since this page was loaded. Reload the page, then make your change again.';
const OFFSITE = ['backup_remote_url', 'backup_remote_user', 'backup_remote_secret', 'backup_remote_bucket', 'backup_remote_region', 'backup_passphrase'];
const SECRETS = ['backup_remote_secret', 'backup_passphrase'];  // saved, never shown: sent only when typed
const head = `<div class="navrow"><a class="back" href="#/settings/maintenance">${ic('back')}Maintenance</a></div><div class="titlebar"><h1 class="large" id="view-h">Backups</h1></div>`;
const sec = (id, title, extra = '') => `<div class="sec"><h2 id="${id}">${title}</h2>${extra}</div>`;
// A number as people read it in a row: label leading, the field and its unit trailing; empty means what placeholder says
const num = (name, label, value, unit, { min = 0, max, placeholder = '' }) => `<div class="cell"><label for="bk-${name}">${label}</label>
  <span class="numin"><input class="field" id="bk-${name}" name="${name}" type="number" inputmode="numeric" min="${min}" max="${max}"
  value="${value || !placeholder ? value : ''}" ${placeholder && `placeholder="${placeholder}"`}><span class="unit">${unit}</span></span></div>`;

export function render(root) {
  let config, saved, alive = true;
  root.innerHTML = `${head}<div class="two"><div>${sec('', 'Automatic')}${skeleton(2)}${sec('', 'Offsite')}${skeleton(3)}</div>
    <div>${sec('', 'Saved')}${skeleton(3)}</div></div><span class="sr" role="status">Loading backups</span>`;
  const C = () => config.settings;

  // Where backups go: the saved place's fields filled, another kind's empty; a secret's field says when one is saved
  function where(kind) {
    const same = kind === C().backup_remote, f = (name, label, o = {}) => field(name, label, { value: same ? C()[name] ?? '' : '', type: o.type,
      attrs: `autocomplete="off" spellcheck="false" autocapitalize="off" ${o.attrs || ''}` });
    const secret = (name, label) => f(name, label, { type: 'password', attrs: same && C()[`${name}_set`] ? 'placeholder="••••••••••"' : '' });
    const url = label => f('backup_remote_url', label, { type: 'url', attrs: 'placeholder="https://"' });
    const fields = kind === 's3' ? `${url('Endpoint')}${f('backup_remote_bucket', 'Bucket')}${f('backup_remote_region', 'Region', { attrs: 'placeholder="us-east-1"' })}
      ${f('backup_remote_user', 'Access Key')}${secret('backup_remote_secret', 'Secret Key')}` : kind ? `${url('Folder URL')}${f('backup_remote_user', 'User')}
      ${secret('backup_remote_secret', 'Password')}` : '';
    return kind ? `${fields}${field('backup_passphrase', 'Passphrase', { type: 'password',
      attrs: `autocomplete="off" ${C().backup_passphrase_set ? 'placeholder="••••••••••"' : ''}` })}` : '';
  }

  function draw() {
    const off = saved.offsite || {}, kind = C().backup_remote;
    const sent = !kind ? '' : !off.at ? '<span class="status">Nothing Sent Yet</span>' : off.ok
      ? `<span class="status ok">${glyph('ok', 'check')}Sent ${when(off.at)}</span>` : `<span class="status bad">${glyph('bad', 'x')}Failed ${when(off.at)}</span>`;
    const failure = kind && off.at && !off.ok ? `<div class="group callout"><div class="inline-err">${ic('alert')}<span>${esc(off.error)}</span></div>
      <button type="button" class="cell go" data-send><span>Send a Backup Now</span><span class="trail">${ic('chev', 'chev')}</span></button></div>` : '';
    const list = saved.saved.map(b => `<div class="cell"><div><div class="t num">${day(b.at)} · ${time(b.at)}</div><div class="s mt bkname">${esc(b.name)}</div></div>
      <span class="trail"><span class="num quiet">${size(b.size)}</span><button type="button" class="btn sm" data-download="${esc(b.name)}"
      aria-label="Download the backup of ${day(b.at)} ${time(b.at)}">Download</button></span></div>`).join('');
    paint(root, `${head}<div data-refused></div><div class="two"><div>
      <form data-auto aria-labelledby="bk-a" novalidate>${sec('bk-a', 'Automatic')}<div class="group">
        ${num('backup_every_days', 'Every', C().backup_every_days, 'days', { max: 30, placeholder: 'Never' })}
        ${num('backup_keep', 'Keep', C().backup_keep, 'backups', { min: 1, max: 365 })}</div>
        <div class="formfoot"><button class="btn primary" disabled>Save</button></div></form>
      <form data-offsite aria-labelledby="bk-o" novalidate>${sec('bk-o', 'Offsite', sent)}${failure}<div class="group"><fieldset class="fcell"><legend>Send To</legend>
        <div class="seg three">${[['', 'Off'], ['webdav', 'WebDAV'], ['s3', 'S3']].map(([v, l]) =>
          `<label><input type="radio" name="backup_remote" value="${v}" ${v === kind ? 'checked' : ''}>${l}</label>`).join('')}</div></fieldset>
        ${where(kind)}</div>
        <div class="formfoot"><button class="btn primary" disabled>${kind ? 'Save and Send' : 'Save'}</button></div></form>
    </div><div>
      <section aria-labelledby="bk-s"><div class="sec"><h2 id="bk-s">Saved <span class="n num">${saved.saved.length}</span></h2></div>
        <div class="group">${list || '<div class="cell"><span class="quiet">No Backups Yet</span></div>'}</div></section>
    </div></div>`);
  }

  const take = answer => [config, saved] = [answer.config, answer.backups];
  async function load() {
    try {
      const answer = await api('/api/ui/config');
      if (answer.backups.error) throw new Error(answer.backups.error);  // the folder unreadable: said, not shown as none
      if (alive) take(answer), draw();
    } catch (e) {
      if (alive) paint(root, failed('Backups', 'Can’t Load Backups', e.message));
    }
  }
  // A refused save, over both forms: the server's words, and Reload when the page is behind; focus goes to it
  function refuse(msg) {
    const slot = root.querySelector('[data-refused]');
    slot.innerHTML = msg ? banner('bad', 'x', 'Not Saved', esc(msg), msg === STALE ? '<button type="button" class="btn sm" data-reload>Reload</button>' : '') : '';
    const d = document.querySelector('dialog[open]'), go = () => alive && slot.querySelector('.callout')?.focus();
    if (msg) d ? d.addEventListener('close', go, { once: true }) : go();
    if (msg) say(msg);
  }

  const offsite = form => {
    const v = values(form);
    return { backup_remote: v.backup_remote, ...Object.fromEntries(OFFSITE.map(k => [k, v[k] ?? ''])) };
  };
  const autoEdited = form => ['backup_every_days', 'backup_keep'].some(k => form[k].value !== String(form[k].defaultValue));
  const offEdited = form => { const v = offsite(form);
    return v.backup_remote !== C().backup_remote || OFFSITE.some(k => v[k] !== (SECRETS.includes(k) ? '' : String(C()[k] ?? ''))); };

  // Where backups go, saved with the password, then one sent; the page read again, as the config's versions moved on
  function send(settings, title, action) {
    withPassword(title, action, async password => {
      const answer = await api('/api/backup/offsite', { password, settings }).catch(e => e);
      if (!alive) return;
      if (answer instanceof Error) {
        if (answer.status !== 400) throw answer;  // 403 marks the password; a check's refusal goes over the page
        return refuse(answer.message);
      }
      const fresh = await api('/api/ui/config').catch(() => null);
      if (fresh && !fresh.backups.error) take(fresh);
      else [config, saved] = [{ ...config, settings: answer.settings }, { ...saved, offsite: answer.sent }];
      if (!alive) return;
      const auto = root.querySelector('form[data-auto]'), typed = ['backup_every_days', 'backup_keep'].map(k => auto[k].value);
      draw();
      const again = root.querySelector('form[data-auto]');  // Every and Keep, edited and not yet saved, stay as typed
      ['backup_every_days', 'backup_keep'].forEach((k, i) => { again[k].value = typed[i]; });
      again.querySelector('.formfoot .btn').disabled = !autoEdited(again);
      say(!settings.backup_remote ? 'Saved' : answer.sent.ok ? 'Saved and sent' : answer.sent.error);
    });
  }

  root.addEventListener('input', e => {
    const form = e.target.form;
    if (!form) return;
    if (e.target.name === 'backup_remote') {
      const kinds = e.target.closest('fieldset');  // the fields after it are the chosen kind's
      while (kinds.nextElementSibling) kinds.nextElementSibling.remove();
      kinds.insertAdjacentHTML('afterend', where(e.target.value));
      form.querySelector('.formfoot .btn').textContent = e.target.value ? 'Save and Send' : 'Save';
    }
    form.querySelector('.formfoot .btn').disabled = !(form.matches('[data-auto]') ? autoEdited(form) : offEdited(form));
  });
  root.addEventListener('submit', e => {
    e.preventDefault();
    const form = e.target, button = form.querySelector('.formfoot .btn');
    if (form.matches('[data-offsite]')) {
      const v = offsite(form);
      return send(v, v.backup_remote ? 'Save and Send a Backup' : 'Save Offsite', v.backup_remote ? 'Save and Send' : 'Save');
    }
    const wrong = form.querySelector(':invalid');  // unfinished, not whole or out of range: never saved as Never or rounded
    if (wrong) return refuse(`${wrong.labels[0].textContent} takes a whole number from ${wrong.min} to ${wrong.max}.`);
    busy(button, 'Saving', async () => {
      const v = values(form);
      try {
        config = await save(config, 'settings', { backup_every_days: Number(v.backup_every_days), backup_keep: Number(v.backup_keep) });
      } catch (error) {
        if (alive) refuse(error.message);
        return LATE;
      }
      if (!alive) return LATE;
      refuse('');
      for (const k of ['backup_every_days', 'backup_keep']) form[k].defaultValue = v[k];  // what was saved, not typed since
      say('Saved');
      return LATE;
    }).then(() => { if (alive) button.disabled = !autoEdited(form); });
  });
  root.addEventListener('click', e => {
    const b = e.target.closest('button');
    if (b?.matches('[data-send]')) send(Object.fromEntries(['backup_remote', ...OFFSITE].map(k => [k, SECRETS.includes(k) ? '' : C()[k] ?? ''])), 'Send a Backup', 'Send');
    if (b?.dataset.download) {
      withPassword('Download Backup', 'Download', async password => {
        const { name, text } = await api('/api/backups/download', { password, name: b.dataset.download });
        const link = Object.assign(document.createElement('a'), { href: URL.createObjectURL(new Blob([text], { type: 'application/yaml' })), download: name });
        link.click();
        setTimeout(() => URL.revokeObjectURL(link.href), 1000);
      });
    }
  });
  load();
  return () => { alive = false; };
}
