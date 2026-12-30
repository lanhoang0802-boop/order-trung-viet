"""Automated Szwego Catalog Sync & GitHub Publisher.

Features:
- Dual verification: tracks both `known_ids` (exact new items) and shop `Total` count.
- Extracts all full-res hotlink `images`, `price_rmb`, and `search_code` per post.
- Supports `--backfill N` to fetch N older items per shop below existing `known_ids`.
- Prunes items older than 60 days; caps total index at 5,000 items.
"""
import argparse
import base64
import json
import os
import re
import time
import unicodedata
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from playwright.sync_api import sync_playwright

REPO_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
INDEX_PATH = os.path.join(REPO_DIR, "assets", "catalog-index.json")
GITHUB_REPO = "lanhoang0802-boop/order-trung-viet"
GITHUB_TOKEN = os.getenv("GITHUB_TOKEN", "")

FETCH_DAYS = 10
MAX_PER_SHOP = 500
RETENTION_DAYS = 60
MAX_TOTAL = 15000


def load_index():
    with open(INDEX_PATH, "r", encoding="utf-8") as f:
        d = json.load(f)
    if "items" not in d and d.get("items_b64"):
        raw = base64.b64decode(d["items_b64"]).decode("utf-8")
        d["items"] = json.loads(raw)
    return d


def to_full_res(url: str) -> str:
    return url.split("?")[0] if url else ""


def extract_price_rmb(it: dict, title: str):
    for key in ("price", "wholesale_price", "personal_price", "goods_price"):
        val = it.get(key)
        if val:
            m = re.search(r"(\d+(?:\.\d+)?)", str(val))
            if m and float(m.group(1)) > 0:
                return float(m.group(1))
    for pat in (
        r"(?<![A-Za-z0-9])P\s*(\d{2,5})(?!\d)",
        r"(?:¥|￥|💰)\s*(\d{2,5})(?!\d)",
        r"(?:特价|秒杀|清仓|福利|现价|特惠)\s*[:：¥￥💰pP]?\s*(\d{2,5})(?!\d)",
    ):
        m = re.search(pat, title, re.I)
        if m and 10 <= float(m.group(1)) <= 50000:
            return float(m.group(1))
    return None


def extract_search_code(it: dict, title: str, item_id: str) -> str:
    for key in ("goods_num", "search_code", "commodity_code", "item_no"):
        val = it.get(key)
        if val:
            return str(val).strip()
    m = re.search(r"(?:Search\s*Code|货号|款号)[:：\s]+([A-Za-z0-9_-]+)", title, re.I)
    if m:
        return m.group(1)
    return item_id[-8:] if len(item_id) > 8 else item_id


def parse_item(it: dict, shop: dict):
    item_id = str(it.get("goods_id") or it.get("id") or "")
    raw_imgs = it.get("imgsSrc") or it.get("imgs") or []
    full_imgs = [to_full_res(u) for u in raw_imgs if u]
    if not item_id and full_imgs:
        m = re.search(r"(i\d+_\d+_\d+_\d+)", full_imgs[0])
        if m:
            item_id = m.group(1)
    if not item_id:
        return None
    ts = int(it.get("time_stamp") or it.get("update_time") or 0)
    if not ts and full_imgs:
        m = re.search(r"i(\d{13})_", full_imgs[0])
        if m:
            ts = int(m.group(1))
    date_str = (
        datetime.fromtimestamp(ts / 1000, tz=timezone(timedelta(hours=7))).strftime("%Y-%m-%d")
        if ts else datetime.now(timezone(timedelta(hours=7))).strftime("%Y-%m-%d")
    )
    title = (it.get("title") or "").strip()
    low = title.lower()
    if not title:
        return None
    if any(p in low for p in (
        "add friends", "qr code", "wechat", "whatsapp", "telegram", "viber",
        "cross-border wholesale", "our main markets include", "wholesale business",
        "二维码", "扫码", "加微信", "加微", "加v", "微信号", "相册共享",
        "wgstores.com", "wecatalog.cn", "yupoo.com", "szwego.com"
    )):
        return None
    if len(re.sub(r"https?://\S+", "", title).strip()) < 10 and not extract_price_rmb(it, title):
        return None
    if it.get("is_top") or it.get("top_flag") == 1:
        return None
    return {
        "id": item_id,
        "shop_id": shop["id"],
        "shop_name": shop["name"],
        "date": date_str,
        "timestamp": ts,
        "title": title,
        "price_rmb": extract_price_rmb(it, title),
        "search_code": extract_search_code(it, title, item_id),
        "image": raw_imgs[0] if raw_imgs else "",
        "images": full_imgs[:12],
        "link": f"https://www.szwego.com/static/index.html#/theme_detail/{shop['id']}/{item_id}",
    }


def launch_browser(p):
    for ch in ("chrome", "msedge", None):
        try:
            kw = {"headless": True}
            if ch:
                kw["channel"] = ch
            return p.chromium.launch(**kw)
        except Exception:
            continue
    raise RuntimeError("No Chromium/Chrome/Edge browser available.")


def sync_shop(browser, shop: dict, known_ids: set, fetch_cutoff_ms: int, retention_cutoff_ms: int, backfill_target: int = 0):
    context = browser.new_context(
        user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        viewport={"width": 1280, "height": 900},
    )
    page = context.new_page()
    captured_new = []
    updated_existing = []
    seen_local = set()
    stop_paging = False
    current_total = None

    def on_response(resp):
        nonlocal stop_paging, current_total
        if "szwego.com" not in resp.url:
            return
        if not any(k in resp.url for k in ("/album/personal/all", "get_album", "goods_list", "commodity")):
            return
        try:
            data = resp.json()
        except Exception:
            return
        res = data.get("result")
        if isinstance(res, dict):
            for tk in ("total", "totalCount", "all_count", "goods_count"):
                if isinstance(res.get(tk), int):
                    current_total = res[tk]
                    break
        items = res.get("items") or [] if isinstance(res, dict) else []
        if not items:
            return

        all_past_cutoff = True
        for raw in items:
            parsed = parse_item(raw, shop)
            if not parsed:
                continue
            if parsed["timestamp"] and parsed["timestamp"] < retention_cutoff_ms:
                continue
            if parsed["id"] in seen_local:
                continue
            seen_local.add(parsed["id"])

            if parsed["id"] in known_ids:
                all_past_cutoff = False
                # Refresh existing item with full images/price/search_code
                updated_existing.append(parsed)
            else:
                if backfill_target > 0:
                    all_past_cutoff = False
                    captured_new.append(parsed)
                elif not parsed["timestamp"] or parsed["timestamp"] >= fetch_cutoff_ms:
                    all_past_cutoff = False
                    captured_new.append(parsed)

        if all_past_cutoff and (len(captured_new) > 0 or len(updated_existing) > 0):
            stop_paging = True

    page.on("response", on_response)
    try:
        page.goto(shop["url"], wait_until="domcontentloaded", timeout=25000)
        page.wait_for_timeout(3500)

        # Also read Total from DOM header if API didn't return it
        if current_total is None:
            try:
                body_txt = page.inner_text("body")[:1200]
                m = re.search(r"Total\s+(\d+)", body_txt, re.I)
                if m:
                    current_total = int(m.group(1))
            except Exception:
                pass

        max_scrolls = 55 if backfill_target > 0 else 35
        target_cap = backfill_target if backfill_target > 0 else MAX_PER_SHOP
        for _ in range(max_scrolls):
            if stop_paging or len(captured_new) >= target_cap:
                break
            page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
            page.wait_for_timeout(1200)

        # Fallback: if shop_detail scroll didn't trigger list API (e.g. Shop #2), query /album/personal/all directly
        if len(captured_new) == 0 and len(updated_existing) == 0:
            page_idx = 1
            while len(captured_new) < target_cap and page_idx <= 25:
                res = page.evaluate(
                    """async ([albumId, pageIdx]) => {
                        const u = `/album/personal/all?albumId=${encodeURIComponent(albumId)}&searchValue=&pageIndex=${pageIdx}`;
                        const r = await fetch(u, { credentials: 'include' });
                        return await r.json();
                    }""",
                    [shop["id"], page_idx],
                )
                items = (res.get("result") or {}).get("items") or [] if res.get("errcode") == 0 else []
                if not items:
                    break
                hit_stop = False
                for raw in items:
                    parsed = parse_item(raw, shop)
                    if not parsed:
                        continue
                    if parsed["timestamp"] and parsed["timestamp"] < retention_cutoff_ms:
                        hit_stop = True
                        continue
                    if parsed["id"] in seen_local:
                        continue
                    seen_local.add(parsed["id"])
                    if parsed["id"] in known_ids:
                        updated_existing.append(parsed)
                        if backfill_target == 0:
                            hit_stop = True
                    elif backfill_target > 0 or not parsed["timestamp"] or parsed["timestamp"] >= fetch_cutoff_ms:
                        captured_new.append(parsed)
                    else:
                        hit_stop = True
                if hit_stop or len(items) < 20:
                    break
                page_idx += 1
                page.wait_for_timeout(400)
    finally:
        context.close()

    return captured_new[:target_cap], updated_existing, current_total


def push_to_github():
    def gh(path, method="GET", body=None):
        url = f"https://api.github.com/repos/{GITHUB_REPO}/{path}"
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(
            url, data=data, method=method,
            headers={
                "Authorization": f"Bearer {GITHUB_TOKEN}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "Content-Type": "application/json",
            },
        )
        with urllib.request.urlopen(req, timeout=25) as r:
            return json.loads(r.read().decode("utf-8"))

    with open(INDEX_PATH, "rb") as f:
        b64 = base64.b64encode(f.read()).decode("ascii")
    sha = gh("contents/assets/catalog-index.json")["sha"]
    res = gh("contents/assets/catalog-index.json", method="PUT", body={
        "message": "Auto-sync Szwego catalog-index.json",
        "content": b64,
        "sha": sha,
        "branch": "main",
    })
    print("Pushed to GitHub:", res["commit"]["sha"])


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--backfill", type=int, default=0, help="Fetch N older items per shop below existing ones")
    parser.add_argument("--no-push", action="store_true")
    args = parser.parse_args()

    data = load_index()
    existing_items = data.get("items", [])
    known_ids = {it["id"] for it in existing_items}
    now_utc = datetime.now(timezone.utc)
    default_fetch_cutoff_ms = int((now_utc - timedelta(days=FETCH_DAYS)).timestamp() * 1000)
    retention_cutoff_ms = int((now_utc - timedelta(days=RETENTION_DAYS)).timestamp() * 1000)

    newest_by_shop = {}
    for it in existing_items:
        sid = it.get("shop_id")
        ts = it.get("timestamp") or 0
        if sid and ts > newest_by_shop.get(sid, 0):
            newest_by_shop[sid] = ts

    all_new = []
    all_refreshed = []
    summary_lines = [
        "| Shop | Mới theo ID (`known_ids`) | Tổng cũ → mới (`Total`) | Chênh lệch `Total` | Đối chiếu |",
        "|---|---:|---:|---:|---|",
    ]
    with sync_playwright() as p:
        browser = launch_browser(p)
        try:
            for shop in data["shops"]:
                prev_total = shop.get("last_total")
                shop_cutoff_ms = newest_by_shop.get(shop["id"]) or default_fetch_cutoff_ms
                new_items, refreshed, cur_total = sync_shop(
                    browser, shop, known_ids, shop_cutoff_ms, retention_cutoff_ms, args.backfill
                )
                n_new = len(new_items)
                if cur_total is not None and prev_total is not None:
                    delta = cur_total - prev_total
                    delta_str = f"{delta:+d}"
                    tot_str = f"{prev_total} → {cur_total}"
                    status = "✅ Khớp 100%" if delta == n_new else f"⚠️ Lệch ({n_new - delta:+d} do xóa/ghim bài cũ)"
                else:
                    delta_str = "N/A"
                    tot_str = f"{prev_total or '?'} → {cur_total or '?'}"
                    status = "ℹ️ Chỉ có ID check"
                print(f"{shop['name']}: +{n_new} new (by ID) | Total: {tot_str} (delta: {delta_str}) | {status}")
                summary_lines.append(f"| {shop['name']} | +{n_new} | {tot_str} | {delta_str} | {status} |")
                if cur_total is not None:
                    shop["last_total"] = cur_total
                all_new.extend(new_items)
                all_refreshed.extend(refreshed)
        finally:
            browser.close()

    gh_summary = os.getenv("GITHUB_STEP_SUMMARY")
    if gh_summary:
        with open(gh_summary, "a", encoding="utf-8") as sf:
            sf.write("### Báo cáo Fetch Szwego (Đối chiếu 2 phương án)\n\n")
            sf.write("\n".join(summary_lines) + "\n\n")

    merged = {it["id"]: it for it in data.get("items", [])}
    old_vi_map = {it["id"]: it.get("title_vi", "") for it in data.get("items", []) if it.get("title_vi")}
    for it in all_refreshed + all_new:
        if it["id"] in old_vi_map and not it.get("title_vi"):
            it["title_vi"] = old_vi_map[it["id"]]
        merged[it["id"]] = it

    active_items = [
        it for it in merged.values()
        if not it.get("timestamp") or it["timestamp"] >= retention_cutoff_ms
    ]
    sorted_items = sorted(active_items, key=lambda x: x.get("timestamp", 0), reverse=True)[:MAX_TOTAL]

    # Translate any item missing title_vi (zh-CN -> vi) in batches via gtx
    to_translate = [it for it in sorted_items if it.get("title") and not it.get("title_vi")]
    if to_translate:
        print(f"Translating {len(to_translate)} items to Vietnamese...")
        def gtx_translate(text: str) -> str:
            url = "https://translate.googleapis.com/translate_a/single?client=gtx&sl=zh-CN&tl=vi&dt=t"
            body = urllib.parse.urlencode({"q": text}).encode("utf-8")
            req = urllib.request.Request(url, data=body, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=15) as r:
                res = json.loads(r.read().decode("utf-8"))
            return "".join(seg[0] for seg in res[0] if seg[0])
        for i in range(0, len(to_translate), 12):
            chunk = to_translate[i:i+12]
            try:
                out = gtx_translate("\n###\n".join(it["title"][:280].replace("\n", " ") for it in chunk))
                parts = [x.strip() for x in out.split("###")]
                if len(parts) == len(chunk):
                    for it, vi in zip(chunk, parts):
                        it["title_vi"] = vi
            except Exception:
                pass
            time.sleep(0.08)

    # Universal Rule: Mask ONLY core brand trademarks (#001-#035);
    # keep all model/silhouette names (Dunk, Samba, 2002R, Track, XT-6, etc.) intact for exact search.
    BRAND_CODES = {
        "001": ["adidas", "阿迪达斯", "三叶草", "adi", "das"],
        "002": ["nike", "耐克", "nk", "swoosh"],
        "003": ["balenciaga", "balenciag", "巴黎世家", "balen"],
        "004": ["gucci", "古奇", "古驰"],
        "005": ["louis vuitton", "louisvuitton", "路易威登"],
        "006": ["dior", "迪奥"],
        "007": ["chanel", "香奈儿"],
        "008": ["prada", "普拉达"],
        "009": ["hermes", "hermès", "爱马仕"],
        "010": ["fear of god", "essentials", "essential", "fog"],
        "011": ["ralph lauren", "ralphlauren", "拉夫劳伦", "polo"],
        "012": ["lululemon", "lulu"],
        "013": ["calvin klein", "ck"],
        "014": ["fendi", "芬迪"],
        "015": ["burberry", "博柏利", "巴宝莉"],
        "016": ["chrome hearts", "chromehearts", "克罗心"],
        "017": ["stone island", "stoneisland", "石头岛"],
        "018": ["off-white", "off white"],
        "019": ["supreme"],
        "020": ["new balance", "新百伦", "nb"],
        "021": ["mlb"],
        "022": ["puma", "彪马"],
        "023": ["ysl", "saint laurent", "圣罗兰"],
        "024": ["the north face", "north face", "北面", "tnf"],
        "025": ["stussy", "travis scott", "fragment design", "cdg", "comme des garcons"],
        "026": ["asics"],
        "027": ["salomon"],
        "028": ["hoka"],
        "029": ["vans"],
        "030": ["converse"],
        "031": ["moncler"],
        "032": ["canada goose"],
        "033": ["arcteryx", "arc'teryx", "始祖鸟"],
        "034": ["lacoste"],
        "035": ["jordan", "air jordan", "aj"],
        "036": ["fila"],
        "037": ["champion"],
        "038": ["carhartt"],
        "039": ["miu miu", "miumiu", "缪缪"],
        "040": ["versace", "范思哲"],
        "041": ["loewe", "罗意威"],
        "042": ["celine", "思琳", "赛琳"],
        "043": ["givenchy", "纪梵希"],
        "044": ["bottega veneta", "bottega"],
        "045": ["kailas", "凯乐石"],
        "046": ["kolon", "可隆"],
        "047": ["mammut", "猛犸象"],
        "048": ["alo yoga", "alo"],
    }
    aliases = sorted(((n, c) for c, ns in BRAND_CODES.items() for n in ns), key=lambda x: len(x[0]), reverse=True)
    for it in sorted_items:
        codes = set(it.get("brand_codes") or [])
        for fld in ("title", "title_vi"):
            val = it.get(fld)
            if not val:
                continue
            val = unicodedata.normalize("NFKC", val.replace("\xa0", " "))
            for alias, code in aliases:
                pat = re.compile((r"(?<![A-Za-z0-9])" + re.escape(alias) + r"(?![A-Za-z0-9])") if (alias.isascii() and len(alias) <= 4) else re.escape(alias), re.I)
                if pat.search(val):
                    codes.add(code)
                    val = pat.sub(f"#{code}", val)
            it[fld] = val
        it["brand_codes"] = sorted(codes)

    data.pop("items", None)
    data["items_b64"] = base64.b64encode(
        json.dumps(sorted_items, ensure_ascii=False).encode("utf-8")
    ).decode("ascii")
    data["rules"] = {"fetch_days": FETCH_DAYS, "retention_days": RETENTION_DAYS, "max_total": MAX_TOTAL}
    data["generated_at"] = datetime.now(timezone(timedelta(hours=7))).strftime("%d/%m/%Y %H:%M")

    with open(INDEX_PATH, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    print(f"Saved {len(sorted_items)} encoded items (pruned > {RETENTION_DAYS} days).")

    if not args.no_push:
        push_to_github()


if __name__ == "__main__":
    main()
