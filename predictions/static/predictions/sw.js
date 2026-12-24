const CACHE_NAME = 'matchday-v7';

self.addEventListener('install', function(event) {
    self.skipWaiting();
});

self.addEventListener('activate', function(event) {
    event.waitUntil(
        caches.keys().then(function(names) {
            return Promise.all(
                names.filter(function(name) { return name !== CACHE_NAME; })
                     .map(function(name) { return caches.delete(name); })
            );
        }).then(function() { return self.clients.claim(); })
    );
});

self.addEventListener('fetch', function(event) {
    // Never cache navigation requests (page loads) -- always go to the
    // network so login/VIP state is always current. Only static assets
    // use cache-first.
    if (event.request.mode === 'navigate') {
        event.respondWith(
            fetch(event.request).catch(function() {
                // Network failed entirely (offline, DNS hiccup, etc).
                // Fall back to whatever cached shell we have, if any,
                // rather than letting the fetch reject uncaught.
                return caches.match(event.request).then(function(cached) {
                    return cached || new Response(
                        '<!doctype html><title>Offline</title>' +
                        '<p style="font-family:sans-serif;padding:2rem;">' +
                        'You appear to be offline. Please check your connection and try again.</p>',
                        { headers: { 'Content-Type': 'text/html' } }
                    );
                });
            })
        );
        return;
    }
    // Only our own versioned files (/static/...?v=<hash>) are cached: a changed
    // file has a new address, so a cached copy can never be out of date. Live
    // scores, the API and everything else always go straight to the network.
    var url = new URL(event.request.url);
    if (event.request.method !== 'GET' || url.origin !== self.location.origin ||
        url.pathname.indexOf('/static/') !== 0 || !url.searchParams.has('v')) return;
    event.respondWith(
        caches.open(CACHE_NAME).then(function(cache) {
            return cache.match(event.request).then(function(cached) {
                return cached || fetch(event.request).then(function(response) {
                    if (response && response.ok) {
                        var copy = response.clone();
                        // Drop older versions of the same file.
                        cache.delete(event.request, { ignoreSearch: true }).then(function() {
                            return cache.put(event.request, copy);
                        });
                    }
                    return response;
                });
            });
        })
    );
});
