"""Tests for phonecam.app: argument parsing, helpers and whole-app runs.

The whole-app tests replace security / vcam / frames / phone_server with small
fakes, so they don't depend on OBS, certificates or the network, and they never
show a tray icon, a window or a message box. They listen only on 127.0.0.1
(``--host 127.0.0.1``), so Windows never asks a firewall question.
"""

from __future__ import annotations

import errno
import http.client
import json
import socket
import ssl
import sys
import threading
import time
import types
import uuid
import warnings
from pathlib import Path

import pytest
from aiohttp import web

import phonecam
from phonecam import app, system
from phonecam.config import log_path, panel_url_path

SECRET = "app-test-secret-abcdefghijklmnopqrstuvwxyz012345"
LOOPBACK = ["--host", "127.0.0.1"]
SETUP_OK = {"known": True, "firewall_ok": True, "phone_can_connect": True, "block_rules": [],
            "group_rules": 1, "camera_name": None, "camera_installed": False,
            "shortcuts": {"start_menu": True, "desktop": False, "startup": False},
            "programs": [], "message": "ok", "fake": False}


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("PHONECAM_DATA_DIR", str(tmp_path))
    # Nothing in these tests may touch the desktop.
    monkeypatch.setattr(system, "message_box",
                        lambda *a, **k: pytest.fail(f"message box shown: {a}"))
    monkeypatch.setattr(system, "open_app_window",
                        lambda url: pytest.fail("panel window opened"))
    monkeypatch.setattr(app, "SELFTEST_MUTEX", f"Local\\PhoneCamTest-{uuid.uuid4().hex}")
    monkeypatch.setattr(app, "INSTANCE_MUTEX", f"Local\\PhoneCamTest-{uuid.uuid4().hex}")
    monkeypatch.setattr(app, "SELFTEST_SECONDS", 0.3)
    # The panel's background lookups would otherwise run real PowerShell/netsh.
    monkeypatch.setattr(system, "wifi_ssid", lambda: "Test Wi-Fi")
    monkeypatch.setattr(system, "list_builtin_cameras", lambda max_age=None: [])
    monkeypatch.setattr(system, "firewall_status", lambda port: {"ok": True, "message": "ok"})
    monkeypatch.setattr(system, "autostart_enabled", lambda: False)
    monkeypatch.setattr(system, "setup_status", lambda port: dict(SETUP_OK))
    monkeypatch.setattr(system, "setup_status_sync",
                        lambda port, timeout=20.0, fresh=False: dict(SETUP_OK))
    monkeypatch.setattr(app, "UNINSTALL_MUTEX", f"Local\\PhoneCamTest-{uuid.uuid4().hex}")
    for name in (app.TEST_SETUP_GATE_ENV, system.FAKE_ELEVATION_ENV, system.TEST_DIALOGS_ENV):
        monkeypatch.delenv(name, raising=False)
    # Keep the real hooks: setup_logging replaces them.
    monkeypatch.setattr(sys, "excepthook", sys.excepthook)
    monkeypatch.setattr(threading, "excepthook", threading.excepthook)


# --------------------------------------------------------------------------- arguments

def test_parse_defaults():
    args = app.parse_args([])
    assert (args.minimized, args.no_tray, args.port, args.write_icon, args.selftest,
            args.detached) == (False, False, None, None, False, False)
    assert args.unknown == []


def test_parse_flags():
    args = app.parse_args(["--minimized", "--no-tray", "--port", "18443", "--selftest",
                           "--detached", "--write-icon", r"C:\x\PhoneCam.ico"])
    assert args.minimized and args.no_tray and args.selftest and args.detached
    assert args.port == 18443
    assert args.write_icon == r"C:\x\PhoneCam.ico"


def test_unknown_arguments_are_ignored():
    args = app.parse_args(["--minimized", "--something-new", "extra"])
    assert args.minimized
    assert args.unknown == ["--something-new", "extra"]


@pytest.mark.parametrize("bad", ["abc", "0", "70000"])
def test_bad_port_exits_with_usage_error(bad, capsys):
    assert app.main(["--port", bad]) == 2
    assert "port" in capsys.readouterr().err


def test_help_returns_zero(capsys):
    assert app.main(["--help"]) == 0
    assert "--selftest" in capsys.readouterr().out


def test_write_icon(tmp_path):
    target = tmp_path / "icons" / "PhoneCam.ico"
    assert app.main(["--write-icon", str(target)]) == 0
    data = target.read_bytes()
    assert data[:4] == b"\x00\x00\x01\x00"            # ICO header
    assert int.from_bytes(data[4:6], "little") >= 5   # several sizes


# --------------------------------------------------------------------------- helpers

def test_card_texts_with_url():
    cards = app.card_texts("https://10.42.7.35:8443/")
    assert cards["waiting"] == ("Waiting for your phone", [
        "On your phone, open PhoneCam (the app or this page):", "https://10.42.7.35:8443",
        "Keep PhoneCam running on your phone during the call."])
    assert cards["paused"] == ("Phone camera paused",
                               ["Open PhoneCam on your phone to continue."])


def test_card_texts_without_network():
    title, lines = app.card_texts(None)["waiting"]
    assert title == "Waiting for your phone"
    assert lines[1] == "connect this laptop to your phone's hotspot first"


def test_card_texts_say_when_the_laptop_camera_is_off():
    title, lines = app.card_texts("https://10.42.7.35:8443/", webcam_off=True)["waiting"]
    assert lines[:3] == ["On your phone, open PhoneCam (the app or this page):", "https://10.42.7.35:8443",
                         "Keep PhoneCam running on your phone during the call."]
    assert "own camera is turned off" in lines[3]
    assert "Make the phone my default camera" in lines[3]
    assert len(app.card_texts(None, webcam_off=False)["waiting"][1]) == 3


def test_phone_urls():
    assert app.phone_urls(["10.0.0.2", "", "10.0.0.2", "192.168.1.4"], 8443) == [
        "https://10.0.0.2:8443/", "https://192.168.1.4:8443/"]


def test_port_error_messages():
    in_use = OSError(errno.EADDRINUSE, "in use")
    assert "already being used" in app.port_error_message(8443, in_use)
    win_in_use = OSError(10048, "in use")
    assert "already being used" in app.port_error_message(8443, win_in_use)
    denied = OSError(errno.EACCES, "denied")
    assert "didn't let PhoneCam use port 8443" in app.port_error_message(8443, denied)


# --------------------------------------------------------------------------- whole app with fakes

class FakeHub:
    instances: list["FakeHub"] = []

    def __init__(self) -> None:
        self.closed: list[str] = []
        FakeHub.instances.append(self)

    async def kick_device(self, device_id: str, reason: str = "revoked") -> None:
        pass

    async def close_all(self, reason: str = "bye") -> None:
        self.closed.append(reason)


def make_fake_modules(vcam_ok: bool = True) -> dict[str, types.ModuleType]:
    security = types.ModuleType("phonecam.security")

    class DeviceStore:
        def __init__(self, path):
            self.path = path

        def list(self):
            return []

        def revoke(self, device_id):
            return False

    class PairingManager:
        def __init__(self, devices, ttl=600, clock=time.time):
            pass

        def current(self):
            return "CODE", time.time() + 600

        def peek(self):
            return self.current()

        def rotate(self, ttl=None):
            return self.current()

    class PeerFilter:
        instances: list = []

        def __init__(self, allow_subnet=False):
            self.allow_subnet = allow_subnet
            PeerFilter.instances.append(self)

        def is_allowed(self, ip):
            return True

    security.DeviceStore = DeviceStore
    security.PairingManager = PairingManager
    security.PeerFilter = PeerFilter
    security.ensure_certificate = lambda directory, hostname: types.SimpleNamespace(
        fingerprint="AA:BB", cert_path=None, key_path=None)
    security.make_ssl_context = lambda cert: ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    security.primary_ipv4 = lambda: "10.9.8.7"
    security.list_local_ipv4 = lambda: [{"ip": "10.9.8.7", "netmask": "255.255.255.0",
                                         "interface": "Wi-Fi"}]

    vcam = types.ModuleType("phonecam.vcam")

    class VCamOutput:
        instances: list = []

        def __init__(self, width, height, fps, state):
            self.state, self.cards, self.stopped = state, {}, False
            self.size = (width, height, fps)
            VCamOutput.instances.append(self)

        def start(self):
            self.state.set_vcam(ok=vcam_ok, error=None if vcam_ok else "OBS is using it",
                                width=self.size[0], height=self.size[1], fps=self.size[2])

        def set_card(self, mode, nv12):
            self.cards[mode] = nv12

        def submit(self, nv12):
            pass

        def stop(self):
            self.stopped = True

    class VideoSink:
        def __init__(self, output, state, width, height):
            pass

    vcam.VCamOutput = VCamOutput
    vcam.VideoSink = VideoSink
    vcam.virtual_camera_name = lambda: "OBS Virtual Camera"

    frames = types.ModuleType("phonecam.frames")
    frames.render_card = lambda w, h, title, lines: ("card", title, tuple(lines))

    phone_server = types.ModuleType("phonecam.phone_server")

    def build_phone_app(*, state, devices, pairing, sink, peer_filter, cfg, hostname,
                        notify=None):
        assert callable(notify)
        application = web.Application()
        with warnings.catch_warnings():          # the contract uses a plain "hub" key
            warnings.simplefilter("ignore", web.NotAppKeyWarning)
            application["hub"] = FakeHub()
        return application

    phone_server.build_phone_app = build_phone_app
    return {"security": security, "vcam": vcam, "frames": frames, "phone_server": phone_server}


@pytest.fixture
def running_apps(monkeypatch) -> list:
    """Every PhoneCamApp created during the test (lets a failing test stop it)."""
    apps: list = []
    original_init = app.PhoneCamApp.__init__

    def init(self, args):
        original_init(self, args)
        apps.append(self)

    monkeypatch.setattr(app.PhoneCamApp, "__init__", init)
    return apps


def run_main_with_watchdog(argv: list[str], apps: list, errors: list, limit: float = 20.0) -> int:
    """Run app.main(); if a helper thread failed or it takes too long, make it quit
    so a broken test fails instead of hanging the whole test run."""
    done = threading.Event()

    def watchdog() -> None:
        deadline = time.monotonic() + limit
        while not done.wait(0.1):
            if errors or time.monotonic() > deadline:
                if not errors:
                    errors.append(AssertionError("app did not quit in time"))
                for running in apps:
                    running.request_quit()
                return

    threading.Thread(target=watchdog, daemon=True).start()
    try:
        return app.main(argv)
    finally:
        done.set()


@pytest.fixture
def fakes(monkeypatch, running_apps):
    FakeHub.instances.clear()
    modules = make_fake_modules()
    for name, module in modules.items():
        monkeypatch.setitem(sys.modules, f"phonecam.{name}", module)
        monkeypatch.setattr(phonecam, name, module, raising=False)
    monkeypatch.setattr(app.secrets, "token_urlsafe", lambda n=32: SECRET)
    return modules


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_selftest_with_fakes(fakes, capsys):
    port = free_port()
    code = app.main(["--selftest", "--port", str(port), *LOOPBACK])
    report = json.loads(capsys.readouterr().out)
    assert code == 0, report
    assert report["ok"] is True
    assert report["phone_server"] == {"ok": True, "port": port, "error": None}
    assert report["virtual_camera"]["ok"] is True
    assert report["panel"]["ok"] is True and report["panel"]["port"] > 0
    assert report["phone_urls"] == [f"https://10.9.8.7:{port}/"]
    assert report["cert_fingerprint"] == "AA:BB"

    output = fakes["vcam"].VCamOutput.instances[-1]
    assert output.stopped
    assert output.cards["waiting"] == ("card", "Waiting for your phone", (
        "On your phone, open PhoneCam (the app or this page):", f"https://10.9.8.7:{port}",
        "Keep PhoneCam running on your phone during the call."))
    assert output.cards["paused"][1] == "Phone camera paused"
    assert FakeHub.instances[-1].closed == ["bye"]
    assert not panel_url_path().exists()              # removed on exit
    # Hotspot-only by default; the setting is read live (a callable), not copied once.
    peer_filter = fakes["security"].PeerFilter.instances[-1]
    assert callable(peer_filter.allow_subnet) and peer_filter.allow_subnet() is False
    log_text = log_path().read_text(encoding="utf-8")
    assert "Self-test passed" in log_text
    assert SECRET not in log_text                     # never log the panel secret


def test_selftest_fails_when_virtual_camera_is_unavailable(monkeypatch, capsys):
    modules = make_fake_modules(vcam_ok=False)
    for name, module in modules.items():
        monkeypatch.setitem(sys.modules, f"phonecam.{name}", module)
        monkeypatch.setattr(phonecam, name, module, raising=False)
    code = app.main(["--selftest", "--port", str(free_port()), *LOOPBACK])
    report = json.loads(capsys.readouterr().out)
    assert code == 1
    assert report["virtual_camera"]["error"] == "OBS is using it"


def test_port_in_use_keeps_panel_running_without_message_box(fakes, capsys):
    blocker = socket.socket()
    blocker.bind(("127.0.0.1", 0))
    blocker.listen(1)
    port = blocker.getsockname()[1]
    try:
        code = app.main(["--selftest", "--port", str(port), *LOOPBACK])
    finally:
        blocker.close()
    report = json.loads(capsys.readouterr().out)
    assert code == 1
    assert report["phone_server"]["ok"] is False
    assert "already being used" in report["phone_server"]["error"]
    assert report["panel"]["ok"] is True              # the panel still came up


def _quit_via_panel(url: str) -> None:
    """Log in to the panel with its URL and press Quit, like the user would."""
    host_port = url.split("//", 1)[1].split("/", 1)[0]
    host, port = host_port.split(":")
    conn = http.client.HTTPConnection(host, int(port), timeout=5)
    conn.request("GET", "/" + url.split("/", 3)[3])
    resp = conn.getresponse()
    resp.read()
    assert resp.status == 303
    cookie = resp.getheader("Set-Cookie").split(";", 1)[0]
    conn.request("POST", "/api/quit", body="{}",
                 headers={"Cookie": cookie, "X-PhoneCam": "1", "Content-Type": "application/json"})
    resp = conn.getresponse()
    resp.read()
    assert resp.status == 200
    conn.close()


def test_normal_run_opens_panel_and_quits_from_it(fakes, monkeypatch, running_apps):
    opened: list[str] = []
    errors: list[BaseException] = []

    def fake_open(url: str) -> None:
        opened.append(url)
        try:
            assert url == panel_url_path().read_text(encoding="utf-8")
            _quit_via_panel(url)
        except BaseException as exc:  # reported by the main thread below
            errors.append(exc)

    monkeypatch.setattr(system, "open_app_window", fake_open)
    code = run_main_with_watchdog(["--no-tray", "--port", str(free_port()), *LOOPBACK],
                                  running_apps, errors)
    assert not errors, errors
    assert code == 0
    assert len(opened) == 1
    assert opened[0].startswith("http://127.0.0.1:") and opened[0].endswith(f"/?k={SECRET}")
    assert not panel_url_path().exists()


def test_minimized_run_does_not_open_panel(fakes, running_apps):
    errors: list[BaseException] = []

    def quitter() -> None:
        try:
            deadline = time.monotonic() + 15
            while not panel_url_path().exists():
                if time.monotonic() > deadline:
                    raise AssertionError("panel.url never appeared")
                time.sleep(0.05)
            _quit_via_panel(panel_url_path().read_text(encoding="utf-8"))
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=quitter, daemon=True)
    thread.start()
    code = run_main_with_watchdog(["--minimized", "--no-tray", "--detached", "--port",
                                   str(free_port()), *LOOPBACK], running_apps, errors)
    thread.join(5)
    assert not errors, errors
    assert code == 0


def test_second_instance_opens_running_panel(monkeypatch):
    opened: list[str] = []
    monkeypatch.setattr(system, "acquire_single_instance", lambda name=None: None)
    monkeypatch.setattr(system, "open_app_window", opened.append)
    panel_url_path().write_text("http://127.0.0.1:5555/?k=abc", encoding="utf-8")
    assert app.main([]) == 0
    assert opened == ["http://127.0.0.1:5555/?k=abc"]


def test_second_selftest_reports_busy(monkeypatch, capsys):
    monkeypatch.setattr(system, "acquire_single_instance", lambda name=None: None)
    assert app.main(["--selftest"]) == 1
    assert "self-test" in json.loads(capsys.readouterr().out)["error"]


def test_launcher_script_exists_and_detach_rules():
    launcher = Path(app.__file__).resolve().parent.parent / "PhoneCam.pyw"
    namespace: dict = {"__name__": "phonecam_launcher_test", "__file__": str(launcher)}
    exec(compile(launcher.read_text(encoding="utf-8"), str(launcher), "exec"), namespace)
    stays = namespace["_stays_in_console"]
    assert stays(["--selftest"]) and stays(["--detached"]) and stays(["--write-icon", "x.ico"])
    assert stays(["--write-icon=x.ico"])
    assert not stays([]) and not stays(["--minimized"])


def test_selftest_wires_the_real_modules(monkeypatch, capsys, running_apps):
    """Real security / phone_server / frames / panel; only the OBS output is faked,
    so the real virtual camera is never touched."""
    pytest.importorskip("phonecam.security")
    pytest.importorskip("phonecam.phone_server")
    pytest.importorskip("phonecam.frames")
    fake_vcam = make_fake_modules()["vcam"]
    monkeypatch.setitem(sys.modules, "phonecam.vcam", fake_vcam)
    monkeypatch.setattr(phonecam, "vcam", fake_vcam, raising=False)
    port = free_port()
    code = app.main(["--selftest", "--port", str(port), *LOOPBACK])
    report = json.loads(capsys.readouterr().out)
    assert code == 0, report
    assert report["phone_server"]["ok"] is True
    assert report["cert_fingerprint"].count(":") == 31          # SHA-256 as AB:CD:...
    output = fake_vcam.VCamOutput.instances[-1]
    assert output.cards["waiting"].shape == (720 * 3 // 2, 1280)  # real NV12 card
    assert output.stopped


# --------------------------------------------------------------------------- tray (fake pystray)

def test_icon_images():
    from phonecam.tray import make_icon_image
    idle, live = make_icon_image(64), make_icon_image(64, live=True)
    assert idle.size == (64, 64) and idle.mode == "RGBA"
    assert idle.getpixel((0, 0))[3] == 0                       # transparent corner
    r, g, b, a = live.getpixel((50, 48))                       # the green "live" dot
    assert g > 120 and r < 100 and a == 255
    assert idle.getpixel((50, 48)) != live.getpixel((50, 48))


def _fake_pystray() -> types.ModuleType:
    module = types.ModuleType("pystray")

    class MenuItem:
        def __init__(self, text, action, default=False, visible=True, **_kw):
            self.text, self.action, self.default = text, action, default
            self.visible = visible if callable(visible) else (lambda _item, v=visible: v)

    class Menu:
        def __init__(self, *items):
            self.items = items

    class Icon:
        instances: list = []

        def __init__(self, name, icon=None, title=None, menu=None):
            self.name, self.icon, self.menu = name, icon, menu
            self.titles = [title]
            self.visible = False
            self.stopped = threading.Event()
            Icon.instances.append(self)

        @property
        def title(self):
            return self.titles[-1]

        @title.setter
        def title(self, value):
            self.titles.append(value)

        def run(self, setup=None):
            setup(self)
            self.stopped.wait(10)

        def stop(self):
            self.stopped.set()

    module.MenuItem, module.Menu, module.Icon = MenuItem, Menu, Icon
    return module


def _wait_for(predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, "condition not reached"
        time.sleep(0.02)


def test_tray_menu_tooltip_and_stop(monkeypatch):
    from phonecam.state import AppState
    from phonecam.tray import Tray

    fake = _fake_pystray()
    monkeypatch.setitem(sys.modules, "pystray", fake)
    state = AppState()
    opened, quits = [], []
    tray = Tray(state, on_open=lambda: opened.append(1), on_quit=lambda: quits.append(1))
    tray.start()
    icon = fake.Icon.instances[-1]
    _wait_for(lambda: icon.visible)
    assert icon.title == "PhoneCam – waiting for your phone"
    open_item, quit_item = icon.menu.items
    assert (open_item.text, open_item.default) == ("Open PhoneCam", True)
    assert quit_item.text == "Quit PhoneCam"
    open_item.action()
    quit_item.action()
    assert opened == [1] and quits == [1]

    idle_image = icon.icon
    state.phone_connected("d1", "Pixel 8", "10.0.0.2")
    state.phone_update(paused=True)
    _wait_for(lambda: icon.title == "PhoneCam – phone connected, camera paused")
    state.phone_update(paused=False)
    state.frame_received(b"\xff\xd8jpeg", 640, 360)
    _wait_for(lambda: icon.title == "PhoneCam – streaming from Pixel 8")
    assert icon.icon is not idle_image                          # green-dot version
    # Frames stop: "streaming" goes stale without any notification; the tray notices.
    monkeypatch.setattr("phonecam.state.STALE_AFTER_S", 0.2)
    _wait_for(lambda: icon.title == "PhoneCam – phone connected, camera paused", timeout=4)
    assert icon.icon is idle_image

    tray.stop()
    assert icon.stopped.is_set()
    tray.stop()                                                 # idempotent


def test_tray_updates_are_throttled(monkeypatch):
    from phonecam.state import AppState
    from phonecam.tray import Tray

    fake = _fake_pystray()
    monkeypatch.setitem(sys.modules, "pystray", fake)
    state = AppState()
    tray = Tray(state, on_open=lambda: None, on_quit=lambda: None)
    tray.start()
    icon = fake.Icon.instances[-1]
    _wait_for(lambda: icon.visible)
    start = time.monotonic()
    while time.monotonic() - start < 1.5:                       # ~150 changes in 1.5 s
        state.phone_connected("d1", "Pixel", "10.0.0.2")
        state.phone_disconnected()
        time.sleep(0.01)
    tray.stop()
    changes = len(icon.titles) - 1
    assert changes <= 4, icon.titles                            # at most 2 per second


def test_tray_restore_item_and_notifications(monkeypatch):
    from phonecam.state import AppState
    from phonecam.tray import Tray

    fake = _fake_pystray()
    updates = []
    fake.Icon.update_menu = lambda self: updates.append(1)
    fake.Icon.notify = lambda self, text, title=None: self.__dict__.setdefault(
        "notes", []).append((text, title))
    monkeypatch.setitem(sys.modules, "pystray", fake)
    camera = {"off": False}
    restores = []
    tray = Tray(AppState(), on_open=lambda: None, on_quit=lambda: None,
                on_restore_camera=lambda: restores.append(1), camera_off=lambda: camera["off"])
    tray.start()
    icon = fake.Icon.instances[-1]
    _wait_for(lambda: icon.visible)
    open_item, restore_item, quit_item = icon.menu.items
    assert restore_item.text == "Turn the laptop camera back on"
    assert restore_item.visible(restore_item) is False            # hidden while the camera is on
    camera["off"] = True
    _wait_for(lambda: updates)                                     # menu rebuilt when it changes
    assert restore_item.visible(restore_item) is True
    restore_item.action()
    assert restores == [1]
    tray.notify("New phone paired: Pixel 8")
    assert icon.notes == [("New phone paired: Pixel 8", "PhoneCam")]
    tray.stop()
    tray.notify("after stop")                                      # harmless


def test_tray_quit_offers_to_turn_the_laptop_camera_back_on(monkeypatch):
    async def scenario(answer, camera_off=True, restore_ok=True, wait=1.0):
        running = app.PhoneCamApp(app.parse_args([]))
        calls, boxes, asked = [], [], []

        async def set_default(on, confirm):
            calls.append((on, confirm))
            return restore_ok, "Windows asked for permission and it was cancelled."
        running.camera_control = types.SimpleNamespace(
            is_default=lambda: camera_off, set_default=set_default, busy=lambda: False)
        monkeypatch.setattr(system, "ask_yes_no_cancel",
                            lambda title, text: asked.append(text) or answer)
        monkeypatch.setattr(system, "message_box", lambda *a, **k: boxes.append(a))
        running.request_quit_from_tray()
        try:
            await asyncio.wait_for(running.stop_event.wait(), wait)
            quit_ = True
        except asyncio.TimeoutError:
            quit_ = False
        return quit_, calls, len(boxes), len(asked)

    import asyncio
    assert asyncio.run(scenario("yes")) == (True, [(False, False)], 0, 1)
    assert asyncio.run(scenario("no")) == (True, [], 0, 1)
    assert asyncio.run(scenario("cancel", wait=0.5)) == (False, [], 0, 1)
    assert asyncio.run(scenario("yes", restore_ok=False, wait=0.5)) == (False, [(False, False)], 1, 1)
    assert asyncio.run(scenario("yes", camera_off=False)) == (True, [], 0, 0)   # nothing to ask


def test_tray_stop_before_start_is_harmless():
    from phonecam.state import AppState
    from phonecam.tray import Tray
    Tray(AppState(), on_open=lambda: None, on_quit=lambda: None).stop()


# --------------------------------------------------------------------------- first-run setup gating

BLOCKED = dict(SETUP_OK, firewall_ok=False, phone_can_connect=False,
               message="Windows Firewall would block your phone.")


@pytest.mark.parametrize("host, loopback", [
    ("127.0.0.1", True), ("127.5.5.5", True), ("::1", True), ("[::1]", True),
    ("localhost", True), ("0.0.0.0", False), ("::", False), ("10.0.0.5", False), ("", False),
    ("not an address", False)])
def test_is_loopback_host(host, loopback):
    assert app.is_loopback_host(host) is loopback


def test_setup_gate_applies(monkeypatch):
    assert app.setup_gate_applies(app.parse_args([])) is True                    # 0.0.0.0
    assert app.setup_gate_applies(app.parse_args(LOOPBACK)) is False
    assert app.setup_gate_applies(app.parse_args(["--selftest"])) is False
    monkeypatch.setenv(app.TEST_SETUP_GATE_ENV, "1")
    assert app.setup_gate_applies(app.parse_args(LOOPBACK)) is True              # test hook
    assert app.setup_gate_applies(app.parse_args(["--selftest", *LOOPBACK])) is False
    monkeypatch.setenv(app.TEST_SETUP_GATE_ENV, "yes")
    assert app.setup_gate_applies(app.parse_args(LOOPBACK)) is False


def test_card_texts_while_setup_is_needed():
    title, lines = app.card_texts("https://10.0.0.5:8443/", setup_needed=True)["waiting"]
    assert title == "Waiting for your phone"
    assert lines == [app.SETUP_CARD_LINE, "Then open PhoneCam on your phone (the app or this page):",
                     "https://10.0.0.5:8443"]


def test_parse_uninstall_flag():
    assert app.parse_args(["--uninstall"]).uninstall is True
    assert app.parse_args([]).uninstall is False
    # The test flags a PhoneCam hands on to its uninstaller are accepted (and ignored).
    args = app.parse_args(["--uninstall", "--no-tray", "--minimized", "--port", "18443",
                           "--host", "127.0.0.1"])
    assert args.uninstall and not args.unknown


def test_child_args_hand_on_only_the_test_flags():
    import asyncio

    async def flags(argv):
        return app.PhoneCamApp(app.parse_args(argv)).child_args()

    assert asyncio.run(flags([])) == []                                   # a normal start
    assert asyncio.run(flags(["--minimized"])) == ["--minimized"]         # the sign-in shortcut
    assert asyncio.run(flags(["--minimized", "--no-tray", "--port", "18443", *LOOPBACK])) == \
        ["--no-tray", "--minimized", "--port", "18443", "--host", "127.0.0.1"]


class PanelSession:
    """Talks to the running app's control panel like the panel page does."""

    def __init__(self, url: str) -> None:
        host_port = url.split("//", 1)[1].split("/", 1)[0]
        self.host, port = host_port.split(":")
        self.port = int(port)
        conn = http.client.HTTPConnection(self.host, self.port, timeout=10)
        conn.request("GET", "/" + url.split("/", 3)[3])
        resp = conn.getresponse()
        resp.read()
        assert resp.status == 303
        self.cookie = resp.getheader("Set-Cookie").split(";", 1)[0]
        conn.close()

    def request(self, method: str, path: str, body: dict | None = None) -> dict:
        conn = http.client.HTTPConnection(self.host, self.port, timeout=30)
        headers = {"Cookie": self.cookie}
        data = None
        if method == "POST":
            headers.update({"X-PhoneCam": "1", "Content-Type": "application/json"})
            data = json.dumps(body or {})
        conn.request(method, path, body=data, headers=headers)
        resp = conn.getresponse()
        payload = json.loads(resp.read() or b"{}")
        conn.close()
        return payload


def port_open(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            return True
    except OSError:
        return False


def wait_for(predicate, timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.05)
    return True


def run_gated_app(monkeypatch, running_apps, port: int, drive, argv_extra=()) -> tuple[int, list]:
    """Start the app (loopback, minimized, no tray) and run ``drive(session)`` against
    its panel from another thread; ``drive`` must make the app quit."""
    errors: list[BaseException] = []

    def driver() -> None:
        try:
            assert wait_for(panel_url_path().exists, 15), "panel.url never appeared"
            drive(PanelSession(panel_url_path().read_text(encoding="utf-8")))
        except BaseException as exc:
            errors.append(exc)
            for running in running_apps:
                running.request_quit()

    thread = threading.Thread(target=driver, daemon=True)
    thread.start()
    code = run_main_with_watchdog(["--minimized", "--no-tray", "--port", str(port), *LOOPBACK,
                                   *argv_extra], running_apps, errors, limit=30)
    thread.join(5)
    return code, errors


@pytest.fixture
def gated(monkeypatch):
    """Windows Firewall would block phones; the gate applies even on loopback."""
    monkeypatch.setenv(app.TEST_SETUP_GATE_ENV, "1")
    status = {"value": dict(BLOCKED)}
    monkeypatch.setattr(system, "setup_status_sync",
                        lambda port, timeout=20.0, fresh=False: dict(status["value"]))
    monkeypatch.setattr(system, "setup_status", lambda port: dict(status["value"]))
    monkeypatch.setattr(system, "invalidate_status", lambda: None)
    return status


def test_gated_start_waits_for_setup_then_listens(fakes, gated, monkeypatch, running_apps):
    port = free_port()
    calls = []

    def fake_run_setup(port_, rename_camera=True, desktop_shortcut=True, saved_original_name="",
                       confirm=True):
        calls.append((port_, rename_camera, desktop_shortcut))
        gated["value"] = dict(SETUP_OK)
        return system.SetupResult(True, "Setup is finished (test).", firewall_ok=True,
                                  admin_step=True)

    monkeypatch.setattr(system, "run_setup", fake_run_setup)
    seen = {}

    def drive(session: PanelSession) -> None:
        output = fakes["vcam"].VCamOutput.instances[-1]
        # The firewall check runs in the background right after startup.
        assert wait_for(lambda: session.request("GET", "/api/state")["setup"]["gated"])
        assert wait_for(lambda: output.cards["waiting"][2][0] == app.SETUP_CARD_LINE)
        seen["card_before"] = output.cards["waiting"][2]
        seen["closed_before"] = not port_open(port)
        state = session.request("GET", "/api/state")
        seen["state_before"] = (state["setup"]["gated"], state["setup"]["needed"],
                                state["setup_needed"])
        seen["setup"] = session.request("POST", "/api/setup",
                                        {"rename_camera": False, "desktop_shortcut": False})
        seen["open_after"] = wait_for(lambda: port_open(port))
        seen["card_after"] = wait_for(
            lambda: output.cards["waiting"][2][0] == "On your phone, open PhoneCam (the app or this page):")
        state = session.request("GET", "/api/state")
        seen["state_after"] = (state["setup"]["gated"], state["setup_needed"])
        session.request("POST", "/api/quit")

    code, errors = run_gated_app(monkeypatch, running_apps, port, drive)
    assert not errors, errors
    assert code == 0
    assert seen["card_before"][0] == app.SETUP_CARD_LINE     # the video call sees what to do
    assert seen["closed_before"] is True                       # nothing listened before setup
    assert seen["state_before"] == (True, True, True)
    assert seen["setup"]["ok"] is True and seen["setup"]["message"] == "Setup is finished (test)."
    assert calls == [(port, False, False)]
    assert seen["open_after"] is True and seen["card_after"] is True
    assert seen["state_after"] == (False, False)
    log_text = log_path().read_text(encoding="utf-8")
    assert "would open now" in log_text                        # the test hook kept it closed
    assert "Setup finished; starting the phone server" in log_text


def test_gated_start_without_setup(fakes, gated, monkeypatch, running_apps):
    port = free_port()
    monkeypatch.setattr(system, "run_setup", lambda *a, **k: pytest.fail("no setup wanted"))
    seen = {}

    def drive(session: PanelSession) -> None:
        assert wait_for(lambda: session.request("GET", "/api/state")["setup"]["gated"])
        seen["closed_before"] = not port_open(port)
        seen["skip"] = session.request("POST", "/api/setup/skip")
        seen["open_after"] = wait_for(lambda: port_open(port))
        seen["again"] = session.request("POST", "/api/setup/skip")
        session.request("POST", "/api/quit")

    code, errors = run_gated_app(monkeypatch, running_apps, port, drive)
    assert not errors, errors
    assert code == 0
    assert seen["closed_before"] and seen["open_after"]
    assert seen["skip"]["ok"] is True and "Public networks" in seen["skip"]["message"]
    assert seen["again"]["ok"] is True and "already waiting" in seen["again"]["message"]


def test_gate_fails_closed_when_the_check_is_unknown(fakes, gated, monkeypatch, running_apps):
    """Unknown twice (timeout or PowerShell failure): wait for setup rather than listen and
    let Windows ask its own firewall question; the card explains and offers both ways."""
    gated["value"] = system.setup_unknown("PhoneCam couldn't check Windows Firewall in time.")
    calls = []
    monkeypatch.setattr(system, "setup_status_sync",
                        lambda port, timeout=20.0, fresh=False:
                        calls.append(timeout) or dict(gated["value"]))
    port = free_port()
    seen = {}

    def drive(session: PanelSession) -> None:
        assert wait_for(lambda: session.request("GET", "/api/state")["setup"]["gated"])
        setup = session.request("GET", "/api/state")["setup"]
        seen["closed"] = not port_open(port)
        seen["card"] = (setup["needed"], setup["checking"], "couldn't check" in setup["reason"])
        seen["skip"] = session.request("POST", "/api/setup/skip")["ok"]
        seen["open_after"] = wait_for(lambda: port_open(port))
        session.request("POST", "/api/quit")

    code, errors = run_gated_app(monkeypatch, running_apps, port, drive)
    assert not errors, errors
    assert code == 0
    assert calls == [app.SETUP_CHECK_TIMEOUT, app.SETUP_RETRY_TIMEOUT]    # one retry
    assert seen == {"closed": True, "card": (True, False, True), "skip": True,
                    "open_after": True}


def test_gate_retry_succeeds(fakes, gated, monkeypatch, running_apps):
    """First check too slow, the retry knows the phone can connect: listen at once."""
    answers = [system.setup_unknown("slow"), dict(SETUP_OK)]
    monkeypatch.setattr(system, "setup_status_sync",
                        lambda port, timeout=20.0, fresh=False: dict(answers.pop(0)))
    port = free_port()
    seen = {}

    def drive(session: PanelSession) -> None:
        seen["open"] = wait_for(lambda: port_open(port))
        seen["gated"] = session.request("GET", "/api/state")["setup"]["gated"]
        session.request("POST", "/api/quit")

    code, errors = run_gated_app(monkeypatch, running_apps, port, drive)
    assert not errors, errors
    assert code == 0 and seen == {"open": True, "gated": False} and answers == []


def test_panel_says_checking_while_the_gate_check_runs(fakes, gated, monkeypatch, running_apps):
    release = threading.Event()

    def slow(port, timeout=20.0, fresh=False):
        release.wait(10)
        return dict(SETUP_OK)

    monkeypatch.setattr(system, "setup_status_sync", slow)
    port = free_port()
    seen = {}

    def drive(session: PanelSession) -> None:
        setup = session.request("GET", "/api/state")["setup"]
        seen["during"] = (setup["checking"], setup["gated"], port_open(port))
        release.set()
        seen["open"] = wait_for(lambda: port_open(port))
        seen["after"] = session.request("GET", "/api/state")["setup"]["checking"]
        session.request("POST", "/api/quit")

    code, errors = run_gated_app(monkeypatch, running_apps, port, drive)
    assert not errors, errors
    assert code == 0
    assert seen == {"during": (True, False, False), "open": True, "after": False}


def test_gated_on_all_networks_opens_panel_even_minimized_and_never_binds(
        fakes, monkeypatch, running_apps):
    """The real first run: --host 0.0.0.0 (default) and the firewall would block phones.
    The phone server must not listen (that would make Windows ask its own question);
    the panel opens even with --minimized."""
    monkeypatch.setattr(system, "setup_status_sync",
                        lambda port, timeout=20.0, fresh=False: dict(BLOCKED))
    monkeypatch.setattr(system, "setup_status", lambda port: dict(BLOCKED))
    real_bind = app.bind_socket
    errors: list[BaseException] = []
    binds = []

    def guarded_bind(host, port):
        binds.append(host)
        if not app.is_loopback_host(host):
            errors.append(AssertionError(f"bound {host}:{port} while setup was needed"))
            raise OSError(errno.EACCES, "refused by the test")
        return real_bind(host, port)

    monkeypatch.setattr(app, "bind_socket", guarded_bind)
    opened = []
    seen = {}

    def fake_open(url: str) -> None:
        opened.append(url)
        try:
            running = running_apps[-1]
            seen["needs_setup"] = running.needs_setup()
            seen["phone_ok"] = running.phone_ok
            _quit_via_panel(url)
        except BaseException as exc:
            errors.append(exc)

    monkeypatch.setattr(system, "open_app_window", fake_open)
    code = run_main_with_watchdog(["--minimized", "--no-tray", "--port", str(free_port())],
                                  running_apps, errors)
    assert not errors, errors
    assert code == 0
    assert len(opened) == 1
    assert seen == {"needs_setup": True, "phone_ok": False}
    assert binds == ["127.0.0.1"]                              # only the control panel


def test_selftest_never_gates(fakes, monkeypatch, capsys):
    monkeypatch.setenv(app.TEST_SETUP_GATE_ENV, "1")
    checks = []
    monkeypatch.setattr(system, "setup_status_sync",
                        lambda *a, **k: checks.append(a) or dict(BLOCKED))
    code = app.main(["--selftest", "--port", str(free_port()), *LOOPBACK])
    report = json.loads(capsys.readouterr().out)
    assert code == 0 and report["phone_server"]["ok"] is True
    assert checks == []


# --------------------------------------------------------------------------- --uninstall

def test_uninstall_flag_runs_the_uninstaller(monkeypatch):
    calls = []

    def fake_uninstall(instance_running=None, close_logs=None, quit_wait_s=10.0):
        calls.append((instance_running, close_logs))
        return 0

    monkeypatch.setattr(system, "run_uninstall", fake_uninstall)
    assert app.main(["--uninstall"]) == 0
    assert len(calls) == 1
    instance_running, close_logs = calls[0]
    assert close_logs is app.teardown_logging
    assert instance_running is app._instance_running
    assert "uninstall started" in log_path().read_text(encoding="utf-8")


def test_second_uninstaller_does_nothing(monkeypatch):
    monkeypatch.setattr(system, "acquire_single_instance", lambda name=None: None)
    monkeypatch.setattr(system, "run_uninstall", lambda **k: pytest.fail("already running"))
    assert app.main(["--uninstall"]) == 0


def test_instance_running_probe_uses_the_single_instance_mutex():
    assert app._instance_running() is False
    lock = system.acquire_single_instance(app.INSTANCE_MUTEX)
    try:
        assert lock is not None
        if sys.platform == "win32":
            assert app._instance_running() is True
    finally:
        lock.release()
    assert app._instance_running() is False


# --------------------------------------------------------------------------- tray and setup

def test_tray_tooltip_and_queued_notification_while_setup_is_needed(monkeypatch):
    from phonecam.state import AppState
    from phonecam.tray import Tray, describe_state

    assert describe_state(AppState(), needs_setup=True)[1] == \
        "PhoneCam – open it and click Finish setup"
    fake = _fake_pystray()
    fake.Icon.notify = lambda self, text, title=None: self.__dict__.setdefault(
        "notes", []).append((text, title))
    monkeypatch.setitem(sys.modules, "pystray", fake)
    needs = {"value": True}
    tray = Tray(AppState(), on_open=lambda: None, on_quit=lambda: None,
                needs_setup=lambda: needs["value"])
    tray.notify("Sent before the icon existed")          # queued, shown once it's ready
    tray.start()
    icon = fake.Icon.instances[-1]
    _wait_for(lambda: icon.visible)
    assert icon.title == "PhoneCam – open it and click Finish setup"
    _wait_for(lambda: getattr(icon, "notes", None) == [("Sent before the icon existed", "PhoneCam")])
    needs["value"] = False
    _wait_for(lambda: icon.title == "PhoneCam – waiting for your phone")
    tray.stop()
