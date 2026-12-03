// Makes the app quick on patchy mobile data:
//  * Files (CSS, JS, fonts, icons) are kept after the first download. Their
//    addresses carry a ?v=<version>, so an update simply uses new addresses.
//  * Picture copies (/img/...) are kept on the phone, so the catalogue shows
//    them instantly next time instead of downloading them again.
//  * A page is requested as soon as a finger touches its link (the page asks
//    for it); when the tap lands a moment later the page is already here.
//  * With no connection at all, a clear "You're offline" page is shown.
// Pages, order data and downloads are never stored: they always come fresh
// from the server.
const STATIC_CACHE = 'b2b-order-app-v5';
const IMAGE_CACHE = 'b2b-pictures-v1';
const IMAGE_CACHE_LIMIT = 1500;
const PREFETCH_TTL = 15000;
const PRECACHE = [
    '/static/fonts/baloo-latin-wght.woff2',
    '/static/icons/app-icon.svg',
    '/static/icons/icon-192.png',
];
// Pages that only show information and are safe to request ahead of a tap.
const PREFETCHABLE = [
    /^\/$/,
    /^\/customers$/,
    /^\/customers\/new$/,
    /^\/customers\/\d+$/,
    /^\/catalog\/\d+$/,
    /^\/orders$/,
    /^\/orders-mobile$/,
    /^\/drafts$/,
    /^\/dashboard-mobile$/,
    /^\/account$/,
    /^\/admin$/,
    /^\/admin\/items$/,
];

self.addEventListener('install', (event) => {
    event.waitUntil(
        caches
            .open(STATIC_CACHE)
            .then((cache) => Promise.all(PRECACHE.map((url) => cache.add(url).catch(() => null))))
    );
    self.skipWaiting();
});

self.addEventListener('activate', (event) => {
    const keep = new Set([STATIC_CACHE, IMAGE_CACHE]);
    event.waitUntil(
        caches
            .keys()
            .then((keys) => Promise.all(keys.filter((key) => !keep.has(key)).map((key) => caches.delete(key))))
            .then(() => self.clients.claim())
    );
});

/* ---- Pages requested ahead of a tap ---- */
const prefetched = new Map(); // address -> { at, response: Promise<Response|null> }

const isPrefetchable = (url) => url.origin === self.location.origin && PREFETCHABLE.some((rule) => rule.test(url.pathname));

const forgetOldPrefetches = () => {
    const now = Date.now();
    prefetched.forEach((entry, key) => {
        if (now - entry.at > PREFETCH_TTL) {
            prefetched.delete(key);
        }
    });
};

const prefetchPage = (address) => {
    let url;
    try {
        url = new URL(address, self.location.origin);
    } catch (error) {
        return Promise.resolve();
    }
    url.hash = '';
    if (!isPrefetchable(url)) {
        return Promise.resolve();
    }
    forgetOldPrefetches();
    const existing = prefetched.get(url.href);
    if (existing) {
        return existing.response;
    }
    const response = fetch(url.href, { credentials: 'same-origin', headers: { 'X-Prefetch': '1' } })
        .then(async (result) => {
            const type = result.headers.get('content-type') || '';
            if (!result.ok || result.status !== 200 || result.redirected || !type.includes('text/html')) {
                return null;
            }
            // Read it completely now, so it is ready the moment the tap lands.
            const body = await result.blob();
            return new Response(body, { status: result.status, statusText: result.statusText, headers: result.headers });
        })
        .catch(() => null);
    prefetched.set(url.href, { at: Date.now(), response });
    return response;
};

const takePrefetched = (address) => {
    const url = new URL(address);
    url.hash = '';
    const entry = prefetched.get(url.href);
    if (!entry) {
        return null;
    }
    prefetched.delete(url.href);
    return Date.now() - entry.at <= PREFETCH_TTL ? entry.response : null;
};

const OFFLINE_PAGE = `<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>No connection</title>
<style>
  body { margin: 0; min-height: 100vh; display: grid; place-items: center; background: #f5f4f2; color: #0a0a0a;
         font: 16px/1.5 system-ui, -apple-system, "Segoe UI", Roboto, sans-serif; }
  main { max-width: 340px; padding: 24px; text-align: center; }
  h1 { margin: 0 0 8px; font-size: 22px; }
  p { margin: 0 0 20px; color: #6d6966; }
  button { height: 46px; padding: 0 22px; border: 0; border-radius: 8px; background: #0a0a0a; color: #fff; font: inherit; font-weight: 600; }
</style></head>
<body><main>
  <h1>You're offline</h1>
  <p>This page needs a connection. Saved carts are kept on this phone. Check your signal, then try again.</p>
  <button type="button" onclick="location.reload()">Try again</button>
</main></body></html>`;

const handleNavigation = async (request, early) => {
    if (early) {
        const ready = await early;
        if (ready) {
            return ready;
        }
    }
    try {
        return await fetch(request);
    } catch (error) {
        return new Response(OFFLINE_PAGE, { status: 503, headers: { 'Content-Type': 'text/html; charset=utf-8' } });
    }
};

/* ---- Picture copies kept on the phone ---- */
let picturesSinceTrim = 0;

const isKeepablePicture = (response) =>
    response &&
    response.ok &&
    response.status === 200 &&
    response.type === 'basic' &&
    !response.redirected && // a picture that has no copy yet is sent as the original: do not keep that
    (response.headers.get('content-type') || '').startsWith('image/');

const trimPictures = async () => {
    const cache = await caches.open(IMAGE_CACHE);
    const keys = await cache.keys();
    const extra = keys.length - IMAGE_CACHE_LIMIT;
    for (let index = 0; index < extra; index += 1) {
        await cache.delete(keys[index]); // oldest first
    }
};

const keepPicture = async (cache, request, response) => {
    await cache.put(request, response);
    picturesSinceTrim += 1;
    if (picturesSinceTrim >= 100) {
        picturesSinceTrim = 0;
        await trimPictures();
    }
};

const pictureFromPhone = async (event) => {
    const cache = await caches.open(IMAGE_CACHE);
    const kept = await cache.match(event.request, { ignoreVary: true });
    if (kept) {
        return kept;
    }
    const response = await fetch(event.request);
    if (isKeepablePicture(response)) {
        event.waitUntil(keepPicture(cache, event.request, response.clone()).catch(() => null));
    }
    return response;
};

let clearedForVersion = null;

const forgetOtherPictureVersions = async (version) => {
    if (!version || clearedForVersion === version) {
        return;
    }
    clearedForVersion = version;
    const cache = await caches.open(IMAGE_CACHE);
    const keys = await cache.keys();
    await Promise.all(
        keys
            .filter((request) => new URL(request.url).searchParams.get('v') !== String(version))
            .map((request) => cache.delete(request))
    );
};

// Fetch pictures the page is about to need (the rest of a category, cards
// further along a row) while the phone is idle, a few at a time.
const warmPictures = async (urls, version) => {
    await forgetOtherPictureVersions(version);
    const cache = await caches.open(IMAGE_CACHE);
    const list = Array.from(new Set(Array.isArray(urls) ? urls : []))
        .map((address) => {
            try {
                return new URL(address, self.location.origin);
            } catch (error) {
                return null;
            }
        })
        .filter((url) => url && url.origin === self.location.origin && url.pathname.startsWith('/img/'))
        .slice(0, 400);
    let next = 0;
    const worker = async () => {
        while (next < list.length) {
            const url = list[next];
            next += 1;
            if (await cache.match(url.href, { ignoreVary: true })) {
                continue;
            }
            try {
                // A picture with no copy yet answers with a redirect: leave it (the
                // server is making the copy) instead of downloading the original.
                const response = await fetch(url.href, { credentials: 'same-origin', redirect: 'manual' });
                if (isKeepablePicture(response)) {
                    await keepPicture(cache, url.href, response);
                }
            } catch (error) {
                // offline or slow: try again next time
            }
        }
    };
    await Promise.all([worker(), worker(), worker()]);
};

self.addEventListener('message', (event) => {
    const data = event.data || {};
    if (data.type === 'prefetch' && typeof data.url === 'string') {
        event.waitUntil(prefetchPage(data.url));
    } else if (data.type === 'warm') {
        event.waitUntil(warmPictures(data.urls, data.version).catch(() => null));
    }
});

self.addEventListener('fetch', (event) => {
    const { request } = event;
    if (request.method !== 'GET') {
        // Something is being saved: pages fetched early may now be out of date.
        prefetched.clear();
        return;
    }
    const url = new URL(request.url);
    if (url.origin !== self.location.origin) {
        return;
    }
    if (request.mode === 'navigate') {
        // Only the app's own pages; downloads (PDFs, CSV files) and sign-out
        // go straight to the server as before.
        const early = takePrefetched(request.url);
        if (early || isPrefetchable(url)) {
            event.respondWith(handleNavigation(request, early));
        }
        return;
    }
    if (url.pathname.startsWith('/img/')) {
        event.respondWith(pictureFromPhone(event));
        return;
    }
    if (!url.pathname.startsWith('/static/')) {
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
                        caches.open(STATIC_CACHE).then(async (cache) => {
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
