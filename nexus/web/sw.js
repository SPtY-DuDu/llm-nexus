/* LLM Nexus PWA Service Worker — offline shell + network-first data */
const CACHE = 'nexus-shell-v1';
const SHELL = [
  '/dashboard',
  '/app/manifest.webmanifest',
  '/app/icon-192.png',
  '/app/icon-512.png'
];

self.addEventListener('install', e => {
  e.waitUntil(caches.open(CACHE).then(c => c.addAll(SHELL)).then(() => self.skipWaiting()));
});

self.addEventListener('activate', e => {
  e.waitUntil(
    caches.keys().then(keys => Promise.all(
      keys.filter(k => k !== CACHE).map(k => caches.delete(k))
    )).then(() => self.clients.claim())
  );
});

self.addEventListener('fetch', e => {
  const url = new URL(e.request.url);
  // Data / API: network only (always fresh)
  if (url.pathname.startsWith('/dashboard/data') ||
      url.pathname.startsWith('/v1/') ||
      url.pathname === '/status' || url.pathname === '/healthz') {
    return fetch(e.request).catch(() => caches.match('/dashboard'));
  }
  // App shell: network first, fall back to cache
  if (e.request.method === 'GET') {
    e.respondWith(
      fetch(e.request).then(res => {
        const copy = res.clone();
        caches.open(CACHE).then(c => c.put(e.request, copy));
        return res;
      }).catch(() => caches.match(e.request) || caches.match('/dashboard'))
    );
  }
});
