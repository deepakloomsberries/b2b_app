// Caches static assets (CSS, JS, fonts, icons) so the app shell loads fast on
// patchy mobile data. Only /static/ GET requests are cached: pages, JSON APIs
// (notifications, order items) and file downloads always go to the network so
// they can never be served stale.
const CACHE_NAME = 'b2b-order-app-v3';
const PRECACHE = [
    '/static/fonts/inter-latin-wght.woff2',
    '/static/icons/app-icon.svg',
    '/static/icons/icon-192.png',
];

self.addEventListener('install', (event) => {
    event.waitUntil(
        caches
            .open(CACHE_NAME)
            .then((cache) => Promise.all(PRECACHE.map((url) => cache.add(url).catch(() => null))))
    );
    self.skipWaiting();
});

self.addEventListener('activate', (event) => {
    event.waitUntil(
        caches
            .keys()
            .then((keys) => Promise.all(keys.filter((key) => key !== CACHE_NAME).map((key) => caches.delete(key))))
    );
    self.clients.claim();
});

self.addEventListener('fetch', (event) => {
    const { request } = event;
    if (request.method !== 'GET') {
        return;
    }
    const url = new URL(request.url);
    if (url.origin !== self.location.origin || !url.pathname.startsWith('/static/')) {
        return;
    }
    // Static URLs carry a ?v=<mtime> version, so a cached copy is always the
    // right one for that URL; a deploy changes the URL instead.
    event.respondWith(
        caches.match(request).then(
            (cached) =>
                cached ||
                fetch(request).then((response) => {
                    if (response.ok && response.type === 'basic') {
                        const copy = response.clone();
                        caches.open(CACHE_NAME).then(async (cache) => {
                            await cache.put(request, copy);
                            // Drop older versions of the same file left by previous deploys.
                            const keys = await cache.keys();
                            keys.forEach((key) => {
                                const keyUrl = new URL(key.url);
                                if (keyUrl.pathname === url.pathname && keyUrl.search !== url.search) {
                                    cache.delete(key);
                                }
                            });
                        });
                    }
                    return response;
                })
        )
    );
});
