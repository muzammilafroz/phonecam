# PhoneCam — design contract

PhoneCam turns a phone's camera into a webcam for this Windows 11 laptop. The laptop
is connected to the phone's own Wi-Fi hotspot (phone = gateway, laptop = DHCP client).
The phone either opens a web page served by the laptop (any phone, nothing installed) or, on
Android, runs the PhoneCam app (`source\android`, see "PhoneCam for Android (as built)"),
which speaks the same protocol from a camera foreground service and so keeps streaming while
the phone is used for other things or locked. The laptop serves the app's APK itself.

It ships as one program, `PhoneCam.exe` (PyInstaller, one file, no console), plus its code:

```
<folder>\PhoneCam.exe     the app (built from source\ by source\build_exe.ps1)
<folder>\README.md        user guide
<folder>\source\          phonecam\ (the package), tests\, PhoneCam.pyw (launcher and the
                          exe's entry point), DESIGN.md, build_exe.ps1, requirements.txt,
                          pytest.ini, and the run-from-source route: Setup.cmd/setup.ps1,
                          Uninstall.cmd/uninstall.ps1
<folder>\source\android\  the Android app (Gradle project: core + app modules, build_apk.sh,
                          tools\); its built APK is phonecam\web\android\PhoneCam.apk
```

PhoneCam.exe sets itself up from inside the app ("Finish setup", one UAC prompt) and
removes itself ("Uninstall PhoneCam...", Settings > Apps); see "PhoneCam.exe and in-app
setup" below. setup.ps1 remains the way to run PhoneCam from source with its own venv.

```
 phone browser (Chrome on Android / Safari on iOS)          Windows laptop
 ┌───────────────────────────────┐   HTTPS + WSS   ┌──────────────────────────────────────┐
 │ getUserMedia → <video>        │ ──────────────▶ │ phone_server (aiohttp, 0.0.0.0:8443) │
 │ canvas (WxH from laptop)      │  binary JPEG    │   ↓ worker thread                    │
 │ canvas.toBlob(jpeg) → ws.send │ ◀────────────── │ frames.jpeg_to_nv12 → VCamOutput     │
 └───────────────────────────────┘   JSON acks     │   ↓ fixed-rate thread                │
                                                   │ shared memory "OBSVirtualCamVideo"   │
                                                   │   ↓ read by OBS DirectShow filter    │
                                                   │ "OBS Virtual Camera" in Zoom/Meet/…  │
                                                   └──────────────────────────────────────┘
 Control panel: panel_server on http://127.0.0.1:<random>/ (loopback only), opened in an
 Edge --app window. Tray icon (pystray) with Open / "Turn the laptop camera back on" / Quit.
```

## Environment facts (verified on the development laptop)

- Windows 11 Home, PowerShell 5.1. No Visual Studio / C compiler needed.
- Python 3.10+ with venv/pip/ssl/ctypes (developed on 3.14; no tkinter needed, pythonw.exe
  optional). setup.ps1 has its own search order for a suitable Python. Development/test
  packages: aiohttp, numpy, Pillow, cryptography, psutil, qrcode, pystray, pytest,
  pytest-asyncio, pytest-aiohttp, opencv-python-headless (tests only).
- OBS Studio 32.x installed; its DirectShow virtual camera is registered:
  CLSID `{A3FCE0F5-3493-419F-958A-ABA1250EC20B}`, InprocServer32
  `C:\Program Files\obs-studio\data\obs-plugins\win-dshow\obs-virtualcam-module64.dll`,
  FriendlyName under `HKCR\CLSID\{860BB310-5D01-11d0-BD3B-00A0C911CE86}\Instance\{A3FCE0F5-…}`
  (and the same under `HKLM\SOFTWARE\WOW6432Node\Classes\...` for 32-bit apps).
- Built-in webcam: a USB UVC webcam, PnP class Camera.
- Network: the laptop joins an Android phone's Wi-Fi hotspot (Windows network category
  **Public**); the phone is the laptop's default gateway. Android 11+ hotspots randomise the
  subnet, so the laptop IP can change after the phone reboots → the browser page must re-scan
  the QR code then (the Android app finds the laptop again by its pinned certificate; see
  "Finding the laptop" in "PhoneCam for Android").

## OBS virtual camera shared memory (source: obs-studio 32.1.2 plugins/win-dshow/shared-memory-queue.c)

Named file mapping `OBSVirtualCamVideo` (session-local namespace, no `Global\`), created by the
writer with `CreateFileMappingW(INVALID_HANDLE_VALUE, NULL, PAGE_READWRITE, 0, size, name)`.
Writer must fail if `OpenFileMappingW(FILE_MAP_READ, FALSE, name)` already succeeds (OBS itself or
another PhoneCam owns it).

Header (`struct queue_header`, MSVC x64 layout, 80 bytes):

| offset | field | type |
|---|---|---|
| 0 | write_idx | u32 (volatile) |
| 4 | read_idx | u32 (volatile) |
| 8 | state | u32: 0 INVALID, 1 STARTING, 2 READY, 3 STOPPING |
| 12,16,20 | offsets[3] | u32 frame slot offsets |
| 24 | type | u32 = 0 (video) |
| 28 | cx | u32 width |
| 32 | cy | u32 height |
| 36 | (padding) | 4 bytes |
| 40 | interval | u64, frame interval in 100 ns units (10_000_000 / fps) |
| 48 | reserved[8] | u32 |

Layout: `frame_size = cx*cy*3/2` (NV12). `size = align32(80)` = 96 → `offsets[0]=96`;
`size += frame_size + 32; align32` → `offsets[1]`; same → `offsets[2]`; same → total size.
Each slot: 8-byte u64 timestamp at slot start (32-byte slot header), NV12 data at `slot+32`
(Y plane cx*cy bytes, then interleaved UV cx*cy/2 bytes, no row padding; cx, cy even).

Create: write the full header with state=STARTING(1). Write a frame:
`inc = (write_idx + 1) & 0xFFFFFFFF; write_idx = inc; idx = inc % 3; ts[idx] = ts;
copy NV12 to slot; read_idx = inc; state = READY(2)`.
Close: `state = STOPPING(3)`, unmap, close handle.

Reader behaviour to respect: the filter re-reads `read_idx` every filter frame; if it sees the same
`read_idx` 10 times in a row it closes and reopens the queue (flicker), and on STOPPING it shows
OBS's placeholder. So PhoneCam keeps the queue open for its whole lifetime and writes a frame at
a fixed rate (`fps`) even when idle (an "idle card"). The filter scales if the consuming app opened
the camera at a different size, and if our queue is READY when an app opens the camera, the app
sees our size as the default format.

Colour: write BT.601 **limited range** NV12 (Y 16–235, UV 16–240). JPEG YCbCr is full range:
`Y' = 16 + Y*219/255`, `C' = 128 + (C-128)*224/255`. Black = (16,128,128).

## Module contract (Python package `phonecam/`, Python ≥ 3.10, type hints, no tkinter)

Already written (do not change signatures; you may fix real bugs): `phonecam/__init__.py`
(`__version__`, `APP_NAME`), `phonecam/config.py` (`Config`, `load_config`, `save_config`,
`data_dir`, `devices_path`, `log_path`, `panel_url_path`, `PROJECT_DIR`, `WEB_DIR`,
`write_json_atomic`), `phonecam/state.py` (`AppState`, `PhoneStatus`, `VCamStatus`).
Tests set `PHONECAM_DATA_DIR` to a temp folder. `phonecam/runtime.py` (added for the exe)
answers everything that differs between PhoneCam.exe and running from source.

### phonecam/frames.py
```python
class FrameError(ValueError): ...           # bad/oversized/undecodable frame
MAX_JPEG_BYTES = 4 * 1024 * 1024
MAX_DIM = 4096
def jpeg_to_nv12(data: bytes, width: int, height: int) -> tuple[np.ndarray, int, int]:
    """Validate (starts with FF D8, size limit, header dims 1..MAX_DIM before full decode),
    decode with Pillow using img.draft('YCbCr', ...) (no RGB round-trip), fit into width×height
    (letterbox with black if aspect differs; no resize if equal), convert full→limited range,
    subsample chroma 2×2 (average), return (nv12 uint8 array shape (height*3//2, width), src_w, src_h).
    Raises FrameError. Must take < 15 ms for 1280×720 on a laptop."""
def image_to_nv12(img: "PIL.Image.Image", width: int, height: int) -> np.ndarray   # any mode, fit+letterbox
def render_card(width: int, height: int, title: str, lines: list[str]) -> np.ndarray
    """Idle picture shown on the virtual camera: dark background, camera glyph, title, lines.
    Uses Segoe UI from C:\\Windows\\Fonts when present, else PIL default font. Returns NV12."""
def nv12_to_rgb(nv12: np.ndarray, width: int, height: int) -> "PIL.Image.Image"   # for tests/preview
def black_nv12(width: int, height: int) -> np.ndarray
```

### phonecam/vcam.py
```python
class VCamError(RuntimeError): ...          # str(e) is a friendly, user-facing sentence
QUEUE_NAME = "OBSVirtualCamVideo"
OBS_VCAM_CLSID = "{A3FCE0F5-3493-419F-958A-ABA1250EC20B}"
def obs_virtualcam_installed() -> bool      # InprocServer32 registered and DLL file exists
def virtual_camera_name() -> str            # FriendlyName from the registry, default "OBS Virtual Camera"
class ObsSharedQueue:
    def __init__(self, width: int, height: int, fps: int): ...
    def open(self) -> None                  # raises VCamError (not installed / in use / failure)
    def write(self, nv12: np.ndarray | bytes) -> None
    def close(self) -> None                 # idempotent; sets STOPPING
class VCamOutput:
    """Owns an ObsSharedQueue and a daemon thread writing exactly `fps` frames/s.
    Picks what to show each tick: 'live' (latest submitted frame) if state.is_streaming();
    else 'paused' card if state.phone.connected; else 'waiting' card.
    Updates state.set_vcam(ok=..., error=..., width, height, fps, mode=...) on changes.
    If open() fails (e.g. OBS's own virtual camera is running) it records the error and retries
    every 5 s in the background until it succeeds or stop() is called."""
    def __init__(self, width: int, height: int, fps: int, state: AppState): ...
    def start(self) -> None
    def submit(self, nv12: np.ndarray) -> None      # thread-safe, keeps only the latest
    def set_card(self, mode: str, nv12: np.ndarray) -> None   # mode in {"waiting", "paused"}
    def stop(self) -> None                           # joins thread, closes queue (STOPPING)
class VideoSink:
    """Called by the phone server's single worker thread for every binary WebSocket message."""
    def __init__(self, output: VCamOutput, state: AppState, width: int, height: int): ...
    def process_jpeg(self, data: bytes) -> tuple[int, int]:
        """jpeg_to_nv12 → output.submit → state.frame_received(data, w, h); returns (w, h).
        On FrameError: state.frame_dropped() and re-raise."""
```

### phonecam/security.py
```python
@dataclass
class Device: id: str; name: str; created: str; last_seen: str | None; token_hash: str
class DeviceStore:                                   # persisted with config.write_json_atomic
    def __init__(self, path: Path): ...
    def add(self, name: str) -> tuple[Device, str]   # returns (device, raw_token); token = secrets.token_urlsafe(32); stores sha256 hex only
    def verify(self, token: str) -> Device | None    # hmac.compare_digest over all devices
    def touch(self, device_id: str) -> None          # last_seen = now (UTC ISO), saved at most once per 60 s
    def revoke(self, device_id: str) -> bool
    def list(self) -> list[Device]
class RateLimited(Exception): retry_after: int
class PairingManager:
    """One active pairing code shown as a QR on the laptop. Code = secrets.token_urlsafe(16).
    Single use, expires after ttl (default 600 s); current() rotates automatically when
    used/expired, peek() never makes a code. redeem(): constant-time compare, and the code is
    checked BEFORE any limit, so the right code always works; wrong codes are limited to 5 per
    IP per 5 minutes (RateLimited; the refused attempt is not counted). There is no global
    limit: one peer must not be able to lock everyone out. Device names: strip control chars,
    collapse spaces, ≤ 60 chars, default "Phone"."""
    def __init__(self, devices: DeviceStore, ttl: int = 600, clock=time.time): ...
    def current(self) -> tuple[str, float]           # (code, expires_at), makes one if needed
    def peek(self) -> tuple[str, float] | None       # the usable code, or None; never makes one
    def rotate(self, ttl: float | None = None) -> tuple[str, float]   # ttl ≥ 1 s; None = manager ttl
    def redeem(self, code: str, device_name: str, remote_ip: str) -> tuple[Device, str] | None
@dataclass
class CertInfo: cert_path: Path; key_path: Path; fingerprint: str   # "AB:CD:…" SHA-256 of DER
def ensure_certificate(directory: Path, hostname: str = "") -> CertInfo
    """ECDSA P-256 self-signed cert, CN 'PhoneCam', SAN only DNS localhost and IP 127.0.0.1,
    valid 2 years (hostname is ignored). The laptop's name and network addresses are NOT in the
    certificate: anyone can read it from the TLS handshake. Chrome's "Proceed" exception is per
    host (IP) anyway, so listing IPs never saved a warning. Reuse existing files unless
    missing/unparsable/expiring within 30 days. Key written PEM, unencrypted, only inside data_dir."""
def make_ssl_context(cert: CertInfo) -> ssl.SSLContext            # server, TLS ≥ 1.2
def list_local_ipv4() -> list[dict]      # [{"ip","netmask","interface"}] up, private, not loopback/link-local/169.254
def primary_ipv4() -> str | None         # UDP-connect trick (no packets sent), fallback list_local_ipv4()[0]
def default_gateways() -> list[str]      # IPv4 default gateways (iphlpapi GetIpForwardTable via ctypes)
class PeerFilter:
    """is_allowed(ip): loopback and this laptop's own addresses always. Hotspot mode (default,
    allow_subnet false): otherwise ONLY a private IPv4 (RFC1918 or 100.64/10) that is a current
    default gateway AND inside the subnet of a local interface, i.e. the phone whose hotspot
    the laptop is on. Same-Wi-Fi mode (allow_subnet true; config allow_lan, panel setting
    "Allow phones on the same Wi-Fi"): any private IPv4 inside a local interface subnet, IPv6
    link-local / ULA on a local prefix; global addresses never. allow_subnet may be a callable
    (read on every request, so the setting applies at once; an error means hotspot mode).
    Interface and gateway lists are refreshed at most every 5 s."""
    def __init__(self, allow_subnet: bool | Callable[[], bool] = False): ...
    def subnet_mode(self) -> bool
    def is_allowed(self, ip: str) -> bool
```

### phonecam/phone_server.py (phone-facing HTTPS, aiohttp)
```python
def build_phone_app(*, state: AppState, devices: DeviceStore, pairing: PairingManager,
                    sink: VideoSink, peer_filter: PeerFilter, cfg: Config, hostname: str) -> web.Application
# app["hub"] is a PhoneHub:
class PhoneHub:
    async def kick_device(self, device_id: str, reason: str = "revoked") -> None
    async def close_all(self, reason: str = "bye") -> None
```
HTTP routes (every response gets the security headers below; peers failing `peer_filter` get 403
with a plain-text explanation that depends on `peer_filter.subnet_mode()`; in hotspot mode it
names the "Allow phones on the same Wi-Fi" setting):
- `GET /` → `WEB_DIR/phone/index.html`; `GET /static/{name}` → files directly in `WEB_DIR/phone/`
  (reject anything with `/`, `\\`, `..`; correct content types: .html, .js `text/javascript`, .css,
  .png, .svg, .webmanifest `application/manifest+json`); `GET /manifest.webmanifest` alias.
- `GET /api/info` → `{"app":"PhoneCam","version":…}` (no laptop name: it needs no login).
- `GET /app/PhoneCam.apk` (and HEAD) → the Android app; see "Laptop-side additions" in the
  Android part.
- `POST /api/pair` JSON `{"code": str, "name": str}` (body ≤ 2 KiB, Content-Type JSON) →
  200 `{"token","device_id","device_name","laptop"}` | 400 `{"error":"bad_request"}` |
  401 `{"error":"invalid_code"}` | 429 `{"error":"rate_limited","retry_after":n}` |
  403 if an `Origin` header is present and is not `https://<Host>`.
- `GET /ws` → WebSocket (protocol below). Reject (403) if `Origin` is not `https://<Host>`.
Security headers: `Content-Security-Policy: default-src 'self'; script-src 'self'; style-src 'self';
img-src 'self' data: blob:; media-src 'self' blob: mediastream:; connect-src 'self' wss://<Host>;
manifest-src 'self'; worker-src 'none'; object-src 'none'; frame-ancestors 'none'; base-uri 'none';
form-action 'none'`, `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`,
`X-Frame-Options: DENY`, `Permissions-Policy: camera=(self), microphone=(), geolocation=()`,
`Cache-Control: no-store`, `Cross-Origin-Opener-Policy: same-origin`. No inline scripts/styles.

### WebSocket protocol (`wss://<laptop-ip>:<port>/ws`, version 1)
1. Phone → `{"type":"hello","version":1,"token":"<device token>","client":{"name":"…","ua":"…"}}`
   within 5 s of opening, else laptop sends `{"type":"error","code":"timeout"}` and closes 4408.
   Bad JSON/shape → `{"type":"error","code":"bad_hello"}` close 4400. Unknown/revoked token →
   `{"type":"error","code":"unauthorized"}` close 4401.
2. Laptop → `{"type":"welcome","laptop":hostname,"device_name":…,"width":W,"height":H,"fps":F,"max_in_flight":2}`.
   If another session of the SAME device is active it is told `{"type":"replaced"}` and closed
   with 4409 (newest session wins: a reload or a new tab). If a DIFFERENT paired phone is
   streaming (`state.is_streaming()`), the newcomer is refused instead: `{"type":"error",
   "code":"busy"}` and close 4423, so one paired phone can't silently take over a call. A
   different phone may take over an idle (not streaming) session with 4409 as before.
   `state.phone_connected(...)` is called. When a different phone than last time connects (and
   more than one is paired), the laptop shows a tray notification "<name> is now connected".
3. Phone → binary message = exactly one JPEG (≤ 4 MiB), ideally W×H. Laptop processes frames
   strictly in order on ONE worker thread (`VideoSink.process_jpeg`) and answers every binary
   message with `{"type":"ack","ok":true}` or `{"type":"ack","ok":false,"reason":"bad_frame"}`.
   The phone never has more than `max_in_flight` unacknowledged frames.
4. Phone → `{"type":"state","state":"live"|"paused","camera":"<label>"}` whenever capture
   starts/stops (page hidden, Stop pressed, camera switched) → `state.phone_update(paused=…, camera_label=…)`.
5. Phone → `{"type":"ping","t":n}` → laptop `{"type":"pong","t":n}`.
6. Laptop → `{"type":"revoked"}` + close 4403 when the device is revoked in the panel;
   `{"type":"bye"}` + close 1001 when the laptop app quits.
7. Text messages > 16 KiB or binary before hello → close (1009 / 4400). Unknown types ignored.
   aiohttp heartbeat 15 s; `max_msg_size` 4 MiB + small margin. On close: `state.phone_disconnected()`
   (only if this session is still the current one). `devices.touch()` on connect.
Phone: do not auto-reconnect after 4401/4403 (needs pairing again), 4409 (show "another session
took over" + Reconnect button) or 4423 (show "another phone is sending video" + Reconnect).
Otherwise reconnect with backoff 1 s → 2 → 4 → 8 → max 10 s, but only while the page is
visible: a hidden tab never reconnects (it would take the session from a visible one); it
connects as soon as it is shown. After 3 failed reconnects the page suggests reloading (an
expired certificate exception makes the WebSocket fail silently; a reload shows the warning).
The Android app follows the same close-code rules, but its foreground service also reconnects
in the background, and it finds the laptop again by its pinned certificate; see "PhoneCam for
Android (as built)".

### phonecam/panel_server.py (loopback control panel)
```python
def build_panel_app(*, state: AppState, cfg: Config, devices: DeviceStore, pairing: PairingManager,
                    hub: PhoneHub, cert: CertInfo, secret: str, hostname: str,
                    get_port: Callable[[], int], on_quit: Callable[[], None]) -> web.Application
```
- Bound by app.py to `127.0.0.1` on a random free port. Host header must be `127.0.0.1:<port>` or
  `localhost:<port>` (else 403: DNS-rebinding defence).
- `GET /?k=<secret>` → set cookie `phonecam_panel=<secret>` (HttpOnly, SameSite=Strict, Path=/)
  and 303 to `/`. Every other route requires that cookie (constant-time compare) else 403 page
  "Open PhoneCam from its tray icon". POSTs also require header `X-PhoneCam: 1`.
- `GET /` panel page (`WEB_DIR/panel/index.html`), `GET /static/{name}` panel assets.
- `GET /api/state` → `state.snapshot()` plus:
  `"app": {"version","hostname"}`, `"pairing": {"url": "https://<primary ip>:<port>/#pair=<code>&fp=<fp>" | null,
  "address": "https://<primary ip>:<port>/" | null, "active", "first_time", "expires_in": s, "id"}`
  (a code exists only while no phone is paired yet (first_time; `current()`) or after the user
  clicked "Pair a phone" (`peek()`); otherwise url is null and no QR is shown. The address never
  contains the code), `"allow_lan": bool`,
  `"devices": [{"id","name","created","last_seen"}]`, `"network": {"ip","ssid","all_ips"}`,
  `"firewall": {"ok": bool|null, "message"}`, `"cameras": {"phone_is_default": bool, "builtin": [{"instance_id","name","status"}]}`,
  `"autostart": bool`, `"virtual_camera_name": str`, `"cert_fingerprint": str`.
  Slow system lookups (firewall, cameras, ssid) are cached and refreshed in a background thread —
  `/api/state` must answer in < 50 ms.
- `GET /api/qr.svg` → QR of the pairing URL (qrcode, SVG path image, black on white, border 2);
  404 when no code is active.
- `GET /api/preview.jpg` → latest phone JPEG (`state.latest_jpeg()`), 204 if none.
- `POST /api/pairing/new` ("Pair a phone" / "New code") → `pairing.rotate(ttl=180)`, returns the
  pairing object.
- `POST /api/devices/revoke` `{"device_id"}` → `devices.revoke` + `await hub.kick_device(id)`.
- `POST /api/settings` `{"autostart"?: bool, "phone_is_default"?: bool, "allow_lan"?: bool}` → runs
  the system helper in a thread (may show a UAC prompt), saves `cfg.disabled_cameras`, returns
  `{"ok", "message"}`. `allow_lan` is applied at once (no helper, never "busy") and saved alone.
  Turning the phone default ON records only cameras that were on and are now off; turning it
  OFF re-enables the recorded cameras that are plugged in and off, or, when none of the
  recorded ones is plugged in or nothing was recorded, every built-in camera that is off (so a
  camera PhoneCam lost track of can always be turned back on). `phone_is_default` is derived
  from the live device list: true when the recorded (or, failing that, all) built-in cameras
  are off. `app[CAMERA_CONTROL]` (`CameraControl(is_default, set_default, busy)`) lets the
  tray and the quit question use the same code.
- `POST /api/quit` → `on_quit()`.

### phonecam/system.py (Windows helpers; never raise to callers, return (ok, message) or defaults)
All subprocesses: `creationflags=CREATE_NO_WINDOW`, timeouts, PowerShell via `-NoProfile
-NonInteractive -EncodedCommand <base64 UTF-16LE>` (no string-built quoting of device ids).
```python
def wifi_ssid() -> str | None
def list_builtin_cameras() -> list[dict]          # Get-PnpDevice -Class Camera,Image -PresentOnly → {"instance_id","name","status"}
def set_cameras_enabled(instance_ids: list[str], enabled: bool, confirm: bool = True) -> tuple[bool, str]
    # First (confirm=True) PhoneCam's own OK/Cancel box, which gives it foreground rights so the
    # UAC prompt appears in front instead of as a flashing taskbar button; Cancel → (False,
    # "Cancelled, so nothing changed."). Then ShellExecuteExW(verb "runas", hwnd = foreground
    # window, NOASYNC|NOCLOSEPROCESS|FLAG_NO_UI) on powershell.exe -EncodedCommand <compact
    # script whose FIRST statement is $env:PSModulePath=$PSHOME+'\Modules'> and waits up to
    # 180 s; ERROR_CANCELLED → (False, "…cancelled…"). Falls back to Start-Process -Verb RunAs
    # only if ShellExecuteExW can't be called.
def autostart_enabled() -> bool                   # shortcut %APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\PhoneCam.lnk
def launcher_command() -> tuple[str, str, int]   # see "Windowless launch" below
def set_autostart(enabled: bool) -> tuple[bool, str]   # Startup shortcut from launcher_command() with " --minimized"
def firewall_status(port: int) -> dict            # {"ok": True/False/None, "message": str}; checks an enabled inbound Allow rule whose DisplayName starts with "PhoneCam" covers the port, and warns about enabled inbound Block rules for python.exe/pythonw.exe of the base interpreter (sys._base_executable)
def open_app_window(url: str) -> None             # msedge.exe --app=<url> --user-data-dir=%LOCALAPPDATA%\PhoneCam\panel-browser --window-size=1040,780; fallback webbrowser.open
def message_box(title: str, text: str) -> None    # ctypes MessageBoxW
def ask_ok_cancel(title, text) -> bool; def ask_yes_no_cancel(title, text) -> "yes"|"no"|"cancel"
def is_elevated() -> bool                         # app.py logs a warning when PhoneCam runs as admin
def acquire_single_instance(name: str = "Local\\PhoneCam.SingleInstance") -> object | None
    # None if another instance holds it. CreateMutexExW(..., SYNCHRONIZE) so a mutex created by an
    # elevated copy is still found; ERROR_ACCESS_DENIED also means "another instance".
```

### phonecam/tray.py
```python
def make_icon_image(size: int = 64, live: bool = False) -> PIL.Image.Image   # camera glyph; green dot when live
def write_ico(path: Path) -> None                    # multi-size .ico for shortcuts
class Tray:
    def __init__(self, state: AppState, on_open, on_quit, on_restore_camera=None, camera_off=None): ...
    def start(self) -> None   # pystray Icon(...).run(setup) in our own *daemon* thread (run_detached()
                              # uses a non-daemon thread on Windows, which could keep the process alive
                              # after Quit); menu: "Open PhoneCam" (default), "Turn the laptop camera
                              # back on" (only while camera_off() is true), "Quit PhoneCam"
    def notify(self, text: str) -> None   # Windows notification (new phone paired / connected)
    def stop(self) -> None
    # Quit from the tray while the laptop camera is off asks Yes/No/Cancel: Yes turns it back on
    # first (and does not quit if that fails), No quits, Cancel keeps PhoneCam running. The panel's
    # Quit button asks the same. The waiting card on the virtual camera says how to get the
    # webcam back while it is off.
    # tooltip + icon reflect state (subscribe to AppState; throttle updates to ≤ 2/s)
```

### phonecam/app.py, phonecam/__main__.py, PhoneCam.pyw
`main(argv=None) -> int`: flags `--minimized` (no panel window on start), `--no-tray` (no tray
icon; for tests), `--port N` (override cfg.port for this run), `--write-icon PATH` (write .ico and
exit), `--selftest` (start everything for 3 s without tray/panel window, print JSON status, exit
0 if the phone server and virtual camera came up, else 1), `--selftest-out PATH` (also write that
JSON to PATH: PhoneCam.exe has no console), `--host ADDR` (phone server address, default
`0.0.0.0`; tests use `127.0.0.1`, which never triggers a Windows Firewall prompt),
`--uninstall` (run the uninstaller instead of the app; handled before the single-instance
check, under its own mutex `Local\PhoneCam.Uninstall`). Unknown flags are ignored.
Order: single-instance (if taken: open the URL in `panel.url` and exit 0) → logging to
`log_path()` (rotating 1 MB × 3; never log tokens, codes, secrets or frame bytes) → config →
DeviceStore/PairingManager → certificate → VCamOutput.start() (+ idle cards rendered with the
phone URL) → asyncio loop in the main thread runs both aiohttp sites → write `panel.url`
(`http://127.0.0.1:<port>/?k=<secret>`, secret = token_urlsafe(32)) → tray → open panel unless
`--minimized` → every 5 s refresh `state.set_phone_urls([...])` from local IPs and re-render the
idle cards if the URL changed → on quit: `hub.close_all()`, stop sites, `VCamOutput.stop()`,
tray stop, delete `panel.url`. If port 8443 is busy: `state.set_server_error(...)` and show it in
the panel (and a message box). Unhandled exceptions are logged.
`source\PhoneCam.pyw`: put its own folder on `sys.path`, call `phonecam.app.run_and_exit()`. It is
also PyInstaller's entry script; inside PhoneCam.exe (`sys.frozen`) it neither relaunches nor
touches `sys.path`, and its "couldn't start" box says to re-download or rebuild the exe
instead of running Setup.cmd. With `--selftest`, startup failures are printed, else shown.

**Windowless launch.** The Cloud SDK Python has **no `pythonw.exe`**, so a venv made from it has a
`Scripts\pythonw.exe` that fails (exit 103). Rules:
- `PhoneCam.pyw`, before importing anything heavy: if `ctypes.windll.kernel32.GetConsoleWindow()`
  is non-zero and `--detached` is not in argv and `--selftest`/`--write-icon` are not in argv,
  relaunch `[sys.executable, <this file>, *argv, "--detached"]` with
  `creationflags=CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP`, `close_fds=True`, then exit 0.
  `main()` ignores `--detached`.
- `system.launcher_command() -> tuple[str, str, int]` returns (target exe, arguments, window style)
  for shortcuts: if `pythonw.exe` exists next to `sys._base_executable` (or `sys.executable` when
  not in a venv), use `<venv>\Scripts\pythonw.exe` with style 1 (normal); otherwise
  `<venv>\Scripts\python.exe` with style 7 (minimized, so the brief console flash is hidden).
  Arguments are `"<PROJECT_DIR>\PhoneCam.pyw"` (+ ` --minimized` for autostart).
  `set_autostart` and setup.ps1 use the same rule. The rule now lives in
  `runtime.launch_command(minimized)`; as PhoneCam.exe it is simply
  `(PhoneCam.exe, "--minimized" or "", 1)`.

### Web apps (no build step, no external CDNs, no inline JS/CSS — CSP above)
`phonecam/web/phone/`: `index.html`, `app.js`, `style.css`, `manifest.webmanifest`,
`icon-192.png`, `icon-512.png`, and the Android install page `app.html` + `app-install.js`.
`phonecam/web/panel/`: `index.html`, `panel.js`, `panel.css`. `phonecam/web/android/`:
`PhoneCam.apk` (built by `source/android/build_apk.sh`, committed; served at
`/app/PhoneCam.apk`).

## Security model (summary for the README)
- By default only the phone whose hotspot the laptop is connected to (the default gateway) can
  reach the server at all (app-level PeerFilter; Windows Firewall rule scoped to `LocalSubnet`
  as the outer layer); the hotspot password is the outer fence. "Allow phones on the same Wi-Fi"
  (off by default) widens this to the local subnet.
- Traffic is TLS-encrypted with a certificate generated on this laptop (private key never leaves it).
  The phone shows a "not private" warning because the certificate is self-signed: the first time
  for each new laptop address and again about once a week (Chrome forgets the exception). Accept
  it only on your own hotspot, at the address shown in the PhoneCam window.
- A phone must be paired by scanning a QR code shown only on the laptop screen: single-use code,
  10-minute expiry for the first phone, 3 minutes after "Pair a phone"; no code exists otherwise.
  Wrong codes are rate-limited per address; the right code always works. Pairing gives the phone
  a random 256-bit token (laptop stores only its SHA-256). Paired phones can be revoked in the
  panel at any time; a new pairing and a different phone connecting show a notification.
- A paired phone can't take over while another phone is streaming (busy, close 4423).
- The control panel is reachable only from this laptop (127.0.0.1, secret cookie, Host check, CSRF header).
- No frames are recorded or stored; nothing is sent to the internet.
- Camera use on the phone. The browser page streams only while it is open and visible;
  switching apps or locking the phone releases the camera, so the phone works normally the rest
  of the time. The Android app uses the camera from Start until Stop, also in the background
  and with the screen locked, shown by its ongoing notification and Android's green camera dot
  (Android 12+); it releases the camera while paused, while another app holds it, after 30 s
  without the laptop and when the session ends. It starts a session only on an explicit user
  action (Start sending or Reconnect, or opening the app with "Start sending when I open the
  app" on), never from the background and never because of a pairing link. Within a session it
  reopens the camera by itself when another app lets go of it or the laptop is back.
- The Android app pins the laptop's certificate (the SHA-256 from the pairing QR code), asks the
  user to confirm every pairing link, keeps its token Keystore-encrypted and out of backups,
  and contacts only private IPv4 addresses on the hotspot or Wi-Fi interface (never mobile data
  or a VPN).

## As built: additions to the contract (all backwards compatible)

The modules follow the contract above; these additive details were settled during the build
and integration and are relied on by the other side of each interface.

- **WebSocket (phone_server ↔ web/phone/app.js).** `WebSocketResponse(compress=False, timeout=3)`
  (JPEGs don't compress; a vanished phone can't stall a close for 10 s). The server stops reading
  a session that has 4 frames waiting for acks (backpressure beyond `max_in_flight`). Frames of a
  replaced or closed session are dropped without an ack; a frame over 4 MiB is acked `bad_frame`.
  `kick_device`/`close_all` take `reason` as the close-reason text; the JSON sent is always
  `{"type":"revoked"}` / `{"type":"bye"}`.
- **`POST /api/pair` extra statuses:** wrong Content-Type or an oversized body → 400 `bad_request`;
  foreign `Origin` → 403 `{"error":"forbidden"}`; devices file can't be saved → 500
  `{"error":"server_error"}` (the code stays valid).
- **`GET /api/state` extra fields** (read by web/panel/panel.js): `pairing.id` (changes whenever the
  code or address changes; the panel reloads the QR image then), `cameras.known`,
  `cameras.builtin[].disabled`, `phone_port`, `settings_busy`. `POST /api/settings` answers 409
  while a previous change (UAC prompt) is still running, and also returns the resulting
  `autostart` and `phone_is_default`. `GET /favicon.ico` needs no cookie (Host check still applies).
- **Signatures with optional extras:** `DeviceStore(path, *, clock=time.monotonic)`,
  `build_phone_app(..., web_dir=None)`, `system.list_builtin_cameras(max_age=None)`,
  `system.message_box(title, text, error=False)`, `app.run_and_exit(argv=None)` (launchers call it;
  it ends the process with `os._exit` so a stuck helper thread can't keep it alive).
- **Files:** certificate `phonecam-cert.pem` / key `phonecam-key.pem` in the data folder.
- **Phone page:** `window.phoneCam.snapshot()` gives read-only status (no token) for automated
  tests; frame-rate choices above the laptop's rate are disabled.
- **DirectShow index:** on this laptop OpenCV's `CAP_DSHOW` index 1 is "OBS Virtual Camera"
  (index 0 is the built-in webcam). Apps that don't ask for a size get OBS's default 640×480,
  scaled by OBS's filter; apps asking for 1280×720 get PhoneCam's frames unscaled.

## Review fixes (installer and elevation)

- **Elevated steps (setup.ps1, uninstall.ps1).** The admin script is still written to
  `%TEMP%\PhoneCam-admin-<guid>\`, but the elevated PowerShell does not run it by name: it runs
  a short `-EncodedCommand` stub (about 1.3 KB of parameters, under ShellExecuteEx's ~2 KB limit)
  that first sets `$env:PSModulePath=$PSHOME+'\Modules'`, reads the file, compares its SHA-256
  with the hash embedded in the approved command line (exit 97 if it differs) and runs exactly
  the bytes it checked. Results come back only as the exit code (marker bit 28 plus bit fields);
  setup and uninstall then re-check firewall rules, camera names and cameras without elevation.
  Every elevated script (both templates and system.py's camera script) pins PSModulePath first.
- **Firewall (setup step 4).** Besides Block rules, setup lists enabled inbound Allow rules for
  PhoneCam's Python that are broader than PhoneCam's (any other port, or any remote address than
  LocalSubnet; e.g. the "python.exe" rules Windows creates when someone clicks Allow), asks to
  turn them off in the same admin step, records the ones turned off in setup.json
  `disabled_firewall_rules`, and says "Nothing else is opened" only when none remain.
  uninstall.ps1 offers to turn them back on (default No).
- **Where PhoneCam lives.** setup refuses to run elevated while UAC is on (a dry run only warns),
  starts PhoneCam through `explorer.exe` (never elevated), warns and asks (default No) when the
  project folder is under `%LOCALAPPDATA%` (except `Programs`), OneDrive, Downloads, a removable
  or network drive, copies uninstall.ps1 to `%LOCALAPPDATA%\PhoneCam\uninstall.ps1` and
  registers `HKCU\Software\Microsoft\Windows\CurrentVersion\Uninstall\PhoneCam` (DisplayName,
  DisplayVersion, UninstallString with `-PauseAtEnd`, InstallLocation, DisplayIcon,
  NoModify/NoRepair). uninstall.ps1 deletes that key and moves its working folder out of
  `%LOCALAPPDATA%\PhoneCam` before deleting it.
- **Cameras in uninstall.ps1.** When config.json lists no turned-off cameras, uninstall lists
  built-in cameras that are off (problem code 22, read-only check) and asks whether to turn them
  back on (default Yes; answer No for a camera turned off on purpose).

## PhoneCam.exe and in-app setup (as built)

**Build (`source\build_exe.ps1`, PS 5.1, pure ASCII).** PyInstaller ≥ 6.16 (6.22.3 used),
`--onefile --windowed --noupx`, icon from `PhoneCam.pyw --write-icon`, a version resource
(FileDescription "PhoneCam - phone camera as webcam", version from `__version__`),
`--add-data phonecam\web;phonecam\web`, hidden imports `pystray._win32`, `qrcode.image.svg`,
the Pillow plugins PhoneCam uses and every `phonecam.*` module (listed from the folder, so a
new module can't be left out), and exclusions (cv2, pytest, tkinter, Pillow's AVIF plugin,
...). `-Python`/`-UseThisPython` pick the interpreter (default: a reused build venv in
`%LOCALAPPDATA%\PhoneCam\build-venv`); `-WorkDir` (default `%LOCALAPPDATA%\PhoneCam\build`)
holds all PyInstaller output and cache; `-OutDir` defaults to the folder above `source\`
(release layout) or `.\dist`. Every PhoneCam start during the build uses a scratch
`PHONECAM_DATA_DIR` and `--no-tray --minimized --port 18443 --host 127.0.0.1`. The script
quick-checks the new exe (`--write-icon`) and refuses to overwrite a running PhoneCam.exe.
Result: about 29 MB; starts in 5-7 s (about 2 s of that is unpacking to `%TEMP%\_MEI*`,
which the exe's parent process deletes when PhoneCam quits).

**Frozen awareness (`phonecam/runtime.py`).** Functions read `sys.frozen`/`sys.executable` on
every call (tests switch modes with monkeypatch):
- `is_frozen()`, `executable()`, `app_dir()` (exe folder, or `config.PROJECT_DIR`).
  `config.PROJECT_DIR` is the temporary `_MEI` folder inside the exe: never use it for
  anything that must outlive the process (shortcuts, firewall rules, Settings > Apps).
  `config.WEB_DIR` correctly points into the bundle.
- `listening_programs()`: the programs firewall rules must name: `[PhoneCam.exe]`, or the base
  interpreter's `python.exe` (+ `pythonw.exe` if it exists).
- `program_identity()`: what setup records (`cfg.setup_program`): the exe's full path.
- `launch_command(minimized)`, `setup_hint()` ("Click Finish setup in the PhoneCam window" /
  "Double-click Setup.cmd in PhoneCam's source folder again"), `program_label()`
  ("PhoneCam" / "Python").
- `child_env()`: environment for every program PhoneCam starts (PowerShell, Edge, the
  uninstaller). As the exe it drops PyInstaller's `_PYI_*` variables and sets
  `PYINSTALLER_RESET_ENVIRONMENT=1`; otherwise a second PhoneCam.exe would run from the
  first one's `_MEI` folder, which is deleted when the first quits (which the uninstaller
  asks it to do).

**First-run gating (app.py).** Unless `--selftest` or `--host` is a loopback address, the
phone server is not bound until a background firewall check (`system.setup_status_sync`,
timeout 25 s; the scan takes about 11 s here) says phones can connect. Listening first would
make Windows show its own firewall question, whose default answer on the Public hotspot
network creates a Block rule. If blocked: `setup_gated`, the waiting card says "click Finish
setup", a tray notice (queued until the icon exists), the panel opens even with
`--minimized`. The phone server starts as soon as setup succeeds or the user picks "Start
without it". If the check is unknown (timeout or PowerShell failure) it retries once
(`SETUP_RETRY_TIMEOUT` 60 s, reusing a late scan) and then fails closed: gated, with the
reason "PhoneCam couldn't check Windows Firewall...". While the check runs,
`/api/state.setup.checking` is true and the panel says "Checking Windows Firewall..." and
asks the user not to scan yet. `PHONECAM_TEST_SETUP_GATE=1` applies the gate on loopback too
and then only logs that the panel would open.

**Setup check (system.py).** One read-only PowerShell scan (`_FIREWALL_PS`, cached 10 s)
feeds both the panel's firewall row (`firewall_status`, lenient: any enabled Allow rule for
our program counts) and `setup_status(port)` (non-blocking, cached 120 s) /
`setup_status_sync(port, timeout, fresh)`: `firewall_ok` (for every listening program an
enabled inbound Allow rule in group PhoneCam, TCP, exactly this port, RemoteAddress
LocalSubnet, Profile Any), `phone_can_connect`, `block_rules` (enabled inbound Block rules for
our programs), `wide_rules` (as the exe only: enabled inbound Allow rules for our exe outside
group PhoneCam, e.g. the any-port/any-address rule Windows' own firewall question makes),
`shields_up` (a profile of the current network has AllowInboundRules False, i.e. "Blocks all
incoming connections"; firewall not ok), `group_rules`, `camera_name`, `shortcuts`.
`setup_needed(status, cfg)` offers the "Finish setup" card when: a Block rule exists; a wide
rule exists; shields up; `firewall_ok` is false; as the exe,
`cfg.setup_version < 1` or `cfg.setup_program` is another path (the exe moved); or setup
renamed the camera (`cfg.camera_original_name` set) and it has another name now (an OBS
Studio update puts "OBS Virtual Camera" back).

**`POST /api/setup` `{rename_camera?: bool = true, desktop_shortcut?: bool = true}` →
`system.run_setup`.** 409 while busy. ONE elevated step, only if something needs it,
through `run_elevated_script` (same hash-pinned stub as setup.ps1: script in a fresh
`%TEMP%\PhoneCam-admin-*` folder, `-EncodedCommand` stub that pins PSModulePath, checks the
SHA-256 (exit 97 if changed) and runs exactly those bytes; ShellExecuteExW "runas" owned by
the foreground window after PhoneCam's own OK/Cancel box). The admin script (paths only as
single-quoted literals, quotes doubled; port as an int): (a) removes group-PhoneCam rules for
our programs and for programs that no longer exist, adds `PhoneCam - phone camera link
(<exe name>)` per program; (b) as the exe, removes every other inbound rule (Block, or Allow
outside group PhoneCam) whose program is exactly our exe (from source Python's rules are left
alone and the user is sent to Setup.cmd);
(c) optionally sets the OBS camera FriendlyName to "Phone Camera (PhoneCam)" in both registry
views. Result only via the exit code: marker bit 28, bit 0 firewall ok, bit 1 camera ok, bits
2-3 camera keys, 4-11 other rules for the exe removed, 12-15 not removed, 16-23 old rules
replaced. Success needs `firewall_ok`, no Block or wide rule left and no shields up. The
confirm box (and the panel's setup card) warn first when the exe sits somewhere temporary
(`runtime.risky_location`: %LOCALAPPDATA% except Programs, so also %TEMP% and an unextracted
zip; OneDrive; Downloads; network shares; removable drives) and suggest
`%USERPROFILE%\PhoneCam`. Then a fresh read-only re-check, and without admin rights: Start menu shortcut,
optional desktop shortcut, the Startup shortcut refreshed if present, and (exe only)
`HKCU\...\Uninstall\PhoneCam` (DisplayName PhoneCam, DisplayVersion, Publisher PhoneCam,
DisplayIcon/InstallLocation, UninstallString `"<exe>" --uninstall`, NoModify/NoRepair 1,
EstimatedSize). On success the panel saves `setup_program`, `setup_version = 1` and (when it
renamed the camera) `camera_original_name`, then calls `SetupHooks.on_setup_ok` (starts the
phone server). `POST /api/setup/skip` = "Start without it". `/api/state` has `setup` (needed,
gated, reason, busy, result, known, firewall_ok, phone_can_connect, block_rules,
camera_installed, camera_name, camera_renamed, camera_new_name, shortcuts, frozen, port),
`setup_needed` and `frozen`. As the exe, "double-click Setup.cmd" in camera errors is
reworded (`panel_server.frozen_wording`).

**Uninstall (`PhoneCam.exe --uninstall`: Settings > Apps, or the panel's `POST
/api/uninstall`, which starts it as a separate process with `child_env()` plus the running
app's test flags, if any).** Yes/No box listing what happens → offer to turn on a built-in
camera that is off without a record → ONE elevated step (remove all group-PhoneCam rules,
plus, as the exe, every inbound rule for exactly our exe in any group; restore the camera name
if it is "Phone Camera (PhoneCam)": saved original, setup.json's, or "OBS Virtual Camera";
re-enable `cfg.disabled_cameras`; skipped when nothing needs it) →
ask a running PhoneCam to quit (panel.url + `POST /api/quit`) → shortcuts that really start
PhoneCam (PhoneCam.exe by name, this exe even if renamed, or PhoneCam.pyw), the Settings >
Apps entry, `%LOCALAPPDATA%\PhoneCam\panel-browser` → keep-or-delete question for the data
folder (default keep; kept settings lose `setup_*`) → final message ("You can now delete the
PhoneCam folder: <folder>" only when the folder holds nothing but PhoneCam.exe, README.md and
source\ with PhoneCam.pyw; otherwise it lists the items to delete and the folder they are in).
The Startup shortcut's StartupApproved mark is cleared too (also when autostart is turned on
again, so an old "disabled in Task Manager" mark doesn't silently win). Declining UAC changes
nothing and says so.

**Config fields** (validated): `setup_program` (str), `setup_version` (int ≥ 0),
`camera_original_name` (str, ≤ 128 chars).

**Test hooks (environment; never set in normal use).**
`PHONECAM_FAKE_ELEVATION=decline|ok|plan`: never elevate; `decline` = UAC cancelled, `ok` =
pretend success and change nothing, `plan` = also write `<data>\admin-plan-<n>.ps1` and
`<data>\user-plan-<n>.json` (the non-admin changes); any other value = decline; pretend
changes make the app behave as if they happened (firewall ready, camera renamed). The hook
also covers "Make the phone my default camera" (an admin plan, no device changes) and "Start
PhoneCam when I sign in" (no Startup folder change).
`PHONECAM_TEST_DIALOGS=yes,no,...`: answer message boxes in order without showing them, log
them to `<data>\dialogs.log` (implied by the fake-elevation hook).
`PHONECAM_TEST_SETUP_GATE=1`: see gating. `PHONECAM_E2E_EXE=<exe>`: e2e_phone_sim.py tests that
exe.

**Source route.** `Setup.cmd`/`setup.ps1` (in `source\`) still set PhoneCam up to run from
source (own venv, firewall rules for that Python, shortcuts to PhoneCam.pyw, its own
Settings > Apps entry); in the release layout it first points out that PhoneCam.exe needs no
such setup. Both routes use the same shortcut names and Settings > Apps key: use one or the
other.

## PhoneCam for Android (as built)

A native app in `source/android/` that streams the camera to the laptop from a foreground
service of type `camera`, so it keeps going while other apps are in front or the screen is
locked. It speaks the unchanged WebSocket protocol version 1 above; the laptop side only gained
the QR fingerprint, the page's hand-off to the app and the APK route. Built from
`ANDROID_APP_BRIEF.md`; where the brief, `app.js` and this section differ, this section
describes what the code does.

- `applicationId` (and namespace) `io.github.muzammilafroz.phonecam`. It can never change:
  phones only update an app with the same id and signing key, and the page's intent links name
  it (`tests/test_phone_web.py` checks that `package=` in `app.js` and `app-install.js` equals
  `applicationId` in `app/build.gradle.kts`).
- minSdk 26 (Android 8), targetSdk 36, compileSdk 37 (current AndroidX and OkHttp need it).
  `versionName` 1.0.0, `versionCode` 1; the version is shown on the main screen.
- Kotlin; Views (XML layouts), no Compose, no Material Components; English only, every text in
  `res/values/strings.xml`. Libraries: AndroidX core, activity, lifecycle (runtime, service),
  CameraX core/camera2/lifecycle 1.7.0, OkHttp 5; JUnit for tests (core's tests also use
  okhttp-tls and mockwebserver3). No JSON library (core has a small strict reader/writer), no
  analytics, crash reporters or ads, and no network traffic except to the paired laptop.
- Release build: R8 minification and resource shrinking on. The signed APK is about 1.1 MB.
- How to build, sign and release: `source/android/README.md`.

### Laptop-side additions

- **QR URL** (`panel_server.pairing_info`): `https://<ip>:<port>/#pair=<code>&fp=<fp>`, `fp` =
  base64url without padding of the certificate's 32-byte SHA-256 (`fingerprint_for_qr`, 43
  characters). `&fp=` is left out when `CertInfo.fingerprint` isn't exactly 32 bytes of hex (the
  test fakes use short values). The page still reads the code with `^#pair=([^&]*)`;
  `pairing.address` (the text under the QR) never carries the code or the fingerprint.
  `tests/e2e_phone_sim.py` splits `&fp=` off.
- **Hand-off on the phone page** (`app.js`, `index.html`). Android = `/Android/` in the user
  agent or `navigator.userAgentData.platform === 'Android'`, and not iOS. Known gap: with
  Chrome's "Desktop site" (the default on many large tablets) both say Linux, so the page shows
  neither the choice nor the tip; it deliberately doesn't guess from touch support (an
  `intent://` link does nothing on a desktop browser). `app.html` tells tablet users to turn
  Desktop site off. Opened with `#pair=CODE&fp=FP` on Android with a link the app accepts (code
  `[A-Za-z0-9_-]{8,128}`, a canonical 43-character fingerprint), the page moves the code out of
  the address bar at once (as before), keeps `{code, fp, at}` in sessionStorage
  `phonecam.v1.pendingPair` (valid 15 minutes) and, before redeeming anything, asks **How do
  you want to use this phone as a webcam?**:
  - **Use the PhoneCam app (recommended)**: an `<a>` (never a `<form>`: the CSP has
    `form-action 'none'`) whose href is
    `intent://pair?h=<location.hostname>&p=<location.port || '443'>&c=<code>&f=<fp>#Intent;scheme=phonecam;package=io.github.muzammilafroz.phonecam;S.browser_fallback_url=<encodeURIComponent(location.origin + '/static/app.html#pair=<code>&fp=<fp>')>;end`.
    `location.origin` includes `:8443` (`hostname` alone would send the fallback to port 443).
    If the app isn't installed, Chrome opens the fallback install page. The explicit package
    means only the real app can receive the single-use code; the page never offers a bare
    `phonecam://` link, which any installed app could claim.
  - **Use this browser page**: the existing flow (the page redeems the code).
  - Choosing the app stores localStorage `phonecam.v1.useApp = '1'`, per origin (laptop address
    and port). From then on the page never redeems a code, connects or starts the camera, also
    after reloads, on visibility changes, in other tabs (the `storage` event) and from an old
    home-screen icon with auto-start; it shows **Continue in the PhoneCam app** (the same intent
    link, while the tab holds a fresh pending code) and **Use this page instead** (clears the
    choice and the pending code, and never redeems that code: the app may already have used
    it). Otherwise this tab would take the camera and the laptop session (4409) from the app
    whenever Chrome is opened. A new scan after choosing the app goes straight to this screen.
  - A paired Android page shows a dismissible tip "The PhoneCam app keeps sending video while you
    use other apps. Get the app", linking to `app.html`; dismissing it sets
    `phonecam.v1.appTipDismissed`. iPhone and desktop browsers behave exactly as before.
- **Install page** `app.html` + `app-install.js` (same CSP rules; served by `/static/{name}`).
  On load it moves the code and fingerprint from the hash into the same sessionStorage key and
  strips them with `history.replaceState`; the **Open the PhoneCam app** link is built from
  sessionStorage, so it survives Chrome reloading the tab during the install, and the code is
  never sent to the laptop. Step 1: **Download PhoneCam.apk** (`/app/PhoneCam.apk`, with the
  size from a HEAD request in decimal kB/MB; "Needs Android 8 or newer", because Chrome's
  reduced user agent can't tell the version; a 404 shows "This laptop has no PhoneCam app to
  download…"). Step 2: the install steps; Chrome's APK warning wording isn't documented, so the
  text is general ("Chrome may warn that the file could be harmful: choose to download it anyway
  (for example **Download anyway**)"), then **Allow from this source** and Play Protect's
  install-anyway option, "only for PhoneCam.apk downloaded from your own laptop". Step 3: **Open
  the PhoneCam app** (tapping it also sets `phonecam.v1.useApp`) with the note that codes from
  **Pair a phone** last 3 minutes. If Chrome falls back to the page again (the app still isn't
  installed), only the hash changes: the page says "The app didn't open…". It re-renders on
  visibility changes and every 30 s (pending-code expiry). Opened without a code (from the tip)
  it explains how to pair after installing, plus the Desktop-site hint. The link helpers are a
  copy of `app.js`'s; `tests/test_phone_web.py` runs both copies with Node.js and checks that
  they agree.
- **APK route** `GET /app/PhoneCam.apk` (HEAD too, answered by aiohttp on GET routes): serves
  `config.WEB_DIR/android/PhoneCam.apk` (`build_phone_app(..., apk_path=None)` overrides it for
  tests) with `web.FileResponse`, which streams it in chunks off the event loop and supports
  `Range` (Chrome can resume a broken download). Headers: `Content-Type:
  application/vnd.android.package-archive`, `Content-Disposition: attachment;
  filename="PhoneCam.apk"`, plus the usual security headers (`Cache-Control: no-store`
  included). 404 with plain text "The PhoneCam app isn't available from this laptop." when the
  file is missing, isn't a regular file, or is larger than 64 MiB (`MAX_APK_BYTES`; logged
  once). No pairing needed, like the page itself; the peer filter applies. The `stat` runs in
  the executor. `build_exe.ps1` bundles all of `phonecam\web`, so PhoneCam.exe carries the APK.
- **Panel:** the "Connect your phone" steps add "On Android, choose **Use the PhoneCam app**
  after scanning: it keeps working while you use other apps."
- **Idle pictures** on the virtual camera use wording for both the app and the page (owner
  decision 6), e.g. "On your phone, open PhoneCam (the app or this page):".

### Pairing link and pairing

`phonecam://pair?h=<laptop IPv4>&p=<port>&c=<code>&f=<fingerprint>` (`core` `PairLink.parse`;
the link is hostile input, any web page could send it):

- At most 2048 characters, printable ASCII only. Scheme `phonecam` and host `pair` in any
  letter case, path empty or `/`, fragment ignored. Query values percent-decoded to strict
  UTF-8 (`+` stays `+`); each of `h`, `p`, `c`, `f` exactly once (a duplicate is refused,
  unknown parameters are ignored).
- `h`: a dotted-quad IPv4 address (no host names, no IPv6). `p`: decimal 1–65535, no sign, no
  leading zeros. `c`: `[A-Za-z0-9_-]{8,128}`. `f`: 43 characters of canonical base64url without
  padding decoding to 32 bytes (non-canonical spellings refused), or 64 hex digits, or 32
  colon-separated hex pairs, any case.
- The address policy is checked last, so "connect to the hotspot" is only shown for an
  otherwise good link: `h` must be allowed for the phone's current interfaces (see "Finding the
  laptop"), else "Connect the laptop to this phone's hotspot first, then scan the code again."
  Any other refusal: "This pairing link doesn't work. On the laptop, click Pair a phone and scan
  the new code."

The activity reads `intent.data` once and clears it, with the extras (Chrome may add the
fallback URL, which holds the code too). The link is never logged and never written to the
saved state (only kept in memory: if the process dies before the user confirms, they scan
again). A recreated activity (rotation, process death) or a relaunch from Recents
(`FLAG_ACTIVITY_LAUNCHED_FROM_HISTORY`, which re-delivers the original intent) never reads it
again. The check runs at least 400 ms after the activity's network callback was registered,
so mobile-data and VPN interfaces are already known. A valid link always leads to the
confirmation **Pair with this laptop?** "Pair with PhoneCam on the laptop at <h>? Continue only
if you just scanned the code in the PhoneCam window on your laptop." (interpretation i).
Nothing changes before **Pair**: no stream is touched, no permission is asked; **Cancel**
leaves everything as it was. The plan (`PairingPlan`):

| Plan | When | On **Pair** |
|---|---|---|
| `NEW_PAIRING` | no token stored | redeem the code |
| `ALREADY_PAIRED` | the link's fingerprint equals the stored pin and a token is stored | don't redeem (that would add a duplicate under Paired phones); save host, port and interface; "Already paired with <laptop>." |
| `REPLACES_CURRENT_LAPTOP` | another fingerprint | the question adds "This replaces your current laptop <name>."; stop a running session first (waits up to 3 s), redeem, and only on success replace token, host, port and pin |

Redeeming: the host is checked against the policy again (the networks may have changed), then
`POST /api/pair` over TLS pinned to `f` (`PairingClient`): JSON `{"code","name"}` (≤ 2 KiB),
no `Origin`, a `User-Agent` (below), no redirects, `retryOnConnectionFailure(false)` (the code
is single use), response bodies read up to 16 KiB. Results:

| Result | Message |
|---|---|
| 200 | "Paired with <laptop>." + "If you used the PhoneCam page in Chrome before: on the laptop, remove this phone's older entry (the one without "(app)") under Paired phones, and delete the PhoneCam home-screen icon or bookmark." + "Tap Start sending when you're ready." |
| 401 | "This code has expired or was already used. On the laptop, click **Pair a phone** and scan the new code." |
| 429 | "Too many wrong codes were tried. Wait <n>, then on the laptop click Pair a phone and scan the new code." (`retry_after` from the body, else `Retry-After`, clamped to 1–3600 s, default 60; shown in whole minutes from one minute on) |
| 403 | never assumes JSON (the peer filter answers in plain text): "The laptop refused this phone. Make sure the laptop is connected to this phone's hotspot." |
| 500 | "PhoneCam on the laptop couldn't save the pairing. …" |
| 400, other status, 200 without the fields | "The laptop gave an unexpected answer. …" |
| pin mismatch | nothing was sent: "Pairing stopped: the computer at that address isn't the laptop that showed the code (its security certificate doesn't match). …" |
| no connection | "Can't reach the laptop. …" |
| token couldn't be encrypted | "This phone couldn't store the pairing securely. …" (nothing saved) |

A new pairing stores the token (encrypted), host, port, pin, laptop name, device id, the
interface the link's host is on and whether that is a Wi-Fi client interface ("same-Wi-Fi
mode"), and resets "first stream done" and "Start sending when I open the app" to their
defaults. A pending confirmation has no expiry (interpretation s): the laptop's code expires
anyway and the 401 message explains it.

**Client identification.** The pairing `name` and `hello`'s `client.name` are
`DeviceName.forLaptop`: `Settings.Global.DEVICE_NAME` if not blank, else
"<MANUFACTURER> <MODEL>" (just the model when it already starts with the manufacturer), control
and format characters dropped, whitespace collapsed, normalised to NFC, cut to 54 code points,
then " (app)" appended, so Paired phones tells the app's entry from the browser's; "Android
phone" if nothing is usable. NFC comes before the cut because the laptop's
`sanitize_device_name` normalises to NFC and then cuts at 60: a few characters grow under NFC,
and counted before it they could push the name past 60 and let the laptop's cut eat " (app)".
`hello`'s `client.ua` and the HTTP `User-Agent` of the pairing request and the WebSocket
upgrade: `PhoneCam-Android/<versionName> (Android <release>; <model>)`, printable ASCII
(anything else becomes `?`), at most 200 characters. The upgrade carries exactly one
`Origin: https://<host>:<port>` (`https://<host>` for port 443, matching the `Host` OkHttp
sends).

### Architecture

Two Gradle modules:

- **`core`**: pure Kotlin/JVM, no Android imports; everything here is unit-tested on the JVM.
  `pairing/` (PairLink, PairingPlan, PairingClient, DeviceName), `tls/` (Fingerprint,
  PinnedTls), `net/` (Ipv4, AddressPolicy, Discovery, UnreachableKind), `protocol/` (messages,
  close codes and `CloseAction`, the JSON reader/writer), `stream/` (PhoneCamClient,
  FlowControl, AdaptiveQuality, FrameRateGovernor, BlackFrameDetector, Backoff), `control/`
  (StreamController, NotificationGate), `diag/` (Diagnostics). Test-only helpers live in the
  `testFixtures` source set (TestAddressPolicy, which also allows 127/8; ManualScheduler), so
  release code can't use them.
- **`app`**: `MainActivity` and `StreamService` (package root); `ui/` (pure models of the main
  screen and the rules behind it: MainScreen, MainViewModel, AutoStartRules, ExitRules,
  CameraPermissionRules, OemTips, SettingsChoices, UiMessage, UiText); `service/`
  (StreamNotifications, StatusText, StreamControl, MainThreadScheduler); `camera/`
  (CameraPipeline, FrameEncoder, YuvFrames, Rotations, FrameRates, CameraStates);
  `net/LocalNetworks`; `storage/` (PhoneCamStore, TokenCipher, StreamSettings).

**Manifest.** `MainActivity`: exported, `singleTop`, the launcher plus a `VIEW` / `BROWSABLE`
filter for `phonecam://pair`, no orientation lock (handles rotation and resizing, edge-to-edge
insets, predictive back with `OnBackPressedDispatcher` and
`android:enableOnBackInvokedCallback="true"`). `StreamService`: not exported,
`foregroundServiceType="camera"`. The app declares no receivers or providers (notification
actions are explicit service intents); libraries merge in only non-exported ones (CameraX's
disabled `MetadataHolderService`, androidx.startup's `InitializationProvider`). `uses-feature` `android.hardware.camera.any` required (front-only and external
cameras qualify), `android.hardware.camera` not required. `allowBackup="false"`, data
extraction rules that exclude everything from cloud backup and device transfer, and a full
backup config that excludes everything for Android 11 and older. Network security config:
cleartext off and an empty `<trust-anchors/>` set, so nothing can fall back to system CAs
(interpretation n).

**Permissions: exactly these 8** (brief 5.7): `CAMERA`, `INTERNET`, `ACCESS_NETWORK_STATE`,
`FOREGROUND_SERVICE`, `FOREGROUND_SERVICE_CAMERA`, `POST_NOTIFICATIONS`, `WAKE_LOCK`,
`REQUEST_IGNORE_BATTERY_OPTIMIZATIONS`. Libraries merge in two extras, both removed with
`tools:node="remove"` (owner decision 3): androidx.core's
`${applicationId}.DYNAMIC_RECEIVER_NOT_EXPORTED_PERMISSION` (`<permission>` and
`<uses-permission>`; only needed for `ContextCompat.registerReceiver(…, RECEIVER_NOT_EXPORTED)`
on old Android versions, and the app registers no receivers) and
`androidx.profileinstaller.ProfileInstallReceiver` (exported, guarded by `DUMP`; R8 still
optimises, only adb-driven profile installation is lost; interpretation r). So `MainActivity`
is the only exported component. `tools/check_apk.py` checks the final APK (`aapt2 dump badging`
and the manifest xmltree): package id, versionCode, versionName, minSdk and targetSdk against
`app/build.gradle.kts`; the package id, minSdk and targetSdk also against fixed values in the
tool itself (always `io.github.muzammilafroz.phonecam`, `MIN_SDK` 26, `TARGET_SDK` 36), so no
Gradle-file mistake lets a different one through; exactly these permissions, no declared
permissions, only `MainActivity` exported and `singleTop`, `StreamService` of type camera,
`allowBackup="false"`, data extraction rules and a network security config present, no
`usesCleartextTraffic`, not debuggable. Exit status 0 = passed, 1 = a check failed, 2 = could
not run; a missing Gradle file, or one that doesn't set all of `applicationId`, `versionCode`,
`versionName`, `minSdk` and `targetSdk`, is status 2 rather than skipped checks.

**Starting and stopping the service** (brief 3.2):

- `StreamService.start(context)` (`ContextCompat.startForegroundService`) is called only from
  the visible activity after a user action: **Start sending**, **Reconnect**, or "Start sending
  when I open the app" in `onResume`, always after checking `CAMERA`. A refusal
  (`ForegroundServiceStartNotAllowedException`, an `IllegalStateException`, or a
  `SecurityException`) shows "Android didn't let PhoneCam start. Tap Start sending again."
- `onStartCommand(ACTION_START)` calls `ServiceCompat.startForeground` FIRST (type `camera` on
  API 30+, 0 below), catching `SecurityException` and `IllegalStateException`. It does so even
  when `CAMERA` is missing, because a service started with `startForegroundService()` that stops
  before `startForeground()` crashes the app (interpretation q); then it stops. While a session
  runs, Start clears a pause, a camera block or "busy" and reconnects. Otherwise it loads the
  pairing, decrypts the token once (interpretation h) and begins a session.
- Any other start command without a session (a stale notification action after the process
  died, a late action) stops the service; `onStartCommand` returns `START_NOT_STICKY`, so the
  system never restarts it. Notification actions: `ACTION_PAUSE`, `ACTION_RESUME`,
  `ACTION_SWITCH_CAMERA`, `ACTION_STOP`, `ACTION_NOTIFICATION_DISMISSED` (the delete intent).
- Paused or waiting, the service never calls `stopForeground` or changes its type: "release the
  camera" only unbinds the CameraX use cases, and the running camera FGS is what lets CameraX
  reopen the camera from the background. The notification is updated with `notify(sameId)`.
- The session's end (`Effect.StopService`): discovery cancelled (its probe sockets closed),
  camera unbound, timers dropped, the "session active" flag cleared,
  `stopForeground(STOP_FOREGROUND_REMOVE)` and then the end-of-session alert (interpretation q),
  the client's sockets closed on a background thread (≤ 0.5 s grace for the laptop's close
  answer, then cancelled), then `stopSelf`. No network work outlives the service (Android 15+
  refuses it). After the user's own Stop no alert is posted.
- The activity binds with flags 0 (binding never creates the service) and rebinds after
  `onBindingDied`; it observes the process-wide `StreamService.state` LiveData, which keeps how
  the last session ended after the service is gone.
- **Wake lock:** `PARTIAL_WAKE_LOCK` for the whole session, including user-paused and busy
  (interpretation g): the busy state's 30-minute timer runs on the main thread's uptime clock,
  which stops while the CPU sleeps, so releasing the lock there would stretch the timer to hours
  of real time. It is acquired with a 10-minute timeout, renewed every 5 minutes by the
  session's 1 s tick, and released when the session ends.

**StreamController** (`core/control`): the service's logic as a pure state machine, run on the
main thread (`MainThreadScheduler`, a Handler; closed at the session's end so nothing it
scheduled can run later). The service turns CameraX, client and discovery callbacks into its
inputs (`start`, `pause`, `resume`, `stop`, `reconnect`, `onCameraCondition`,
`onCameraSwitched`, `onWelcome`, `onConnectionClosed`, `onDiscoveryResult`, `onNetworkChanged`,
`onPairingUnavailable`) and executes its effects in order (`BindCamera`, `UnbindCamera`,
`Connect`, `Disconnect`, `StartDiscovery`, `StopDiscovery`, `SendState`, `HostChanged`,
`ForgetPairing`, `ShowStatus`, `StopService`, `Log`). Every connection and scan carries an id;
events of older ones are ignored, so a 4409 aimed at an old duplicate connection never stops
the app. `state: live` is sent only while the camera is bound, open and not black; anything else
is `state: paused`, resent when the camera label changes.

| Status | Camera | Connection | Notification (5.2 wording) | Main screen (5.6 wording) |
|---|---|---|---|---|
| CONNECTING | bound during the 30 s grace (see below) | connecting, or reconnecting < 30 s | Connecting… | Connecting… |
| CAMERA_STARTING | binding | welcomed | Starting the camera… | same |
| STREAMING | bound, open | welcomed, frames flowing | Sending camera to <laptop> · N fps | Connected to <laptop> · N fps · quality N% |
| USER_PAUSED | unbound | open, `paused` sent | Paused (action Resume) | Paused |
| CAMERA_IN_USE | bound; CameraX reopens it | open, `paused` | Paused: camera in use by another app | same |
| CAMERA_RETRYING | bound | open, `paused` | Camera paused, retrying… | same |
| CAMERA_TOGGLE_OFF | bound, black frames | open, `paused` | Camera access is turned off in Quick Settings. Turn it on to keep sending video. | same |
| CAMERA_BLOCKED | unbound until Start | open, `paused` | Camera blocked: open PhoneCam and tap Start (plus the Quick Settings sentence on Android 12+ with the toggle) | same, with **Start sending** |
| DND_BLOCKED | unbound until Start | open, `paused` | Turn off Do Not Disturb, then tap Start | same, with **Start sending** |
| WAITING_FOR_LAPTOP | unbound after 30 s | reconnect backoff, discovery | Waiting for the laptop… | Laptop not reachable. PhoneCam keeps trying. + **Reconnect** |
| LAPTOP_NOT_FOUND | unbound | as above; the last scan found nothing | Can't find PhoneCam on the laptop. If you changed PhoneCam's port or reinstalled it there, pair again. | same + **Reconnect** |
| LAPTOP_QUIT | 30 s grace, then unbound | retry every 10 s | PhoneCam on the laptop was closed. Waiting for it to start again… | same + **Reconnect** |
| BUSY (4423) | unbound | closed, no automatic retry | Another phone is sending video to this laptop | same + **Reconnect** |
| REPLACED (4409), PAIR_AGAIN (4401, 4403, `revoked`, error `unauthorized`), CERT_CHANGED, CAMERA_FAILED, STOPPED | released | closed | service stopped; alert below | the ending's message |

- **Close codes** (`CloseAction.of`, in this order): certificate mismatch → CERTIFICATE_CHANGED;
  4401/4403/`revoked`/error `unauthorized` → forget the pairing, stop, "PhoneCam: pair again";
  4409/`replaced` → stop, "Another PhoneCam session took over" (Reconnect, no automatic retry);
  4423/error `busy` → BUSY: no automatic retry, stop after 30 minutes in that state;
  1001/`bye` → retry every 10 s; 4408/4400/1009/error `timeout`/`bad_hello` → log, retry with
  backoff; anything else, including network failures → backoff 1, 2, 4, 8, then 10 s.
- **Unreachable timers.** Unreachable for 30 s → unbind the camera (the FGS keeps running);
  for 30 minutes → stop, "PhoneCam stopped: laptop not found". The camera stays bound during the
  first 30 s only after a welcome, or right after Start (the "grace"); after **Reconnect** it is
  bound again only once the laptop welcomes. **Reconnect** tries the saved host at once and
  restarts the 30-minute clock.
- **Discovery triggers** (interpretation b): the first network-level failure scans at once, then
  with the discovery backoff 30 s, 1 min, 2 min, then every 5 min. A welcome timeout or an HTTP
  refusal (the pinned laptop answered at the saved address) never scans. After `bye` the first
  scan waits for the backoff (the laptop quit, it didn't move). A saved host that the policy
  refuses on the current networks counts as unreachable. A network change (below) resets the
  reconnect backoff, connects at once and rescans if the laptop is unreachable and the last scan
  is at least 10 s old. A scan that finds the pinned laptop saves the new host and interface and
  connects there.
- **Certificate change** (owner decision 5; interpretations a and f): a pin mismatch at the
  saved host starts ONE discovery scan that accepts only the pinned certificate; the old address
  isn't retried meanwhile. Found elsewhere → connect there. Not found → stop with "The laptop's
  security certificate changed. Pair again." / alert "PhoneCam: pair again". The pairing is KEPT
  (a new pairing replaces it; if the mismatch was transient, Start still works later), and the
  main screen shows the pairing steps in that state. A new certificate is never accepted
  silently.
- **End-of-session alerts** (channel "PhoneCam alerts"; tap opens the app with the reason as a
  hint only): laptop not found "PhoneCam stopped: laptop not found"; 30 minutes busy "PhoneCam
  stopped: the laptop was busy"; 4409 "Another PhoneCam session took over"; pairing gone and
  certificate change "PhoneCam: pair again"; fatal camera error "PhoneCam stopped: camera
  problem" (interpretation m). On the main screen, after laptop not found, busy or replaced the
  big button says **Reconnect** (a new session).

**Client** (`PhoneCamClient`): one connection at a time to `wss://<host>:<port>/ws`; `hello`
right on open; the WebSocket must open within 8 s and `welcome` arrive within 10 s; then a ping
every 5 s (the first right after `welcome`) and 15 s without any message from the laptop = dead
connection. OkHttp answers the laptop's WebSocket-level pings. A close is answered with 1000;
the laptop gets 2 s to answer the phone's own close frame before the socket is cancelled. The
token lives only in memory for the session and is sent only in `hello`.

**Flow control and quality.** Never more than `max_in_flight` frames unacknowledged. The
analyzer only encodes when the encoder is free and the window has room; if a slot is still
taken when a frame is ready, the client keeps only the newest frame and sends it on the next ack
unless it is older than 1 s. Frames over 4 MiB are refused (and the quality drops to the
minimum); OkHttp's outgoing queue is kept below 8 MiB. Adaptive quality as in the page: presets
Data saver 0.60 / Balanced 0.75 / Best 0.88, checked every 2 s with at least 3 acks: an
average ack time above 250 ms → −0.05 (never below 0.45), below 120 ms → +0.05 (never above
the preset); a new connection keeps the adapted value.

**Camera and encoder** (`CameraPipeline`, `FrameEncoder`):

- One `ImageAnalysis` (YUV_420_888, `STRATEGY_KEEP_ONLY_LATEST`, a `ResolutionSelector` with
  `ResolutionStrategy(Size(long, short) of the laptop's size, FALLBACK_RULE_CLOSEST_HIGHER_THEN_LOWER)`
  and the 16:9 or 4:3 aspect strategy, whichever is closer to the laptop's ratio), bound to the
  service's lifecycle through a `SessionConfig`. Frame rate (CameraX 1.7.0 deprecates
  `Camera2Interop.Extender`): a range from `CameraInfo.getSupportedFrameRateRanges(sessionConfig)`
  (`FrameRates.choose`: ranges reaching the target fps, the smallest upper bound, the widest of
  those whose lower bound is at least half the target); none suits → bind without a range; a bind
  with a range that still fails → bind once more without. Target fps = the user's choice, at most
  the laptop's `fps`. Raising the frame rate while streaming rebinds only if a faster supported
  range exists; lower rates only drop more frames. No `setOutputImageRotationEnabled`.
- The camera opens with the last welcome's format (`last_video_format`, else 1280×720 at 30)
  before the first `welcome`, and rebinds if the laptop's size or fps differs. Switch camera
  rebinds with the other selector; if the chosen camera doesn't exist the other one is used;
  none at all, or a failed bind, counts as a fatal camera error. Zoom: CameraX linear zoom 0–1
  from the main screen's slider, applied live and remembered (owner decision 2).
- Analyzer thread: luma statistics on a 32×18 grid for the black-frame detector (when
  supported); drop the frame unless the encoder is free and the client can send now; the
  `FrameRateGovernor` keeps frames on a steady schedule (half an interval of slack); YUV_420_888
  → NV21 into a reused buffer (any row and pixel stride); the `ImageProxy` is closed at once.
- Encoder thread: rotate and mirror the NV21 data, the Fill crop, `YuvImage.compressToJpeg`
  with the client's current quality, buffers reused. Every encode is timed (rotation + crop +
  JPEG); the average is logged every 10 s with `adb shell setprop log.tag.PhoneCamEncoder DEBUG`.
- **Governor:** effective fps steps down 30 → 24 → 20 → 15 → 10 when the average encode time
  (≥ 5 samples, checked every 2 s) exceeds 90 % of the frame interval, and back up after 4 s
  with the average below 60 % of the next step's interval, never above the target.
- **Rotation:** Auto (default) sets the analysis target rotation from an
  `OrientationEventListener` (the last value is kept while the phone lies flat; 15° of
  hysteresis around the 45° boundaries) and turns each frame by `ImageInfo.rotationDegrees`.
  Manual 0/90/180/270 uses target rotation 0 plus the chosen degrees. Portrait frames are sent
  as they are; the laptop adds bars.
- **Framing:** Fit sends the whole picture; Fill crops (centred, even-aligned) to the laptop's
  own width:height from `welcome`, 16:9 by default (interpretation o).
- **Front camera** unmirrored, **Flip** mirrors (as the page).
- **Preview:** the latest sent JPEG, at most every 200 ms and only while the activity shows it,
  decoded downsampled (power-of-two `inSampleSize`, RGB_565) on a background thread.
- **Camera states** (`CameraStates.conditionFor`; errors decide before the type):

  | CameraX | Condition | Result |
  |---|---|---|
  | type OPEN | OPEN | live |
  | type PENDING_OPEN (with or without error), `ERROR_CAMERA_IN_USE`, `ERROR_MAX_CAMERAS_IN_USE` | in use by another app | paused; CameraX reopens by itself |
  | `ERROR_OTHER_RECOVERABLE_ERROR` | recoverable | paused, generic "Camera paused, retrying…" (a device error, not another app) |
  | `ERROR_CAMERA_DISABLED` | disabled | unbind, "Camera blocked: open PhoneCam and tap Start" (+ the Quick Settings sentence when `supportsSensorToggle(CAMERA)`) |
  | `ERROR_DO_NOT_DISTURB_MODE_ENABLED` | Do Not Disturb | unbind, "Turn off Do Not Disturb, then tap Start" |
  | `ERROR_CAMERA_FATAL_ERROR`, `ERROR_STREAM_CONFIG`, `ERROR_CAMERA_REMOVED` | fatal | stop the service with an error alert (interpretation c) |
  | type CLOSED without error | closed | paused, "Starting the camera…" until it opens |
  | OPENING / CLOSING without error | — | ignored |

  The state a camera's LiveData already holds when observing begins (CameraX keeps one per
  camera for the whole process, e.g. "CLOSED + Do Not Disturb" from an earlier session) is
  dropped by identity, so a new binding reports only what happens to it.
- **Quick Settings camera toggle** (Android 12+, only when
  `SensorPrivacyManager.supportsSensorToggle(CAMERA)`): apps get no error, only black frames.
  `BlackFrameDetector`: mean luma ≤ 20 AND brightest sample ≤ 28 for 2 s while the camera is
  open → paused with "Camera access is turned off in Quick Settings…"; the first normal frame
  resumes. The peak check keeps a dark room or a phone lying face down from looking like the
  toggle. These thresholds are provisional, to be tuned on a real phone (interpretation d). The
  detector is reset on every bind.

**Finding the laptop** (`ProductionAddressPolicy`, `Discovery`, `LocalNetworks`):

- `LocalNetworks` lists the phone's interfaces and IPv4 addresses from `java.net.NetworkInterface`
  (the phone's own hotspot interface appears only there: it is not a `ConnectivityManager`
  network) and flags them from a network callback (widened to also see VPNs and Wi-Fi networks
  without internet, seeded with the active network): `isCellularOrVpn` for the interface of a
  network with `TRANSPORT_CELLULAR` or `TRANSPORT_VPN`, `isWifi` for a `TRANSPORT_WIFI` network
  (the phone as a Wi-Fi client; the hotspot is `isWifi = false`). Changes are reported debounced
  by 0.5 s, ignoring the first 1.5 s after registering. Turning the hotspot on or off produces no
  callback (tethering isn't a `Network`); the reconnect backoff (≤ 10 s) covers it
  (interpretation p).
- Allowed interfaces: up, not loopback, a private IPv4 (10/8, 172.16/12, 192.168/16, 100.64/10),
  a prefix of at least /8, not cellular or VPN by the flags, and no name starting with `rmnet`,
  `ccmni`, `pdp`, `ppp`, `tun`, `clat`, `v4-`, `seth_`, `sipa`, `wwan`, `ipsec`, `wg` (or
  containing `rmnet`). The carrier address is often in 10/8 or 100.64/10: scanning around it
  would probe other customers of the mobile network.
- Allowed hosts: private, inside an allowed interface's subnet, not that subnet's network or
  broadcast address, not one of the phone's own addresses, and not inside a cellular or VPN
  interface's subnet even when a wider allowed subnet also contains it. Loopback, link-local,
  multicast, reserved and public addresses are refused. The policy is injectable; the JVM tests
  use `TestAddressPolicy`, which adds 127/8.
- Scan (`Discovery.candidatesFor` + `scanGroups`): first the interface the laptop was last found
  on (unless it is now a Wi-Fi client interface and the pairing didn't come from same-Wi-Fi mode:
  on phones whose hotspot and Wi-Fi share a name such as `wlan0` the name alone would otherwise
  scan the home or café Wi-Fi), else every allowed non-Wi-Fi interface; then, only for a pairing
  made in same-Wi-Fi mode, the Wi-Fi interfaces. Per interface the /24 around the phone's own
  address, intersected with the subnet, without own addresses, network/broadcast and refused
  hosts, nearest to the last host first; at most 1024 hosts in all. Each probe: TCP connect to
  the saved port (350 ms), then a pinned TLS handshake (≤ 2 s), no HTTP request; at most 32 at
  once; Wi-Fi groups use the Wi-Fi `Network`'s socket factory, the hotspot the default factory.
  Cancelling a scan closes the probes' sockets.

**Pinned TLS** (`PinnedTls`, brief 5.8): `PinnedTrustManager` (an `X509ExtendedTrustManager`,
so Conscrypt uses it as it is) trusts exactly the certificate whose leaf DER has the pinned
SHA-256 and ignores validity dates, names and the rest of the chain (the laptop's certificate
names only `localhost`/`127.0.0.1`); it never accepts client certificates. `PinnedHostnameVerifier`
accepts any host or IP only if the session's peer certificate matches the pin (a second check
that a resumed session or another trust manager can't get around). TLS 1.3/1.2 only, HTTP/1.1,
no redirects, no cache, no cookies, `Proxy.NO_PROXY` (a Wi-Fi proxy must never see the
traffic), an IPv4-literal-only `Dns` (no lookups), no interceptors, event listeners or
authenticators, no retry on a new connection. Every socket has `TCP_NODELAY`: with Nagle on,
the last segment of each JPEG waited for the laptop's delayed ACK (+35 ms per frame on Linux
loopback; Windows' delayed-ACK timer is 200 ms), which capped the frame rate and dragged the
quality down. A pin mismatch is recognised by `PinMismatchException` in the cause chain (also
among suppressed exceptions).

**Storage** (`PhoneCamStore`, one private SharedPreferences file `phonecam`): laptop host, port,
pin (base64url), name, device id, the interface it was last found on, same-Wi-Fi flag, the
encrypted token, "first stream done", the last welcome's format, the "session active" flag, the
last stop reason, "battery prompt shown", "notification prompt shown" and the settings.
Settings defaults: back camera, rotation Auto, framing Fit, Flip off, Balanced, frame rate "Same
as the laptop", "Start sending when I open the app" unset (off until the first successful stream
since pairing, then on unless turned off), zoom 0. The token is encrypted with an AES-256-GCM
key in the Android Keystore (alias `phonecam_device_token`, non-exportable), created without
`setUserAuthenticationRequired` and without `setUnlockedDeviceRequired` (the service must decrypt
it while the phone is locked); the keystore makes a fresh random 12-byte IV per encryption, stored
with the ciphertext as base64(version 1 | IV | ciphertext + tag). Decrypted once per Start
(interpretation h): only definite failures (missing key, authentication-tag mismatch, invalidated
key, a blob that isn't ours) delete the pairing ("PhoneCam can't read its saved pairing any
more (…). Pair again.", `StartProblem.PAIRING_LOST`; the laptop isn't blamed, since it still
knows the phone); anything else (on Android 13+ also a keystore error marked transient) keeps it and shows
"PhoneCam couldn't read its saved pairing just now. Tap Start sending to try again…". **Forget
this laptop** deletes the pairing keys and the keystore key; settings stay.

**Notifications** (`StreamNotifications`): channel "Camera streaming" (`IMPORTANCE_LOW`, no
badge) for the ongoing notification: `setOngoing(true)` (the locked-phone and "Clear all"
protection only applies then), silent, `PRIORITY_LOW`, private on the lock screen with the public
version "PhoneCam is sending video", `FOREGROUND_SERVICE_IMMEDIATE`; tap opens the app; actions
**Pause**/**Resume**, **Switch camera** (only with both a back and a front camera) and **Stop**;
a delete intent. Channel "PhoneCam alerts" (`IMPORTANCE_DEFAULT`) for the end-of-session alerts
(auto-cancel). Every `PendingIntent` is explicit (our service or activity) and immutable; there
are no broadcast receivers. Updates go through `NotificationGate` (owner decision 4, "respect the
swipe"): a change of status or of the pause choice is posted at once, also after the user swiped
the notification away (Android 14+ allows that); fps-only text changes are posted at most every
3 s and never after a swipe. The activity always shows the live state. Screen and notification
wording differ on purpose (interpretation l), and no "0 fps" appears before the first ack.
Without `POST_NOTIFICATIONS` nothing is posted and the service still runs (Android's Task
Manager shows it).

**Main screen** (`MainActivity`, `MainScreen`): status line; the big **Start sending** / **Stop**
(or **Reconnect** after laptop not found, busy or replaced); **Pause**/**Resume** while
connected; a secondary **Reconnect**, **Start sending** (camera blocked, Do Not Disturb) or
**Open app settings** (camera refused for good); the preview while streaming; the pairing steps
when not paired (and after a certificate change); the zoom slider; Settings (Camera, Rotation,
Framing, Flip, Quality, Frame rate, "Start sending when I open the app", all applied live);
"Keep running in the background"; Paired laptop (name, "Address: <ip>, port <n>", the short
fingerprint `AB:CD:EF:01…12:34:56:78` to compare with the panel's footer, **Forget this
laptop**); **Copy diagnostics** and the version. `filterTouchesWhenObscured` on Start, Pause, the
secondary button and the positive buttons of the pairing confirmation and the camera
explanation.

- **Permission order:** no system prompt before the pairing confirmation. Start → a one-sentence
  explanation ("Allow the camera") → Android's `CAMERA` prompt, at every Start where it isn't
  granted ("Only this time" lasts only until the FGS stops). A refusal counts as "for good" (then
  "PhoneCam needs the camera. Android won't ask again…" with **Open app settings**) only by
  comparing `shouldShowRequestPermissionRationale` before and after the request: a dismissed
  first prompt isn't "for good" (interpretation k). Then, on Android 13+, "Allow notifications"
  → Android's prompt, at most once ever (interpretation j); afterwards the Keep running card
  offers **Notification settings**. PhoneCam starts whatever the notification answer is.
  Permissions are re-read in `onResume`.
- **Battery:** right after the first successful stream, once, "Keep PhoneCam running" →
  **Continue** → `ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS`, falling back to
  `ACTION_IGNORE_BATTERY_OPTIMIZATION_SETTINGS`, then the app's details page. Google Play's
  policy restricts this request to some app types; it isn't enforced for a sideloaded APK, and a
  camera that must keep streaming with the screen off is the case the exemption exists for.
  Re-check this if the app ever goes to Play. The card's **Allow background activity** and **Tips
  for your phone** appear only after the first successful stream too.
- **Keep PhoneCam running screen:** notification and battery status, tips for the maker from
  `Build.MANUFACTURER` (then `Build.BRAND`): vivo/iQOO, Xiaomi/Redmi/POCO, OPPO, realme, OnePlus,
  Huawei/Honor, Samsung (a fallback "if PhoneCam still stops…", since One UI 6+ honours FGS for
  apps targeting Android 14+), others; careful "look for similar words" wording; **Open
  PhoneCam's app settings**.
- **Auto-start** (owner decision 7): "Start sending when I open the app" fires on any return to
  PhoneCam the user makes (launch, back from Home or Recents, also when the phone killed the
  process meanwhile and the activity comes back from its saved state), never after a rotation, a
  pairing link, an alert tap, the screen turning on, or coming back from a settings page PhoneCam
  opened. Not while a session runs, a pairing is pending, or the app isn't paired. The rule for a
  new or recreated activity is `ui/AutoStartRules` (unit-tested); `onRestart` covers a live
  activity, and a link or alert arriving through `onNewIntent` blocks the auto-start. A
  recreated activity (after the phone killed the process, or from Recents) gets the intent that
  first created its task again, which may be an old pairing link or alert tap: that replayed
  intent neither runs (the link is never read again) nor blocks the auto-start. Opening
  PhoneCam from Recents counts, and an activity restored from saved state goes by how the user
  left.
- **How the last session ended** (checked when the view model is created): the "session active"
  flag set with no session running means the process was killed during a session. On API 30+
  the newest `ApplicationExitInfo` decides: `REASON_PACKAGE_UPDATED` (API 34+) → "PhoneCam was
  updated, which stopped the video." (owner decision 8); `REASON_USER_REQUESTED` → "PhoneCam was
  stopped (from Active apps, Recents or Force stop). Tap Start sending to continue.", except on
  API 30–33 when its timestamp is not after `PackageInfo.lastUpdateTime` (then it was the
  update); anything else, and every case on API 26–29 → "PhoneCam was stopped by the phone while
  it was sending video…" with **Keep PhoneCam running**.
- **Copy diagnostics** (`Diagnostics.build`, users may paste it into public issues): app
  version, protocol version, Android release and API level, model, state, last stop reason, last
  close code, encode time, effective and target fps, frames accepted per second, ack latency,
  JPEG quality and the numeric last exit reason (never `getDescription()`). It has no parameter
  for the token, the code, names, addresses or the fingerprint.

### Deliberate differences from `app.js`

| Topic | Phone page (`app.js`) | Android app |
|---|---|---|
| Background | camera off and no reconnect while hidden | camera FGS: streams and reconnects in the background until Stop |
| Laptop identity | the browser's certificate exception (warning about weekly, per address) | pins the SHA-256 from the QR; never a warning; a mismatch → one pinned scan, then "certificate changed" |
| New laptop address | pair again | finds the laptop by its pinned certificate (discovery) |
| Pairing | redeems the code at once | asks for confirmation for every valid link; doesn't redeem for the laptop it already has |
| Auto-start | "Auto-start camera when this page opens", on by default | "Start sending when I open the app", off until the first successful stream after pairing, then on |
| Framing | blur / bars / fill on a W×H canvas | Fit / Fill (crop to the laptop's width:height); frames are the camera's size, not scaled to W×H |
| Rotation | 0 by default, **Rotate** button | Auto by default (follows the phone), or 0/90/180/270 |
| Frame rate | user's choice; higher choices disabled; "Picture choppy?" hint | user's choice capped at the laptop's; the governor lowers the rate by itself when encoding is slow |
| Pending frame | skips a frame while the window is full | keeps the newest frame and sends it on the next ack (≤ 1 s old) |
| Busy (4423) | no automatic retry | no automatic retry, and the service stops after 30 minutes |
| Camera problems | `getUserMedia` errors | CameraX states, black-frame detection for the Quick Settings toggle, Do Not Disturb |
| After 3 failed reconnects | suggests reloading | no such hint (no certificate exception can expire) |
| Screen | Dim screen, keep screen awake | not needed (screen may lock); partial wake lock |
| Status line | fps | fps and quality; notification wording differs (interpretation l) |
| Name on the laptop | the model the browser reports, else "Phone" | "<device name> (app)" |

The same as the page: the close-code rules otherwise, the backoff (1, 2, 4, 8, 10 s; 10 s after
`bye`), connect 8 s and welcome 10 s timeouts, ping every 5 s and 15 s silence, the adaptive
quality rules, releasing the camera after 30 s without the laptop, the front camera unmirrored
with a Flip setting, frame rate "Same as the laptop" by default, and the Zoom control.

### Interpretations and owner decisions (as built)

Decisions taken where the brief left room or the platform differed (the letters are referred to
above):

- (a) Certificate mismatch → one pinned-only discovery scan, then CERT_CHANGED (owner decision 5).
- (b) The first network failure scans at once, then 30 s / 1 min / 2 min / 5 min; a welcome
  timeout or an HTTP refusal never scans.
- (c) Fatal camera errors stop the service with an error alert.
- (d) Black-frame thresholds (mean ≤ 20, peak ≤ 28, 2 s) are provisional, to be tuned on a real
  phone.
- (e) The virtual camera's idle pictures use neutral app/page wording (owner decision 6).
- (f) After a certificate change the stored pairing is kept; the screen shows the pairing steps.
- (g) The wake lock is held for the whole session, including user-paused and busy.
- (h) The token is decrypted once per Start; only definite keystore failures delete the pairing.
- (i) The pairing confirmation is shown for every valid link, including "already paired" ones, so
  a web page can't silently change the stored address.
- (j) The notification permission is asked at most once; afterwards the Keep running card offers
  the notification settings.
- (k) A dismissed first camera prompt isn't "permanently denied" (rationale before/after rule).
- (l) Screen wording follows 5.6, notification wording 5.2; no "0 fps" before the first ack.
- (m) Alert wording the brief doesn't give: "PhoneCam stopped: the laptop was busy", "PhoneCam:
  pair again" (certificate change), "PhoneCam stopped: camera problem".
- (n) Network security config: cleartext off and an empty trust-anchors set.
- (o) Fill crops to the laptop's own width:height from `welcome` (default 16:9).
- (p) Hotspot on/off produces no network callback; the reconnect backoff (≤ 10 s) covers it.
- (q) At a clean end, `stopForeground(REMOVE)` runs before the alert is posted; with `CAMERA`
  missing at `ACTION_START`, `startForeground` still runs first, then the service stops.
- (r) `ProfileInstallReceiver` removed (owner decision 3).
- (s) No expiry on a pending pairing confirmation.
- (t) The e2e `wire_fps` is the throughput of pre-encoded frames with no 30 fps cap, not the
  app's frame rate; the phone's real fps and encode time need a phone.
- (u) `:core:e2eTest` always reruns (the Python server is outside Gradle's inputs).
- (v) `tools/make_launcher_icon.py` rebuilds the adaptive icon from `web/phone/icon-512.png`.
- Owner decisions: 1 signing by `build_apk.sh` with apksigner only (keys from four environment
  secrets, never in Gradle); 2 zoom slider; 3 remove both merged-manifest extras; 4 respect the
  notification swipe; 5 certificate mismatch "scan once, then stop"; 6 neutral idle pictures;
  7 auto-start on any return the user makes; 8 the "updated" message. compileSdk 37 / targetSdk
  36 / minSdk 26; Views, no Compose, no Material Components, no Robolectric; English only.

### Platform notes (checked December 2026)

Rules checked on developer.android.com that turned out different from, or sharper than, the
brief:

- CameraX 1.7.0 deprecates `Camera2Interop.Extender`: frame rates go through
  `SessionConfig.setFrameRateRange` with a supported range (an unsupported one throws at bind);
  don't bind loose use cases and a `SessionConfig` to the same lifecycle owner.
- `FOREGROUND_SERVICE_TYPE_CAMERA` exists only from API 30: pass 0 below.
- The `startForeground` deadline is "a few seconds": call it first. With battery optimisation
  turned off, a background start gets past `ForegroundServiceStartNotAllowedException` and then
  fails with `SecurityException`: "background activity allowed" never means "camera allowed".
- `START_NOT_STICKY` never restarts with a null intent; only pending start intents arrive in a
  fresh instance, which continues only for the explicit user start.
- FGS notifications are dismissible from Android 13; the locked-phone / "Clear all" protection of
  Android 14 applies only with `setOngoing(true)`. `notify(sameId)` re-posts a dismissed
  notification, which led to owner decision 4.
- `REASON_USER_REQUESTED` (API 30) also covers Settings > Force stop and removing the app from
  Recents; updates have `REASON_PACKAGE_UPDATED` from API 34, and on API 30–33 show up as
  `REASON_USER_REQUESTED` no newer than `lastUpdateTime`.
- `PENDING_OPEN` is a state type (possibly without an error); `ERROR_OTHER_RECOVERABLE_ERROR` is a
  device error, not another app; `ERROR_DO_NOT_DISTURB_MODE_ENABLED` (some Android 9 devices) was
  missing from the brief. No page documents how the Quick Settings toggle shows up at the error
  level (not verified), hence the toggle hint in the "Camera blocked" message as well.
- "Only this time" camera access lasts until the FGS stops: check `CAMERA` at every Start.
- Android 15+: network requests outside a valid process lifecycle throw: all networking runs
  while the FGS runs or the activity is visible, and is cancelled before `stopSelf`.
- Doze: the docs list network as restricted during Doze (light Doze too: screen off, on
  battery) without an FGS exception; only the battery-optimisation exemption is documented to
  keep network and wake locks in Doze. Hence the battery dialog, and the unplugged screen-off
  test in the phone checklist.
- Orientation and resizability locks are already ignored on large screens (smallest width
  ≥ 600 dp) at targetSdk 36 on Android 16+; edge-to-edge and predictive back apply at 35/36.
- Chrome's APK download warning wording isn't documented: the guide says "choose to download it
  anyway (for example **Download anyway**)".
- Samsung: One UI 6+ honours foreground services of apps targeting Android 14+, so its tip is a
  fallback.
- Developer verification: enforcement began on 30 September 2026 in Brazil, Indonesia, Singapore
  and Thailand, only for installs from seven participating app stores; direct installs like
  PhoneCam's aren't covered until the global rollout announced for 2027 (certified Android 8+
  devices). Registration needs the package name and the signing certificate's SHA-256, and
  holding the key; a free limited-distribution account covers a small number of devices (50 when
  checked, each accepting an invitation). See `source/android/README.md`.
- Android 17 QPR2 (API 37.2) reports `REASON_MEMORY_LIMITER` (17) for its new memory limits;
  Android 17.0 and QPR1 (API 37.0 and 37.1) report `REASON_OTHER` and put
  "MemoryLimiter:AnonSwap" in `getDescription()`, which the app never reads. Either way a
  session cut short like this shows "stopped by the phone", and the diagnostics carry only the
  numeric exit reason.

### Raising targetSdk to 37

v1 targets 36 on purpose (lint's `OldTargetApi` is disabled in `app/build.gradle.kts`). Targeting
37 (Android 17) needs:

- **The target number, in three places:** `targetSdk` in `app/build.gradle.kts`; `TARGET_SDK`
  in `tools/check_apk.py`, which checks minSdk 26 and targetSdk 36 as fixed values as well as
  against the Gradle file (so changing only the Gradle file fails `build_apk.sh` and
  `tests/test_android_apk.py`); and `tests/test_android_check_apk.py`: the 36s in its Gradle,
  badging and xmltree fixtures and in its bad-badging case that changes 36 to 37, and
  `test_min_and_target_sdk_are_fixed_whatever_the_gradle_file_says`, which must then try a
  level other than 37.
- **Local network protection.** At target 37, TCP connections to the local network need the
  runtime permission `ACCESS_LOCAL_NETWORK` ("Nearby devices" group); without it they just time
  out (at 36, `INTERNET` implies local network access and the docs say not to declare it). So:
  add it to the manifest and to `EXPECTED_PERMISSIONS` in `tools/check_apk.py` (the badging
  check `build_apk.sh` and `tests/test_android_apk.py` run; the badging fixture of
  `tests/test_android_check_apk.py` follows that set, but its bad-badging case that adds
  `ACCESS_LOCAL_NETWORK` then needs another permission); request it with a one-line
  explanation before `POST /api/pair` and before any other LAN traffic (discovery, every
  reconnect), re-check it at every service start (revocation silently blocks traffic); handle
  denial and revocation with "Allow Nearby devices" and a settings button instead of "Laptop not
  reachable" (check `checkSelfPermission` instead of reading meaning into a timeout). Android 17
  defines the local network by interface type (broadcast-capable Wi-Fi or Ethernet; not
  cellular, not VPN), not by address ranges, and the docs don't say whether the phone's own
  hotspot (tethering) interface counts: test the hotspot case on a real Android 17 phone before
  raising the target. The app's address policy keeps its own ranges, which aren't the
  platform's definition. (An `NsdManager` system picker would avoid the permission, but only if
  the laptop advertised itself over mDNS, which it doesn't.)
- **Certificate transparency** is on by default at 37 (opt-in on Android 16 at 36). The docs
  don't address an app-supplied trust manager: add `<certificateTransparency enabled="false"/>`
  to `base-config` (harmless: the app only talks to the pinned laptop), or test with the custom
  trust manager. ECH also turns on at 37; it has no effect on IP-address connections.
- **Orientation locks:** already ignored on large screens at 36 on Android 16+; at 37 the
  temporary opt-out disappears. The app has no lock and doesn't use the opt-out.
- **IntentSender background-activity-launch hardening:** check the notification
  `PendingIntent`s (explicit and immutable today; none uses
  `MODE_BACKGROUND_ACTIVITY_START_ALLOWED`).
- Remove the lint `OldTargetApi` exception. Play Protect also warns about apps targeting more than
  two versions below the latest, so keep the target current in later releases.

### Build and signing

`source/android/build_apk.sh` (bash; any failure stops it; details in `source/android/README.md`):

1. `:core:test`.
2. `:core:e2eTest` (needs `PHONECAM_PYTHON` with the laptop app's requirements;
   `PHONECAM_SKIP_E2E=1` skips it, loudly).
3. `:app:testReleaseUnitTest`.
4. `:app:lintRelease` (errors fail).
5. `:app:assembleRelease` (R8), then a `zipalign` check for 16 KB page alignment.
6. Sign with apksigner, v2 + v3 only (v1 JAR signatures are never checked on Android 8+; no v4
   file). The permanent key comes from `PHONECAM_KEYSTORE_B64`, `PHONECAM_KEYSTORE_PASSWORD`,
   `PHONECAM_KEY_ALIAS` and `PHONECAM_KEY_PASSWORD` (passwords passed as `env:NAME`, never on a
   command line; shell tracing off). When none is set, a throwaway key made by
   `tools/make_release_key.py` in a temporary folder outside the repository, deleted at exit and
   announced loudly; only some set is an error.
7. `apksigner verify --print-certs`: exactly one signer, a v2 signature, and one certificate
   SHA-256 across the schemes (read from either output format, "Signer #1 …" or
   "V3.0 Signer: …").
8. `tools/check_apk.py` (see "Permissions").
9. Copy to `source/phonecam/web/android/PhoneCam.apk` (fails if git would ignore it), print the
   size (warning above 5 MB) and the signing certificate's SHA-256, and repeat the throwaway
   warning.

`tools/make_release_key.py` (Python + `cryptography`, so it runs on the laptop): RSA 4096 in a
PKCS#12 keystore (PBES2/AES-256, HMAC-SHA256), subject `CN=PhoneCam`, valid about 27 years,
alias `phonecam`, one password for store and key. It writes outside any git checkout (default
`~/PhoneCam-signing`), refuses to overwrite an existing key, and prints the four values and the
certificate SHA-256 (with `--no-print-secrets` they stay in its secrets file).

The first committed APK (1.0.0) is signed with a throwaway key: a later build signed with the
permanent key installs only after the throwaway build is uninstalled, and the throwaway build
can't be registered for developer verification.

## Testing

All commands run in `source\` (set `PYTHONDONTWRITEBYTECODE=1` and add `-p no:cacheprovider` to
keep the folder clean).

- `python -m pytest -q` (config in `pytest.ini`): unit/component tests for every module. The
  vcam queue tests use the real `OBSVirtualCamVideo` name and skip if something holds it.
  `tests/test_scripts.py` parses both .ps1 files, checks they are ASCII, and runs the
  hash-pinned elevation stub non-elevated (exit code passed through, tampered file → 97).
  `tests/test_build.py` parses build_exe.ps1 and checks its PyInstaller arguments; in-app
  setup/uninstall tests mock elevation, registry and shortcuts (a `no_real_changes` fixture
  fails any real attempt). The jpeg_to_nv12 benchmark asserts the best 720p conversion fits
  one 30-fps frame interval (33.3 ms) and costs < 3.5x a plain Pillow decode of the same JPEG
  measured alongside (about 2x normally; a busy laptop slows both alike).
- `python PhoneCam.pyw --selftest --port 18443 --host 127.0.0.1` (with `PHONECAM_DATA_DIR` set to
  a temp folder): starts everything for 3 s without tray or window and prints a JSON status
  (exit 0 = OK). Same for `..\PhoneCam.exe --selftest --selftest-out r.json ...`.
- `python tests\e2e_phone_sim.py`: starts the real app (`--minimized --no-tray --port 18443
  --host 127.0.0.1 --detached`, temp data folder; `PHONECAM_E2E_EXE=..\PhoneCam.exe` runs the
  exe and also checks that its `_MEI` folder is removed), logs in to the panel, pairs and
  streams like a phone over wss, and checks the panel state, preview, the shared-memory picture
  and frame rate, pause,
  disconnect, quit while streaming, and the queue's final STOPPING state. With
  `PHONECAM_DSHOW_TEST=1` it also reads the OBS Virtual Camera through DirectShow (OpenCV),
  finding its index by name so the built-in webcam is not opened.
- Laptop-side tests for the Android app (in the pytest run above): `tests/test_panel_server.py`
  (the QR URL with and without a 32-byte fingerprint), `tests/test_phone_server.py` (the APK
  route: 200 with its headers, HEAD, 404), `tests/test_phone_web.py` (CSP rules of the new
  pages, `package=` equals `applicationId`, the link helpers of `app.js` and `app-install.js`
  run with Node.js and compared, and simulated page flows; the Node.js parts skip without Node),
  `tests/test_android_server_harness.py` (the harness below), `tests/test_android_apk.py`
  (the committed `PhoneCam.apk`: a real APK of a sane size without v1 signature files, then
  `tools/check_apk.py` and `apksigner verify`, which skip where the Android build tools aren't
  installed, e.g. on the laptop), and `tests/test_android_check_apk.py` (`tools/check_apk.py`
  itself with `aapt2` faked, so it runs without the Android SDK: a good APK passes, bad badging
  or manifest values fail, a missing Gradle file or key is status 2, minSdk and targetSdk are
  fixed whatever the Gradle file says, and the real `app/build.gradle.kts` sets all five
  values).

**Android app** (in `source/android`, Linux; JDK 17+, Android SDK with platform 37; see
`source/android/README.md`):

- `./gradlew :core:test`: core's JVM unit tests (pairing-link parsing and every rejection,
  fingerprint formats, the address policy (production refuses loopback, public, cellular/VPN;
  the test policy allows 127/8), discovery candidates, the close-code table including stale
  connections, backoff, flow control, adaptive quality, the fps governor, the black-frame
  detector, the notification gate, the controller's state machine, the pinned trust manager and
  hostname verifier against local TLS servers, JSON, diagnostics, the device name and user
  agent, including NFC before the cut).
- `PHONECAM_PYTHON=<python with requirements.txt> ./gradlew :core:e2eTest`: core's pairing
  client, WebSocket client, discovery and `StreamController` against the REAL phone server.
  `tests/android_server_harness.py` runs `build_phone_app` with the real `DeviceStore`,
  `PairingManager`, `ensure_certificate`, `PeerFilter` and `frames.jpeg_to_nv12` on loopback
  over TLS (only the virtual camera is left out), prints a `ready` line (port, code,
  fingerprint) and takes JSON commands on stdin (`new_code`, `revoke`, `devices`, `state`,
  `quit`, `restart`, `exit`); it can bind to 127.0.0.2, which isn't in the certificate, to
  prove the pinned hostname verifier. Cases: pair, connect and stream 150 synthetic 1280×720
  JPEGs with every ack and the in-flight limit checked; ping/pong and live/paused state; a wrong
  fingerprint refused before anything is sent; expired and wrong codes (401, then 429); the
  Origin on port 443; 127.0.0.2; revoke → 4403 → the pairing forgotten; the same token twice →
  4409; a stale connection's 4409 ignored; a second device while the first is paused or idle →
  4409, while it streams → 4423 without automatic retry; quit → 1001 → retries every 10 s and
  reconnects after a restart; discovery finds the server when the saved host is wrong
  (candidates 127.0.0.1–20); a different certificate at the saved host → one scan, then stop;
  `hello` carries the client name and user agent. It prints one `E2E-METRICS` line (also in
  `core/build/e2e/E2E-METRICS.txt`; harness logs in `core/build/e2e/logs`): `wire_fps` is transport
  throughput of pre-encoded frames without a 30 fps cap, not the app's frame rate
  (interpretation t). It always reruns (interpretation u), runs after `:core:test` when both
  are asked for, and `PHONECAM_SKIP_E2E=1` skips it.
- `./gradlew :app:testReleaseUnitTest`: the app's JVM tests of its pure parts (camera states,
  frame-rate ranges, rotations, YUV conversion and the Fill crop, status texts, settings codec,
  token blob and keystore-error rules, auto-start, camera-permission and exit rules, the main
  screen model, OEM tips, settings choices, messages). No Robolectric, no instrumented tests (no
  emulator).
- `./gradlew :app:lintRelease` (errors fail the build), `./gradlew :app:assembleRelease`, then
  `python3 tools/check_apk.py app/build/outputs/apk/release/app-release-unsigned.apk`.
- `./build_apk.sh`: all of the above, then signing, `apksigner verify` and the copy to
  `phonecam/web/android/PhoneCam.apk` (see "Build and signing").
- Not testable in the cloud: anything on a real phone (camera, background streaming, Doze,
  OEM battery managers, the install flow); see the manual checklist in
  `source/android/README.md`.
