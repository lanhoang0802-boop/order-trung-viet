"""Resilient Chinese -> Vietnamese batch translator shared by Szwego & Dewu sync scripts.

Design goals:
- Never loses an entire batch when line counts mismatch (recursively splits down to single items).
- Rotates across multiple Google Translate endpoints with gentle pacing & exponential backoff on HTTP 429.
- Validates that CJK characters were actually translated so raw Chinese never poisons `title_vi` or caches.
"""
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request

CJK_RE = re.compile(r"[\u4e00-\u9fff]")


def cjk_count(text: str) -> int:
    return len(CJK_RE.findall(text or ""))


def needs_translation(orig: str, vi: str) -> bool:
    """Return True if `orig` contains Chinese and `vi` is missing or still largely untranslated."""
    orig_s = (orig or "").strip()
    if not orig_s:
        return False
    orig_cjk = cjk_count(orig_s)
    if orig_cjk == 0:
        return False
    vi_s = (vi or "").strip()
    if not vi_s or vi_s == orig_s:
        return True
    vi_cjk = cjk_count(vi_s)
    if orig_cjk >= 4 and vi_cjk >= max(4, int(orig_cjk * 0.55)):
        return True
    return False


def _call_gtx_single(host: str, text: str, sl: str = "zh-CN", timeout: int = 15) -> str:
    url = f"https://{host}/translate_a/single?client=gtx&sl={sl}&tl=vi&dt=t"
    body = urllib.parse.urlencode({"q": text}).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
            "Content-Type": "application/x-www-form-urlencoded; charset=utf-8",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = json.loads(r.read().decode("utf-8"))
    return "".join(seg[0] for seg in data[0] if seg and seg[0])


def _call_clients5_t(text: str, sl: str = "zh-CN", timeout: int = 15) -> str:
    url = f"https://clients5.google.com/translate_a/t?client=dict-chrome-ex&sl={sl}&tl=vi"
    body = urllib.parse.urlencode({"q": text}).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
            "Content-Type": "application/x-www-form-urlencoded; charset=utf-8",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = json.loads(r.read().decode("utf-8"))
    if isinstance(data, list) and data:
        if isinstance(data[0], str):
            return data[0]
        if isinstance(data[0], list) and data[0]:
            return str(data[0][0])
    raise ValueError("Unexpected clients5 response")


PROVIDERS = (
    ("gtx", lambda txt, sl: _call_gtx_single("translate.googleapis.com", txt, sl=sl)),
    ("clients5_t", lambda txt, sl: _call_clients5_t(txt, sl=sl)),
    ("clients5_gtx", lambda txt, sl: _call_gtx_single("clients5.google.com", txt, sl=sl)),
)


class ResilientViTranslator:
    def __init__(self, sl: str = "zh-CN", pause_sec: float = 0.25):
        self.sl = sl
        self.pause_sec = pause_sec
        self._rr = 0
        self._cooldown_until = {name: 0.0 for name, _ in PROVIDERS}

    def translate_text(self, text: str) -> str:
        last_err = None
        for attempt in range(4):
            now = time.time()
            # Try providers in round-robin order, skipping ones currently on cooldown
            ordered = []
            for i in range(len(PROVIDERS)):
                idx = (self._rr + i) % len(PROVIDERS)
                name, fn = PROVIDERS[idx]
                if self._cooldown_until[name] <= now:
                    ordered.append((idx, name, fn))
            if not ordered:
                wait = max(0.5, min(self._cooldown_until.values()) - now)
                time.sleep(min(wait, 6.0))
                ordered = [(i, PROVIDERS[i][0], PROVIDERS[i][1]) for i in range(len(PROVIDERS))]

            for idx, name, fn in ordered:
                try:
                    out = fn(text, self.sl)
                    self._rr = (idx + 1) % len(PROVIDERS)
                    if self.pause_sec > 0:
                        time.sleep(self.pause_sec)
                    return out
                except urllib.error.HTTPError as e:
                    last_err = e
                    if e.code in (429, 403, 503):
                        self._cooldown_until[name] = time.time() + (12.0 * (attempt + 1))
                except Exception as e:
                    last_err = e
                    self._cooldown_until[name] = time.time() + 3.0
            time.sleep(min(1.5 * (attempt + 1), 6.0))
        raise RuntimeError(f"All translation providers failed: {last_err}")

    def translate_chunk(self, clean_texts: list) -> list:
        """Translate a list of cleaned single-line strings, recursively splitting on line mismatch."""
        if not clean_texts:
            return []
        joined = "\n".join(clean_texts)
        try:
            out = self.translate_text(joined)
        except Exception:
            if len(clean_texts) == 1:
                return [None]
            mid = len(clean_texts) // 2
            return self.translate_chunk(clean_texts[:mid]) + self.translate_chunk(clean_texts[mid:])

        if len(clean_texts) == 1:
            vi = out.replace("\n", " ").strip()
            return [vi if not needs_translation(clean_texts[0], vi) else None]

        parts = [p.strip() for p in out.split("\n") if p.strip()]
        if len(parts) == len(clean_texts):
            return [
                (vi if not needs_translation(orig, vi) else None)
                for orig, vi in zip(clean_texts, parts)
            ]

        # Line count mismatch -> split in half so we never discard the whole batch
        mid = len(clean_texts) // 2
        return self.translate_chunk(clean_texts[:mid]) + self.translate_chunk(clean_texts[mid:])


def translate_strings_vi(
    texts: list,
    max_chars_per_item: int = 260,
    max_batch_items: int = 12,
    max_batch_chars: int = 1700,
    sl: str = "zh-CN",
    pause_sec: float = 0.2,
    log_prefix: str = "[Translate]",
) -> dict:
    """Translate a list of unique Chinese strings -> dict[orig_text, vi_text] (only valid translations)."""
    unique = []
    seen = set()
    for t in texts:
        s = (t or "").strip()
        if s and s not in seen and cjk_count(s) > 0:
            seen.add(s)
            unique.append(s)
    if not unique:
        return {}

    cleaned = [re.sub(r"\s+", " ", s)[:max_chars_per_item].strip() for s in unique]

    # Build size-bounded batches
    batches = []
    cur_orig, cur_clean, cur_len = [], [], 0
    for orig, cln in zip(unique, cleaned):
        if cur_orig and (len(cur_orig) >= max_batch_items or cur_len + len(cln) + 1 > max_batch_chars):
            batches.append((cur_orig, cur_clean))
            cur_orig, cur_clean, cur_len = [], [], 0
        cur_orig.append(orig)
        cur_clean.append(cln)
        cur_len += len(cln) + 1
    if cur_orig:
        batches.append((cur_orig, cur_clean))

    print(f"{log_prefix} Translating {len(unique)} unique titles in {len(batches)} batches...", flush=True)
    translator = ResilientViTranslator(sl=sl, pause_sec=pause_sec)
    result = {}
    t0 = time.time()
    for bi, (b_orig, b_clean) in enumerate(batches, 1):
        translated = translator.translate_chunk(b_clean)
        for orig, vi in zip(b_orig, translated):
            if vi:
                result[orig] = vi
        if bi % 20 == 0 or bi == len(batches):
            print(
                f"{log_prefix} Progress {bi}/{len(batches)} batches -> {len(result)}/{len(unique)} translated ({time.time() - t0:.1f}s)",
                flush=True,
            )
    return result
