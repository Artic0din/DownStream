// DownStream's service worker: shows Web Push notifications. No fetch handler: every request, the API and the page
// included, goes to the network, so nothing signed-in is ever kept in a cache.
self.addEventListener('install', () => self.skipWaiting());
self.addEventListener('activate', e => e.waitUntil(self.clients.claim()));
self.addEventListener('push', e => {
  let msg = {};
  try { msg = e.data?.json() || {}; } catch { /* not JSON: its text is never shown, the fallback is */ }
  const title = typeof msg.title === 'string' && msg.title.trim() || 'DownStream';
  const body = typeof msg.body === 'string' && msg.body.trim() || 'Open the inbox to see what changed.';
  const opts = { body, icon: '/icon-192.png', data: { url: '/#/inbox' }, ...(msg.tag ? { tag: String(msg.tag) } : {}) };
  e.waitUntil(self.registration.showNotification(title, opts));
});
self.addEventListener('notificationclick', e => {
  e.notification.close();
  const url = new URL('/#/inbox', self.location.origin).href;
  e.waitUntil(self.clients.matchAll({ type: 'window', includeUncontrolled: true }).then(wins => {
    const win = wins.find(w => new URL(w.url).origin === self.location.origin);
    if (!win) return self.clients.openWindow(url);
    return win.focus().then(w => (w || win).navigate(url)).catch(() => self.clients.openWindow(url));
  }));
});
