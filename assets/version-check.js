// Automatic zero-Ctrl+F5 version & smart cache manager for Order Trung Viet
// Layer 1: Registers upgraded sw.js (Network-First ETag revalidation for HTML/JS/CSS)
// Layer 2: Checks assets/version.json + HEAD ETag/Last-Modified on open, BFCache restore, & tab resume
// Layer 3: Exposes window.OTV_GET_VERSION() & window.OTV_DATA_URL() so big JSONs stay cached until actually updated
(function () {
  if (typeof window === "undefined" || window.location.protocol === "file:") return;

  var scriptEl = document.currentScript;
  var SITE_ROOT = "";
  try {
    SITE_ROOT = scriptEl && scriptEl.src
      ? new URL("../", scriptEl.src).href
      : new URL("./", window.location.href).href;
  } catch (e) {
    SITE_ROOT = "/";
  }

  var VERSION_URL = new URL("assets/version.json", SITE_ROOT).href;
  var SW_URL = new URL("sw.js", SITE_ROOT).href;
  var PAGE_SIG_KEY = "otv_page_sig_v1";
  var PAGE_KEY = window.location.pathname || "/";
  var LOAD_TIME = Date.now();
  var lastCheckMs = 0;
  var reloadScheduled = false;
  var versionPromise = null;

  // Register Service Worker on every page (Network-First HTML/JS/CSS + Image Cache)
  if ("serviceWorker" in navigator) {
    try {
      navigator.serviceWorker.register(SW_URL, { scope: SITE_ROOT, updateViaCache: "none" })
        .then(function (reg) {
          if (reg && typeof reg.update === "function") {
            reg.update().catch(function () {});
          }
        })
        .catch(function () {});
    } catch (e) {}
  }

  function fetchVersionFresh() {
    var bust = Date.now();
    return fetch(VERSION_URL + "?t=" + bust, { cache: "no-store" })
      .then(function (r) { return r.ok ? r.json() : null; })
      .catch(function () { return null; });
  }

  function fetchPageTagFresh() {
    var target = window.location.pathname + window.location.search;
    return fetch(target, { method: "HEAD", cache: "no-cache", credentials: "same-origin" })
      .then(function (r) {
        if (!r.ok) return "";
        return (r.headers.get("etag") || r.headers.get("last-modified") || "").trim();
      })
      .catch(function () { return ""; });
  }

  function readSigMap() {
    try {
      return JSON.parse(localStorage.getItem(PAGE_SIG_KEY) || "{}") || {};
    } catch (e) {
      return {};
    }
  }

  function writeSigMap(map) {
    try {
      localStorage.setItem(PAGE_SIG_KEY, JSON.stringify(map));
    } catch (e) {}
  }

  function isUserBusy() {
    // Within first 8 seconds of initial load, auto-refresh silently without prompt
    if (Date.now() - LOAD_TIME < 8000) return false;
    try {
      if (window.scrollY > 260) return true;
      var active = document.activeElement;
      if (active && (active.tagName === "INPUT" || active.tagName === "TEXTAREA" || active.tagName === "SELECT")) {
        return true;
      }
      if (document.querySelector("dialog[open], .modal.open, .admin-modal.open")) return true;
    } catch (e) {}
    return false;
  }

  function forceFreshReload(newSig) {
    if (reloadScheduled) return;
    reloadScheduled = true;
    try {
      var map = readSigMap();
      map[PAGE_KEY] = newSig;
      writeSigMap(map);
      sessionStorage.setItem("otv_reloaded_" + PAGE_KEY, newSig);
    } catch (e) {}

    // Overwrite the browser's HTTP disk cache entry for this exact URL, then reload cleanly
    fetch(window.location.href, { cache: "reload", credentials: "same-origin" })
      .catch(function () {})
      .then(function () {
        window.location.reload();
      });
  }

  function showUpdateBanner(newSig) {
    if (document.getElementById("otvUpdateToast")) return;
    var bar = document.createElement("button");
    bar.id = "otvUpdateToast";
    bar.type = "button";
    bar.textContent = "✨ Có phiên bản mới · Bấm để cập nhật";
    bar.setAttribute("aria-label", "Cập nhật phiên bản mới của trang web");
    bar.style.cssText = [
      "position:fixed",
      "top:12px",
      "left:50%",
      "transform:translateX(-50%)",
      "z-index:99999",
      "background:#1d1d1f",
      "color:#fff",
      "border:1px solid rgba(255,255,255,0.16)",
      "border-radius:999px",
      "padding:9px 16px",
      "font:600 13px/1.2 -apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif",
      "box-shadow:0 8px 24px rgba(0,0,0,0.22)",
      "cursor:pointer",
      "white-space:nowrap"
    ].join(";");
    bar.addEventListener("click", function () {
      bar.textContent = "⏳ Đang cập nhật...";
      forceFreshReload(newSig);
    });
    (document.body || document.documentElement).appendChild(bar);
  }

  function checkForUpdate(force) {
    var now = Date.now();
    if (!force && now - lastCheckMs < 45000) return;
    lastCheckMs = now;

    var vProm = force ? fetchVersionFresh() : getVersion();
    Promise.all([vProm, fetchPageTagFresh()]).then(function (res) {
      var v = res[0];
      var etag = res[1];
      var uiVer = v && v.ui ? String(v.ui) : "";
      if (!uiVer && !etag) return;

      var sig = uiVer + "|" + etag;
      var map = readSigMap();
      var prevSig = map[PAGE_KEY] || "";

      if (!prevSig) {
        // First visit with version tracker: record current version without reloading
        map[PAGE_KEY] = sig;
        writeSigMap(map);
        return;
      }

      if (prevSig === sig) return;

      // Guard against any possible reload loop
      var alreadyReloaded = "";
      try { alreadyReloaded = sessionStorage.getItem("otv_reloaded_" + PAGE_KEY) || ""; } catch (e) {}
      if (alreadyReloaded === sig) {
        map[PAGE_KEY] = sig;
        writeSigMap(map);
        return;
      }

      if (isUserBusy()) {
        showUpdateBanner(sig);
      } else {
        forceFreshReload(sig);
      }
    }).catch(function () {});
  }

  function getVersion(forceFresh) {
    if (forceFresh || !versionPromise) {
      versionPromise = fetchVersionFresh();
    }
    return versionPromise;
  }

  // Expose lightweight helpers for data-driven pages (tim-nhanh, trang-boutique, brand-sales)
  window.OTV_GET_VERSION = getVersion;
  window.OTV_DATA_FETCH_ARGS = function (relPath, versionKey, forceBust) {
    return getVersion(!!forceBust).then(function (v) {
      var token = v && versionKey && v[versionKey] ? String(v[versionKey]) : "";
      if (forceBust) {
        var b = (token ? token + "_" : "") + Date.now();
        return { url: relPath + "?v=" + encodeURIComponent(b), opts: { cache: "no-store" }, ver: token };
      }
      if (token) {
        // Versioned URL: 100% fast browser cache while token is unchanged; instant fresh fetch the moment token changes!
        return { url: relPath + "?v=" + encodeURIComponent(token), opts: undefined, ver: token };
      }
      return { url: relPath, opts: { cache: "no-cache" }, ver: "" };
    });
  };
  window.OTV_CHECK_UPDATE = function () { checkForUpdate(true); };

  // Check immediately on initial open
  checkForUpdate(false);

  // Re-check when restored from mobile BFCache (back/forward swipe)
  window.addEventListener("pageshow", function (ev) {
    if (ev && ev.persisted) checkForUpdate(true);
  });

  // Re-check when user switches back to an already-open tab after >= 60s
  document.addEventListener("visibilitychange", function () {
    if (document.visibilityState === "visible" && Date.now() - lastCheckMs >= 60000) {
      checkForUpdate(true);
    }
  });

  // Close open desktop nav dropdowns on outside click or Escape key
  document.addEventListener("click", function (ev) {
    var openDrops = document.querySelectorAll(".nav-dropdown.open");
    if (!openDrops.length) return;
    for (var i = 0; i < openDrops.length; i++) {
      if (!openDrops[i].contains(ev.target)) {
        openDrops[i].classList.remove("open");
        var btn = openDrops[i].querySelector(".nav-drop-btn");
        if (btn) btn.setAttribute("aria-expanded", "false");
      }
    }
  });
  document.addEventListener("keydown", function (ev) {
    if (ev.key !== "Escape") return;
    document.querySelectorAll(".nav-dropdown.open").forEach(function (el) {
      el.classList.remove("open");
      var btn = el.querySelector(".nav-drop-btn");
      if (btn) btn.setAttribute("aria-expanded", "false");
    });
  });
})();
