# PhoneCam — design contract

PhoneCam turns a phone's camera into a webcam for this Windows 11 laptop. The laptop
is connected to the phone's own Wi-Fi hotspot (phone = gateway, laptop = DHCP client).
No app is installed on the phone: the phone opens a web page served by the laptop.

It ships as one program, `PhoneCam.exe` (PyInstaller, one file, no console), plus its code:

```
<folder>\PhoneCam.exe     the app (built from source\ by source\build_exe.ps1)
<folder>\README.md        user guide
<folder>\source\          phonecam\ (the package), tests\, PhoneCam.pyw (launcher and the
                          exe's entry point), DESIGN.md, build_exe.ps1, requirements.txt,
                          pytest.ini, and the run-from-source route: Setup.cmd/setup.ps1,
                          Uninstall.cmd/uninstall.ps1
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
  subnet, so the laptop IP can change after the phone reboots → phone must re-scan the QR code
  then.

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
  (reject anything with `/`, `\\`, `..`; correct content types: .js `text/javascript`, .css, .png,
  .svg, .webmanifest `application/manifest+json`); `GET /manifest.webmanifest` alias.
- `GET /api/info` → `{"app":"PhoneCam","version":…}` (no laptop name: it needs no login).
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
  `"app": {"version","hostname"}`, `"pairing": {"url": "https://<primary ip>:<port>/#pair=<code>" | null,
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
`icon-192.png`, `icon-512.png`. `phonecam/web/panel/`: `index.html`, `panel.js`, `panel.css`.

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
- Camera streams only while the PhoneCam page is open and visible on the phone; switching apps or
  locking the phone releases the camera, so the phone works normally the rest of the time.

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
