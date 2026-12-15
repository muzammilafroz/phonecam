"""PhoneCam application: wires everything together and runs it.

Order of operations (see DESIGN.md):
single instance → logging → config → paired devices / pairing codes → certificate →
virtual camera output (with idle cards) → asyncio loop in the main thread runs the
phone server (HTTPS, 0.0.0.0:<port>) and the control panel (127.0.0.1:<random>) →
panel.url → tray icon → panel window → every 5 s: refresh the phone URLs (and the
idle card if the address changed). Quit (tray, panel or Ctrl+C) undoes it in order.

First-run gating: unless --selftest or the phone server listens only on a loopback
address, PhoneCam checks Windows Firewall BEFORE it listens for phones (in the
background: the check takes several seconds, so the camera and panel start first).
If phones would be blocked, it does not listen yet (so Windows never shows its own
firewall question, whose default answer on the Public hotspot network creates a Block
rule), opens the control panel with its "Finish setup" card even with --minimized,
and starts the phone server as soon as setup succeeds (or the user picks "Start
without it"). If the check fails or times out, it listens anyway. ``--uninstall`` removes
PhoneCam from the laptop (system.run_uninstall) instead of starting it.
"""

from __future__ import annotations

import argparse
import asyncio
import errno
import ipaddress
import json
import logging
import logging.handlers
import os
import secrets
import socket
import sys
import threading
import time
from pathlib import Path
from typing import Any

from . import APP_NAME, __version__, runtime, system
from .config import Config, data_dir, devices_path, load_config, log_path, panel_url_path
from .state import AppState

log = logging.getLogger("phonecam")

INSTANCE_MUTEX = "Local\\PhoneCam.SingleInstance"
SELFTEST_MUTEX = "Local\\PhoneCam.SelfTest"
UNINSTALL_MUTEX = "Local\\PhoneCam.Uninstall"
SELFTEST_SECONDS = 3.0
URL_REFRESH_SECONDS = 5.0
SHUTDOWN_TIMEOUT = 3.0
# How long startup waits for the firewall check before listening anyway.
SETUP_CHECK_TIMEOUT = 25.0
SETUP_RETRY_TIMEOUT = 60.0
# Test hook: PHONECAM_TEST_SETUP_GATE=1 applies first-run gating even on a loopback
# --host (and then never opens the panel window by itself).
TEST_SETUP_GATE_ENV = "PHONECAM_TEST_SETUP_GATE"

SETUP_NOTIFICATION = ("PhoneCam needs one more step before your phone can connect: click "
                      "Finish setup in the PhoneCam window.")
START_ANYWAY_MESSAGE = (
    "PhoneCam is now waiting for your phone. If Windows asks whether to allow PhoneCam, tick "
    "\"Public networks\" (your phone's hotspot is one) as well as \"Private networks\", then "
    "click Allow. If you click Cancel, Windows blocks your phone until you click Finish setup.")

WAITING_TITLE = "Waiting for your phone"
PAUSED_TITLE = "Phone camera paused"
NO_NETWORK_LINE = "connect this laptop to your phone's hotspot first"
WEBCAM_OFF_LINE = ("This laptop's own camera is turned off. To use it, switch off "
                   "\"Make the phone my default camera\" in PhoneCam.")
SETUP_CARD_LINE = "On this laptop, click Finish setup in the PhoneCam window."
QUIT_CAMERA_QUESTION = (
    "Your laptop's own camera is turned off, so video apps can only use the phone.\n\n"
    "Turn the laptop camera back on before quitting?\n\n"
    "Yes: turn it back on (Windows asks for permission), then quit.\n"
    "No: quit and leave it off.\n"
    "Cancel: keep PhoneCam running.")

_LOG_FORMAT = "%(asctime)s %(levelname)-7s %(name)s [%(threadName)s] %(message)s"


# --------------------------------------------------------------------------- arguments

def _port(value: str) -> int:
    try:
        port = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("the port must be a number") from None
    if not 1 <= port <= 65535:
        raise argparse.ArgumentTypeError("the port must be between 1 and 65535")
    return port


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="PhoneCam", description="Use your phone's camera as a webcam on this laptop.")
    parser.add_argument("--minimized", action="store_true",
                        help="start in the tray without opening the control panel")
    parser.add_argument("--no-tray", action="store_true",
                        help="don't show a tray icon (used by tests)")
    parser.add_argument("--port", type=_port, default=None,
                        help="HTTPS port for the phone, for this run only (default: from config)")
    parser.add_argument("--write-icon", metavar="PATH", default=None,
                        help="write PhoneCam's .ico file to PATH and exit")
    parser.add_argument("--selftest", action="store_true",
                        help="start everything for 3 seconds without tray or window, "
                             "print a JSON status and exit (0 = OK)")
    parser.add_argument("--selftest-out", metavar="PATH", default=None,
                        help="with --selftest: also write the JSON status to PATH "
                             "(PhoneCam.exe has no console to print to)")
    parser.add_argument("--host", default="0.0.0.0",
                        help="address the phone server listens on (default 0.0.0.0 = all "
                             "networks). Tests pass 127.0.0.1: listening only inside the "
                             "laptop never triggers a Windows Firewall prompt.")
    parser.add_argument("--uninstall", action="store_true",
                        help="remove PhoneCam from this laptop (firewall rules, camera name, "
                             "shortcuts, Settings > Apps entry) and exit")
    # Added by PhoneCam.pyw when it relaunches itself without a console window.
    parser.add_argument("--detached", action="store_true", help=argparse.SUPPRESS)
    return parser


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse the command line. Unknown arguments are ignored (and logged later),
    so an old shortcut with an unexpected flag still starts PhoneCam."""
    args, unknown = build_parser().parse_known_args(argv)
    args.unknown = unknown
    return args


# --------------------------------------------------------------------------- helpers

def phone_urls(ips: list[str], port: int) -> list[str]:
    """``https://<ip>:<port>/`` for each address, duplicates removed, order kept."""
    seen: set[str] = set()
    urls = []
    for ip in ips:
        if ip and ip not in seen:
            seen.add(ip)
            host = f"[{ip}]" if ":" in ip else ip
            urls.append(f"https://{host}:{port}/")
    return urls


def card_texts(phone_url: str | None, webcam_off: bool = False,
               setup_needed: bool = False) -> dict[str, tuple[str, list[str]]]:
    """Titles and lines of the idle pictures shown on the virtual camera.

    These are seen by everyone in the video call, so they never contain the
    pairing code, only the plain page address. ``webcam_off``: the laptop's own
    camera is turned off (phone is the default camera); say how to get it back,
    since video apps then have no other camera. ``setup_needed``: PhoneCam isn't
    listening for the phone yet (first-run setup).
    """
    shown = phone_url.rstrip("/") if phone_url else NO_NETWORK_LINE
    if setup_needed:
        waiting = [SETUP_CARD_LINE, "Then open PhoneCam on your phone (the app or this page):", shown]
    else:
        waiting = ["On your phone, open PhoneCam (the app or this page):", shown,
                   "Keep PhoneCam running on your phone during the call."]
    if webcam_off:
        waiting.append(WEBCAM_OFF_LINE)
    return {
        "waiting": (WAITING_TITLE, waiting),
        "paused": (PAUSED_TITLE, ["Open PhoneCam on your phone to continue."]),
    }


def port_error_message(port: int, exc: OSError) -> str:
    in_use = {errno.EADDRINUSE, 10048}
    denied = {errno.EACCES, 10013}
    if exc.errno in in_use or getattr(exc, "winerror", None) in in_use:
        return (f"Port {port} is already being used by another program (maybe another copy of "
                "PhoneCam), so your phone can't connect. Close that program and start PhoneCam again.")
    if exc.errno in denied or getattr(exc, "winerror", None) in denied:
        return (f"Windows didn't let PhoneCam use port {port} (it may be reserved by another "
                "program), so your phone can't connect. Restart the laptop and try again.")
    return f"PhoneCam couldn't start its phone connection on port {port} ({exc.strerror or exc})."


def bind_socket(host: str, port: int) -> socket.socket:
    """A listening-ready TCP socket. On Windows, SO_EXCLUSIVEADDRUSE stops other
    programs from binding the same port on top of ours."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        exclusive = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)
        if exclusive is not None:
            sock.setsockopt(socket.SOL_SOCKET, exclusive, 1)
        sock.bind((host, port))
        sock.setblocking(False)
    except BaseException:
        sock.close()
        raise
    return sock


def is_loopback_host(host: str) -> bool:
    """True for addresses that only this laptop can reach (127.x, ::1, localhost)."""
    text = str(host or "").strip().strip("[]")
    if text.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(text.split("%")[0]).is_loopback
    except ValueError:
        return False


def setup_gate_applies(args: argparse.Namespace) -> bool:
    """Should startup check the firewall before listening for phones?"""
    if getattr(args, "selftest", False):
        return False
    if os.environ.get(TEST_SETUP_GATE_ENV) == "1":
        return True
    return not is_loopback_host(getattr(args, "host", "0.0.0.0"))


def write_text_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


# --------------------------------------------------------------------------- logging

class _NoSecretsFilter(logging.Filter):
    """Last line of defence: never let a panel secret reach the log file."""

    def __init__(self) -> None:
        super().__init__()
        self.secrets: list[str] = []

    def filter(self, record: logging.LogRecord) -> bool:
        if self.secrets:
            try:
                message = record.getMessage()
            except Exception:
                return True
            if any(s in message for s in self.secrets):
                for s in self.secrets:
                    message = message.replace(s, "<secret>")
                record.msg, record.args = message, None
        return True


_secret_filter = _NoSecretsFilter()
_our_handlers: list[logging.Handler] = []


def setup_logging(console: bool) -> None:
    """Rotating log file (1 MB × 3) in the data folder, plus stderr when useful."""
    teardown_logging()
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    formatter = logging.Formatter(_LOG_FORMAT)
    handlers: list[logging.Handler] = []
    try:
        handlers.append(logging.handlers.RotatingFileHandler(
            log_path(), maxBytes=1_000_000, backupCount=3, encoding="utf-8", delay=True))
    except OSError as exc:  # e.g. folder not writable: keep going without a file log
        print(f"PhoneCam: can't write the log file: {exc}", file=sys.stderr)
    if console and sys.stderr is not None:
        handlers.append(logging.StreamHandler(sys.stderr))
    for handler in handlers:
        handler.setFormatter(formatter)
        handler.addFilter(_secret_filter)
        root.addHandler(handler)
        _our_handlers.append(handler)
    # aiohttp's access log would record request lines, including /?k=<secret>.
    logging.getLogger("aiohttp.access").setLevel(logging.WARNING)

    def excepthook(exc_type, exc, tb) -> None:
        if issubclass(exc_type, KeyboardInterrupt):
            return
        log.critical("Unhandled error", exc_info=(exc_type, exc, tb))

    def thread_excepthook(hook_args: threading.ExceptHookArgs) -> None:
        if hook_args.exc_type is SystemExit:
            return
        log.error("Unhandled error in thread %s",
                  hook_args.thread.name if hook_args.thread else "?",
                  exc_info=(hook_args.exc_type, hook_args.exc_value, hook_args.exc_traceback))

    sys.excepthook = excepthook
    threading.excepthook = thread_excepthook


def teardown_logging() -> None:
    root = logging.getLogger()
    while _our_handlers:
        handler = _our_handlers.pop()
        root.removeHandler(handler)
        try:
            handler.close()
        except Exception:
            pass


# --------------------------------------------------------------------------- the app

class PhoneCamApp:
    """Owns every running part. Lives on the asyncio loop in the main thread."""

    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.loop = asyncio.get_running_loop()
        self.stop_event = asyncio.Event()
        self.state = AppState()
        self.cfg: Config | None = None
        self.hostname = socket.gethostname()
        self.cert: Any = None
        self.output: Any = None
        self.hub: Any = None
        self.tray: Any = None
        self.phone_runner: Any = None
        self.panel_runner: Any = None
        self.phone_ok = False
        self.panel_port = 0
        self.panel_url: str | None = None
        self.camera_control: Any = None        # panel_server.CameraControl (for the tray)
        self._card_key: object = object()      # sentinel: no card rendered yet
        self._refresh_task: asyncio.Task | None = None
        # First-run gating: True while the phone server waits for setup.
        self.setup_gated = False
        # True while the start-up firewall check runs (the panel says "Checking…").
        self.setup_checking = False
        self._phone_lock = asyncio.Lock()
        self._phone_started = False            # a bind was attempted (ok or not)
        self._frames: Any = None
        self._security: Any = None
        self._card_task: asyncio.Task | None = None
        self._gate_task: asyncio.Task | None = None

    # ------------------------------------------------------------------ control
    def request_quit(self) -> None:
        """Thread-safe: ask the app to shut down."""
        try:
            self.loop.call_soon_threadsafe(self.stop_event.set)
        except RuntimeError:
            pass   # loop already closed

    def request_open_panel(self) -> None:
        """Thread-safe: open the control panel window."""
        try:
            self.loop.call_soon_threadsafe(self.open_panel)
        except RuntimeError:
            pass

    def open_panel(self) -> None:
        if self.panel_url:
            self.loop.run_in_executor(None, system.open_app_window, self.panel_url)

    def needs_setup(self) -> bool:
        """Cheap (any thread): is the phone server waiting for first-run setup?"""
        return self.setup_gated and not self._phone_started

    def checking_setup(self) -> bool:
        """Cheap (any thread): is the start-up firewall check still running?"""
        return self.setup_checking and not self._phone_started

    def child_args(self) -> list[str]:
        """Flags of this run that a PhoneCam it starts (the panel's uninstaller) gets too.
        Normal starts have none of these (at most --minimized), so the uninstaller runs
        as usual; a test copy (--no-tray --port 18443 --host 127.0.0.1) hands them on,
        so every PhoneCam process of a test is started with the test's flags."""
        args = self.args
        flags: list[str] = []
        if getattr(args, "no_tray", False):
            flags.append("--no-tray")
        if getattr(args, "minimized", False):
            flags.append("--minimized")
        if getattr(args, "port", None):
            flags += ["--port", str(args.port)]
        host = getattr(args, "host", "0.0.0.0")
        if host and host != "0.0.0.0":
            flags += ["--host", str(host)]
        return flags

    def notify(self, text: str) -> None:
        """Best-effort message to the laptop's user (tray balloon); any thread."""
        log.info("Notification: %s", text)
        tray = self.tray
        if tray is not None:
            tray.notify(text)

    def laptop_camera_off(self) -> bool:
        """Cheap: are the built-in cameras off (phone is the default camera)?"""
        control = self.camera_control
        try:
            if control is not None:
                return bool(control.is_default())
            return bool(self.cfg and self.cfg.disabled_cameras)
        except Exception:
            return False

    def _restore_camera_blocking(self, confirm: bool) -> tuple[bool, str]:
        """Worker thread: turn the built-in camera back on through the panel's logic
        (same lock as the panel's settings; may show a UAC prompt)."""
        if self.camera_control is None:
            return False, "PhoneCam isn't ready yet."
        future = asyncio.run_coroutine_threadsafe(
            self.camera_control.set_default(False, confirm), self.loop)
        return future.result()

    def request_restore_camera(self) -> None:
        """Tray menu "Turn the laptop camera back on" (tray thread)."""
        def work() -> None:
            try:
                ok, message = self._restore_camera_blocking(confirm=True)
            except Exception as exc:
                log.exception("Turning the laptop camera back on failed")
                ok, message = False, f"PhoneCam couldn't turn the camera back on ({exc})."
            if ok:
                self.notify(message)
            else:
                system.message_box(APP_NAME, message, True)
        threading.Thread(target=work, name="restore-camera", daemon=True).start()

    def request_quit_from_tray(self) -> None:
        """Tray "Quit PhoneCam": if the laptop camera is off, offer to turn it back
        on first, so quitting never silently leaves the laptop without a camera."""
        if not self.laptop_camera_off():
            self.request_quit()
            return

        def work() -> None:
            answer = system.ask_yes_no_cancel(APP_NAME, QUIT_CAMERA_QUESTION)
            if answer == "cancel":
                return
            if answer == "yes":
                try:
                    # PhoneCam's own box was just answered: no second confirmation.
                    ok, message = self._restore_camera_blocking(confirm=False)
                except Exception as exc:
                    log.exception("Turning the laptop camera back on failed")
                    ok, message = False, str(exc)
                if not ok:
                    system.message_box(APP_NAME, f"{message}\n\nPhoneCam is still running, so "
                                                 "you can try again from its window or tray menu.",
                                       True)
                    return
            self.request_quit()
        threading.Thread(target=work, name="tray-quit", daemon=True).start()

    # ------------------------------------------------------------------ startup
    async def start(self) -> None:
        # Imported here so `import phonecam.app` stays light (and testable with fakes).
        from . import frames, panel_server, phone_server, security, vcam
        from aiohttp import web

        args = self.args
        if getattr(args, "unknown", None):
            log.warning("Ignoring unknown command-line arguments: %s", " ".join(args.unknown))

        cfg = self.cfg = load_config()
        if args.port:
            cfg.port = args.port            # this run only; never saved
        log.info("PhoneCam %s starting (port %d, %dx%d @ %d fps, data in %s)",
                 __version__, cfg.port, cfg.width, cfg.height, cfg.fps, data_dir())
        if system.is_elevated():
            log.warning("PhoneCam is running as administrator. It doesn't need to: start it "
                        "from the Start menu or its desktop icon instead.")

        devices = security.DeviceStore(devices_path())
        pairing = security.PairingManager(devices)
        self.cert = await asyncio.to_thread(security.ensure_certificate, data_dir(), self.hostname)
        log.info("Certificate fingerprint %s", self.cert.fingerprint)
        self._frames, self._security = frames, security

        # Virtual camera first, so video apps see PhoneCam's picture as soon as possible.
        urls = await asyncio.to_thread(self._current_phone_urls)
        self.state.set_phone_urls(urls)
        self.output = vcam.VCamOutput(cfg.width, cfg.height, cfg.fps, self.state)
        await self._render_cards(urls[0] if urls else None, frames,
                                 webcam_off=bool(cfg.disabled_cameras))
        self.output.start()
        sink = vcam.VideoSink(self.output, self.state, cfg.width, cfg.height)

        # Phone server (HTTPS). If the port is taken, keep going so the panel can explain.
        # Default: only the phone whose hotspot this laptop is on; the panel setting
        # "Allow phones on the same Wi-Fi" (cfg.allow_lan) widens it at once.
        peer_filter = security.PeerFilter(allow_subnet=lambda: bool(cfg.allow_lan))
        phone_app = phone_server.build_phone_app(
            state=self.state, devices=devices, pairing=pairing, sink=sink,
            peer_filter=peer_filter, cfg=cfg, hostname=self.hostname, notify=self.notify)
        self.hub = phone_app["hub"]
        self.phone_runner = web.AppRunner(phone_app, access_log=None, handle_signals=False,
                                          shutdown_timeout=SHUTDOWN_TIMEOUT)
        await self.phone_runner.setup()
        # First-run gating: never listen for phones while Windows Firewall would block
        # them (listening would make Windows ask its own firewall question). The check
        # takes several seconds, so it runs after the camera and panel are up.
        gate = setup_gate_applies(args)
        if not gate:
            await self.start_phone_server()

        # Control panel (loopback only, random port).
        secret = secrets.token_urlsafe(32)
        _secret_filter.secrets.append(secret)
        panel_sock = bind_socket("127.0.0.1", 0)
        self.panel_port = panel_sock.getsockname()[1]
        panel_app = panel_server.build_panel_app(
            state=self.state, cfg=cfg, devices=devices, pairing=pairing, hub=self.hub,
            cert=self.cert, secret=secret, hostname=self.hostname,
            get_port=lambda: self.panel_port, on_quit=self.request_quit,
            setup_hooks=panel_server.SetupHooks(gated=self.needs_setup,
                                                checking=self.checking_setup,
                                                on_setup_ok=self.setup_finished,
                                                start_anyway=self.start_without_setup,
                                                child_args=self.child_args))
        self.camera_control = panel_app.get(panel_server.CAMERA_CONTROL)
        self.panel_runner = web.AppRunner(panel_app, access_log=None, handle_signals=False,
                                          shutdown_timeout=SHUTDOWN_TIMEOUT)
        await self.panel_runner.setup()
        await web.SockSite(self.panel_runner, panel_sock).start()
        self.panel_url = f"http://127.0.0.1:{self.panel_port}/?k={secret}"
        write_text_atomic(panel_url_path(), self.panel_url)
        log.info("Control panel listening on 127.0.0.1:%d", self.panel_port)

        if not args.no_tray and not args.selftest:
            try:
                from .tray import Tray
                self.tray = Tray(self.state, on_open=self.request_open_panel,
                                 on_quit=self.request_quit_from_tray,
                                 on_restore_camera=self.request_restore_camera,
                                 camera_off=self.laptop_camera_off,
                                 needs_setup=self.needs_setup)
                self.tray.start()
            except Exception:
                log.exception("The tray icon could not be shown")
                self.tray = None

        opened = False
        if not args.selftest and not args.minimized and cfg.open_panel_on_start:
            self.open_panel()
            opened = True

        if gate:
            self.setup_checking = True
            self._gate_task = asyncio.create_task(self._gate_then_listen(panel_open=opened),
                                                  name="setup-gate")
        self._refresh_task = asyncio.create_task(self._refresh_loop(frames), name="url-refresh")

    async def _gate_then_listen(self, panel_open: bool) -> None:
        """Check Windows Firewall, then listen for phones, or wait for setup."""
        assert self.cfg is not None
        try:
            status = await asyncio.to_thread(system.setup_status_sync, self.cfg.port,
                                             SETUP_CHECK_TIMEOUT)
            if not status.get("known") and not self._phone_started:
                # A busy laptop (or Defender scanning a new PhoneCam.exe) can make the
                # check slow: give it one more, longer try before deciding.
                log.info("Firewall check didn't finish (%s); trying once more",
                         status.get("message"))
                status = await asyncio.to_thread(system.setup_status_sync, self.cfg.port,
                                                 SETUP_RETRY_TIMEOUT)
        finally:
            self.setup_checking = False
        if self._phone_started:          # setup or "Start without it" was quicker
            return
        if status.get("phone_can_connect") is True:
            await self.start_phone_server()
            return
        # Blocked, or still unknown: wait for setup rather than listen and let Windows ask
        # its own firewall question (whose default answer blocks the phone on a hotspot).
        # The panel offers Finish setup and "Start without it".
        self.setup_gated = True
        if status.get("known"):
            log.warning("Windows Firewall isn't set up for PhoneCam yet (%s); waiting for "
                        "setup before listening for phones", status.get("message"))
        else:
            log.warning("Couldn't check Windows Firewall (%s); waiting for setup before "
                        "listening for phones", status.get("message"))
        await self._refresh_cards_now()
        self.notify(SETUP_NOTIFICATION)
        # Setup can't wait for a tray click: show the panel even with --minimized.
        if os.environ.get(TEST_SETUP_GATE_ENV) == "1":
            log.info("Setup needed: the control panel would open now (not opened: %s=1)",
                     TEST_SETUP_GATE_ENV)
        elif not panel_open:
            self.open_panel()

    async def start_phone_server(self, from_panel: bool = False) -> tuple[bool, str]:
        """Listen for phones (once). Returns (ok, message); never raises OSError."""
        from aiohttp import web
        async with self._phone_lock:
            if self._phone_started:
                if self.phone_ok:
                    return True, "PhoneCam is already waiting for your phone."
                return False, self.state.snapshot().get("server_error") or \
                    "PhoneCam couldn't start its phone connection."
            assert self.cfg is not None and self.phone_runner is not None
            cfg, args = self.cfg, self.args
            self._phone_started = True
            try:
                sock = bind_socket(args.host, cfg.port)
                site = web.SockSite(self.phone_runner, sock,
                                    ssl_context=self._security.make_ssl_context(self.cert))
                await site.start()
                self.phone_ok = True
                log.info("Phone server listening on port %d", cfg.port)
                return True, "PhoneCam is now waiting for your phone."
            except OSError as exc:
                message = port_error_message(cfg.port, exc)
                log.error("Phone server could not start: %s", exc)
                self.state.set_server_error(message)
                if not args.selftest and not from_panel:
                    threading.Thread(target=system.message_box, args=(APP_NAME, message, True),
                                     name="message-box", daemon=True).start()
                return False, message
            finally:
                if self.setup_gated and self.output is not None:
                    # The waiting picture no longer has to say "finish setup".
                    self._card_task = self.loop.create_task(self._refresh_cards_now())

    async def setup_finished(self) -> tuple[bool, str]:
        """The panel's setup succeeded: start listening if that was waiting for it."""
        if self._phone_started:
            return True, ""     # listening already (a bind error is shown by the panel)
        log.info("Setup finished; starting the phone server")
        return await self.start_phone_server(from_panel=True)

    async def start_without_setup(self) -> tuple[bool, str]:
        """The panel's "Start without it": listen now; Windows may ask its own question."""
        if self._phone_started:
            return self.phone_ok, ("PhoneCam is already waiting for your phone." if self.phone_ok
                                   else self.state.snapshot().get("server_error") or "")
        log.info("Starting the phone server without setup (the user chose to)")
        ok, message = await self.start_phone_server(from_panel=True)
        return ok, START_ANYWAY_MESSAGE if ok else message

    async def _refresh_cards_now(self) -> None:
        try:
            urls = self.state.snapshot().get("phone_urls") or []
            await self._render_cards(urls[0] if urls else None, self._frames, only_waiting=True,
                                     webcam_off=self.laptop_camera_off(),
                                     setup_needed=self.needs_setup())
        except Exception:
            log.exception("Updating the waiting picture failed")

    # ------------------------------------------------------------------ periodic work
    def _current_phone_urls(self) -> list[str]:
        from . import security
        try:
            primary = security.primary_ipv4()
            ips = [str(item["ip"]) for item in security.list_local_ipv4()]
        except Exception as exc:
            log.warning("Could not read local addresses: %s", exc)
            return []
        ordered = ([primary] if primary else []) + ips
        assert self.cfg is not None
        return phone_urls(ordered, self.cfg.port)

    async def _render_cards(self, url: str | None, frames: Any, only_waiting: bool = False,
                            webcam_off: bool = False, setup_needed: bool = False) -> None:
        key = (url, webcam_off, setup_needed)
        if key == self._card_key:
            return
        assert self.cfg is not None and self.output is not None
        cfg = self.cfg
        texts = card_texts(url, webcam_off, setup_needed)
        for mode in (("waiting",) if only_waiting else ("waiting", "paused")):
            title, lines = texts[mode]
            try:
                card = await asyncio.to_thread(frames.render_card, cfg.width, cfg.height,
                                               title, lines)
                self.output.set_card(mode, card)
            except Exception:   # the output falls back to its built-in cards
                log.exception("Could not draw the %s picture", mode)
        self._card_key = key

    async def _refresh_loop(self, frames: Any) -> None:
        while True:
            await asyncio.sleep(URL_REFRESH_SECONDS)
            try:
                urls = await asyncio.to_thread(self._current_phone_urls)
                self.state.set_phone_urls(urls)
                key = (urls[0] if urls else None, self.laptop_camera_off(), self.needs_setup())
                if key != self._card_key:
                    log.info("Phone address or camera setting changed; updating the waiting picture")
                    await self._render_cards(key[0], frames, only_waiting=True, webcam_off=key[1],
                                             setup_needed=key[2])
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Refreshing the phone address failed")

    # ------------------------------------------------------------------ run / stop
    async def run(self) -> int:
        try:
            await self.start()
            if self.args.selftest:
                try:
                    await asyncio.wait_for(self.stop_event.wait(), SELFTEST_SECONDS)
                except asyncio.TimeoutError:
                    pass
                return self._selftest_report()
            await self.stop_event.wait()
            return 0
        except asyncio.CancelledError:
            log.info("Interrupted")
            return 0
        finally:
            await self.shutdown()

    def _selftest_report(self) -> int:
        snap = self.state.snapshot()
        vcam_ok = bool(snap["vcam"].get("ok"))
        ok = self.phone_ok and vcam_ok
        report = {
            "ok": ok,
            "version": __version__,
            "phone_server": {"ok": self.phone_ok, "port": self.cfg.port if self.cfg else None,
                             "error": snap.get("server_error")},
            "virtual_camera": snap["vcam"],
            "panel": {"ok": bool(self.panel_port), "port": self.panel_port},
            "phone_urls": snap.get("phone_urls", []),
            "cert_fingerprint": getattr(self.cert, "fingerprint", None),
            "data_dir": str(data_dir()),
        }
        text = json.dumps(report, indent=2)
        print(text, flush=True)   # no-op when there is no console (PhoneCam.exe)
        out = getattr(self.args, "selftest_out", None)
        if out:
            try:
                Path(out).write_text(text, encoding="utf-8")
            except OSError as exc:
                log.error("Could not write the self-test report to %s: %s", out, exc)
        log.info("Self-test %s", "passed" if ok else "failed")
        return 0 if ok else 1

    async def shutdown(self) -> None:
        log.info("Shutting down")
        for task in (self._gate_task, self._refresh_task):
            if task is None:
                continue
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        if self.hub is not None:
            try:
                await asyncio.wait_for(self.hub.close_all("bye"), SHUTDOWN_TIMEOUT)
            except Exception as exc:
                log.warning("Closing phone connections: %s", exc)
        for runner in (self.phone_runner, self.panel_runner):
            if runner is not None:
                try:
                    await runner.cleanup()
                except Exception:
                    log.exception("Stopping a web server failed")
        if self.output is not None:
            try:
                await asyncio.to_thread(self.output.stop)
            except Exception:
                log.exception("Stopping the virtual camera failed")
        if self.tray is not None:
            try:
                await asyncio.to_thread(self.tray.stop)
            except Exception:
                log.exception("Removing the tray icon failed")
        if self.panel_url is not None:
            try:
                path = panel_url_path()
                if path.read_text(encoding="utf-8").strip() == self.panel_url:
                    path.unlink()
            except OSError:
                pass
        log.info("PhoneCam stopped")


def _loop_exception_handler(loop: asyncio.AbstractEventLoop, context: dict) -> None:
    exc = context.get("exception")
    # Phones vanishing mid-handshake (Wi-Fi drops) are normal; keep them quiet.
    if isinstance(exc, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError)):
        log.debug("Connection error: %s", exc)
        return
    log.error("Unexpected error: %s", context.get("message"), exc_info=exc)


async def _async_main(args: argparse.Namespace) -> int:
    asyncio.get_running_loop().set_exception_handler(_loop_exception_handler)
    return await PhoneCamApp(args).run()


# --------------------------------------------------------------------------- entry points

def _open_running_instance() -> None:
    """Another PhoneCam is running: show its control panel instead of starting again."""
    path = panel_url_path()
    deadline = time.monotonic() + 10.0      # it may still be starting up
    while True:
        try:
            url = path.read_text(encoding="utf-8").strip()
        except OSError:
            url = ""
        if url.startswith("http://127.0.0.1:"):
            system.open_app_window(url)
            return
        if time.monotonic() >= deadline:
            break
        time.sleep(0.25)
    system.message_box(APP_NAME, "PhoneCam is already running. Look for its camera icon near "
                                 "the clock (click the ^ arrow there to see hidden icons).")


def _instance_running() -> bool:
    """Is a normal PhoneCam running? (it holds the single-instance mutex)"""
    lock = system.acquire_single_instance(INSTANCE_MUTEX)
    if lock is None:
        return True
    release = getattr(lock, "release", None)
    if callable(release):
        release()
    return False


def _uninstall_main() -> int:
    """``PhoneCam --uninstall`` (Settings > Apps, or the panel's button)."""
    lock = system.acquire_single_instance(UNINSTALL_MUTEX)
    if lock is None:
        return 0                          # its boxes are already on screen
    try:
        setup_logging(console=False)
        log.info("PhoneCam %s uninstall started", __version__)
        return system.run_uninstall(instance_running=_instance_running,
                                    close_logs=teardown_logging)
    except Exception as exc:
        log.critical("Uninstall stopped because of an unexpected error", exc_info=True)
        system.message_box(APP_NAME, f"PhoneCam couldn't finish uninstalling:\n\n{exc}", True)
        return 1
    finally:
        teardown_logging()
        release = getattr(lock, "release", None)
        if callable(release):
            release()


def main(argv: list[str] | None = None) -> int:
    """Run PhoneCam. Returns the process exit code."""
    try:
        args = parse_args(argv)
    except SystemExit as exc:            # --help or a bad --port value
        return exc.code if isinstance(exc.code, int) else 2

    if args.write_icon:
        from .tray import write_ico
        try:
            write_ico(Path(args.write_icon))
            return 0
        except Exception as exc:
            print(f"PhoneCam couldn't write the icon: {exc}", file=sys.stderr)
            return 1

    if args.uninstall:
        return _uninstall_main()

    lock = system.acquire_single_instance(SELFTEST_MUTEX if args.selftest else INSTANCE_MUTEX)
    if lock is None:
        if args.selftest:
            print(json.dumps({"ok": False, "error": "Another PhoneCam self-test is running."}))
            return 1
        _open_running_instance()
        return 0

    try:
        setup_logging(console=bool(args.selftest or (sys.stderr is not None and sys.stderr.isatty())))
        return asyncio.run(_async_main(args))
    except KeyboardInterrupt:
        return 0
    except Exception as exc:
        log.critical("PhoneCam stopped because of an unexpected error", exc_info=True)
        if not args.selftest:
            system.message_box(APP_NAME, f"PhoneCam stopped because of an unexpected error:\n\n{exc}\n\n"
                                         f"Details are in {log_path()}.", True)
        return 1
    finally:
        teardown_logging()
        release = getattr(lock, "release", None)
        if callable(release):
            release()


def run_and_exit(argv: list[str] | None = None) -> None:
    """Entry point for launchers: run, then end the process even if some library
    left a non-daemon thread behind (e.g. a UAC prompt nobody answered)."""
    code = main(argv)
    for stream in (sys.stdout, sys.stderr):
        try:
            if stream is not None:
                stream.flush()
        except Exception:
            pass
    logging.shutdown()
    os._exit(code)
