/*
 * PhoneCam - "Install the PhoneCam app" page (web/phone/app.html, Android).
 *
 * How people get here:
 *   - From the phone page after tapping "Use the PhoneCam app" while the app isn't
 *     installed: Chrome then opens the intent link's S.browser_fallback_url,
 *     /static/app.html#pair=CODE&fp=FP (the laptop's pairing code and the fingerprint of
 *     its certificate).
 *   - From the tip on the phone page ("Get the app"): no code then.
 *
 * The code and fingerprint are moved from the address into sessionStorage at once and
 * removed from the address bar and history, like index.html does. The "Open the PhoneCam
 * app" link is built from sessionStorage, so it survives Chrome reloading this tab during
 * the install. The code is single use and is never sent to the laptop by this page: only
 * the app redeems it.
 *
 * Same rules as app.js: strict Content-Security-Policy (no inline scripts or styles),
 * text only through textContent, plain ES2020, ASCII only. The link helpers below are a
 * copy of app.js's; tests/test_phone_web.py runs both copies with Node.js and checks
 * that they agree.
 */
'use strict';

(() => {
  // ================================================================== constants

  const PENDING_PAIR_KEY = 'phonecam.v1.pendingPair';   // sessionStorage, shared with app.js
  const PENDING_PAIR_MAX_AGE_MS = 15 * 60 * 1000;       // codes last 10 minutes at most
  const USE_APP_KEY = 'phonecam.v1.useApp';             // localStorage, shared with app.js
  const APK_URL = '/app/PhoneCam.apk';

  // Opens the PhoneCam app for Android with a pairing link. The explicit package means
  // only the real app can receive the code. tests/test_phone_web.py checks that this
  // package equals applicationId in source/android/app/build.gradle.kts.
  const APP_INTENT = '#Intent;scheme=phonecam;package=io.github.muzammilafroz.phonecam;';
  // The code, and the certificate fingerprint: base64url of 32 bytes without padding
  // (43 characters; the last one holds only 4 bits and its 2 low bits are zero).
  const APP_CODE_RE = /^[A-Za-z0-9_-]{8,128}$/;
  const FP_RE = /^[A-Za-z0-9_-]{42}[AEIMQUYcgkosw048]$/;

  // ================================================================== pure helpers

  /**
   * Parse the #hash of a pairing link: "#pair=CODE" or "#pair=CODE&fp=FP". Returns null
   * when it is not a pairing link, else { code, fp }: code is '' when it is damaged, fp is
   * '' when it is missing or not a valid fingerprint.
   */
  function parsePairHash(hash) {
    const text = typeof hash === 'string' ? hash : '';
    const match = /^#pair=([^&]*)/.exec(text);
    if (!match) return null;
    let code = '';
    try { code = decodeURIComponent(match[1]).trim(); } catch (e) { code = ''; }
    if (code.length > 200) code = '';
    let fp = '';
    for (const part of text.slice(match[0].length).split('&')) {
      if (!part.startsWith('fp=')) continue;
      let value = '';
      try { value = decodeURIComponent(part.slice(3)); } catch (e) { value = ''; }
      fp = FP_RE.test(value) ? value : '';
      break;
    }
    return { code, fp };
  }

  /** True when a pairing link has what the Android app needs (a code and a fingerprint). */
  function canUseApp(link) {
    return Boolean(link) && typeof link.code === 'string' && typeof link.fp === 'string' &&
      APP_CODE_RE.test(link.code) && FP_RE.test(link.fp);
  }

  /**
   * The intent:// link that opens the PhoneCam app with the pairing link
   * phonecam://pair?h=<laptop address>&p=<port>&c=<code>&f=<fingerprint>.
   * `loc` is window.location: `origin` includes the port (:8443), `hostname` doesn't.
   * If the app still isn't installed, Chrome comes back to this page (the fallback).
   */
  function appIntentUrl(loc, code, fp) {
    const enc = encodeURIComponent;
    const port = loc.port || '443';
    const fallback = `${loc.origin}/static/app.html#pair=${enc(code)}&fp=${enc(fp)}`;
    return `intent://pair?h=${enc(loc.hostname)}&p=${enc(port)}&c=${enc(code)}&f=${enc(fp)}` +
      `${APP_INTENT}S.browser_fallback_url=${enc(fallback)};end`;
  }

  /** A stored pending pairing link ({ code, fp, at }) if valid and fresh, else null. */
  function pendingPairFrom(raw, nowMs) {
    if (typeof raw !== 'string' || !raw || raw.length > 1000) return null;
    let p;
    try { p = JSON.parse(raw); } catch (e) { return null; }
    if (!p || typeof p !== 'object' || !canUseApp(p)) return null;
    const age = nowMs - p.at;
    if (typeof p.at !== 'number' || !Number.isFinite(age) || age < 0 || age > PENDING_PAIR_MAX_AGE_MS) {
      return null;
    }
    return { code: p.code, fp: p.fp, at: p.at };
  }

  /** "4.2 MB" (decimal units, as Android shows file sizes), or '' when unknown. */
  function formatSize(bytes) {
    if (!Number.isFinite(bytes) || bytes <= 0) return '';
    const kb = Math.max(1, Math.round(bytes / 1000));
    if (kb < 1000) return `${kb} kB`;
    return `${(bytes / (1000 * 1000)).toFixed(1)} MB`;
  }

  // Node.js (tests/test_phone_web.py) loads this file to test the helpers above. In a
  // browser `document` always exists, so this never runs there.
  if (typeof document === 'undefined') {
    if (typeof module === 'object' && module) {
      module.exports = { parsePairHash, canUseApp, appIntentUrl, pendingPairFrom, formatSize };
    }
    return;
  }

  // ================================================================== page

  let els = null;
  let memoryPending = null;      // in case sessionStorage is unavailable

  const tabStorage = {
    get(key) {
      try { return window.sessionStorage.getItem(key); } catch (e) { return null; }
    },
    set(key, value) {
      try { window.sessionStorage.setItem(key, value); return true; } catch (e) { return false; }
    },
    remove(key) {
      try { window.sessionStorage.removeItem(key); } catch (e) { /* nothing to do */ }
    },
  };

  function $(id) {
    const el = document.getElementById(id);
    if (!el) throw new Error(`PhoneCam: missing element #${id}`);
    return el;
  }

  function setText(el, text) {
    if (el.textContent !== text) el.textContent = text;
  }

  /**
   * Move a pairing link from the address into sessionStorage and strip it from the
   * address bar. Returns null when the address has no pairing link, true when it had a
   * usable one, false when it had a damaged one.
   */
  function takePairLinkFromUrl() {
    const link = parsePairHash(location.hash || '');
    if (!link) return null;
    try {
      history.replaceState(null, '', `${location.pathname}${location.search}`);
    } catch (e) { /* very old browser: the code stays visible */ }
    if (!canUseApp(link)) {
      // Like index.html: an older pending code must not be offered for this new link
      // (the user scanned a newer one; the older one may already be used).
      memoryPending = null;
      tabStorage.remove(PENDING_PAIR_KEY);
      return false;
    }
    const pending = { code: link.code, fp: link.fp, at: Date.now() };
    memoryPending = pending;
    tabStorage.set(PENDING_PAIR_KEY, JSON.stringify(pending));
    return true;
  }

  function loadPendingPair() {
    const raw = tabStorage.get(PENDING_PAIR_KEY);
    const stored = pendingPairFrom(raw, Date.now());
    if (stored) return stored;
    if (raw !== null) tabStorage.remove(PENDING_PAIR_KEY);    // expired or damaged
    const memory = memoryPending && pendingPairFrom(JSON.stringify(memoryPending), Date.now());
    if (!memory) memoryPending = null;
    return memory || null;
  }

  /** Step 3: the "Open the PhoneCam app" link while there is a fresh code, else how to pair. */
  function render() {
    const pending = loadPendingPair();
    if (pending) els.openApp.href = appIntentUrl(location, pending.code, pending.fp);
    else els.openApp.removeAttribute('href');
    els.openWithCode.hidden = !pending;
    els.openNoCode.hidden = Boolean(pending);
    if (!pending) els.openFailed.hidden = true;
  }

  /** Show the download size (HEAD request; no code or other data is sent). */
  async function showApkSize() {
    let res;
    try {
      res = await fetch(APK_URL, { method: 'HEAD', cache: 'no-store', credentials: 'same-origin' });
    } catch (e) {
      return;   // offline or the laptop is gone: the link still works when it is back
    }
    if (res.status === 404) {
      els.apkMissing.hidden = false;
      els.apkLink.hidden = true;
      return;
    }
    if (!res.ok) return;
    const size = formatSize(Number(res.headers.get('Content-Length')));
    setText(els.apkSize, size ? `(${size})` : '');   // the button's gap spaces it
  }

  function init() {
    els = {
      apkLink: $('apk-link'),
      apkSize: $('apk-size'),
      apkMissing: $('apk-missing'),
      openWithCode: $('open-with-code'),
      openApp: $('open-app'),
      openFailed: $('open-failed'),
      openNoCode: $('open-no-code'),
    };
    takePairLinkFromUrl();
    render();
    showApkSize();

    // Opening the app with the code means the user chose the app: the phone page then
    // stays off (see STORAGE_KEYS.useApp in app.js), so it can't take the camera or the
    // laptop session away from the app.
    els.openApp.addEventListener('click', () => {
      try { window.localStorage.setItem(USE_APP_KEY, '1'); } catch (e) { /* private mode */ }
    });

    // If the app still isn't installed, Chrome "falls back" to this same page with the
    // code in the #hash again: only the hash changes, so the page isn't reloaded.
    window.addEventListener('hashchange', () => {
      const usable = takePairLinkFromUrl();
      if (usable === null) return;
      render();
      if (usable) els.openFailed.hidden = false;
    });
    // Coming back from the installer, or the code expired while the page stayed open.
    document.addEventListener('visibilitychange', () => {
      if (document.visibilityState !== 'hidden') render();
    });
    setInterval(render, 30000);
  }

  try {
    init();
  } catch (err) {
    console.error('PhoneCam install page failed to start', err);
  }
})();
