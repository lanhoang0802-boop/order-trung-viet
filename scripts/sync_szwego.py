"""Incremental Szwego Catalog Indexer (Option A).

Rules:
- Fetch up to 10 days back OR 300 newest items per shop link.
- Cap total index at 1,800 items across all 6 links, sorted newest first.
- Stop paging immediately when an item ID already exists in assets/catalog-index.json.
"""
import json
import os
import time
import urllib.request
from datetime import datetime, timedelta, timezone

INDEX_PATH = os.path.join(os.path.dirname(__file__), "..", "assets", "catalog-index.json")
MAX_DAYS = 10
MAX_PER_SHOP = 300
MAX_TOTAL = 1800


def load_index():
    with open(INDEX_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


def fetch_shop_items(shop_id: str, cookie: str, known_ids: set, cutoff_ms: int):
    """Fetch newest items for one Szwego shop using a valid session cookie."""
    collected = []
    page = 1
    while len(collected) < MAX_PER_SHOP:
        url = (
            f"https://www.szwego.com/album/personal/all"
            f"?&albumId={shop_id}&searchValue=&pageIndex={page}"
        )
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
                "Referer": f"https://www.szwego.com/static/index.html#/shop_detail/{shop_id}",
                "Cookie": cookie,
            },
        )
        with urllib.request.urlopen(req, timeout=15) as r:
            data = json.loads(r.read().decode("utf-8"))
        if data.get("errcode") != 0:
            raise RuntimeError(f"Szwego error for {shop_id}: {data.get('errmsg')}")

        items = data.get("result", {}).get("items", [])
        if not items:
            break

        hit_known_or_old = False
        for it in items:
            item_id = str(it.get("goods_id") or it.get("id") or "")
            ts = int(it.get("time_stamp") or it.get("update_time") or 0)
            if not item_id or item_id in known_ids or (ts and ts < cutoff_ms):
                hit_known_or_old = True
                break
            imgs = it.get("imgsSrc") or it.get("imgs") or []
            collected.append({
                "id": item_id,
                "shop_id": shop_id,
                "title": it.get("title", "").strip(),
                "image": imgs[0] if imgs else "",
                "timestamp": ts,
                "date": datetime.fromtimestamp(ts / 1000, tz=timezone(timedelta(hours=7))).strftime("%Y-%m-%d") if ts else "",
                "link": f"https://www.szwego.com/static/index.html#/theme_detail/{shop_id}/{item_id}",
            })
        if hit_known_or_old:
            break
        page += 1
        time.sleep(0.8)
    return collected


def main():
    cookie = os.environ.get("SZWEGO_COOKIE", "").strip()
    data = load_index()
    if not cookie:
        print("Set SZWEGO_COOKIE env var from an active browser session to run incremental sync.")
        return

    known_ids = {it["id"] for it in data.get("items", [])}
    cutoff_ms = int((datetime.now(timezone.utc) - timedelta(days=MAX_DAYS)).timestamp() * 1000)

    new_items = []
    for shop in data["shops"]:
        try:
            fetched = fetch_shop_items(shop["id"], cookie, known_ids, cutoff_ms)
            for f in fetched:
                f["shop_name"] = shop["name"]
            new_items.extend(fetched)
            print(f"{shop['name']}: +{len(fetched)} new items")
        except Exception as e:
            print(f"{shop['name']}: skipped ({e})")

    merged = {it["id"]: it for it in data.get("items", [])}
    for it in new_items:
        merged[it["id"]] = it

    sorted_items = sorted(merged.values(), key=lambda x: x.get("timestamp", 0), reverse=True)
    # Keep within 10 days or cap at MAX_TOTAL
    data["items"] = sorted_items[:MAX_TOTAL]
    data["generated_at"] = datetime.now(timezone(timedelta(hours=7))).isoformat()

    with open(INDEX_PATH, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    print(f"Saved {len(data['items'])} total items to {INDEX_PATH}")


if __name__ == "__main__":
    main()
