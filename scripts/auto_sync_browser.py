"""Automated Szwego Catalog Sync — Gap-Free Watermark + 6,000 Shared Pool + Daily Analytics.

Features:
- Gap-free chronological sync: each shop tracks `synced_watermark_ms` (newest continuously
  synced timestamp in DB). Unsynced items above the watermark are sorted OLDEST -> NEWEST
  and synced upward, so if a run hits the pool limit today, the next run resumes seamlessly
  from the exact watermark with ZERO gaps.
- Dynamic Shared Pool (`TOTAL_POOL = 6000` items/run): scans all 6 shops first, then
  allocates the 6,000-item pool via max-min fair water-filling. Unused quota from lighter
  shops automatically transfers to heavier shops that need more.
- Exact backlog reporting: every run reports `Cần sync`, `Pool cấp`, `Đã sync`,
  `Còn chưa sync`, `Sync đến (VN)`, `Hôm nay`, `Hôm qua`, and `TB / ngày` (7-day average).
- Persists 30-day `daily_history` in `assets/sync-report.json` and renders a 7-day
  daily volume + average/day breakdown in `assets/SYNC_REPORT.md` & `GITHUB_STEP_SUMMARY`.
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
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from playwright.sync_api import sync_playwright

REPO_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
INDEX_PATH = os.path.join(REPO_DIR, "assets", "catalog-index.json")
REPORT_JSON_PATH = os.path.join(REPO_DIR, "assets", "sync-report.json")
REPORT_MD_PATH = os.path.join(REPO_DIR, "assets", "SYNC_REPORT.md")
GITHUB_REPO = "lanhoang0802-boop/order-trung-viet"
GITHUB_TOKEN = os.getenv("GITHUB_TOKEN", "")

TZ_VN = timezone(timedelta(hours=7))
TOTAL_POOL = 6000         # Shared sync pool across all 6 links per run
MAX_SCAN_PAGES = 260      # ~8,320 items/shop ceiling for exact gap-free scanning
WATERMARK_OVERLAP_MS = 60_000  # 60s overlap tolerance for same-second batch posts
RETENTION_DAYS = 60
MAX_TOTAL = 15000
MAX_REPORT_HISTORY = 30
MAX_DAILY_HISTORY = 30

SPAM_PATTERNS = (
    "add friends", "qr code", "wechat", "whatsapp", "telegram", "viber",
    "cross-border wholesale", "our main markets include", "wholesale business",
    "clothing wholesale", "we can cooperate", "do wholesale", "hope to cooperate",
    "buôn bán sỉ", "bán buôn quần áo", "chuyên buôn bán sỉ", "cơ hội hợp tác", "hợp tác với bạn",
    "二维码", "扫码", "扫一扫", "长按识别", "加微信", "加微", "加v", "微信号", "相册共享",
    "接单号", "换接单", "新接单", "备用号", "防失联", "加我新", "加新号", "换新号",
    "客服号", "加客服", "添加好友", "加好友", "扫下方", "扫下面", "好友满", "已满人",
    "转新号", "微信已满", "号已满", "老号满", "新微信", "备用微信", "下单微信", "客服微信",
    "微商相册", "一键转发", "杂货号", "必加哦", "招代理", "诚招代理", "免费招代理",
    "重要通知", "通知:", "通知：", "公告:", "公告：", "售后截止", "停售后",
    "拒绝虚高报价", "批量订单", "包装款式齐全", "更多品牌包装可咨询",
    "wgstores.com", "wecatalog.cn", "yupoo.com", "szwego.com",
)

QR_SKIP_TITLE_RE = re.compile(r"(?:尺码对照表|尺码表|尺码数据|生产工序|大货实拍|尺寸表)", re.I)
QR_CONTACT_RE = re.compile(
    r"(?:wechat|weixin|u\.wechat|qq\.com|qm\.qq|wa\.me|whatsapp|t\.me|telegram|"
    r"szwego|wecatalog|wgstores|yupoo|alipay|line\.me|zalo|qr\.)",
    re.I,
)


def _qr_area_ratio(pos, w: int, h: int) -> float:
    pts = [
        (pos.top_left.x, pos.top_left.y),
        (pos.top_right.x, pos.top_right.y),
        (pos.bottom_right.x, pos.bottom_right.y),
        (pos.bottom_left.x, pos.bottom_left.y),
    ]
    area = 0.5 * abs(
        sum(pts[i][0] * pts[(i + 1) % 4][1] - pts[(i + 1) % 4][0] * pts[i][1] for i in range(4))
    )
    return area / float(max(1, w * h))


def _is_qr_image_url(url: str):
    """Download an image and return (decoded_text, area_ratio) if it contains a real contact/prominent QR."""
    if not url:
        return None
    try:
        import io
        from PIL import Image
        import zxingcpp
    except ImportError:
        return None
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        raw = urllib.request.urlopen(req, timeout=6).read()
        im = Image.open(io.BytesIO(raw))
        im.thumbnail((800, 800))
        w, h = im.size
        hits = zxingcpp.read_barcodes(im, formats=zxingcpp.BarcodeFormat.QRCode)
        for r in hits:
            txt = (r.text or "").strip()
            if not txt:
                continue
            ratio = _qr_area_ratio(r.position, w, h)
            # Only block if QR payload is a contact/WeChat/social/album link OR QR occupies >=6% of image
            if QR_CONTACT_RE.search(txt) or ratio >= 0.06:
                return (txt[:100], round(ratio, 3))
    except Exception:
        return None
    return None


def filter_qr_image_items(items: list):
    """Visually scan suspicious new posts (<=2 images OR no-price <=4 images) and drop any QR code posts."""
    if not items:
        return items, []
    try:
        import PIL.Image  # noqa: F401
        import zxingcpp   # noqa: F401
    except ImportError:
        print("[QR-Scan] pillow/zxing-cpp not installed; skipping visual QR scan.", flush=True)
        return items, []

    candidates = []
    for it in items:
        imgs = it.get("images") or ([it.get("image")] if it.get("image") else [])
        title = (it.get("title") or "").strip()
        if not imgs or QR_SKIP_TITLE_RE.search(title):
            continue
        if len(imgs) <= 2 or (not it.get("price_rmb") and len(imgs) <= 4):
            candidates.append(it)

    if not candidates:
        return items, []

    t0 = time.time()
    dropped_ids = {}

    def check_item(it):
        imgs = it.get("images") or ([it.get("image")] if it.get("image") else [])
        for u in imgs[:2]:
            hit = _is_qr_image_url(u)
            if hit:
                return (it["id"], it.get("search_code"), it.get("shop_name"), hit[0], hit[1])
        return None

    with ThreadPoolExecutor(max_workers=10) as ex:
        for res in ex.map(check_item, candidates):
            if res:
                dropped_ids[res[0]] = res

    if dropped_ids:
        for _, code, sname, qr_txt, ratio in dropped_ids.values():
            print(f"  [QR-BLOCK] {sname} | code={code} | area={ratio*100:.1f}% | payload={qr_txt}", flush=True)

    kept = [it for it in items if it["id"] not in dropped_ids]
    dropped = [it for it in items if it["id"] in dropped_ids]
    print(
        f"[QR-Scan] Scanned {len(candidates)} candidate posts in {time.time() - t0:.1f}s -> blocked {len(dropped)} QR posts.",
        flush=True,
    )
    return kept, dropped


def load_index():
    with open(INDEX_PATH, "r", encoding="utf-8") as f:
        d = json.load(f)
    if "items" not in d and d.get("items_b64"):
        raw = base64.b64decode(d["items_b64"]).decode("utf-8")
        d["items"] = json.loads(raw)
    return d


def to_full_res(url: str) -> str:
    return url.split("?")[0] if url else ""


def extract_tag_id(shop_url: str) -> str:
    m = re.search(r"[?&]tagId=(\d+)", shop_url or "")
    return m.group(1) if m else ""


def fmt_ts_vn(ts_ms: int) -> str:
    if not ts_ms:
        return "—"
    return datetime.fromtimestamp(ts_ms / 1000, tz=TZ_VN).strftime("%d/%m %H:%M")


MINUS_PRE_RE = re.compile(r"(?:➖|减)\s*$", re.I)
BOX_ADDON_PRE_RE = re.compile(r"(?:礼盒|包装|配盒|鞋盒|防尘袋|运费|邮费|不配)\s*(?:➖|➕|\+|\-|加|减|补)?\s*$", re.I)
BOX_ADDON_POST_RE = re.compile(r"^\s*(?:包装|礼盒|配盒|鞋盒|运费|邮费)", re.I)
BARE_NON_PRICE_POST_RE = re.compile(r"^\s*(?:新款|新色|最新|早春|早秋|高帮|低帮|周年|代|版)", re.I)

PRICE_PATS = (
    ("bare_leading", re.compile(r"^[\s🇨🇳🔥✨⭐💥🎁🎉👉✅📌•·❤️🌟⚡]*(\d{2,4})(?!\d|\s*(?:年|款|春夏|秋冬|冬季|夏季|春季|秋季|SS|FW|cm|mm|g|克|斤|码|色|号|%|折|件|双|支|针|蓬|ml|ML|L|kg|KG|寸|度|天|个|条|套|米|万|千|百|\.|/|x|X|×|\*|—|-|~))(?=\s|[\u4e00-\u9fff]|【|\[|\(|（|《)", re.I)),
    ("prefix_P",     re.compile(r"(?:(?<=#\d{3})|(?<![A-Za-z0-9]))P\s*(\d{2,5})(?!\d)", re.I)),
    ("prefix_curr",  re.compile(r"(?:💰|¥|￥)\s*P?\s*(\d{2,5})(?!\d)", re.I)),
    ("suffix_curr",  re.compile(r"(?<!\d)(\d{2,5})\s*(?:💰|¥|￥)(?!\d)", re.I)),
    ("kw_price",     re.compile(r"(?:特价|秒杀|清仓|福利|现价|特惠|出厂价?|批发价?|拿货价?)\s*[:：¥￥💰pP得]?\s*(\d{2,5})(?!\d)", re.I)),
)


def extract_price_rmb(it: dict, title: str):
    for key in ("price", "wholesale_price", "personal_price", "goods_price"):
        val = it.get(key)
        if val:
            m = re.search(r"(\d+(?:\.\d+)?)", str(val))
            if m and float(m.group(1)) > 0:
                return float(m.group(1))
    if not title:
        return None
    t = title.strip()
    candidates = []
    for label, pat in PRICE_PATS:
        for m in pat.finditer(t):
            pre = t[max(0, m.start() - 14):m.start()]
            post = t[m.end():m.end() + 10]
            v = float(m.group(1))
            if 2020 <= v <= 2030:
                continue
            if label != "bare_leading":
                if MINUS_PRE_RE.search(pre):
                    continue
                if v <= 35 and (BOX_ADDON_PRE_RE.search(pre) or BOX_ADDON_POST_RE.match(post)):
                    continue
            else:
                if not (30 <= v <= 3000):
                    continue
                if BARE_NON_PRICE_POST_RE.match(post):
                    continue
            if not (10 <= v <= 50000):
                continue
            prio = 0 if label != "bare_leading" else 1
            candidates.append((m.start(), prio, v))
    if not candidates:
        return None
    candidates.sort(key=lambda x: (x[0], x[1]))
    return candidates[0][2]


def extract_search_code(it: dict, title: str, item_id: str) -> str:
    for key in ("mark_code", "goodsNum", "goods_num", "search_code", "commodity_code", "item_no"):
        val = it.get(key)
        if val is not None and str(val).strip():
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
        datetime.fromtimestamp(ts / 1000, tz=TZ_VN).strftime("%Y-%m-%d")
        if ts else datetime.now(TZ_VN).strftime("%Y-%m-%d")
    )
    title = (it.get("title") or "").strip()
    low = title.lower()
    if not title:
        return None
    if any(p in low for p in SPAM_PATTERNS):
        return None
    if len(re.sub(r"https?://\S+", "", title).strip()) < 10 and not extract_price_rmb(it, title):
        return None
    if it.get("is_top") or it.get("top_flag") == 1 or it.get("isTop") == 1:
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


def allocate_shared_pool(needs: dict, total_pool: int) -> dict:
    """Max-min fair water-filling allocation of `total_pool` across shops.

    Shops needing less than their equal share get 100% of their need and donate
    all leftover quota to heavier shops automatically.
    """
    alloc = {sid: 0 for sid in needs}
    remaining = max(0, int(total_pool))
    active = [sid for sid, need in needs.items() if need > 0]

    while remaining > 0 and active:
        share = remaining // len(active)
        if share == 0:
            # Distribute final remainder (< len(active)) one-by-one
            for sid in active:
                if remaining <= 0:
                    break
                if alloc[sid] < needs[sid]:
                    alloc[sid] += 1
                    remaining -= 1
            break

        next_active = []
        any_satisfied = False
        for sid in active:
            left_need = needs[sid] - alloc[sid]
            if left_need <= share:
                alloc[sid] += left_need
                remaining -= left_need
                any_satisfied = True
            else:
                next_active.append(sid)

        if not any_satisfied:
            # Every remaining active shop needs > share; split remaining evenly
            base = remaining // len(next_active)
            rem = remaining % len(next_active)
            for idx, sid in enumerate(next_active):
                give = min(needs[sid] - alloc[sid], base + (1 if idx < rem else 0))
                alloc[sid] += give
                remaining -= give
            break
        active = next_active

    return alloc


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


def fetch_api_page(page, album_id: str, tag_id: str, cursor_ts: str):
    return page.evaluate(
        """async ([albumId, tagId, cursorTs]) => {
            const tagParam = tagId ? `&tagList=${encodeURIComponent('[' + tagId + ']')}` : '';
            const u = `/album/personal/all?albumId=${encodeURIComponent(albumId)}${tagParam}&searchValue=&searchImg=&startDate=&endDate=&sourceId=&slipType=1&timestamp=${encodeURIComponent(cursorTs || '')}&requestDataType=`;
            const r = await fetch(u, { credentials: 'include' });
            return await r.json();
        }""",
        [album_id, tag_id, cursor_ts],
    )


def scan_shop_above_watermark(
    page,
    shop: dict,
    known_ids: set,
    watermark_ms: int,
    retention_cutoff_ms: int,
    max_scan_pages: int = MAX_SCAN_PAGES,
):
    """Scan a shop from newest down to `watermark_ms` (with 60s overlap tolerance).

    Returns ALL unseen valid items above the watermark sorted OLDEST -> NEWEST so
    the caller can allocate shared-pool quota bottom-up with ZERO chronological gaps.
    """
    tag_id = extract_tag_id(shop.get("url", ""))
    effective_floor_ms = max(retention_cutoff_ms, watermark_ms - WATERMARK_OVERLAP_MS) if watermark_ms else retention_cutoff_ms

    unsynced_items = []
    updated_existing = []
    daily_seen_ids = {}  # YYYY-MM-DD -> set(valid item_id)
    seen_local = set()
    cursor_ts = ""
    pages_scanned = 0
    scan_truncated = False
    api_error = None
    first_page_max_ts = 0
    max_chrono_ts = 0

    for page_num in range(1, max_scan_pages + 1):
        res = fetch_api_page(page, shop["id"], tag_id, cursor_ts)
        if not isinstance(res, dict) or res.get("errcode") != 0:
            if page_num == 1:
                page.goto(shop["url"], wait_until="domcontentloaded", timeout=25000)
                page.wait_for_timeout(3000)
                res = fetch_api_page(page, shop["id"], tag_id, cursor_ts)
            if not isinstance(res, dict) or res.get("errcode") != 0:
                api_error = (res.get("errmsg") or res.get("errcode")) if isinstance(res, dict) else "invalid_json"
                break

        result = res.get("result") or {}
        items = result.get("items") or []
        if not items:
            break
        pages_scanned = page_num

        if page_num == 1:
            for raw in items:
                t = int(raw.get("time_stamp") or raw.get("update_time") or 0)
                if t > first_page_max_ts:
                    first_page_max_ts = t

        saw_newest_on_p1 = (page_num > 1)
        chrono_count = 0
        chrono_older = 0

        for raw in items:
            raw_ts = int(raw.get("time_stamp") or raw.get("update_time") or 0)
            is_p1_pinned = False
            if page_num == 1 and not saw_newest_on_p1:
                if raw_ts >= first_page_max_ts - 60_000:
                    saw_newest_on_p1 = True
                elif raw_ts and first_page_max_ts and raw_ts < first_page_max_ts - 3600_000:
                    is_p1_pinned = True

            parsed = parse_item(raw, shop)
            if not parsed:
                continue
            if parsed["id"] in seen_local:
                continue
            seen_local.add(parsed["id"])

            t = parsed["timestamp"]
            if not is_p1_pinned and t > max_chrono_ts:
                max_chrono_ts = t

            above_floor = (not t) or (t >= effective_floor_ms)
            if not is_p1_pinned:
                chrono_count += 1
                if not above_floor:
                    chrono_older += 1
                else:
                    daily_seen_ids.setdefault(parsed["date"], set()).add(parsed["id"])

            if not above_floor:
                continue

            if parsed["id"] in known_ids:
                if len(updated_existing) < 64:
                    updated_existing.append(parsed)
            else:
                unsynced_items.append(parsed)

        # Stop cleanly once the chronological feed crosses below our watermark floor
        if chrono_count > 0 and chrono_older == chrono_count:
            break

        pg = result.get("pagination") or {}
        next_ts = str(pg.get("pageTimestamp") or "")
        if not pg.get("isLoadMore") or not next_ts or next_ts == cursor_ts:
            break
        cursor_ts = next_ts

        if page_num == max_scan_pages:
            scan_truncated = True

    # Sort OLDEST -> NEWEST so we ALWAYS sync continuously upward from watermark!
    unsynced_items.sort(key=lambda x: (x.get("timestamp") or 0, x.get("id") or ""))

    return {
        "unsynced_asc": unsynced_items,
        "updated_existing": updated_existing,
        "daily_seen_ids": daily_seen_ids,
        "max_chrono_ts": max_chrono_ts,
        "pages_scanned": pages_scanned,
        "scan_truncated": scan_truncated,
        "api_error": api_error,
    }


def load_report_history():
    if os.path.exists(REPORT_JSON_PATH):
        try:
            with open(REPORT_JSON_PATH, "r", encoding="utf-8") as f:
                d = json.load(f)
            if isinstance(d, dict):
                d.setdefault("runs", [])
                d.setdefault("daily_history", {})
                return d
        except Exception:
            pass
    return {"runs": [], "daily_history": {}}


def fmt_count(n: int, truncated: bool = False, plus_sign: bool = False) -> str:
    prefix = "+" if plus_sign else ""
    suffix = "+" if truncated else ""
    return f"{prefix}{n:,}{suffix}"


def compute_daily_averages(daily_history: dict, shop_names: list, today_str: str):
    """Compute 7-day average posts/day per shop using recent completed days (excluding partial today)."""
    all_dates = sorted(daily_history.keys(), reverse=True)
    completed_dates = [dt for dt in all_dates if dt < today_str][:7]
    use_dates = completed_dates if completed_dates else all_dates[:7]
    avg_by_shop = {}
    for sn in shop_names:
        vals = [int((daily_history.get(dt) or {}).get(sn, 0)) for dt in use_dates]
        avg_by_shop[sn] = round(sum(vals) / len(vals), 1) if vals else 0.0
    return avg_by_shop, use_dates


def write_reports(run_report: dict, summary_md: str, daily_history: dict, shop_names: list, today_str: str):
    history = load_report_history()
    runs = [run_report] + history.get("runs", [])
    # Keep newest MAX_DAILY_HISTORY dates in daily_history
    trimmed_daily = {k: daily_history[k] for k in sorted(daily_history.keys(), reverse=True)[:MAX_DAILY_HISTORY]}

    history["latest"] = run_report
    history["runs"] = runs[:MAX_REPORT_HISTORY]
    history["daily_history"] = trimmed_daily

    with open(REPORT_JSON_PATH, "w", encoding="utf-8") as f:
        json.dump(history, f, ensure_ascii=False, indent=2)

    # Build 7-day daily upload volume table for weekly average analysis
    avg_by_shop, completed_dates = compute_daily_averages(trimmed_daily, shop_names, today_str)
    recent_dates = sorted(trimmed_daily.keys(), reverse=True)[:7]

    daily_md = [
        "## Thống kê SP đăng mỗi ngày (7 ngày gần nhất)",
        "",
        f"_Trung bình/ngày tính trên **{len(completed_dates)} ngày đã trọn vẹn** gần nhất (không tính ngày hôm nay chưa hết ngày)._",
        "",
        "| Ngày (VN) | " + " | ".join(shop_names) + " | Tổng ngày |",
        "|---|" + "---:|" * len(shop_names) + "---:|",
    ]
    for dt in recent_dates:
        row_map = trimmed_daily.get(dt) or {}
        vals = [int(row_map.get(sn, 0)) for sn in shop_names]
        label = f"{dt} (hôm nay)" if dt == today_str else dt
        daily_md.append(f"| {label} | " + " | ".join(f"{v:,}" for v in vals) + f" | **{sum(vals):,}** |")

    avg_vals = [avg_by_shop.get(sn, 0.0) for sn in shop_names]
    daily_md.append(
        "| **TB / ngày** | "
        + " | ".join(f"**{v:,.1f}**" for v in avg_vals)
        + f" | **{sum(avg_vals):,.1f}** |"
    )

    md_lines = [
        "# Báo cáo Auto-Sync Szwego",
        "",
        summary_md.strip(),
        "",
        "\n".join(daily_md),
        "",
        "## Lịch sử các lần Auto-Sync gần đây",
        "",
        "| Thời gian (VN) | Pool | Cần sync | Đã sync | Còn chưa sync | Tổng kho | Shop còn tồn đọng |",
        "|---|---:|---:|---:|---:|---:|---|",
    ]
    for r in history["runs"][:15]:
        t = r.get("run_at_vn", "")
        pool = r.get("total_pool", r.get("max_per_shop", TOTAL_POOL))
        trunc = r.get("any_truncated", False)
        det = fmt_count(r.get("total_detected", 0), trunc and r.get("total_detected", 0) > 0)
        syn = fmt_count(r.get("total_synced", 0), plus_sign=True)
        rem_val = r.get("total_unsynced", r.get("total_missed", 0))
        rem = fmt_count(rem_val, trunc and rem_val > 0)
        tot = f"{r.get('total_stored', 0):,}"
        over = ", ".join(r.get("shops_over_cap") or []) or "Không"
        md_lines.append(f"| {t} | {pool:,} | {det} | {syn} | {rem} | {tot} | {over} |")

    with open(REPORT_MD_PATH, "w", encoding="utf-8") as f:
        f.write("\n".join(md_lines) + "\n")


def translate_items_vi(items_to_translate: list):
    if not items_to_translate:
        return
    print(f"Translating {len(items_to_translate)} items to Vietnamese...", flush=True)

    def gtx_translate(text: str) -> str:
        url = "https://translate.googleapis.com/translate_a/single?client=gtx&sl=zh-CN&tl=vi&dt=t"
        body = urllib.parse.urlencode({"q": text}).encode("utf-8")
        req = urllib.request.Request(url, data=body, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=15) as r:
            res = json.loads(r.read().decode("utf-8"))
        return "".join(seg[0] for seg in res[0] if seg[0])

    batches = [items_to_translate[i:i + 15] for i in range(0, len(items_to_translate), 15)]

    def run_batch(chunk):
        joined = "\n###\n".join(it["title"][:260].replace("\n", " ") for it in chunk)
        for attempt in range(2):
            try:
                out = gtx_translate(joined)
                parts = [x.strip() for x in out.split("###")]
                if len(parts) == len(chunk):
                    for it, vi in zip(chunk, parts):
                        it["title_vi"] = vi
                    time.sleep(0.12)
                    return len(chunk)
            except Exception:
                time.sleep(0.5 * (attempt + 1))
        return 0

    done = 0
    with ThreadPoolExecutor(max_workers=2) as ex:
        for count in ex.map(run_batch, batches):
            done += count
    print(f"Translated {done}/{len(items_to_translate)} items.", flush=True)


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

    for rel_path in ("assets/catalog-index.json", "assets/sync-report.json", "assets/SYNC_REPORT.md", "assets/version.json"):
        abs_path = os.path.join(REPO_DIR, rel_path)
        if not os.path.exists(abs_path):
            continue
        with open(abs_path, "rb") as f:
            b64 = base64.b64encode(f.read()).decode("ascii")
        sha = None
        try:
            sha = gh(f"contents/{rel_path}")["sha"]
        except Exception:
            pass
        payload = {"message": f"Auto-sync {rel_path}", "content": b64, "branch": "main"}
        if sha:
            payload["sha"] = sha
        res = gh(f"contents/{rel_path}", method="PUT", body=payload)
        print(f"Pushed {rel_path} to GitHub:", res["commit"]["sha"])


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--total-pool", type=int, default=TOTAL_POOL, help="Shared total sync pool across all 6 shops per run")
    parser.add_argument("--max-scan-pages", type=int, default=MAX_SCAN_PAGES, help="Max API pages to scan per shop (32 items/page)")
    parser.add_argument("--count-only", action="store_true", help="Scan and print report without modifying catalog-index.json")
    parser.add_argument("--no-push", action="store_true")
    args = parser.parse_args()

    total_pool = max(1, args.total_pool)
    data = load_index()
    existing_items = data.get("items", [])
    known_ids = {it["id"] for it in existing_items}
    shops = data.get("shops", [])
    shop_names = [s["name"] for s in shops]

    now_utc = datetime.now(timezone.utc)
    now_vn = now_utc.astimezone(TZ_VN)
    today_str = now_vn.strftime("%Y-%m-%d")
    yesterday_dt = (now_vn - timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    yesterday_str = yesterday_dt.strftime("%Y-%m-%d")
    yesterday_start_ms = int(yesterday_dt.timestamp() * 1000)
    retention_cutoff_ms = int((now_utc - timedelta(days=RETENTION_DAYS)).timestamp() * 1000)

    # Seed daily_history from previous report + existing stored items in catalog-index.json
    prev_report = load_report_history()
    daily_history = {k: dict(v) for k, v in (prev_report.get("daily_history") or {}).items()}
    stored_daily_by_shop = {}  # shop_id -> {date_str: set(item_id)}
    for it in existing_items:
        sid = it.get("shop_id")
        sn = it.get("shop_name")
        dt = it.get("date") or ""
        if sid and dt:
            stored_daily_by_shop.setdefault(sid, {}).setdefault(dt, set()).add(it["id"])
    for s in shops:
        for dt, id_set in stored_daily_by_shop.get(s["id"], {}).items():
            daily_history.setdefault(dt, {})
            daily_history[dt][s["name"]] = max(int(daily_history[dt].get(s["name"], 0)), len(id_set))

    # PHASE 1: Scan all 6 shops above their continuous watermark (or yesterday 00:00 VN on first catch-up)
    scan_results = {}
    with sync_playwright() as p:
        browser = launch_browser(p)
        context = browser.new_context(
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
            viewport={"width": 1280, "height": 900},
        )
        page = context.new_page()
        try:
            if shops:
                page.goto(shops[0]["url"], wait_until="domcontentloaded", timeout=25000)
                page.wait_for_timeout(3000)

            for shop in shops:
                sid = shop["id"]
                wm = int(shop.get("synced_watermark_ms") or 0)
                # First run without watermark: catch up from yesterday 00:00 VN;
                # Steady state: resume strictly from continuous watermark (gap-free!)
                scan_wm = wm if wm > 0 else yesterday_start_ms
                res = scan_shop_above_watermark(
                    page=page,
                    shop=shop,
                    known_ids=known_ids,
                    watermark_ms=scan_wm,
                    retention_cutoff_ms=retention_cutoff_ms,
                    max_scan_pages=args.max_scan_pages,
                )
                scan_results[sid] = (scan_wm, res)
                print(
                    f"[Scan] {shop['name']}: unsynced={len(res['unsynced_asc']):,}{'+' if res['scan_truncated'] else ''} "
                    f"| pages={res['pages_scanned']} | wm={fmt_ts_vn(scan_wm)}",
                    flush=True,
                )
        finally:
            context.close()
            browser.close()

    # PHASE 2: Dynamically allocate the shared 6,000 pool across all 6 shops
    needs = {s["id"]: len(scan_results[s["id"]][1]["unsynced_asc"]) for s in shops}
    pool_alloc = allocate_shared_pool(needs, total_pool)

    # PHASE 3: Select OLDEST unsynced items first up to allocated quota & advance watermarks gap-free
    all_new = []
    all_refreshed = []
    shop_reports = []

    for shop in shops:
        sid = shop["id"]
        sn = shop["name"]
        scan_wm, res = scan_results[sid]
        unsynced_asc = res["unsynced_asc"]
        quota = pool_alloc[sid]
        selected = unsynced_asc[:quota]
        remaining_items = unsynced_asc[quota:]

        selected_ids = {it["id"] for it in selected}
        post_known = known_ids | selected_ids

        # Advance continuous watermark gap-free!
        old_wm = int(shop.get("synced_watermark_ms") or 0)
        if res["api_error"]:
            new_wm = old_wm
        elif len(remaining_items) == 0 and not res["scan_truncated"]:
            # Fully caught up to newest post on this shop!
            new_wm = max(old_wm, res["max_chrono_ts"], selected[-1]["timestamp"] if selected else 0)
        elif selected:
            # Partially caught up from oldest -> newest: move watermark cleanly to newest synced item
            new_wm = max(old_wm, selected[-1].get("timestamp") or 0)
        else:
            new_wm = old_wm

        if not args.count_only and new_wm > 0:
            shop["synced_watermark_ms"] = new_wm
            shop["synced_watermark_vn"] = fmt_ts_vn(new_wm)

        # Update persistent daily_history with exact observed valid counts per calendar day
        stored_days = stored_daily_by_shop.get(sid, {})
        all_observed_dates = set(res["daily_seen_ids"].keys()) | {today_str, yesterday_str}
        for dt in all_observed_dates:
            union_ids = stored_days.get(dt, set()) | res["daily_seen_ids"].get(dt, set())
            if union_ids or dt in (today_str, yesterday_str):
                daily_history.setdefault(dt, {})
                daily_history[dt][sn] = max(int(daily_history[dt].get(sn, 0)), len(union_ids))

        all_today = stored_days.get(today_str, set()) | res["daily_seen_ids"].get(today_str, set())
        all_yest = stored_days.get(yesterday_str, set()) | res["daily_seen_ids"].get(yesterday_str, set())

        today_total = max(len(all_today), int((daily_history.get(today_str) or {}).get(sn, 0)))
        today_synced = len(all_today & post_known)
        unsynced_today = sum(1 for x in remaining_items if x.get("date") == today_str)

        yest_total = max(len(all_yest), int((daily_history.get(yesterday_str) or {}).get(sn, 0)))
        yest_synced = len(all_yest & post_known)
        unsynced_yest = sum(1 for x in remaining_items if x.get("date") == yesterday_str)

        all_new.extend(selected)
        all_refreshed.extend(res["updated_existing"])

        shop_reports.append({
            "shop_id": sid,
            "shop_name": sn,
            "new_detected": len(unsynced_asc),
            "pool_allocated": quota,
            "new_synced": len(selected),
            "unsynced_remaining": len(remaining_items),
            "missed_over_cap": len(remaining_items),
            "unsynced_today": unsynced_today,
            "unsynced_yesterday": unsynced_yest,
            "watermark_vn": fmt_ts_vn(new_wm),
            "watermark_ms": new_wm,
            "scan_truncated": res["scan_truncated"],
            "pages_scanned": res["pages_scanned"],
            "today_date": today_str,
            "today_synced": today_synced,
            "today_count": today_total,
            "yesterday_date": yesterday_str,
            "yesterday_synced": yest_synced,
            "yesterday_count": yest_total,
            "api_error": res["api_error"],
        })

    # Compute 7-day daily averages per shop and attach to report rows
    avg_by_shop, avg_dates = compute_daily_averages(daily_history, shop_names, today_str)
    summary_rows = [
        f"| Shop Link | Cần sync | Pool cấp | Đã sync | Còn chưa sync | Sync đến (VN) | Hôm nay ({today_str[5:]}) | Hôm qua ({yesterday_str[5:]}) | TB/ngày ({len(avg_dates)}d) | Đánh giá |",
        "|---|---:|---:|---:|---:|---|---:|---:|---:|---|",
    ]
    for r in shop_reports:
        sn = r["shop_name"]
        avg_d = avg_by_shop.get(sn, 0.0)
        r["avg_per_day"] = avg_d
        r["avg_days_counted"] = len(avg_dates)

        det = r["new_detected"]
        syn = r["new_synced"]
        rem = r["unsynced_remaining"]
        trunc = r["scan_truncated"]

        if r["api_error"]:
            status = f"❌ Lỗi API ({r['api_error']})"
        elif rem > 0 or trunc:
            status = f"⚠️ Còn {fmt_count(rem, trunc)} (mai sync tiếp từ {r['watermark_vn']})"
        else:
            status = "✅ Up to date 100%"
        r["status"] = status

        det_s = fmt_count(det, trunc and det > 0)
        syn_s = fmt_count(syn, plus_sign=True)
        rem_s = fmt_count(rem, trunc) if (rem > 0 or trunc) else "0"
        today_s = f"{r['today_synced']:,}/{fmt_count(r['today_count'], trunc and r['today_count'] > 0)}"
        yest_s = f"{r['yesterday_synced']:,}/{fmt_count(r['yesterday_count'], trunc and r['yesterday_count'] > 0)}"
        summary_rows.append(
            f"| {sn} | {det_s} | {r['pool_allocated']:,} | {syn_s} | **{rem_s}** | {r['watermark_vn']} | {today_s} | {yest_s} | {avg_d:,.1f} | {status} |"
        )

    total_detected = sum(r["new_detected"] for r in shop_reports)
    total_synced = sum(r["new_synced"] for r in shop_reports)
    total_unsynced = sum(r["unsynced_remaining"] for r in shop_reports)
    any_truncated = any(r["scan_truncated"] for r in shop_reports)
    shops_over_cap = [
        f"{r['shop_name']} (còn {fmt_count(r['unsynced_remaining'], r['scan_truncated'])})"
        for r in shop_reports
        if r["unsynced_remaining"] > 0 or r["scan_truncated"]
    ]

    qr_dropped = []
    if not args.count_only and all_new:
        all_new, qr_dropped = filter_qr_image_items(all_new)

    merged = {it["id"]: it for it in existing_items}
    old_vi_map = {it["id"]: it.get("title_vi", "") for it in existing_items if it.get("title_vi")}
    for it in all_refreshed + all_new:
        if it["id"] in old_vi_map and not it.get("title_vi"):
            it["title_vi"] = old_vi_map[it["id"]]
        merged[it["id"]] = it

    active_items = [
        it for it in merged.values()
        if not it.get("timestamp") or it["timestamp"] >= retention_cutoff_ms
    ]
    sorted_items = sorted(active_items, key=lambda x: x.get("timestamp", 0), reverse=True)[:MAX_TOTAL]
    net_added = len(merged) - len(existing_items)

    run_at_vn = now_vn.strftime("%d/%m/%Y %H:%M")
    summary_header = [
        f"### Báo cáo Auto-Sync Szwego — {run_at_vn} (VN)",
        "",
        f"- **Cơ chế:** Sync nối tiếp không gãy (từ watermark mới nhất tính lên) · **Tổng Pool dùng chung:** `{total_pool:,}` SP/lần (tự share giữa 6 shop)",
        f"- **Cần sync:** `{fmt_count(total_detected, any_truncated and total_detected > 0)}` | **Đã sync lần này:** `{fmt_count(total_synced, plus_sign=True)}` (thêm mới ròng `{net_added:+d}`{f', tự động chặn `{len(qr_dropped)}` ảnh QR' if qr_dropped else ''}) | **Còn chưa sync:** `{fmt_count(total_unsynced, any_truncated and total_unsynced > 0)}`",
        f"- **Tổng sản phẩm trong kho (60 ngày):** `{len(sorted_items):,}` / `{MAX_TOTAL:,}` SP",
        f"- **Shop còn tồn đọng:** {', '.join(f'**{s}**' for s in shops_over_cap) if shops_over_cap else 'Không có — tất cả 6 shop đã Up to date 100%'}",
        "",
    ]
    summary_md = "\n".join(summary_header + summary_rows) + "\n"
    print("\n" + summary_md, flush=True)

    gh_summary = os.getenv("GITHUB_STEP_SUMMARY")
    if gh_summary:
        with open(gh_summary, "a", encoding="utf-8") as sf:
            sf.write(summary_md + "\n")

    if args.count_only:
        print("Count-only mode enabled: skipped writing catalog-index.json and reports.")
        return

    # Translate any newly added items missing Vietnamese title
    to_translate = [it for it in sorted_items if it.get("title") and not it.get("title_vi")]
    translate_items_vi(to_translate)

    # Universal Rule: Mask ONLY core brand trademarks (#001-#048)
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
    compiled_aliases = [
        (
            re.compile((r"(?<![A-Za-z0-9])" + re.escape(alias) + r"(?![A-Za-z0-9])") if (alias.isascii() and len(alias) <= 4) else re.escape(alias), re.I),
            code,
        )
        for alias, code in aliases
    ]
    for it in sorted_items:
        codes = set(it.get("brand_codes") or [])
        for fld in ("title", "title_vi"):
            val = it.get(fld)
            if not val:
                continue
            val = unicodedata.normalize("NFKC", val.replace("\xa0", " "))
            for pat, code in compiled_aliases:
                if pat.search(val):
                    codes.add(code)
                    val = pat.sub(f"#{code}", val)
            it[fld] = val
        it["brand_codes"] = sorted(codes)

    data.pop("items", None)
    data["items_b64"] = base64.b64encode(
        json.dumps(sorted_items, ensure_ascii=False).encode("utf-8")
    ).decode("ascii")
    data["rules"] = {
        "total_pool": total_pool,
        "retention_days": RETENTION_DAYS,
        "max_total": MAX_TOTAL,
        "sync_mode": "gap_free_watermark_shared_pool",
    }
    data["generated_at"] = run_at_vn

    with open(INDEX_PATH, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    size_mb = os.path.getsize(INDEX_PATH) / (1024 * 1024)
    print(f"Saved {len(sorted_items)} encoded items ({size_mb:.2f} MB, pruned > {RETENTION_DAYS} days).", flush=True)

    # Also write 2-stage mobile split files: catalog-7d.json (newest 1,200 items ~3.5 MB) & catalog-archive.json (rest)
    STAGE1_COUNT = 1200
    items_7d = sorted_items[:STAGE1_COUNT]
    items_arch = sorted_items[STAGE1_COUNT:]
    for split_name, split_list in (("catalog-7d.json", items_7d), ("catalog-archive.json", items_arch)):
        split_path = os.path.join(REPO_DIR, "assets", split_name)
        split_obj = {
            "generated_at": run_at_vn,
            "count": len(split_list),
            "shops": data.get("shops", []),
            "items_b64": base64.b64encode(
                json.dumps(split_list, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            ).decode("ascii"),
        }
        with open(split_path, "w", encoding="utf-8") as sf:
            json.dump(split_obj, sf, ensure_ascii=False, separators=(",", ":"))
        sp_mb = os.path.getsize(split_path) / (1024 * 1024)
        print(f"Saved {split_name}: {len(split_list)} items ({sp_mb:.2f} MB)", flush=True)

    # Bump catalog version in assets/version.json so browsers immediately fetch new data without Ctrl+F5
    version_path = os.path.join(REPO_DIR, "assets", "version.json")
    try:
        ver_data = json.load(open(version_path, "r", encoding="utf-8")) if os.path.exists(version_path) else {}
    except Exception:
        ver_data = {}
    ver_data["catalog"] = run_at_vn
    with open(version_path, "w", encoding="utf-8") as vf:
        json.dump(ver_data, vf, ensure_ascii=False, indent=2)
        vf.write("\n")

    run_report = {
        "run_at_vn": run_at_vn,
        "run_at_utc": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "sync_mode": "gap_free_watermark_shared_pool",
        "total_pool": total_pool,
        "max_scan_pages": args.max_scan_pages,
        "total_detected": total_detected,
        "total_synced": total_synced,
        "net_added": net_added,
        "total_unsynced": total_unsynced,
        "total_missed": total_unsynced,
        "any_truncated": any_truncated,
        "total_stored": len(sorted_items),
        "catalog_size_mb": round(size_mb, 2),
        "shops_over_cap": shops_over_cap,
        "avg_per_day_7d": avg_by_shop,
        "avg_days_counted": len(avg_dates),
        "shops": shop_reports,
    }
    write_reports(run_report, summary_md, daily_history, shop_names, today_str)
    print(f"Saved sync reports to {REPORT_JSON_PATH} and {REPORT_MD_PATH}.", flush=True)

    if not args.no_push:
        push_to_github()


if __name__ == "__main__":
    main()
