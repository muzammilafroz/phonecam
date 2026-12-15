"""Phone-facing HTTPS server (aiohttp).

Serves the phone web page, the pairing API and the frame WebSocket described
in DESIGN.md ("WebSocket protocol", version 1), plus the Android app's APK
(``GET /app/PhoneCam.apk``) so a phone can install it over the hotspot. app.py binds it to
0.0.0.0:<cfg.port> with the TLS context from ``security.make_ssl_context``.

Threading: everything here runs on the asyncio loop except JPEG handling,
which runs on exactly one worker thread owned by ``PhoneHub`` so frames are
processed - and acknowledged - strictly in the order they arrived.

Never log tokens, pairing codes or frame bytes.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import re
import time
import warnings
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, Awaitable, Callable

from aiohttp import WSMsgType, web

from . import APP_NAME, __version__, config
from .security import RateLimited

if TYPE_CHECKING:  # imported for type hints only; vcam is heavy and Windows-specific
    from .config import Config
    from .security import Device, DeviceStore, PairingManager, PeerFilter
    from .state import AppState
    from .vcam import VideoSink

log = logging.getLogger(__name__)

# ------------------------------------------------------------------ tunables
# (module constants so tests can monkeypatch them)
HELLO_TIMEOUT_S: float = 5
MAX_TEXT = 16 * 1024               # largest text message accepted from the phone
MAX_FRAME = 4 * 1024 * 1024        # largest JPEG accepted from the phone
MAX_PAIR_BODY = 2 * 1024           # largest /api/pair request body
MAX_IN_FLIGHT = 2                  # told to the phone in "welcome"
MAX_QUEUED_FRAMES = 4              # hard cap on frames received but not yet acked
HEARTBEAT_S = 15.0
WS_CLOSE_TIMEOUT_S = 3.0           # how long to wait for the phone to answer a close
DENIED_LOG_INTERVAL_S = 60.0       # log a blocked IP at most this often
MAX_STATIC_BYTES = 8 * 1024 * 1024
# The Android app (GET /app/PhoneCam.apk). It is a few MB and is streamed, never read
# into memory whole; the cap only stops a wrong file from being offered to the phone.
MAX_APK_BYTES = 64 * 1024 * 1024
APK_CONTENT_TYPE = "application/vnd.android.package-archive"
PROTOCOL_VERSION = 1

# WebSocket close codes (see DESIGN.md)
CLOSE_GOING_AWAY = 1001
CLOSE_TOO_BIG = 1009
CLOSE_BAD_HELLO = 4400
CLOSE_UNAUTHORIZED = 4401
CLOSE_REVOKED = 4403
CLOSE_TIMEOUT = 4408
CLOSE_REPLACED = 4409
CLOSE_BUSY = 4423                  # another paired phone is streaming right now

_ACK_OK = {"type": "ack", "ok": True}
_ACK_BAD = {"type": "ack", "ok": False, "reason": "bad_frame"}

# Extension -> (content type, charset). Anything else is never served.
_CONTENT_TYPES: dict[str, tuple[str, str | None]] = {
    ".html": ("text/html", "utf-8"),
    ".js": ("text/javascript", "utf-8"),
    ".css": ("text/css", "utf-8"),
    ".png": ("image/png", None),
    ".svg": ("image/svg+xml", None),
    ".ico": ("image/x-icon", None),
    ".webmanifest": ("application/manifest+json", "utf-8"),
    ".json": ("application/json", "utf-8"),
}
# Plain file names only: no separators, no leading dot, nothing Windows-special.
_STATIC_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}")

# What may appear after "wss://" in the CSP (prevents header/policy injection).
_HOST_RE = re.compile(r"(?:[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*|\[[0-9A-Fa-f:.]+\])(?::[0-9]{1,5})?")

_SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "Permissions-Policy": "camera=(self), microphone=(), geolocation=()",
    "Cache-Control": "no-store",
    "Cross-Origin-Opener-Policy": "same-origin",
}


def content_security_policy(host: str | None) -> str:
    """The CSP for a request whose Host header is ``host``."""
    connect = "'self'"
    if host and len(host) <= 262 and _HOST_RE.fullmatch(host):
        connect += f" wss://{host}"
    return ("default-src 'self'; script-src 'self'; style-src 'self'; "
            "img-src 'self' data: blob:; media-src 'self' blob: mediastream:; "
            f"connect-src {connect}; manifest-src 'self'; worker-src 'none'; "
            "object-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")


async def _add_security_headers(request: web.Request, response: web.StreamResponse) -> None:
    """on_response_prepare hook: runs for every response (200s, 403s, 404s, files, 101)."""
    for name, value in _SECURITY_HEADERS.items():
        response.headers[name] = value
    response.headers["Content-Security-Policy"] = content_security_policy(
        request.headers.get("Host"))


def _origin_ok(request: web.Request, *, required: bool) -> bool:
    """True if the Origin header is exactly https://<Host> (case-insensitive).
    With required=False a missing Origin is accepted (non-browser clients)."""
    origins = request.headers.getall("Origin", [])
    if not origins:
        return not required
    host = request.headers.get("Host")
    if len(origins) != 1 or not host:
        return False
    return origins[0].strip().lower() == f"https://{host.strip()}".lower()


def _json(data: dict, status: int = 200, headers: dict | None = None) -> web.Response:
    return web.json_response(data, status=status, headers=headers)


def _text_too_big(text: str) -> bool:
    # Cheap check first; only measure UTF-8 bytes when it could matter.
    return len(text) > MAX_TEXT or (len(text) * 4 > MAX_TEXT
                                    and len(text.encode("utf-8")) > MAX_TEXT)


def _small_scalar(value: Any) -> Any:
    """Echo-safe copy of a ping's "t": finite number or short string, else None."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value if abs(value) < 2 ** 53 else None
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, str):
        return value if len(value) <= 64 else None
    return None


def _clean_label(value: str) -> str | None:
    """Camera label from the phone, made safe for display (≤ 80 chars)."""
    cleaned = " ".join("".join(ch if ch.isprintable() else " " for ch in value[:400]).split())
    return cleaned[:80] or None


# ================================================================ sessions
class _Session:
    """One phone WebSocket connection (before and after authentication)."""

    def __init__(self, ws: web.WebSocketResponse, remote_ip: str) -> None:
        self.ws = ws
        self.remote_ip = remote_ip
        self.device_id: str | None = None
        self.device_name: str | None = None
        # True while this session's frames should be processed. Read by the
        # worker thread (a plain bool read is safe under the GIL).
        self.active = False
        self._send_lock = asyncio.Lock()
        self._terminate_task: asyncio.Task | None = None
        # Frames handed to the worker, in arrival order, waiting to be acked.
        self.pending: asyncio.Queue[asyncio.Future] = asyncio.Queue()
        self.slots = asyncio.Semaphore(MAX_QUEUED_FRAMES)

    @property
    def terminating(self) -> bool:
        return self._terminate_task is not None

    @property
    def label(self) -> str:
        return repr(self.device_name) if self.device_name else "(not signed in)"

    async def send(self, obj: dict) -> bool:
        """Send one JSON message; False if the connection is already gone."""
        if self.ws.closed:
            return False
        try:
            async with self._send_lock:
                await self.ws.send_str(json.dumps(obj, separators=(",", ":")))
            return True
        except (ConnectionError, RuntimeError) as exc:
            log.debug("Could not send to phone %s: %s", self.label, exc)
            return False

    def terminate(self, message: dict | None, code: int, reason: str = "") -> asyncio.Task:
        """Send ``message`` (if any), then close with ``code``. Idempotent:
        later calls return the first call's task. Awaiting it is optional."""
        if self._terminate_task is None:
            self.active = False
            self._terminate_task = asyncio.get_running_loop().create_task(
                self._do_terminate(message, code, reason))
        return self._terminate_task

    async def _do_terminate(self, message: dict | None, code: int, reason: str) -> None:
        async def run() -> None:
            if message is not None:
                await self.send(message)
            await self.ws.close(code=code, message=reason.encode("utf-8")[:120])
        try:
            await asyncio.wait_for(run(), WS_CLOSE_TIMEOUT_S + 2)
        except asyncio.TimeoutError:
            log.debug("Phone %s did not answer the close in time", self.label)
        except Exception as exc:  # the peer may vanish at any moment
            log.debug("Error while closing phone connection %s: %s", self.label, exc)

    async def reject(self, error_code: str, close_code: int) -> None:
        await self.terminate({"type": "error", "code": error_code}, close_code, error_code)


class PhoneHub:
    """Owns the phone WebSocket sessions and the single frame worker thread.

    At most one authenticated session is "current"; only its frames reach the
    virtual camera. A new session of the SAME phone replaces the old one (a
    reload, a second tab, a half-dead connection). A DIFFERENT paired phone may
    take over only while the current one is not streaming; otherwise it is
    refused with "busy" (4423), so nobody can silently swap the picture in the
    middle of a call. ``notify`` (optional) shows a tray message when a phone
    other than the last one connects.
    """

    def __init__(self, *, state: AppState, devices: DeviceStore, sink: VideoSink,
                 cfg: Config, hostname: str, notify: Callable[[str], None] | None = None) -> None:
        self._state = state
        self._devices = devices
        self._sink = sink
        self._cfg = cfg
        self._hostname = hostname
        self._notify = notify
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="PhoneCamFrames")
        self._sessions: set[_Session] = set()
        self._current: _Session | None = None
        self._last_device_id: str | None = None
        self._shutting_down = False

    def notify(self, text: str) -> None:
        """Best-effort user notification (tray balloon); never raises."""
        if self._notify is None:
            return
        try:
            self._notify(text)
        except Exception:
            log.debug("Could not show a notification", exc_info=True)

    # -------------------------------------------------------------- public
    @property
    def current_device_id(self) -> str | None:
        return self._current.device_id if self._current is not None else None

    async def kick_device(self, device_id: str, reason: str = "revoked") -> None:
        """Disconnect every session of ``device_id`` with {"type":"revoked"} + 4403
        (used after the device is removed in the panel). ``reason`` becomes the
        WebSocket close reason text."""
        targets = [s for s in list(self._sessions) if s.device_id == device_id]
        for session in targets:
            log.info("Disconnecting phone %s from %s (%s).", session.label, session.remote_ip, reason)
            self._release(session)
        if targets:
            await asyncio.gather(*(s.terminate({"type": "revoked"}, CLOSE_REVOKED, reason)
                                   for s in targets), return_exceptions=True)

    async def close_all(self, reason: str = "bye") -> None:
        """Tell every connected phone {"type":"bye"} and close with 1001 (app quitting)."""
        sessions = list(self._sessions)
        for session in sessions:
            self._release(session)
        if sessions:
            log.info("Closing %d phone connection(s) (%s).", len(sessions), reason)
            await asyncio.gather(*(s.terminate({"type": "bye"}, CLOSE_GOING_AWAY, reason)
                                   for s in sessions), return_exceptions=True)

    # --------------------------------------------------- aiohttp lifecycle
    async def on_shutdown(self, _app: web.Application) -> None:
        self._shutting_down = True
        await self.close_all("PhoneCam is closing")

    async def on_cleanup(self, _app: web.Application) -> None:
        # Let a frame that is mid-decode finish, drop the queued ones.
        await asyncio.get_running_loop().run_in_executor(
            None, partial(self._executor.shutdown, wait=True, cancel_futures=True))

    # ------------------------------------------------------------ sessions
    def _release(self, session: _Session) -> None:
        """If ``session`` is the current one, mark the phone as disconnected."""
        if self._current is session:
            self._current = None
            self._state.phone_disconnected()

    async def handle_websocket(self, request: web.Request) -> web.StreamResponse:
        ws = web.WebSocketResponse(heartbeat=HEARTBEAT_S, max_msg_size=MAX_FRAME + 1024,
                                   compress=False,           # JPEGs don't compress; saves CPU
                                   timeout=WS_CLOSE_TIMEOUT_S)
        if not ws.can_prepare(request).ok:
            return web.Response(status=400, text="This address only accepts WebSocket connections.")
        await ws.prepare(request)
        session = _Session(ws, request.remote or "?")
        self._sessions.add(session)
        try:
            if self._shutting_down:
                await session.terminate({"type": "bye"}, CLOSE_GOING_AWAY, "PhoneCam is closing")
                return ws
            device = await self._handshake(session)
            if device is not None and not session.terminating:
                await self._run(session, device)
        finally:
            session.active = False
            self._release(session)
            self._sessions.discard(session)
            # If someone else is closing this session, let the close finish
            # orderly before aiohttp tears the connection down.
            task = session._terminate_task
            if task is not None and not task.done():
                await asyncio.wait({task}, timeout=WS_CLOSE_TIMEOUT_S + 3)
        return ws

    async def _handshake(self, session: _Session) -> Device | None:
        """Wait for a valid hello. Returns the device, or None after rejecting."""
        ws = session.ws
        try:
            msg = await asyncio.wait_for(ws.receive(), HELLO_TIMEOUT_S)
        except asyncio.TimeoutError:
            log.info("Phone at %s did not say hello in time.", session.remote_ip)
            await session.reject("timeout", CLOSE_TIMEOUT)
            return None
        if msg.type == WSMsgType.BINARY:
            await session.reject("bad_hello", CLOSE_BAD_HELLO)
            return None
        if msg.type != WSMsgType.TEXT:          # closed / error before hello
            return None
        if _text_too_big(msg.data):
            await session.terminate(None, CLOSE_TOO_BIG, "message too big")
            return None
        token = self._parse_hello(msg.data)
        if token is None:
            log.info("Phone at %s sent an invalid hello.", session.remote_ip)
            await session.reject("bad_hello", CLOSE_BAD_HELLO)
            return None
        device = self._devices.verify(token)
        if device is None:
            log.info("Rejected a phone at %s: it is not paired (or was removed).", session.remote_ip)
            await session.reject("unauthorized", CLOSE_UNAUTHORIZED)
            return None
        return device

    @staticmethod
    def _parse_hello(text: str) -> str | None:
        """The token from a well-formed hello, else None."""
        try:
            hello = json.loads(text)
        except ValueError:
            return None
        if not isinstance(hello, dict) or hello.get("type") != "hello":
            return None
        version = hello.get("version")
        if isinstance(version, bool) or version != PROTOCOL_VERSION:
            return None
        token = hello.get("token")
        if not isinstance(token, str) or not token or len(token) > 512:
            return None
        return token

    async def _run(self, session: _Session, device: Device) -> None:
        """Authenticated part of a session: activate, welcome, then stream."""
        session.device_id, session.device_name = device.id, device.name
        old = self._current
        if (old is not None and old is not session and old.device_id != device.id
                and self._state.is_streaming()):
            log.info("Refused phone %s from %s: phone %s is streaming right now.",
                     session.label, session.remote_ip, old.label)
            await session.reject("busy", CLOSE_BUSY)
            return
        self._current = session
        session.active = True
        if old is not None and old is not session:
            log.info("Phone %s took over from the previous session (%s).", session.label, old.label)
            # Don't wait for the old phone (it may be unreachable): close in the background.
            old.terminate({"type": "replaced"}, CLOSE_REPLACED, "replaced by a newer session")
        self._state.phone_connected(device.id, device.name, session.remote_ip)
        log.info("Phone %s connected from %s.", session.label, session.remote_ip)
        previous, self._last_device_id = self._last_device_id, device.id
        if previous != device.id:
            several = previous is not None
            if not several:
                try:
                    several = len(self._devices.list()) > 1
                except Exception:
                    several = False
            if several:
                self.notify(f"{device.name} is now connected to PhoneCam.")
        await session.send({
            "type": "welcome", "laptop": self._hostname, "device_name": device.name,
            "width": self._cfg.width, "height": self._cfg.height, "fps": self._cfg.fps,
            "max_in_flight": MAX_IN_FLIGHT,
        })
        try:
            await asyncio.get_running_loop().run_in_executor(None, self._devices.touch, device.id)
        except Exception:
            log.exception("Could not update the phone's last-seen time")

        ack_task = asyncio.create_task(self._ack_loop(session))
        try:
            await self._receive_loop(session)
        finally:
            ack_task.cancel()
            await asyncio.wait({ack_task})
            log.info("Phone %s disconnected (code %s).", session.label, session.ws.close_code)

    async def _receive_loop(self, session: _Session) -> None:
        ws = session.ws
        while True:
            msg = await ws.receive()
            if msg.type == WSMsgType.BINARY:
                if not await self._enqueue_frame(session, msg.data):
                    break
            elif msg.type == WSMsgType.TEXT:
                if _text_too_big(msg.data):
                    log.info("Phone %s sent an oversized message; closing.", session.label)
                    await session.terminate(None, CLOSE_TOO_BIG, "message too big")
                    break
                await self._on_text(session, msg.data)
            elif msg.type == WSMsgType.ERROR:
                log.info("Connection to phone %s failed: %s", session.label, ws.exception())
                break
            else:   # CLOSE / CLOSING / CLOSED (pings and pongs are handled by aiohttp)
                break

    async def _on_text(self, session: _Session, text: str) -> None:
        try:
            obj = json.loads(text)
        except ValueError:
            log.debug("Ignoring a malformed message from phone %s", session.label)
            return
        if not isinstance(obj, dict):
            return
        kind = obj.get("type")
        if kind == "ping":
            await session.send({"type": "pong", "t": _small_scalar(obj.get("t"))})
        elif kind == "state":
            value = obj.get("state")
            if value not in ("live", "paused") or self._current is not session:
                return
            changes: dict[str, Any] = {"paused": value == "paused"}
            camera = obj.get("camera")
            if isinstance(camera, str):
                changes["camera_label"] = _clean_label(camera)
            self._state.phone_update(**changes)
        # Anything else (including a repeated hello) is ignored, as the protocol says.

    # -------------------------------------------------------------- frames
    async def _enqueue_frame(self, session: _Session, data: bytes) -> bool:
        """Hand one JPEG to the worker thread. Waits (backpressure) if the phone
        has too many frames outstanding. False if the session should stop."""
        await session.slots.acquire()
        if not session.active:
            session.slots.release()
            return False
        try:
            fut = asyncio.get_running_loop().run_in_executor(
                self._executor, self._process_frame, session, data)
        except RuntimeError:        # executor shut down: the app is quitting
            session.slots.release()
            return False
        session.pending.put_nowait(fut)
        return True

    def _process_frame(self, session: _Session, data: bytes) -> bool | None:
        """Runs on the worker thread. True = shown, False = bad frame,
        None = session no longer current (nothing to acknowledge)."""
        if not session.active:
            return None
        if len(data) > MAX_FRAME:
            self._state.frame_dropped()
            return False
        try:
            self._sink.process_jpeg(data)
            return True
        except ValueError:          # frames.FrameError: the sink already counted the drop
            return False
        except Exception:
            log.exception("Unexpected error while handling a frame from the phone")
            self._state.frame_dropped()
            return False

    async def _ack_loop(self, session: _Session) -> None:
        """Acknowledge frames in the order they arrived."""
        while True:
            fut = await session.pending.get()
            try:
                try:
                    result = await fut
                except asyncio.CancelledError:
                    raise
                except Exception:
                    log.exception("Frame worker failed")
                    result = False
                if result is not None:
                    await session.send(_ACK_OK if result else _ACK_BAD)
            finally:
                session.slots.release()


# ===================================================================== HTTP
class _DeniedLog:
    """Remembers when each blocked IP was last logged (bounded memory)."""

    def __init__(self) -> None:
        self._last: dict[str, float] = {}

    def should_log(self, ip: str) -> bool:
        now = time.monotonic()
        last = self._last.get(ip)
        if last is not None and now - last < DENIED_LOG_INTERVAL_S:
            return False
        if len(self._last) >= 1024:
            self._last = {k: t for k, t in self._last.items() if now - t < DENIED_LOG_INTERVAL_S}
            if len(self._last) >= 1024:
                self._last.clear()
        self._last[ip] = now
        return True


def _read_static(web_dir: Path, name: str) -> bytes | None:
    """Bytes of ``web_dir/name`` if it is a real, plain file directly inside web_dir."""
    try:
        # Exact, case-sensitive match against what is really in the folder:
        # rules out Windows aliases (8.3 names, trailing dots, device names).
        if name not in os.listdir(web_dir):
            return None
        path = web_dir / name
        if not path.is_file() or path.resolve().parent != web_dir.resolve():
            return None
        if path.stat().st_size > MAX_STATIC_BYTES:
            return None
        return path.read_bytes()
    except OSError:
        return None


def _apk_size(path: Path) -> int | None:
    """Size in bytes of the Android app at ``path``; None if it is missing or not a
    regular file. Blocking (stat): call it off the event loop."""
    try:
        return path.stat().st_size if path.is_file() else None
    except OSError:
        return None


async def _read_body_limited(request: web.Request, limit: int) -> bytes | None:
    """Read the request body; None if it is larger than ``limit`` bytes.
    Does not trust Content-Length alone (chunked bodies have none)."""
    if request.content_length is not None and request.content_length > limit:
        return None
    buf = bytearray()
    while True:
        chunk = await request.content.read(limit + 1 - len(buf))
        if not chunk:
            return bytes(buf)
        buf += chunk
        if len(buf) > limit:
            return None


def build_phone_app(*, state: AppState, devices: DeviceStore, pairing: PairingManager,
                    sink: VideoSink, peer_filter: PeerFilter, cfg: Config, hostname: str,
                    web_dir: Path | None = None,
                    notify: Callable[[str], None] | None = None,
                    apk_path: Path | None = None) -> web.Application:
    """The phone-facing aiohttp application. ``app["hub"]`` is its PhoneHub.
    ``web_dir`` overrides the folder with the phone page (tests). ``notify``
    shows a short message to the laptop's user (tray balloon): a new phone was
    paired, or a different phone connected. ``apk_path`` overrides the Android
    app served at /app/PhoneCam.apk (tests; default
    ``config.WEB_DIR / "android" / "PhoneCam.apk"``)."""
    web_dir = Path(web_dir) if web_dir is not None else config.WEB_DIR / "phone"
    apk_path = Path(apk_path) if apk_path is not None else config.WEB_DIR / "android" / "PhoneCam.apk"
    hub = PhoneHub(state=state, devices=devices, sink=sink, cfg=cfg, hostname=hostname,
                   notify=notify)
    denied_log = _DeniedLog()

    @web.middleware
    async def peer_filter_middleware(
            request: web.Request,
            handler: Callable[[web.Request], Awaitable[web.StreamResponse]]) -> web.StreamResponse:
        ip = request.remote or ""
        try:
            allowed = peer_filter.is_allowed(ip)
        except Exception:
            log.exception("Peer check failed; refusing the connection")
            allowed = False
        if not allowed:
            subnet_mode = getattr(peer_filter, "subnet_mode", lambda: True)
            try:
                lan = bool(subnet_mode())
            except Exception:
                lan = False
            if denied_log.should_log(ip):
                log.warning("Blocked a connection from %s: PhoneCam only accepts %s.",
                            ip or "an unknown address",
                            "devices on this laptop's local network" if lan else
                            "the phone whose hotspot this laptop is connected to")
            if lan:
                text = ("PhoneCam only accepts connections from devices on the same Wi-Fi "
                        "network as the laptop.\n")
            else:
                text = ("PhoneCam only accepts the phone whose hotspot this laptop is connected "
                        "to. To use a phone on the same Wi-Fi instead, turn on \"Allow phones on "
                        "the same Wi-Fi\" in PhoneCam on the laptop.\n")
            return web.Response(status=403, text=text)
        return await handler(request)

    async def serve_file(name: str) -> web.StreamResponse:
        ctype = _CONTENT_TYPES.get(os.path.splitext(name)[1].lower())
        body = None
        if ctype is not None and _STATIC_NAME_RE.fullmatch(name) and ".." not in name:
            body = await asyncio.get_running_loop().run_in_executor(None, _read_static, web_dir, name)
        if body is None:
            return web.Response(status=404, text="Not found.\n")
        return web.Response(body=body, content_type=ctype[0], charset=ctype[1])

    async def index(_request: web.Request) -> web.StreamResponse:
        return await serve_file("index.html")

    async def static(request: web.Request) -> web.StreamResponse:
        return await serve_file(request.match_info["name"])

    async def manifest(_request: web.Request) -> web.StreamResponse:
        return await serve_file("manifest.webmanifest")

    async def info(_request: web.Request) -> web.StreamResponse:
        # No laptop name here: anyone who can reach the port may ask (no pairing yet).
        return _json({"app": APP_NAME, "version": __version__})

    apk_oversize_logged = False

    async def android_app(_request: web.Request) -> web.StreamResponse:
        # The PhoneCam app for Android, installed over the hotspot from the phone page
        # (web/phone/app.html). Needs no pairing, like the page itself: the peer filter
        # already limits who can reach it. aiohttp answers HEAD on GET routes too
        # (same headers, no body), which the page uses to show the download size.
        nonlocal apk_oversize_logged
        size = await asyncio.get_running_loop().run_in_executor(None, _apk_size, apk_path)
        if size is not None and size > MAX_APK_BYTES:
            if not apk_oversize_logged:             # once, not on every request
                apk_oversize_logged = True
                log.warning("%s is larger than %d MB; not serving it.", apk_path.name,
                            MAX_APK_BYTES // (1024 * 1024))
            size = None
        if size is None:
            return web.Response(status=404, text="The PhoneCam app isn't available from this laptop.\n")
        # FileResponse streams the file in chunks instead of holding a copy per download
        # (over TLS it reads them in the executor, off the event loop), answers HEAD
        # without reading it, and supports Range, so Chrome can resume a broken download.
        return web.FileResponse(apk_path, headers={
            "Content-Type": APK_CONTENT_TYPE,
            "Content-Disposition": 'attachment; filename="PhoneCam.apk"',
        })

    async def pair(request: web.Request) -> web.StreamResponse:
        if not _origin_ok(request, required=False):
            return _json({"error": "forbidden"}, status=403)
        bad = _json({"error": "bad_request"}, status=400)
        if request.content_type != "application/json":
            return bad
        body = await _read_body_limited(request, MAX_PAIR_BODY)
        if body is None:
            bad.force_close()          # don't keep reading an oversized body
            return bad
        try:
            data = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return bad
        if not isinstance(data, dict):
            return bad
        code, name = data.get("code"), data.get("name")
        if not isinstance(code, str) or not code or not isinstance(name, (str, type(None))):
            return bad
        ip = request.remote or ""
        try:
            # redeem() may write devices.json, so keep it off the event loop.
            result = await asyncio.get_running_loop().run_in_executor(
                None, pairing.redeem, code, name or "", ip)
        except RateLimited as exc:
            log.warning("Too many wrong pairing codes (latest from %s); pairing paused for %d s.",
                        ip, exc.retry_after)
            return _json({"error": "rate_limited", "retry_after": exc.retry_after}, status=429,
                         headers={"Retry-After": str(exc.retry_after)})
        except OSError:
            log.exception("Could not save the newly paired phone")
            return _json({"error": "server_error"}, status=500)
        if result is None:
            log.info("Pairing attempt from %s with a wrong or expired code.", ip)
            return _json({"error": "invalid_code"}, status=401)
        device, token = result
        log.info("Paired a new phone %r from %s.", device.name, ip)
        hub.notify(f"New phone paired: {device.name}. If this wasn't you, remove it in PhoneCam.")
        return _json({"token": token, "device_id": device.id, "device_name": device.name,
                      "laptop": hostname})

    async def websocket(request: web.Request) -> web.StreamResponse:
        if not _origin_ok(request, required=True):
            log.warning("Refused a WebSocket from %s with an unexpected Origin.", request.remote)
            return web.Response(status=403, text="Forbidden.\n")
        return await hub.handle_websocket(request)

    app = web.Application(middlewares=[peer_filter_middleware], client_max_size=64 * 1024)
    with warnings.catch_warnings():
        # The contract exposes the hub as app["hub"]; aiohttp prefers AppKey objects.
        warnings.simplefilter("ignore", web.NotAppKeyWarning)
        app["hub"] = hub
    app.on_response_prepare.append(_add_security_headers)
    app.on_shutdown.append(hub.on_shutdown)
    app.on_cleanup.append(hub.on_cleanup)
    app.router.add_get("/", index)
    app.router.add_get("/static/{name}", static)
    app.router.add_get("/manifest.webmanifest", manifest)
    app.router.add_get("/api/info", info)
    app.router.add_get("/app/PhoneCam.apk", android_app)
    app.router.add_post("/api/pair", pair)
    app.router.add_get("/ws", websocket)
    return app
