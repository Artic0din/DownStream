/* First-run set-up: the setup code, a password, Sonarr, Downloader; or a backup restored. Loaded only while unconfigured. */
import { api, busy, day, esc, field, glyph, ic, LATE, say, values } from 'app';
import { chosen, connected } from './forms.js';

const ADDRESS = /^https?:\/\/[^\s/]+(\/\S*)?$/i;  // as the server checks its URLs
const SONARR = ['sonarr_url', 'sonarr_api_key', 'sonarr_downloads'];
const DOWNLOADER = ['downloader_mode', 'downloader_url', 'downloader_api_key', 'downloader_command'];
const BACK = { password: 'code', sonarr: 'password', downloader: 'sonarr', restore: 'code' };
const TITLES = { restore: 'Restore', restored: 'Restored' };

export function setUp(start, { auth, enter, primary, LOGO }) {
  const S = { downloader_mode: start.downloader_mode }, E = {}, tested = {};
  // The server's time zone, or the browser's when the server knows only UTC; that zone's country, else the server's
  const timezone = start.timezone !== 'UTC' ? start.timezone : Intl.DateTimeFormat().resolvedOptions().timeZone;
  const place = { timezone, country: start.zone_countries?.[timezone] || start.country };
  let step = 'code', found = {}, backups = [], file = null, restored = null;
  // Every view and every edit counts: an answer asked for before the latest one is about what is no longer shown
  let changes = 0;
  const unchanged = () => {
    const asked = changes;
    return () => asked === changes;
  };
  const pick = names => Object.fromEntries(names.map(name => [name, S[name] ?? '']));
  const put = (name, label, o = {}) => field(name, label, { value: S[name], err: E[name], ...o });
  const keyField = () => step === 'sonarr' ? 'sonarr_api_key' : S.downloader_mode === 'local' ? 'downloader_command' : 'downloader_api_key';
  const badAddress = name => !ADDRESS.test(S[name].trim());
  // An error that is no field's own (E.backup, E.form): shown under its controls, which it describes
  const note = name => E[name] ? `<p class="fnote bad" id="${name}-err">${ic('alert')}${esc(E[name])}</p>` : '';
  const linked = name => E[name] ? `aria-describedby="${name}-err"` : '';
  const back = `<button class="back" type="button" data-act="back">${ic('back')}Back</button>`;
  const dots = n => `<div class="steps" role="img" aria-label="Step ${n + 1} of 4">${[0, 1, 2, 3].map(i =>
    `<i class="${i === n ? 'on' : ''}"></i>`).join('')}</div>`;
  const okLine = text => `<span class="ok-line">${glyph('ok', 'check')}${esc(text)}</span>`;  // Sonarr's own version string
  const testRow = () => `<div class="frow"><span data-tested>${tested[step] ? okLine(tested[step]) : ''}</span>
    <button class="btn sm" type="button" data-act="test">Test</button></div>`;
  const where = { type: 'url', attrs: 'autocomplete="off" spellcheck="false"' };
  const key = what => ({ type: 'password', note: found[`${what}_api_key_set`] ? 'Found in the environment' : '', attrs: 'autocomplete="off"' });
  const mode = m => `data-mode="${m}" ${S.downloader_mode === m ? '' : 'hidden'}`;
  const choice = (value, title, sub) => `<label class="cell lead"><input class="tick" type="radio" name="backup" value="${esc(value)}"
    ${S.backup === value ? 'checked' : ''} ${linked('backup')}><div><div class="t">${esc(title)}</div><div class="s">${esc(sub)}</div></div><span></span></label>`;
  const outcome = (name, c) => c.ok
    ? `<div class="cell"><span>${name}</span><span class="trail"><span class="status ok">${glyph('ok', 'check')}Connected</span></span></div>`
    : `<div class="cell"><div><div>${name}</div><div class="s bad">${esc(c.error)}</div></div>
      <div class="trail"><span class="status bad">${glyph('bad', 'x')}Not Connected</span></div></div>`;

  const VIEWS = {
    code: () => `${dots(0)}<h1 id="view-h">Set Up DownStream</h1>
      ${put('setup_code', 'Setup Code', { attrs: 'autocomplete="off" autocapitalize="off" spellcheck="false"' })}
      <div class="stack">${primary('Continue')}<button class="btn block lg" type="button" data-act="backups">Restore From Backup</button></div>`,
    password: () => `${back}${dots(1)}<h1 id="view-h">Password</h1>
      ${put('password', 'Password', { type: 'password', attrs: 'autocomplete="new-password"' })}
      ${put('confirm', 'Confirm', { type: 'password', attrs: 'autocomplete="new-password"' })}${primary('Continue')}`,
    sonarr: () => `${back}${dots(2)}<h1 id="view-h">Sonarr</h1>${put('sonarr_url', 'URL', where)}${put('sonarr_api_key', 'API Key', key('sonarr'))}
      ${put('sonarr_downloads', 'Downloads Folder', { attrs: 'autocomplete="off" spellcheck="false"' })}${testRow()}${primary('Continue')}`,
    downloader: () => `${back}${dots(3)}<h1 id="view-h">Downloader</h1><fieldset class="fcell"><legend>Runs</legend><div class="seg">
      ${['Remote', 'Local'].map(l => `<label><input type="radio" name="downloader_mode" value="${l.toLowerCase()}"
        ${S.downloader_mode === l.toLowerCase() ? 'checked' : ''}>${l}</label>`).join('')}</div></fieldset>
      <div class="stack" ${mode('remote')}>${put('downloader_url', 'URL', where)}${put('downloader_api_key', 'API Key', key('downloader'))}</div>
      <div ${mode('local')}>${put('downloader_command', 'Command', { attrs: 'placeholder="downloader" autocomplete="off" spellcheck="false"' })}</div>
      ${testRow()}${note('form')}<button class="btn primary block lg" ${linked('form')}>Finish Setup</button>`,
    restore: () => `${back}<h1 id="view-h">Restore</h1><fieldset><legend class="sec"><h2>${backups.length ? 'Saved Backups' : 'Backup'}</h2></legend>
      <div class="group">${file ? choice('file', file.name, `${Math.ceil(file.size / 1024)} KB`) : ''}${backups.map(b => choice(b.name, day(b.at), b.name)).join('')}
      <button class="cell go" type="button" data-act="file" ${linked('backup')}><span>Choose File</span><span class="trail">${ic('chev', 'chev')}</span></button></div>
      ${note('backup')}</fieldset>
      <input type="file" accept=".yaml,.yml,.enc" hidden>
      ${put('password', 'Password', { type: 'password', note: 'The new password for DownStream', attrs: 'autocomplete="new-password"' })}
      ${S.passphrase === undefined ? '' : put('passphrase', 'Passphrase', { type: 'password', attrs: 'autocomplete="off"' })}${primary('Restore')}`,
    restored: () => `${LOGO}<h1 id="view-h">Restored</h1><div class="group">
      <div class="cell"><span>Series</span><span class="trail num">${restored.series}</span></div>
      ${outcome('Sonarr', restored.sonarr)}${outcome('Downloader', restored.downloader)}</div>${primary('Continue')}`,
  };

  function go(to, errors = {}, at = '') {
    step = to;
    changes++;
    for (const name in E) delete E[name];
    Object.assign(E, errors);
    const control = E.backup ? '[name="backup"]:checked, [data-act="file"]' : E.form ? '.primary' : '';
    auth(TITLES[step] || 'Set Up', VIEWS[step](), { submit, act, input }, at || control);
  }

  // Whether what is typed reaches Sonarr or Downloader; the row says so, or the key's field says why not
  async function test(form) {
    const at = step, url = at === 'sonarr' ? 'sonarr_url' : 'downloader_url';
    if ((at === 'sonarr' || S.downloader_mode === 'remote') && badAddress(url)) {
      go(at, { [url]: 'Enter an address that starts with http:// or https://' });
      return false;
    }
    const row = form.querySelector('[data-tested]'), hold = form.querySelectorAll('[data-act="test"], .primary');
    row.innerHTML = '<span class="status"><span class="spin" aria-hidden="true"></span>Testing</span>';
    hold.forEach(b => b.setAttribute('aria-disabled', 'true'));
    const same = unchanged();
    const answer = await api(`/api/${at}/test`, { setup_code: S.setup_code, ...pick(at === 'sonarr' ? SONARR : DOWNLOADER) }).catch(e => e);
    if (!same()) {  // edited meanwhile: the answer is about values no longer there, and is not a pass
      hold.forEach(b => b.removeAttribute('aria-disabled'));
      return false;
    }
    if (answer instanceof Error) {
      go(at, { [keyField()]: answer.message });
      return false;
    }
    tested[at] = connected(answer);
    row.innerHTML = okLine(tested[at]);
    hold.forEach(b => b.removeAttribute('aria-disabled'));
    say(tested[at]);
    return true;
  }

  function submit(form, button) {
    Object.assign(S, values(form));
    if (step === 'code') {
      return busy(button, 'Checking', async () => {
        const same = unchanged();
        const answer = await api('/api/setup/found', { setup_code: S.setup_code }).catch(e => e);
        if (!same()) return LATE;
        if (answer instanceof Error) return go('code', { setup_code: answer.message });
        found = answer;
        for (const name of ['sonarr_url', 'sonarr_downloads', 'downloader_url', 'downloader_command']) S[name] ??= found[name];
        go('password');
      });
    }
    if (step === 'password') {
      const wrong = S.password.length < 8 ? { password: 'Use at least 8 characters' }
        : S.confirm !== S.password ? { confirm: 'Doesn’t match the password' } : null;
      return wrong ? go('password', wrong) : go('sonarr');
    }
    if (step === 'sonarr') {
      if (!S.sonarr_downloads.trim()) return go('sonarr', { sonarr_downloads: 'Enter the downloads folder as Sonarr sees it' });
      return (tested.sonarr ? Promise.resolve(true) : test(form)).then(ok => ok && go('downloader'));
    }
    if (step === 'downloader') {
      if (S.downloader_mode === 'remote' && badAddress('downloader_url')) {
        return go('downloader', { downloader_url: 'Enter an address that starts with http:// or https://' });
      }
      return busy(button, 'Finishing Setup', async () => {
        const same = unchanged();
        const answer = await api('/api/setup', { setup_code: S.setup_code, password: S.password, ...pick(SONARR), ...pick(DOWNLOADER), ...place })
          .catch(e => e);
        if (!(answer instanceof Error)) return enter();  // set up: the server keeps these values, whatever changed since
        // any part of the set-up can be refused (Sonarr, the folder, the code): an error of the whole form
        return same() ? go('downloader', { form: answer.message }) : LATE;
      });
    }
    if (step === 'restore') {
      if (S.password.length < 8) return go('restore', { password: 'Use at least 8 characters' });
      if (!S.backup) return go('restore', { backup: 'Choose a backup' });
      return busy(button, 'Restoring', async () => {
        const from = S.backup === 'file' ? { text: file.text } : { name: S.backup };
        const same = unchanged();
        const answer = await api('/api/setup/restore', { setup_code: S.setup_code, password: S.password, passphrase: S.passphrase || '', ...from })
          .catch(e => e);
        if (!(answer instanceof Error)) {  // restored: the server has the backup, whatever changed since
          restored = answer;
          return go('restored');
        }
        if (!same()) return LATE;
        // an encrypted backup asks for its passphrase: its field appears, with the server's words
        const asked = /passphrase/i.test(answer.message);
        if (asked) S.passphrase ??= '';
        go('restore', asked ? { passphrase: answer.message } : { backup: answer.message });
      });
    }
    enter();  // Restored: on to the app
  }

  function act(name, button, form) {
    Object.assign(S, values(form));
    if (name === 'back') go(BACK[step]);
    if (name === 'test') test(form);
    if (name === 'file') form.querySelector('[type="file"]').click();
    if (name === 'backups') {
      busy(button, 'Checking', async () => {
        const same = unchanged();
        const answer = await api('/api/setup/backups', { setup_code: S.setup_code }).catch(e => e);
        if (!same()) return LATE;
        if (answer instanceof Error) return go('code', { setup_code: answer.message });
        backups = answer.saved;
        S.backup ??= backups[0]?.name;
        go('restore');
      });
    }
  }

  // An edit takes back a passed test, and makes late any answer still coming about the old values
  async function input(form, target) {
    changes++;
    Object.assign(S, values(form));
    if (target.type === 'file') {
      const read = await chosen(target).catch(e => e);
      if (read instanceof Error) return go('restore', { backup: read.message });
      if (!read) return;
      file = read;
      S.backup = 'file';
      return go('restore', {}, '[value="file"]');
    }
    form.querySelectorAll('[data-mode]').forEach(group => { group.hidden = group.dataset.mode !== S.downloader_mode; });
    tested[step] = null;
    form.querySelector('[data-tested]')?.replaceChildren();
  }

  go('code');
}
