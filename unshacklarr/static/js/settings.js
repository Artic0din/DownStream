// Settings: the connections to Sonarr and Unshackle and the folders each sees, the account, and backups
import { LATE, api, busy, chosen, confirmed, copy, day, esc, failed, field, glyph, goRow, ic, paint, save, say, sheet, skeleton, values } from 'app';

const KEYS = ['sonarr_api_key', 'unshackle_api_key'];  // saved, never shown: sent only when typed
const TESTED = { sonarr: ['sonarr_url', 'sonarr_api_key'], unshackle: ['unshackle_mode', 'unshackle_url', 'unshackle_api_key', 'unshackle_command'] };
const MASK = '••••••••••';
const LANGUAGES = new Intl.DisplayNames(['en'], { type: 'language' });
// A language code's English name ("orig": the series' own); a code the browser doesn't know, as written
const language = code => { try { return code === 'orig' ? 'Original' : LANGUAGES.of(code); } catch { return code; } };
const password = (label = 'Password') => field('password', label, { type: 'password', attrs: 'autocomplete="current-password"' });
const title = '<div class="titlebar"><h1 class="large" id="view-h" tabindex="-1">Settings</h1></div>';
const sec = (id, name, extra = '') => `<div class="sec"><h2 ${id ? `id="${id}"` : ''}>${name}</h2>${extra}</div>`;
const row = (act, label, trail = '') => `<button class="cell go" type="button" data-act="${act}"><span>${label}</span>
  <span class="trail">${trail}${ic('chev', 'chev')}</span></button>`;
// The fields of one way to run Unshackle, shown and saved only while it is chosen
const MODES = { remote: ['unshackle_url', 'unshackle_api_key', 'unshackle_downloads'], local: ['unshackle_command'] };
const connected = text => `<span class="status ok">${glyph('ok', 'check')}Connected · ${esc(text)}</span>`;
// What a connection answered: its version, or else (Unshackle) how many services it has
const about = a => a.version ? a.version.split('.').slice(0, 3).join('.') : `${a.services} service${a.services === 1 ? '' : 's'}`;

function modes(form) {
  for (const [mode, names] of Object.entries(MODES)) names.forEach(name => { form[name].closest('.fcell').hidden = form.unshackle_mode.value !== mode; });
}

// What Save sends: each field that differs from the config the server last answered, of the chosen mode only, and a key when typed
function edits(form, C) {
  const v = values(form), hidden = MODES[v.unshackle_mode === 'local' ? 'remote' : 'local'];
  return Object.fromEntries(Object.entries(v).filter(([k, x]) => !hidden.includes(k) && (KEYS.includes(k) ? x : x !== String(C[k] ?? ''))));
}

// A sheet's action stays off until each password in it is typed, and what else it needs: every refused try counts toward the lockout
function needs(d, ready = () => true) {
  const form = d.querySelector('form'), go = form.querySelector('.primary');
  const check = () => go.setAttribute('aria-disabled', String(!ready() || [...form.querySelectorAll('[type="password"]')].some(f => !f.value)));
  form.addEventListener('input', check);
  check();
  return check;
}

export function render(root) {
  let config, session, alive = true;
  root.innerHTML = `${title}<div class="two"><div>${sec('', 'Sonarr')}${skeleton(3)}${sec('', 'Unshackle')}${skeleton(3)}</div>
    <div>${sec('', 'Account')}${skeleton(2)}</div></div><span class="sr" role="status">Loading settings</span>`;
  // A failure under the heading, in the server's words: an alert, so it is heard
  const oops = error => { root.querySelector('[data-err]').innerHTML = `${ic('alert')}${esc(error.message)}`; };

  const account = () => {
    const key = session.api_key;
    return `${row('password', 'Password', session.password_changed ? `Changed ${day(session.password_changed)}` : '')}
      <div class="cell"><span>API Key</span><span class="trail">${key.set ? `Created ${day(key.created)}` : 'None'}</span></div>${row('key', 'New API Key')}
      ${key.set ? '<button class="cell destructive" type="button" data-act="unkey">Delete API Key</button>' : ''}
      <button class="cell destructive" type="button" data-act="others">Sign Out Other Devices</button>`;
  };
  // The account read again after a change and drawn afresh; focus stays on its row, or goes to the heading when the row went
  async function renew() {
    const me = await api('/api/session').catch(e => e);
    if (!alive) return;
    if (me instanceof Error) return oops(me);
    root.querySelector('[data-err]').replaceChildren();  // read again: what went wrong before is over
    session = me;
    const group = root.querySelector('[data-account]'), on = group.contains(document.activeElement) && document.activeElement.dataset.act;
    group.innerHTML = account();
    if (on) (group.querySelector(`[data-act="${on}"]`) || root.querySelector('h1')).focus();
  }

  function draw(health) {
    const C = config.settings;
    // of: the section, which names a field whose label another section repeats
    const put = (name, label, { of = '', attrs = '', ...o } = {}) => field(name, label,
      { value: C[name] ?? '', attrs: `autocomplete="off" spellcheck="false" ${of ? `aria-label="${of} ${label}"` : ''} ${attrs}`, ...o });
    const key = (name, of) => put(name, 'API Key', { of, type: 'password', attrs: C[`${name}_set`] ? `placeholder="${MASK}"` : '' });
    const test = (what, name) => `<div class="cell"><div data-tested>${health[what].ok === false ? `<div class="s bad">${esc(health[what].error)}</div>`
      : '<span class="quiet">Connection</span>'}</div><div class="trail"><button class="btn sm" type="button" data-test="${what}" aria-label="Test ${name}">Test</button></div></div>`;
    const ok = what => health[what].ok ? connected(about(health[what])) : '';
    paint(root, `${title}<p class="fnote bad" data-err role="alert"></p><form class="settings" novalidate><div class="two"><div>
      <section aria-labelledby="set-sonarr">${sec('set-sonarr', 'Sonarr', ok('sonarr'))}<div class="group">${put('sonarr_url', 'URL', { type: 'url', of: 'Sonarr' })}
        ${key('sonarr_api_key', 'Sonarr')}${put('sonarr_downloads', 'Downloads Folder', { of: 'Sonarr' })}${test('sonarr', 'Sonarr')}</div></section>
      <section aria-labelledby="set-unshackle">${sec('set-unshackle', 'Unshackle', ok('unshackle'))}<div class="group"><fieldset class="fcell"><legend>Runs</legend>
        <div class="seg">${['Remote', 'Local'].map(l => `<label><input type="radio" name="unshackle_mode" value="${l.toLowerCase()}"
          ${C.unshackle_mode === l.toLowerCase() ? 'checked' : ''}>${l}</label>`).join('')}</div></fieldset>
        ${put('unshackle_url', 'URL', { type: 'url', of: 'Unshackle' })}${key('unshackle_api_key', 'Unshackle')}
        ${put('unshackle_downloads', 'Downloads Folder', { of: 'Unshackle', attrs: `placeholder="${esc(C.downloads)}"` })}
        ${put('unshackle_command', 'Command', { attrs: 'placeholder="unshackle"' })}
        ${put('cookies_dir', 'Cookies Folder')}${put('cache_dir', 'Cache Folder')}${put('unshackle_config_dir', 'Config Folder')}
        ${test('unshackle', 'Unshackle')}${goRow('#/settings/unshackle', 'Tools and Log')}</div></section>
      <section aria-labelledby="set-ds">${sec('set-ds', 'DownStream')}<div class="group">${put('downloads', 'Downloads Folder', { of: 'DownStream' })}</div></section>
      <section aria-labelledby="set-dl">${sec('set-dl', 'Downloading')}<div class="group">
        ${goRow('#/settings/quality', 'Quality', `<span class="ell">${esc(C.quality_ladder && C.quality_ladder !== 'off' ? C.quality_ladder : 'Off')}</span>`)}
        ${goRow('#/settings/audio', 'Audio', `<span class="ell">${esc(String(C.audio_accept || '').split(/[,\s]+/).filter(Boolean).map(language).join(', '))}</span>`)}</div></section>
    </div><div>
      <section aria-labelledby="set-acct">${sec('set-acct', 'Account')}<div class="group" data-account>${account()}</div></section>
      <section aria-labelledby="set-bk">${sec('set-bk', 'Backup')}<div class="group">${row('backup', 'Download Backup')}${row('restore', 'Restore From Backup')}
        ${goRow('#/settings/backups', 'Automatic Backups', C.backup_every_days ? `Every ${C.backup_every_days} ${C.backup_every_days === 1 ? 'Day' : 'Days'}` : 'Off')}</div></section>
      <div class="group out"><button type="button" class="cell destructive" data-signout>Sign Out</button></div>
    </div></div><div class="savebar"><button class="btn primary lg" disabled>Save</button></div></form>`);
    modes(root.querySelector('form'));
  }

  // The saved config, not /api/state: that one asks Sonarr, and Settings is where a wrong Sonarr address is put right
  async function load() {
    try {
      const [saved, me, health] = await Promise.all([api('/api/config'), api('/api/session'), api('/api/status')]);
      [config, session] = [saved.config, me];
      if (alive) draw(health);
    } catch (e) {
      if (alive) paint(root, failed('Settings', 'Can’t Load Settings', e.message));
    }
  }

  // A test's result goes with an edit of what it tested: the heading's Connected, and the row's answer
  function untested(what) {
    root.querySelector(`#set-${what} + .status`)?.remove();
    root.querySelector(`[data-test="${what}"]`).closest('.cell').querySelector('[data-tested]').innerHTML = '<span class="quiet">Connection</span>';
  }

  // Whether the typed values reach Sonarr or Unshackle: the section's heading says so, or the row says why not
  async function test(what, button) {
    const form = button.form, row = button.closest('.cell').querySelector('[data-tested]'), v = values(form);
    untested(what);
    row.innerHTML = '<span class="status"><span class="spin" aria-hidden="true"></span>Testing</span>';
    button.setAttribute('aria-disabled', 'true');
    const answer = await api(`/api/${what}/test`, Object.fromEntries(TESTED[what].map(k => [k, v[k] ?? '']))).catch(e => e);
    if (!alive) return;  // left meanwhile: nothing is said on the screen now shown
    button.removeAttribute('aria-disabled');
    if (TESTED[what].some(k => values(form)[k] !== v[k])) return;  // edited meanwhile: the answer is about values no longer there
    if (answer instanceof Error) {
      row.innerHTML = `<div class="s bad">${esc(answer.message)}</div>`;
      return say(answer.message);
    }
    row.innerHTML = '<span class="quiet">Connection</span>';
    form.querySelector(`#set-${what}`).insertAdjacentHTML('afterend', connected(about(answer)));
    say(`Connected · ${about(answer)}`);
  }

  // The form as the server answered it, but for what was edited while it answered: that is still to save
  function drawn(form, asked) {
    const C = config.settings, now = values(form);
    for (const name in asked) {
      if (now[name] === asked[name]) form[name].value = KEYS.includes(name) ? '' : C[name] ?? '';
    }
    for (const name of KEYS) form[name].placeholder = C[`${name}_set`] ? MASK : '';
    form.unshackle_downloads.placeholder = C.downloads ?? '';
    modes(form);
  }

  function restore() {
    let file = null, check, picks = 0;
    const d = sheet('Restore From Backup', `<input type="file" accept=".yaml,.yml,.enc" hidden><div class="group"><div class="cell"><div data-file>Backup</div>
      <div class="trail"><button class="btn sm" type="button" data-choose>Choose File</button></div></div></div>
      <div class="group" data-secrets>${password()}</div>`, {
      action: 'Restore',
      submit: async form => {
        try {
          await api('/api/restore', { ...values(form), text: file.text });
        } catch (e) {  // an encrypted backup asks for its passphrase: its field appears, with the server's words
          if (/passphrase/i.test(e.message) && !form.passphrase) {
            form.querySelector('[data-secrets]').insertAdjacentHTML('beforeend', field('passphrase', 'Passphrase', { type: 'password', attrs: 'autocomplete="off"' }));
            check();
          }
          throw e;
        }
        say('Backup restored');
        await load();
      },
    });
    const input = d.querySelector('[type="file"]');
    check = needs(d, () => file);
    d.querySelector('[data-choose]').addEventListener('click', () => input.click());
    input.addEventListener('change', async () => {  // another file starts afresh: no refusal or passphrase of the last
      const picked = input.files[0], mine = ++picks, reading = chosen(input).catch(e => e);
      input.value = '';  // taken: the same file chosen again, fixed on disk meanwhile, is read again
      const read = await reading;
      if (!read || mine !== picks) return;  // a read that ends after another file was chosen is not that file
      d.querySelector('#sheet-err')?.remove();
      d.querySelector('[name="passphrase"]')?.closest('.fcell').remove();
      file = read instanceof Error ? null : read;
      d.querySelector('[data-file]').innerHTML = `<div>${esc(picked.name)}</div>${file
        ? `<div class="s">${Math.ceil(file.size / 1024)} KB</div>` : `<div class="s bad">${esc(read.message)}</div>`}`;
      if (!file) say(read.message);
      check();
    });
  }

  // A sheet that changes the account: its action waits for the passwords, and the account is read again once it closes
  function change(heading, body, o) {
    let changed = false;
    const d = sheet(heading, body, { ...o, submit: async form => { await o.submit(form); changed = true; } });
    needs(d);
    d.addEventListener('close', () => changed && renew(), { once: true });
  }

  const SHEETS = {
    password: () => change('Change Password', `<div class="group">${password('Current Password')}
      ${field('new', 'New Password', { type: 'password', attrs: 'autocomplete="new-password"' })}</div>`, {
      action: 'Save',
      submit: async form => {
        await api('/api/password', { current: form.password.value, new: form.new.value });
        say('Password changed');
      },
    }),
    key: () => change('New API Key', `<div class="group">${password()}</div>`, {
      action: 'Create',
      submit: async form => {  // the key, shown once, before anything else is asked
        const { key } = await api('/api/api-key/new', values(form));
        const d = sheet('New API Key', `<div class="group">${field('key', 'API Key', { value: key, attrs: 'readonly',
          trail: `<button class="btn sm" type="button" aria-label="Copy API Key">${ic('copy')}Copy</button>` })}</div>`, { action: 'Done', cancel: '' });
        const shown = d.querySelector('[name="key"]');
        shown.nextElementSibling.addEventListener('click', () => copy(key).catch(() => shown.select()));
      },
    }),
    backup: () => needs(sheet('Download Backup', `<div class="group">${password()}</div><div class="stack"><button class="btn primary block lg">Download</button></div>`, {
      submit: async form => {
        const { name, text } = await api('/api/backup', values(form));
        const link = Object.assign(document.createElement('a'), { href: URL.createObjectURL(new Blob([text], { type: 'application/yaml' })), download: name });
        link.click();
        setTimeout(() => URL.revokeObjectURL(link.href), 1000);
      },
    })),
    restore,
  };

  root.addEventListener('click', async e => {
    const button = e.target.closest('button');
    if (button?.dataset.test) test(button.dataset.test, button);
    if (SHEETS[button?.dataset.act]) SHEETS[button.dataset.act]();
    if (button?.dataset.act === 'unkey' && await confirmed('Delete the API key?', 'Delete')) {
      busy(button, 'Deleting', async () => {
        try {
          await api('/api/api-key/delete', {});
        } catch (error) {
          oops(error);
          return LATE;
        }
        say('API key deleted');
        await renew();
        return LATE;
      });
    }
    if (button?.dataset.act === 'others' && await confirmed('Sign Out Other Devices?', 'Sign Out', 'Every other browser signed in to DownStream has to sign in again.')) {
      busy(button, 'Signing Out', async () => {
        try {
          await api('/api/logout-others', {});
        } catch (error) {
          oops(error);
          return LATE;
        }
        if (alive) say('Other devices signed out');  // left meanwhile: nothing is said on the screen now shown
        return LATE;
      });
    }
  });
  // An edit takes back the last refusal and the test of what it changed; Save is on while the form differs from what is saved
  root.addEventListener('input', e => {
    const form = e.target.form;
    if (!form?.matches('.settings')) return;
    form.querySelector('.savebar .btn').disabled = !Object.keys(edits(form, config.settings)).length;
    form.querySelector('#settings-err')?.remove();
    for (const what in TESTED) {
      if (TESTED[what].includes(e.target.name)) untested(what);
    }
    modes(form);
  });
  root.addEventListener('submit', e => {
    e.preventDefault();
    const form = e.target, button = form.querySelector('.savebar .btn');
    busy(button, 'Saving', async () => {
      const asked = values(form);
      try {
        config = await save(config, 'settings', edits(form, config.settings));
      } catch (error) {
        form.querySelector('#settings-err')?.remove();
        form.querySelector('.savebar').insertAdjacentHTML('beforebegin', `<p class="fnote bad" id="settings-err">${ic('alert')}${esc(error.message)}</p>`);
        if (alive) say(error.message);  // left meanwhile: nothing is said on the screen now shown
        return LATE;
      }
      drawn(form, asked);
      if (alive) say('Saved');
      return LATE;
    }).then(() => { button.disabled = !Object.keys(edits(form, config.settings)).length; });
  });
  load();
  return () => { alive = false; };
}
