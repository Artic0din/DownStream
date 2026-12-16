import { afterPaint, api, cache, esc, field, say, sheet } from 'app';
export const connected = a => `Connected · ${a.version ? a.version.split('.').slice(0, 3).join('.') : `${a.services} service${a.services === 1 ? '' : 's'}`}`;
export async function chosen(input) {
  const picked = input.files[0];
  if (!picked) return null;
  try {
    return { name: picked.name, size: picked.size, text: await picked.text() };
  } catch {
    throw new Error('This file can’t be read');
  }
}
export function withPassword(title, action, work, before = '') {
  const ask = (value = '', err = '') => {
    const d = sheet(title, `${before}<div class="group">${field('password', 'Password', { type: 'password', value, err,
      attrs: 'autocomplete="current-password"' })}</div><div class="stack"><button class="btn primary block lg">${esc(action)}</button></div>`, {
      submit: async form => {
        const typed = form.password.value;
        try { await work(typed); } catch (e) { if (e.status !== 403) throw e; ask(typed, e.message); }
      } });
    const pw = d.querySelector('[name="password"]'), go = d.querySelector('.primary'), check = () => go.ariaDisabled = !pw.value;
    pw.oninput = check;
    d.addEventListener('close', () => pw.remove(), { once: true });
    check();
    if (err) pw.select();
    return d;
  };
  return ask();
}
export async function copy(text) {
  await navigator.clipboard.writeText(text);
  say('Copied');
}
export function untouched(root) {
  let touched = false;
  for (const type of ['input', 'click', 'submit']) root.addEventListener(type, () => { touched = true; }, { capture: true, once: true });
  return () => !touched && !root.querySelector('form:focus-within');
}
export async function loadConfig(root, show, fail, { ready = true, backups = false } = {}) {
  const last = cache.settings, warm = ready === true && (!backups || !last?.saved.backups.error) && last?.saved, clean = untouched(root);
  if (warm) { show(warm); await afterPaint(); }
  if (!root.isConnected) return;
  try {
    const [saved] = await Promise.all([api('/api/ui/config'), ready]);
    if (!root.isConnected || warm && last !== cache.settings) return;
    if (backups && saved.backups.error) throw new Error(saved.backups.error);
    cache.settings = { ...last, saved };
    if (!warm || clean() && JSON.stringify(warm) !== JSON.stringify(saved)) show(saved);
  } catch (e) {
    if (!root.isConnected) return;
    cache.settings = null;
    if (warm && !clean()) say(e.message);
    else fail(e);
  }
}
