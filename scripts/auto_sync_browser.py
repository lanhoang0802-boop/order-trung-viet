"""Automated Szwego Catalog Sync, Uncapped New-Item Counter & GitHub Publisher.

Features:
- Uses Szwego's cursor-paginated JSON API (`/album/personal/all` with `pageTimestamp`)
  and respects `tagId` query params (e.g., Mắt kính `tagList=[74962527]`).
- Counts EVERY new valid item detected per shop even past `MAX_PER_SHOP` (500)
  so every run reports exact `new_detected`, `new_synced`, `missed_over_cap`,
  and per-day totals (`today` & `yesterday` in VN UTC+7).
- Writes structured reports to stdout, `GITHUB_STEP_SUMMARY`,
  `assets/sync-report.json` (last 30 runs), and `assets/SYNC_REPORT.md`.
- Supports `--backfill N`, `--count-only`, `--max-per-shop N`, and `--no-push`.
- Prunes items older than 60 days; caps total index at 15,000 items.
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
REPORT_JSON_PATH = os.path.join(REPO_DIR, "assets", "sync-report.json")
REPORT_MD_PATH = os.path.join(REPO_DIR, "assets", "SYNC_REPORT.md")
GITHUB_REPO = "lanhoang0802-boop/order-trung-viet"
GITHUB_TOKEN = os.getenv("GITHUB_TOKEN", "")

TZ_VN = timezone(timedelta(hours=7))
FETCH_DAYS = 10
MAX_PER_SHOP = 500
MAX_SCAN_PAGES = 100  # ~3,200 items/shop ceiling for uncapped new-item detection
RETENTION_DAYS = 60
MAX_TOTAL = 15000
MAX_REPORT_HISTORY = 30

SPAM_PATTERNS = (
    "add friends", "qr code", "wechat", "whatsapp", "telegram", "viber",
    "cross-border wholesale", "our main markets include", "wholesale business",
    "二维码", "扫码", "加微信", "加微", "加v", "微信号", "相册共享",
    "wgstores.com", "wecatalog.cn", "yupoo.com", "szwego.com",
)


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


def sync_shop_api(
    page,
    shop: dict,
    known_ids: set,
    shop_cutoff_ms: int,
    retention_cutoff_ms: int,
    sync_cap: int,
    backfill_target: int = 0,
    max_scan_pages: int = MAX_SCAN_PAGES,
):
    """Fetch & count new items via Szwego's cursor-paginated JSON API.

    Continues lightweight counting past `sync_cap` until hitting `known_ids`
    or `shop_cutoff_ms` (up to `max_scan_pages`), so we get exact `new_detected`
    vs `new_synced` and per-day counts.
    """
    tag_id = extract_tag_id(shop.get("url", ""))
    captured_new = []
    updated_existing = []
    new_detected_ids = set()
    daily_seen_ids = {}  # YYYY-MM-DD -> set(item_id)
    seen_local = set()
    cursor_ts = ""
    pages_scanned = 0
    scan_truncated = False
    api_error = None
    first_page_max_ts = 0
    consecutive_zero_new_pages = 0

    for page_num in range(1, max_scan_pages + 1):
        res = fetch_api_page(page, shop["id"], tag_id, cursor_ts)
        if not isinstance(res, dict) or res.get("errcode") != 0:
            # Refresh session on this shop's URL once if needed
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

        # Identify newest timestamp on page 1 so older top-pinned posts on page 1
        # (which sometimes lack is_top/top_flag) never prematurely halt paging.
        if page_num == 1:
            for raw in items:
                t = int(raw.get("time_stamp") or raw.get("update_time") or 0)
                if t > first_page_max_ts:
                    first_page_max_ts = t

        saw_newest_on_p1 = (page_num > 1)
        chrono_count = 0
        chrono_new = 0
        chrono_known = 0
        chrono_older = 0
        min_chrono_ts = None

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
            if not is_p1_pinned and parsed["timestamp"]:
                min_chrono_ts = parsed["timestamp"] if min_chrono_ts is None else min(min_chrono_ts, parsed["timestamp"])
            if parsed["timestamp"] and parsed["timestamp"] < retention_cutoff_ms:
                if not is_p1_pinned:
                    chrono_count += 1
                    chrono_older += 1
                continue
            if parsed["id"] in seen_local:
                continue
            seen_local.add(parsed["id"])

            if not is_p1_pinned:
                chrono_count += 1
                daily_seen_ids.setdefault(parsed["date"], set()).add(parsed["id"])

            if parsed["id"] in known_ids:
                if len(updated_existing) < 64:
                    updated_existing.append(parsed)
                if not is_p1_pinned:
                    chrono_known += 1
            elif backfill_target > 0:
                if not is_p1_pinned:
                    chrono_new += 1
                new_detected_ids.add(parsed["id"])
                if len(captured_new) < backfill_target:
                    captured_new.append(parsed)
            elif not parsed["timestamp"] or parsed["timestamp"] >= shop_cutoff_ms:
                if not is_p1_pinned:
                    chrono_new += 1
                new_detected_ids.add(parsed["id"])
                if len(captured_new) < sync_cap:
                    captured_new.append(parsed)
            else:
                if not is_p1_pinned:
                    chrono_older += 1

        # Decide whether to stop paging
        if backfill_target > 0:
            if len(captured_new) >= backfill_target:
                break
        else:
            if chrono_count > 0:
                if chrono_new == 0:
                    consecutive_zero_new_pages += 1
                    past_or_at_cutoff = (min_chrono_ts is not None and min_chrono_ts <= shop_cutoff_ms)
                    if chrono_older == chrono_count:
                        break
                    if chrono_known > 0 and past_or_at_cutoff:
                        break
                    if consecutive_zero_new_pages >= 2 and chrono_known == chrono_count:
                        break
                else:
                    consecutive_zero_new_pages = 0

        pg = result.get("pagination") or {}
        next_ts = str(pg.get("pageTimestamp") or "")
        if not pg.get("isLoadMore") or not next_ts or next_ts == cursor_ts:
            break
        cursor_ts = next_ts

        if page_num == max_scan_pages:
            scan_truncated = True

    return {
        "captured_new": captured_new,
        "updated_existing": updated_existing,
        "new_detected": len(new_detected_ids),
        "new_synced": len(captured_new),
        "missed_over_cap": max(0, len(new_detected_ids) - len(captured_new)),
        "scan_truncated": scan_truncated,
        "pages_scanned": pages_scanned,
        "daily_seen_ids": daily_seen_ids,
        "api_error": api_error,
    }


def load_report_history():
    if os.path.exists(REPORT_JSON_PATH):
        try:
            with open(REPORT_JSON_PATH, "r", encoding="utf-8") as f:
                d = json.load(f)
            if isinstance(d, dict) and isinstance(d.get("runs"), list):
                return d
        except Exception:
            pass
    return {"runs": []}


def fmt_count(n: int, truncated: bool = False, plus_sign: bool = False) -> str:
    prefix = "+" if plus_sign else ""
    suffix = "+" if truncated else ""
    return f"{prefix}{n:,}{suffix}"


def write_reports(run_report: dict, summary_md: str):
    history = load_report_history()
    runs = [run_report] + history.get("runs", [])
    history["latest"] = run_report
    history["runs"] = runs[:MAX_REPORT_HISTORY]

    with open(REPORT_JSON_PATH, "w", encoding="utf-8") as f:
        json.dump(history, f, ensure_ascii=False, indent=2)

    md_lines = [
        "# Báo cáo Auto-Sync Szwego",
        "",
        summary_md.strip(),
        "",
        "## Lịch sử các lần Auto-Sync gần đây",
        "",
        "| Thời gian (VN) | Cap/shop | Mới phát hiện | Đã sync | Bỏ qua (>cap) | Tổng kho | Shop vượt cap |",
        "|---|---:|---:|---:|---:|---:|---|",
    ]
    for r in history["runs"][:15]:
        t = r.get("run_at_vn", "")
        cap = r.get("max_per_shop", MAX_PER_SHOP)
        det = fmt_count(r.get("total_detected", 0), r.get("any_truncated", False))
        syn = fmt_count(r.get("total_synced", 0), plus_sign=True)
        mis = fmt_count(r.get("total_missed", 0), r.get("any_truncated", False))
        tot = f"{r.get('total_stored', 0):,}"
        over = ", ".join(r.get("shops_over_cap") or []) or "Không"
        md_lines.append(f"| {t} | {cap} | {det} | {syn} | {mis} | {tot} | {over} |")

    with open(REPORT_MD_PATH, "w", encoding="utf-8") as f:
        f.write("\n".join(md_lines) + "\n")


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

    for rel_path in ("assets/catalog-index.json", "assets/sync-report.json", "assets/SYNC_REPORT.md"):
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
    parser.add_argument("--backfill", type=int, default=0, help="Fetch N older items per shop below existing ones")
    parser.add_argument("--max-per-shop", type=int, default=MAX_PER_SHOP, help="Sync cap per shop per run")
    parser.add_argument("--max-scan-pages", type=int, default=MAX_SCAN_PAGES, help="Max API pages to scan per shop for uncapped counting")
    parser.add_argument("--count-only", action="store_true", help="Scan and print report without modifying catalog-index.json")
    parser.add_argument("--no-push", action="store_true")
    args = parser.parse_args()

    sync_cap = max(1, args.max_per_shop)
    data = load_index()
    existing_items = data.get("items", [])
    known_ids = {it["id"] for it in existing_items}

    now_utc = datetime.now(timezone.utc)
    now_vn = now_utc.astimezone(TZ_VN)
    today_str = now_vn.strftime("%Y-%m-%d")
    yesterday_str = (now_vn - timedelta(days=1)).strftime("%Y-%m-%d")
    default_fetch_cutoff_ms = int((now_utc - timedelta(days=FETCH_DAYS)).timestamp() * 1000)
    retention_cutoff_ms = int((now_utc - timedelta(days=RETENTION_DAYS)).timestamp() * 1000)

    # Track newest timestamp & existing stored IDs per shop/day for accurate cumulative daily totals
    newest_by_shop = {}
    stored_daily_by_shop = {}  # shop_id -> {date_str: set(item_id)}
    for it in existing_items:
        sid = it.get("shop_id")
        ts = it.get("timestamp") or 0
        dt = it.get("date") or ""
        if sid:
            if ts > newest_by_shop.get(sid, 0):
                newest_by_shop[sid] = ts
            if dt in (today_str, yesterday_str):
                stored_daily_by_shop.setdefault(sid, {}).setdefault(dt, set()).add(it["id"])

    all_new = []
    all_refreshed = []
    shop_reports = []
    summary_rows = [
        f"| Shop Link | Mới phát hiện | Đã sync (cap {sync_cap}) | Bỏ qua (>cap) | Hôm nay ({today_str[5:]}) | Hôm qua ({yesterday_str[5:]}) | Trang quét | Đánh giá |",
        "|---|---:|---:|---:|---:|---:|---:|---|",
    ]

    with sync_playwright() as p:
        browser = launch_browser(p)
        context = browser.new_context(
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
            viewport={"width": 1280, "height": 900},
        )
        page = context.new_page()
        try:
            # Establish guest session cookie on Szwego once
            if data.get("shops"):
                page.goto(data["shops"][0]["url"], wait_until="domcontentloaded", timeout=25000)
                page.wait_for_timeout(3000)

            for shop in data["shops"]:
                sid = shop["id"]
                shop_cutoff_ms = newest_by_shop.get(sid) or default_fetch_cutoff_ms
                res = sync_shop_api(
                    page=page,
                    shop=shop,
                    known_ids=known_ids,
                    shop_cutoff_ms=shop_cutoff_ms,
                    retention_cutoff_ms=retention_cutoff_ms,
                    sync_cap=sync_cap,
                    backfill_target=args.backfill,
                    max_scan_pages=args.max_scan_pages,
                )

                stored_days = stored_daily_by_shop.get(sid, {})
                today_ids = stored_days.get(today_str, set()) | res["daily_seen_ids"].get(today_str, set())
                yest_ids = stored_days.get(yesterday_str, set()) | res["daily_seen_ids"].get(yesterday_str, set())

                det = res["new_detected"]
                syn = res["new_synced"]
                mis = res["missed_over_cap"]
                trunc = res["scan_truncated"]

                if res["api_error"]:
                    status = f"❌ Lỗi API ({res['api_error']})"
                elif mis > 0 or trunc:
                    status = f"⚠️ Vượt cap {sync_cap} (thiếu {fmt_count(mis, trunc, plus_sign=True)})"
                else:
                    status = f"✅ Đủ (≤ {sync_cap})"

                det_s = fmt_count(det, trunc)
                syn_s = fmt_count(syn, plus_sign=True)
                mis_s = fmt_count(mis, trunc) if (mis > 0 or trunc) else "0"
                today_s = fmt_count(len(today_ids), trunc and len(res["daily_seen_ids"].get(today_str, set())) > 0)
                yest_s = fmt_count(len(yest_ids), trunc and len(res["daily_seen_ids"].get(yesterday_str, set())) > 0)

                print(
                    f"{shop['name']}: detected={det_s} | synced={syn_s} | missed={mis_s} "
                    f"| today({today_str})={today_s} | yesterday({yesterday_str})={yest_s} "
                    f"| pages={res['pages_scanned']} | {status}",
                    flush=True,
                )
                summary_rows.append(
                    f"| {shop['name']} | {det_s} | {syn_s} | {mis_s} | {today_s} | {yest_s} | {res['pages_scanned']} | {status} |"
                )

                shop_reports.append({
                    "shop_id": sid,
                    "shop_name": shop["name"],
                    "new_detected": det,
                    "new_synced": syn,
                    "missed_over_cap": mis,
                    "scan_truncated": trunc,
                    "pages_scanned": res["pages_scanned"],
                    "today_date": today_str,
                    "today_count": len(today_ids),
                    "yesterday_date": yesterday_str,
                    "yesterday_count": len(yest_ids),
                    "status": status,
                    "api_error": res["api_error"],
                })

                all_new.extend(res["captured_new"])
                all_refreshed.extend(res["updated_existing"])
        finally:
            context.close()
            browser.close()

    total_detected = sum(r["new_detected"] for r in shop_reports)
    total_synced = sum(r["new_synced"] for r in shop_reports)
    total_missed = sum(r["missed_over_cap"] for r in shop_reports)
    any_truncated = any(r["scan_truncated"] for r in shop_reports)
    shops_over_cap = [r["shop_name"] for r in shop_reports if r["missed_over_cap"] > 0 or r["scan_truncated"]]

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
        f"- **Giới hạn sync mỗi shop (`MAX_PER_SHOP`):** `{sync_cap}` SP/lần (tối đa quét `{args.max_scan_pages}` trang ≈ `{args.max_scan_pages * 32:,}` SP/shop để đếm chính xác)",
        f"- **Tổng mới phát hiện:** `{fmt_count(total_detected, any_truncated)}` | **Đã sync lần này:** `{fmt_count(total_synced, plus_sign=True)}` (thêm mới ròng `{net_added:+d}`) | **Bỏ qua do cap:** `{fmt_count(total_missed, any_truncated)}`",
        f"- **Tổng sản phẩm trong kho (60 ngày):** `{len(sorted_items):,}` SP",
        f"- **Shop vượt giới hạn {sync_cap}:** {', '.join(f'**{s}**' for s in shops_over_cap) if shops_over_cap else 'Không có (tất cả đều đủ)'}",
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

    # Translate any item missing title_vi (zh-CN -> vi) in batches via gtx
    to_translate = [it for it in sorted_items if it.get("title") and not it.get("title_vi")]
    if to_translate:
        print(f"Translating {len(to_translate)} items to Vietnamese...", flush=True)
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

    # Universal Rule: Mask ONLY core brand trademarks (#001-#048);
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
    data["rules"] = {
        "fetch_days": FETCH_DAYS,
        "max_per_shop": sync_cap,
        "retention_days": RETENTION_DAYS,
        "max_total": MAX_TOTAL,
    }
    data["generated_at"] = run_at_vn

    with open(INDEX_PATH, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    print(f"Saved {len(sorted_items)} encoded items (pruned > {RETENTION_DAYS} days).", flush=True)

    run_report = {
        "run_at_vn": run_at_vn,
        "run_at_utc": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "max_per_shop": sync_cap,
        "max_scan_pages": args.max_scan_pages,
        "total_detected": total_detected,
        "total_synced": total_synced,
        "net_added": net_added,
        "total_missed": total_missed,
        "any_truncated": any_truncated,
        "total_stored": len(sorted_items),
        "shops_over_cap": shops_over_cap,
        "shops": shop_reports,
    }
    write_reports(run_report, summary_md)
    print(f"Saved sync reports to {REPORT_JSON_PATH} and {REPORT_MD_PATH}.", flush=True)

    if not args.no_push:
        push_to_github()


if __name__ == "__main__":
    main()
