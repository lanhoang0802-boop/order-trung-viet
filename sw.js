// Lightweight Service Worker for persistent product image caching (max ~500 images)
const IMG_CACHE = "otv-img-cache-v1";
const MAX_ENTRIES = 500;
const CACHE_HOSTS = ["xcimg.szwego.com", "img.alicdn.com", "wsrv.nl"];

self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", (e) => {
  e.waitUntil(
    caches.keys().then((keys) =>
      Promise.all(keys.filter((k) => k !== IMG_CACHE).map((k) => caches.delete(k)))
    ).then(() => self.clients.claim())
  );
});

async function trimCache(cache) {
  const keys = await cache.keys();
  if (keys.length > MAX_ENTRIES) {
    const excess = keys.length - MAX_ENTRIES;
    for (let i = 0; i < excess; i++) {
      await cache.delete(keys[i]);
    }
  }
}

self.addEventListener("fetch", (event) => {
  if (event.request.method !== "GET") return;
  let url;
  try { url = new URL(event.request.url); } catch { return; }
  if (!CACHE_HOSTS.some((h) => url.hostname.endsWith(h))) return;

  event.respondWith(
    caches.open(IMG_CACHE).then(async (cache) => {
      const hit = await cache.match(event.request);
      if (hit) return hit;
      try {
        const resp = await fetch(event.request);
        if (resp && (resp.ok || resp.type === "opaque")) {
          cache.put(event.request, resp.clone()).then(() => trimCache(cache)).catch(() => {});
        }
        return resp;
      } catch (err) {
        throw err;
      }
    })
  );
});
