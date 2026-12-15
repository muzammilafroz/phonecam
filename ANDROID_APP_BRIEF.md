# PhoneCam for Android: implementation brief

This brief is the complete task description for building PhoneCam's Android app. It is written
for a developer (or a Claude session) working in a **Linux cloud environment with Android
tooling**, starting from this repository and nothing else. Read all of it before starting.
Where this brief and the existing browser client (`app.js`) differ, **this brief wins**; list
each deliberate difference in `source/DESIGN.md`.

> **Keep this repository public-safe.** Never commit signing keys, passwords, tokens or anyone's
> personal details (names, emails, Wi-Fi names, real IP addresses from a user's network). Never
> print key passwords in logs.

---

## 0. Step zero: check the environment

Before writing code, check and report:

- `java -version` (17 or newer), `ANDROID_HOME` with an Android platform ≥ 36 and build-tools,
  a working Gradle (wrapper) and `python3` ≥ 3.10 with `pip`.
- Network access to the official sources only: `services.gradle.org`, `maven.google.com` /
  `dl.google.com`, `repo.maven.apache.org`, `pypi.org`, and `developer.android.com` (for
  checking section 3).
- Whether an Android emulator with hardware acceleration can run (needed only for 9.3's
  optional instrumented test).

If something is missing and can't be installed from those official sources, stop and report
exactly what's missing. Don't fetch tools from unofficial mirrors. If `developer.android.com`
can't be reached, mark each section 3 rule "not verified (no web access)" in the hand-back
instead of guessing.

---

## 1. Goal

PhoneCam already turns a phone into a webcam for a Windows laptop: the phone opens a web page
served by the laptop (over the phone's own Wi-Fi hotspot) and streams JPEG frames over a secure
WebSocket. The laptop feeds them to the OBS virtual camera, so Zoom, Teams, Meet, etc. can use it.

**The problem:** browsers stop camera access as soon as the page is hidden. So today the user
must keep the PhoneCam page open and on screen; the phone can't be used for anything else
during a call.

**The goal:** a native Android app, **PhoneCam for Android**, that keeps streaming the camera
to the laptop **while the user uses other apps or locks the screen**, using a foreground service
of type `camera` with a persistent notification. It talks to the **existing laptop app, unchanged
in protocol** (section 4), plus small laptop-side additions (section 7) for installing and
pairing the app.

The phone is the hotspot (access point); the laptop is a client on it. The phone app connects to
the laptop's IPv4 address on the hotspot subnet. (Optionally, both can be on the same home Wi-Fi
when the laptop allows that; see 4.1.)

### Definition of done

1. An Android app project in `source/android/` that builds a **signed release APK** with one
   command and passes Android Lint with no errors.
2. The app pairs with the laptop and streams to it, **continuing in the background** (other apps
   in front, screen locked) until the user stops it. It pauses cleanly when another app takes the
   camera and resumes when the camera is free again.
3. Laptop-side changes (section 7): the pairing QR carries the certificate fingerprint, the phone
   web page offers "Use the PhoneCam app" on Android, and the laptop serves the APK so the phone
   can install it over the hotspot.
4. Automated tests (section 9) pass in the cloud environment. That includes an end-to-end test
   where the app's networking code (on the JVM) pairs with and streams to the **real** PhoneCam
   server code from this repository.
5. The built APK is committed at `source/phonecam/web/android/PhoneCam.apk` (so the laptop
   bundles and serves it), the guide (`README.md`) and developer notes (`source/DESIGN.md`) are
   updated, and a pull request is opened against `main` with a hand-back note (section 11).

### What you cannot test in the cloud (say so in the hand-back)

- The Windows parts: `PhoneCam.exe`, the OBS virtual camera, Windows Firewall, the tray, and
  `tests/e2e_phone_sim.py` (Windows only). These are tested on the user's Windows laptop after
  your branch is merged.
- A real phone. Write the manual test checklist (section 10) for the user instead.

---

## 2. Read these files first

| File | Why |
|---|---|
| `README.md` | The user guide: what users see today. You will add an Android app section and fix statements the app makes untrue (7.4). |
| `source/DESIGN.md` | Architecture, the **WebSocket protocol (version 1)**, panel API, security model. |
| `source/phonecam/phone_server.py` | The phone-facing HTTPS/WebSocket server your app talks to. Ground truth for the protocol. |
| `source/phonecam/security.py` | Pairing codes, device tokens, the TLS certificate, `PeerFilter` (who may connect). |
| `source/phonecam/state.py` | When the laptop counts a phone as "streaming" (`is_streaming`: a frame in the last 2 s and not paused). |
| `source/phonecam/panel_server.py` | The laptop control panel; builds the pairing QR URL (`pairing_info`, `url = f"{address}#pair={code}"`). |
| `source/phonecam/web/phone/app.js` | The existing browser client: reconnect rules, flow control, adaptive quality. Section 5 overrides it where they differ (its defaults: framing `blur`/`bars`/`fill`, rotation 0, `autoStart` true, fps 0 = "same as the laptop"). |
| `source/phonecam/web/phone/index.html` | The phone page markup (strict CSP: no inline script or style). |
| `source/tests/e2e_phone_sim.py` | How the real app is started with a temporary data folder, logged in to via the panel API, paired and streamed to (Windows only, but the approach carries over). |
| `source/tests/test_phone_server.py` | How the phone server is tested in-process (`FakeSink`, `test_real_tls_server`). |

---

## 3. Platform rules that shape the design (verify against current Android docs)

These rules decide the architecture. They were checked against developer.android.com in
December 2026; check them again and note anything that changed.

1. **Background camera access needs a foreground service of type `camera`.** Since Android 9,
   apps in the background can't use the camera. A foreground service (FGS) declared with
   `android:foregroundServiceType="camera"` and started with
   `ServiceInfo.FOREGROUND_SERVICE_TYPE_CAMERA` may keep using it while the user is in other
   apps, including **reopening it from the background** after another app released it, as long
   as that FGS keeps running.
2. **While-in-use rule.** On Android 14+, creating a camera FGS while the app has no visible
   activity throws `SecurityException` at `startForeground`. (Before Android 14 it ran without
   camera access.) Therefore:
   - (a) Call `startForegroundService` + `ServiceCompat.startForeground(…,
     FOREGROUND_SERVICE_TYPE_CAMERA)` only from a start the user triggered while `MainActivity`
     is visible, once per session. The 3-argument `startForeground` is API 29+, so with
     minSdk 26 use `ServiceCompat`.
   - (b) `onStartCommand` returns **`START_NOT_STICKY`**. A service created without an explicit
     start (a system restart after the process was killed) must `stopSelf()` at once: it can't
     use the camera and would throw. Wrap `startForeground` in try/catch and stop cleanly.
   - (c) **Never call `stopForeground` or change the FGS type while paused or waiting for the
     laptop.** "Release the camera" means unbinding the CameraX use cases only; the running
     camera FGS is what allows reopening later.
   - (d) Update the notification with `NotificationManager.notify(sameId, …)`, not by calling
     `startForeground` again.
   - (e) A camera FGS can't be started from `BOOT_COMPLETED` (API 35+), so there's **no
     start-at-boot**. The user opens the app once per session; after that they can leave it.
3. **Android 14+ (API 34)** requires the `FOREGROUND_SERVICE_CAMERA` and `FOREGROUND_SERVICE`
   permissions, and the `CAMERA` runtime permission must already be granted when
   `startForeground` is called.
4. **Notifications.** Android 13+ needs the `POST_NOTIFICATIONS` runtime permission for the
   notification to be visible. Without it the service still runs and appears only in the
   system's Task Manager. From Android 14, users can swipe the FGS notification away (except
   when the phone is locked or via "Clear all"); the service keeps running, so the app must
   show its state in the activity too. Since Android 13 the user can also tap **Stop** for
   PhoneCam in the notification drawer's Task Manager: the whole process is killed with no
   callbacks. On the next launch, detect it (`ApplicationExitInfo.REASON_USER_REQUESTED` on API
   30+, plus the "session active" flag in 5.2) and say "PhoneCam was stopped from the Active
   apps list". Mention this in the guide.
5. **Camera priority.** The app in front wins the camera. When the user opens the camera app or
   a video call, the service's camera is taken away. Observe `camera.cameraInfo.cameraState`
   (LiveData) and map:
   - `ERROR_CAMERA_IN_USE`, `ERROR_MAX_CAMERAS_IN_USE`, `ERROR_OTHER_RECOVERABLE_ERROR` or
     `PENDING_OPEN`: "Paused: camera in use by another app", send `state: paused`. CameraX
     reopens by itself when the camera becomes available; then send `state: live`.
   - `ERROR_CAMERA_DISABLED` (device policy, or opened without camera access): "Camera blocked:
     open PhoneCam and tap Start".
   - `ERROR_CAMERA_FATAL_ERROR`, `ERROR_STREAM_CONFIG`, `ERROR_CAMERA_REMOVED`: stop the stream
     and show an error.
   - **Quick Settings camera toggle (Android 12+):** the app gets no error, only a blank feed,
     and there's no public API to read the toggle. If
     `SensorPrivacyManager.supportsSensorToggle(CAMERA)` and the frames are uniformly black (mean
     luma near 0) for about 2 s while the camera is open, send `state: paused` and show "Camera
     access is turned off in Quick Settings. Turn it on to keep sending video."
6. **Screen off, Doze, App Standby.** A process running an FGS keeps network access and isn't
   treated as idle. Hold a `PARTIAL_WAKE_LOCK` while the service is connected or reconnecting;
   release it when the service stops. Offer the system "Allow background activity" dialog
   (`ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS`, permission
   `REQUEST_IGNORE_BATTERY_OPTIMIZATIONS`) as an optional step with a clear explanation.
7. **Aggressive OEM battery managers** (vivo, Xiaomi, OPPO, realme, Huawei, Samsung, …) kill
   background apps despite the FGS. Provide an in-app "Keep PhoneCam running" help screen with a
   button to the app's system settings (`ACTION_APPLICATION_DETAILS_SETTINGS`) and short,
   manufacturer-specific tips (detect with `Build.MANUFACTURER`; dontkillmyapp.com lists the
   menus). Keep the wording careful: menu names vary by OS version.
8. **Privacy indicator.** Android 12+ shows a green camera dot while the camera is in use. That's
   expected; mention it in the guide.
9. **Target SDK: `targetSdk 36`, compileSdk 36 or newer. Don't target 37 in v1.** Android 17
   (API 37, stable since June 2026) adds *local network protection*: apps targeting 37 can't
   open TCP connections to LAN addresses (10/8, 172.16/12, 192.168/16, 100.64/10, 169.254/16)
   unless the user grants the `ACCESS_LOCAL_NETWORK` runtime permission ("Nearby devices"); without
   it, connections just time out. Apps targeting 36 keep LAN access with `INTERNET`. Record in
   DESIGN.md what raising the target to 37 requires: add `ACCESS_LOCAL_NETWORK` to the 5.7 list
   and the badging check, request it (with a one-line explanation) before `POST /api/pair`,
   handle denial or revocation (show "Allow Nearby devices" + a settings button instead of
   "Laptop not reachable"), re-check certificate transparency (on by default at 37: make sure
   it doesn't interfere with the custom pinning trust manager, or disable it in the network
   security config), and stop relying on orientation locks on large screens. For targetSdk 35/36
   handle edge-to-edge (window insets) and predictive back.
10. **Sideloading.** The APK is installed outside Google Play: Chrome may warn about the file
    type, Android asks to allow the browser to install unknown apps, and Google Play Protect may
    show a message for an app it hasn't seen. **Don't request** permissions that Play Protect's
    enhanced fraud protection blocks for sideloaded apps in some countries (SMS, notification
    listener, accessibility).
11. **Android developer verification.** Certified Android devices are starting to require that
    apps come from a registered developer: package name plus signing certificate, registered in
    the Android Developer Console. Enforcement began on 30 September 2026 in a few countries,
    and Google has announced global expansion in 2027. After that, an unregistered APK needs an
    "advanced flow" (extra warnings, a developer setting) or ADB to install. Plan for
    registration with the **permanent** signing key (section 8): a free limited-distribution
    account covers a small number of devices. A build signed with a throwaway key can't be
    registered.

---

## 4. Protocol reference (the laptop side; do not change it)

Ground truth is `source/phonecam/phone_server.py` and `source/DESIGN.md` "WebSocket protocol".

### 4.1 Server, TLS and who may connect

- HTTPS on `https://<laptop IPv4>:<port>/`, default port **8443** (configurable on the laptop).
- **Self-signed ECDSA P-256 certificate**, valid 2 years. Its SubjectAltName lists only DNS
  `localhost` and IP `127.0.0.1`, never the laptop's name or network address, so **hostname
  verification fails for the laptop's hotspot IP: pin the certificate.** Compare the SHA-256 of
  the leaf certificate's DER bytes with the pinned fingerprint, and ignore the validity dates.
  The certificate is checked only when PhoneCam starts on the laptop. A new one (new
  fingerprint) is made at the first start within 30 days of expiry, and then the phone must pair
  again. The laptop shows the fingerprint as `AB:CD:…` (uppercase hex pairs) in its panel footer
  and in `/api/state.cert_fingerprint`.
- `PeerFilter` (HTTP middleware; the TLS handshake completes for any peer that reaches the port).
  In hotspot mode, the default, the laptop answers **only the phone whose hotspot it is on**
  (a private IPv4 default gateway inside a local subnet), plus loopback (all of 127/8) and its
  own addresses. Everyone else gets HTTP 403 with a **plain-text** body. In "Allow phones on
  the same Wi-Fi" mode, any private IPv4 in the laptop's subnets is allowed. On Linux the
  gateway list is empty, so only loopback and the host's own addresses pass (fine for tests).
- Windows Firewall on the laptop allows the port from the local subnet only.

### 4.2 Pairing (one time)

- The laptop panel shows a QR code with `https://<ip>:<port>/#pair=<code>`. The code is
  `secrets.token_urlsafe(16)` (22 chars, `[A-Za-z0-9_-]`), **single use**, valid 10 minutes
  (the automatic first-time code) or **3 minutes** (codes from "Pair a phone"). Section 7.1
  adds `&fp=<fingerprint>`.
- `POST /api/pair`, body JSON `{"code": "<code>", "name": "<device name>"}`, header
  `Content-Type: application/json` (parameters such as charset are fine). `Origin` is optional;
  if sent it must equal `https://<Host header>`. Body ≤ 2 KiB.
- Responses:
  - `200 {"token", "device_id", "device_name", "laptop"}`. The token is a 256-bit secret
    (the laptop stores only its SHA-256); store it encrypted and never log it.
  - `401 {"error":"invalid_code"}` (wrong, used or expired code).
  - `429 {"error":"rate_limited","retry_after":s}`, plus a `Retry-After` header. Limit: 5 wrong
    codes per IP per 5 minutes; the right code always works.
  - `400 {"error":"bad_request"}`: wrong content type, body over 2 KiB (the connection is then
    closed), invalid UTF-8 or JSON, a missing, empty or non-string `code`, or a `name` that
    isn't a string or null.
  - `403`: JSON `{"error":"forbidden"}` for a foreign Origin, but **plain text** from the peer
    filter. Never assume a JSON body on 403.
  - `500 {"error":"server_error"}`.
- Device names are cleaned by the laptop and cut at 60 characters. Send the user-set device name
  (`Settings.Global.DEVICE_NAME`, falling back to `Build.MANUFACTURER + " " + Build.MODEL`),
  **cut to 54 characters, plus ` (app)`**, so the laptop's "Paired phones" list shows which entry
  is the app.

### 4.3 WebSocket `wss://<ip>:<port>/ws` (protocol version 1)

- The upgrade request **must carry exactly one `Origin: https://<Host header>`** (case-insensitive
  compare), or the laptop answers 403. Build it from the Host value your HTTP client really
  sends: OkHttp omits the port from `Host` when it's 443.
- Within 5 s of opening, send text
  `{"type":"hello","version":1,"token":"<token>","client":{"name":"<device name>","ua":"PhoneCam-Android/<version> (Android <release>; <model>)"}}`.
  (The laptop checks `type`, `version` and `token`, 1–512 chars, and ignores `client`.)
- The laptop answers `{"type":"welcome","laptop":"<name>","device_name":"…","width":1280,"height":720,"fps":30,"max_in_flight":2}`
  (the values come from the laptop's settings: use them).
- Then send **binary messages, each exactly one JPEG** (≤ 4 MiB, each side 1–4096 px), ideally
  `width × height`. Other sizes and aspect ratios are fine: the laptop scales to fit and adds
  black bars, so a portrait frame works. **The laptop ignores the EXIF orientation tag**, so
  rotate the pixel data itself.
- The laptop answers **every** binary message, in order, with `{"type":"ack","ok":true}` or
  `{"type":"ack","ok":false,"reason":"bad_frame"}`. **Never have more than `max_in_flight`
  frames unacknowledged.** (The laptop also stops reading after 4 queued frames, as
  backpressure.) Drop camera frames while the window is full; always send the newest frame.
- Send `{"type":"state","state":"live"|"paused","camera":"<label>"}` whenever capture starts,
  stops, pauses (camera taken by another app, user pause) or the camera changes. The laptop shows
  a "paused" picture in video apps while paused. The label is cut at 80 chars.
- Send `{"type":"ping","t":<number>}` every 5 s; the laptop answers `{"type":"pong","t":…}`.
  Treat 15 s without any message as a dead connection. The laptop also sends WebSocket-level
  pings every 15 s (answer with pongs; OkHttp does this itself).
- From the laptop: `{"type":"error","code":"timeout"|"bad_hello"|"unauthorized"|"busy"}`,
  `{"type":"revoked"}`, `{"type":"replaced"}`, `{"type":"bye"}`. Ignore unknown types.
- **When the laptop counts a phone as streaming:** while its last frame is less than 2 s old and
  it hasn't sent `state: paused` (`state.py`). That decides between 4423 and 4409 below.
- Close codes and what the app does:

| Code | Meaning | App behaviour |
|---|---|---|
| 4401 | Token unknown (phone removed, or laptop data reset) | Release the camera, forget the pairing, stop the service, post "PhoneCam: pair again" (tap opens the app). No retry. |
| 4403 | Revoked in the laptop panel | Same as 4401. |
| 4409 | **Replaced:** the same pairing connected again, or a different paired device connected while this app wasn't streaming (paused, camera taken by another app, frames stalled for over 2 s). The browser page and the app are separate pairings, so the laptop sees them as two devices. | Release the camera, stop the service, post "Another PhoneCam session took over" (tap opens the app, with **Reconnect**). No automatic retry. |
| 4423 | **Busy:** another paired device is streaming right now | Release the camera; show "Another phone is sending video to this laptop" + **Reconnect**. **No automatic retry** (same as the web page and DESIGN.md: an automatic retry could take over the laptop's video in the middle of the other phone's call). Stop the service after 30 minutes in this state. |
| 1001 | The laptop app quit ("bye") | Retry every 10 s (5.5 battery rules apply). |
| 4408 / 4400 / 1009 | Timeout / bad hello / too big | A bug or network trouble: log it, retry with backoff. |
| anything else / network error | | Reconnect with backoff 1, 2, 4, 8, then 10 s. |

Ignore close and error events from WebSocket objects that are no longer current (use a
connection generation counter, as `app.js` does with `conn.session`), so a 4409 aimed at an old,
duplicate connection never stops the app.

---

## 5. App design

### 5.1 Technology

- **Kotlin**, Android Gradle Plugin with the Gradle wrapper committed, **minSdk 26, targetSdk 36,
  compileSdk 36 or newer** (3.9). One `app` module plus a pure-JVM `core` module (no Android
  imports) for everything testable on the JVM: pairing-link parsing, the address policy, the
  protocol client, flow control, adaptive quality, discovery, backoff.
- Libraries: AndroidX core/activity/lifecycle (including `lifecycle-service`), **CameraX**
  (`camera-core`, `camera-camera2`, `camera-lifecycle`) for capture (it handles device quirks and
  reopening), **OkHttp** for HTTPS and WebSocket, and JUnit for tests. Nothing else unless clearly
  needed. No analytics, no crash reporters, no ads, no network traffic except to the paired
  laptop.
- Release build: R8 minification on; target APK size under 5 MB.
- `applicationId` **`io.github.muzammilafroz.phonecam`** (the repository owner's GitHub
  namespace). It can never change without users reinstalling. The laptop's intent links
  (section 7.2) use it; a Python test must check that they match (9.4).

### 5.2 Components and service states

- **`MainActivity`** (`launchMode="singleTop"`): pairing confirmation, status, Start/Stop,
  settings, permissions and the "keep running" help. Handles pairing links in `onCreate` and
  `onNewIntent`. It is the **only exported component the app itself declares**. A check of the
  merged manifest asserts that everything else is not exported, except
  `androidx.profileinstaller.ProfileInstallReceiver` (exported, guarded by
  `android.permission.DUMP`), which may stay or be removed with `tools:node="remove"`.
- **`StreamService`** (`foregroundServiceType="camera"`, not exported): owns the camera (CameraX
  bound to the service's lifecycle), the encoder thread, the WebSocket connection, reconnect and
  discovery, the wake lock and the notification.
- **Service states:**

| State | Camera | Connection | Notification |
|---|---|---|---|
| Streaming | bound | open, frames flowing, wake lock held | "Sending camera to <laptop> · 28 fps" |
| User paused | **unbound** (the green dot goes off) | open, `state: paused` sent | "Paused" (Resume) |
| Camera taken by another app | bound, waiting (CameraX reopens) | open, `state: paused` sent | "Paused: camera in use by another app" |
| Laptop unreachable < 30 s | bound | reconnecting / discovering | "Connecting…" |
| Laptop unreachable ≥ 30 s | **unbound**, FGS still running as type camera | reconnecting with backoff | "Waiting for the laptop…" |
| Unreachable 30 minutes | released | stopped; service stops | normal notification "PhoneCam stopped: laptop not found" |
| 4401/4403, 4409, 4423 | see the table in 4.3 | | |
| Stopped by the user | released | closed; service stops | removed |

- Persist a "session active" flag while the service runs. If the app opens, finds the flag set
  and no service running, show "PhoneCam was stopped by the phone" with the Keep running help.
  (This is what OEM kills and a Task Manager Stop look like.)
- **Notification** (channel "Camera streaming", low importance, ongoing, lock-screen visibility
  private with a public version "PhoneCam is sending video"). Actions: **Pause/Resume**,
  **Switch camera**, **Stop**; tapping opens the app. Update at most every 2–5 s. All
  `PendingIntent`s explicit and immutable.
- **Storage:** `SharedPreferences` for the laptop name, last host, port, the interface/subnet the
  host was found on, the pinned fingerprint, device id and settings. The device token is
  encrypted with an Android Keystore AES-GCM key (non-exportable), created **without**
  `setUserAuthenticationRequired` and **without** `setUnlockedDeviceRequired`: the service must
  decrypt it to reconnect while the screen is locked. Use a fresh random 12-byte IV per
  encryption, stored with the ciphertext. If decryption fails (key invalidated, restored data),
  delete the pairing and show "Pair again". Set `android:allowBackup="false"` and data-extraction
  rules that exclude everything, so the token never goes to cloud backup or device transfer.

### 5.3 Pairing and the hand-off from the browser

The user already knows the browser flow: scan the laptop's QR code with the phone camera, and
the PhoneCam page opens (after accepting the "not private" warning the first time). Section 7.2
makes that page offer **"Use the PhoneCam app"** on Android. It opens the app through an
`intent://` link with an explicit package, carrying the data of
`phonecam://pair?h=<laptop IPv4>&p=<port>&c=<pairing code>&f=<fingerprint>`.
`f` is the base64url (no padding) of the 32-byte SHA-256: 43 chars. Also accept 64 hex digits
with or without colons.

**Treat the link as untrusted input:**

- `h` must be a private IPv4 address (10/8, 172.16/12, 192.168/16, 100.64/10) **inside the subnet
  of one of the allowed local interfaces** (5.4: hotspot or Wi-Fi, never cellular or VPN).
  Otherwise refuse with "Connect the laptop to this phone's hotspot first, then scan the code
  again." `p` must be 1–65535, `c` must match `[A-Za-z0-9_-]{8,128}`, and `f` must decode to
  32 bytes. Refuse hostnames and IPv6.
- **Always ask before pairing:** "Pair with PhoneCam on the laptop at 10.x.x.x? Continue only if
  you just scanned the code in the PhoneCam window on your laptop." A malicious web page could
  send such a link, and streaming the camera to a stranger's laptop is the worst case.
- Never log the link or `intent.data` (it contains the code). Consume a pairing intent once:
  clear it after reading, so rotation or a relaunch from Recents doesn't ask again with a used
  code. Never start the camera as part of pairing. Never auto-start when the app was opened by a
  pairing link.
- **v1 keeps exactly one paired laptop.**
  - Never touch a running stream before the user confirms. Cancel leaves everything as it was.
  - If the link's fingerprint equals the stored pin and a token is stored, **don't redeem the
    code** (that would add a duplicate entry under the laptop's Paired phones). Just save the new
    host and port and show "Already paired with <laptop>".
  - If the fingerprint differs, the confirmation adds "This replaces your current laptop <name>."
    On confirm: stop the stream, release the camera, redeem, then replace the token, host, port
    and pin.
  - After any new pairing, turn "Start sending when I open the app" **off** until the first
    successful stream to that laptop.
- Pair over TLS **pinned to `f`** (`POST /api/pair`). On success, show "Paired with <laptop>",
  store the token, host, port, pin and interface, then show the main screen with **Start**. Also
  show: "If you used the PhoneCam page in Chrome before: on the laptop, remove this phone's older
  entry (the one without '(app)') under Paired phones, and delete the PhoneCam home-screen icon
  or bookmark."
- 401: "This code has expired or was already used. On the laptop, click **Pair a phone** and scan
  the new code." 429: show the wait time. A 403 with a text body: "The laptop refused this
  phone. Make sure the laptop is connected to this phone's hotspot."
- Opened without being paired: explain the steps (on the laptop click **Pair a phone**, scan the
  code with this phone's camera, tap **Use the PhoneCam app**).
- If the pin doesn't match later (the laptop renewed its certificate, or PhoneCam was reinstalled
  there): stop and say "The laptop's security certificate changed. Pair again." Never accept a
  new certificate silently.

### 5.4 Finding the laptop when its address changes

Phone hotspots often give the laptop a new address after the phone restarts. The pinned
certificate identifies the laptop, so the app can find it again **without pairing again**:

- Try the last known host first.
- **Allowed interfaces:** local interfaces that are up, not loopback, have a private IPv4, and
  are **not cellular or VPN**. Exclude every interface named in the `LinkProperties` of a
  `Network` with `TRANSPORT_CELLULAR` or `TRANSPORT_VPN` (`ConnectivityManager`), plus names
  starting with `rmnet`, `ccmni`, `pdp`, `ppp`, `tun`, `clat` or `v4-`. The phone's carrier
  address is often in 10/8 or 100.64/10: never scan it, because that would probe other
  customers on the mobile network.
- If the last host fails, scan the /24 around the phone's own address on the interface where the
  laptop was last found, then (only if the pairing came from same-Wi-Fi mode) the Wi-Fi
  interface. Skip the phone's own address. Use a TCP connect to the **saved port** with a
  300–400 ms timeout, at most 32 in parallel. For each open port, do a TLS handshake and keep the
  host whose certificate matches the pin. On Wi-Fi, open sockets through that `Network`'s
  socket factory.
- Scan only when the saved host fails, with backoff (30 s, 1 min, 2 min, then every 5 min), and
  never outside the allowed interfaces' subnets. If nothing is found: "Can't find PhoneCam on
  the laptop. If you changed PhoneCam's port or reinstalled it there, pair again."
- **The address policy and the candidate list must be injectable** (parameters of the `core`
  classes). Production allows only the private ranges on allowed interfaces; tests inject a
  policy that also allows 127.0.0.0/8 and candidate lists like 127.0.0.1–127.0.0.20 (9.2). A unit
  test asserts that the production policy refuses loopback, public addresses, and cellular/VPN
  interfaces.

### 5.5 Capture and encoding pipeline

- CameraX `ImageAnalysis` with `STRATEGY_KEEP_ONLY_LATEST` and a `ResolutionSelector`
  (`ResolutionStrategy(Size(width, height), FALLBACK_RULE_CLOSEST_HIGHER_THEN_LOWER)` plus a 16:9
  `AspectRatioStrategy`). Without it, ImageAnalysis defaults to about 640×480. There's no
  frame-rate setter: request `CONTROL_AE_TARGET_FPS_RANGE` through `Camera2Interop.Extender`
  where supported and drop frames in the analyzer to hold the target fps (the laptop's `fps`, or
  the user's 15/24/30 if lower). Copy the planes and close the `ImageProxy` quickly, before
  handing off to the encoder thread. Don't use `setOutputImageRotationEnabled` (slow).
- Encode on a dedicated thread: YUV_420_888 → NV21 (yourself, or `OUTPUT_IMAGE_FORMAT_NV21`) →
  rotate if needed → `YuvImage.compressToJpeg`, reusing buffers. `compressToJpeg` is a **software
  encoder** (libjpeg-turbo on the CPU, with SIMD), and rotation and cropping cost extra CPU.
  **Measure** the encode time and log it. If 30 fps at 720p doesn't fit, lower the effective
  fps or the quality automatically rather than drop the stream.
- **Rotation:** "Auto" (default) uses the device orientation (`OrientationEventListener` in the
  service; keep the last value when the phone lies flat) so the picture is upright. Manual
  0/90/180/270 overrides it. Portrait output gets black bars on the laptop. That's fine; also
  offer **Fill** (crop to 16:9: `YuvImage.compressToJpeg` takes a crop `Rect`, applied after
  rotation).
- Front camera: send it unmirrored (video apps mirror the self-view themselves), with a
  **Flip** setting.
- **Adaptive quality**, like the web page: presets Data saver 0.60 / Balanced 0.75 (default) /
  Best 0.88, minimum 0.45, step 0.05, adjusted every 2 s. Lower it when acks take more than
  250 ms; raise it again below 120 ms.
- **In-app preview:** while the activity is visible, show the latest sent JPEG, decoded and
  downsampled at about 5 fps. It's simple and doesn't disturb the camera session.
- **Automatic camera reopening only inside a session the user started** (Start pressed, service
  running). The battery rules are in the state table (5.2).

### 5.6 Main screen and permissions

- **Status line:** Not paired / Connecting / Connected to <laptop> · fps · quality / Paused /
  Camera in use by another app / Laptop not reachable (Reconnect) / Another phone is sending
  (Reconnect) / Another session took over (Reconnect) / Pair again.
- A big **Start sending** / **Stop** button and **Pause** while connected.
- Settings: Camera (back/front), Rotation (Auto, 0, 90, 180, 270), Framing (Fit / Fill), Flip,
  Quality, Frame rate, "Start sending when I open the app" (off until the first successful
  stream after pairing; then on by default), Zoom (nice to have).
- "Keep running in the background" card: notification status, the battery dialog, and the OEM
  tips screen. Offer the battery dialog and OEM tips **only after the first successful stream**,
  never at first launch.
- Paired laptop: name, address, short fingerprint (first 4 and last 4 bytes) and **Forget this
  laptop** (deletes the token; the user should also remove the phone in the laptop panel).
- Diagnostics: a **Copy diagnostics** button with the app version, Android version, model, state,
  last close code, encode time, fps and ack latency. **Never** include the token, code, laptop
  name, device name, IP addresses or fingerprint: the repository is public, and users may paste
  diagnostics into public issues.
- `android:filterTouchesWhenObscured="true"` on the Pair and Start buttons.
- All text in plain English for non-technical users, in string resources.
- **Permission order:** no system prompts before the pairing confirmation. On the first Start,
  show a one-sentence explanation before each system prompt:
  1. `CAMERA`: required. If it's permanently denied, show "PhoneCam needs the camera" and a
     button to `ACTION_APPLICATION_DETAILS_SETTINGS`.
  2. `POST_NOTIFICATIONS` (Android 13+): optional. If denied, still start, and show on the Keep
     running card "Notifications are off: you can pause or stop PhoneCam only inside the app"
     with a button to `ACTION_APP_NOTIFICATION_SETTINGS`.

  Re-check permissions in `onResume`: the user may revoke them in Settings.

### 5.7 Permissions (exactly these)

`CAMERA`, `INTERNET`, `ACCESS_NETWORK_STATE`, `FOREGROUND_SERVICE`, `FOREGROUND_SERVICE_CAMERA`,
`POST_NOTIFICATIONS`, `WAKE_LOCK`, `REQUEST_IGNORE_BATTERY_OPTIMIZATIONS`.
No microphone, location, storage, contacts, SMS, accessibility, notification-listener or (in v1,
see 3.9) `ACCESS_LOCAL_NETWORK` permissions. A check of `aapt2 dump badging` (in `build_apk.sh`
and a test) must assert the exact list, including what libraries merge in.

### 5.8 Security requirements (checklist)

- TLS 1.2+ only. Trust exactly the pinned certificate: a custom `X509TrustManager` compares the
  SHA-256 of the leaf DER, and a `HostnameVerifier` accepts only when the session's peer
  certificate matches the pin, for any IP. No system CAs. Don't follow redirects.
- Connect only to addresses allowed by the address policy (5.4). No cleartext: set
  `<base-config cleartextTrafficPermitted="false">` in a network security config (don't use the
  deprecated `usesCleartextTraffic` attribute).
- Token: Keystore-encrypted at rest (5.2), sent only in `hello`. Never log tokens, codes, frames
  or pairing links.
- Pairing links always need user confirmation (5.3). Only `MainActivity` is exported by the app
  (5.2).
- The camera runs only after an explicit user action (Start), or when the app is opened with
  "Start sending when I open the app" on. Never from the background on its own, and never as a
  result of a pairing link.

---

## 6. Repository layout to create

```
source/android/
  settings.gradle.kts, build.gradle.kts, gradle.properties, gradlew, gradlew.bat, gradle/wrapper/*
  core/      pure Kotlin/JVM: PairLink, AddressPolicy, PinnedTls, PhoneCamClient (pair + WebSocket),
             FlowControl, AdaptiveQuality, Backoff, Discovery (+ JUnit tests, + the e2e test in 9.2)
  app/       Android app: MainActivity, StreamService, camera/encoder, notification, storage, UI
  tools/make_release_key.py   creates the permanent signing key outside the repository (section 8)
  build_apk.sh   one command: tests, lint, release build, sign, verify, copy the APK (section 8)
  README.md      how to build and test the app (for developers)
source/tests/android_server_harness.py   the server harness for 9.2 (if you use it)
source/phonecam/web/android/PhoneCam.apk the built, signed APK (committed)
```

The repository root already has a `.gitignore` (it ignores `build/`, `.gradle/`,
`local.properties`, `*.jks`, `*.keystore`, `*.p12`) and a `.gitattributes`. **Don't ignore
`*.apk`.** Check with `git check-ignore` that `PhoneCam.apk` is tracked. Commit `gradlew` and
`build_apk.sh` with the executable bit (`git update-index --chmod=+x`).

---

## 7. Laptop-side changes (Python and JavaScript in this repository)

Keep the existing style and safety rules: strict CSP (no inline scripts or styles; text through
`textContent`), plain ES2020 in the phone page, ASCII-only `.ps1` files, and tests for everything.

### 7.1 Fingerprint in the pairing QR code

In `panel_server.py` (`pairing_info`), make the QR URL
`https://<ip>:<port>/#pair=<code>&fp=<fp>`, where `fp` is
`base64url(bytes.fromhex(cert.fingerprint.replace(":", "")))` without `=` padding. (The panel
only has `CertInfo.fingerprint`, the hex string.) **Omit `&fp=` when the fingerprint isn't 32
bytes:** the test fakes use short values (`'AB:CD:EF:01'` in `test_panel_server.py`, `'AA:BB'` in
`test_app.py`), and `/api/state` must not fail. The phone page's existing regex
`^#pair=([^&]*)` still extracts the code. Update the tests that compare exact URLs
(`test_panel_server.py`: around lines 316 and 412 use `==`, 424 and 426 use `endswith`) and
`tests/e2e_phone_sim.py`, which takes everything after `#pair=` as the code: strip `&fp=…`
there. That script only runs on Windows, so list it as a follow-up. The address shown as text
stays without code and fingerprint.

### 7.2 "Use the PhoneCam app" on the phone page (Android only)

In `web/phone/app.js` and `index.html`: when the page opens with `#pair=CODE&fp=FP` on Android
(not iOS), keep the current behaviour of moving the code out of the address bar at once. Then,
before redeeming it, show a choice:

- **Use the PhoneCam app (recommended):** "keeps sending video while you use other apps or lock
  the screen." Implement it as an `<a href>` or a `location.href` assignment in a click handler.
  **Never use a `<form>`**: the CSP has `form-action 'none'`. Plain navigation isn't restricted.
  Build the link as
  `intent://pair?h=<location.hostname>&p=<location.port || '443'>&c=<code>&f=<fp>#Intent;scheme=phonecam;package=io.github.muzammilafroz.phonecam;S.browser_fallback_url=<encodeURIComponent(location.origin + '/static/app.html#pair=<code>&fp=<fp>')>;end`.
  `location.origin` includes `:8443`; `hostname` alone would send users to port 443. If the app
  isn't installed, Chrome opens the fallback page. **Don't offer a bare `phonecam://` link**: any
  installed app could claim that scheme and receive the single-use code.
- **Use this browser page:** the existing flow (redeem the code in the page).

**After the user picks the app**, the tab shows "Continue in the PhoneCam app" (the same intent
link again) and "Use this page instead". It must not redeem the code, connect, or start the
camera, including on later visibility changes. Otherwise this tab (or an old home-screen icon
with auto-start) would take the camera and the laptop session (4409) from the app whenever
Chrome is opened. The code is single use; if the user picked the app, the page never redeems it.

New page `web/phone/app.html` + `app-install.js` (same CSP rules; `/static/{name}` serves them):

- On load, move the code and fingerprint from the URL into `sessionStorage` (key
  `phonecam.v1.pendingPair`, with a timestamp) and strip them with `history.replaceState`, as
  `index.html` does. Build the intent link from `sessionStorage`, so it survives Chrome reloading
  the tab during the install. Never send the code to the server.
- 1. **Download PhoneCam.apk**: a link to `/app/PhoneCam.apk`, with its size. "Needs Android 8 or
  newer." (Chrome's reduced user agent can't tell the real version.)
- 2. Steps: "Chrome may warn that this type of file can harm your device: tap **Download
  anyway**. Tap **Open**. If Android says it can't install apps from this source, tap
  **Settings**, turn on **Allow from this source**, go back and tap **Install**. If Google Play
  Protect shows a message, choose the option that installs the app anyway (the wording varies,
  for example **Install anyway** or **Install without scanning**). Do this only for
  PhoneCam.apk downloaded from your own laptop."
- 3. **Open the PhoneCam app**: the same intent link. The page can't tell whether the code
  expired (checking would use it up), so add: "Codes from **Pair a phone** last 3 minutes, often
  less than an install takes. If the app says the code has expired, click **Pair a phone** on the
  laptop, scan the new code and tap **Use the PhoneCam app** (it's installed now)."
- Opened without a code (from the tip below): explain how to pair the app after installing.

On Android, already-paired browser users get a small, dismissible tip on the main page: "The
PhoneCam app keeps sending video while you use other apps", linking to `app.html`.

### 7.3 Serve the APK

In `phone_server.py`, add `GET /app/PhoneCam.apk`: serve
`config.WEB_DIR / "android" / "PhoneCam.apk"` with
`Content-Type: application/vnd.android.package-archive` and
`Content-Disposition: attachment; filename="PhoneCam.apk"`, or 404 when it isn't there. Keep it
off the event loop for reading (like `_read_static`). The same peer filter and security headers
apply automatically. `build_exe.ps1` already bundles all of `phonecam\web`, so the exe will carry
the APK; `tests/test_build.py` has no size limit that a few-MB APK breaks.

### 7.4 Panel, guide and notes

- Panel, "Connect your phone" steps: add "On Android, choose **Use the PhoneCam app** after
  scanning: it keeps working while you use other apps."
- `README.md`:
  - A new section **"Android app (recommended on Android)"**: what it does; how to install it
    from the laptop (including Chrome's file warning, "Install unknown apps" and Play Protect);
    how to pair; everyday use (open the app, tap Start, leave it); the notification and green
    dot; pausing when another app uses the camera; Task Manager Stop; the "keep running"
    settings; battery and heat (plug in for long calls); how to stop; removing the old browser
    pairing; uninstalling; and troubleshooting rows (including "app from an unverified
    developer" once developer verification applies).
  - Also fix what becomes untrue. Line 3, "Nothing to install on the phone", becomes "Nothing to
    install on an iPhone; on Android you can add the PhoneCam app (recommended)". Then:
    "What you need"; the "How it stays secure" camera bullet (with the app, the camera is used
    from Start until Stop, shown by the notification and the green dot); the first
    "Limitations" bullet (browser page only); the "Files & privacy" row "On the phone" (also
    the app's stored pairing); and Uninstall (also uninstall the app on the phone).
  - Keep the browser instructions for iPhone and for anyone who prefers the page.
- `source/DESIGN.md`: the pairing-link format, the hand-off, the APK route, the app's
  architecture, the client identification in `hello`, the list of deliberate differences from
  `app.js`, what raising targetSdk to 37 requires (3.9), and the "Security model" bullet about
  camera use.

---

## 8. Build and signing

- `source/android/build_apk.sh` runs, in order: core unit tests, app unit tests, Android Lint
  (fail on errors; fix warnings where reasonable), `assembleRelease`, `apksigner verify
  --print-certs`, the `aapt2 dump badging` permission check, then copies the APK to
  `source/phonecam/web/android/PhoneCam.apk`. Print the APK size and the signing certificate's
  SHA-256.
- **Signing key (important, public repository).** Android only installs an update over an
  existing app if both are signed with the **same key**. Developer verification (3.11) also ties
  the package name to that key. So:
  - Provide `source/android/tools/make_release_key.py` (Python + `cryptography`, which PhoneCam
    already uses, so it runs on the user's laptop). It writes a PKCS#12 keystore and a random
    password to a folder **outside the repository**. It then prints the four values to store as
    environment secrets (`PHONECAM_KEYSTORE_B64`, `PHONECAM_KEYSTORE_PASSWORD`,
    `PHONECAM_KEY_ALIAS`, `PHONECAM_KEY_PASSWORD`) and tells the user to back up the file: if
    it's lost, every phone must uninstall the app to update. Check in `build_apk.sh` that
    `apksigner` accepts such a keystore.
  - `build_apk.sh` reads the key from those secrets. If they're missing, it creates a throwaway
    key in a temporary folder outside the repository and says so loudly. The hand-back must then
    say: "Installing a later build signed with the permanent key will require uninstalling this
    one first, and this build can't be registered for developer verification."
  - Never write key passwords into tracked files (`build.gradle.kts`, `gradle.properties`) and
    never print them.
- Version: `versionName` "1.0.0", `versionCode` 1. Show the version in the app.

---

## 9. Tests

### 9.1 Unit tests (JVM, `core`)

- Pairing-link parsing and validation: every rejection case (public IP, hostname, IPv6,
  host outside the allowed subnets, bad port, bad code, bad fingerprint).
- Fingerprint formats: base64url, and hex with and without colons.
- The address policy: production refuses loopback, public addresses, and cellular/VPN interface
  names; the test policy allows 127/8.
- The close-code → action table (4.3), including ignoring events from stale connections.
- The backoff sequences.
- Flow control (never more than `max_in_flight`; always the newest frame) and the adaptive
  quality steps.
- Discovery candidate generation (the /24 around the phone's address, own address excluded,
  allowed interfaces only).
- The pinned `HostnameVerifier` accepts any IP when the pin matches and rejects otherwise.

### 9.2 End-to-end against the real laptop server (JVM)

Run the real PhoneCam server code from this repository on Linux, on loopback with a temporary
data folder, and drive it from JVM tests with the `core` client, using the **test address
policy**. Two options; use whichever works and explain the choice.

**Option A, server harness (recommended):** `source/tests/android_server_harness.py` serves the
real phone server on loopback over TLS. Base it on `test_real_tls_server` in
`tests/test_phone_server.py`:

- Call `build_phone_app(state=AppState(), devices=…, pairing=…, sink=…, peer_filter=PeerFilter(),
  cfg=Config(), hostname="test-laptop")`. All of these keyword arguments are required.
- Use the real `security` objects: `DeviceStore` and `PairingManager` in a temporary folder,
  `ensure_certificate(dir)`, and
  `web.TCPSite(runner, host, port, ssl_context=security.make_ssl_context(cert))`.
- The sink's `process_jpeg(data)` must call `state.frame_received(data, w, h)` for good frames.
  For bad ones it must call `state.frame_dropped()` and raise a `ValueError` subclass (or use
  `frames.jpeg_to_nv12`, which raises `FrameError`). Without `frame_received`,
  `state.is_streaming()` is never true and the 4423 test can't work.
- It prints one JSON line with port, code and fingerprint, then reads commands on stdin (one JSON
  object per line) and prints events as JSON lines:
  - `new_code [ttl]` → `pairing.rotate(ttl)` (a ttl of 1 s gives an expiry test; a second device
    needs a fresh code, because codes are single use);
  - `revoke <device_id>` → `devices.revoke(...)` plus `await hub.kick_device(...)`;
  - `quit` → app shutdown (phones get `bye` + 1001);
  - `restart` → start again on the same port (aiohttp's `TCPSite` reuses the address on Unix).
- It can also bind to `127.0.0.2`, an address that is **not** in the certificate's SAN, to prove
  the pinned `HostnameVerifier` works (a 127.0.0.1-only test can't catch a missing verifier:
  127.0.0.1 is in the SAN).

**Option B, the whole app:**
`PHONECAM_DATA_DIR=<tmp> python source/PhoneCam.pyw --no-tray --minimized --host 127.0.0.1 --port 18443`.
On Linux it starts and the phone server streams and acks, but:

- `/api/state` → `vcam.ok` stays false, so wait for `pairing.url` only, not `vcam.ok`
  (`e2e_phone_sim.py` waits for both).
- `pairing.url` carries the container's own IP, not 127.0.0.1: take only the code and `fp` from
  it and connect to 127.0.0.1:18443. If the container has no private IPv4, `pairing.url` stays
  null; use option A.
- After the first pairing, get a new code with `POST /api/pairing/new` (cookie +
  `X-PhoneCam: 1`).
- Quit with `POST /api/quit` (not a signal: the app has no SIGTERM handler, so it would die
  without `bye`). Revoke with `POST /api/devices/revoke {"device_id": …}`.
- A restart on the same port can fail for about 60 s with EADDRINUSE (no `SO_REUSEADDR`); check
  that `/api/state.server_error` is null.
- `--selftest` fails on Linux (it needs the virtual camera); don't use it as a health check.

**Test cases (both options):**

- Pair, connect, and stream 150 synthetic 1280×720 JPEGs: check every ack and the in-flight limit.
  Record fps and ack latency.
- ping/pong; `state` live/paused.
- Wrong fingerprint → refused before anything is sent. Expired or wrong code → 401 handled.
- Pinned connection to 127.0.0.2 (not in the SAN) works.
- Revoke → 4403 → the client forgets the pairing.
- The same token connecting twice → the first gets 4409.
- A second device while the first is **paused or idle** → the first gets 4409.
- A second device while the first **streams** (frames less than 2 s apart, not paused) → the
  second gets 4423, and the client doesn't retry automatically.
- The laptop quits → 1001 → the client retries and reconnects after a restart.
- Discovery finds the server when the saved host is wrong (inject candidates `127.0.0.1–20`
  with the server on one of them).

### 9.3 Android checks

- Lint clean. Unit tests for the app layer where practical (Robolectric is optional).
- The exact permission list and the exported-components check against the merged manifest.
- A release build that passes `apksigner verify` and the badging check. Installation is checked
  on the phone (checklist step 1) unless an emulator is available.
- **If an emulator with hardware acceleration can run:** an instrumented smoke test that starts
  the service with the emulator's virtual camera, streams to the harness on the host (`10.0.2.2`
  from inside the emulator; allow that in the test's address policy), moves the app to the
  background, and checks that frames keep arriving. If no emulator is possible, say so in the
  hand-back.

### 9.4 Python tests

- Add or adjust tests for 7.1–7.3: the QR URL with and without a 32-byte fingerprint; the APK
  route (200 with headers, and 404); the hand-off logic where testable; and a check that the
  `package=` in `app.js` and `app-install.js` equals `applicationId` in
  `source/android/app/build.gradle.kts`.
- Run the cross-platform test files on Linux (`tests/test_phone_server.py`,
  `tests/test_panel_server.py`, `tests/test_security.py`, `tests/test_frames.py`, and any others
  that run). List the Windows-only ones you couldn't run.

---

## 10. Manual test checklist for the user's phone (put it in the hand-back and in the PR)

1. On the laptop, click **Pair a phone**. Scan the QR code with the phone's camera, accept the
   "not private" warning if shown, and tap **Use the PhoneCam app**. Download and install the
   app (Chrome's file warning: Download anyway; allow unknown apps; Play Protect: install
   anyway). Check that the download works on the page opened after the certificate warning. Note
   any Play Protect message.
2. Scan a new code if needed, tap **Open the PhoneCam app**, confirm pairing, tap **Start**,
   allow camera and notifications.
3. The laptop's PhoneCam window shows the picture; pick the camera in a video app.
4. Press Home, open other apps (browser, YouTube, WhatsApp chat), and lock the screen for 5
   minutes: the video keeps updating on the laptop.
5. Open the phone's own camera app: the laptop shows "paused". Close it: streaming resumes by
   itself.
6. Quit PhoneCam on the laptop and start it again: the phone reconnects by itself.
7. Restart the phone (new hotspot address): open the app, tap Start: it finds the laptop without
   pairing again.
8. Remove the phone in the laptop panel: the app says to pair again.
9. Stop from the notification: the camera is released (the green dot goes away).
10. Leave it streaming for 30 minutes, plugged in: no stops. Note battery and heat.
11. Try the Quick Settings camera toggle while streaming: the app explains it.

---

## 11. Hand-back (end of your work)

Open a pull request against `main` titled "Android app: background camera streaming". In its
description:

- What was built, how to build it, and test results with numbers (fps and ack latency in the JVM
  e2e, encode time if measured, APK size).
- What couldn't be tested in the cloud, and why.
- **Follow-ups for the Windows laptop** (after merging): rebuild `PhoneCam.exe` with
  `source\build_exe.ps1` so it bundles the APK; run the full test suite and
  `tests\e2e_phone_sim.py` (plain and against the exe; it needs the 7.1 change); then the
  manual phone checklist.
- The signing key: permanent key set up (from `make_release_key.py`), or throwaway key
  (uninstall needed later, can't be registered). Also the developer-verification status: what
  the user must do to register `io.github.muzammilafroz.phonecam` with the permanent key.
- Anything in section 3 that turned out differently from this brief, and any rule you couldn't
  verify.

---

## 12. Out of scope (later)

H.264 encoding (needs a decoder on the laptop), audio, an iPhone app, Google Play publishing,
QR scanning inside the app, more than one paired laptop, targetSdk 37 (3.9).
