#!/usr/bin/env python3
"""
dewu_app_bot.py — Desktop bridge & scraper for 得物 (Poizon / Dewu) running in Tencent Androws (腾讯应用宝).

Features:
  - Attaches to the 腾讯应用宝 / 得物 Windows window (no ADB required).
  - Offline Chinese+English OCR (rapidocr-onnxruntime) + Vietnamese translation (deep-translator).
  - Clicks Chinese tabs/buttons by translated label, scrolls feeds automatically, and extracts 2-column
    product cards (thumbnail crop, title, Vietnamese title, price RMB, original price RMB, sales count).
  - Saves standalone data to assets/dewu-offers.json and images to assets/dewu-img/ (separate from Szwego).
  - Includes both a simple English/Vietnamese Tkinter GUI (default) and CLI flags (--scrape, --scan, --serve).
"""

import argparse
import base64
import ctypes
import ctypes.wintypes as w
import hashlib
import http.server
import json
import os
import re
import socketserver
import sys
import threading
import time
import unicodedata
import webbrowser
from datetime import datetime, timezone, timedelta

import mss
import numpy as np
import pyautogui
import requests
from deep_translator import GoogleTranslator
from PIL import Image
from rapidocr_onnxruntime import RapidOCR

pyautogui.FAILSAFE = True
pyautogui.PAUSE = 0.08

REPO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ASSETS_DIR = os.path.join(REPO_DIR, "assets")
IMG_DIR = os.path.join(ASSETS_DIR, "dewu-img")
OUTPUT_JSON = os.path.join(ASSETS_DIR, "brand-offers.json")

VN_TZ = timezone(timedelta(hours=7))

user32 = ctypes.windll.user32
EnumWindowsProc = ctypes.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)

# Common UI dictionary for instant offline translation of navigation buttons
UI_DICT = {
    "关注": "Following / Brands",
    "全部关注": "All Followed",
    "推荐": "Recommended",
    "礼物节": "Gift Festival",
    "鞋类": "Shoes",
    "美妆": "Beauty",
    "饰品": "Accessories",
    "分类": "Categories",
    "品牌": "Brands",
    "用户": "Users",
    "频道": "Channels",
    "待关注": "Suggested",
    "发现品牌": "Discover Brands",
    "搜索": "Search",
    "得物": "Dewu Home",
    "购买": "Shop / Buy",
    "探索": "Explore",
    "我": "Me / Profile",
    "品牌特卖": "Brand Sale / Offers",
    "特卖": "Flash Sale",
    "官方入驻": "Official Brand",
    "品牌专供": "Brand Exclusive",
    "已关注": "Followed",
}


def find_dewu_window():
    """Return (hwnd, title, rect_dict) for the 腾讯应用宝 / 得物 window, or None."""
    matches = []

    def cb(hwnd, _lp):
        if user32.IsWindowVisible(hwnd):
            n = user32.GetWindowTextLengthW(hwnd)
            if n > 0:
                buf = ctypes.create_unicode_buffer(n + 1)
                user32.GetWindowTextW(hwnd, buf, n + 1)
                title = buf.value
                if any(k in title for k in ("腾讯应用宝", "得物", "Androws")) and not any(
                    ex in title for ex in ("Chrome", "Edge", "Microsoft Store", "Explorer")
                ):
                    r = w.RECT()
                    user32.GetWindowRect(hwnd, ctypes.byref(r))
                    if (r.right - r.left) > 250 and (r.bottom - r.top) > 400:
                        matches.append((hwnd, title, {
                            "left": r.left,
                            "top": r.top,
                            "width": r.right - r.left,
                            "height": r.bottom - r.top,
                        }))
        return True

    user32.EnumWindows(EnumWindowsProc(cb), 0)
    return matches[0] if matches else None


def focus_window(hwnd):
    user32.ShowWindow(hwnd, 9)  # SW_RESTORE
    user32.SetForegroundWindow(hwnd)
    time.sleep(0.35)


def grab_window(rect):
    with mss.MSS() as sct:
        shot = sct.grab(rect)
        # Convert BGRA -> RGB numpy array
        arr = np.array(shot)[:, :, :3][:, :, ::-1].copy()
        return arr


class DewuBot:
    def __init__(self, log_fn=print):
        self.log = log_fn
        self.ocr = RapidOCR()
        self.translator = GoogleTranslator(source="zh-CN", target="vi")
        self.vi_cache = {}

    def translate_vi(self, text):
        text = (text or "").strip()
        if not text:
            return ""
        if text in self.vi_cache:
            return self.vi_cache[text]
        # Skip pure numbers/symbols
        if not re.search(r"[\u4e00-\u9fff]", text):
            self.vi_cache[text] = text
            return text
        try:
            r = requests.get(
                "https://translate.googleapis.com/translate_a/single",
                params={"client": "gtx", "sl": "zh-CN", "tl": "vi", "dt": "t", "q": text},
                timeout=8,
            )
            if r.status_code == 200:
                res = "".join(seg[0] for seg in r.json()[0] if seg and seg[0])
                self.vi_cache[text] = res.strip() or text
                return self.vi_cache[text]
        except Exception:
            pass
        return text

    def scan_screen(self, bring_to_front=True):
        win = find_dewu_window()
        if not win:
            raise RuntimeError("Could not find 腾讯应用宝 / 得物 window. Please make sure the app is open.")
        hwnd, title, rect = win
        if bring_to_front:
            focus_window(hwnd)
            win = find_dewu_window()
            if win:
                rect = win[2]
        img = grab_window(rect)
        res, _ = self.ocr(img)
        items = []
        for box, txt, score in (res or []):
            x1 = int(min(p[0] for p in box))
            y1 = int(min(p[1] for p in box))
            x2 = int(max(p[0] for p in box))
            y2 = int(max(p[1] for p in box))
            cx = (x1 + x2) // 2
            cy = (y1 + y2) // 2
            items.append({
                "text": txt.strip(),
                "score": float(score),
                "x1": x1, "y1": y1, "x2": x2, "y2": y2,
                "cx": cx, "cy": cy,
                "screen_x": rect["left"] + cx,
                "screen_y": rect["top"] + cy,
            })
        return rect, img, items

    def click_rel(self, rect, cx, cy):
        pyautogui.click(rect["left"] + cx, rect["top"] + cy)
        time.sleep(0.6)

    def scroll_feed(self, rect, amount=-550):
        mx = rect["left"] + rect["width"] // 2
        my = rect["top"] + int(rect["height"] * 0.55)
        pyautogui.moveTo(mx, my)
        pyautogui.scroll(amount)
        time.sleep(0.9)

    def click_text(self, target_text):
        rect, _img, items = self.scan_screen()
        for it in items:
            if target_text in it["text"]:
                self.log(f"Clicking '{it['text']}' at ({it['cx']}, {it['cy']})")
                self.click_rel(rect, it["cx"], it["cy"])
                return True
        self.log(f"Text '{target_text}' not found on current screen.")
        return False

    def search_keyword(self, keyword):
        rect, _img, items = self.scan_screen()
        # Look for top search bar (usually y between 45 and 120) or 搜索 button
        search_box = None
        for it in items:
            if 45 <= it["cy"] <= 130 and it["cx"] < rect["width"] * 0.78:
                if len(it["text"]) >= 2 and "关注" not in it["text"]:
                    search_box = it
                    break
        if search_box:
            self.click_rel(rect, search_box["cx"], search_box["cy"])
        else:
            # Fallback tap top search area
            self.click_rel(rect, int(rect["width"] * 0.42), 75)
        time.sleep(0.5)
        pyautogui.hotkey("ctrl", "a")
        pyautogui.press("backspace")
        # Copy/paste supports Chinese/English cleanly
        try:
            import pyperclip
            pyperclip.copy(keyword)
            pyautogui.hotkey("ctrl", "v")
        except Exception:
            pyautogui.write(keyword, interval=0.03)
        time.sleep(0.3)
        pyautogui.press("enter")
        time.sleep(1.5)
        self.log(f"Searched for: {keyword}")

    def extract_cards_from_screen(self, rect, img, items, offer_tag="Dewu Feed"):
        """
        Parse 2-column product cards from OCR items + crop product thumbnails.
        """
        os.makedirs(IMG_DIR, exist_ok=True)
        h, w, _ = img.shape
        mid_x = w * 0.5
        price_re = re.compile(r"(?:¥|￥)\s*(\d{2,5}(?:\.\d{1,2})?)")

        # Separate into left & right columns
        cols = [
            [it for it in items if it["cx"] < mid_x and 130 < it["cy"] < h - 85],
            [it for it in items if it["cx"] >= mid_x and 130 < it["cy"] < h - 85],
        ]

        cards = []
        for col_idx, col_items in enumerate(cols):
            col_items.sort(key=lambda x: x["cy"])
            col_x_min = 8 if col_idx == 0 else int(mid_x) + 4
            col_x_max = int(mid_x) - 4 if col_idx == 0 else w - 8

            # Find primary price anchors in this column
            used_price_y = []
            for it in col_items:
                m = price_re.search(it["text"])
                if not m:
                    continue
                # Skip strikethrough original prices that sit on the same row as a main price
                if any(abs(it["cy"] - py) < 18 for py in used_price_y):
                    continue
                # Skip tiny/noise numbers
                price_val = float(m.group(1))
                if price_val < 5:
                    continue

                # Check if there is an earlier price on the same row (leftmost is current price)
                row_prices = [
                    p for p in col_items
                    if abs(p["cy"] - it["cy"]) < 18 and price_re.search(p["text"])
                ]
                row_prices.sort(key=lambda p: p["cx"])
                main_p_item = row_prices[0]
                main_m = price_re.search(main_p_item["text"])
                curr_price = float(main_m.group(1))
                used_price_y.append(main_p_item["cy"])

                # Look for strikethrough original price on same row to the right
                orig_price = None
                for rp in row_prices[1:]:
                    om = price_re.search(rp["text"])
                    if om:
                        ov = float(om.group(1))
                        if ov > curr_price:
                            orig_price = ov
                            break

                # Look for sales count on same row or right below (within 25px)
                sales_text = ""
                for sit in col_items:
                    if abs(sit["cy"] - main_p_item["cy"]) < 25 and any(
                        k in sit["text"] for k in ("人付款", "人想要", "人购买", "已售", "+")
                    ):
                        if not price_re.search(sit["text"]):
                            sales_text = sit["text"]
                            break

                # Title lines sit right above the price (20px to 105px above main_p_item["cy"])
                title_lines = [
                    t["text"] for t in col_items
                    if 16 <= (main_p_item["cy"] - t["cy"]) <= 105
                    and not price_re.search(t["text"])
                    and "人付款" not in t["text"]
                    and "新品发售" not in t["text"]
                ]
                title = " ".join(title_lines).strip()
                if len(title) < 3:
                    continue

                # Product image sits above the title (approx 230px tall)
                title_top_y = min(
                    (t["y1"] for t in col_items if 16 <= (main_p_item["cy"] - t["cy"]) <= 105),
                    default=main_p_item["y1"] - 40
                )
                img_bottom = max(135, title_top_y - 8)
                img_top = max(130, img_bottom - int((col_x_max - col_x_min) * 0.88))
                if img_bottom - img_top < 90:
                    continue

                crop = img[img_top:img_bottom, col_x_min:col_x_max]
                card_key = f"{title[:28]}_{int(curr_price)}"
                cid = hashlib.md5(card_key.encode("utf-8")).hexdigest()[:12]
                img_rel = f"assets/dewu-img/{cid}.jpg"
                img_abs = os.path.join(REPO_DIR, img_rel)
                Image.fromarray(crop).save(img_abs, quality=88)

                discount_pct = None
                if orig_price and orig_price > curr_price:
                    discount_pct = round((1 - curr_price / orig_price) * 100)

                cards.append({
                    "id": cid,
                    "title": title,
                    "title_vi": self.translate_vi(title),
                    "price_rmb": int(curr_price) if curr_price.is_integer() else curr_price,
                    "original_price_rmb": (int(orig_price) if orig_price and orig_price.is_integer() else orig_price),
                    "discount_pct": discount_pct,
                    "sales_text": sales_text,
                    "offer_tag": offer_tag,
                    "image": img_rel,
                    "scraped_at": datetime.now(VN_TZ).strftime("%Y-%m-%d %H:%M"),
                })
        return cards

    def scrape_feed(self, scrolls=4, offer_tag="Brand Offer / Feed", merge_existing=True):
        existing = {}
        if merge_existing and os.path.exists(OUTPUT_JSON):
            try:
                with open(OUTPUT_JSON, "r", encoding="utf-8") as f:
                    old = json.load(f)
                for it in old.get("items", []):
                    existing[it["id"]] = it
            except Exception:
                pass

        collected = dict(existing)
        new_count = 0
        for step in range(scrolls + 1):
            rect, img, items = self.scan_screen(bring_to_front=(step == 0))
            cards = self.extract_cards_from_screen(rect, img, items, offer_tag=offer_tag)
            added_here = 0
            for c in cards:
                if c["id"] not in collected:
                    new_count += 1
                    added_here += 1
                collected[c["id"]] = c
            self.log(f"[Step {step + 1}/{scrolls + 1}] Found {len(cards)} cards on screen (+{added_here} new, total={len(collected)})")
            if step < scrolls:
                self.scroll_feed(rect, amount=-560)

        out_list = list(collected.values())
        out_list.sort(key=lambda x: x.get("scraped_at", ""), reverse=True)
        payload = {
            "source": "dewu_windows_app",
            "updated_at": datetime.now(VN_TZ).strftime("%Y-%m-%d %H:%M:%S"),
            "count": len(out_list),
            "items": out_list,
        }
        os.makedirs(ASSETS_DIR, exist_ok=True)
        with open(OUTPUT_JSON, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        self.log(f"Saved {len(out_list)} items to {OUTPUT_JSON} (+{new_count} new).")
        return payload

    def translate_batch_vi(self, texts):
        """Translate a list of Chinese titles to Vietnamese in fast batches of 20."""
        out = {}
        todo = [t.strip() for t in texts if t and t.strip() and t.strip() not in self.vi_cache]
        # Deduplicate while preserving order
        todo = list(dict.fromkeys(todo))
        for i in range(0, len(todo), 20):
            chunk = todo[i:i + 20]
            zh_chunk = [c for c in chunk if re.search(r"[\u4e00-\u9fff]", c)]
            for c in chunk:
                if c not in zh_chunk:
                    self.vi_cache[c] = c
            if not zh_chunk:
                continue
            try:
                joined = "\n".join(zh_chunk)
                r = requests.get(
                    "https://translate.googleapis.com/translate_a/single",
                    params={"client": "gtx", "sl": "zh-CN", "tl": "vi", "dt": "t", "q": joined},
                    timeout=10,
                )
                res = "".join(seg[0] for seg in r.json()[0] if seg and seg[0]) if r.status_code == 200 else ""
                parts = [p.strip() for p in res.split("\n")]
                if len(parts) == len(zh_chunk):
                    for src, dst in zip(zh_chunk, parts):
                        self.vi_cache[src] = dst or src
                else:
                    for src in zh_chunk:
                        self.translate_vi(src)
            except Exception:
                for src in zh_chunk:
                    self.translate_vi(src)
        for t in texts:
            k = (t or "").strip()
            out[k] = self.vi_cache.get(k, k)
        return out

    def _build_h5_items(self, raw_objs, url, default_tag):
        """Convert raw Dewu H5 SPU dicts into normalized storefront items."""
        now_str = datetime.now(VN_TZ).strftime("%Y-%m-%d %H:%M")
        titles = [(obj.get("title") or "").strip() for obj in raw_objs.values()]
        self.translate_batch_vi(titles)

        built = {}
        for spu, obj in raw_objs.items():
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
            orig_rmb = round(sp / 100, 2) if sp > dp else None
            if isinstance(curr_rmb, float) and curr_rmb.is_integer():
                curr_rmb = int(curr_rmb)
            if isinstance(orig_rmb, float) and orig_rmb.is_integer():
                orig_rmb = int(orig_rmb)
            disc_pct = round((1 - curr_rmb / orig_rmb) * 100) if orig_rmb and orig_rmb > curr_rmb else None
            tags = [t.get("tagName", "") for t in (obj.get("tags") or []) if t.get("tagName")]
            if obj.get("soldCountText"):
                tags.append(obj["soldCountText"])
            cid = f"spu_{spu}"
            built[cid] = {
                "id": cid,
                "spu_id": spu,
                "brand_name": obj.get("brandName") or "",
                "title": title,
                "title_vi": self.vi_cache.get(title, title),
                "price_rmb": curr_rmb,
                "original_price_rmb": orig_rmb,
                "discount_pct": disc_pct,
                "sales_text": " · ".join(tags[:2]),
                "offer_tag": obj.get("_tag") or default_tag,
                "image": obj.get("logoUrl") or "",
                "source_url": url,
                "scraped_at": now_str,
            }
        return built

    def fetch_h5_offer(self, url, offer_tag="Brand Sale (H5)", merge_existing=True):
        """Fetch an m.domigawu.cn / nezha-plus H5 offer URL directly without login/OCR."""
        import requests as _req
        self.log(f"Fetching H5 offer URL: {url[:80]}...")
        headers = {
            "User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile/15E148"
        }
        html = _req.get(url, headers=headers, timeout=20).text
        dec = json.JSONDecoder()
        raw_objs = {}
        for m in re.finditer(r'\{"skuId":\d+,"spuId":\d+', html):
            try:
                obj, _ = dec.raw_decode(html, m.start())
                spu = str(obj.get("spuId"))
                if spu not in raw_objs:
                    raw_objs[spu] = obj
            except Exception:
                pass

        existing = {}
        if merge_existing and os.path.exists(OUTPUT_JSON):
            try:
                with open(OUTPUT_JSON, "r", encoding="utf-8") as f:
                    for it in json.load(f).get("items", []):
                        if (it.get("price_rmb") or 0) > 0:
                            existing[it["id"]] = it
            except Exception:
                pass

        built = self._build_h5_items(raw_objs, url, offer_tag)
        new_count = sum(1 for k in built if k not in existing)
        existing.update(built)

        out_list = list(existing.values())
        out_list.sort(key=lambda x: x.get("scraped_at", ""), reverse=True)
        payload = {
            "source": "dewu_h5_and_app",
            "updated_at": datetime.now(VN_TZ).strftime("%Y-%m-%d %H:%M:%S"),
            "count": len(out_list),
            "items": out_list,
        }
        os.makedirs(ASSETS_DIR, exist_ok=True)
        with open(OUTPUT_JSON, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        self.log(f"H5 extracted {len(built)} items (+{new_count} new, total={len(out_list)}) -> {OUTPUT_JSON}")
        return payload

    def crawl_h5_offers(self, seed_url, max_pages=10):
        """Follow linked nezha-plus offer IDs starting from seed_url and extract all products."""
        import requests as _req
        from collections import deque

        headers = {
            "User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile/15E148"
        }
        visited = set()
        queue = deque([seed_url])
        pages_done = 0

        while queue and pages_done < max_pages:
            u = queue.popleft()
            m_id = re.search(r"nezha-plus/[^/]+/([a-f0-9]{24})", u)
            pid = m_id.group(1) if m_id else u
            if pid in visited:
                continue
            visited.add(pid)
            pages_done += 1

            try:
                html = _req.get(u, headers=headers, timeout=20).text
            except Exception as e:
                self.log(f"Failed {pid}: {e}")
                continue

            tm = re.search(r"<title>(.*?)</title>", html)
            page_title = (tm.group(1).strip() if tm else "") or "Brand Offer"
            self.fetch_h5_offer(u, offer_tag=page_title, merge_existing=True)

            # Discover linked nezha-plus offer IDs
            for linked_id in re.findall(r"nezha-plus/(?:detail|R79L764Y372)/([a-f0-9]{24})", html):
                if linked_id not in visited:
                    queue.append(f"https://m.domigawu.cn/nezha-plus/R79L764Y372/{linked_id}?_server=remix")

        self.log(f"Crawl complete: visited {pages_done} offer pages.")

    def deep_fetch_h5(self, url, tabs=None, scrolls_per_tab=3, merge_existing=True):
        """
        Use headless Chrome (Playwright) to open m.domigawu.cn, click category/brand tabs,
        scroll to trigger `componentsDelivery` pagination, and capture all loaded products.
        """
        from playwright.sync_api import sync_playwright

        if tabs is None:
            tabs = ["精选", "潮鞋", "潮服", "跑步鞋", "卫衣", "夹克", "羽绒服"]

        captured_items = {}
        dec = json.JSONDecoder()

        def ingest_json_text(txt, tag):
            for m in re.finditer(r'\{"skuId":\d+,"spuId":\d+', txt):
                try:
                    obj, _ = dec.raw_decode(txt, m.start())
                    spu = str(obj.get("spuId"))
                    if spu not in captured_items:
                        obj["_tag"] = tag
                        captured_items[spu] = obj
                except Exception:
                    pass

        self.log(f"Opening {url[:75]}... in headless Chrome to capture all tabs & pagination...")
        current_tag = {"val": "精选"}

        with sync_playwright() as p:
            browser = p.chromium.launch(channel="chrome", headless=True)
            ctx = browser.new_context(
                viewport={"width": 390, "height": 844},
                user_agent="Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1",
            )
            page = ctx.new_page()

            def on_resp(resp):
                if "componentsDelivery" in resp.url or "firstPageDelivery" in resp.url:
                    try:
                        ingest_json_text(resp.text(), current_tag["val"])
                    except Exception:
                        pass

            page.on("response", on_resp)
            page.goto(url, wait_until="domcontentloaded", timeout=30000)
            page.wait_for_timeout(2500)
            ingest_json_text(page.content(), "精选")

            for tab in tabs:
                current_tag["val"] = tab
                try:
                    loc = page.get_by_text(tab, exact=True)
                    if loc.count() > 0:
                        loc.first.click()
                        page.wait_for_timeout(1400)
                except Exception:
                    pass
                for _ in range(scrolls_per_tab):
                    page.mouse.wheel(0, 1800)
                    page.wait_for_timeout(1000)
                self.log(f"  Tab '{tab}': total captured={len(captured_items)} unique SPUs")

            browser.close()

        existing = {}
        if merge_existing and os.path.exists(OUTPUT_JSON):
            try:
                with open(OUTPUT_JSON, "r", encoding="utf-8") as f:
                    prev_d = json.load(f)
                    prev_items = json.loads(base64.b64decode(prev_d["items_b64"]).decode("utf-8")) if "items_b64" in prev_d else prev_d.get("items", [])
                    for it in prev_items:
                        if (it.get("price_rmb") or 0) > 0:
                            existing[it["id"]] = it
            except Exception:
                pass

        built = self._build_h5_items(captured_items, url, "Brand Sale")
        new_count = sum(1 for k in built if k not in existing)
        existing.update(built)

        out_list = list(existing.values())
        out_list.sort(key=lambda x: x.get("scraped_at", ""), reverse=True)

        DEWU_BRAND_CODES = {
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
        aliases = sorted(((n, c) for c, ns in DEWU_BRAND_CODES.items() for n in ns), key=lambda x: len(x[0]), reverse=True)
        for it in out_list:
            codes = set(it.get("brand_codes") or [])
            for fld in ("title", "title_vi", "brand_name"):
                val = it.get(fld)
                if not val:
                    continue
                val = unicodedata.normalize("NFKC", str(val).replace("\xa0", " "))
                for alias, code in aliases:
                    pat = re.compile((r"(?<![A-Za-z0-9])" + re.escape(alias) + r"(?![A-Za-z0-9])") if (alias.isascii() and len(alias) <= 4) else re.escape(alias), re.I)
                    if pat.search(val):
                        codes.add(code)
                        val = pat.sub(f"#{code}", val)
                it[fld] = val
            it["brand_codes"] = sorted(codes)
            if codes:
                it["brand_name"] = f"#{sorted(codes)[0]}"

        payload = {
            "source": "brand_offers_h5",
            "updated_at": datetime.now(VN_TZ).strftime("%d/%m/%Y %H:%M"),
            "count": len(out_list),
            "items_b64": base64.b64encode(json.dumps(out_list, ensure_ascii=False, separators=(",", ":")).encode("utf-8")).decode("ascii"),
        }
        os.makedirs(ASSETS_DIR, exist_ok=True)
        with open(OUTPUT_JSON, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))
        self.log(f"Deep H5 saved {len(out_list)} masked & encoded items (+{new_count} new) -> {OUTPUT_JSON}")
        return payload


def start_local_server(port=8765):
    class QuietHandler(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, directory=REPO_DIR, **kwargs)

        def log_message(self, format, *args):
            pass

    httpd = socketserver.TCPServer(("127.0.0.1", port), QuietHandler)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    return httpd


def launch_gui():
    import tkinter as tk
    from tkinter import scrolledtext, ttk

    bot = None
    server_started = {"on": False}

    root = tk.Tk()
    root.title("得物 (Poizon) Bridge — Order Trung Việt")
    root.geometry("680x560")
    root.configure(bg="#f5f5f7")

    frm_top = tk.Frame(root, bg="#f5f5f7", padx=14, pady=10)
    frm_top.pack(fill="x")

    tk.Label(
        frm_top,
        text="得物 (Poizon) Desktop Controller (No Chinese Needed)",
        font=("Segoe UI", 13, "bold"),
        bg="#f5f5f7",
        fg="#1d1d1f",
    ).pack(anchor="w")

    frm_ctrl = tk.Frame(root, bg="#f5f5f7", padx=14, pady=4)
    frm_ctrl.pack(fill="x")

    tk.Label(frm_ctrl, text="Search Keyword:", bg="#f5f5f7").grid(row=0, column=0, sticky="w")
    ent_search = tk.Entry(frm_ctrl, width=26, font=("Segoe UI", 10))
    ent_search.insert(0, "Nike Carhartt")
    ent_search.grid(row=0, column=1, padx=6)

    tk.Label(frm_ctrl, text="Offer Tag:", bg="#f5f5f7").grid(row=0, column=2, sticky="w", padx=(10, 0))
    ent_tag = tk.Entry(frm_ctrl, width=18, font=("Segoe UI", 10))
    ent_tag.insert(0, "Brand Offer")
    ent_tag.grid(row=0, column=3, padx=6)

    tk.Label(frm_ctrl, text="Scrolls:", bg="#f5f5f7").grid(row=1, column=0, sticky="w", pady=6)
    ent_scrolls = tk.Entry(frm_ctrl, width=8, font=("Segoe UI", 10))
    ent_scrolls.insert(0, "4")
    ent_scrolls.grid(row=1, column=1, sticky="w", padx=6, pady=6)

    txt_log = scrolledtext.ScrolledText(root, height=18, font=("Consolas", 9), bg="#ffffff", fg="#1d1d1f")
    txt_log.pack(fill="both", expand=True, padx=14, pady=8)

    def log(msg):
        txt_log.after(0, lambda: (txt_log.insert("end", msg + "\n"), txt_log.see("end")))

    def get_bot():
        nonlocal bot
        if bot is None:
            log("Initializing OCR & Translator (first run takes ~3s)...")
            bot = DewuBot(log_fn=log)
        return bot

    def run_bg(fn):
        threading.Thread(target=fn, daemon=True).start()

    def on_scan():
        def job():
            try:
                b = get_bot()
                rect, _img, items = b.scan_screen()
                log(f"--- Screen Scan ({rect['width']}x{rect['height']}) ---")
                for it in items[:25]:
                    zh = it["text"]
                    en = UI_DICT.get(zh) or b.translate_vi(zh)
                    log(f"  ({it['cx']:3d},{it['cy']:4d}) {zh}  ->  {en}")
            except Exception as e:
                log(f"ERROR: {e}")
        run_bg(job)

    def on_search():
        kw = ent_search.get().strip()
        if not kw:
            return
        run_bg(lambda: get_bot().search_keyword(kw))

    def on_scrape():
        tag = ent_tag.get().strip() or "Brand Offer"
        try:
            sc = int(ent_scrolls.get().strip())
        except ValueError:
            sc = 4
        run_bg(lambda: get_bot().scrape_feed(scrolls=sc, offer_tag=tag))

    def on_back():
        run_bg(lambda: (
            (lambda w: get_bot().click_rel(w[2], 32, 22) if w else log("Window not found"))(find_dewu_window())
        ))

    def on_preview():
        if not server_started["on"]:
            start_local_server(8765)
            server_started["on"] = True
            log("Local test server started at http://127.0.0.1:8765/dewu-test.html")
        webbrowser.open("http://127.0.0.1:8765/dewu-test.html")

    frm_btn = tk.Frame(root, bg="#f5f5f7", padx=14, pady=6)
    frm_btn.pack(fill="x")
    ttk.Button(frm_btn, text="1. Scan & Translate Screen", command=on_scan).pack(side="left", padx=4)
    ttk.Button(frm_btn, text="2. Search in App", command=on_search).pack(side="left", padx=4)
    ttk.Button(frm_btn, text="3. Auto-Scrape Feed", command=on_scrape).pack(side="left", padx=4)
    ttk.Button(frm_btn, text="Back (←)", command=on_back).pack(side="left", padx=4)
    ttk.Button(frm_btn, text="4. Open Local Test Site", command=on_preview).pack(side="right", padx=4)

    root.mainloop()


def main():
    parser = argparse.ArgumentParser(description="得物 (Poizon) Desktop Bridge & Scraper")
    parser.add_argument("--scan", action="store_true", help="Scan and translate current screen")
    parser.add_argument("--url", type=str, help="Fetch m.domigawu.cn H5 offer URL directly")
    parser.add_argument("--deep-h5", type=str, help="Deep-fetch all tabs & pagination on m.domigawu.cn via Chrome")
    parser.add_argument("--crawl-h5", type=str, help="Crawl seed m.domigawu.cn URL and all linked offer pages")
    parser.add_argument("--max-pages", type=int, default=10, help="Max linked H5 pages to crawl")
    parser.add_argument("--click", type=str, help="Click a Chinese/English text on screen")
    parser.add_argument("--search", type=str, help="Search a keyword in 得物 app")
    parser.add_argument("--scrape", action="store_true", help="Scrape current feed into assets/dewu-offers.json")
    parser.add_argument("--scrolls", type=int, default=3, help="Number of scrolls when scraping")
    parser.add_argument("--tag", type=str, default="Brand Offer", help="Offer tag label")
    parser.add_argument("--serve", action="store_true", help="Start local test server on port 8765")
    args = parser.parse_args()

    if not any([args.scan, args.url, args.deep_h5, args.crawl_h5, args.click, args.search, args.scrape, args.serve]):
        launch_gui()
        return

    bot = DewuBot()
    if args.deep_h5:
        bot.deep_fetch_h5(args.deep_h5, scrolls_per_tab=args.scrolls)
    if args.crawl_h5:
        bot.crawl_h5_offers(args.crawl_h5, max_pages=args.max_pages)
    if args.url:
        bot.fetch_h5_offer(args.url, offer_tag=args.tag)
    if args.scan:
        rect, _img, items = bot.scan_screen()
        print(f"Window: {rect}")
        for it in items:
            zh = it["text"]
            tr = UI_DICT.get(zh) or bot.translate_vi(zh)
            print(f"({it['cx']:3d},{it['cy']:4d}) {zh} -> {tr}")
    if args.click:
        bot.click_text(args.click)
        time.sleep(1.5)
    if args.search:
        bot.search_keyword(args.search)
    if args.scrape:
        bot.scrape_feed(scrolls=args.scrolls, offer_tag=args.tag)
    if args.serve:
        print("Serving local test site at http://127.0.0.1:8765/dewu-test.html (Ctrl+C to stop)")
        start_local_server(8765)
        webbrowser.open("http://127.0.0.1:8765/dewu-test.html")
        while True:
            time.sleep(1)


if __name__ == "__main__":
    main()
