"""The control panel: a small web app served only on 127.0.0.1.

Who can use it: only this laptop's user. Defences, in order:

1. It is bound to 127.0.0.1 and requests from other addresses are refused.
2. The Host header must be ``127.0.0.1:<port>`` or ``localhost:<port>``, so a web
   page using DNS rebinding can't talk to it.
3. Every request needs the ``phonecam_panel`` cookie, which is only handed out
   by ``GET /?k=<secret>``; the secret is in the URL the app opens itself.
4. POSTs also need an ``X-PhoneCam: 1`` header (a cross-site form can't add it),
   and the cookie is ``SameSite=Strict``.

``/api/state`` must answer in well under 50 ms, so slow Windows lookups
(firewall, cameras, Wi-Fi name, ...) are cached and refreshed in background
threads; the handler only ever reads the caches.

One-click setup (``POST /api/setup``) and uninstall (``POST /api/uninstall``) are
here too: setup runs ``system.run_setup`` (one UAC prompt) and then tells the app
(``SetupHooks``) so a phone server that waited for setup starts listening.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import ipaddress
import logging
import re
import threading
import time
from dataclasses import dataclass
from functools import lru_cache
from typing import TYPE_CHECKING, Any, Awaitable, Callable

from aiohttp import web

from . import __version__, runtime, system
from .config import WEB_DIR, Config, load_config, save_config
from .state import AppState

if TYPE_CHECKING:  # only for type hints; these modules are imported lazily at runtime
    from .phone_server import PhoneHub
    from .security import CertInfo, DeviceStore, PairingManager

log = logging.getLogger(__name__)

PANEL_DIR = WEB_DIR / "panel"
COOKIE_NAME = "phonecam_panel"
CSRF_HEADER = "X-PhoneCam"
DEFAULT_VCAM_NAME = "OBS Virtual Camera"
# Codes made with "Pair a phone" are short-lived; the first code (no phone paired
# yet) keeps the PairingManager's default lifetime.
PANEL_CODE_TTL_S = 180


class CameraControl:
    """What the tray needs from the panel's camera logic (``app[CAMERA_CONTROL]``).

    ``is_default()`` is cheap (cached device list). ``set_default(on, confirm)`` is a
    coroutine for the panel's event loop; it takes the same lock as the panel's
    settings, may show a UAC prompt and returns (ok, message).
    """

    def __init__(self, is_default: Callable[[], bool],
                 set_default: Callable[[bool, bool], Awaitable[tuple[bool, str]]],
                 busy: Callable[[], bool]) -> None:
        self.is_default = is_default
        self.set_default = set_default
        self.busy = busy


CAMERA_CONTROL = web.AppKey("camera_control", CameraControl)


async def _no_hook() -> tuple[bool, str]:
    return True, ""


def _never() -> bool:
    return False


def _no_args() -> list[str]:
    return []


@dataclass
class SetupHooks:
    """How the panel talks to the app about first-run setup.

    ``checking()``: cheap, is the start-up firewall check still running?
    ``gated()``: cheap, is the phone server waiting for setup? ``on_setup_ok()``:
    coroutine run after setup succeeded (starts the phone server if it waited).
    ``start_anyway()``: coroutine for "Start without it" (listen without setup).
    Both return (ok, message). ``child_args()``: extra command-line flags for the
    PhoneCam.exe --uninstall that the panel starts (see PhoneCamApp.child_args).
    """
    gated: Callable[[], bool] = _never
    checking: Callable[[], bool] = _never
    on_setup_ok: Callable[[], Awaitable[tuple[bool, str]]] = _no_hook
    start_anyway: Callable[[], Awaitable[tuple[bool, str]]] = _no_hook
    child_args: Callable[[], list[str]] = _no_args


SETUP_HOOKS = web.AppKey("setup_hooks", SetupHooks)

_SETUP_CMD_TEXT = re.compile(r"double-click Setup\.cmd in (?:the PhoneCam folder|PhoneCam's "
                             r"source folder) again", re.IGNORECASE)


def frozen_wording(text: Any) -> Any:
    """PhoneCam.exe has no Setup.cmd: point at what replaces it."""
    if not isinstance(text, str) or not runtime.is_frozen():
        return text
    if "OBS" in text and "install" in text.lower():
        # Nothing to run after installing OBS: PhoneCam retries by itself.
        return _SETUP_CMD_TEXT.sub("PhoneCam will start using it by itself", text)
    return _SETUP_CMD_TEXT.sub("click Finish setup in the PhoneCam window", text)

_STATIC_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
_CONTENT_TYPES = {
    ".html": "text/html", ".js": "text/javascript", ".css": "text/css",
    ".svg": "image/svg+xml", ".png": "image/png", ".ico": "image/x-icon",
    ".json": "application/json", ".webmanifest": "application/manifest+json",
}
_TEXT_TYPES = {".html", ".js", ".css", ".svg", ".json", ".webmanifest"}

SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data: blob:; "
        "connect-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'none'; "
        "form-action 'none'"),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "Cache-Control": "no-store",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-origin",
}

_FORBIDDEN_HTML = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>PhoneCam</title></head>
<body>
<h1>Open PhoneCam from its tray icon</h1>
<p>This page only works when PhoneCam opens it. Start PhoneCam again from the Start menu,
or click its camera icon near the clock (behind the ^ arrow if it is hidden) and choose
<b>Open PhoneCam</b>.</p>
</body></html>
"""


# --------------------------------------------------------------------------- background lookups

class BackgroundValue:
    """A value produced by a slow function, refreshed in a background thread.

    ``get()`` never blocks: it returns the last known value (or ``default``) and,
    if that is older than ``ttl`` seconds, starts one refresh thread.
    """

    def __init__(self, name: str, fn: Callable[[], Any], ttl: float, default: Any) -> None:
        self.name = name
        self._fn = fn
        self.ttl = ttl
        self._lock = threading.Lock()
        self._value = default
        self._at = 0.0          # monotonic time of the last successful refresh (0 = never)
        self._busy = False

    def get(self) -> Any:
        with self._lock:
            value = self._value
            stale = not self._at or time.monotonic() - self._at >= self.ttl
            if stale and not self._busy:
                self._busy = True
                try:
                    threading.Thread(target=self._refresh, name=f"panel-{self.name}",
                                     daemon=True).start()
                except RuntimeError:
                    self._busy = False
        return value

    @property
    def known(self) -> bool:
        with self._lock:
            return bool(self._at)

    def refresh_now(self) -> Any:
        """Blocking refresh (call from a worker thread)."""
        with self._lock:
            self._busy = True
        self._refresh()
        with self._lock:
            return self._value

    def set(self, value: Any) -> None:
        with self._lock:
            self._value, self._at = value, time.monotonic()

    def invalidate(self) -> None:
        with self._lock:
            self._at = 0.0

    def _refresh(self) -> None:
        try:
            value = self._fn()
        except Exception:
            log.exception("Background lookup %r failed", self.name)
            with self._lock:
                self._busy = False
                self._at = time.monotonic()   # keep the old value; retry after ttl
            return
        with self._lock:
            self._value, self._at, self._busy = value, time.monotonic(), False


def _lookup_network() -> dict:
    """Primary IPv4 (the one phones should use) and all local private IPv4s."""
    primary: str | None = None
    all_ips: list[str] = []
    try:
        from . import security
        primary = security.primary_ipv4()
        all_ips = [str(item["ip"]) for item in security.list_local_ipv4() if item.get("ip")]
    except Exception as exc:
        log.warning("Could not look up local addresses: %s", exc)
    if primary and primary not in all_ips:
        all_ips.insert(0, primary)
    elif primary:
        all_ips.remove(primary)
        all_ips.insert(0, primary)
    return {"ip": primary, "all_ips": all_ips}


def _lookup_virtual_camera_name() -> str:
    try:
        from .vcam import virtual_camera_name
        return virtual_camera_name() or DEFAULT_VCAM_NAME
    except Exception as exc:
        log.debug("Virtual camera name lookup failed: %s", exc)
        return DEFAULT_VCAM_NAME


_FINGERPRINT_HEX = re.compile(r"[0-9A-Fa-f]{64}")


def fingerprint_for_qr(fingerprint: Any) -> str | None:
    """The certificate fingerprint as it goes into the pairing QR code (``&fp=``).

    ``fingerprint`` is ``CertInfo.fingerprint``, the SHA-256 of the certificate as
    "AB:CD:…" hex pairs. Returns its 32 bytes as base64url without "=" padding
    (43 characters), so the Android app can pin the laptop's certificate from its
    first connection on. Returns None for anything that isn't exactly 32 bytes of
    hex (the tests' fake certificates have short fingerprints): the QR code then
    simply carries no fingerprint and the browser page works as before.
    """
    if not isinstance(fingerprint, str):
        return None
    digits = fingerprint.replace(":", "")
    if not _FINGERPRINT_HEX.fullmatch(digits):
        return None
    return base64.urlsafe_b64encode(bytes.fromhex(digits)).rstrip(b"=").decode("ascii")


@lru_cache(maxsize=8)
def qr_svg(text: str) -> str:
    """QR code as an SVG path image: black on white, 2-module border."""
    import qrcode
    import qrcode.image.svg as qrsvg

    factory = getattr(qrsvg, "SvgPathFillImage", qrsvg.SvgPathImage)   # SvgPathImage + white background
    qr = qrcode.QRCode(border=2, error_correction=qrcode.constants.ERROR_CORRECT_M,
                       image_factory=factory)
    qr.add_data(text)
    qr.make(fit=True)
    svg = qr.make_image().to_string(encoding="unicode")
    return svg if isinstance(svg, str) else svg.decode("utf-8")


async def run_in_daemon_thread(fn: Callable[..., Any], *args: Any) -> Any:
    """Like asyncio.to_thread, but in a daemon thread.

    Used for calls that can block for minutes (a UAC prompt nobody answers): a
    default-executor thread would make quitting PhoneCam wait for it.
    """
    loop = asyncio.get_running_loop()
    future: asyncio.Future = loop.create_future()

    def deliver(ok: bool, value: Any) -> None:
        if future.done():
            return
        if ok:
            future.set_result(value)
        else:
            future.set_exception(value)

    def worker() -> None:
        try:
            result: tuple[bool, Any] = (True, fn(*args))
        except BaseException as exc:  # handed to the awaiting coroutine
            result = (False, exc)
        try:
            loop.call_soon_threadsafe(deliver, *result)
        except RuntimeError:
            pass   # loop already closed (app quitting)

    threading.Thread(target=worker, name=f"panel-{getattr(fn, '__name__', 'task')}",
                     daemon=True).start()
    return await future


# --------------------------------------------------------------------------- app

def build_panel_app(*, state: AppState, cfg: Config, devices: "DeviceStore",
                    pairing: "PairingManager", hub: "PhoneHub | None", cert: "CertInfo",
                    secret: str, hostname: str, get_port: Callable[[], int],
                    on_quit: Callable[[], None],
                    setup_hooks: SetupHooks | None = None) -> web.Application:
    """Create the control-panel aiohttp application (see module docstring)."""

    secret_bytes = secret.encode("utf-8")
    settings_lock = asyncio.Lock()
    hooks = setup_hooks or SetupHooks()
    # The last setup / "Start without it" result, shown in the setup card.
    setup_run: dict[str, Any] = {"busy": False, "result": None}

    # Slow lookups, refreshed in background threads. Functions are looked up at call
    # time (lambda) so tests can monkeypatch the system helpers.
    network = BackgroundValue("network", lambda: _lookup_network(), ttl=3.0,
                              default={"ip": None, "all_ips": []})
    ssid = BackgroundValue("ssid", lambda: system.wifi_ssid(), ttl=10.0, default=None)
    firewall = BackgroundValue("firewall", lambda: system.firewall_status(cfg.port), ttl=5.0,
                               default={"ok": None, "message": "Checking…"})
    cameras = BackgroundValue("cameras", lambda: system.list_builtin_cameras(), ttl=15.0,
                              default=None)
    autostart = BackgroundValue("autostart", lambda: system.autostart_enabled(), ttl=5.0,
                                default=False)
    vcam_name = BackgroundValue("vcam-name", lambda: _lookup_virtual_camera_name(), ttl=300.0,
                                default=DEFAULT_VCAM_NAME)
    setup = BackgroundValue("setup", lambda: system.setup_status(cfg.port), ttl=5.0,
                            default=system.setup_unknown())
    lookups = (network, ssid, firewall, cameras, autostart, vcam_name, setup)

    # ------------------------------------------------------------------ helpers
    def allowed_hosts() -> set[str]:
        port = get_port()
        return {f"127.0.0.1:{port}", f"localhost:{port}"} if port else set()

    def is_api(request: web.Request) -> bool:
        return request.path.startswith("/api/")

    def forbidden(request: web.Request) -> web.Response:
        if is_api(request):
            return web.json_response({"error": "forbidden",
                                      "message": "Open PhoneCam from its tray icon."}, status=403)
        return web.Response(status=403, text=_FORBIDDEN_HTML, content_type="text/html",
                            charset="utf-8")

    def has_cookie(request: web.Request) -> bool:
        value = request.cookies.get(COOKIE_NAME, "")
        return hmac.compare_digest(value.encode("utf-8", "replace"), secret_bytes)

    def is_loopback(remote: str | None) -> bool:
        try:
            return remote is not None and ipaddress.ip_address(remote.split("%")[0]).is_loopback
        except ValueError:
            return False

    def phone_is_default(builtin: list[dict] | None) -> bool:
        """True when the built-in cameras are off (whoever turned them off).

        Derived from the live device list, so it stays right even if the saved list
        of cameras PhoneCam turned off is empty or out of date (a UAC prompt
        answered after PhoneCam quit, a lost config file).
        """
        ids = list(cfg.disabled_cameras)
        if not builtin:
            return bool(ids)   # not known yet (or none present): trust the saved setting
        present = {c.get("instance_id"): c for c in builtin}
        relevant = [present[i] for i in ids if i in present]
        if not relevant:
            # Nothing recorded, or the recorded cameras aren't plugged in: what
            # matters is whether some built-in camera is on.
            relevant = list(builtin)
        return all(bool(c.get("disabled")) for c in relevant)

    def pairing_info() -> dict:
        """The QR code's URL, or url None when no code is active.

        A code is created only when the user asks for one ("Pair a phone"), except
        while no phone is paired yet, so first-time setup stays one step. The shown
        address never contains the code; only the QR code does.

        The QR URL is ``https://<ip>:<port>/#pair=<code>&fp=<fingerprint>``: the
        fingerprint (base64url SHA-256 of the certificate, see fingerprint_for_qr)
        lets the Android app pin the certificate. The phone page reads the code
        with ``^#pair=([^&]*)``, so it is unaffected; ``&fp=`` is left out when the
        certificate's fingerprint isn't a 32-byte SHA-256.
        """
        first_time = not devices.list()
        got = pairing.current() if first_time else pairing.peek()
        ip = (network.get() or {}).get("ip")
        address = f"https://{ip}:{cfg.port}/" if ip else None
        url = None
        expires_in = 0
        code = ""
        if got is not None:
            code, expires_at = got
            expires_in = max(0, int(round(expires_at - time.time())))
            if address:
                url = f"{address}#pair={code}"
                fp = fingerprint_for_qr(cert.fingerprint)
                if fp:
                    url += f"&fp={fp}"
        key = hashlib.sha256(f"{url}|{code}".encode("utf-8")).hexdigest()[:16]
        return {"url": url, "address": address, "active": got is not None,
                "first_time": first_time, "expires_in": expires_in, "id": key}

    def device_list() -> list[dict]:
        result = []
        for device in devices.list():
            result.append({"id": device.id, "name": device.name, "created": device.created,
                           "last_seen": device.last_seen})
        return result

    def persist_field(name: str, value: Any) -> None:
        """Save only this field: cfg may carry run-only overrides (e.g. --port)."""
        setattr(cfg, name, value)
        try:
            on_disk = load_config()
            setattr(on_disk, name, value)
            save_config(on_disk)
        except Exception:
            log.exception("Could not save the %s setting", name)

    def persist_disabled_cameras(ids: list[str]) -> None:
        persist_field("disabled_cameras", list(ids))

    def apply_phone_default(make_default: bool, confirm: bool = True) -> tuple[bool, str]:
        """Runs in a worker thread: may show a UAC prompt and block for a while.
        ``confirm`` False skips PhoneCam's own "Windows will ask..." box (the tray
        asked already)."""
        found = system.list_builtin_cameras(max_age=0)
        present = {c["instance_id"]: c for c in found if c.get("instance_id")}
        if make_default:
            if not present:
                cameras.set(found)
                return False, "PhoneCam couldn't find a built-in camera to turn off."
            # Only cameras that are on now: one the user turned off on purpose (for
            # example an IR camera, for privacy) must never be turned on later.
            targets = [i for i, c in present.items() if not c.get("disabled")]
            if not targets:
                cameras.set(found)
                return True, "Your built-in camera is already off, so video apps will use the phone."
            ok, message = system.set_cameras_enabled(targets, False, confirm=confirm)
            after = system.list_builtin_cameras(max_age=0)
            cameras.set(after)
            if ok:
                newly_off = targets
            else:
                # Remember whatever PhoneCam did manage to turn off.
                now_off = {c["instance_id"] for c in after if c.get("disabled")}
                newly_off = [i for i in targets if i in now_off]
            if newly_off:
                persist_disabled_cameras(sorted(set(cfg.disabled_cameras) | set(newly_off)))
            return ok, message

        recorded = list(cfg.disabled_cameras)
        if not present:
            ids = recorded          # device list unknown: try what PhoneCam turned off
        elif any(i in present for i in recorded):
            ids = [i for i in recorded if i in present and present[i].get("disabled")]
        else:
            # Nothing recorded (or only unplugged cameras): the built-in cameras that
            # are off now. Recovers a camera turned off without being recorded.
            ids = [i for i, c in present.items() if c.get("disabled")]
        if not ids:
            cameras.set(found)
            still_recorded = [i for i in recorded if i not in present]   # unplugged ones
            if still_recorded != recorded:
                persist_disabled_cameras(still_recorded)
            return True, "Your built-in camera is already on."
        ok, message = system.set_cameras_enabled(ids, True, confirm=confirm)
        after = system.list_builtin_cameras(max_age=0)
        cameras.set(after)
        after_by_id = {c["instance_id"]: c for c in after if c.get("instance_id")}
        if ok:
            # Forget what was turned on; keep cameras that are unplugged right now.
            remaining = [i for i in recorded if i not in ids and i not in after_by_id]
        else:
            remaining = [i for i in recorded
                         if i not in after_by_id or after_by_id[i].get("disabled")]
        if remaining != recorded:
            persist_disabled_cameras(remaining)
        return ok, message

    async def set_phone_default(make_default: bool, confirm: bool = True) -> tuple[bool, str]:
        async with settings_lock:
            return await run_in_daemon_thread(apply_phone_default, make_default, confirm)

    # PhoneCam.exe doesn't move while it runs: check its folder once.
    location = {"why": "", "suggest": ""}
    if runtime.is_frozen():
        try:
            location["why"] = runtime.risky_location()
            location["suggest"] = str(runtime.suggested_folder())
        except Exception:
            log.exception("Could not check PhoneCam's folder")

    def setup_info() -> dict:
        """The setup card's facts (cheap: cached values only)."""
        status = setup.get() or system.setup_unknown()
        try:
            gated = bool(hooks.gated())
        except Exception:
            gated = False
        try:
            checking = bool(hooks.checking())
        except Exception:
            checking = False
        needed, reason = system.setup_needed(status, cfg)
        if gated:
            needed = True
            if not reason:
                reason = ("Windows Firewall would block your phone until PhoneCam is set up."
                          if status.get("known") else
                          "PhoneCam couldn't check Windows Firewall, so it waits for setup to "
                          "make sure your phone can connect.")
        camera_name = status.get("camera_name")
        return {
            "needed": needed,
            "gated": gated,
            "checking": checking,
            "reason": reason,
            "busy": bool(setup_run["busy"]),
            "result": setup_run["result"],
            "known": bool(status.get("known")),
            "firewall_ok": status.get("firewall_ok"),
            "phone_can_connect": status.get("phone_can_connect"),
            "block_rules": len(status.get("block_rules") or []),
            "camera_installed": bool(status.get("camera_installed")),
            "camera_name": camera_name,
            "camera_renamed": camera_name == system.PHONECAM_CAMERA_NAME,
            "camera_new_name": system.PHONECAM_CAMERA_NAME,
            "shortcuts": dict(status.get("shortcuts") or {}),
            "frozen": runtime.is_frozen(),
            "port": cfg.port,
            "location_warning": location["why"],
            "suggested_folder": location["suggest"],
        }

    async def refresh_after_setup() -> None:
        # run_setup ends with a fresh check that refills system's caches, so these
        # quick refreshes already see the new state.
        for lookup in (setup, firewall, vcam_name):
            lookup.invalidate()
        await asyncio.to_thread(setup.refresh_now)
        await asyncio.to_thread(firewall.refresh_now)
        vcam_name.get()

    async def read_json(request: web.Request) -> dict | None:
        try:
            body = await request.json()
        except (ValueError, UnicodeDecodeError):
            return None
        return body if isinstance(body, dict) else None

    def bad_request(message: str) -> web.Response:
        return web.json_response({"ok": False, "error": "bad_request", "message": message},
                                 status=400)

    # ------------------------------------------------------------------ middleware
    @web.middleware
    async def guard(request: web.Request,
                    handler: Callable[[web.Request], Awaitable[web.StreamResponse]]) -> web.StreamResponse:
        try:
            response = await _guarded(request, handler)
        except web.HTTPException as exc:
            if is_api(request):
                response = web.json_response({"error": exc.reason}, status=exc.status)
            else:
                response = web.Response(status=exc.status, text=exc.reason or "Error")
        for name, value in SECURITY_HEADERS.items():
            response.headers.setdefault(name, value)
        return response

    async def _guarded(request: web.Request,
                       handler: Callable[[web.Request], Awaitable[web.StreamResponse]]) -> web.StreamResponse:
        if not is_loopback(request.remote):
            return forbidden(request)
        if (request.host or "").lower() not in allowed_hosts():
            log.warning("Control panel: refused a request with an unexpected Host header")
            return forbidden(request)
        if request.method == "GET" and request.path == "/" and "k" in request.query:
            return login(request)
        if request.path == "/favicon.ico":          # harmless; browsers may omit cookies here
            return await handler(request)
        if not has_cookie(request):
            return forbidden(request)
        if request.method not in ("GET", "HEAD"):
            if request.headers.get(CSRF_HEADER) != "1":
                return forbidden(request)
            origin = request.headers.get("Origin")
            if origin and origin.lower() not in {f"http://{h}" for h in allowed_hosts()}:
                return forbidden(request)
        return await handler(request)

    def login(request: web.Request) -> web.Response:
        given = request.query.get("k", "")
        if not hmac.compare_digest(given.encode("utf-8", "replace"), secret_bytes):
            return forbidden(request)
        response = web.Response(status=303, headers={"Location": "/"})
        response.set_cookie(COOKIE_NAME, secret, httponly=True, samesite="Strict", path="/")
        return response

    # ------------------------------------------------------------------ pages
    async def index(request: web.Request) -> web.StreamResponse:
        return _file_response("index.html")

    async def static(request: web.Request) -> web.StreamResponse:
        return _file_response(request.match_info["name"])

    def _file_response(name: str) -> web.Response:
        if not _STATIC_NAME.match(name) or ".." in name:
            raise web.HTTPNotFound()
        path = PANEL_DIR / name
        suffix = path.suffix.lower()
        if suffix not in _CONTENT_TYPES or not path.is_file():
            raise web.HTTPNotFound()
        body = path.read_bytes()
        if suffix in _TEXT_TYPES:
            return web.Response(body=body, content_type=_CONTENT_TYPES[suffix], charset="utf-8")
        return web.Response(body=body, content_type=_CONTENT_TYPES[suffix])

    favicon_cache: dict[str, bytes] = {}

    async def favicon(request: web.Request) -> web.Response:
        if "ico" not in favicon_cache:
            try:
                import io
                from .tray import make_icon_image
                buf = io.BytesIO()
                make_icon_image(64).save(buf, format="ICO", sizes=[(16, 16), (32, 32), (48, 48), (64, 64)])
                favicon_cache["ico"] = buf.getvalue()
            except Exception:
                raise web.HTTPNotFound()
        return web.Response(body=favicon_cache["ico"], content_type="image/x-icon")

    # ------------------------------------------------------------------ API
    async def api_state(request: web.Request) -> web.Response:
        snap = state.snapshot()
        net = network.get() or {"ip": None, "all_ips": []}
        builtin = cameras.get()
        vcam_status = snap.get("vcam")
        if isinstance(vcam_status, dict) and vcam_status.get("error"):
            vcam_status["error"] = frozen_wording(vcam_status["error"])
        setup_card = setup_info()
        snap.update({
            "app": {"version": __version__, "hostname": hostname},
            "pairing": pairing_info(),
            "devices": device_list(),
            "network": {"ip": net.get("ip"), "ssid": ssid.get(), "all_ips": list(net.get("all_ips") or [])},
            "firewall": firewall.get(),
            "cameras": {
                "phone_is_default": phone_is_default(builtin),
                "builtin": [{"instance_id": c.get("instance_id"), "name": c.get("name"),
                             "status": c.get("status"), "disabled": bool(c.get("disabled"))}
                            for c in (builtin or [])],
                "known": cameras.known,
            },
            "autostart": bool(autostart.get()),
            "virtual_camera_name": vcam_name.get(),
            "cert_fingerprint": cert.fingerprint,
            "phone_port": cfg.port,
            "allow_lan": bool(cfg.allow_lan),
            "settings_busy": settings_lock.locked(),
            "setup": setup_card,
            "setup_needed": setup_card["needed"],
            "frozen": setup_card["frozen"],
        })
        return web.json_response(snap)

    async def api_qr(request: web.Request) -> web.Response:
        url = pairing_info()["url"]
        if not url:
            return web.json_response({"error": "no_network",
                                      "message": "This laptop isn't connected to a network."},
                                     status=404)
        return web.Response(text=qr_svg(url), content_type="image/svg+xml", charset="utf-8")

    async def api_preview(request: web.Request) -> web.Response:
        data, _taken_at = state.latest_jpeg()
        if not data:
            return web.Response(status=204)
        return web.Response(body=data, content_type="image/jpeg")

    async def api_pairing_new(request: web.Request) -> web.Response:
        pairing.rotate(ttl=PANEL_CODE_TTL_S)
        return web.json_response(pairing_info())

    async def api_revoke(request: web.Request) -> web.Response:
        body = await read_json(request)
        device_id = body.get("device_id") if body else None
        if not isinstance(device_id, str) or not device_id or len(device_id) > 200:
            return bad_request("Which phone should be removed?")
        removed = devices.revoke(device_id)
        if hub is not None:
            try:
                await hub.kick_device(device_id, "revoked")
            except Exception:
                log.exception("Could not disconnect the removed phone")
        log.info("Paired phone removed from the control panel")
        return web.json_response({
            "ok": True,
            "removed": bool(removed),
            "message": "Phone removed. It will need to scan a new code to connect again."
            if removed else "That phone was already removed.",
        })

    async def api_settings(request: web.Request) -> web.Response:
        body = await read_json(request)
        if body is None:
            return bad_request("PhoneCam didn't understand that request.")
        wanted = {k: body[k] for k in ("autostart", "phone_is_default", "allow_lan") if k in body}
        if not wanted:
            return bad_request("There was nothing to change.")
        if any(not isinstance(v, bool) for v in wanted.values()):
            return bad_request("Settings must be on or off.")
        results: list[tuple[bool, str]] = []
        if "allow_lan" in wanted:
            # Instant and needs no permission prompt; the phone server's PeerFilter
            # reads cfg.allow_lan on every request.
            persist_field("allow_lan", wanted.pop("allow_lan"))
            log.info("Phones on the same Wi-Fi are now %s", "allowed" if cfg.allow_lan else "refused")
            results.append((True, "Phones on the same Wi-Fi can now connect." if cfg.allow_lan else
                            "Only the phone whose hotspot this laptop uses can connect now."))
        if wanted and settings_lock.locked():
            return web.json_response({"ok": False, "busy": True, "allow_lan": bool(cfg.allow_lan),
                                      "message": "PhoneCam is still working on your last change…"},
                                     status=409)
        if wanted:
            async with settings_lock:
                if "autostart" in wanted:
                    ok, message = await run_in_daemon_thread(system.set_autostart, wanted["autostart"])
                    autostart.set(await asyncio.to_thread(system.autostart_enabled))
                    results.append((ok, message))
                if "phone_is_default" in wanted:
                    ok, message = await run_in_daemon_thread(apply_phone_default,
                                                             wanted["phone_is_default"])
                    results.append((ok, message))
        return web.json_response({
            "ok": all(ok for ok, _ in results),
            "message": " ".join(message for _, message in results if message),
            "autostart": bool(autostart.get()),
            "phone_is_default": phone_is_default(cameras.get()),
            "allow_lan": bool(cfg.allow_lan),
        })

    async def api_setup(request: web.Request) -> web.Response:
        """"Finish setup" / the firewall row's "Fix": one UAC prompt (see system.run_setup)."""
        body = await read_json(request)
        if body is None:
            return bad_request("PhoneCam didn't understand that request.")
        options = {"rename_camera": body.get("rename_camera", True),
                   "desktop_shortcut": body.get("desktop_shortcut", True)}
        if any(not isinstance(v, bool) for v in options.values()):
            return bad_request("Setup options must be on or off.")
        if settings_lock.locked():
            return web.json_response({"ok": False, "busy": True,
                                      "message": "PhoneCam is still working on your last change…"},
                                     status=409)
        async with settings_lock:
            setup_run["busy"] = True
            try:
                log.info("Setup requested from the control panel (%s)", options)
                result = await run_in_daemon_thread(
                    system.run_setup, cfg.port, options["rename_camera"],
                    options["desktop_shortcut"], cfg.camera_original_name)
                if result.camera_original_name:
                    # What uninstall gives the camera back (only set when it was renamed).
                    persist_field("camera_original_name", result.camera_original_name)
                if result.ok:
                    persist_field("setup_program", runtime.program_identity())
                    persist_field("setup_version", system.SETUP_VERSION)
                await refresh_after_setup()
                message = result.message
                started = True
                if result.ok:
                    started, start_message = await hooks.on_setup_ok()
                    if start_message and not started:
                        message = f"{message} {start_message}"
                ok = bool(result.ok and started)
                setup_run["result"] = {"ok": ok, "message": message,
                                       "cancelled": bool(result.cancelled)}
                setup_run["busy"] = False
                return web.json_response({"ok": ok, "message": message,
                                          "cancelled": bool(result.cancelled),
                                          "setup": setup_info()})
            finally:
                setup_run["busy"] = False

    async def api_setup_skip(request: web.Request) -> web.Response:
        """"Start without it": listen for phones without the firewall rule."""
        if settings_lock.locked():
            return web.json_response({"ok": False, "busy": True,
                                      "message": "PhoneCam is still working on your last change…"},
                                     status=409)
        ok, message = await hooks.start_anyway()
        setup_run["result"] = {"ok": ok, "message": message, "cancelled": False, "skipped": True}
        firewall.invalidate()
        setup.invalidate()
        return web.json_response({"ok": ok, "message": message, "setup": setup_info()})

    async def api_uninstall(request: web.Request) -> web.Response:
        """Footer "Uninstall PhoneCam...": start PhoneCam.exe --uninstall, which asks
        first and closes this PhoneCam if the user goes ahead."""
        if settings_lock.locked():
            return web.json_response({"ok": False, "busy": True,
                                      "message": "PhoneCam is still working on your last change…"},
                                     status=409)
        log.info("Uninstall requested from the control panel")
        try:
            extra = [str(a) for a in hooks.child_args()]
        except Exception:
            extra = []
        ok, message = await asyncio.to_thread(system.start_uninstaller, extra)
        return web.json_response({"ok": ok, "message": message})

    async def api_quit(request: web.Request) -> web.Response:
        log.info("Quit requested from the control panel")
        # Answer first; the app shuts down right after this response.
        asyncio.get_running_loop().call_soon(on_quit)
        return web.json_response({"ok": True, "message": "PhoneCam is quitting."})

    # ------------------------------------------------------------------ lifecycle
    async def on_startup(app: web.Application) -> None:
        # The pairing URL needs the IP address right away; it's a quick lookup.
        await asyncio.to_thread(network.refresh_now)
        for lookup in lookups:
            lookup.get()       # start the slow ones in the background

    app = web.Application(middlewares=[guard], client_max_size=64 * 1024)
    app[CAMERA_CONTROL] = CameraControl(is_default=lambda: phone_is_default(cameras.get()),
                                        set_default=set_phone_default,
                                        busy=settings_lock.locked)
    app[SETUP_HOOKS] = hooks
    app.on_startup.append(on_startup)
    app.router.add_get("/", index)
    app.router.add_get("/favicon.ico", favicon)
    app.router.add_get("/static/{name}", static)
    app.router.add_get("/api/state", api_state)
    app.router.add_get("/api/qr.svg", api_qr)
    app.router.add_get("/api/preview.jpg", api_preview)
    app.router.add_post("/api/pairing/new", api_pairing_new)
    app.router.add_post("/api/devices/revoke", api_revoke)
    app.router.add_post("/api/settings", api_settings)
    app.router.add_post("/api/setup", api_setup)
    app.router.add_post("/api/setup/skip", api_setup_skip)
    app.router.add_post("/api/uninstall", api_uninstall)
    app.router.add_post("/api/quit", api_quit)
    return app


__all__ = ["build_panel_app", "BackgroundValue", "qr_svg", "run_in_daemon_thread", "COOKIE_NAME",
           "CAMERA_CONTROL", "CameraControl", "PANEL_CODE_TTL_S", "SETUP_HOOKS", "SetupHooks",
           "frozen_wording"]

