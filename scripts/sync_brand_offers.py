#!/usr/bin/env python3
"""
Sync & Replace Brand Offers (all deals & Hàng mới, up to 2000 items, 2x/day).
- Crawls m.domigawu.cn / fast.dewu.com campaign pages & category tabs via Playwright.
- Keeps discounted items AND non-discounted items (grouped under "Hàng mới").
- Deduplicates by spuId, caps at 2000 offers, translates titles to Vietnamese,
  applies #001-#058 brand masking + NFKC, and writes Base64-encoded assets/brand-offers.json.
"""

import base64
import json
import os
import re
import time
import unicodedata
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

REPO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ASSETS_DIR = os.path.join(REPO_DIR, "assets")
OUTPUT_JSON = os.path.join(ASSETS_DIR, "brand-offers.json")
CACHE_JSON = os.path.join(os.path.dirname(os.path.abspath(__file__)), "brand_vi_cache.json")
VN_TZ = timezone(timedelta(hours=7))

CAMPAIGNS = [
    {
        "id": "6880b2770578300fab48da7f",
        "url": "https://m.domigawu.cn/nezha-plus/R79L764Y372/6880b2770578300fab48da7f?isAllowVideoAutoPlay=1&navControl=1&useOriginCacheControl=1&isAllowOfflineRes=0&_server=remix&source=dingyue",
        "tabs": ["精选", "羽绒服", "夹克", "跑步鞋", "卫衣", "冲锋衣", "潮鞋", "潮服"],
        "scrolls": 6,
    },
    {
        "id": "657284feeb66a201316d5188",
        "url": "https://fast.dewu.com/nezha-plus/detail/657284feeb66a201316d5188?isAllowVideoAutoPlay=1&navControl=1&isAllowOfflineRes=0&_server=remix&nezhaChannel=home_jgw",
        "tabs": ["精选", "运动鞋", "潮鞋", "板鞋", "潮服", "女装", "羽绒服", "冲锋衣", "户外", "饰品", "更多推荐"],
        "scrolls": 6,
    },
    {
        "id": "6a3bbd7e8dd52700f81cce14",
        "url": "https://m.domigawu.cn/nezha-plus/R79L764Y372/6a3bbd7e8dd52700f81cce14?isAllowVideoAutoPlay=1&isAllowOfflineRes=0&_server=remix",
        "tabs": ["精选", "箱包饰品", "时尚潮鞋", "潮流服饰", "美妆护肤"],
        "scrolls": 5,
    },
    {
        "id": "6a1566d6b01ff504cbbe6887",
        "url": "https://m.domigawu.cn/nezha-plus/R79L764Y372/6a1566d6b01ff504cbbe6887?isAllowVideoAutoPlay=1&isAllowOfflineRes=0&_server=remix",
        "tabs": [],
        "scrolls": 8,
    },
    {
        "id": "6596a1404939fc04c23171e1",
        "url": "https://m.domigawu.cn/nezha-plus/R79L764Y372/6596a1404939fc04c23171e1?isAllowVideoAutoPlay=1&isAllowOfflineRes=0&_server=remix",
        "tabs": ["精选", "服装", "配件"],
        "scrolls": 5,
    },
    {
        "id": "6a156bac9d62c204cdb3d7a5",
        "url": "https://m.domigawu.cn/nezha-plus/R79L764Y372/6a156bac9d62c204cdb3d7a5?isAllowVideoAutoPlay=1&isAllowOfflineRes=0&_server=remix",
        "tabs": ["精选", "夹克", "跑步鞋", "卫衣", "潮服"],
        "scrolls": 4,
    },
    {
        "id": "6a030beb1794e500f28fa6c6",
        "url": "https://m.domigawu.cn/nezha-plus/R79L764Y372/6a030beb1794e500f28fa6c6?isAllowVideoAutoPlay=1&isAllowOfflineRes=0&_server=remix",
        "tabs": [],
        "scrolls": 6,
    },
]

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
    "026": ["asics", "亚瑟士"],
    "027": ["salomon"],
    "028": ["hoka"],
    "029": ["vans"],
    "030": ["converse", "匡威"],
    "031": ["moncler"],
    "032": ["canada goose"],
    "033": ["arcteryx", "arc'teryx", "始祖鸟"],
    "034": ["lacoste"],
    "035": ["jordan", "air jordan", "aj"],
    "036": ["fila", "斐乐"],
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
    "049": ["skechers", "斯凯奇"],
    "050": ["li-ning", "lining", "李宁"],
    "051": ["anta", "安踏"],
    "052": ["onitsuka tiger", "鬼塚虎"],
    "053": ["coach", "蔻驰"],
    "054": ["camel", "骆驼"],
    "055": ["kelme", "卡尔美"],
    "056": ["pelliot", "伯希和"],
    "057": ["yaya", "鸭鸭"],
    "058": ["warrior", "回力"],
}


def load_vi_cache():
    if os.path.exists(CACHE_JSON):
        try:
            with open(CACHE_JSON, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {}


def save_vi_cache(cache):
    try:
        with open(CACHE_JSON, "w", encoding="utf-8") as f:
            json.dump(cache, f, ensure_ascii=False)
    except Exception:
        pass


def translate_batch_vi(texts, cache):
    from concurrent.futures import ThreadPoolExecutor

    missing = [t.strip() for t in texts if t and t.strip() and t.strip() not in cache]
    missing = list(dict.fromkeys(missing))
    if not missing:
        return

    print(f"Translating {len(missing)} new titles to Vietnamese...", flush=True)

    def translate_one(orig):
        u2 = (
            "https://translate.googleapis.com/translate_a/single"
            "?client=gtx&sl=auto&tl=vi&dt=t&q=" + urllib.parse.quote(orig)
        )
        try:
            req2 = urllib.request.Request(u2, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req2, timeout=8) as r2:
                d2 = json.loads(r2.read().decode("utf-8"))
            return orig, "".join(s[0] for s in d2[0] if s and s[0]).strip() or orig
        except Exception:
            return orig, orig

    def translate_chunk(chunk):
        clean_chunk = [c.replace("\n", " ").strip() for c in chunk]
        joined = "\n".join(clean_chunk)
        url = (
            "https://translate.googleapis.com/translate_a/single"
            "?client=gtx&sl=auto&tl=vi&dt=t&q=" + urllib.parse.quote(joined)
        )
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=12) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            translated = "".join(seg[0] for seg in data[0] if seg and seg[0])
            parts = [p.strip() for p in translated.split("\n") if p.strip()]
            if len(parts) == len(chunk):
                return list(zip(chunk, parts))
        except Exception:
            pass
        return [translate_one(orig) for orig in chunk]

    batch_size = 20
    chunks = [missing[i : i + batch_size] for i in range(0, len(missing), batch_size)]
    with ThreadPoolExecutor(max_workers=4) as ex:
        for pairs in ex.map(translate_chunk, chunks):
            for orig, vi in pairs:
                cache[orig] = vi
    save_vi_cache(cache)


def mask_brands(items):
    aliases = sorted(
        ((n, c) for c, ns in BRAND_CODES.items() for n in ns),
        key=lambda x: len(x[0]),
        reverse=True,
    )
    compiled = []
    for alias, code in aliases:
        pat = (
            re.compile(r"(?<![A-Za-z0-9])" + re.escape(alias) + r"(?![A-Za-z0-9])", re.I)
            if (alias.isascii() and len(alias) <= 4)
            else re.compile(re.escape(alias), re.I)
        )
        compiled.append((pat, code))

    for it in items:
        codes = set(it.get("brand_codes") or [])
        for fld in ("title", "title_vi", "brand_name"):
            val = it.get(fld)
            if not val:
                continue
            val = unicodedata.normalize("NFKC", str(val).replace("\xa0", " "))
            for pat, code in compiled:
                if pat.search(val):
                    codes.add(code)
                    val = pat.sub(f"#{code}", val)
            it[fld] = val
        it["brand_codes"] = sorted(codes)
        if codes:
            it["brand_name"] = f"#{sorted(codes)[0]}"
    return items


def crawl_all_campaigns():
    from playwright.sync_api import sync_playwright

    captured = {}
    dec = json.JSONDecoder()

    def ingest_json_text(txt, source_url, tag):
        for m in re.finditer(r'\{"skuId":\d+,"spuId":\d+', txt):
            try:
                obj, _ = dec.raw_decode(txt, m.start())
                spu = str(obj.get("spuId"))
                if spu not in captured:
                    obj["_tag"] = tag
                    obj["_source_url"] = source_url
                    captured[spu] = obj
            except Exception:
                pass

    with sync_playwright() as p:
        try:
            browser = p.chromium.launch(channel="chrome", headless=True)
        except Exception:
            browser = p.chromium.launch(headless=True)

        ctx = browser.new_context(
            viewport={"width": 390, "height": 844},
            user_agent="Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1",
        )
        page = ctx.new_page()
        state = {"url": "", "tag": "Brand Offer"}

        def on_resp(resp):
            if "componentsDelivery" in resp.url or "firstPageDelivery" in resp.url:
                try:
                    ingest_json_text(resp.text(), state["url"], state["tag"])
                except Exception:
                    pass

        page.on("response", on_resp)

        for camp in CAMPAIGNS:
            state["url"] = camp["url"]
            state["tag"] = camp["id"]
            print(f"Crawling campaign {camp['id']}...")
            try:
                page.goto(camp["url"], wait_until="domcontentloaded", timeout=30000)
                page.wait_for_timeout(2400)
                ingest_json_text(page.content(), camp["url"], camp["id"])
            except Exception as e:
                print(f"  Error loading {camp['id']}: {e}")
                continue

            def scroll_until_stale(max_scrolls):
                stale = 0
                for _ in range(max_scrolls):
                    before = len(captured)
                    page.mouse.wheel(0, 1800)
                    page.wait_for_timeout(850)
                    if len(captured) == before:
                        stale += 1
                        if stale >= 2:
                            break
                    else:
                        stale = 0

            tabs = camp.get("tabs") or []
            if tabs:
                for tab in tabs:
                    state["tag"] = tab
                    try:
                        page.evaluate("() => window.scrollTo(0, 0)")
                        page.wait_for_timeout(250)
                        js_clicked = page.evaluate(
                            """(tabName) => {
                                const els = [...document.querySelectorAll('div, span, li, p, a, button')];
                                const el = els.find(e => e.children.length === 0 && (e.innerText || '').trim() === tabName);
                                if (!el) return false;
                                el.scrollIntoView({ behavior: 'instant', block: 'center', inline: 'center' });
                                el.click();
                                if (el.parentElement) el.parentElement.click();
                                return true;
                            }""",
                            tab,
                        )
                        if not js_clicked:
                            loc = page.get_by_text(tab, exact=True)
                            if loc.count() > 0:
                                loc.first.click(timeout=5000)
                        page.wait_for_timeout(1200)
                    except Exception:
                        pass
                    scroll_until_stale(camp.get("scrolls", 6))
                    print(f"  Tab '{tab}': captured={len(captured)} unique SPUs", flush=True)
            else:
                scroll_until_stale(camp.get("scrolls", 6))
                print(f"  Done {camp['id']}: captured={len(captured)} unique SPUs", flush=True)

        browser.close()

    return captured


def build_and_save(captured, max_items=2000):
    now_str = datetime.now(VN_TZ).strftime("%Y-%m-%d %H:%M")
    discounted_raw = {}
    new_arrival_raw = {}

    for spu, obj in captured.items():
        title = (obj.get("title") or "").strip()
        if not title:
            continue
        dp = (
            obj.get("discountPrice")
            or obj.get("discountPriceIncludingTax")
            or obj.get("price")
            or obj.get("salePrice")
            or 0
        )
        sp = obj.get("salePrice") or obj.get("authPrice") or 0
        if dp <= 0:
            continue
        curr_rmb = round(dp / 100, 2)
        if sp > dp:
            orig_rmb = round(sp / 100, 2)
            disc_pct = round((1 - curr_rmb / orig_rmb) * 100)
        else:
            orig_rmb = 0
            disc_pct = 0

        if disc_pct >= 1:
            discounted_raw[spu] = (obj, curr_rmb, orig_rmb, disc_pct)
        else:
            new_arrival_raw[spu] = (obj, curr_rmb, 0, 0)

    print(
        f"Collected offers: {len(discounted_raw)} discounted + {len(new_arrival_raw)} non-discounted (Hàng mới) / {len(captured)} total SPUs",
        flush=True,
    )

    # Keep top discounted offers + Hàng mới items up to max_items (reserve up to 200 slots for Hàng mới when abundant)
    disc_sorted = sorted(discounted_raw.items(), key=lambda kv: kv[1][3], reverse=True)
    new_list = list(new_arrival_raw.items())
    min_new_reserve = min(len(new_list), 200)
    disc_take = disc_sorted[: max(0, max_items - min_new_reserve)]
    rem_slots = max_items - len(disc_take)
    new_take = new_list[:rem_slots]
    ranked = disc_take + new_take
    print(f"Selected {len(disc_take)} discounted + {len(new_take)} Hàng mới = {len(ranked)} total", flush=True)

    cache = load_vi_cache()
    translate_batch_vi([v[0].get("title", "") for _, v in ranked], cache)

    out_list = []
    for spu, (obj, curr_rmb, orig_rmb, disc_pct) in ranked:
        if isinstance(curr_rmb, float) and curr_rmb.is_integer():
            curr_rmb = int(curr_rmb)
        if isinstance(orig_rmb, float) and orig_rmb.is_integer():
            orig_rmb = int(orig_rmb)
        title = (obj.get("title") or "").strip()
        tags = [t.get("tagName", "") for t in (obj.get("tags") or []) if t.get("tagName")]
        if obj.get("soldCountText"):
            tags.append(obj["soldCountText"])
        out_list.append({
            "id": f"spu_{spu}",
            "spu_id": spu,
            "brand_name": obj.get("brandName") or "",
            "title": title,
            "title_vi": cache.get(title, title),
            "price_rmb": curr_rmb,
            "original_price_rmb": orig_rmb,
            "discount_pct": disc_pct,
            "sales_text": " · ".join(tags[:2]),
            "offer_tag": obj.get("_tag") or ("Hàng mới" if disc_pct == 0 else "Brand Sale"),
            "image": obj.get("logoUrl") or "",
            "source_url": obj.get("_source_url") or "",
            "product_url": f"https://m.domigawu.cn/router/product/ProductDetail?spuId={spu}",
            "scraped_at": now_str,
        })

    out_list = mask_brands(out_list)

    payload = {
        "source": "brand_offers_h5",
        "updated_at": datetime.now(VN_TZ).strftime("%d/%m/%Y %H:%M"),
        "count": len(out_list),
        "items_b64": base64.b64encode(
            json.dumps(out_list, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        ).decode("ascii"),
    }
    os.makedirs(ASSETS_DIR, exist_ok=True)
    with open(OUTPUT_JSON, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))
    version_path = os.path.join(ASSETS_DIR, "version.json")
    try:
        ver_data = json.load(open(version_path, "r", encoding="utf-8")) if os.path.exists(version_path) else {}
    except Exception:
        ver_data = {}
    ver_data["brands"] = payload["updated_at"]
    with open(version_path, "w", encoding="utf-8") as vf:
        json.dump(ver_data, vf, ensure_ascii=False, indent=2)
        vf.write("\n")
    print(f"Saved {len(out_list)} fresh discounted offers -> {OUTPUT_JSON}")
    return payload


if __name__ == "__main__":
    raw = crawl_all_campaigns()
    build_and_save(raw, max_items=2000)
