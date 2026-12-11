// Habitual service worker (Phase 9 - PWA). Served at /sw.js by
// habitual.service_worker (not a plain static file, so CACHE_VERSION
// below can be baked in at request time - see that route's own comment).
//
// Scope: caches STATIC assets only - css, fonts, art/icons, and the two
// files this worker itself needs (the offline fallback page, and the
// manifest, in case a future install flow fetches it mid-navigation).
// Every HTML page is personalized (see habitual/__init__.py's no-store
// hook) and is NEVER cached here. Non-GET requests (check-in, logout,
// any CSRF-protected POST) and every HTMX request are never intercepted
// at all - they fall straight through to the network untouched.
const CACHE_VERSION = "{{ cache_version }}";
const CACHE_NAME = "habitual-static-" + CACHE_VERSION;

const STATIC_PATH_PREFIXES = ["/static/css/", "/static/fonts/", "/static/art/", "/static/img/", "/static/js/"];
const OFFLINE_URL = "/static/offline.html";
const MANIFEST_URL = "/static/manifest.webmanifest";

function isStaticAsset(url) {
  return STATIC_PATH_PREFIXES.some(function (prefix) {
    return url.pathname.startsWith(prefix);
  });
}

self.addEventListener("install", function (event) {
  event.waitUntil(
    caches.open(CACHE_NAME).then(function (cache) {
      return cache.addAll([OFFLINE_URL, MANIFEST_URL]);
    })
  );
  self.skipWaiting();
});

self.addEventListener("activate", function (event) {
  event.waitUntil(
    caches.keys().then(function (names) {
      return Promise.all(
        names
          .filter(function (name) {
            return name !== CACHE_NAME;
          })
          .map(function (name) {
            return caches.delete(name);
          })
      );
    })
  );
  self.clients.claim();
});

self.addEventListener("fetch", function (event) {
  const request = event.request;

  // Non-GET (check-in, undo, freeze, logout, vouch, any CSRF-protected
  // form) always goes straight to the network - the Cache API can't
  // store a non-GET response anyway, and this must never risk serving a
  // stale result for an action.
  if (request.method !== "GET") return;

  // HTMX partials are personalized/dynamic exactly like a full page load -
  // identified by HTMX's own request header, not by path, so a future
  // HTMX route never needs to be added to some separate exclusion list.
  if (request.headers.get("HX-Request")) return;

  const url = new URL(request.url);

  if (isStaticAsset(url)) {
    event.respondWith(
      caches.open(CACHE_NAME).then(function (cache) {
        return cache.match(request).then(function (cached) {
          if (cached) return cached;
          return fetch(request).then(function (response) {
            if (response.ok) cache.put(request, response.clone());
            return response;
          });
        });
      })
    );
    return;
  }

  // A real page load - never served from cache (see the module comment
  // above); if the network is genuinely unreachable, fall back to the
  // small offline page instead of the browser's own error screen.
  if (request.mode === "navigate") {
    event.respondWith(
      fetch(request).catch(function () {
        return caches.match(OFFLINE_URL);
      })
    );
  }
});
