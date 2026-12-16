/*
 * PhoneCam - phone page (Chrome on Android, Safari on iOS 16+).
 *
 * The laptop serves this page over HTTPS. It turns the phone's camera into the
 * laptop's webcam:
 *   1. Pairing (once): the QR code on the laptop opens https://<laptop>:8443/#pair=CODE&fp=FP
 *      (FP: the laptop certificate's fingerprint). We remove the code from the address bar
 *      at once, POST it to /api/pair and keep the device token we get back in localStorage.
 *      On Android we first offer the PhoneCam app (it keeps streaming in the background):
 *      an intent:// link hands it the code and fingerprint. Once the app was chosen, this
 *      page never redeems that code, connects or starts the camera (until the user taps
 *      "Use this page instead"), so it can't take the camera or the laptop from the app.
 *   2. Connection: wss://<laptop>/ws, "hello" with the token, then the laptop's "welcome"
 *      tells us the output size (W x H), frame rate and how many frames may be in flight.
 *   3. Streaming: camera (or a test pattern with ?test=1) -> <video> -> a W x H canvas
 *      (rotation, framing, flip) -> JPEG via canvas.toBlob -> one binary WebSocket message
 *      per frame. The laptop answers every frame with an "ack"; we use the acks for flow
 *      control (max_in_flight), the fps display and adaptive JPEG quality.
 *
 * The phone must stay usable: whenever this page is hidden (other app, screen locked) all
 * camera tracks are stopped, which releases the camera for other apps.
 *
 * The page runs under a strict Content-Security-Policy (no inline scripts or styles), so
 * the UI is changed only with classes and the `hidden` attribute, and all text is set
 * with textContent - never innerHTML - including names that come from the laptop.
 *
 * Plain ES2020, no libraries, no build step. Protocol: DESIGN.md "WebSocket protocol".
 */
'use strict';

(() => {
  // ================================================================== constants

  const STORAGE_KEYS = Object.freeze({
    token: 'phonecam.v1.token',
    device: 'phonecam.v1.device',     // { device_id, device_name, laptop, paired_at, video }
    settings: 'phonecam.v1.settings',
    // '1' once the user chose the PhoneCam app for Android (here or on app.html). From
    // then on this page never pairs, connects or starts the camera, so neither this tab
    // nor an old home-screen icon with auto-start can take the camera or the laptop
    // session away from the app. Cleared only by "Use this page instead".
    // Like all storage it is per origin (laptop address and port): a page or home-screen
    // icon for a different laptop address doesn't see it (the app's own advice to remove
    // the older browser pairing covers that case).
    useApp: 'phonecam.v1.useApp',
    appTipDismissed: 'phonecam.v1.appTipDismissed',   // '1': hide the "get the app" tip
  });

  // sessionStorage (this tab only): a pairing link waiting to be handed to the app,
  // { code, fp, at }. app.html uses the same key and format. The code is single use:
  // once the user chose the app, this page never redeems it.
  const PENDING_PAIR_KEY = 'phonecam.v1.pendingPair';
  const PENDING_PAIR_MAX_AGE_MS = 15 * 60 * 1000;     // codes last 10 minutes at most

  // Opens the PhoneCam app for Android with a pairing link (see appIntentUrl). The explicit
  // package means only the real app can receive the code. tests/test_phone_web.py checks
  // that this package equals applicationId in source/android/app/build.gradle.kts.
  const APP_INTENT = '#Intent;scheme=phonecam;package=io.github.muzammilafroz.phonecam;';
  // What the app accepts in a pairing link: the code, and the certificate fingerprint as
  // base64url without padding of its 32-byte SHA-256 (43 characters: 256 bits = 42 x 6 + 4,
  // so the last one holds only 4 bits and its 2 low bits are zero: one of these 16).
  const APP_CODE_RE = /^[A-Za-z0-9_-]{8,128}$/;
  const FP_RE = /^[A-Za-z0-9_-]{42}[AEIMQUYcgkosw048]$/;

  const PROTOCOL_VERSION = 1;
  const RETRY_DELAYS_S = [1, 2, 4, 8, 10];   // reconnect backoff, then stays at 10 s
  const SLOW_RETRY_S = 10;                     // after the laptop app said "bye"
  const CONNECT_TIMEOUT_MS = 8000;             // the socket must open within this time...
  const WELCOME_TIMEOUT_MS = 10000;            // ...and the laptop must answer our hello
  const PING_INTERVAL_MS = 5000;
  const SILENCE_LIMIT_MS = 15000;              // nothing heard for this long = dead connection
  const VISIBLE_PROBE_MS = 4000;               // after coming back to the page, a pong must arrive this fast
  const BATTERY_STOP_MS = 30000;               // camera off when the laptop is gone this long
  const MAX_BUFFERED_BYTES = 1.5 * 1024 * 1024;
  const MAX_FRAME_BYTES = 4 * 1024 * 1024;     // the laptop rejects bigger messages
  const ENCODE_STALL_MS = 3000;                // stop waiting for a toBlob callback after this
  const PAIR_TIMEOUT_MS = 10000;
  const QUALITY_PRESETS = Object.freeze({ saver: 0.6, balanced: 0.75, best: 0.88 });
  const MIN_QUALITY = 0.45;
  const QUALITY_STEP = 0.05;
  const ADAPT_WINDOW_MS = 2000;
  const SLOW_ACK_MS = 250;
  const FAST_ACK_MS = 120;
  const FPS_CHOICES = [15, 24, 30];
  const CHOPPY_RATIO = 0.7;           // "choppy" = fewer than 70% of the target frames reach the laptop...
  const CHOPPY_AFTER_MS = 8000;       // ...for this long, before the hint appears
  const CHOPPY_GRACE_MS = 5000;       // ignore the first seconds after the camera starts
  const ROTATIONS = [0, 90, 180, 270];
  const FRAMINGS = ['blur', 'bars', 'fill'];
  const DEFAULT_VIDEO = Object.freeze({ width: 1280, height: 720, fps: 30, maxInFlight: 2 });
  const BLUR_WIDTH = 32;                       // tiny canvas for the blurred sides (32x18 for 16:9)
  const BLUR_DARKEN = 'rgba(0, 0, 0, 0.45)';
  const CLOSE_UNAUTHORIZED = 4401;
  const CLOSE_REVOKED = 4403;
  const CLOSE_REPLACED = 4409;
  const CLOSE_BUSY = 4423;                     // another paired phone is streaming to the laptop
  const RELOAD_HINT_AFTER = 3;                 // failed reconnects (visible) before offering a reload

  const DEFAULT_SETTINGS = Object.freeze({
    deviceId: '',            // '' = automatic: pick by `facing`
    facing: 'environment',   // 'environment' (back) | 'user' (front)
    fps: 0,                  // 0 = same as the laptop
    quality: 'balanced',     // key of QUALITY_PRESETS
    framing: 'blur',         // 'blur' | 'bars' | 'fill'
    flip: false,
    rotation: 0,             // degrees clockwise, applied to the output
    autoStart: true,
    keepAwake: true,
  });

  // Typographic characters as escapes so this file stays plain ASCII.
  const ELLIPSIS = '\u2026';
  const BULLET = '\u2022';
  const TIMES = '\u00d7';
  const DASH = '\u2014';
  const ARROW = '\u2192';
  const DEGREE = '\u00b0';

  const INVALID_CODE_MESSAGE =
    'This QR code has expired or was already used. On the laptop, click Pair a phone (or New code) and scan again.';

  const UA = (typeof navigator !== 'undefined' && navigator.userAgent) || '';
  const IS_IOS = /iPhone|iPad|iPod/.test(UA) || (/Macintosh/.test(UA) && navigator.maxTouchPoints > 1);
  // Chrome's reduced user agent still says "Android"; userAgentData is a second opinion.
  // Known gap: with Chrome's "Desktop site" (the default on many large tablets) both say
  // Linux, so those users get the browser page without the choice or the tip. Deliberately
  // not guessed from touch support: an intent:// link does nothing on a desktop browser.
  // app.html tells tablet users to turn Desktop site off.
  const IS_ANDROID = !IS_IOS && (/Android/i.test(UA) || Boolean(typeof navigator !== 'undefined' &&
    navigator.userAgentData && navigator.userAgentData.platform === 'Android'));

  // ================================================================== state

  const app = {
    ready: false,
    testMode: false,
    screen: 'loading',       // 'loading' | 'pair' | 'main'
    token: null,
    device: null,
    settings: { ...DEFAULT_SETTINGS },
    dimmed: false,
    dimPosition: 0,
    pageHidden: false,       // set by visibilitychange/pagehide/freeze, cleared when visible
    storageWorks: true,
    choppySince: 0,          // when the sent rate fell well below the target (0 = not choppy)
    useApp: false,           // the user chose the Android app (STORAGE_KEYS.useApp)
    pendingPair: null,       // in-memory copy of the pending pairing link (sessionStorage may fail)
    appTipDismissed: false,
  };

  const conn = {
    ws: null,
    session: 0,              // bumped for every socket; callbacks of older sockets are ignored
    status: 'idle',          // 'idle' | 'connecting' | 'connected' | 'retrying' | 'stopped'
    welcomed: false,
    welcome: null,           // last welcome: { width, height, fps, maxInFlight, laptop, deviceName }
    attempt: 0,
    retryAt: 0,
    retryTimer: 0,
    connectTimer: 0,
    pingTimer: 0,
    lastMessageAt: 0,
    rttMs: null,             // from ping/pong
    disconnectedSince: 0,    // when the laptop was last lost (0 while connected)
    laptopClosed: false,     // the laptop app said "bye"
    unauthorized: false,     // per socket: laptop said unauthorized/revoked
    replaced: false,         // per socket: another tab or phone took over
    busy: false,             // per socket: another phone is streaming, we were refused
  };

  const cam = {
    wanted: false,           // the user wants the camera on (Start pressed or auto-start)
    running: false,
    starting: false,
    startToken: 0,           // bumped by stopCamera(); a start that finishes late is discarded
    startedAt: 0,
    pausedForBattery: false,
    stream: null,
    track: null,
    pattern: null,           // test pattern generator (?test=1)
    label: '',
    params: null,            // { width, height, fps } the capture was opened with
  };

  // Frame transport (canvas, encoder, flow control and statistics).
  const tx = {
    canvas: null,
    ctx: null,
    bg: null,                // the tiny blur canvas; also shown behind the preview video
    bgCtx: null,
    width: 0,
    height: 0,
    quality: QUALITY_PRESETS.balanced,
    inFlight: 0,
    sentAt: [],              // send times of unacknowledged frames (the laptop acks in order)
    encoding: false,
    encodeId: 0,
    encodeStartedAt: 0,
    retryWanted: false,      // a due frame was skipped: retry when the encoder/acks allow
    nextDueAt: 0,
    ackTimes: [],            // times of good acks (fps)
    rtts: [],                // [time, ack round trip] pairs (adaptive quality)
    lastAdaptAt: 0,
    liveSince: 0,
    bgDrawnAt: 0,
    framesSent: 0,
    framesAcked: 0,
    framesRejected: 0,
    framesSkipped: 0,
    tickGen: 0,
    tickTimer: 0,
    tickHandle: 0,
    tickKind: '',
  };

  const zoom = { wanted: null, applied: null, busy: false };
  const wake = { sentinel: null, pending: false };
  const notices = new Map();

  let els = null;
  let pairRetryHandler = null;
  let pairCountdownTimer = 0;
  let cameraListSeq = 0;

  // ================================================================== small helpers

  const now = () => performance.now();
  const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
  const round2 = (x) => Math.round(x * 100) / 100;
  const str = (value, max = 80) => (typeof value === 'string' ? value.trim().slice(0, max) : '');
  const plural = (n, word) => `${n} ${word}${n === 1 ? '' : 's'}`;
  const isVisible = () => !app.pageHidden && document.visibilityState !== 'hidden';

  function setText(el, text) {
    if (el.textContent !== text) el.textContent = text;
  }

  function namedError(name, message) {
    const err = new Error(message || name);
    err.name = name;
    return err;
  }

  /** localStorage that never throws (Safari may refuse storage, e.g. when it is full). */
  const storage = {
    get(key) {
      try { return window.localStorage.getItem(key); } catch (e) { return null; }
    },
    set(key, value) {
      try { window.localStorage.setItem(key, value); return true; } catch (e) { return false; }
    },
    remove(key) {
      try { window.localStorage.removeItem(key); } catch (e) { /* nothing to do */ }
    },
    getJson(key) {
      const raw = this.get(key);
      if (!raw) return null;
      try { return JSON.parse(raw); } catch (e) { return null; }
    },
    setJson(key, value) {
      return this.set(key, JSON.stringify(value));
    },
  };

  /** sessionStorage (this tab only) that never throws. */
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

  // ------------------------------------------------- pairing links (pure; tested with Node.js)
  // tests/test_phone_web.py runs these with Node.js and checks that app-install.js (which
  // has its own copy of the link helpers) gives the same results.

  /**
   * Parse the #hash of a pairing link: "#pair=CODE" or "#pair=CODE&fp=FP" (the laptop's
   * QR code). Returns null when it is not a pairing link, else { code, fp }: code is ''
   * when it is damaged, fp is '' when it is missing or not a valid fingerprint.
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
   * If the app isn't installed, Chrome opens S.browser_fallback_url instead: the install
   * page, which gets the code and fingerprint in its #hash (a hash is never sent to the
   * server). Never offer a bare phonecam:// link: any installed app could claim that
   * scheme and receive the single-use code.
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

  /**
   * What to do with a pairing link that opened this page (or arrived in its #hash):
   *   'app'    - the user chose the app before: show "Continue in the PhoneCam app";
   *              never redeem the code here
   *   'choice' - Android and a link the app can use: ask "the PhoneCam app or this page?"
   *   'page'   - the browser page's own flow (redeem the code here), as before the app
   */
  function pairLinkAction(link, opts) {
    if (opts.useApp) return 'app';
    if (opts.android && canUseApp(link)) return 'choice';
    return 'page';
  }

  /** What to show when the page opens without a pairing link: 'app' | 'main' | 'pair'. */
  function startAction(opts) {
    if (opts.useApp) return 'app';
    return opts.paired ? 'main' : 'pair';
  }

  /** Read and validate the output format from a welcome message or from storage. */
  function sanitizeVideo(v) {
    if (!v || typeof v !== 'object') return null;
    const int = (x, lo, hi) => (Number.isInteger(x) && x >= lo && x <= hi ? x : null);
    const width = int(v.width, 16, 4096);
    const height = int(v.height, 16, 4096);
    const fps = int(v.fps, 1, 60);
    if (!width || !height || !fps) return null;
    const maxInFlight = int(v.max_in_flight, 1, 16) || int(v.maxInFlight, 1, 16) || DEFAULT_VIDEO.maxInFlight;
    return { width, height, fps, maxInFlight };
  }

  function loadSettings() {
    const raw = storage.getJson(STORAGE_KEYS.settings);
    const s = { ...DEFAULT_SETTINGS };
    if (!raw || typeof raw !== 'object') return s;
    if (typeof raw.deviceId === 'string' && raw.deviceId.length <= 512) s.deviceId = raw.deviceId;
    if (raw.facing === 'user' || raw.facing === 'environment') s.facing = raw.facing;
    if (FPS_CHOICES.includes(raw.fps)) s.fps = raw.fps;
    if (Object.prototype.hasOwnProperty.call(QUALITY_PRESETS, raw.quality)) s.quality = raw.quality;
    if (FRAMINGS.includes(raw.framing)) s.framing = raw.framing;
    if (typeof raw.flip === 'boolean') s.flip = raw.flip;
    if (ROTATIONS.includes(raw.rotation)) s.rotation = raw.rotation;
    if (typeof raw.autoStart === 'boolean') s.autoStart = raw.autoStart;
    if (typeof raw.keepAwake === 'boolean') s.keepAwake = raw.keepAwake;
    return s;
  }

  function saveSettings() {
    storage.setJson(STORAGE_KEYS.settings, app.settings);
  }

  function loadDevice() {
    const d = storage.getJson(STORAGE_KEYS.device);
    if (!d || typeof d !== 'object') return { device_id: '', device_name: '', laptop: '', paired_at: '', video: null };
    return {
      device_id: str(d.device_id, 100),
      device_name: str(d.device_name, 80),
      laptop: str(d.laptop, 80),
      paired_at: str(d.paired_at, 40),
      video: sanitizeVideo(d.video),
    };
  }

  function saveDevice() {
    if (!app.device) return;
    const v = app.device.video;
    storage.setJson(STORAGE_KEYS.device, {
      ...app.device,
      video: v ? { width: v.width, height: v.height, fps: v.fps, max_in_flight: v.maxInFlight } : null,
    });
  }

  /** The output format: from the current/last welcome, else remembered, else defaults. */
  function videoTarget() {
    return conn.welcome || (app.device && app.device.video) || DEFAULT_VIDEO;
  }

  function maxInFlight() {
    return videoTarget().maxInFlight || DEFAULT_VIDEO.maxInFlight;
  }

  /** Frames per second we send: the user's choice, never more than the laptop shows. */
  function effectiveFps() {
    const laptopFps = videoTarget().fps;
    return app.settings.fps ? Math.min(app.settings.fps, laptopFps) : laptopFps;
  }

  function chosenQuality() {
    return QUALITY_PRESETS[app.settings.quality] || QUALITY_PRESETS.balanced;
  }

  function laptopName() {
    return (conn.welcome && conn.welcome.laptop) || (app.device && app.device.laptop) || 'your laptop';
  }

  function deviceName() {
    return (app.device && app.device.device_name) || 'Phone';
  }

  /** A friendly name for this phone, shown in the laptop's device list. */
  async function guessDeviceName() {
    try {
      const uad = navigator.userAgentData;
      if (uad && typeof uad.getHighEntropyValues === 'function') {
        // Never let a slow browser API hold up pairing.
        const values = await Promise.race([uad.getHighEntropyValues(['model']), sleep(1500).then(() => null)]);
        const model = values && typeof values.model === 'string' ? values.model.trim() : '';
        if (model) return model.slice(0, 60);
      }
    } catch (e) { /* fall back to the user agent */ }
    if (/iPad/.test(UA) || (/Macintosh/.test(UA) && navigator.maxTouchPoints > 1)) return 'iPad';
    if (/iPhone|iPod/.test(UA)) return 'iPhone';
    if (/Android/.test(UA)) return 'Android phone';
    return 'Phone';
  }

  // ================================================================== DOM

  function $(id) {
    const el = document.getElementById(id);
    if (!el) throw new Error(`PhoneCam: missing element #${id}`);
    return el;
  }

  function findElements() {
    els = {
      screenLoading: $('screen-loading'),
      screenPair: $('screen-pair'),
      screenMain: $('screen-main'),
      screenChoice: $('screen-choice'),
      screenApp: $('screen-app'),
      choiceApp: $('choice-app'),
      choicePage: $('choice-page'),
      appContinue: $('app-continue'),
      appNoCode: $('app-no-code'),
      appUsePage: $('app-use-page'),
      tipApp: $('tip-app'),
      tipAppClose: $('tip-app-close'),
      pairBusy: $('pair-busy'),
      pairMessage: $('pair-message'),
      pairRetry: $('pair-retry'),
      pairHelp: $('pair-help'),
      pill: $('pill'),
      pillText: $('pill-text'),
      stage: $('stage'),
      video: $('video'),
      previewBg: $('preview-bg'),
      previewEmpty: $('preview-empty'),
      previewEmptyText: $('preview-empty-text'),
      testBadge: $('test-badge'),
      notices: $('notices'),
      statusLine: $('status-line'),
      tip: $('tip'),
      tipChoppy: $('tip-choppy'),
      zoomRow: $('zoom-row'),
      zoom: $('zoom'),
      zoomValue: $('zoom-value'),
      btnStart: $('btn-start'),
      btnSwitch: $('btn-switch'),
      switchValue: $('switch-value'),
      btnRotate: $('btn-rotate'),
      rotateValue: $('rotate-value'),
      btnDim: $('btn-dim'),
      btnSettings: $('btn-settings'),
      sheet: $('sheet'),
      sheetBackdrop: $('sheet-backdrop'),
      sheetClose: $('sheet-close'),
      setCamera: $('set-camera'),
      setFps: $('set-fps'),
      setQuality: $('set-quality'),
      setFraming: $('set-framing'),
      setFlip: $('set-flip'),
      setAutoStart: $('set-autostart'),
      setKeepAwake: $('set-keepawake'),
      pairedInfo: $('paired-info'),
      btnForget: $('btn-forget'),
      forgetConfirm: $('forget-confirm'),
      forgetText: $('forget-text'),
      forgetCancel: $('forget-cancel'),
      forgetYes: $('forget-yes'),
      dim: $('dim'),
      dimText: $('dim-text'),
    };
  }

  function addOption(select, value, label) {
    const opt = document.createElement('option');
    opt.value = value;
    opt.textContent = label;
    select.appendChild(opt);
    return opt;
  }

  // ================================================================== screens

  function showScreen(name) {
    app.screen = name;
    els.screenLoading.hidden = name !== 'loading';
    els.screenPair.hidden = name !== 'pair';
    els.screenMain.hidden = name !== 'main';
    els.screenChoice.hidden = name !== 'choice';
    els.screenApp.hidden = name !== 'app';
    if (name !== 'main') {
      closeSheet();
      setDim(false);
    }
  }

  /**
   * The "scan the QR code" screen. Options:
   *   message / tone ('info' | 'error'): text in the message box
   *   busy: show "Pairing with your laptop..." instead of the steps
   *   retry: callback for the Try again button; retryDisabled / retryLabel tweak it
   */
  function showPairScreen(opts = {}) {
    showScreen('pair');
    els.pairBusy.hidden = !opts.busy;
    els.pairHelp.hidden = Boolean(opts.busy);
    els.pairMessage.hidden = !opts.message;
    setText(els.pairMessage, opts.message || '');
    els.pairMessage.classList.toggle('message-error', opts.tone === 'error');
    pairRetryHandler = opts.retry || null;
    els.pairRetry.hidden = !opts.retry;
    els.pairRetry.disabled = Boolean(opts.retryDisabled);
    setText(els.pairRetry, opts.retryLabel || 'Try again');
  }

  function enterMain() {
    clearInterval(pairCountdownTimer);
    if (app.useApp) {
      // Safety net: once the app was chosen this page never connects or starts the camera.
      showAppScreen();
      return;
    }
    showScreen('main');
    conn.disconnectedSince = now();
    cam.wanted = app.settings.autoStart;
    if (isVisible()) {
      connect();
    } else {
      // Opened in the background (e.g. restored tab): connect when shown, so a hidden
      // tab never takes the session away from a visible one. onPageVisible() connects.
      conn.status = 'retrying';
      conn.retryAt = now();
    }
    renderAll();
    reconcileCamera();
  }

  // ================================================================== pairing

  /**
   * Take a pairing link (#pair=CODE or #pair=CODE&fp=FP) from the address and remove it
   * from the address bar and history at once (the query string, e.g. ?test=1, is kept).
   * Returns { code, fp } (see parsePairHash), or null when there is none.
   */
  function takePairLinkFromUrl() {
    const link = parsePairHash(location.hash || '');
    if (!link) return null;
    try {
      history.replaceState(null, '', `/${location.search}`);
    } catch (e) { /* very old browser: the code stays visible, pairing still works */ }
    return link;
  }

  /** Leave the main screen for a pairing step: camera and connection off first. */
  function leaveMain() {
    if (app.screen !== 'main') return;
    cam.wanted = false;
    teardownConnection();
    stopCamera();
    clearAllNotices();
  }

  // ------------------------------------------------- the PhoneCam app for Android

  function savePendingPair(link) {
    const pending = { code: link.code, fp: link.fp, at: Date.now() };
    app.pendingPair = pending;
    tabStorage.set(PENDING_PAIR_KEY, JSON.stringify(pending));
  }

  function loadPendingPair() {
    const raw = tabStorage.get(PENDING_PAIR_KEY);
    const stored = pendingPairFrom(raw, Date.now());
    if (stored) return stored;
    if (raw !== null) tabStorage.remove(PENDING_PAIR_KEY);    // expired or damaged
    const memory = app.pendingPair && pendingPairFrom(JSON.stringify(app.pendingPair), Date.now());
    if (!memory) app.pendingPair = null;
    return memory || null;
  }

  function clearPendingPair() {
    app.pendingPair = null;
    tabStorage.remove(PENDING_PAIR_KEY);
  }

  /** Remember (in this browser) that the user wants the app, not this page. */
  function chooseApp() {
    app.useApp = true;
    storage.set(STORAGE_KEYS.useApp, '1');
  }

  /** "Use the PhoneCam app (recommended)" or "Use this browser page"? */
  function showChoiceScreen() {
    const pending = loadPendingPair();
    if (!pending) {
      // Can't happen in practice (the link was just saved); fall back to the page's flow.
      handlePairCode('');
      return;
    }
    els.choiceApp.href = appIntentUrl(location, pending.code, pending.fp);
    showScreen('choice');
  }

  /**
   * The user chose the app: "Continue in the PhoneCam app" (with the pending pairing link,
   * if this tab still has a fresh one) and "Use this page instead". Nothing here pairs,
   * connects or starts the camera.
   */
  function showAppScreen() {
    const pending = loadPendingPair();
    if (pending) els.appContinue.href = appIntentUrl(location, pending.code, pending.fp);
    else els.appContinue.removeAttribute('href');
    els.appContinue.hidden = !pending;
    els.appNoCode.hidden = Boolean(pending);
    showScreen('app');
  }

  /** "Use this page instead": forget the choice of the app and carry on in this page. */
  function usePageInstead() {
    app.useApp = false;
    storage.remove(STORAGE_KEYS.useApp);
    // The app may have used the pending code already (it is single use): never redeem it here.
    clearPendingPair();
    if (app.token) {
      enterMain();
    } else {
      showPairScreen({
        tone: 'info',
        message: 'To use this page instead, scan the QR code in PhoneCam on the laptop again. If no code is shown, click Pair a phone there.',
      });
    }
  }

  /**
   * The app was chosen in another tab (or on app.html) while this one was open: stop here
   * too, so this tab can't take the camera or the laptop session from the app. Returns
   * true if this page has just switched to the app screen.
   */
  function checkAppChosenElsewhere() {
    if (app.useApp || !app.ready || storage.get(STORAGE_KEYS.useApp) !== '1') return false;
    app.useApp = true;
    leaveMain();
    if (app.screen !== 'loading') showAppScreen();
    return true;
  }

  /** Act on a pairing link that opened this page (or arrived in its #hash). */
  function handlePairLink(link) {
    const action = pairLinkAction(link, { useApp: app.useApp, android: IS_ANDROID });
    if (action === 'page') {
      handlePairCode(link.code);
      return;
    }
    leaveMain();
    if (canUseApp(link)) savePendingPair(link);
    else clearPendingPair();         // an older pending code must not be offered for this link
    if (action === 'choice') showChoiceScreen();
    else showAppScreen();
  }

  async function fetchWithTimeout(url, options, timeoutMs) {
    const controller = typeof AbortController === 'function' ? new AbortController() : null;
    const timer = controller ? setTimeout(() => controller.abort(), timeoutMs) : 0;
    try {
      return await fetch(url, controller ? { ...options, signal: controller.signal } : options);
    } finally {
      clearTimeout(timer);
    }
  }

  async function runPairing(code) {
    clearInterval(pairCountdownTimer);
    // A new QR code was scanned into the open page: pause everything while pairing.
    // On success (or a reused code) enterMain() connects and starts the camera again.
    leaveMain();
    showPairScreen({ busy: true });
    const name = await guessDeviceName();
    let res;
    let body = {};
    try {
      res = await fetchWithTimeout('/api/pair', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ code, name }),
        credentials: 'same-origin',
        cache: 'no-store',
      }, PAIR_TIMEOUT_MS);
      try { body = await res.json(); } catch (e) { body = {}; }
      if (!body || typeof body !== 'object') body = {};
    } catch (err) {
      showPairScreen({
        tone: 'error',
        message: "Couldn't reach the laptop. Make sure the laptop is connected to this phone's hotspot and PhoneCam is running, then try again.",
        retry: () => runPairing(code),
      });
      return;
    }

    if (res.ok && typeof body.token === 'string' && body.token) {
      savePairing(body, name);
      enterMain();
      return;
    }
    if (res.status === 429 || body.error === 'rate_limited') {
      showRateLimited(code, Number(body.retry_after));
      return;
    }
    if (res.status === 401 || body.error === 'invalid_code') {
      if (app.token) {
        // An old QR code was scanned again, but this phone is still paired: carry on.
        enterMain();
        showNotice('pair-info', {
          tone: 'info',
          title: 'This QR code was already used',
          text: 'This phone is still paired with the laptop, so PhoneCam simply carries on.',
          dismissible: true,
          timeoutMs: 12000,
        });
        return;
      }
      showPairScreen({ tone: 'error', message: INVALID_CODE_MESSAGE });
      return;
    }
    if (res.status >= 500) {
      showPairScreen({
        tone: 'error',
        message: 'The laptop had a problem while pairing. Please try again.',
        retry: () => runPairing(code),
      });
      return;
    }
    showPairScreen({
      tone: 'error',
      message: 'The laptop could not pair with this phone. On the laptop, click Pair a phone (or New code) and scan the new QR code.',
    });
  }

  function showRateLimited(code, retryAfter) {
    let left = Number.isFinite(retryAfter) && retryAfter > 0 ? Math.ceil(retryAfter) : 60;
    const update = () => {
      if (left > 0) {
        showPairScreen({
          tone: 'error',
          message: `Too many pairing attempts. Please wait ${plural(left, 'second')}, then try again.`,
          retry: () => runPairing(code),
          retryDisabled: true,
          retryLabel: `Try again in ${left}s`,
        });
      } else {
        clearInterval(pairCountdownTimer);
        showPairScreen({ tone: 'info', message: 'You can try again now.', retry: () => runPairing(code) });
      }
    };
    clearInterval(pairCountdownTimer);
    update();
    pairCountdownTimer = setInterval(() => {
      left -= 1;
      update();
    }, 1000);
  }

  function savePairing(body, name) {
    app.token = body.token;
    app.device = {
      device_id: str(body.device_id, 100),
      device_name: str(body.device_name, 80) || name,
      laptop: str(body.laptop, 80),
      paired_at: new Date().toISOString(),
      video: null,
    };
    app.storageWorks = storage.set(STORAGE_KEYS.token, app.token);
    saveDevice();
    saveSettings();
    if (!app.storageWorks) {
      showNotice('storage', {
        tone: 'warn',
        title: "This browser won't remember the pairing",
        text: 'PhoneCam works now, but next time you will need to scan the QR code again. (Private browsing can cause this.)',
        dismissible: true,
      });
    }
  }

  /** The laptop no longer accepts our token: forget it and ask for a new QR scan. */
  function unpair(message) {
    cam.wanted = false;
    teardownConnection();
    stopCamera();
    app.token = null;
    app.device = null;
    conn.welcome = null;
    storage.remove(STORAGE_KEYS.token);
    storage.remove(STORAGE_KEYS.device);
    clearAllNotices();
    showPairScreen({ tone: 'error', message });
  }

  /** "Forget this laptop" in Settings. */
  function forgetLaptop() {
    cam.wanted = false;
    teardownConnection();
    stopCamera();
    app.token = null;
    app.device = null;
    conn.welcome = null;
    storage.remove(STORAGE_KEYS.token);
    storage.remove(STORAGE_KEYS.device);
    storage.remove(STORAGE_KEYS.settings);
    app.settings = { ...DEFAULT_SETTINGS };
    tx.quality = chosenQuality();
    clearAllNotices();
    showPairScreen({
      tone: 'info',
      message: 'This phone has forgotten the laptop. To use it again, scan the QR code in PhoneCam on the laptop. (You can also remove this phone from the list on the laptop.)',
    });
  }

  // ================================================================== connection

  function connect() {
    if (!app.token || app.useApp || checkAppChosenElsewhere()) return;
    clearTimeout(conn.retryTimer);
    clearTimeout(conn.connectTimer);
    clearInterval(conn.pingTimer);
    conn.retryTimer = 0;
    conn.connectTimer = 0;
    conn.pingTimer = 0;
    if (conn.ws) {
      const old = conn.ws;
      detachSocket(old);
      try { old.close(); } catch (e) { /* already closed */ }
    }
    conn.ws = null;
    const session = ++conn.session;
    conn.status = 'connecting';
    conn.welcomed = false;
    conn.unauthorized = false;
    conn.replaced = false;
    conn.busy = false;
    renderAll();

    let ws;
    try {
      ws = new WebSocket(`wss://${location.host}/ws`);
    } catch (err) {
      onSocketClosed(1006);
      return;
    }
    conn.ws = ws;
    conn.connectTimer = setTimeout(() => dropSocket(session), CONNECT_TIMEOUT_MS);

    ws.onopen = () => {
      if (session !== conn.session) return;
      clearTimeout(conn.connectTimer);
      conn.connectTimer = setTimeout(() => dropSocket(session), WELCOME_TIMEOUT_MS);
      conn.lastMessageAt = now();
      sendJson({
        type: 'hello',
        version: PROTOCOL_VERSION,
        token: app.token,
        client: { name: deviceName(), ua: UA.slice(0, 300) },
      });
    };
    ws.onmessage = (event) => {
      if (session !== conn.session) return;
      conn.lastMessageAt = now();
      if (typeof event.data !== 'string') return;   // the laptop only sends JSON text
      let msg;
      try { msg = JSON.parse(event.data); } catch (e) { return; }
      if (msg && typeof msg === 'object' && typeof msg.type === 'string') handleMessage(msg);
    };
    ws.onclose = (event) => {
      if (session !== conn.session) return;
      onSocketClosed(event.code);
    };
    ws.onerror = () => { /* a close event always follows */ };
  }

  /** Reconnect right away (Reconnect button, page visible again). */
  function connectNow() {
    if (app.screen !== 'main' || !app.token) return;
    conn.attempt = 0;
    connect();
  }

  function detachSocket(ws) {
    ws.onopen = null;
    ws.onmessage = null;
    ws.onclose = null;
    ws.onerror = null;
  }

  /** Give up on a socket that is not answering. Closing a dead socket can take long, so we don't wait for it. */
  function dropSocket(session) {
    if (session !== conn.session || !conn.ws) return;
    const ws = conn.ws;
    detachSocket(ws);
    try { ws.close(); } catch (e) { /* ignore */ }
    onSocketClosed(1006);
  }

  /** Close the connection for good (unpaired / forgotten). No reconnect. */
  function teardownConnection() {
    clearTimeout(conn.retryTimer);
    clearTimeout(conn.connectTimer);
    clearInterval(conn.pingTimer);
    conn.retryTimer = 0;
    conn.connectTimer = 0;
    conn.pingTimer = 0;
    if (conn.ws) {
      const ws = conn.ws;
      detachSocket(ws);
      try { ws.close(1000); } catch (e) { /* ignore */ }
    }
    conn.ws = null;
    conn.session += 1;
    conn.welcomed = false;
    conn.status = 'idle';
    conn.attempt = 0;
    conn.laptopClosed = false;
    conn.rttMs = null;
    resetTransport();
  }

  function onSocketClosed(code) {
    clearTimeout(conn.connectTimer);
    clearInterval(conn.pingTimer);
    conn.connectTimer = 0;
    conn.pingTimer = 0;
    const wasWelcomed = conn.welcomed;
    conn.ws = null;
    conn.welcomed = false;
    conn.rttMs = null;
    conn.session += 1;             // late toBlob callbacks of this socket are dropped
    resetTransport();
    if (wasWelcomed || !conn.disconnectedSince) conn.disconnectedSince = now();

    if (code === CLOSE_UNAUTHORIZED || code === CLOSE_REVOKED || conn.unauthorized) {
      unpair('This phone is no longer paired ' + DASH + ' scan the QR code on the laptop again.');
      return;
    }
    if (code === CLOSE_REPLACED || conn.replaced) {
      // Another tab or phone took over. Release the camera and wait for the user.
      conn.status = 'stopped';
      showNotice('conn', {
        tone: 'warn',
        title: 'PhoneCam was opened in another tab or on another phone',
        text: 'Only one can send video at a time. Tap Reconnect to use this one again.',
        actions: [{ label: 'Reconnect', primary: true, onClick: () => { clearNotice('conn'); connectNow(); } }],
      });
      reconcileCamera();
      renderAll();
      return;
    }
    if (code === CLOSE_BUSY || conn.busy) {
      // The laptop refused us: another paired phone is live. No automatic retry.
      conn.status = 'stopped';
      showNotice('conn', {
        tone: 'warn',
        title: 'Another phone is sending video to this laptop',
        text: 'Only one phone can send video at a time. When the other phone stops, tap Reconnect.',
        actions: [{ label: 'Reconnect', primary: true, onClick: () => { clearNotice('conn'); connectNow(); } }],
      });
      reconcileCamera();
      renderAll();
      return;
    }
    if (conn.laptopClosed) {
      showNotice('closed', {
        tone: 'info',
        title: 'PhoneCam on the laptop was closed',
        text: 'This page reconnects by itself when PhoneCam is started again on the laptop.',
      });
    }
    scheduleRetry();
  }

  function scheduleRetry() {
    const delayS = conn.laptopClosed
      ? SLOW_RETRY_S
      : RETRY_DELAYS_S[Math.min(conn.attempt, RETRY_DELAYS_S.length - 1)];
    conn.attempt += 1;
    conn.status = 'retrying';
    conn.retryAt = now() + delayS * 1000;
    clearTimeout(conn.retryTimer);
    // A hidden page doesn't reconnect: it would take the session from a visible tab
    // that is streaming. Status stays 'retrying' and onPageVisible() connects at once.
    conn.retryTimer = setTimeout(() => {
      conn.retryTimer = 0;
      if (isVisible()) connect();
    }, delayS * 1000);
    if (conn.attempt >= RELOAD_HINT_AFTER && !conn.laptopClosed && isVisible()) {
      // A browser's certificate exception expires (about weekly, and for every new
      // laptop address): the WebSocket then fails silently. A reload shows the warning.
      showNotice('reach', {
        tone: 'info',
        title: "Can't reach PhoneCam on the laptop",
        text: "Check that the laptop is on your phone's hotspot and PhoneCam is running. If it still " +
          "doesn't connect, reload this page. If the browser then warns that the connection is not " +
          'private, accept it only on your hotspot and only if the address matches the one in the ' +
          'PhoneCam window on the laptop.',
        actions: [{ label: 'Reload page', primary: true, onClick: () => location.reload() }],
        dismissible: true,
      });
    }
    renderAll();
  }

  function sendJson(obj) {
    const ws = conn.ws;
    if (!ws || ws.readyState !== WebSocket.OPEN) return false;
    try {
      ws.send(JSON.stringify(obj));
      return true;
    } catch (e) {
      return false;
    }
  }

  function sendPing() {
    if (conn.welcomed) sendJson({ type: 'ping', t: Date.now() });
  }

  /** Tell the laptop whether we are capturing (it shows a "paused" card otherwise). */
  function sendState() {
    if (!conn.welcomed) return;
    sendJson({ type: 'state', state: cam.running ? 'live' : 'paused', camera: cam.label || '' });
  }

  function handleMessage(msg) {
    switch (msg.type) {
      case 'welcome':
        onWelcome(msg);
        break;
      case 'ack':
        onAck(msg);
        break;
      case 'pong':
        if (typeof msg.t === 'number' && Number.isFinite(msg.t)) {
          const rtt = Date.now() - msg.t;
          if (rtt >= 0 && rtt < 60000) conn.rttMs = rtt;
        }
        break;
      case 'error':
        if (msg.code === 'unauthorized') conn.unauthorized = true;
        if (msg.code === 'busy') conn.busy = true;
        break;
      case 'revoked':
        conn.unauthorized = true;
        break;
      case 'replaced':
        conn.replaced = true;
        break;
      case 'bye':
        conn.laptopClosed = true;
        break;
      default:
        break;   // unknown types are ignored (forward compatibility)
    }
  }

  function onWelcome(msg) {
    clearTimeout(conn.connectTimer);
    conn.connectTimer = 0;
    const video = sanitizeVideo(msg) || { ...DEFAULT_VIDEO };
    const laptop = str(msg.laptop, 80);
    const name = str(msg.device_name, 80);
    conn.welcome = { ...video, laptop, deviceName: name };
    conn.welcomed = true;
    conn.status = 'connected';
    conn.attempt = 0;
    conn.disconnectedSince = 0;
    conn.laptopClosed = false;
    conn.lastMessageAt = now();

    // Remember the laptop's name and picture format for next time.
    if (app.device) {
      if (laptop) app.device.laptop = laptop;
      if (name) app.device.device_name = name;
      app.device.video = video;
      saveDevice();
    }

    clearNotice('conn');
    clearNotice('closed');
    clearNotice('battery');
    clearNotice('reach');
    cam.pausedForBattery = false;
    resetTransport();
    ensureCanvases(video.width, video.height);
    clearInterval(conn.pingTimer);
    conn.pingTimer = setInterval(sendPing, PING_INTERVAL_MS);
    sendPing();

    const p = cam.params;
    if (cam.running && p && (p.width !== video.width || p.height !== video.height || p.fps !== video.fps)) {
      restartCamera();   // the laptop's format changed: reopen the camera with matching settings
    } else {
      sendState();
      reconcileCamera();
    }
    if (!els.sheet.hidden) populateFpsOptions();
    renderAll();
  }

  // ================================================================== camera

  /**
   * Start or stop the camera so it matches what should happen right now. Every event
   * that could change the answer (Start/Stop, page shown/hidden, laptop connected or
   * gone, another tab took over) calls this.
   */
  function reconcileCamera() {
    const shouldRun = app.screen === 'main' && Boolean(app.token) && cam.wanted &&
      !cam.pausedForBattery && conn.status !== 'stopped' && isVisible();
    if (shouldRun && !cam.running && !cam.starting) {
      startCamera();
    } else if (!shouldRun && (cam.running || cam.starting)) {
      stopCamera();
    }
  }

  function restartCamera() {
    if (!cam.running && !cam.starting) return;
    stopCamera();
    reconcileCamera();
  }

  async function startCamera() {
    if (cam.running || cam.starting) return;
    const token = ++cam.startToken;
    cam.starting = true;
    clearNotice('camera');
    renderAll();
    const target = videoTarget();
    let pattern = null;
    let stream = null;
    try {
      if (app.testMode) {
        pattern = createTestPattern(target.width, target.height, target.fps);
        stream = pattern.stream;
      } else {
        stream = await openCamera(target);
      }
      if (token !== cam.startToken) {
        // Stop was pressed or the page was hidden while the camera was opening.
        if (pattern) pattern.stop(); else stopTracks(stream);
        return;
      }
      const track = stream.getVideoTracks()[0];
      if (!track) throw namedError('NotFoundError', 'No video track');

      cam.stream = stream;
      cam.track = track;
      cam.pattern = pattern;
      cam.label = pattern ? 'Test pattern' : cameraLabel(track);
      cam.params = { width: target.width, height: target.height, fps: target.fps };
      cam.startedAt = now();
      cam.running = true;
      cam.starting = false;
      track.addEventListener('ended', () => onTrackEnded(token));
      attachVideo(stream);

      ensureCanvases(target.width, target.height);
      tx.liveSince = now();
      tx.nextDueAt = 0;
      startFrameLoop();
      setupZoom();
      acquireWakeLock();
      sendState();
      if (!els.sheet.hidden) refreshCameraList();
    } catch (err) {
      const current = token === cam.startToken;   // false: Stop/hide happened meanwhile
      if (current && cam.running) {
        stopCamera();   // failed half-way (after the stream was attached): clean up fully
      } else if (pattern) {
        pattern.stop();
      } else {
        stopTracks(stream);
      }
      if (!current) return;   // cancelled: nothing to report
      cam.starting = false;
      cam.wanted = false;   // don't retry by itself (e.g. no endless permission prompts)
      showNotice('camera', cameraErrorNotice(err));
    } finally {
      renderAll();
    }
  }

  /**
   * getUserMedia with the laptop's size and frame rate as *ideal* values. If the browser
   * says the constraints can't be met (OverconstrainedError), retry with fewer of them.
   */
  async function openCamera(target) {
    const md = navigator.mediaDevices;
    if (!window.isSecureContext || !md || typeof md.getUserMedia !== 'function') {
      throw namedError('NoMediaDevices', 'navigator.mediaDevices is not available');
    }
    const s = app.settings;
    const size = {
      width: { ideal: target.width },
      height: { ideal: target.height },
      frameRate: { ideal: target.fps },
    };
    const attempts = [];
    if (s.deviceId) attempts.push({ deviceId: { exact: s.deviceId }, ...size });
    attempts.push({ facingMode: s.facing, ...size });
    attempts.push({ facingMode: s.facing });
    attempts.push(true);

    let lastError = null;
    for (let i = 0; i < attempts.length; i += 1) {
      try {
        const stream = await md.getUserMedia({ audio: false, video: attempts[i] });
        if (s.deviceId && i > 0) {
          // The chosen camera is gone (device ids can change): fall back to automatic.
          s.deviceId = '';
          saveSettings();
          showNotice('camera-info', {
            tone: 'info',
            title: "The chosen camera isn't available",
            text: 'PhoneCam is using the automatic choice instead. You can pick another camera in Settings.',
            dismissible: true,
            timeoutMs: 10000,
          });
        }
        return stream;
      } catch (err) {
        lastError = err;
        const name = err && err.name;
        if (name !== 'OverconstrainedError' && name !== 'ConstraintNotSatisfiedError') throw err;
      }
    }
    throw lastError;
  }

  function stopTracks(stream) {
    if (!stream) return;
    for (const track of stream.getTracks()) {
      try { track.stop(); } catch (e) { /* ignore */ }
    }
  }

  function attachVideo(stream) {
    const v = els.video;
    v.muted = true;            // required for autoplay on iOS (the stream has no audio anyway)
    v.defaultMuted = true;
    v.playsInline = true;      // iOS: play inside the page, not full screen
    v.srcObject = stream;
    const played = v.play();
    if (played && typeof played.catch === 'function') played.catch(() => { /* autoplay attribute retries */ });
  }

  /**
   * Stop capturing and release the camera. Does not change cam.wanted, so the camera can
   * come back by itself (page visible again, laptop reachable again).
   */
  function stopCamera() {
    const wasActive = cam.running || cam.starting;
    cam.startToken += 1;
    cam.starting = false;
    cam.running = false;
    stopFrameLoop();
    if (cam.pattern) cam.pattern.stop();
    else stopTracks(cam.stream);
    cam.pattern = null;
    cam.stream = null;
    cam.track = null;
    const v = els.video;
    try { v.pause(); } catch (e) { /* ignore */ }
    v.srcObject = null;
    els.zoomRow.hidden = true;
    zoom.wanted = null;
    zoom.applied = null;
    releaseWakeLock();
    tx.encodeId += 1;
    tx.encoding = false;
    if (wasActive) sendState();
    renderAll();
  }

  /** The browser ended the track itself (camera taken by another app, permission revoked). */
  function onTrackEnded(token) {
    if (token !== cam.startToken || !cam.running) return;
    cam.wanted = false;
    stopCamera();
    showNotice('camera', {
      tone: 'error',
      title: 'The camera stopped',
      text: 'Another app may be using the camera. Close it, then tap Try again.',
      actions: [{ label: 'Try again', primary: true, onClick: userStartCamera }],
    });
  }

  function cameraLabel(track) {
    let facing = '';
    try { facing = (track.getSettings && track.getSettings().facingMode) || ''; } catch (e) { /* ignore */ }
    const raw = str(track.label, 60);
    if (app.settings.deviceId && raw) return raw;
    if (facing === 'user') return 'Front camera';
    if (facing === 'environment') return 'Back camera';
    return raw || (app.settings.facing === 'user' ? 'Front camera' : 'Back camera');
  }

  function currentFacing() {
    try {
      const facing = cam.track && cam.track.getSettings && cam.track.getSettings().facingMode;
      if (facing === 'user' || facing === 'environment') return facing;
    } catch (e) { /* ignore */ }
    return app.settings.facing;
  }

  /** Plain-words help for getUserMedia errors. */
  function cameraErrorNotice(err) {
    const name = (err && err.name) || '';
    const tryAgain = { label: 'Try again', primary: true, onClick: userStartCamera };
    if (name === 'NoMediaDevices') {
      return {
        tone: 'error',
        title: 'The camera only works on the secure PhoneCam page',
        text: [
          'Open the https:// link from the QR code on the laptop (scan it again if needed).',
          'If the link opened inside another app, open it in Chrome or Safari instead.',
        ],
      };
    }
    if (name === 'NotAllowedError' || name === 'PermissionDeniedError' || name === 'SecurityError') {
      let steps;
      if (IS_IOS && /CriOS/.test(UA)) {
        steps = [
          `To allow it: open iPhone Settings ${ARROW} Chrome ${ARROW} turn on Camera. Then reload this page.`,
        ];
      } else if (IS_IOS) {
        steps = [
          `To allow it in Safari: tap the "aA" (page menu) button in the address bar ${ARROW} Website Settings ${ARROW} Camera ${ARROW} Allow. Then reload this page.`,
          `Still blocked? Open iPhone Settings ${ARROW} Safari ${ARROW} Camera ${ARROW} Allow.`,
        ];
      } else {
        steps = [
          `To allow it in Chrome: tap the icon left of the address (a lock or tune icon) ${ARROW} Permissions ${ARROW} Camera ${ARROW} Allow. Then reload this page.`,
          `Still blocked? Open Android Settings ${ARROW} Apps ${ARROW} Chrome ${ARROW} Permissions ${ARROW} Camera ${ARROW} Allow.`,
        ];
      }
      return {
        tone: 'error',
        title: 'Camera access is blocked for this page',
        text: steps,
        actions: [{ label: 'Reload page', primary: true, onClick: () => location.reload() }],
      };
    }
    if (name === 'NotReadableError' || name === 'TrackStartError' || name === 'AbortError') {
      return {
        tone: 'error',
        title: 'Another app is using the camera',
        text: 'Close the other app (for example a video call or the Camera app), then tap Try again.',
        actions: [tryAgain],
      };
    }
    if (name === 'NotFoundError' || name === 'DevicesNotFoundError') {
      return {
        tone: 'error',
        title: 'No camera found',
        text: 'The browser could not find a camera on this phone.',
        actions: [tryAgain],
      };
    }
    if (name === 'OverconstrainedError' || name === 'ConstraintNotSatisfiedError') {
      return {
        tone: 'error',
        title: "The camera couldn't start with these settings",
        text: 'Pick another camera in Settings, or tap Try again.',
        actions: [tryAgain],
      };
    }
    if (name === 'TestPatternUnsupported') {
      return { tone: 'error', title: "This browser can't show the test pattern", text: 'Open the page without ?test=1 to use the camera.' };
    }
    return {
      tone: 'error',
      title: "The camera couldn't start",
      text: `Please tap Try again. (${name || 'unknown error'})`,
      actions: [tryAgain],
    };
  }

  // -------------------------------------------------------------- user actions

  function userStartCamera() {
    clearNotice('camera');
    clearNotice('battery');
    cam.wanted = true;
    cam.pausedForBattery = false;   // the 30 s battery clock restarts from cam.startedAt
    if (conn.status === 'stopped') {
      clearNotice('conn');
      connectNow();   // Start after "another tab took over" also takes the connection back
    }
    reconcileCamera();
    renderAll();
  }

  function userStopCamera() {
    cam.wanted = false;
    cam.pausedForBattery = false;
    clearNotice('battery');
    reconcileCamera();
    renderAll();
  }

  function switchCamera() {
    if (app.testMode) return;
    app.settings.facing = currentFacing() === 'user' ? 'environment' : 'user';
    app.settings.deviceId = '';
    saveSettings();
    renderAll();
    restartCamera();
  }

  function rotateOutput() {
    app.settings.rotation = (app.settings.rotation + 90) % 360;
    saveSettings();
    renderAll();
  }

  // -------------------------------------------------------------- zoom

  function setupZoom() {
    els.zoomRow.hidden = true;
    const track = cam.track;
    if (!track || typeof track.getCapabilities !== 'function') return;
    let caps = null;
    try { caps = track.getCapabilities(); } catch (e) { return; }
    const z = caps && caps.zoom;
    if (!z || typeof z.min !== 'number' || typeof z.max !== 'number' || !(z.max > z.min)) return;
    let current = z.min;
    try {
      const settings = track.getSettings();
      if (typeof settings.zoom === 'number') current = settings.zoom;
    } catch (e) { /* ignore */ }
    els.zoom.min = String(z.min);
    els.zoom.max = String(z.max);
    els.zoom.step = String(z.step > 0 ? z.step : 0.1);
    els.zoom.value = String(current);
    zoom.applied = current;
    zoom.wanted = current;
    setText(els.zoomValue, `${current.toFixed(1)}${TIMES}`);
    els.zoomRow.hidden = false;
  }

  /** Apply the slider value; while one applyConstraints runs, only the latest value is kept. */
  async function applyZoom() {
    if (zoom.busy) return;
    zoom.busy = true;
    try {
      while (cam.track && zoom.wanted !== null && zoom.wanted !== zoom.applied) {
        const value = zoom.wanted;
        await cam.track.applyConstraints({ advanced: [{ zoom: value }] });
        zoom.applied = value;
      }
    } catch (e) {
      /* the camera refused this zoom level: keep the previous one */
    } finally {
      zoom.busy = false;
    }
  }

  // -------------------------------------------------------------- test pattern

  /**
   * ?test=1: an animated canvas (colour bars, a moving square and a clock) captured with
   * canvas.captureStream(), so the whole pipeline can be tested without a camera or a
   * permission prompt. Drawn with a timer so it also runs where animation frames don't.
   */
  function createTestPattern(width, height, fps) {
    const canvas = document.createElement('canvas');
    canvas.width = width;
    canvas.height = height;
    const ctx = canvas.getContext('2d', { alpha: false });
    if (!ctx || typeof canvas.captureStream !== 'function') {
      throw namedError('TestPatternUnsupported', 'canvas.captureStream is not available');
    }
    const bars = ['#c0c0c0', '#c0c000', '#00c0c0', '#00c000', '#c000c0', '#c00000', '#0000c0'];
    const pad = (n, len = 2) => String(n).padStart(len, '0');
    let frame = 0;

    const draw = () => {
      frame += 1;
      const barsH = Math.round(height * 0.62);
      const barW = width / bars.length;
      bars.forEach((colour, i) => {
        ctx.fillStyle = colour;
        ctx.fillRect(Math.floor(i * barW), 0, Math.ceil(barW) + 1, barsH);
      });
      ctx.fillStyle = '#11161d';
      ctx.fillRect(0, barsH, width, height - barsH);

      // A white square that crosses the picture and back every 4 seconds.
      const size = Math.round((height - barsH) * 0.6);
      const phase = (performance.now() / 4000) % 1;
      const travel = phase < 0.5 ? phase * 2 : 2 - phase * 2;
      ctx.fillStyle = '#ffffff';
      ctx.fillRect(Math.round(travel * (width - size)), barsH + Math.round((height - barsH - size) / 2), size, size);

      // Label and clock in a dark box.
      const d = new Date();
      const clock = `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}.${pad(d.getMilliseconds(), 3)}`;
      const fontPx = Math.max(10, Math.round(height * 0.075));
      const boxTop = Math.round(height * 0.12);
      ctx.fillStyle = 'rgba(0, 0, 0, 0.72)';
      ctx.fillRect(Math.round(width * 0.2), boxTop, Math.round(width * 0.6), Math.round(fontPx * 3.3));
      ctx.fillStyle = '#ffffff';
      ctx.textAlign = 'center';
      ctx.textBaseline = 'middle';
      ctx.font = `700 ${fontPx}px system-ui, -apple-system, "Segoe UI", Roboto, sans-serif`;
      ctx.fillText('TEST PATTERN', width / 2, boxTop + fontPx * 1.0);
      ctx.font = `600 ${fontPx}px ui-monospace, Menlo, Consolas, monospace`;
      ctx.fillText(`${clock}  #${frame}`, width / 2, boxTop + fontPx * 2.3);
    };

    draw();
    const timer = setInterval(draw, Math.max(10, Math.round(1000 / fps)));
    const stream = canvas.captureStream(fps);
    return {
      stream,
      stop() {
        clearInterval(timer);
        stopTracks(stream);
      },
    };
  }

  // ================================================================== frame pipeline

  function ensureCanvases(width, height) {
    if (!tx.canvas) {
      tx.canvas = document.createElement('canvas');
      tx.ctx = tx.canvas.getContext('2d', { alpha: false });
      tx.bg = els.previewBg;
      tx.bgCtx = tx.bg.getContext('2d', { alpha: false });
    }
    if (tx.width !== width || tx.height !== height) {
      tx.width = width;
      tx.height = height;
      tx.canvas.width = width;
      tx.canvas.height = height;
      tx.bg.width = BLUR_WIDTH;
      tx.bg.height = Math.max(1, Math.round((BLUR_WIDTH * height) / width));
    }
  }

  /** Forget frames in flight (new socket, or socket gone). Keeps the adapted quality. */
  function resetTransport() {
    tx.inFlight = 0;
    tx.sentAt = [];
    tx.encodeId += 1;
    tx.encoding = false;
    tx.retryWanted = false;
    tx.nextDueAt = 0;
    tx.ackTimes = [];
    tx.rtts = [];
    tx.lastAdaptAt = now();
    tx.liveSince = now();
  }

  function startFrameLoop() {
    stopFrameLoop();
    armTick();
  }

  function stopFrameLoop() {
    tx.tickGen += 1;
    clearPendingTick();
  }

  function clearPendingTick() {
    clearTimeout(tx.tickTimer);
    tx.tickTimer = 0;
    if (tx.tickHandle) {
      try {
        if (tx.tickKind === 'video') {
          if (typeof els.video.cancelVideoFrameCallback === 'function') els.video.cancelVideoFrameCallback(tx.tickHandle);
        } else {
          cancelAnimationFrame(tx.tickHandle);
        }
      } catch (e) { /* ignore */ }
      tx.tickHandle = 0;
    }
  }

  /**
   * Schedule the next frame tick: on the next camera frame (requestVideoFrameCallback),
   * else on the next animation frame. A timer backs both up, so the loop never stalls
   * (e.g. a camera that briefly stops delivering frames). In dim mode the video is
   * covered, so animation frames are used rather than relying on video presentation.
   */
  function armTick() {
    const gen = ++tx.tickGen;
    const fire = () => {
      if (gen !== tx.tickGen) return;
      clearPendingTick();
      onTick();
    };
    const video = els.video;
    if (typeof video.requestVideoFrameCallback === 'function' && !app.dimmed) {
      tx.tickKind = 'video';
      tx.tickHandle = video.requestVideoFrameCallback(fire);
    } else {
      tx.tickKind = 'raf';
      tx.tickHandle = requestAnimationFrame(fire);
    }
    tx.tickTimer = setTimeout(fire, Math.max(250, Math.round(2000 / effectiveFps())));
  }

  function onTick() {
    if (!cam.running) return;
    armTick();
    try {
      tick();
    } catch (err) {
      // A broken frame must never stop the loop.
      console.warn('PhoneCam: frame skipped', err);
    }
  }

  function tick() {
    const video = els.video;
    const vw = video.videoWidth;
    const vh = video.videoHeight;
    if (video.readyState < 2 || !vw || !vh) return;   // no picture yet
    const t = now();
    const target = videoTarget();
    ensureCanvases(target.width, target.height);

    // Keep the blurred sides of the preview moving even when nothing is sent (cheap: 32x18).
    if (app.settings.framing === 'blur' && !app.dimmed && t - tx.bgDrawnAt > 200) drawBlurBackground(video, vw, vh);

    const ws = conn.ws;
    if (!conn.welcomed || !ws || ws.readyState !== WebSocket.OPEN) return;

    const interval = 1000 / effectiveFps();
    // Too early for the next frame? Half an interval of slack absorbs the jitter of
    // frame callbacks (they land on screen refreshes); nextDueAt still advances by a
    // full interval per frame sent, so the long-run rate never exceeds the target.
    if (t + interval * 0.5 < tx.nextDueAt) return;
    if (tx.encoding) {
      if (t - tx.encodeStartedAt < ENCODE_STALL_MS) {
        skipFrame();
        return;
      }
      tx.encoding = false;   // the browser never called back: don't wait forever
    }
    if (tx.inFlight >= maxInFlight() || ws.bufferedAmount > MAX_BUFFERED_BYTES) {
      skipFrame();   // the laptop or the Wi-Fi is behind
      return;
    }
    tx.retryWanted = false;
    tx.nextDueAt = Math.max(tx.nextDueAt + interval, t);
    renderFrame(video, vw, vh);
    encodeAndSend();
  }

  /**
   * A frame was due but had to be skipped (encoder busy or too many frames unacknowledged).
   * Rather than waiting for the next camera frame (up to a whole frame interval away, which
   * would halve the frame rate when encoding takes about one interval), try again with the
   * then-current picture as soon as the encode finishes or an ack arrives.
   */
  function skipFrame() {
    tx.framesSkipped += 1;
    tx.retryWanted = true;
  }

  function retrySkippedFrame() {
    if (!tx.retryWanted || !cam.running) return;
    tx.retryWanted = false;
    setTimeout(() => {
      if (!cam.running) return;
      try {
        tick();   // all the usual limits apply again
      } catch (err) {
        console.warn('PhoneCam: frame skipped', err);
      }
    }, 0);
  }

  /**
   * Draw `src` (sw x sh) into the cw x ch area of `ctx`: rotated clockwise by `rotation`
   * degrees, then mirrored if `flip`, scaled to fit inside ('contain') or to cover
   * ('cover') the area, centred. Returns the size of the area the picture covers.
   */
  function drawRotated(ctx, src, sw, sh, cw, ch, rotation, flip, fit) {
    const quarter = rotation === 90 || rotation === 270;
    const rw = quarter ? sh : sw;
    const rh = quarter ? sw : sh;
    const scale = fit === 'cover' ? Math.max(cw / rw, ch / rh) : Math.min(cw / rw, ch / rh);
    const dw = sw * scale;
    const dh = sh * scale;
    ctx.save();
    if (flip) {
      ctx.translate(cw, 0);
      ctx.scale(-1, 1);
    }
    ctx.translate(cw / 2, ch / 2);
    if (rotation) ctx.rotate((rotation * Math.PI) / 180);
    ctx.drawImage(src, -dw / 2, -dh / 2, dw, dh);
    ctx.restore();
    return { width: rw * scale, height: rh * scale };
  }

  /** The video scaled down to 32x18 (cover). Scaled up again it is a cheap, smooth blur. */
  function drawBlurBackground(video, vw, vh) {
    const s = app.settings;
    const c = tx.bgCtx;
    c.imageSmoothingEnabled = true;
    c.imageSmoothingQuality = 'high';   // averages the pixels instead of sampling a few
    drawRotated(c, video, vw, vh, tx.bg.width, tx.bg.height, s.rotation, s.flip, 'cover');
    tx.bgDrawnAt = now();
  }

  /** Compose one output frame (W x H) from the current video frame. */
  function renderFrame(video, vw, vh) {
    const s = app.settings;
    const ctx = tx.ctx;
    const W = tx.width;
    const H = tx.height;
    ctx.imageSmoothingEnabled = true;
    ctx.imageSmoothingQuality = 'low';
    if (s.framing === 'fill') {
      drawRotated(ctx, video, vw, vh, W, H, s.rotation, s.flip, 'cover');
      return;
    }
    // Will the fitted picture leave empty bands at the sides (or top and bottom)?
    const quarter = s.rotation === 90 || s.rotation === 270;
    const rw = quarter ? vh : vw;
    const rh = quarter ? vw : vh;
    const fit = Math.min(W / rw, H / rh);
    const leavesBands = rw * fit < W - 1 || rh * fit < H - 1;
    if (leavesBands) {
      if (s.framing === 'blur') {
        drawBlurBackground(video, vw, vh);
        ctx.imageSmoothingQuality = 'high';
        ctx.drawImage(tx.bg, 0, 0, W, H);
        ctx.imageSmoothingQuality = 'low';
        ctx.fillStyle = BLUR_DARKEN;
        ctx.fillRect(0, 0, W, H);
      } else {
        ctx.fillStyle = '#000';
        ctx.fillRect(0, 0, W, H);
      }
    }
    drawRotated(ctx, video, vw, vh, W, H, s.rotation, s.flip, 'contain');
  }

  function encodeAndSend() {
    const session = conn.session;
    const ws = conn.ws;
    const id = ++tx.encodeId;
    tx.encoding = true;
    tx.encodeStartedAt = now();
    const done = (blob) => {
      if (id === tx.encodeId) tx.encoding = false;
      sendEncoded(blob, session, ws);
      retrySkippedFrame();   // the encoder is free again
    };
    try {
      tx.canvas.toBlob(done, 'image/jpeg', tx.quality);
    } catch (e) {
      if (id === tx.encodeId) tx.encoding = false;
    }
  }

  function sendEncoded(blob, session, ws) {
    if (!blob || session !== conn.session || !conn.welcomed || ws.readyState !== WebSocket.OPEN) return;
    if (blob.size > MAX_FRAME_BYTES) {
      tx.quality = MIN_QUALITY;   // can only happen with huge, noisy pictures
      return;
    }
    if (tx.inFlight >= maxInFlight()) return;
    try {
      ws.send(blob);
    } catch (e) {
      return;
    }
    tx.inFlight += 1;
    tx.sentAt.push(now());
    tx.framesSent += 1;
  }

  function onAck(msg) {
    const t = now();
    const sentAt = tx.sentAt.shift();
    if (tx.inFlight > 0) tx.inFlight -= 1;
    if (typeof sentAt === 'number') tx.rtts.push([t, t - sentAt]);
    if (msg.ok === true) {
      tx.framesAcked += 1;
      tx.ackTimes.push(t);
    } else {
      tx.framesRejected += 1;
    }
    const cutoff = t - 2 * ADAPT_WINDOW_MS;
    while (tx.ackTimes.length && tx.ackTimes[0] < cutoff) tx.ackTimes.shift();
    while (tx.rtts.length && tx.rtts[0][0] < cutoff) tx.rtts.shift();
    adaptQuality(t);
    retrySkippedFrame();   // room for another frame in flight
  }

  /**
   * Every ~2 s: if frames take long to be acknowledged (slow Wi-Fi or a busy laptop),
   * send smaller JPEGs; when it is fast again, go back up to the chosen quality.
   */
  function adaptQuality(t) {
    if (t - tx.lastAdaptAt < ADAPT_WINDOW_MS) return;
    const recent = tx.rtts.filter((entry) => entry[0] >= t - ADAPT_WINDOW_MS);
    if (recent.length < 3) return;
    tx.lastAdaptAt = t;
    const avg = recent.reduce((sum, entry) => sum + entry[1], 0) / recent.length;
    const target = chosenQuality();
    if (avg > SLOW_ACK_MS) {
      tx.quality = Math.max(MIN_QUALITY, round2(tx.quality - QUALITY_STEP));
    } else if (avg < FAST_ACK_MS && tx.quality < target) {
      tx.quality = Math.min(target, round2(tx.quality + QUALITY_STEP));
    }
    if (tx.quality > target) tx.quality = target;
  }

  /** Frames per second the laptop accepted over the last ~2 s. */
  function measuredFps() {
    const t = now();
    const since = t - 2000;
    let n = 0;
    for (let i = tx.ackTimes.length - 1; i >= 0 && tx.ackTimes[i] >= since; i -= 1) n += 1;
    const spanMs = Math.min(2000, Math.max(500, t - tx.liveSince));
    return (n * 1000) / spanMs;
  }

  // ================================================================== wake lock

  async function acquireWakeLock() {
    if (!app.settings.keepAwake || !cam.running || !isVisible()) return;
    if (wake.sentinel || wake.pending) return;
    if (!navigator.wakeLock || typeof navigator.wakeLock.request !== 'function') return;   // silently skip
    wake.pending = true;
    try {
      const sentinel = await navigator.wakeLock.request('screen');
      if (!cam.running || !app.settings.keepAwake || !isVisible()) {
        sentinel.release().catch(() => {});
      } else {
        wake.sentinel = sentinel;
        sentinel.addEventListener('release', () => {
          if (wake.sentinel === sentinel) wake.sentinel = null;
        });
      }
    } catch (e) {
      /* not allowed right now (e.g. battery saver): skip silently */
    } finally {
      wake.pending = false;
    }
  }

  function releaseWakeLock() {
    const sentinel = wake.sentinel;
    wake.sentinel = null;
    if (sentinel) sentinel.release().catch(() => {});
  }

  // ================================================================== page lifecycle

  /** The page is hidden (other app, screen locked, tab switched) or being left. */
  function onPageHidden() {
    if (!app.ready) return;
    app.pageHidden = true;
    // Without auto-start the camera stays off when the user comes back.
    if ((cam.running || cam.starting) && !app.settings.autoStart) cam.wanted = false;
    reconcileCamera();   // stops all camera tracks: other apps can use the camera now
    releaseWakeLock();
    setDim(false);
  }

  function onPageVisible() {
    if (!app.ready || document.visibilityState === 'hidden') return;
    app.pageHidden = false;
    if (checkAppChosenElsewhere()) return;
    if (app.screen === 'app') showAppScreen();     // the pending code may have expired meanwhile
    if (app.screen !== 'main') return;
    if (conn.status === 'retrying') {
      connectNow();   // don't wait for the backoff timer
    } else if (conn.welcomed) {
      // The socket may have died silently while the phone was locked. Ask for a pong:
      // if nothing arrives within VISIBLE_PROBE_MS the silence check drops it.
      conn.lastMessageAt = Math.min(conn.lastMessageAt, now() - SILENCE_LIMIT_MS + VISIBLE_PROBE_MS);
      sendPing();
    } else if (conn.status === 'connecting' && conn.ws && conn.ws.readyState !== WebSocket.CONNECTING &&
               conn.ws.readyState !== WebSocket.OPEN) {
      connectNow();
    }
    reconcileCamera();
    acquireWakeLock();
    renderAll();
  }

  // ================================================================== 1-second housekeeping

  function uiTick() {
    if (app.screen !== 'main') return;
    const t = now();

    // Laptop unreachable for 30 s: turn the camera off to save battery. It comes back by
    // itself when the laptop is reachable again (onWelcome clears pausedForBattery).
    if (cam.running && !conn.welcomed && conn.status !== 'stopped' &&
        t - Math.max(conn.disconnectedSince || t, cam.startedAt) > BATTERY_STOP_MS) {
      cam.pausedForBattery = true;
      reconcileCamera();
      showNotice('battery', {
        tone: 'info',
        title: 'Camera paused to save battery',
        text: "The laptop hasn't been reachable for 30 seconds. The camera turns back on by itself when it is.",
      });
    }

    // A connection that has gone silent is dead (Wi-Fi dropped without a goodbye).
    // Only checked while visible: background timers are throttled and pings are late.
    if (conn.welcomed && isVisible() && t - conn.lastMessageAt > SILENCE_LIMIT_MS) dropSocket(conn.session);

    if (app.dimmed && Math.floor(Date.now() / 1000) % 60 === 0) moveDimText();
    renderConnection();
    renderStatus();
    renderDim();
    updateTip();
  }

  // ================================================================== rendering

  function renderAll() {
    if (!els || app.screen !== 'main') return;
    renderConnection();
    renderPreview();
    renderControls();
    renderAppTip();
    renderStatus();
    renderDim();
    updateTip();
  }

  function connectionText() {
    switch (conn.status) {
      case 'connected':
        return `Connected to ${laptopName()}`;
      case 'connecting':
        return `Connecting${ELLIPSIS}`;
      case 'retrying': {
        const s = Math.max(1, Math.ceil((conn.retryAt - now()) / 1000));
        return conn.laptopClosed
          ? `Laptop app closed ${DASH} retrying in ${s}s`
          : `Laptop not reachable ${DASH} retrying in ${s}s`;
      }
      case 'stopped':
        return 'Disconnected';
      default:
        return 'Not connected';
    }
  }

  function renderConnection() {
    const tone = { connected: 'ok', connecting: 'wait', retrying: 'bad' }[conn.status] || 'off';
    const cls = `pill pill-${tone}`;
    if (els.pill.className !== cls) els.pill.className = cls;
    setText(els.pillText, connectionText());
  }

  function statusText() {
    if (cam.starting) return `Starting the camera${ELLIPSIS}`;
    if (!cam.running) return cam.pausedForBattery ? 'Camera paused to save battery' : 'Camera is off';
    if (!conn.welcomed) return `Camera on ${BULLET} waiting for the laptop`;
    const target = videoTarget();
    const parts = ['Live', `${Math.round(measuredFps())} fps`, `${target.width}${TIMES}${target.height}`];
    if (conn.rttMs !== null) parts.push(`${Math.round(conn.rttMs)} ms`);
    return parts.join(` ${BULLET} `);
  }

  function renderStatus() {
    setText(els.statusLine, statusText());
    els.statusLine.classList.toggle('live', cam.running && conn.welcomed);
  }

  function renderPreview() {
    const s = app.settings;
    const cl = els.stage.classList;
    for (const r of ROTATIONS) cl.toggle(`r${r}`, s.rotation === r);
    cl.toggle('flip', s.flip);
    cl.toggle('fill', s.framing === 'fill');
    els.previewBg.hidden = !(cam.running && s.framing === 'blur');
    els.previewEmpty.hidden = cam.running;
    let empty = 'Camera is off';
    if (cam.starting) empty = `Starting the camera${ELLIPSIS}`;
    else if (cam.pausedForBattery) empty = 'Camera paused to save battery';
    setText(els.previewEmptyText, empty);
    els.testBadge.hidden = !app.testMode;
  }

  function renderControls() {
    const active = cam.running || cam.starting;
    setText(els.btnStart, active ? 'Stop' : 'Start camera');
    els.btnStart.classList.toggle('btn-stop', active);
    els.btnSwitch.disabled = app.testMode;
    let which = currentFacing() === 'user' ? 'Front' : 'Back';
    if (app.testMode) which = 'Test pattern';
    else if (app.settings.deviceId) which = 'Chosen in Settings';
    setText(els.switchValue, which);
    setText(els.rotateValue, `${app.settings.rotation}${DEGREE}`);
  }

  /** Android: a small tip that the PhoneCam app keeps working in the background. */
  function renderAppTip() {
    els.tipApp.hidden = !IS_ANDROID || app.appTipDismissed;
  }

  function renderDim() {
    if (!app.dimmed) return;
    const what = cam.running && conn.welcomed ? `Streaming to ${laptopName()}` : statusText();
    setText(els.dimText, `${what} ${BULLET} tap to show controls`);
  }

  /** "Turn your phone sideways": the picture (after rotation) is portrait but the output is landscape. */
  function updateTip() {
    let show = false;
    const v = els.video;
    if (cam.running && v.videoWidth && v.videoHeight) {
      const quarter = app.settings.rotation === 90 || app.settings.rotation === 270;
      const w = quarter ? v.videoHeight : v.videoWidth;
      const h = quarter ? v.videoWidth : v.videoHeight;
      const target = videoTarget();
      show = h > w && target.width > target.height;
    }
    els.tip.hidden = !show;
    updateChoppyTip();
  }

  /**
   * "Picture choppy?" hint. Drawing and JPEG encoding run on this page's main thread, so a
   * busy or hot phone may send fewer frames than asked. Rather than changing settings behind
   * the user's back (an automatic governor was tried and misjudged fast phones), we suggest
   * the lighter settings once the sent rate has stayed well below the target for a while.
   * Hidden again as soon as the rate recovers or the lightest settings are already chosen.
   */
  function updateChoppyTip() {
    if (!els.tipChoppy) return;
    const t = now();
    const live = cam.running && conn.welcomed && isVisible() && t - tx.liveSince > CHOPPY_GRACE_MS;
    const target = effectiveFps();
    const lightest = target <= FPS_CHOICES[0] && app.settings.quality === 'saver';
    const slow = live && !lightest && measuredFps() < CHOPPY_RATIO * target;
    if (!slow) {
      app.choppySince = 0;
    } else if (!app.choppySince) {
      app.choppySince = t;
    }
    els.tipChoppy.hidden = !(app.choppySince && t - app.choppySince >= CHOPPY_AFTER_MS);
  }

  // -------------------------------------------------------------- notices

  /**
   * Show a notice in the controls area. `key` replaces an earlier notice of the same
   * kind. n = { tone, title, text (string or list), actions: [{label, onClick, primary}],
   *            dismissible, timeoutMs }
   */
  function showNotice(key, n) {
    const old = notices.get(key);
    if (old && old.timer) clearTimeout(old.timer);
    const entry = { ...n, timer: 0 };
    if (n.timeoutMs) entry.timer = setTimeout(() => clearNotice(key), n.timeoutMs);
    notices.set(key, entry);
    renderNotices();
  }

  function clearNotice(key) {
    const n = notices.get(key);
    if (!n) return;
    if (n.timer) clearTimeout(n.timer);
    notices.delete(key);
    renderNotices();
  }

  function clearAllNotices() {
    for (const n of notices.values()) if (n.timer) clearTimeout(n.timer);
    notices.clear();
    renderNotices();
  }

  function renderNotices() {
    if (!els) return;
    const box = els.notices;
    box.textContent = '';
    for (const [key, n] of notices) {
      const div = document.createElement('div');
      div.className = `notice notice-${n.tone || 'info'}`;
      div.setAttribute('role', n.tone === 'error' ? 'alert' : 'status');
      if (n.title) {
        const title = document.createElement('p');
        title.className = 'notice-title';
        title.textContent = n.title;
        div.appendChild(title);
      }
      for (const line of [].concat(n.text || [])) {
        const p = document.createElement('p');
        p.className = 'notice-text';
        p.textContent = line;
        div.appendChild(p);
      }
      if (n.actions && n.actions.length) {
        const row = document.createElement('div');
        row.className = 'notice-actions';
        for (const action of n.actions) {
          const btn = document.createElement('button');
          btn.type = 'button';
          btn.className = `btn btn-small${action.primary ? ' btn-primary' : ''}`;
          btn.textContent = action.label;
          btn.addEventListener('click', action.onClick);
          row.appendChild(btn);
        }
        div.appendChild(row);
      }
      if (n.dismissible) {
        const close = document.createElement('button');
        close.type = 'button';
        close.className = 'btn notice-close';
        close.setAttribute('aria-label', 'Dismiss');
        close.textContent = TIMES;
        close.addEventListener('click', () => clearNotice(key));
        div.appendChild(close);
      }
      box.appendChild(div);
    }
    box.hidden = notices.size === 0;
  }

  // -------------------------------------------------------------- dim mode

  function setDim(on) {
    if (!els) return;
    const changed = app.dimmed !== on;
    app.dimmed = on;
    els.dim.hidden = !on;
    if (on) renderDim();
    // The frame loop picks its clock (video frames / animation frames) by dim state.
    if (changed && cam.running) startFrameLoop();
  }

  function moveDimText() {
    app.dimPosition = (app.dimPosition + 1) % 3;
    els.dim.classList.toggle('pos-1', app.dimPosition === 1);
    els.dim.classList.toggle('pos-2', app.dimPosition === 2);
  }

  // -------------------------------------------------------------- settings sheet

  function openSheet() {
    populateSettings();
    els.forgetConfirm.hidden = true;
    els.btnForget.hidden = false;
    els.sheet.hidden = false;
    els.sheetBackdrop.hidden = false;
    refreshCameraList();
    try { els.sheetClose.focus({ preventScroll: true }); } catch (e) { /* ignore */ }
  }

  function closeSheet() {
    if (!els) return;
    els.sheet.hidden = true;
    els.sheetBackdrop.hidden = true;
  }

  function populateSettings() {
    const s = app.settings;
    populateFpsOptions();
    els.setQuality.value = s.quality;
    els.setFraming.value = s.framing;
    els.setFlip.checked = s.flip;
    els.setAutoStart.checked = s.autoStart;
    els.setKeepAwake.checked = s.keepAwake;
    const name = deviceName();
    setText(els.pairedInfo, `This phone is paired as "${name}" with ${laptopName()}.`);
    setText(els.forgetText, `Forget ${laptopName()}? This phone stops sending video, and you will need to scan the QR code on the laptop again to use it.`);
  }

  function populateFpsOptions() {
    const laptopFps = videoTarget().fps;
    const sel = els.setFps;
    sel.textContent = '';
    addOption(sel, '0', `Same as laptop (${laptopFps} fps)`);
    for (const f of FPS_CHOICES) {
      const opt = addOption(sel, String(f), `${f} fps`);
      if (f > laptopFps) {
        opt.disabled = true;
        opt.textContent = `${f} fps (laptop shows ${laptopFps})`;
      }
    }
    sel.value = String(app.settings.fps);
    if (sel.selectedIndex < 0) sel.value = '0';
  }

  /** Fill the Camera list. Names appear only after camera permission was given. */
  async function refreshCameraList() {
    const seq = ++cameraListSeq;
    const sel = els.setCamera;
    if (app.testMode) {
      sel.textContent = '';
      addOption(sel, '', 'Test pattern (test mode)');
      sel.disabled = true;
      return;
    }
    let devices = [];
    try {
      const md = navigator.mediaDevices;
      if (md && typeof md.enumerateDevices === 'function') {
        devices = (await md.enumerateDevices()).filter((d) => d.kind === 'videoinput');
      }
    } catch (e) { /* show only the automatic choice */ }
    if (seq !== cameraListSeq) return;   // a newer refresh is running
    sel.textContent = '';
    sel.disabled = false;
    const auto = app.settings.facing === 'user' ? 'front' : 'back';
    addOption(sel, '', `Automatic (${auto} camera)`);
    let unnamed = false;
    let n = 0;
    for (const d of devices) {
      if (!d.deviceId) { unnamed = true; continue; }   // hidden until permission is given
      n += 1;
      addOption(sel, d.deviceId, str(d.label, 60) || `Camera ${n}`);
    }
    if (unnamed && n === 0) {
      const opt = addOption(sel, '__hint', 'Start the camera once to see all cameras');
      opt.disabled = true;
    }
    sel.value = app.settings.deviceId;
    if (sel.selectedIndex < 0 || sel.value === '__hint') sel.value = '';
  }

  // ================================================================== events

  function wireEvents() {
    els.pairRetry.addEventListener('click', () => {
      if (pairRetryHandler) pairRetryHandler();
    });

    // The PhoneCam app for Android. choice-app and app-continue are real links (an <a>
    // with the intent:// href; a <form> would be blocked by the CSP's form-action 'none').
    // The click only records the choice; the link itself opens the app.
    els.choiceApp.addEventListener('click', () => {
      chooseApp();
      // Let the link open the app first, then this tab shows "Continue in the PhoneCam app".
      setTimeout(showAppScreen, 0);
    });
    els.choicePage.addEventListener('click', () => {
      const pending = loadPendingPair();
      clearPendingPair();        // redeemed by this page now (or expired): never offer it to the app
      handlePairCode(pending ? pending.code : '');
    });
    els.appContinue.addEventListener('click', chooseApp);
    els.appUsePage.addEventListener('click', usePageInstead);
    els.tipAppClose.addEventListener('click', () => {
      app.appTipDismissed = true;
      storage.set(STORAGE_KEYS.appTipDismissed, '1');
      renderAppTip();
    });
    // localStorage changed in another tab (e.g. the app was chosen there).
    window.addEventListener('storage', (event) => {
      if (event.key === STORAGE_KEYS.useApp || event.key === null) checkAppChosenElsewhere();
    });

    els.btnStart.addEventListener('click', () => {
      if (cam.running || cam.starting) userStopCamera();
      else userStartCamera();
    });
    els.btnSwitch.addEventListener('click', switchCamera);
    els.btnRotate.addEventListener('click', rotateOutput);
    els.btnDim.addEventListener('click', () => setDim(true));
    els.dim.addEventListener('click', () => setDim(false));
    els.btnSettings.addEventListener('click', openSheet);
    els.sheetClose.addEventListener('click', closeSheet);
    els.sheetBackdrop.addEventListener('click', closeSheet);

    els.zoom.addEventListener('input', () => {
      const value = Number(els.zoom.value);
      if (!Number.isFinite(value)) return;
      zoom.wanted = value;
      setText(els.zoomValue, `${value.toFixed(1)}${TIMES}`);
      applyZoom();
    });

    els.setCamera.addEventListener('change', () => {
      app.settings.deviceId = els.setCamera.value === '__hint' ? '' : els.setCamera.value;
      saveSettings();
      renderAll();
      restartCamera();
    });
    els.setFps.addEventListener('change', () => {
      const fps = Number(els.setFps.value);
      app.settings.fps = FPS_CHOICES.includes(fps) ? fps : 0;
      saveSettings();
      tx.nextDueAt = 0;
    });
    els.setQuality.addEventListener('change', () => {
      if (Object.prototype.hasOwnProperty.call(QUALITY_PRESETS, els.setQuality.value)) {
        app.settings.quality = els.setQuality.value;
        saveSettings();
        tx.quality = chosenQuality();
      }
    });
    els.setFraming.addEventListener('change', () => {
      if (FRAMINGS.includes(els.setFraming.value)) {
        app.settings.framing = els.setFraming.value;
        saveSettings();
        renderAll();
      }
    });
    els.setFlip.addEventListener('change', () => {
      app.settings.flip = els.setFlip.checked;
      saveSettings();
      renderAll();
    });
    els.setAutoStart.addEventListener('change', () => {
      app.settings.autoStart = els.setAutoStart.checked;
      saveSettings();
    });
    els.setKeepAwake.addEventListener('change', () => {
      app.settings.keepAwake = els.setKeepAwake.checked;
      saveSettings();
      if (app.settings.keepAwake) acquireWakeLock();
      else releaseWakeLock();
    });

    els.btnForget.addEventListener('click', () => {
      els.btnForget.hidden = true;
      els.forgetConfirm.hidden = false;
      try { els.forgetCancel.focus({ preventScroll: false }); } catch (e) { /* ignore */ }
    });
    els.forgetCancel.addEventListener('click', () => {
      els.forgetConfirm.hidden = true;
      els.btnForget.hidden = false;
    });
    els.forgetYes.addEventListener('click', forgetLaptop);

    document.addEventListener('keydown', (event) => {
      if (event.key !== 'Escape') return;
      if (!els.sheet.hidden) closeSheet();
      else if (app.dimmed) setDim(false);
    });

    // The camera picture changes shape when the phone is turned.
    els.video.addEventListener('resize', updateTip);
    els.video.addEventListener('loadedmetadata', updateTip);

    if (navigator.mediaDevices && typeof navigator.mediaDevices.addEventListener === 'function') {
      navigator.mediaDevices.addEventListener('devicechange', () => {
        if (!els.sheet.hidden) refreshCameraList();
      });
    }

    // Page lifecycle: release the camera whenever the page can't be seen.
    document.addEventListener('visibilitychange', () => {
      if (document.visibilityState === 'hidden') onPageHidden();
      else onPageVisible();
    });
    window.addEventListener('pagehide', onPageHidden);
    window.addEventListener('pageshow', (event) => {
      // The app may have been chosen in another tab while this page sat in the cache.
      checkAppChosenElsewhere();
      if (event.persisted && app.screen === 'main' && conn.status !== 'stopped' &&
          (!conn.ws || conn.ws.readyState !== WebSocket.OPEN)) {
        connectNow();   // restored from the back/forward cache: the old socket is gone
      }
      onPageVisible();
    });
    document.addEventListener('freeze', onPageHidden);   // Chrome page lifecycle
    document.addEventListener('resume', onPageVisible);

    // A QR code scanned while this page is already open may only change the #hash
    // (the browser reuses the tab without reloading).
    window.addEventListener('hashchange', () => {
      const link = takePairLinkFromUrl();
      if (link === null || (link.code === '' && app.token && app.screen === 'main')) return;
      handlePairLink(link);
    });
  }

  // ================================================================== start-up

  function showUnsupported(message) {
    showPairScreen({ tone: 'error', message });
    els.pairHelp.hidden = true;
  }

  function init() {
    findElements();
    app.testMode = new URLSearchParams(location.search).get('test') === '1';
    app.settings = loadSettings();
    app.token = storage.get(STORAGE_KEYS.token) || null;
    app.device = app.token ? loadDevice() : null;
    app.useApp = storage.get(STORAGE_KEYS.useApp) === '1';
    app.appTipDismissed = storage.get(STORAGE_KEYS.appTipDismissed) === '1';
    tx.quality = chosenQuality();
    els.video.muted = true;
    wireEvents();
    setInterval(uiTick, 1000);
    app.ready = true;
    app.pageHidden = document.visibilityState === 'hidden';

    if (typeof WebSocket !== 'function' || typeof HTMLCanvasElement.prototype.toBlob !== 'function') {
      showUnsupported('This browser is too old for PhoneCam. Please update Chrome (Android) or Safari (iPhone) and open the link again.');
      return;
    }

    const link = takePairLinkFromUrl();
    if (link !== null) {
      handlePairLink(link);
      return;
    }
    const action = startAction({ useApp: app.useApp, paired: Boolean(app.token) });
    if (action === 'app') showAppScreen();
    else if (action === 'main') enterMain();
    else showPairScreen();
  }

  /** The browser page's own pairing flow for a code ('' means the link was damaged). */
  function handlePairCode(code) {
    if (code) runPairing(code);
    else if (app.token) enterMain();
    else showPairScreen({ tone: 'error', message: INVALID_CODE_MESSAGE });
  }

  // Node.js (tests/test_phone_web.py) loads this file to test the pure helpers above. In
  // a browser `document` always exists, so this never runs there.
  if (typeof document === 'undefined') {
    if (typeof module === 'object' && module) {
      module.exports = { parsePairHash, canUseApp, appIntentUrl, pendingPairFrom, pairLinkAction, startAction };
    }
    return;
  }

  // Read-only status for automated tests on the laptop (no token or other secrets).
  window.phoneCam = Object.freeze({
    snapshot: () => ({
      screen: app.screen,
      testMode: app.testMode,
      paired: Boolean(app.token),
      useApp: app.useApp,
      connection: conn.status,
      welcomed: conn.welcomed,
      camera: cam.running ? 'on' : cam.starting ? 'starting' : 'off',
      cameraLabel: cam.label,
      output: [tx.width, tx.height],
      quality: tx.quality,
      fps: Math.round(measuredFps() * 10) / 10,
      rttMs: conn.rttMs,
      inFlight: tx.inFlight,
      framesSent: tx.framesSent,
      framesAcked: tx.framesAcked,
      framesRejected: tx.framesRejected,
      framesSkipped: tx.framesSkipped,
      notices: Array.from(notices.keys()),
    }),
  });

  try {
    init();
  } catch (err) {
    console.error('PhoneCam failed to start', err);
    const loading = document.getElementById('screen-loading');
    if (loading) {
      const p = document.createElement('p');
      p.className = 'message message-error';
      p.textContent = 'PhoneCam could not start on this browser. Please update Chrome (Android) or Safari (iPhone) and reload.';
      loading.appendChild(p);
    }
  }
})();
