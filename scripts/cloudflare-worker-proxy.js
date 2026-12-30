/**
 * Cloudflare Worker Proxy for Live Taobao DataHub / 1688 / Poizon Search (with 24h Edge Cache)
 *
 * Verified with RapidAPI "Taobao DataHub" ($0.00/mo Basic plan - 100 req/month):
 *   x-rapidapi-host: taobao-datahub.p.rapidapi.com
 *   Endpoint: GET /item_search?q=<cn_query>&page=1&pageSize=20&sort=salesDesc
 *
 * 24-hour Edge Caching ensures repeated searches like "Starbucks cup trending"
 * only consume 1 RapidAPI credit across ALL visitors!
 *
 * Setup (2 minutes):
 * 1. Go to https://dash.cloudflare.com -> Workers & Pages -> Create Worker.
 * 2. Paste this file and click Deploy.
 * 3. Worker Settings -> Variables & Secrets -> Add Secret:
 *      RAPIDAPI_KEY = <your RapidAPI key>
 * 4. Copy your Worker URL into tim-hang-chinh-hang.html -> Cách 3.
 */

const ALLOWED_ORIGINS = [
  "https://lanhoang0802-boop.github.io",
  "http://localhost:8765",
  "http://localhost:8766",
  "http://localhost:8767",
  "http://127.0.0.1:8765"
];

function corsHeaders(origin) {
  const allow = ALLOWED_ORIGINS.includes(origin) ? origin : "*";
  return {
    "Access-Control-Allow-Origin": allow,
    "Access-Control-Allow-Methods": "GET, OPTIONS",
    "Access-Control-Allow-Headers": "Content-Type",
    "Content-Type": "application/json; charset=utf-8"
  };
}

function normalizeUrl(u) {
  if (!u) return "";
  return u.startsWith("//") ? "https:" + u : u;
}

export default {
  async fetch(request, env, ctx) {
    const origin = request.headers.get("Origin") || "*";
    if (request.method === "OPTIONS") {
      return new Response(null, { status: 204, headers: corsHeaders(origin) });
    }

    const url = new URL(request.url);
    const platform = (url.searchParams.get("platform") || "taobao").toLowerCase();
    const q = (url.searchParams.get("q") || "").trim();
    const sort = (url.searchParams.get("sort") || "salesDesc").trim();
    if (!q) {
      return new Response(JSON.stringify({ error: "Missing ?q= query parameter" }), {
        status: 400,
        headers: corsHeaders(origin)
      });
    }

    // 1. Check 24h Cloudflare Edge Cache first (saves RapidAPI Free Tier credits!)
    const cache = caches.default;
    const cacheKey = new Request(url.toString(), { method: "GET" });
    const cached = await cache.match(cacheKey);
    if (cached) {
      const hitHeaders = new Headers(cached.headers);
      hitHeaders.set("X-Cache-Status", "HIT");
      Object.entries(corsHeaders(origin)).forEach(([k, v]) => hitHeaders.set(k, v));
      return new Response(cached.body, { status: cached.status, headers: hitHeaders });
    }

    if (!env.RAPIDAPI_KEY) {
      return new Response(
        JSON.stringify({
          error: "RAPIDAPI_KEY secret is not configured in Cloudflare Worker Settings."
        }),
        { status: 500, headers: corsHeaders(origin) }
      );
    }

    // 2. Route to verified RapidAPI host
    let targetUrl = "";
    let apiHost = "";
    if (platform === "poizon") {
      apiHost = env.RAPIDAPI_POIZON_HOST || "open-poizon-api.p.rapidapi.com";
      targetUrl = `https://${apiHost}/search?keyword=${encodeURIComponent(q)}&page=1`;
    } else if (platform === "1688") {
      apiHost = env.RAPIDAPI_1688_HOST || "1688-datahub.p.rapidapi.com";
      targetUrl = `https://${apiHost}/item_search?q=${encodeURIComponent(q)}&page=1&pageSize=20`;
    } else {
      // Verified working: Taobao DataHub ($0/mo Basic plan)
      apiHost = env.RAPIDAPI_TAOBAO_HOST || "taobao-datahub.p.rapidapi.com";
      targetUrl = `https://${apiHost}/item_search?q=${encodeURIComponent(q)}&page=1&pageSize=20&sort=${encodeURIComponent(sort)}`;
    }

    try {
      const upstream = await fetch(targetUrl, {
        headers: {
          "x-rapidapi-key": env.RAPIDAPI_KEY,
          "x-rapidapi-host": apiHost
        }
      });
      const raw = await upstream.json();

      const list = raw?.result?.resultList || raw?.items || raw?.data?.list || raw?.data || [];
      const items = (Array.isArray(list) ? list : []).slice(0, 20).map((row, idx) => {
        const it = row.item || row;
        const seller = row.seller || {};
        const sku = it?.sku?.def || {};
        const listPrice = parseFloat(sku.price || it.price || 0) || null;
        const promoPrice = parseFloat(sku.promotionPrice || it.promotionPrice || 0) || null;
        return {
          id: String(it.itemId || it.num_iid || it.spuId || `${platform}-${idx}`),
          platform: (seller.storeType || platform).toUpperCase(),
          store: seller.storeTitle || platform.toUpperCase(),
          title: it.title || it.name || "",
          image: normalizeUrl(it.image || it.pic_url || it.logoUrl || ""),
          price_rmb: promoPrice || listPrice,
          list_price_rmb: listPrice,
          sales: it.sales || "",
          link: normalizeUrl(it.itemUrl || it.detail_url || "")
        };
      });

      const body = JSON.stringify({
        platform,
        query: q,
        total: raw?.result?.base?.totalResults || items.length,
        count: items.length,
        items
      });

      const response = new Response(body, {
        status: 200,
        headers: {
          ...corsHeaders(origin),
          "Cache-Control": "public, max-age=86400",
          "X-Cache-Status": "MISS"
        }
      });

      ctx.waitUntil(cache.put(cacheKey, response.clone()));
      return response;
    } catch (err) {
      return new Response(JSON.stringify({ error: "Upstream API error", detail: String(err) }), {
        status: 502,
        headers: corsHeaders(origin)
      });
    }
  }
};
