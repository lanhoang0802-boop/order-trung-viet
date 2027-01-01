// Smart Service Worker for Order Trung Viet
// 1. Same-origin HTML/JS/CSS: Network-First with ETag revalidation (cache: "no-cache")
//    -> Always serves newest deploy on first open (no Ctrl+F5), fast 304 when unchanged, offline fallback!
// 2. Product images (Szwego/Alicdn/wsrv): Cache-First (max 1500 entries) for instant scrolling
// 3. Large data JSONs & version.json: Bypassed so version-check.js controls caching cleanly via ?v=<ver>
const IMG_CACHE = "otv-img-cache-v1";
const PAGE_CACHE = "otv-page-cache-v2";
const MAX_IMG_ENTRIES = 1500;
const CACHE_HOSTS = ["xcimg.szwego.com", "img.alicdn.com", "wsrv.nl"];

self.addEventListener("install", () => self.skipWaiting());

self.addEventListener("activate", (e) => {
  e.waitUntil(
    caches.keys().then((keys) =>
      Promise.all(
        keys
          .filter((k) => k !== IMG_CACHE && k !== PAGE_CACHE)
          .map((k) => caches.delete(k))
      )
    ).then(() => self.clients.claim())
  );
});

async function trimCache(cache, maxEntries) {
  const keys = await cache.keys();
  if (keys.length > maxEntries) {
    const excess = keys.length - maxEntries;
    for (let i = 0; i < excess; i++) {
      await cache.delete(keys[i]);
    }
  }
}

self.addEventListener("fetch", (event) => {
  const req = event.request;
  if (req.method !== "GET") return;

  let url;
  try { url = new URL(req.url); } catch { return; }

  // 1. Same-origin HTML / small JS / CSS -> Network-First with ETag revalidation (no Ctrl+F5!)
  if (url.origin === self.location.origin) {
    const p = url.pathname.toLowerCase();
    // Never intercept version.json, sw.js, or big catalog/offers JSON files
    if (p.endsWith("/sw.js") || p.endsWith(".json")) return;

    const isPageOrScript =
      req.mode === "navigate" ||
      p.endsWith("/") ||
      p.endsWith(".html") ||
      p.endsWith(".js") ||
      p.endsWith(".css");

    if (!isPageOrScript) return;

    event.respondWith(
      fetch(req.url, { cache: "no-cache", credentials: "same-origin", redirect: "follow" })
        .then((resp) => {
          if (resp && resp.redirected) {
            return Response.redirect(resp.url, 302);
          }
          if (resp && resp.ok && resp.type === "basic") {
            const copy = resp.clone();
            caches.open(PAGE_CACHE).then((c) => c.put(req.url, copy)).catch(() => {});
          }
          return resp;
        })
        .catch(() => caches.open(PAGE_CACHE).then((c) => c.match(req.url)))
    );
    return;
  }

  // 2. External product images -> Cache-First (fast scrolling)
  if (!CACHE_HOSTS.some((h) => url.hostname.endsWith(h))) return;

  event.respondWith(
    caches.open(IMG_CACHE).then(async (cache) => {
      const hit = await cache.match(req);
      if (hit) return hit;
      const resp = await fetch(req);
      if (resp && (resp.ok || resp.type === "opaque")) {
        cache.put(req, resp.clone()).then(() => trimCache(cache, MAX_IMG_ENTRIES)).catch(() => {});
      }
      return resp;
    })
  );
});
