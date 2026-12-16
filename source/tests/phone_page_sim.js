/*
 * Runs the real phone page scripts (web/phone/app.js and app-install.js) under Node.js
 * with a small fake DOM, to check the hand-off to the Android app (ANDROID_APP_BRIEF.md
 * 7.2): once the user chose the app, the page must never redeem the pairing code,
 * connect to the laptop or start the camera.
 *
 * Used by tests/test_phone_web.py, which sends on stdin:
 *   { "app_js": path, "install_js": path,
 *     "index_ids": { id: hiddenAtStart, ... },   // from index.html
 *     "app_ids": { id: hiddenAtStart, ... } }    // from app.html
 * and gets one JSON object on stdout: { scenarioName: observations, ... }.
 *
 * getElementById only knows the ids that really are in the HTML file, so a script that
 * looks up a missing element fails to start (and the scenario shows it).
 */
'use strict';

const fs = require('fs');
const vm = require('vm');

const CODE = 'Abc-DEF_123456789xyzQR';                      // like secrets.token_urlsafe(16)
const NEW_CODE = 'NEWcode-_98765432109876';
const FP = Buffer.alloc(32, 0xa5).toString('base64url');     // 43 chars
const ORIGIN = 'https://10.42.0.7:8443';
const ANDROID_UA = 'Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 (KHTML, like Gecko) ' +
  'Chrome/131.0.0.0 Mobile Safari/537.36';
const IPHONE_UA = 'Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) AppleWebKit/605.1.15 ' +
  '(KHTML, like Gecko) Version/17.5 Mobile/15E148 Safari/604.1';
const KEYS = {
  token: 'phonecam.v1.token',
  useApp: 'phonecam.v1.useApp',
  tip: 'phonecam.v1.appTipDismissed',
  pending: 'phonecam.v1.pendingPair',
};
const PAIR_OK = { token: 'TOKEN-1', device_id: 'dev1', device_name: 'Android phone', laptop: 'LAPTOP' };

// ------------------------------------------------------------------ fake DOM

class FakeClassList {
  constructor() { this.set = new Set(); }
  add(...names) { names.forEach((n) => this.set.add(n)); }
  remove(...names) { names.forEach((n) => this.set.delete(n)); }
  contains(name) { return this.set.has(name); }
  toggle(name, force) {
    const on = force === undefined ? !this.set.has(name) : Boolean(force);
    if (on) this.set.add(name); else this.set.delete(name);
    return on;
  }
}

class FakeElement {
  constructor(id, hidden) {
    this.id = id || '';
    this.hidden = Boolean(hidden);
    this.textContent = '';
    this.className = '';
    this.classList = new FakeClassList();
    this.attrs = {};
    this.listeners = {};
    this.children = [];
    this.style = {};
    this.disabled = false;
    this.value = '';
    this.checked = false;
    this.videoWidth = 0;
    this.videoHeight = 0;
    this.selectedIndex = 0;
  }
  addEventListener(type, fn) { (this.listeners[type] = this.listeners[type] || []).push(fn); }
  removeEventListener() { /* not needed */ }
  dispatch(type, extra) {
    for (const fn of this.listeners[type] || []) fn({ type, preventDefault() {}, ...(extra || {}) });
  }
  setAttribute(name, value) { this.attrs[name] = String(value); }
  getAttribute(name) { return name in this.attrs ? this.attrs[name] : null; }
  removeAttribute(name) {
    delete this.attrs[name];
    if (name === 'href') delete this.href;
  }
  appendChild(child) { this.children.push(child); return child; }
  focus() {}
  pause() {}
  play() { return Promise.resolve(); }
  getContext() { return null; }
}

class FakeStorage {
  constructor(init) { this.map = new Map(Object.entries(init || {})); }
  getItem(key) { return this.map.has(key) ? this.map.get(key) : null; }
  setItem(key, value) { this.map.set(key, String(value)); }
  removeItem(key) { this.map.delete(key); }
  dump() { return Object.fromEntries(this.map); }
}

/**
 * One page load. opts: { script, ids, ua, path, hash, local, session, headResponse }
 * `local` / `session` are FakeStorage objects, shared between loads to simulate reloads.
 */
function loadPage(opts) {
  const log = { fetches: [], sockets: [], cameraRequests: 0, errors: [] };
  const socketObjects = [];
  let clock = 1000;
  let timers = [];
  let nextTimer = 1;
  const elements = new Map();
  const docListeners = {};
  const winListeners = {};

  const location = {};
  function setUrl(href) {
    const u = new URL(href, location.href || ORIGIN + '/');
    Object.assign(location, {
      href: u.href, protocol: u.protocol, host: u.host, hostname: u.hostname, port: u.port,
      origin: u.origin, pathname: u.pathname, search: u.search, hash: u.hash,
    });
  }
  setUrl(ORIGIN + (opts.path || '/') + (opts.hash || ''));

  const document = {
    visibilityState: 'visible',
    getElementById(id) {
      if (!Object.prototype.hasOwnProperty.call(opts.ids, id)) return null;
      if (!elements.has(id)) elements.set(id, new FakeElement(id, opts.ids[id]));
      return elements.get(id);
    },
    createElement() { return new FakeElement('', false); },
    addEventListener(type, fn) { (docListeners[type] = docListeners[type] || []).push(fn); },
  };

  class FakeWebSocket {
    constructor(url) {
      this.url = url;
      this.readyState = FakeWebSocket.CONNECTING;
      this.record = { url, closed: false };
      log.sockets.push(this.record);
      socketObjects.push(this);
    }
    send() {}
    close() { this.record.closed = true; this.readyState = FakeWebSocket.CLOSED; }
  }
  FakeWebSocket.CONNECTING = 0;
  FakeWebSocket.OPEN = 1;
  FakeWebSocket.CLOSING = 2;
  FakeWebSocket.CLOSED = 3;

  function HTMLCanvasElement() {}
  HTMLCanvasElement.prototype.toBlob = function toBlob() {};

  let answerPair = null;
  function fetch(url, init) {
    const options = init || {};
    log.fetches.push({ url: String(url), method: options.method || 'GET', body: options.body || null });
    if (String(url) === '/api/pair') {
      const response = { ok: true, status: 200, json: async () => PAIR_OK, headers: { get: () => null } };
      if (!opts.deferPair) return Promise.resolve(response);
      return new Promise((resolve) => { answerPair = () => resolve(response); });
    }
    if (String(url) === '/app/PhoneCam.apk') {
      const r = opts.headResponse || { status: 200, length: '4200000' };
      return Promise.resolve({
        ok: r.status >= 200 && r.status < 300, status: r.status,
        headers: { get: (name) => (name.toLowerCase() === 'content-length' ? r.length : null) },
      });
    }
    return Promise.reject(new Error(`unexpected fetch ${url}`));
  }

  const navigator = {
    userAgent: opts.ua || ANDROID_UA,
    maxTouchPoints: 5,
    mediaDevices: {
      // The camera never opens here: the request is only counted.
      getUserMedia() { log.cameraRequests += 1; return new Promise(() => {}); },
      enumerateDevices: async () => [],
      addEventListener() {},
    },
  };

  const ctx = {
    document,
    location,
    history: { replaceState(_state, _title, url) { setUrl(url); } },
    navigator,
    fetch,
    WebSocket: FakeWebSocket,
    HTMLCanvasElement,
    localStorage: opts.local,
    sessionStorage: opts.session,
    isSecureContext: true,
    performance: { now: () => clock },
    setTimeout(fn, ms) { const id = nextTimer++; timers.push({ id, fn, at: clock + (ms || 0) }); return id; },
    clearTimeout(id) { timers = timers.filter((t) => t.id !== id); },
    setInterval() { return nextTimer++; },          // housekeeping ticks are not run here
    clearInterval() {},
    URL,
    URLSearchParams,
    AbortController,
    console: {
      log() {}, warn() {},
      error(...args) { log.errors.push(args.map(String).join(' ')); },
    },
    addEventListener(type, fn) { (winListeners[type] = winListeners[type] || []).push(fn); },
  };
  ctx.window = ctx;
  vm.createContext(ctx);
  vm.runInContext(fs.readFileSync(opts.script, 'utf8'), ctx, { filename: opts.script });

  const page = {
    log,
    location,
    el(id) { return document.getElementById(id); },
    click(id) { page.el(id).dispatch('click'); },
    /** Let `ms` pass: run the timers that fall due, in order, each at its own time
     * (so a timer set by another timer also runs if it is due within `ms`). */
    advance(ms) {
      const end = clock + (ms || 0);
      for (;;) {
        const due = timers.filter((t) => t.at <= end).sort((a, b) => a.at - b.at || a.id - b.id)[0];
        if (!due) break;
        timers = timers.filter((t) => t !== due);
        clock = Math.max(clock, due.at);
        due.fn();
      }
      clock = end;
    },
    fireDoc(type) { for (const fn of docListeners[type] || []) fn({ type }); },
    fireWin(type, extra) { for (const fn of winListeners[type] || []) fn({ type, ...(extra || {}) }); },
    snapshot() { return ctx.phoneCam ? ctx.phoneCam.snapshot() : null; },
    answerPair() { if (answerPair) answerPair(); },
    setHash(hash) { setUrl(location.pathname + location.search + hash); },
    setVisibility(state) { document.visibilityState = state; },
    /** The laptop accepts the connection: every socket still open becomes OPEN. */
    openSockets() {
      for (const ws of socketObjects) {
        if (ws.readyState !== FakeWebSocket.CONNECTING) continue;
        ws.readyState = FakeWebSocket.OPEN;
        if (ws.onopen) ws.onopen({ type: 'open' });
      }
    },
  };
  return page;
}

/** Let promises and async functions inside the page run. */
async function settle() {
  for (let i = 0; i < 20; i += 1) await new Promise((resolve) => setImmediate(resolve));
}

function socketsOpen(page) { return page.log.sockets.filter((s) => !s.closed).length; }

function pagePairFetches(page) { return page.log.fetches.filter((f) => f.url === '/api/pair'); }

function freshPending(code) {
  return JSON.stringify({ code: code || CODE, fp: FP, at: Date.now() - 1000 });
}

/** The things a scenario reports about the phone page (index.html + app.js). */
function observe(page, local, session) {
  const snap = page.snapshot() || {};
  return {
    screen: snap.screen || null,
    useAppFlag: snap.useApp,
    hash: page.location.hash,
    pairFetches: pagePairFetches(page).map((f) => JSON.parse(f.body)),
    sockets: page.log.sockets.length,
    socketsOpen: socketsOpen(page),
    cameraRequests: page.log.cameraRequests,
    camera: snap.camera || null,
    choiceHref: page.el('choice-app').href || null,
    continueHref: page.el('app-continue').href || null,
    continueHidden: page.el('app-continue').hidden,
    noCodeHidden: page.el('app-no-code').hidden,
    tipHidden: page.el('tip-app').hidden,
    local: local.dump(),
    session: session.dump(),
    errors: page.log.errors,
  };
}

// ------------------------------------------------------------------ scenarios

async function runIndexScenarios(input) {
  const out = {};
  const load = (o) => loadPage({ script: input.app_js, ids: input.index_ids, ...o });
  const link = `#pair=${CODE}&fp=${FP}`;

  {   // Android, a fresh QR scan: ask first, redeem nothing; then choose the app.
    const local = new FakeStorage();
    const session = new FakeStorage();
    const page = load({ hash: link, local, session });
    await settle();
    const first = observe(page, local, session);
    page.click('choice-app');
    page.advance(0);
    await settle();
    const afterChoice = observe(page, local, session);
    page.fireDoc('visibilitychange');
    page.fireWin('pageshow', { persisted: true });
    page.advance(60000);
    await settle();
    out.android_scan_then_app = { first, afterChoice, later: observe(page, local, session) };
  }

  {   // The tab is reloaded after choosing the app (code still in sessionStorage).
    const local = new FakeStorage({ [KEYS.useApp]: '1', [KEYS.token]: 'OLD-TOKEN' });
    const session = new FakeStorage({ [KEYS.pending]: freshPending() });
    const page = load({ local, session });
    await settle();
    page.fireDoc('visibilitychange');
    page.advance(60000);
    await settle();
    out.reload_after_choice = observe(page, local, session);
  }

  {   // An old home-screen icon (new tab: no sessionStorage) with auto-start, app chosen.
    const local = new FakeStorage({ [KEYS.useApp]: '1', [KEYS.token]: 'OLD-TOKEN' });
    const session = new FakeStorage();
    const page = load({ local, session });
    await settle();
    page.fireDoc('visibilitychange');
    page.advance(60000);
    await settle();
    const before = observe(page, local, session);
    page.click('app-use-page');                       // "Use this page instead"
    await settle();
    out.home_icon_after_choice = { before, afterUsePage: observe(page, local, session) };
  }

  {   // "Use this page instead" while not paired: the pending code is dropped, not redeemed.
    const local = new FakeStorage({ [KEYS.useApp]: '1' });
    const session = new FakeStorage({ [KEYS.pending]: freshPending() });
    const page = load({ local, session });
    await settle();
    page.click('app-use-page');
    await settle();
    out.use_page_unpaired = observe(page, local, session);
  }

  {   // Android, a fresh scan, "Use this browser page": today's flow.
    const local = new FakeStorage();
    const session = new FakeStorage();
    const page = load({ hash: link, local, session });
    await settle();
    page.click('choice-page');
    await settle();
    out.android_scan_then_page = observe(page, local, session);
  }

  {   // iPhone: no choice, the page pairs as before.
    const local = new FakeStorage();
    const session = new FakeStorage();
    const page = load({ ua: IPHONE_UA, hash: link, local, session });
    await settle();
    out.iphone_scan = observe(page, local, session);
  }

  {   // Android, but the QR code has no fingerprint (older laptop app): as before.
    const local = new FakeStorage();
    const session = new FakeStorage();
    const page = load({ hash: `#pair=${CODE}`, local, session });
    await settle();
    out.android_scan_without_fp = observe(page, local, session);
  }

  {   // App chosen earlier, a new code is scanned: offer it to the app, never redeem it.
    const local = new FakeStorage({ [KEYS.useApp]: '1', [KEYS.token]: 'OLD-TOKEN' });
    const session = new FakeStorage({ [KEYS.pending]: freshPending() });
    const page = load({ hash: `#pair=${NEW_CODE}&fp=${FP}`, local, session });
    await settle();
    out.new_scan_after_choice = observe(page, local, session);
  }

  {   // App chosen earlier, a damaged link: the older code must not be offered.
    const local = new FakeStorage({ [KEYS.useApp]: '1', [KEYS.token]: 'OLD-TOKEN' });
    const session = new FakeStorage({ [KEYS.pending]: freshPending() });
    const page = load({ hash: `#pair=&fp=${FP}`, local, session });
    await settle();
    out.damaged_scan_after_choice = observe(page, local, session);
  }

  {   // The pending code is older than 15 minutes.
    const local = new FakeStorage({ [KEYS.useApp]: '1' });
    const old = JSON.stringify({ code: CODE, fp: FP, at: Date.now() - 16 * 60 * 1000 });
    const session = new FakeStorage({ [KEYS.pending]: old });
    const page = load({ local, session });
    await settle();
    out.expired_pending = observe(page, local, session);
  }

  {   // Already paired in the browser on Android: the main page, with the app tip.
    const local = new FakeStorage({ [KEYS.token]: 'OLD-TOKEN' });
    const session = new FakeStorage();
    const page = load({ local, session });
    await settle();
    const before = observe(page, local, session);
    page.click('tip-app-close');
    out.paired_android_tip = { before, afterDismiss: observe(page, local, session) };
    const again = load({ local, session });
    await settle();
    out.paired_android_tip.reload = observe(again, local, session);
  }

  {   // Already paired on an iPhone: no app tip.
    const local = new FakeStorage({ [KEYS.token]: 'OLD-TOKEN' });
    const session = new FakeStorage();
    const page = load({ ua: IPHONE_UA, local, session });
    await settle();
    out.paired_iphone = observe(page, local, session);
  }

  {   // Streaming in this tab when the app is chosen in another tab (storage event).
    const local = new FakeStorage({ [KEYS.token]: 'OLD-TOKEN' });
    const session = new FakeStorage();
    const page = load({ local, session });
    await settle();
    const before = observe(page, local, session);
    local.setItem(KEYS.useApp, '1');
    page.fireWin('storage', { key: KEYS.useApp });
    await settle();
    const after = observe(page, local, session);
    page.fireDoc('visibilitychange');
    page.advance(60000);
    await settle();
    out.other_tab_chooses_app = { before, after, later: observe(page, local, session) };
  }

  {   // The app is chosen elsewhere and no event arrives: the next reconnect attempt checks.
    const local = new FakeStorage({ [KEYS.token]: 'OLD-TOKEN' });
    const session = new FakeStorage();
    const page = load({ local, session });
    await settle();
    local.setItem(KEYS.useApp, '1');
    page.advance(60000);           // the socket never opens here: timeouts and retries run
    await settle();
    out.app_chosen_before_reconnect = observe(page, local, session);
  }

  {   // "Use this browser page" is pairing when the app is chosen in another tab.
    const local = new FakeStorage();
    const session = new FakeStorage();
    const page = load({ hash: link, local, session, deferPair: true });
    await settle();
    page.click('choice-page');
    await settle();
    local.setItem(KEYS.useApp, '1');
    page.fireWin('storage', { key: KEYS.useApp });
    page.answerPair();
    await settle();
    page.advance(60000);
    await settle();
    out.app_chosen_while_page_pairs = observe(page, local, session);
  }

  {   // The same, but this tab was hidden (no storage event): checked when it is shown.
    const local = new FakeStorage({ [KEYS.token]: 'OLD-TOKEN' });
    const session = new FakeStorage();
    const page = load({ local, session });
    await settle();
    local.setItem(KEYS.useApp, '1');
    page.fireDoc('visibilitychange');     // shown again (before any reconnect attempt)
    await settle();
    out.app_chosen_while_hidden = observe(page, local, session);
  }

  {   // Back/forward cache: hidden, the app is chosen elsewhere, then the page is restored.
    const local = new FakeStorage({ [KEYS.token]: 'OLD-TOKEN' });
    const session = new FakeStorage();
    const page = load({ local, session });
    await settle();
    page.fireWin('pagehide');
    local.setItem(KEYS.useApp, '1');
    page.fireWin('pageshow', { persisted: true });
    await settle();
    const restored = observe(page, local, session);
    page.click('app-use-page');      // must connect at once: the page is visible again
    await settle();
    out.bfcache_after_choice = { restored, afterUsePage: observe(page, local, session) };
  }

  {   // The same, but the connection is still OPEN and the page is restored while not
      // visible yet: nothing reconnects and the visibility check doesn't run, so only the
      // pageshow check can notice that the app was chosen.
    const local = new FakeStorage({ [KEYS.token]: 'OLD-TOKEN' });
    const session = new FakeStorage();
    const page = load({ local, session });
    await settle();
    page.openSockets();
    const before = observe(page, local, session);
    page.fireWin('pagehide');
    page.setVisibility('hidden');
    local.setItem(KEYS.useApp, '1');
    page.fireWin('pageshow', { persisted: true });
    await settle();
    out.bfcache_open_socket_after_choice = { before, restored: observe(page, local, session) };
  }

  {   // Streaming, then a new QR code is scanned into this tab (only the #hash changes).
    const local = new FakeStorage({ [KEYS.token]: 'OLD-TOKEN' });
    const session = new FakeStorage();
    const page = load({ local, session });
    await settle();
    page.setHash(`#pair=${NEW_CODE}&fp=${FP}`);
    page.fireWin('hashchange');
    await settle();
    out.hashchange_while_streaming = observe(page, local, session);
  }
  return out;
}

/** The install page (app.html + app-install.js). */
async function runInstallScenarios(input) {
  const out = {};
  const load = (o) => loadPage({ script: input.install_js, ids: input.app_ids, path: '/static/app.html', ...o });
  const look = (page, local, session) => ({
    hash: page.location.hash,
    path: page.location.pathname,
    fetches: page.log.fetches,
    openHref: page.el('open-app').href || null,
    withCodeHidden: page.el('open-with-code').hidden,
    noCodeHidden: page.el('open-no-code').hidden,
    failedHidden: page.el('open-failed').hidden,
    apkSize: page.el('apk-size').textContent,
    apkLinkHidden: page.el('apk-link').hidden,
    apkMissingHidden: page.el('apk-missing').hidden,
    local: local.dump(),
    session: session.dump(),
    errors: page.log.errors,
  });

  {   // Chrome's fallback from the intent link: the code arrives in the #hash.
    const local = new FakeStorage();
    const session = new FakeStorage();
    const page = load({ hash: `#pair=${CODE}&fp=${FP}`, local, session });
    await settle();
    const first = look(page, local, session);
    page.click('open-app');
    // The app still isn't installed: Chrome falls back to this page again (hash only).
    page.setHash(`#pair=${CODE}&fp=${FP}`);
    page.fireWin('hashchange');
    await settle();
    out.install_with_code = { first, afterOpen: look(page, local, session) };
    // Chrome reloads the tab during the install: the link still works.
    const reloaded = load({ local, session });
    await settle();
    out.install_with_code.reload = look(reloaded, local, session);
  }

  {   // From the tip on the phone page: no code.
    const local = new FakeStorage();
    const session = new FakeStorage();
    const page = load({ local, session });
    await settle();
    out.install_without_code = look(page, local, session);
  }

  {   // A link without a usable fingerprint is stripped and not kept.
    const local = new FakeStorage();
    const session = new FakeStorage();
    const page = load({ hash: `#pair=${CODE}&fp=short`, local, session });
    await settle();
    out.install_bad_fp = look(page, local, session);
  }

  {   // A fresh code is waiting in this tab when a damaged link arrives (on load and as
      // a later #hash change): the older code must not be offered any more.
    const local = new FakeStorage();
    const session = new FakeStorage({ [KEYS.pending]: freshPending() });
    const page = load({ hash: `#pair=${NEW_CODE}&fp=short`, local, session });
    await settle();
    const onLoad = look(page, local, session);
    session.setItem(KEYS.pending, freshPending());
    const again = load({ local, session });
    await settle();
    const withCode = look(again, local, session);
    again.setHash(`#pair=&fp=${FP}`);
    again.fireWin('hashchange');
    await settle();
    out.install_damaged_link_drops_old_code = { onLoad, withCode, afterHashChange: look(again, local, session) };
  }

  {   // This laptop has no APK to serve.
    const local = new FakeStorage();
    const session = new FakeStorage();
    const page = load({ local, session, headResponse: { status: 404, length: '20' } });
    await settle();
    out.install_apk_missing = look(page, local, session);
  }
  return out;
}

async function main() {
  const input = JSON.parse(fs.readFileSync(0, 'utf8'));
  const result = {
    constants: { CODE, NEW_CODE, FP, ORIGIN },
    index: await runIndexScenarios(input),
    install: await runInstallScenarios(input),
  };
  process.stdout.write(JSON.stringify(result));
}

main().catch((err) => {
  process.stderr.write(`${err && err.stack ? err.stack : err}\n`);
  process.exit(1);
});
