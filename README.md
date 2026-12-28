# Order Trung Việt 1:1 Boutique · Website

Official static website for **Order Trung Việt 1:1 Boutique** (Taobao, 1688, Xianyu, Poizon order concierge to Ho Chi Minh City + 1-on-1 Coaching & AI Website creation).

## Live URLs
- **Main Website:** https://lanhoang0802-boop.github.io/order-trung-viet/
- **Real Haul Album:** https://lanhoang0802-boop.github.io/order-trung-viet/album.html
- **GitHub Repository:** https://github.com/lanhoang0802-boop/order-trung-viet

---

## Project Structure

```text
order-trung-viet/
├── index.html                    # Main landing page (Section 1: Order 1:1, Section 2: Coaching & AI Web)
├── album.html                    # Real haul gallery (randomly shuffles 24 of 301 Google Photos URLs per load)
├── README.md                     # This handover & continuation guide
└── assets/
    ├── album-urls.js             # 301 public image URLs extracted from the Google Photos album
    └── images/
        ├── bg-horse-light.png    # Silver-white 3D horse (Light section background)
        ├── bg-horse-dark.png     # Matte-black & orange 3D horse (Dark section background)
        ├── studio-sneaker-unboxing.jpg
        ├── parcel-unboxed.jpg
        ├── ai-workspace-dark.jpg
        └── haul-01.jpg .. haul-24.jpg   # Local fallback photos for album.html
```

---

## Design & Technical Architecture

- **Color Palette:** Apple-inspired **White (`#ffffff` / `#f5f5f7`) · Matte Black (`#0d0d0f`) · Warm Orange (`#ff5500`)**.
- **60fps Light ↔ Matte Black Transition:** Uses GPU-composited CSS `transition` (`0.65s cubic-bezier(0.25, 0.1, 0.25, 1)`) toggled when `#coaching-ai` enters the viewport, plus compositor-only `translate3d` vertical parallax on the two 3D horse layers.
- **Frosted Glass Cards:** Translucent `.story-card`, `.compare-card`, and `.cta-box` (`backdrop-filter: saturate(150%) blur(8px)`) with crisp multi-layer halo text-shadows for readability.
- **Scroll Behavior:** `history.scrollRestoration = 'manual'` + `window.scrollTo(0, 0)` resets the page cleanly to the top on every refresh.
- **Real Haul Album (`album.html`):** Loads `window.ALBUM_URLS` from `assets/album-urls.js`, Fisher-Yates shuffles all 301 URLs on every page load/button click, and displays 24 random photos with lightbox zoom and automatic local `haul-XX.jpg` fallback.

---

## Contact Details Configured in `index.html`

- **Phone / Zalo:** `0773612793` (`https://zalo.me/0773612793` & `tel:0773612793`)
- **Facebook Profile:** `https://www.facebook.com/leon.pham.775208/`
- **Facebook Messenger:** `https://m.me/leon.pham.775208`
- **Google Photos Album:** `https://photos.app.goo.gl/RHTohVFYaMuX36Q9A`

---

## How to Continue Working on Another PC

### 1. Clone the Repository
```bash
git clone https://github.com/lanhoang0802-boop/order-trung-viet.git
cd order-trung-viet
```
Open `index.html` directly in any browser (no build step, Node.js, or bundler required).

### 2. Common Updates
- **Edit prices, text, or contact links:** Update `index.html` directly.
- **Refresh Google Photos URLs in `assets/album-urls.js`:** Run this Python snippet if you add new photos to the public Google Photos album:
  ```bash
  python -c "import urllib.request, re, json; req = urllib.request.Request('https://photos.app.goo.gl/RHTohVFYaMuX36Q9A', headers={'User-Agent': 'Mozilla/5.0'}); html = urllib.request.urlopen(req, timeout=15).read().decode('utf-8', 'ignore'); urls = list(dict.fromkeys(re.findall(r'https://lh3\.googleusercontent\.com/pw/[A-Za-z0-9_-]+', html))); open('assets/album-urls.js', 'w').write('window.ALBUM_URLS = ' + json.dumps(urls) + ';'); print('Updated', len(urls), 'URLs')"
  ```

### 3. Deploy Changes
Any commit pushed to the `main` branch automatically triggers **GitHub Pages** to rebuild and update `https://lanhoang0802-boop.github.io/order-trung-viet/` within ~1 minute:
```bash
git add .
git commit -m "Update website content"
git push origin main
```
