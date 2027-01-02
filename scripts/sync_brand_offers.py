#!/usr/bin/env python3
"""
Sync & Replace Brand Offers (all deals & Hàng mới, up to 2000 items, 2x/day).
- Crawls m.domigawu.cn / fast.dewu.com campaign pages & category tabs via Playwright.
- Keeps discounted items AND non-discounted items (grouped under "Hàng mới").
- Deduplicates by spuId, caps at 2000 offers, translates titles to Vietnamese,
  applies #001-#058 brand masking + NFKC, and writes Base64-encoded assets/brand-offers.json.
"""

import base64
import html as html_lib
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
RELEASES_JSON = os.path.join(ASSETS_DIR, "new-releases.json")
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
        "id": "6ab39578ca408f6cf19fce0c",
        "url": "https://cdn-fast.dewu.com/nezha-plus/detail/6ab39578ca408f6cf19fce0c?isAllowVideoAutoPlay=1&navControl=1&nezhaChannel=6b0d718057a87b01334b9a16",
        "tabs": ["精选", "包类", "外套", "上衣", "休闲鞋", "运动鞋", "彩妆", "香水", "护肤", "数码", "配饰", "得物专供"],
        "scrolls": 5,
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
    cache = {}
    if os.path.exists(CACHE_JSON):
        try:
            with open(CACHE_JSON, "r", encoding="utf-8") as f:
                raw = json.load(f)
            from translator_vi import needs_translation
            cache = {k: v for k, v in raw.items() if v and not needs_translation(k, v)}
        except Exception:
            pass
    return cache


def load_existing_vi_by_spu():
    """Reuse already-translated Vietnamese titles from existing JSON files so Actions only translates new SPUs."""
    from translator_vi import needs_translation
    by_spu = {}
    for path in (OUT_JSON, RELEASES_JSON):
        if not os.path.exists(path):
            continue
        try:
            d = json.load(open(path, "r", encoding="utf-8"))
            items = (
                json.loads(base64.b64decode(d["items_b64"]).decode("utf-8"))
                if d.get("items_b64")
                else (d.get("items") or [])
            )
            for it in items:
                spu = str(it.get("spu_id") or "")
                t = (it.get("title") or "").strip()
                tv = (it.get("title_vi") or "").strip()
                if spu and tv and not needs_translation(t, tv):
                    by_spu[spu] = tv
        except Exception:
            pass
    return by_spu


def save_vi_cache(cache):
    try:
        with open(CACHE_JSON, "w", encoding="utf-8") as f:
            json.dump(cache, f, ensure_ascii=False)
    except Exception:
        pass


def translate_batch_vi(texts, cache):
    from translator_vi import needs_translation, translate_strings_vi

    missing = [
        t.strip() for t in texts
        if t and t.strip() and needs_translation(t.strip(), cache.get(t.strip(), ""))
    ]
    missing = list(dict.fromkeys(missing))
    if not missing:
        return

    vi_map = translate_strings_vi(
        missing,
        max_chars_per_item=300,
        max_batch_items=12,
        max_batch_chars=1700,
        sl="zh-CN",
        pause_sec=0.2,
        log_prefix="[Dewu-Translate]",
    )
    for orig, vi in vi_map.items():
        if vi and not needs_translation(orig, vi):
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


MONTH_MAP = {
    "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3,
    "apr": 4, "april": 4, "may": 5, "jun": 6, "june": 6, "jul": 7, "july": 7,
    "aug": 8, "august": 8, "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10, "nov": 11, "november": 11, "dec": 12, "december": 12,
}


def crawl_public_release_calendars():
    """Fetch upcoming & recent global sneaker release calendar from SneakerFiles + KicksOnFire (public 200 OK)."""
    headers = {
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    }
    now_vn = datetime.now(VN_TZ)
    releases = []
    seen_keys = set()

    # 1. SneakerFiles (exact dates, retail USD, style codes, colorways, high-res images)
    try:
        req = urllib.request.Request("https://www.sneakerfiles.com/release-dates/", headers=headers)
        sf_html = urllib.request.urlopen(req, timeout=15).read().decode("utf-8", errors="ignore")
        for art in re.findall(r"<article\b[^>]*kt-blocks-post-grid-item[^>]*>.*?</article>", sf_html, re.S):
            tm = re.search(r'<h3[^>]*entry-title[^>]*>.*?<a[^>]*href="([^"]+)"[^>]*>(.*?)</a>', art, re.S)
            if not tm:
                continue
            link_url = html_lib.unescape(tm.group(1)).strip()
            title = html_lib.unescape(re.sub(r"<[^>]+>", "", tm.group(2))).strip()
            dm = re.search(r"Release Date:\s*([A-Za-z]+)\s+(\d{1,2}),\s*(\d{4})", art)
            if not dm:
                continue
            mon = MONTH_MAP.get(dm.group(1).lower())
            if not mon:
                continue
            rdate = f"{int(dm.group(3)):04d}-{mon:02d}-{int(dm.group(2)):02d}"
            cm = re.search(r"Color:\s*([^<]+)", art)
            color = html_lib.unescape(cm.group(1)).strip() if cm else ""
            sm = re.search(r"Style Code:\s*([A-Za-z0-9\-/]+)", art)
            sku = sm.group(1).strip() if sm else ""
            pm = re.search(r"Price:\s*\$(\d+(?:\.\d+)?)", art)
            usd = int(round(float(pm.group(1)))) if pm else 0
            im = re.search(r'src="(https://www\.sneakerfiles\.com/wp-content/uploads/[^"]+)"', art)
            img = im.group(1) if im else ""
            if not img:
                im2 = re.search(r'data-lazy-src="(https://www\.sneakerfiles\.com/wp-content/uploads/[^"]+)"', art)
                img = im2.group(1) if im2 else ""
            dedup_key = sku.lower() if sku else re.sub(r"[^a-z0-9]+", "", title.lower())
            if not title or not img or dedup_key in seen_keys:
                continue
            seen_keys.add(dedup_key)
            releases.append({
                "id": f"sf_{dedup_key[:32]}",
                "spu_id": sku or dedup_key[:20],
                "sku": sku,
                "brand_name": "",
                "title": title,
                "subtitle": color,
                "price_rmb": 0,
                "retail_usd": usd,
                "release_date": rdate,
                "category_hint": "giay",
                "source": "calendar",
                "image": img,
                "product_url": link_url,
            })
        print(f"SneakerFiles calendar: {len(releases)} releases", flush=True)
    except Exception as e:
        print(f"SneakerFiles fetch error: {e}", flush=True)

    # 2. KicksOnFire Upcoming (clean studio PNGs + exact month/day badges)
    kof_added = 0
    try:
        req = urllib.request.Request("https://www.kicksonfire.com/app/upcoming", headers=headers)
        kof_html = urllib.request.urlopen(req, timeout=15).read().decode("utf-8", errors="ignore")
        pat = re.compile(
            r'<a href="([^"]+)" class="release-item"[^>]*>.*?'
            r'kof-release-date-badge__month">([^<]+)</span>\s*'
            r'<span class="kof-release-date-badge__day">(\d+)</span>.*?'
            r'<img[^>]+src="([^"]+)"[^>]*>.*?'
            r'release-item-title">([^<]+)</span>',
            re.S,
        )
        for m in pat.finditer(kof_html):
            href, mon_s, day_s, img, title = m.groups()
            title = html_lib.unescape(title).strip()
            mon = MONTH_MAP.get(mon_s.strip().lower())
            if not mon or not title or not img:
                continue
            day = int(day_s)
            year = now_vn.year
            # Handle Dec/Jan wraparound
            if now_vn.month >= 11 and mon <= 2:
                year += 1
            elif now_vn.month <= 2 and mon >= 11:
                year -= 1
            rdate = f"{year:04d}-{mon:02d}-{day:02d}"
            dedup_key = re.sub(r"[^a-z0-9]+", "", title.lower())
            if dedup_key in seen_keys:
                continue
            seen_keys.add(dedup_key)
            full_url = ("https://www.kicksonfire.com" + href) if href.startswith("/") else href
            releases.append({
                "id": f"kof_{dedup_key[:32]}",
                "spu_id": dedup_key[:20],
                "sku": "",
                "brand_name": "",
                "title": title,
                "subtitle": "Sắp mở bán chính hãng",
                "price_rmb": 0,
                "retail_usd": 0,
                "release_date": rdate,
                "category_hint": "giay",
                "source": "calendar",
                "image": img,
                "product_url": full_url,
            })
            kof_added += 1
        print(f"KicksOnFire calendar: +{kof_added} releases", flush=True)
    except Exception as e:
        print(f"KicksOnFire fetch error: {e}", flush=True)

    return releases


def load_existing_dewu_dates():
    """Preserve original discovery dates for Dewu Hàng mới items across daily runs (45-day rolling calendar)."""
    date_map = {}
    if not os.path.exists(RELEASES_JSON):
        return date_map
    try:
        d = json.load(open(RELEASES_JSON, "r", encoding="utf-8"))
        items = (
            json.loads(base64.b64decode(d["items_b64"]).decode("utf-8"))
            if d.get("items_b64")
            else (d.get("items") or [])
        )
        for it in items:
            if it.get("source") == "dewu" and it.get("spu_id") and it.get("release_date"):
                date_map[str(it["spu_id"])] = it["release_date"]
    except Exception:
        pass
    return date_map


def build_and_save(captured, max_items=2000):
    now_vn = datetime.now(VN_TZ)
    now_str = now_vn.strftime("%Y-%m-%d %H:%M")
    today_ymd = now_vn.strftime("%Y-%m-%d")
    updated_label = now_vn.strftime("%d/%m/%Y %H:%M")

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
        f"Collected Dewu: {len(discounted_raw)} discounted + {len(new_arrival_raw)} Hàng mới / {len(captured)} total SPUs",
        flush=True,
    )

    # 1. Sale-only list (brand-offers.json)
    disc_ranked = sorted(discounted_raw.items(), key=lambda kv: kv[1][3], reverse=True)[:max_items]
    # 2. Dewu Hàng mới list (for new-releases.json)
    dewu_new_items = list(new_arrival_raw.items())[:max_items]
    # 3. Public global release calendar (SneakerFiles + KicksOnFire)
    cal_items = crawl_public_release_calendars()

    cache = load_vi_cache()
    prev_vi_by_spu = load_existing_vi_by_spu()
    all_titles_to_translate = (
        [v[0].get("title", "") for spu, v in disc_ranked if str(spu) not in prev_vi_by_spu]
        + [v[0].get("title", "") for spu, v in dewu_new_items if str(spu) not in prev_vi_by_spu]
    )
    print(f"Reused {len(prev_vi_by_spu)} existing Vietnamese titles by SPU; {len(all_titles_to_translate)} new titles to check.", flush=True)
    translate_batch_vi(all_titles_to_translate, cache)

    # Build brand-offers.json (DISCOUNTED ONLY)
    sale_list = []
    for spu, (obj, curr_rmb, orig_rmb, disc_pct) in disc_ranked:
        if isinstance(curr_rmb, float) and curr_rmb.is_integer():
            curr_rmb = int(curr_rmb)
        if isinstance(orig_rmb, float) and orig_rmb.is_integer():
            orig_rmb = int(orig_rmb)
        title = (obj.get("title") or "").strip()
        tags = [t.get("tagName", "") for t in (obj.get("tags") or []) if t.get("tagName")]
        if obj.get("soldCountText"):
            tags.append(obj["soldCountText"])
        sale_list.append({
            "id": f"spu_{spu}",
            "spu_id": spu,
            "brand_name": obj.get("brandName") or "",
            "title": title,
            "title_vi": prev_vi_by_spu.get(str(spu)) or cache.get(title, title),
            "price_rmb": curr_rmb,
            "original_price_rmb": orig_rmb,
            "discount_pct": disc_pct,
            "sales_text": " · ".join(tags[:2]),
            "offer_tag": obj.get("_tag") or "Brand Sale",
            "image": obj.get("logoUrl") or "",
            "source_url": obj.get("_source_url") or "",
            "product_url": f"https://m.domigawu.cn/router/product/ProductDetail?spuId={spu}",
            "scraped_at": now_str,
        })
    sale_list = mask_brands(sale_list)

    # Build new-releases.json (Dewu Hàng mới + Public Calendar, keeping rolling 45-day dates)
    prev_dates = load_existing_dewu_dates()
    release_list = []
    for spu, (obj, curr_rmb, _orig, _disc) in dewu_new_items:
        if isinstance(curr_rmb, float) and curr_rmb.is_integer():
            curr_rmb = int(curr_rmb)
        title = (obj.get("title") or "").strip()
        tags = [t.get("tagName", "") for t in (obj.get("tags") or []) if t.get("tagName")]
        if obj.get("soldCountText"):
            tags.append(obj["soldCountText"])
        auth_rmb = round((obj.get("authPrice") or 0) / 100, 2)
        if isinstance(auth_rmb, float) and auth_rmb.is_integer():
            auth_rmb = int(auth_rmb)
        release_list.append({
            "id": f"spu_{spu}",
            "spu_id": spu,
            "sku": "",
            "brand_name": obj.get("brandName") or "",
            "title": title,
            "title_vi": prev_vi_by_spu.get(str(spu)) or cache.get(title, title),
            "subtitle": " · ".join(tags[:2]),
            "price_rmb": curr_rmb,
            "retail_rmb": auth_rmb if auth_rmb > 0 else 0,
            "retail_usd": 0,
            "release_date": prev_dates.get(spu, today_ymd),
            "offer_tag": obj.get("_tag") or "Hàng mới",
            "source": "dewu",
            "image": obj.get("logoUrl") or "",
            "product_url": f"https://m.domigawu.cn/router/product/ProductDetail?spuId={spu}",
            "scraped_at": now_str,
        })

    for c_it in cal_items:
        release_list.append({
            "id": c_it["id"],
            "spu_id": c_it["spu_id"],
            "sku": c_it.get("sku", ""),
            "brand_name": c_it.get("brand_name", ""),
            "title": c_it["title"],
            "title_vi": c_it["title"],
            "subtitle": c_it.get("subtitle", ""),
            "price_rmb": 0,
            "retail_rmb": 0,
            "retail_usd": c_it.get("retail_usd", 0),
            "release_date": c_it["release_date"],
            "offer_tag": "Lịch mở bán",
            "source": "calendar",
            "image": c_it["image"],
            "product_url": c_it["product_url"],
            "scraped_at": now_str,
        })

    # Also carry forward previous days' Dewu Hàng mới (up to 45 days old) that aren't in today's batch
    cur_ids = {x["id"] for x in release_list}
    if os.path.exists(RELEASES_JSON):
        try:
            old_d = json.load(open(RELEASES_JSON, "r", encoding="utf-8"))
            old_items = (
                json.loads(base64.b64decode(old_d["items_b64"]).decode("utf-8"))
                if old_d.get("items_b64")
                else (old_d.get("items") or [])
            )
            cutoff = (now_vn - timedelta(days=45)).strftime("%Y-%m-%d")
            carried = 0
            for oit in old_items:
                if oit.get("source") == "dewu" and oit.get("id") not in cur_ids and (oit.get("release_date") or "") >= cutoff:
                    release_list.append(oit)
                    cur_ids.add(oit["id"])
                    carried += 1
            if carried:
                print(f"Carried forward {carried} prior-day Dewu Hàng mới items (<=45d)", flush=True)
        except Exception:
            pass

    release_list = mask_brands(release_list)
    # Sort releases: upcoming & recent dates nicely ordered (today/newest first, or calendar dates)
    release_list.sort(key=lambda x: (x.get("release_date") or "", 1 if x.get("source") == "dewu" else 0), reverse=True)

    os.makedirs(ASSETS_DIR, exist_ok=True)
    sale_payload = {
        "source": "brand_offers_h5",
        "updated_at": updated_label,
        "count": len(sale_list),
        "items_b64": base64.b64encode(
            json.dumps(sale_list, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        ).decode("ascii"),
    }
    with open(OUTPUT_JSON, "w", encoding="utf-8") as f:
        json.dump(sale_payload, f, ensure_ascii=False, separators=(",", ":"))

    rel_payload = {
        "source": "dewu_and_public_calendar",
        "updated_at": updated_label,
        "count": len(release_list),
        "items_b64": base64.b64encode(
            json.dumps(release_list, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        ).decode("ascii"),
    }
    with open(RELEASES_JSON, "w", encoding="utf-8") as f:
        json.dump(rel_payload, f, ensure_ascii=False, separators=(",", ":"))

    version_path = os.path.join(ASSETS_DIR, "version.json")
    try:
        ver_data = json.load(open(version_path, "r", encoding="utf-8")) if os.path.exists(version_path) else {}
    except Exception:
        ver_data = {}
    ver_data["brands"] = updated_label
    ver_data["releases"] = updated_label
    with open(version_path, "w", encoding="utf-8") as vf:
        json.dump(ver_data, vf, ensure_ascii=False, indent=2)
        vf.write("\n")

    print(f"Saved {len(sale_list)} discounted deals -> {OUTPUT_JSON}", flush=True)
    print(f"Saved {len(release_list)} new releases (Dewu + Calendar) -> {RELEASES_JSON}", flush=True)
    return sale_payload


if __name__ == "__main__":
    raw = crawl_all_campaigns()
    build_and_save(raw, max_items=2000)
