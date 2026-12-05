// Settings: the connections to Sonarr and Unshackle and the folders each sees, the account, and backups
import { LATE, api, busy, confirmed, copy, day, esc, failed, field, glyph, ic, save, say, sheet, skeleton } from 'app';

// What Save sends: every field shown, and a key only when typed (the config holds none)
const SHOWN = ['sonarr_url', 'sonarr_downloads', 'unshackle_mode', 'unshackle_url', 'unshackle_command', 'unshackle_downloads',
  'cookies_dir', 'cache_dir', 'unshackle_config_dir', 'downloads'];
const KEYS = ['sonarr_api_key', 'unshackle_api_key'];
const TESTED = { sonarr: ['sonarr_url', 'sonarr_api_key'], unshackle: ['unshackle_mode', 'unshackle_url', 'unshackle_api_key', 'unshackle_command'] };
const MASK = '••••••••••';
const values = form => Object.fromEntries(new FormData(form));
const password = (label = 'Password') => field('password', label, { type: 'password', attrs: 'autocomplete="current-password"' });
const title = '<div class="titlebar"><h1 class="large" id="view-h">Settings</h1></div>';
const sec = (id, name, extra = '') => `<div class="sec"><h2 ${id ? `id="${id}"` : ''}>${name}</h2>${extra}</div>`;
const row = (act, label, trail = '') => `<button class="cell go" type="button" data-act="${act}"><span>${label}</span>
  <span class="trail">${trail}${ic('chev', 'chev')}</span></button>`;
// The fields of one way to run Unshackle, shown only while it is chosen
const MODES = { remote: ['unshackle_url', 'unshackle_api_key', 'unshackle_downloads'], local: ['unshackle_command'] };
const connected = text => `<span class="status ok">${glyph('ok', 'check')}Connected · ${esc(text)}</span>`;

function modes(form) {
  for (const [mode, names] of Object.entries(MODES)) names.forEach(name => { form[name].closest('.fcell').hidden = form.unshackle_mode.value !== mode; });
}

export function render(root) {
  let config, session, alive = true;
  root.innerHTML = `${title}<div class="two"><div>${sec('', 'Sonarr')}${skeleton(3)}${sec('', 'Unshackle')}${skeleton(3)}</div>
    <div>${sec('', 'Account')}${skeleton(2)}</div></div><span class="sr" role="status">Loading settings</span>`;

  const account = () => {
    const key = session.api_key;
    return `${row('password', 'Password', session.password_changed ? `Changed ${day(session.password_changed)}` : '')}
      <div class="cell"><span>API Key</span><span class="trail">${key.set ? `Created ${day(key.created)}` : 'None'}</span></div>${row('key', 'New API Key')}
      ${key.set ? '<button class="cell destructive" type="button" data-act="unkey">Delete API Key</button>' : ''}`;
  };
  async function renew() {
    session = await api('/api/session');
    root.querySelector('[data-account]').innerHTML = account();
  }

  function draw(health) {
    const C = config.settings;
    const put = (name, label, o = {}) => field(name, label, { value: C[name] ?? '', attrs: 'autocomplete="off" spellcheck="false"', ...o });
    const key = name => field(name, 'API Key', { type: 'password', attrs: `autocomplete="off" ${C[`${name}_set`] ? `placeholder="${MASK}"` : ''}` });
    const test = (what, name) => `<div class="cell"><div data-tested>${health[what].ok === false ? `<div class="s bad">${esc(health[what].error)}</div>`
      : '<span class="quiet">Connection</span>'}</div><div class="trail"><button class="btn sm" type="button" data-test="${what}" aria-label="Test ${name}">Test</button></div></div>`;
    const ok = what => health[what].ok ? connected(health[what].version.split('.').slice(0, 3).join('.')) : '';
    root.innerHTML = `${title}<p class="fnote bad" data-err role="alert"></p><form class="settings" novalidate><div class="two"><div>
      <section aria-labelledby="set-sonarr">${sec('set-sonarr', 'Sonarr', ok('sonarr'))}<div class="group">${put('sonarr_url', 'URL', { type: 'url' })}
        ${key('sonarr_api_key')}${put('sonarr_downloads', 'Downloads Folder')}${test('sonarr', 'Sonarr')}</div></section>
      <section aria-labelledby="set-un">${sec('set-un', 'Unshackle', ok('unshackle'))}<div class="group"><fieldset class="fcell"><legend>Runs</legend>
        <div class="seg">${['Remote', 'Local'].map(l => `<label><input type="radio" name="unshackle_mode" value="${l.toLowerCase()}"
          ${C.unshackle_mode === l.toLowerCase() ? 'checked' : ''}>${l}</label>`).join('')}</div></fieldset>
        ${put('unshackle_url', 'URL', { type: 'url' })}${key('unshackle_api_key')}
        ${put('unshackle_downloads', 'Downloads Folder', { attrs: `autocomplete="off" spellcheck="false" placeholder="${esc(C.downloads)}"` })}
        ${put('unshackle_command', 'Command', { attrs: 'autocomplete="off" spellcheck="false" placeholder="unshackle"' })}
        ${put('cookies_dir', 'Cookies Folder')}${put('cache_dir', 'Cache Folder')}${put('unshackle_config_dir', 'Config Folder')}
        ${test('unshackle', 'Unshackle')}</div></section>
      <section aria-labelledby="set-ds">${sec('set-ds', 'DownStream')}<div class="group">${put('downloads', 'Downloads Folder')}</div></section>
    </div><div>
      <section aria-labelledby="set-acct">${sec('set-acct', 'Account')}<div class="group" data-account>${account()}</div></section>
      <section aria-labelledby="set-bk">${sec('set-bk', 'Backup')}<div class="group">${row('backup', 'Download Backup')}${row('restore', 'Restore From Backup')}</div></section>
      <div class="group out"><button type="button" class="cell destructive" data-signout>Sign Out</button></div>
    </div></div><div class="savebar"><button class="btn primary lg" disabled>Save</button></div></form>`;
    modes(root.querySelector('form'));
  }

  async function load() {
    try {
      const [state, me, health] = await Promise.all([api('/api/state'), api('/api/session'), api('/api/status')]);
      [config, session] = [state.config, me];
      if (alive) draw(health);
    } catch (e) {
      if (alive) root.innerHTML = failed('Settings', 'Can’t Load Settings', e.message);
    }
  }

  // Whether the typed values reach Sonarr or Unshackle: the section's heading says so, or the row says why not
  async function test(what, button) {
    const form = button.form, row = button.closest('.cell').querySelector('[data-tested]'), v = values(form);
    row.innerHTML = '<span class="status"><span class="spin" aria-hidden="true"></span>Testing</span>';
    button.setAttribute('aria-disabled', 'true');
    form.querySelector(`#set-${what === 'sonarr' ? 'sonarr' : 'un'} + .status`)?.remove();
    const answer = await api(`/api/${what}/test`, Object.fromEntries(TESTED[what].map(k => [k, v[k] ?? '']))).catch(e => e);
    button.removeAttribute('aria-disabled');
    if (answer instanceof Error) {
      row.innerHTML = `<div class="s bad">${esc(answer.message)}</div>`;
      return say(answer.message);
    }
    row.innerHTML = '<span class="quiet">Connection</span>';
    const text = answer.version ? answer.version.split('.').slice(0, 3).join('.') : `${answer.services} service${answer.services === 1 ? '' : 's'}`;
    button.closest('section').querySelector('.sec').insertAdjacentHTML('beforeend', connected(text));
    say(`Connected · ${text}`);
  }

  function restore() {
    let file = null;
    const d = sheet('Restore From Backup', `<div class="group"><div class="cell"><div data-file>Backup</div>
      <div class="trail"><button class="btn sm" type="button" data-choose>Choose File</button></div></div></div>
      <input type="file" accept=".yaml,.yml,.enc" hidden><div class="group" data-secrets>${password()}</div>`, {
      action: 'Restore',
      submit: async form => {
        try {
          await api('/api/restore', { ...values(form), text: file.text });
        } catch (e) {  // an encrypted backup asks for its passphrase: its field appears, with the server's words
          if (/passphrase/i.test(e.message) && !form.passphrase) {
            form.querySelector('[data-secrets]').insertAdjacentHTML('beforeend', field('passphrase', 'Passphrase', { type: 'password', attrs: 'autocomplete="off"' }));
          }
          throw e;
        }
        await load();
      },
    });
    const input = d.querySelector('[type="file"]'), go = d.querySelector('.bar-h .primary');
    go.setAttribute('aria-disabled', 'true');  // until a file is chosen
    d.querySelector('[data-choose]').addEventListener('click', () => input.click());
    input.addEventListener('change', async () => {
      const picked = input.files[0];
      if (!picked) return;
      file = { text: await picked.text() };
      go.removeAttribute('aria-disabled');
      d.querySelector('[data-file]').innerHTML = `<div>${esc(picked.name)}</div><div class="s">${Math.ceil(picked.size / 1024)} KB</div>`;
    });
  }

  const SHEETS = {
    password: () => sheet('Change Password', `<div class="group">${password('Current Password')}
      ${field('new', 'New Password', { type: 'password', attrs: 'autocomplete="new-password"' })}</div>`, {
      action: 'Save',
      submit: async form => {
        await api('/api/password', { current: form.password.value, new: form.new.value });
        await renew();
      },
    }),
    key: () => sheet('New API Key', `<div class="group">${password()}</div>`, {
      action: 'Create',
      submit: async form => {
        const { key } = await api('/api/api-key/new', values(form));
        await renew();
        const d = sheet('New API Key', `<div class="group">${field('key', 'API Key', { value: key, attrs: 'readonly',
          trail: `<button class="btn sm" type="button" aria-label="Copy API Key">${ic('copy')}Copy</button>` })}</div>`, { action: 'Done', cancel: '' });
        const shown = d.querySelector('[name="key"]');
        shown.nextElementSibling.addEventListener('click', () => copy(key).catch(() => shown.select()));
      },
    }),
    backup: () => sheet('Download Backup', `<div class="group">${password()}</div><div class="stack"><button class="btn primary block lg">Download</button></div>`, {
      submit: async form => {
        const { name, text } = await api('/api/backup', values(form));
        const link = Object.assign(document.createElement('a'), { href: URL.createObjectURL(new Blob([text], { type: 'application/yaml' })), download: name });
        link.click();
        setTimeout(() => URL.revokeObjectURL(link.href), 1000);
      },
    }),
    restore,
  };

  root.addEventListener('click', async e => {
    const button = e.target.closest('button:not([aria-disabled="true"], [aria-busy="true"])');
    if (button?.dataset.test) test(button.dataset.test, button);
    if (SHEETS[button?.dataset.act]) SHEETS[button.dataset.act]();
    if (button?.dataset.act === 'unkey' && await confirmed('Delete the API key?', 'Delete')) {
      busy(button, 'Deleting', () => api('/api/api-key/delete', {}).then(renew).then(() => LATE, error => {  // the account drawn again
        root.querySelector('[data-err]').innerHTML = `${ic('alert')}${esc(error.message)}`;
        say(error.message);
        return LATE;
      }));
    }
  });
  // An edit enables Save, and takes back the last refusal; the mode shows its own fields
  root.addEventListener('input', e => {
    const form = e.target.form;
    if (!form?.matches('.settings')) return;
    form.querySelector('.savebar .btn').disabled = false;
    form.querySelector('#settings-err')?.remove();
    modes(form);
  });
  root.addEventListener('submit', e => {
    e.preventDefault();
    const form = e.target, button = form.querySelector('.savebar .btn');
    busy(button, 'Saving', async () => {
      const v = values(form);
      try {
        config = await save(config, 'settings', Object.fromEntries([...SHOWN, ...KEYS.filter(k => v[k])].map(k => [k, v[k]])));
      } catch (error) {
        form.querySelector('.savebar').insertAdjacentHTML('beforebegin', `<p class="fnote bad" id="settings-err">${ic('alert')}${esc(error.message)}</p>`);
        say(error.message);
        return LATE;
      }
      for (const name of KEYS) {
        if (v[name]) Object.assign(form[name], { value: '', placeholder: MASK });
      }
      say('Saved');
      return LATE;
    }).then(() => { button.disabled = !form.querySelector('#settings-err'); });
  });
  load();
  return () => { alive = false; };
}
