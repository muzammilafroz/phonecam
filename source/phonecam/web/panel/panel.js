// PhoneCam control panel. Polls /api/state every second and renders it.
// No inline scripts/styles (CSP), no external resources, text is always set via
// textContent (never innerHTML) so phone names can't inject markup.
"use strict";

(function () {
  const POLL_MS = 1000;
  const SLOW_POLL_MS = 3000;
  const PREVIEW_MS = 500;

  const $ = (id) => document.getElementById(id);

  class Expired extends Error {}

  let stopped = false;        // window expired or PhoneCam quit: stop talking to the server
  let failures = 0;           // consecutive failed polls
  let latest = null;          // last /api/state answer
  let lastQrId = null;        // pairing.id the QR image currently shows
  let expiresAt = 0;          // ms timestamp when the pairing code expires
  let previewTimer = null;
  let previewBusy = false;
  let previewUrl = null;
  let devicesSignature = "";
  const pending = { autostart: false, phone_is_default: false, allow_lan: false };
  let setupBusy = false;      // a setup request from this window is running
  let uninstalling = false;   // the uninstaller was started: PhoneCam will quit soon

  // ------------------------------------------------------------------ server calls
  async function api(path, options) {
    const opts = options || {};
    const init = { credentials: "same-origin", cache: "no-store", method: opts.method || "GET", headers: {} };
    if (init.method !== "GET") {
      init.headers["X-PhoneCam"] = "1";
      init.headers["Content-Type"] = "application/json";
      init.body = opts.body === undefined ? "{}" : JSON.stringify(opts.body);
    }
    const res = await fetch(path, init);
    if (res.status === 403) {
      setExpired();
      throw new Expired("expired");
    }
    return res;
  }

  async function postJson(path, body) {
    const res = await api(path, { method: "POST", body: body });
    let data = {};
    try { data = await res.json(); } catch (_) { data = {}; }
    if (data.ok === undefined) data.ok = res.ok;
    return data;
  }

  function setExpired() {
    stopped = true;
    stopPreview();
    $("banner-offline").hidden = true;
    $("banner-expired").hidden = false;
    document.body.classList.add("disabled");
  }

  // ------------------------------------------------------------------ polling
  async function poll() {
    if (stopped) return;
    try {
      const res = await api("/api/state");
      if (!res.ok) throw new Error("HTTP " + res.status);
      const state = await res.json();
      failures = 0;
      $("banner-offline").hidden = true;
      latest = state;
      render(state);
    } catch (err) {
      if (err instanceof Expired) return;
      failures += 1;
      if (failures >= 3 && uninstalling) {
        // The uninstaller asked PhoneCam to quit: that's expected, not an outage.
        stopped = true;
        stopPreview();
        setText("banner-quit", "PhoneCam has closed so it can be removed. You can close this window.");
        $("banner-quit").hidden = false;
        document.body.classList.add("disabled");
        return;
      }
      if (failures >= 3) {
        $("banner-offline").hidden = false;
        stopPreview();
      }
    }
    if (!stopped) setTimeout(poll, failures >= 3 ? SLOW_POLL_MS : POLL_MS);
  }

  function render(s) {
    renderSetup(s);
    renderStatus(s);
    renderVideoApp(s);
    renderConnect(s);
    renderDevices(s);
    renderSettings(s);
    renderFooter(s);
  }

  // ------------------------------------------------------------------ helpers
  function setText(id, text) {
    const el = $(id);
    if (el.textContent !== text) el.textContent = text;
  }

  function setClass(el, base, extra) {
    const want = extra ? base + " " + extra : base;
    if (el.className !== want) el.className = want;
  }

  function setMsg(id, text, kind) {
    const el = $(id);
    el.textContent = text || "";
    setClass(el, "msg small", kind || "");
  }

  function formatRate(kbps) {
    if (!kbps) return "—";
    if (kbps >= 1000) return (kbps / 1000).toFixed(1) + " Mbit/s";
    return Math.round(kbps) + " kbit/s";
  }

  function parseDate(iso) {
    if (!iso) return null;
    const d = new Date(iso);
    return isNaN(d.getTime()) ? null : d;
  }

  function formatDate(iso) {
    const d = parseDate(iso);
    if (!d) return "unknown";
    return d.toLocaleDateString(undefined, { day: "numeric", month: "short", year: "numeric" });
  }

  function formatAgo(iso) {
    const d = parseDate(iso);
    if (!d) return "never";
    const seconds = Math.max(0, (Date.now() - d.getTime()) / 1000);
    if (seconds < 60) return "just now";
    if (seconds < 3600) return Math.floor(seconds / 60) + " min ago";
    if (seconds < 86400) return Math.floor(seconds / 3600) + " h ago";
    return formatDate(iso);
  }

  function phoneMode(phone) {
    if (phone && phone.streaming) return "live";
    if (phone && phone.connected) return "paused";
    return "waiting";
  }

  // ------------------------------------------------------------------ 1. status
  function renderStatus(s) {
    const phone = s.phone || {};
    const mode = phoneMode(phone);
    const name = phone.device_name || "your phone";
    const titles = {
      live: "Streaming from " + name,
      paused: "Phone connected — camera paused",
      waiting: "Waiting for your phone",
    };
    const subs = {
      live: "Video apps that use the PhoneCam camera are getting this picture.",
      paused: name + " is connected, but its camera is off. On the phone, open PhoneCam (the app or the page) and start the camera.",
      waiting: "Open PhoneCam on your phone: the app, or scan the code to open the page (keep the page open during your call).",
    };
    const dots = { live: "dot-green", paused: "dot-amber", waiting: "dot-grey" };
    setText("status-title", titles[mode]);
    setClass($("status-title"), "status-title", mode);
    setText("status-sub", subs[mode]);
    setClass($("status-dot"), "dot", dots[mode]);

    const gated = !!(s.setup && s.setup.gated);
    const checking = !!(s.setup && s.setup.checking) && !gated;
    if (gated && mode === "waiting") {
      setText("status-title", "Finish setup first");
      setText("status-sub", "Your phone can't connect until you click Finish setup at the top of this window.");
      setClass($("status-dot"), "dot", "dot-amber");
    } else if (checking && mode === "waiting") {
      setText("status-title", "Checking Windows Firewall…");
      setText("status-sub", "This can take up to half a minute. Wait for it before you scan the code: your phone can't connect yet.");
      setClass($("status-dot"), "dot", "dot-grey");
    }

    const pill = $("top-pill");
    if (s.server_error) {
      setText("top-pill", "Needs attention");
      setClass(pill, "pill", "pill-red");
    } else if (gated) {
      setText("top-pill", "Setup needed");
      setClass(pill, "pill", "pill-amber");
    } else if (checking && mode === "waiting") {
      setText("top-pill", "Checking…");
      setClass(pill, "pill", "pill-grey");
    } else {
      setText("top-pill", { live: "Live", paused: "Paused", waiting: "Waiting for phone" }[mode]);
      setClass(pill, "pill", { live: "pill-green", paused: "pill-amber", waiting: "pill-grey" }[mode]);
    }

    const errBox = $("server-error");
    errBox.hidden = !s.server_error;
    if (s.server_error) setText("server-error", s.server_error);

    const live = mode === "live";
    setText("stat-fps", live && phone.fps ? phone.fps.toFixed(0) + " fps" : "—");
    setText("stat-kbps", live ? formatRate(phone.kbps) : "—");
    setText("stat-size", phone.connected && phone.source_width
      ? phone.source_width + " × " + phone.source_height : "—");
    setText("stat-ip", phone.connected && phone.remote_ip ? phone.remote_ip : "—");

    const cam = $("stat-camera");
    cam.hidden = !(phone.connected && phone.camera_label);
    if (!cam.hidden) setText("stat-camera", "Phone camera in use: " + phone.camera_label);

    setText("preview-empty", mode === "paused"
      ? "The phone's camera is paused."
      : "The phone's picture will show here.");
    if (live) startPreview(); else stopPreview();
  }

  // Live preview: fetch the latest JPEG every 500 ms while streaming.
  function startPreview() {
    if (previewTimer || stopped) return;
    previewTimer = setInterval(loadPreview, PREVIEW_MS);
    loadPreview();
  }

  function stopPreview() {
    if (previewTimer) clearInterval(previewTimer);
    previewTimer = null;
    const img = $("preview");
    img.hidden = true;
    img.removeAttribute("src");
    $("preview-empty").hidden = false;
    if (previewUrl) URL.revokeObjectURL(previewUrl);
    previewUrl = null;
  }

  async function loadPreview() {
    if (previewBusy || stopped || document.hidden) return;
    previewBusy = true;
    try {
      const res = await api("/api/preview.jpg?t=" + Date.now());
      if (res.status === 200 && previewTimer) {
        const blob = await res.blob();
        const old = previewUrl;
        previewUrl = URL.createObjectURL(blob);
        const img = $("preview");
        img.src = previewUrl;
        img.hidden = false;
        $("preview-empty").hidden = true;
        if (old) setTimeout(() => URL.revokeObjectURL(old), 1000);
      }
    } catch (_) {
      // next tick tries again; poll() reports real outages
    } finally {
      previewBusy = false;
    }
  }

  // ------------------------------------------------------------------ 2. video apps
  function renderVideoApp(s) {
    setText("vcam-name", s.virtual_camera_name || "OBS Virtual Camera");
    const v = s.vcam || {};
    const errBox = $("vcam-error");
    errBox.hidden = !v.error;
    if (v.error) setText("vcam-error", v.error);
    let text = "";
    if (v.ok) {
      const showing = {
        live: "showing your phone's picture",
        paused: "showing a “camera paused” picture",
        waiting: "showing a “waiting for your phone” picture",
      }[v.mode] || "running";
      text = "The PhoneCam camera is on (" + v.width + " × " + v.height + ", " + v.fps + " fps), " + showing + ".";
    } else if (!v.error) {
      text = "Starting the virtual camera…";
    }
    setText("vcam-status", text);
  }

  // ------------------------------------------------------------------ 3. connect
  // The QR code (it carries a single-use code) is shown only while a code is active:
  // the first one is made automatically while no phone is paired, later ones only
  // when the user clicks "Pair a phone". The address text never contains the code.
  function renderConnect(s) {
    const pairing = s.pairing || {};
    const net = s.network || {};
    const hasAddress = !!pairing.address;
    const active = !!pairing.url;
    $("net-warning").hidden = hasAddress;
    $("setup-warning").hidden = !(s.setup && s.setup.gated);
    const qr = $("qr");
    if (active) {
      if (pairing.id !== lastQrId) {
        lastQrId = pairing.id;
        qr.src = "/api/qr.svg?v=" + encodeURIComponent(pairing.id || String(Date.now()));
      }
      $("btn-pair").hidden = true;
    } else {
      lastQrId = null;
      qr.hidden = true;
      qr.removeAttribute("src");
      $("qr-empty").hidden = false;
      setText("qr-empty", hasAddress ? "No code shown" : "No network yet");
      $("btn-pair").hidden = !hasAddress;
    }
    setText("pair-url", pairing.address || "—");
    $("btn-new-code").hidden = !active;
    $("btn-new-code").disabled = !hasAddress;
    $("btn-pair").disabled = !hasAddress;
    expiresAt = Date.now() + Math.max(0, Number(pairing.expires_in) || 0) * 1000;
    updateExpiry();

    let line = "";
    if (net.ssid && net.ip) line = "This laptop is on the Wi-Fi network “" + net.ssid + "” with address " + net.ip + ".";
    else if (net.ip) line = "This laptop's address on the network is " + net.ip + ".";
    const others = (net.all_ips || []).filter((ip) => ip !== net.ip);
    if (others.length) line += " Other addresses: " + others.join(", ") + ".";
    setText("net-line", line);
  }

  function updateExpiry() {
    if (!latest || !latest.pairing || stopped) {
      setText("pair-expiry", "");
      return;
    }
    if (!latest.pairing.url) {
      setText("pair-expiry", latest.pairing.address
        ? "To pair a phone, click “Pair a phone” and scan the code it shows." : "");
      return;
    }
    const left = Math.max(0, Math.round((expiresAt - Date.now()) / 1000));
    if (left > 0) {
      const mins = Math.floor(left / 60);
      const secs = String(left % 60).padStart(2, "0");
      setText("pair-expiry", "This code works once and expires in " + mins + ":" + secs + ".");
    } else {
      setText("pair-expiry", latest.pairing.first_time ? "Making a new code…" : "This code has expired.");
    }
  }

  $("qr").addEventListener("load", () => {
    $("qr").hidden = false;
    $("qr-empty").hidden = true;
  });
  $("qr").addEventListener("error", () => {
    if (!$("qr").getAttribute("src")) return;
    $("qr").hidden = true;
    $("qr-empty").hidden = false;
    setText("qr-empty", "Couldn't show the code");
    lastQrId = null;      // try again on the next poll
  });

  async function newCode(btn) {
    btn.disabled = true;
    try {
      const pairing = await postJson("/api/pairing/new");
      if (latest && pairing && pairing.id) {
        latest.pairing = pairing;
        renderConnect(latest);
      }
    } catch (_) {
      // expired handled in api(); otherwise the next poll shows the current code
    } finally {
      btn.disabled = false;
    }
  }
  $("btn-new-code").addEventListener("click", () => newCode($("btn-new-code")));
  $("btn-pair").addEventListener("click", () => newCode($("btn-pair")));

  // ------------------------------------------------------------------ 4. devices
  function renderDevices(s) {
    const items = s.devices || [];
    const connectedId = s.phone && s.phone.connected ? s.phone.device_id : null;
    // Rebuild only when something visible changed (keeps keyboard focus stable).
    const signature = JSON.stringify([items, connectedId, Math.floor(Date.now() / 30000)]);
    if (signature === devicesSignature) return;
    devicesSignature = signature;

    const list = $("devices");
    list.replaceChildren();
    $("devices-empty").hidden = items.length > 0;
    for (const device of items) {
      const li = document.createElement("li");
      li.className = "device";

      const info = document.createElement("div");
      const name = document.createElement("div");
      name.className = "device-name";
      name.textContent = device.name || "Phone";
      if (device.id === connectedId) {
        const badge = document.createElement("span");
        badge.className = "badge";
        badge.textContent = "Connected now";
        name.appendChild(badge);
      }
      const meta = document.createElement("div");
      meta.className = "device-meta";
      const seen = device.id === connectedId ? "now" : formatAgo(device.last_seen);
      meta.textContent = "Paired " + formatDate(device.created) + " · Last seen " + seen;
      info.appendChild(name);
      info.appendChild(meta);

      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "btn btn-small btn-danger";
      btn.textContent = "Remove";
      btn.addEventListener("click", () => removeDevice(device, btn));

      li.appendChild(info);
      li.appendChild(btn);
      list.appendChild(li);
    }
  }

  async function removeDevice(device, btn) {
    const name = device.name || "this phone";
    const sure = window.confirm("Remove “" + name + "”?\n\nIt will be disconnected and will need to scan a new code to connect again.");
    if (!sure) return;
    btn.disabled = true;
    try {
      const r = await postJson("/api/devices/revoke", { device_id: device.id });
      setMsg("devices-msg", r.message || (r.ok ? "Phone removed." : "That didn't work."), r.ok ? "ok" : "err");
      devicesSignature = "";
    } catch (err) {
      if (!(err instanceof Expired)) setMsg("devices-msg", "PhoneCam didn't answer. Please try again.", "err");
      btn.disabled = false;
    }
  }

  // ------------------------------------------------------------------ 5. settings
  function renderSettings(s) {
    const cams = s.cameras || {};
    const toggleDefault = $("toggle-default");
    if (!pending.phone_is_default) {
      toggleDefault.checked = !!cams.phone_is_default;
      toggleDefault.disabled = !!s.settings_busy;
    }
    const builtin = cams.builtin || [];
    let camText;
    if (builtin.length) {
      camText = (builtin.length === 1 ? "Built-in camera: " : "Built-in cameras: ") + builtin
        .map((c) => (c.name || "Camera") + (c.disabled ? " (off)" : " (on)"))
        .join(", ");
    } else if (cams.known) {
      camText = "No built-in camera was found.";
    } else {
      camText = "Looking for built-in cameras…";
    }
    setText("builtin-cams", camText);

    const toggleAuto = $("toggle-autostart");
    if (!pending.autostart) {
      toggleAuto.checked = !!s.autostart;
      toggleAuto.disabled = !!s.settings_busy;
    }

    const toggleLan = $("toggle-lan");
    if (!pending.allow_lan) toggleLan.checked = !!s.allow_lan;   // instant: never "busy"

    const fw = s.firewall || {};
    setText("firewall-msg", fw.message || "Checking…");
    const dot = fw.ok === true ? "dot-green" : fw.ok === false ? "dot-red" : "dot-grey";
    setClass($("firewall-dot"), "dot", dot);
    // "Fix" runs the same one-click setup as the Finish setup card.
    $("firewall-hint").hidden = fw.ok !== false;
    $("btn-fix").disabled = setupBusy || !!s.settings_busy || !!(s.setup && s.setup.busy);
  }

  // ------------------------------------------------------------------ 0. first-run setup
  function renderSetup(s) {
    const st = s.setup || {};
    const card = $("setup-card");
    card.hidden = !(st.needed || setupBusy || st.busy);
    if (card.hidden) return;
    setText("setup-reason", st.reason || "");
    $("setup-reason").hidden = !st.reason;
    setText("setup-location-why", st.location_warning || "");
    setText("setup-location-suggest", st.suggested_folder || "");
    $("setup-location").hidden = !st.location_warning;
    setText("setup-port", String(st.port || s.phone_port || ""));
    // Until the setup check is known, offer the name anyway (setup copes with a missing
    // camera), so a quick click on Finish setup never skips it silently.
    const canRename = (!st.known || !!st.camera_installed) && !st.camera_renamed;
    $("setup-rename-row").hidden = !canRename;
    $("setup-li-camera").hidden = !canRename;
    const shortcuts = st.shortcuts || {};
    $("setup-desktop-row").hidden = !!shortcuts.desktop;
    $("setup-skip").hidden = !st.gated;
    const busy = setupBusy || !!st.busy || !!s.settings_busy;
    $("btn-setup").disabled = busy;
    $("btn-skip").disabled = busy;
    if (!setupBusy && st.busy && !$("setup-msg").textContent) {
      setMsg("setup-msg", "Setting up… " + UAC_STEPS, "busy");
    }
  }

  function setupOptions(fromFix) {
    const card = $("setup-card");
    if (fromFix && card.hidden) return { rename_camera: false, desktop_shortcut: false };
    const shortcuts = (latest && latest.setup && latest.setup.shortcuts) || {};
    return {
      rename_camera: !$("setup-rename-row").hidden && $("setup-rename").checked,
      desktop_shortcut: !!shortcuts.desktop || $("setup-desktop").checked,
    };
  }

  function showDone(text, warn) {
    setText("setup-done-text", text || "Done.");
    setClass($("setup-done-box"), "alert alert-ok setup-done", warn ? "warn" : "");
    $("setup-done").hidden = false;
  }

  async function runSetup(fromFix) {
    const msgId = fromFix ? "firewall-fix-msg" : "setup-msg";
    setupBusy = true;
    $("btn-setup").disabled = true;
    $("btn-fix").disabled = true;
    setMsg(msgId, UAC_STEPS, "busy");
    try {
      const r = await postJson("/api/setup", setupOptions(fromFix));
      if (r.ok) {
        setMsg(msgId, "", "");
        setMsg("setup-msg", "", "");
        showDone(r.message || "Setup is finished.", false);
      } else {
        setMsg(msgId, r.message || "Setup didn't finish. Please try again.", r.cancelled ? "" : "err");
      }
      if (r.setup && latest) {
        latest.setup = r.setup;
      }
    } catch (err) {
      if (!(err instanceof Expired)) setMsg(msgId, "PhoneCam didn't answer. Please try again.", "err");
    } finally {
      setupBusy = false;
      if (latest) render(latest);
    }
  }

  $("btn-setup").addEventListener("click", () => runSetup(false));
  $("btn-fix").addEventListener("click", () => runSetup(true));
  $("btn-setup-done").addEventListener("click", () => { $("setup-done").hidden = true; });

  $("btn-skip").addEventListener("click", async () => {
    $("btn-skip").disabled = true;
    try {
      const r = await postJson("/api/setup/skip");
      if (r.ok) {
        setMsg("setup-msg", "", "");
        showDone(r.message || "PhoneCam is now waiting for your phone.", true);
      } else {
        setMsg("setup-msg", r.message || "That didn't work.", "err");
      }
      if (r.setup && latest) latest.setup = r.setup;
    } catch (err) {
      if (!(err instanceof Expired)) setMsg("setup-msg", "PhoneCam didn't answer. Please try again.", "err");
    } finally {
      if (latest) render(latest);
    }
  });

  function wireToggle(id, key, msgId, busyText) {
    const toggle = $(id);
    toggle.addEventListener("change", async () => {
      const want = toggle.checked;
      pending[key] = true;
      toggle.disabled = true;
      setMsg(msgId, busyText(want), "busy");
      try {
        const body = {};
        body[key] = want;
        const r = await postJson("/api/settings", body);
        setMsg(msgId, r.message || (r.ok ? "Done." : "That didn't work."), r.ok ? "ok" : "err");
        toggle.checked = typeof r[key] === "boolean" ? r[key] : (r.ok ? want : !want);
      } catch (err) {
        if (!(err instanceof Expired)) setMsg(msgId, "PhoneCam didn't answer. Please try again.", "err");
        toggle.checked = !want;
      } finally {
        pending[key] = false;
        toggle.disabled = stopped;
      }
    });
  }

  const UAC_HINT = " If no permission window appears, click the flashing shield / User Account Control button on the taskbar.";
  const UAC_STEPS = "Click OK in the PhoneCam box, then Yes on the Windows permission prompt." + UAC_HINT;
  wireToggle("toggle-default", "phone_is_default", "default-msg", (want) => want
    ? "Click OK in the PhoneCam box, then Yes on the Windows permission prompt to turn off the built-in camera." + UAC_HINT
    : "Click OK in the PhoneCam box, then Yes on the Windows permission prompt to turn the built-in camera back on." + UAC_HINT);
  wireToggle("toggle-autostart", "autostart", "autostart-msg", (want) => want
    ? "Adding PhoneCam to your sign-in apps…"
    : "Removing PhoneCam from your sign-in apps…");
  wireToggle("toggle-lan", "allow_lan", "lan-msg", (want) => want
    ? "Allowing phones on the same Wi-Fi…"
    : "Allowing only your phone's hotspot…");

  // ------------------------------------------------------------------ 6. footer
  function renderFooter(s) {
    setText("fingerprint", s.cert_fingerprint || "—");
    const app = s.app || {};
    setText("version", "PhoneCam " + (app.version || "") + (app.hostname ? " on " + app.hostname : ""));
  }

  $("btn-uninstall").addEventListener("click", async () => {
    // PhoneCam's uninstaller shows its own Yes/No box listing what it removes.
    $("btn-uninstall").disabled = true;
    setMsg("footer-msg", "Starting the uninstaller…", "busy");
    try {
      const r = await postJson("/api/uninstall");
      setMsg("footer-msg", r.message || (r.ok ? "The uninstaller has started." : "That didn't work."), r.ok ? "ok" : "err");
      if (r.ok) uninstalling = true;
    } catch (err) {
      if (!(err instanceof Expired)) setMsg("footer-msg", "PhoneCam didn't answer. Please try again.", "err");
    } finally {
      $("btn-uninstall").disabled = stopped;
      // Asked again later? The uninstaller shows its boxes only once at a time.
      setTimeout(() => { if (!stopped) $("btn-uninstall").disabled = false; }, 5000);
    }
  });

  $("btn-quit").addEventListener("click", async () => {
    const sure = window.confirm("Quit PhoneCam?\n\nVideo apps won't get your phone's picture until you start PhoneCam again.");
    if (!sure) return;
    $("btn-quit").disabled = true;
    const cams = (latest && latest.cameras) || {};
    if (cams.phone_is_default) {
      // The webcam stays off after quitting: offer to turn it back on first.
      const restore = window.confirm("Your laptop's own camera is turned off, so video apps can only use the phone.\n\n" +
        "Turn it back on before quitting? Windows will ask for permission.\n\n" +
        "OK: turn it back on, then quit.\nCancel: quit and leave it off.");
      if (restore) {
        setMsg("default-msg", "Click OK in the PhoneCam box, then Yes on the Windows permission prompt to turn the built-in camera back on." + UAC_HINT, "busy");
        let r = null;
        try {
          r = await postJson("/api/settings", { phone_is_default: false });
        } catch (err) {
          if (err instanceof Expired) return;
        }
        if (!r || !r.ok) {
          setMsg("default-msg", ((r && r.message) || "PhoneCam didn't answer.") +
            " PhoneCam is still running, so you can try again.", "err");
          $("btn-quit").disabled = false;
          return;
        }
        setMsg("default-msg", r.message || "Done.", "ok");
      }
    }
    try {
      await postJson("/api/quit");
    } catch (err) {
      if (err instanceof Expired) return;
    }
    stopped = true;
    stopPreview();
    $("banner-offline").hidden = true;
    $("banner-quit").hidden = false;
    document.body.classList.add("disabled");
  });

  // ------------------------------------------------------------------ start
  setInterval(updateExpiry, 1000);
  poll();
})();
