// Retired: a browser that installed the old app's push worker removes it, and its notifications stop
self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", e => e.waitUntil(self.registration.unregister()));
