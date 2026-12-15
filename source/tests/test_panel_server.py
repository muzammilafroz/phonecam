"""Tests for phonecam.panel_server (the loopback control panel).

Everything slow or system-changing is replaced by fakes: no UAC prompts, no
PowerShell, no Startup-folder writes.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import re
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import AsyncIterator

import pytest
from aiohttp.test_utils import TestClient, TestServer

from phonecam import panel_server, system
from phonecam.config import Config, load_config, save_config
from phonecam.panel_server import COOKIE_NAME, build_panel_app
from phonecam.state import AppState

SECRET = "test-secret-0123456789abcdefghijklmnopqrstuv"
CODE = "PAIRCODE123"


# --------------------------------------------------------------------------- fakes

@dataclass
class FakeDevice:
    id: str
    name: str
    created: str
    last_seen: str | None
    token_hash: str = "x" * 64


class FakeDevices:
    def __init__(self) -> None:
        self.devices = [FakeDevice("d1", "Pixel 8", "2026-12-01T10:00:00+00:00", None),
                        FakeDevice("d2", "iPhone", "2026-12-02T10:00:00+00:00",
                                   "2026-12-14T09:00:00+00:00")]
        self.revoked: list[str] = []

    def list(self) -> list[FakeDevice]:
        return list(self.devices)

    def revoke(self, device_id: str) -> bool:
        self.revoked.append(device_id)
        before = len(self.devices)
        self.devices = [d for d in self.devices if d.id != device_id]
        return len(self.devices) != before


class FakePairing:
    def __init__(self) -> None:
        self.code = CODE
        self.rotations = 0
        self.ttls: list[float | None] = []
        self.active = False          # like PairingManager: no code until one is made

    def current(self) -> tuple[str, float]:
        self.active = True
        return self.code, time.time() + 600

    def peek(self) -> tuple[str, float] | None:
        return (self.code, time.time() + 170) if self.active else None

    def rotate(self, ttl: float | None = None) -> tuple[str, float]:
        self.rotations += 1
        self.ttls.append(ttl)
        self.code = f"NEWCODE{self.rotations}"
        self.active = True
        return self.code, time.time() + (ttl or 600)


class FakeHub:
    def __init__(self) -> None:
        self.kicked: list[tuple[str, str]] = []

    async def kick_device(self, device_id: str, reason: str = "revoked") -> None:
        self.kicked.append((device_id, reason))


@dataclass
class FakeCert:
    fingerprint: str = "AB:CD:EF:01"


# A real-looking SHA-256 fingerprint (32 bytes) and its base64url form for the QR code.
REAL_FP_BYTES = bytes(range(0xA0, 0xC0))
REAL_FP_HEX = ":".join(f"{b:02X}" for b in REAL_FP_BYTES)
REAL_FP_B64 = base64.urlsafe_b64encode(REAL_FP_BYTES).rstrip(b"=").decode("ascii")


@dataclass
class FakeSystem:
    """Records calls to the (mocked) Windows helpers."""
    cameras: list[dict] = field(default_factory=lambda: [
        {"instance_id": "USB\\VID_1&PID_2\\0", "name": "USB2.0 HD UVC WebCam", "status": "OK",
         "disabled": False}])
    autostart: bool = False
    camera_calls: list[tuple[list[str], bool]] = field(default_factory=list)
    autostart_calls: list[bool] = field(default_factory=list)
    confirms: list[bool] = field(default_factory=list)
    uac_cancel: bool = False
    setup: dict = field(default_factory=lambda: {
        "known": True, "firewall_ok": True, "phone_can_connect": True, "block_rules": [],
        "group_rules": 1, "camera_name": "OBS Virtual Camera", "camera_installed": True,
        "shortcuts": {"start_menu": True, "desktop": False, "startup": False},
        "programs": ["C:\\Python\\python.exe"], "message": "Allowed (fake).", "fake": False})
    setup_calls: list[tuple] = field(default_factory=list)
    setup_result: "system.SetupResult | None" = None
    setup_gate: "threading.Event | None" = None
    uninstaller_calls: int = 0

    def list_builtin_cameras(self, max_age: float | None = None) -> list[dict]:
        return [dict(c) for c in self.cameras]

    def set_cameras_enabled(self, ids: list[str], enabled: bool,
                            confirm: bool = True) -> tuple[bool, str]:
        self.camera_calls.append((list(ids), enabled))
        self.confirms.append(confirm)
        if self.uac_cancel:
            return False, system.UAC_CANCELLED_MESSAGE
        for cam in self.cameras:
            if cam["instance_id"] in ids:
                cam["disabled"] = not enabled
                cam["status"] = "OK" if enabled else "Error"
        return True, "Done (fake)."

    def set_autostart(self, enabled: bool) -> tuple[bool, str]:
        self.autostart_calls.append(enabled)
        self.autostart = enabled
        return True, "Autostart changed (fake)."

    def autostart_enabled(self) -> bool:
        return self.autostart

    def setup_status(self, port: int) -> dict:
        return dict(self.setup)

    def run_setup(self, port, rename_camera=True, desktop_shortcut=True,
                  saved_original_name="", confirm=True) -> "system.SetupResult":
        self.setup_calls.append((port, rename_camera, desktop_shortcut, saved_original_name))
        if self.setup_gate is not None:
            self.setup_gate.wait(5)
        if self.setup_result is not None:
            return self.setup_result
        self.setup = dict(self.setup, firewall_ok=True, phone_can_connect=True)
        return system.SetupResult(True, "Setup is finished (fake).", firewall_ok=True,
                                  camera_renamed=rename_camera,
                                  camera_original_name="OBS Virtual Camera" if rename_camera else "",
                                  admin_step=True)

    def start_uninstaller(self, extra_args=None) -> tuple[bool, str]:
        self.uninstaller_calls += 1
        self.uninstaller_args = list(extra_args or [])
        return True, "PhoneCam's uninstaller has started (fake)."


# --------------------------------------------------------------------------- fixtures

@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("PHONECAM_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(panel_server, "_lookup_network",
                        lambda: {"ip": "10.0.0.5", "all_ips": ["10.0.0.5", "192.168.1.20"]})
    monkeypatch.setattr(panel_server, "_lookup_virtual_camera_name", lambda: "OBS Virtual Camera")


@pytest.fixture
def fake_system(monkeypatch) -> FakeSystem:
    fake = FakeSystem()
    monkeypatch.setattr(system, "list_builtin_cameras", fake.list_builtin_cameras)
    monkeypatch.setattr(system, "set_cameras_enabled", fake.set_cameras_enabled)
    monkeypatch.setattr(system, "set_autostart", fake.set_autostart)
    monkeypatch.setattr(system, "autostart_enabled", fake.autostart_enabled)
    monkeypatch.setattr(system, "wifi_ssid", lambda: "Phone Hotspot")
    monkeypatch.setattr(system, "firewall_status",
                        lambda port: {"ok": True, "message": "Allowed (fake)."})
    monkeypatch.setattr(system, "setup_status", fake.setup_status)
    monkeypatch.setattr(system, "run_setup", fake.run_setup)
    monkeypatch.setattr(system, "start_uninstaller", fake.start_uninstaller)
    monkeypatch.setattr(system, "invalidate_status", lambda: None)
    return fake


@dataclass
class Panel:
    client: TestClient
    state: AppState
    cfg: Config
    devices: FakeDevices
    pairing: FakePairing
    hub: FakeHub
    quit_calls: list[int]

    @property
    def host(self) -> str:
        return f"127.0.0.1:{self.client.server.port}"

    def auth(self, **extra: str) -> dict[str, str]:
        headers = {"Cookie": f"{COOKIE_NAME}={SECRET}"}
        headers.update(extra)
        return headers

    def post_headers(self) -> dict[str, str]:
        return self.auth(**{"X-PhoneCam": "1"})


@contextlib.asynccontextmanager
async def make_panel(cfg: Config | None = None,
                     hooks: "panel_server.SetupHooks | None" = None,
                     cert: object | None = None) -> AsyncIterator[Panel]:
    state = AppState()
    cfg = cfg or Config()
    devices, pairing, hub = FakeDevices(), FakePairing(), FakeHub()
    port_holder = {"port": 0}
    quit_calls: list[int] = []
    app = build_panel_app(state=state, cfg=cfg, devices=devices, pairing=pairing, hub=hub,
                          cert=cert or FakeCert(), secret=SECRET, hostname="LAPTOP",
                          get_port=lambda: port_holder["port"],
                          on_quit=lambda: quit_calls.append(1), setup_hooks=hooks)
    server = TestServer(app, host="127.0.0.1")
    client = TestClient(server)
    await client.start_server()
    port_holder["port"] = server.port
    try:
        yield Panel(client, state, cfg, devices, pairing, hub, quit_calls)
    finally:
        await client.close()


async def wait_until(predicate, timeout: float = 3.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("condition not reached in time")
        await asyncio.sleep(0.02)


# --------------------------------------------------------------------------- auth

@pytest.mark.asyncio
async def test_requests_without_cookie_are_refused(fake_system):
    async with make_panel() as p:
        r = await p.client.get("/api/state")
        assert r.status == 403
        assert (await r.json())["error"] == "forbidden"

        r = await p.client.get("/")
        assert r.status == 403
        assert "Open PhoneCam from its tray icon" in await r.text()

        r = await p.client.get("/static/panel.js")
        assert r.status == 403


@pytest.mark.asyncio
async def test_secret_in_url_sets_cookie_and_redirects(fake_system):
    async with make_panel() as p:
        r = await p.client.get("/?k=wrong-secret", allow_redirects=False)
        assert r.status == 403

        r = await p.client.get(f"/?k={SECRET}", allow_redirects=False)
        assert r.status == 303
        assert r.headers["Location"] == "/"
        set_cookie = r.headers["Set-Cookie"]
        assert f"{COOKIE_NAME}={SECRET}" in set_cookie
        assert "HttpOnly" in set_cookie
        assert "SameSite=Strict" in set_cookie
        assert "Path=/" in set_cookie
        assert r.headers["Referrer-Policy"] == "no-referrer"

        # The test client keeps the cookie, so the panel now loads.
        r = await p.client.get("/")
        assert r.status == 200
        body = await r.text()
        assert "/static/panel.js" in body
        assert "script-src 'self'" in r.headers["Content-Security-Policy"]
        assert r.headers["X-Frame-Options"] == "DENY"
        r = await p.client.get("/api/state")
        assert r.status == 200


@pytest.mark.asyncio
async def test_wrong_host_header_is_refused(fake_system):
    async with make_panel() as p:
        port = p.client.server.port
        for host in (f"evil.example:{port}", "127.0.0.1:1", f"127.0.0.1.nip.io:{port}"):
            r = await p.client.get("/api/state", headers=p.auth(Host=host))
            assert r.status == 403, host
        # Even the login URL is refused for a foreign Host (DNS rebinding).
        r = await p.client.get(f"/?k={SECRET}", headers={"Host": f"evil.example:{port}"},
                               allow_redirects=False)
        assert r.status == 403
        r = await p.client.get("/api/state", headers=p.auth(Host=f"localhost:{port}"))
        assert r.status == 200


@pytest.mark.asyncio
async def test_post_requires_csrf_header_and_same_origin(fake_system):
    async with make_panel() as p:
        r = await p.client.post("/api/pairing/new", headers=p.auth())
        assert r.status == 403
        assert p.pairing.rotations == 0

        r = await p.client.post("/api/pairing/new",
                                headers=p.auth(**{"X-PhoneCam": "1", "Origin": "http://evil.example"}))
        assert r.status == 403
        assert p.pairing.rotations == 0

        r = await p.client.post("/api/pairing/new",
                                headers=p.auth(**{"X-PhoneCam": "1", "Origin": f"http://{p.host}"}))
        assert r.status == 200
        data = await r.json()
        assert p.pairing.rotations == 1
        assert p.pairing.ttls == [panel_server.PANEL_CODE_TTL_S]      # short-lived panel code
        assert panel_server.PANEL_CODE_TTL_S <= 180
        assert data["url"] == "https://10.0.0.5:8443/#pair=NEWCODE1"
        assert data["address"] == "https://10.0.0.5:8443/" and data["active"] is True


@pytest.mark.asyncio
async def test_wrong_cookie_is_refused(fake_system):
    async with make_panel() as p:
        r = await p.client.get("/api/state", headers={"Cookie": f"{COOKIE_NAME}=nope"})
        assert r.status == 403


# --------------------------------------------------------------------------- state

@pytest.mark.asyncio
async def test_state_shape(fake_system):
    async with make_panel() as p:
        p.state.phone_connected("d1", "Pixel 8", "10.0.0.7")
        # The slow lookups run in background threads; wait until they've all landed.
        deadline = time.monotonic() + 3
        while True:
            r = await p.client.get("/api/state", headers=p.auth())
            assert r.status == 200
            s = await r.json()
            if (s["network"]["ssid"] and s["firewall"]["ok"] is not None
                    and s["cameras"]["known"]) or time.monotonic() > deadline:
                break
            await asyncio.sleep(0.05)

        for key in ("phone", "vcam", "phone_urls", "server_error", "uptime_s", "app", "pairing",
                    "devices", "network", "firewall", "cameras", "autostart",
                    "virtual_camera_name", "cert_fingerprint"):
            assert key in s, key
        assert s["phone"]["connected"] is True
        assert s["phone"]["device_name"] == "Pixel 8"
        assert s["app"]["hostname"] == "LAPTOP"
        assert s["app"]["version"]
        # Phones are paired already: no code exists until the user asks for one.
        assert s["pairing"]["url"] is None and s["pairing"]["active"] is False
        assert s["pairing"]["address"] == "https://10.0.0.5:8443/"
        assert s["pairing"]["first_time"] is False
        assert s["pairing"]["id"]
        assert p.pairing.active is False
        assert s["allow_lan"] is False
        assert s["devices"][0] == {"id": "d1", "name": "Pixel 8",
                                   "created": "2026-12-01T10:00:00+00:00", "last_seen": None}
        assert "token_hash" not in s["devices"][0]
        assert s["network"] == {"ip": "10.0.0.5", "ssid": "Phone Hotspot",
                                "all_ips": ["10.0.0.5", "192.168.1.20"]}
        assert s["firewall"] == {"ok": True, "message": "Allowed (fake)."}
        assert s["cameras"]["phone_is_default"] is False
        assert s["cameras"]["builtin"][0]["instance_id"] == "USB\\VID_1&PID_2\\0"
        assert set(s["cameras"]["builtin"][0]) >= {"instance_id", "name", "status"}
        assert s["autostart"] is False
        assert s["virtual_camera_name"] == "OBS Virtual Camera"
        assert s["cert_fingerprint"] == "AB:CD:EF:01"


@pytest.mark.asyncio
async def test_state_is_fast_even_when_system_lookups_are_slow(monkeypatch):
    def slow(value):
        def fn(*_args, **_kwargs):
            time.sleep(1.5)
            return value
        return fn

    monkeypatch.setattr(system, "list_builtin_cameras", slow([]))
    monkeypatch.setattr(system, "wifi_ssid", slow("Slow Wi-Fi"))
    monkeypatch.setattr(system, "firewall_status", slow({"ok": True, "message": "ok"}))
    monkeypatch.setattr(system, "setup_status", slow({"known": True, "firewall_ok": True}))
    monkeypatch.setattr(system, "autostart_enabled", slow(True))
    monkeypatch.setattr(panel_server, "_lookup_virtual_camera_name", slow("Slow Cam"))

    async with make_panel() as p:
        durations = []
        for _ in range(5):
            start = time.perf_counter()
            r = await p.client.get("/api/state", headers=p.auth())
            assert r.status == 200
            s = await r.json()
            durations.append(time.perf_counter() - start)
        assert max(durations) < 0.05, durations
        # While the lookups are still running, defaults are returned.
        assert s["firewall"]["ok"] is None
        assert s["firewall"]["message"] == "Checking…"
        assert s["network"]["ssid"] is None
        assert s["virtual_camera_name"] == "OBS Virtual Camera"
        assert s["cameras"]["known"] is False
        assert s["setup"]["known"] is False and s["setup_needed"] is False


@pytest.mark.asyncio
async def test_first_time_pairing_code_is_made_automatically(fake_system):
    async with make_panel() as p:
        p.devices.devices = []
        s = await (await p.client.get("/api/state", headers=p.auth())).json()
        assert s["pairing"]["first_time"] is True and s["pairing"]["active"] is True
        assert s["pairing"]["url"] == f"https://10.0.0.5:8443/#pair={CODE}"
        assert 590 <= s["pairing"]["expires_in"] <= 600
        r = await p.client.get("/api/qr.svg", headers=p.auth())
        assert r.status == 200


# ------------------------------------------------- fingerprint in the QR code (Android app)

def test_fingerprint_for_qr_is_base64url_of_the_32_bytes():
    fp = panel_server.fingerprint_for_qr(REAL_FP_HEX)
    assert fp == REAL_FP_B64
    assert len(fp) == 43 and re.fullmatch(r"[A-Za-z0-9_-]{43}", fp)
    assert "=" not in fp
    assert base64.urlsafe_b64decode(fp + "=") == REAL_FP_BYTES
    # Lower case and no colons describe the same bytes.
    assert panel_server.fingerprint_for_qr(REAL_FP_HEX.lower()) == fp
    assert panel_server.fingerprint_for_qr(REAL_FP_BYTES.hex()) == fp
    # Bytes that need "-" and "_" in base64url (never "+" or "/").
    special = panel_server.fingerprint_for_qr(":".join(["FB", "FF"] * 16))
    assert special is not None and ("-" in special or "_" in special)
    assert "+" not in special and "/" not in special


@pytest.mark.parametrize("bad", [
    "AB:CD:EF:01",                       # the fakes' short values
    "AA:BB",
    "",
    REAL_FP_HEX + ":00",                 # 33 bytes
    REAL_FP_HEX[3:],                     # 31 bytes
    REAL_FP_HEX.replace("A0", "G0"),     # not hex
    REAL_FP_HEX.replace(":", " "),       # bytes.fromhex would accept spaces; we don't
    " " + REAL_FP_HEX,
    None,
    12345,
])
def test_fingerprint_for_qr_rejects_anything_but_a_sha256(bad):
    assert panel_server.fingerprint_for_qr(bad) is None


def test_fingerprint_for_qr_matches_the_real_certificate(tmp_path):
    from cryptography import x509
    from cryptography.hazmat.primitives.serialization import Encoding

    from phonecam import security
    cert = security.ensure_certificate(tmp_path / "tls")
    der = x509.load_pem_x509_certificate(cert.cert_path.read_bytes()).public_bytes(Encoding.DER)
    fp = panel_server.fingerprint_for_qr(cert.fingerprint)
    assert base64.urlsafe_b64decode(fp + "=") == hashlib.sha256(der).digest()


@pytest.mark.asyncio
async def test_qr_url_carries_the_fingerprint(fake_system):
    async with make_panel(cert=FakeCert(fingerprint=REAL_FP_HEX)) as p:
        p.devices.devices = []                                  # first time: code made at once
        s = await (await p.client.get("/api/state", headers=p.auth())).json()
        assert s["pairing"]["url"] == f"https://10.0.0.5:8443/#pair={CODE}&fp={REAL_FP_B64}"
        # The address shown as text never has the code or the fingerprint.
        assert s["pairing"]["address"] == "https://10.0.0.5:8443/"
        assert s["cert_fingerprint"] == REAL_FP_HEX
        # The phone page's regex still finds just the code.
        fragment = s["pairing"]["url"].split("#", 1)[1]
        assert re.match(r"^pair=([^&]*)", fragment).group(1) == CODE
        r = await p.client.get("/api/qr.svg", headers=p.auth())
        assert r.status == 200 and "<svg" in await r.text()

        r = await p.client.post("/api/pairing/new", headers=p.post_headers())
        data = await r.json()
        assert data["url"] == f"https://10.0.0.5:8443/#pair=NEWCODE1&fp={REAL_FP_B64}"
        assert data["id"] != s["pairing"]["id"]


@pytest.mark.asyncio
async def test_qr_url_without_a_usable_fingerprint_has_no_fp(fake_system):
    async with make_panel(cert=FakeCert(fingerprint="AA:BB")) as p:
        p.devices.devices = []
        r = await p.client.get("/api/state", headers=p.auth())
        assert r.status == 200
        assert (await r.json())["pairing"]["url"] == f"https://10.0.0.5:8443/#pair={CODE}"


@pytest.mark.asyncio
async def test_panel_steps_mention_the_android_app(fake_system):
    async with make_panel() as p:
        r = await p.client.get(f"/?k={SECRET}")
        body = await r.text()
        assert "On Android, choose <b>Use the PhoneCam app</b> after scanning" in body


@pytest.mark.asyncio
async def test_pairing_code_only_on_request_once_a_phone_is_paired(fake_system):
    async with make_panel() as p:
        r = await p.client.get("/api/qr.svg", headers=p.auth())
        assert r.status == 404                                  # no code, no QR
        r = await p.client.post("/api/pairing/new", headers=p.post_headers())
        assert (await r.json())["url"].endswith("#pair=NEWCODE1")
        s = await (await p.client.get("/api/state", headers=p.auth())).json()
        assert s["pairing"]["url"].endswith("#pair=NEWCODE1") and s["pairing"]["active"]
        assert 160 <= s["pairing"]["expires_in"] <= 180
        r = await p.client.get("/api/qr.svg", headers=p.auth())
        assert r.status == 200
        p.pairing.active = False                                # used by the phone
        s = await (await p.client.get("/api/state", headers=p.auth())).json()
        assert s["pairing"]["url"] is None


@pytest.mark.asyncio
async def test_allow_lan_setting_is_instant_and_saved(fake_system):
    cfg = Config()
    cfg.port = 18443          # run-only override: must not be saved
    async with make_panel(cfg) as p:
        r = await p.client.post("/api/settings", json={"allow_lan": True}, headers=p.post_headers())
        data = await r.json()
        assert r.status == 200 and data["ok"] is True and data["allow_lan"] is True
        assert p.cfg.allow_lan is True
        on_disk = load_config()
        assert on_disk.allow_lan is True and on_disk.port == 8443
        s = await (await p.client.get("/api/state", headers=p.auth())).json()
        assert s["allow_lan"] is True
        r = await p.client.post("/api/settings", json={"allow_lan": False}, headers=p.post_headers())
        assert (await r.json())["allow_lan"] is False
        assert load_config().allow_lan is False
        assert fake_system.camera_calls == [] and fake_system.autostart_calls == []
        r = await p.client.post("/api/settings", json={"allow_lan": "yes"}, headers=p.post_headers())
        assert r.status == 400


def test_config_allow_lan_needs_a_real_true(tmp_path):
    import json as _json
    from phonecam.config import config_path
    config_path().parent.mkdir(parents=True, exist_ok=True)
    config_path().write_text(_json.dumps({"allow_lan": "false"}), encoding="utf-8")
    assert load_config().allow_lan is False
    config_path().write_text(_json.dumps({"allow_lan": True}), encoding="utf-8")
    assert load_config().allow_lan is True
    assert Config().allow_lan is False


@pytest.mark.asyncio
async def test_pairing_url_is_none_without_network(fake_system, monkeypatch):
    monkeypatch.setattr(panel_server, "_lookup_network", lambda: {"ip": None, "all_ips": []})
    async with make_panel() as p:
        p.devices.devices = []
        s = await (await p.client.get("/api/state", headers=p.auth())).json()
        assert s["pairing"]["url"] is None and s["pairing"]["address"] is None
        r = await p.client.get("/api/qr.svg", headers=p.auth())
        assert r.status == 404


# --------------------------------------------------------------------------- qr / preview / static

@pytest.mark.asyncio
async def test_qr_svg(fake_system):
    async with make_panel() as p:
        await p.client.post("/api/pairing/new", headers=p.post_headers())
        r = await p.client.get("/api/qr.svg?v=abc", headers=p.auth())
        assert r.status == 200
        assert r.headers["Content-Type"].startswith("image/svg+xml")
        body = await r.text()
        assert "<svg" in body and "<path" in body
        assert 'fill="white"' in body or "fill:white" in body or "#fff" in body.lower()


@pytest.mark.asyncio
async def test_preview_jpeg(fake_system):
    async with make_panel() as p:
        r = await p.client.get("/api/preview.jpg", headers=p.auth())
        assert r.status == 204

        jpeg = b"\xff\xd8\xff\xe0" + b"fake-jpeg" + b"\xff\xd9"
        p.state.phone_connected("d1", "Pixel 8", "10.0.0.7")
        p.state.frame_received(jpeg, 640, 360)
        r = await p.client.get("/api/preview.jpg", headers=p.auth())
        assert r.status == 200
        assert r.headers["Content-Type"] == "image/jpeg"
        assert r.headers["Cache-Control"] == "no-store"
        assert await r.read() == jpeg


@pytest.mark.asyncio
async def test_static_files_and_traversal(fake_system):
    async with make_panel() as p:
        r = await p.client.get("/static/panel.js", headers=p.auth())
        assert r.status == 200
        assert r.headers["Content-Type"].startswith("text/javascript")
        r = await p.client.get("/static/panel.css", headers=p.auth())
        assert r.status == 200
        assert r.headers["Content-Type"].startswith("text/css")
        for bad in ("/static/..%5Cconfig.py", "/static/..%2F..%2Fconfig.py", "/static/nope.js",
                    "/static/.hidden"):
            r = await p.client.get(bad, headers=p.auth())
            assert r.status == 404, bad
        r = await p.client.get("/favicon.ico")
        assert r.status == 200
        assert (await r.read())[:4] == b"\x00\x00\x01\x00"


# --------------------------------------------------------------------------- actions

@pytest.mark.asyncio
async def test_revoke_kicks_and_revokes(fake_system):
    async with make_panel() as p:
        r = await p.client.post("/api/devices/revoke", json={"device_id": "d1"},
                                headers=p.post_headers())
        assert r.status == 200
        data = await r.json()
        assert data["ok"] is True and data["removed"] is True
        assert p.devices.revoked == ["d1"]
        assert p.hub.kicked == [("d1", "revoked")]

        r = await p.client.post("/api/devices/revoke", json={"nope": 1}, headers=p.post_headers())
        assert r.status == 400
        r = await p.client.post("/api/devices/revoke", data=b"not json", headers=p.post_headers())
        assert r.status == 400
        assert p.devices.revoked == ["d1"]


@pytest.mark.asyncio
async def test_autostart_setting_calls_system_helper(fake_system):
    async with make_panel() as p:
        r = await p.client.post("/api/settings", json={"autostart": True}, headers=p.post_headers())
        assert r.status == 200
        data = await r.json()
        assert data["ok"] is True
        assert data["autostart"] is True
        assert fake_system.autostart_calls == [True]

        r = await p.client.post("/api/settings", json={"autostart": False}, headers=p.post_headers())
        assert (await r.json())["autostart"] is False
        assert fake_system.autostart_calls == [True, False]
        assert fake_system.camera_calls == []


@pytest.mark.asyncio
async def test_phone_default_disables_and_reenables_cameras(fake_system):
    cfg = Config()
    cfg.port = 18443          # a run-only override (--port) must not be saved to disk
    async with make_panel(cfg) as p:
        r = await p.client.post("/api/settings", json={"phone_is_default": True},
                                headers=p.post_headers())
        data = await r.json()
        assert data["ok"] is True, data
        assert data["phone_is_default"] is True
        assert fake_system.camera_calls == [(["USB\\VID_1&PID_2\\0"], False)]
        assert p.cfg.disabled_cameras == ["USB\\VID_1&PID_2\\0"]
        on_disk = load_config()
        assert on_disk.disabled_cameras == ["USB\\VID_1&PID_2\\0"]
        assert on_disk.port == 8443

        s = await (await p.client.get("/api/state", headers=p.auth())).json()
        assert s["cameras"]["phone_is_default"] is True
        assert s["cameras"]["builtin"][0]["disabled"] is True

        r = await p.client.post("/api/settings", json={"phone_is_default": False},
                                headers=p.post_headers())
        data = await r.json()
        assert data["ok"] is True
        assert data["phone_is_default"] is False
        assert fake_system.camera_calls[-1] == (["USB\\VID_1&PID_2\\0"], True)
        assert p.cfg.disabled_cameras == []
        assert load_config().disabled_cameras == []


@pytest.mark.asyncio
async def test_phone_default_uac_cancel_changes_nothing(fake_system):
    fake_system.uac_cancel = True
    async with make_panel() as p:
        r = await p.client.post("/api/settings", json={"phone_is_default": True},
                                headers=p.post_headers())
        data = await r.json()
        assert data["ok"] is False
        assert data["message"] == system.UAC_CANCELLED_MESSAGE
        assert data["phone_is_default"] is False
        assert p.cfg.disabled_cameras == []
        assert load_config().disabled_cameras == []


@pytest.mark.asyncio
async def test_phone_default_off_keeps_list_when_cancelled(fake_system):
    save_config(Config(disabled_cameras=["USB\\VID_1&PID_2\\0"]))
    fake_system.cameras[0]["disabled"] = True
    fake_system.uac_cancel = True
    cfg = load_config()
    async with make_panel(cfg) as p:
        r = await p.client.post("/api/settings", json={"phone_is_default": False},
                                headers=p.post_headers())
        data = await r.json()
        assert data["ok"] is False
        assert data["phone_is_default"] is True
        assert p.cfg.disabled_cameras == ["USB\\VID_1&PID_2\\0"]
        assert load_config().disabled_cameras == ["USB\\VID_1&PID_2\\0"]


@pytest.mark.asyncio
async def test_phone_default_is_false_when_camera_was_turned_back_on_elsewhere(fake_system):
    cfg = Config(disabled_cameras=["USB\\VID_1&PID_2\\0"])     # saved, but camera is on
    async with make_panel(cfg) as p:
        await asyncio.sleep(0.2)                                # background camera lookup
        s = await (await p.client.get("/api/state", headers=p.auth())).json()
        assert s["cameras"]["phone_is_default"] is False


@pytest.mark.asyncio
async def test_phone_default_with_unplugged_camera_depends_on_other_cameras(fake_system):
    cfg = Config(disabled_cameras=["USB\\UNPLUGGED\\0"])     # not present any more
    async with make_panel(cfg) as p:
        await asyncio.sleep(0.2)
        s = await (await p.client.get("/api/state", headers=p.auth())).json()
        assert s["cameras"]["phone_is_default"] is False         # another camera is on
        fake_system.cameras[0]["disabled"] = True                 # turned off elsewhere
        r = await p.client.post("/api/settings", json={"phone_is_default": True},
                                headers=p.post_headers())
        data = await r.json()
        assert data["ok"] is True and data["phone_is_default"] is True
        assert fake_system.camera_calls == []                     # already off: nothing to do
        # A camera that was already off is never recorded as turned off by PhoneCam.
        assert p.cfg.disabled_cameras == ["USB\\UNPLUGGED\\0"]
        # Switching back on turns on the built-in camera that is off now; the
        # unplugged one stays recorded for when it comes back.
        r = await p.client.post("/api/settings", json={"phone_is_default": False},
                                headers=p.post_headers())
        data = await r.json()
        assert data["ok"] is True and data["phone_is_default"] is False
        assert fake_system.camera_calls == [(["USB\\VID_1&PID_2\\0"], True)]
        assert p.cfg.disabled_cameras == ["USB\\UNPLUGGED\\0"]


@pytest.mark.asyncio
async def test_phone_default_follows_the_device_when_nothing_was_recorded(fake_system):
    # The webcam was turned off without PhoneCam recording it (UAC prompt answered
    # after PhoneCam quit, config lost): the toggle shows the truth and can undo it.
    fake_system.cameras[0]["disabled"] = True
    async with make_panel(Config()) as p:
        await asyncio.sleep(0.2)
        s = await (await p.client.get("/api/state", headers=p.auth())).json()
        assert s["cameras"]["phone_is_default"] is True
        r = await p.client.post("/api/settings", json={"phone_is_default": False},
                                headers=p.post_headers())
        data = await r.json()
        assert data["ok"] is True and data["phone_is_default"] is False
        assert fake_system.camera_calls == [(["USB\\VID_1&PID_2\\0"], True)]
        assert p.cfg.disabled_cameras == []


@pytest.mark.asyncio
async def test_phone_default_never_records_a_camera_that_was_already_off(fake_system):
    fake_system.cameras.append({"instance_id": "USB\\IR\\0", "name": "IR Camera",
                                "status": "Error", "disabled": True})     # off for privacy
    async with make_panel(Config()) as p:
        r = await p.client.post("/api/settings", json={"phone_is_default": True},
                                headers=p.post_headers())
        assert (await r.json())["phone_is_default"] is True
        assert fake_system.camera_calls == [(["USB\\VID_1&PID_2\\0"], False)]
        assert p.cfg.disabled_cameras == ["USB\\VID_1&PID_2\\0"]
        r = await p.client.post("/api/settings", json={"phone_is_default": False},
                                headers=p.post_headers())
        assert (await r.json())["ok"] is True
        assert fake_system.camera_calls[-1] == (["USB\\VID_1&PID_2\\0"], True)
        ir = next(c for c in fake_system.cameras if c["instance_id"] == "USB\\IR\\0")
        assert ir["disabled"] is True                              # left alone


@pytest.mark.asyncio
async def test_camera_control_for_the_tray(fake_system):
    async with make_panel() as p:
        control = p.client.server.app[panel_server.CAMERA_CONTROL]
        await asyncio.sleep(0.2)
        assert control.is_default() is False and control.busy() is False
        ok, _message = await control.set_default(True, False)
        assert ok and control.is_default() is True
        assert fake_system.confirms == [False]          # the tray asked already
        ok, _message = await control.set_default(False, True)
        assert ok and control.is_default() is False
        assert fake_system.confirms == [False, True]


@pytest.mark.asyncio
async def test_settings_validation(fake_system):
    async with make_panel() as p:
        for body in ({}, {"autostart": "yes"}, {"phone_is_default": 1}, ["autostart"]):
            r = await p.client.post("/api/settings", json=body, headers=p.post_headers())
            assert r.status == 400, body
        assert fake_system.autostart_calls == []
        assert fake_system.camera_calls == []


@pytest.mark.asyncio
async def test_quit_calls_on_quit(fake_system):
    async with make_panel() as p:
        r = await p.client.post("/api/quit", headers=p.post_headers())
        assert r.status == 200
        await wait_until(lambda: p.quit_calls == [1])


# --------------------------------------------------------------------------- helpers

def test_background_value_never_blocks():
    calls = []

    def slow():
        calls.append(1)
        time.sleep(0.3)
        return "fresh"

    value = panel_server.BackgroundValue("t", slow, ttl=60.0, default="default")
    start = time.perf_counter()
    assert value.get() == "default"
    assert value.get() == "default"          # only one refresh thread at a time
    assert time.perf_counter() - start < 0.05
    deadline = time.monotonic() + 2
    while value.get() != "fresh" and time.monotonic() < deadline:
        time.sleep(0.02)
    assert value.get() == "fresh"
    assert value.known
    assert calls == [1]


def test_qr_svg_helper_is_black_on_white():
    svg = panel_server.qr_svg("https://10.0.0.5:8443/#pair=abc")
    assert svg.lstrip().startswith(("<?xml", "<svg"))
    assert "#000000" in svg or "black" in svg


# --------------------------------------------------------------------------- one-click setup

class Hooks:
    """Records what the panel tells the app (stands in for PhoneCamApp)."""

    def __init__(self, gated: bool = False, start_result=(True, "Now waiting (fake).")) -> None:
        self.is_gated = gated
        self.start_result = start_result
        self.setup_ok_calls = 0
        self.skip_calls = 0

    async def on_setup_ok(self):
        self.setup_ok_calls += 1
        self.is_gated = False
        return self.start_result

    async def start_anyway(self):
        self.skip_calls += 1
        self.is_gated = False
        return True, "Started without setup (fake)."

    def make(self) -> panel_server.SetupHooks:
        return panel_server.SetupHooks(gated=lambda: self.is_gated, on_setup_ok=self.on_setup_ok,
                                       start_anyway=self.start_anyway)


async def get_state(p: Panel, until=lambda s: True, timeout: float = 3.0) -> dict:
    deadline = time.monotonic() + timeout
    while True:
        r = await p.client.get("/api/state", headers=p.auth())
        assert r.status == 200
        s = await r.json()
        if until(s) or time.monotonic() > deadline:
            return s
        await asyncio.sleep(0.03)


@pytest.mark.asyncio
async def test_state_has_setup_card_facts(fake_system):
    async with make_panel() as p:
        s = await get_state(p, lambda s: s["setup"]["known"])
        setup = s["setup"]
        assert setup["known"] is True and setup["needed"] is False and setup["gated"] is False
        assert setup["firewall_ok"] is True and setup["camera_installed"] is True
        assert setup["camera_renamed"] is False
        assert setup["camera_new_name"] == "Phone Camera (PhoneCam)"
        assert setup["shortcuts"]["start_menu"] is True and setup["port"] == 8443
        assert s["setup_needed"] is False and s["frozen"] is False


@pytest.mark.asyncio
async def test_state_setup_needed_when_gated_or_firewall_missing(fake_system):
    hooks = Hooks(gated=True)
    async with make_panel(hooks=hooks.make()) as p:
        s = await get_state(p, lambda s: s["setup"]["known"])
        assert s["setup"]["gated"] is True and s["setup"]["needed"] is True
        assert s["setup"]["reason"]
    fake_system.setup = dict(fake_system.setup, firewall_ok=False, phone_can_connect=True)
    async with make_panel() as p:
        s = await get_state(p, lambda s: s["setup"]["known"])
        assert s["setup"]["needed"] is True and s["setup"]["gated"] is False
        assert "Firewall" in s["setup"]["reason"]


@pytest.mark.asyncio
async def test_setup_runs_saves_and_starts_the_phone_server(fake_system, monkeypatch, tmp_path):
    hooks = Hooks(gated=True)
    cfg = Config()
    cfg.port = 18443                        # run-only override: must not be saved
    async with make_panel(cfg, hooks.make()) as p:
        r = await p.client.post("/api/setup", json={"rename_camera": True, "desktop_shortcut": False},
                                headers=p.post_headers())
        assert r.status == 200
        body = await r.json()
        assert body["ok"] is True and body["message"] == "Setup is finished (fake)."
        assert body["setup"]["gated"] is False
        assert fake_system.setup_calls == [(18443, True, False, "")]
        assert hooks.setup_ok_calls == 1
        saved = load_config()
        assert saved.setup_version == system.SETUP_VERSION
        assert saved.setup_program.endswith("PhoneCam.pyw")
        assert saved.camera_original_name == "OBS Virtual Camera"
        assert saved.port == 8443
        s = await get_state(p)
        assert s["setup"]["result"]["ok"] is True and s["setup"]["busy"] is False


@pytest.mark.asyncio
async def test_setup_defaults_and_validation(fake_system):
    async with make_panel() as p:
        r = await p.client.post("/api/setup", json={}, headers=p.post_headers())
        assert (await r.json())["ok"] is True
        assert fake_system.setup_calls[-1][1:3] == (True, True)            # both default on
        for bad in ({"rename_camera": "yes"}, {"desktop_shortcut": 1}, []):
            r = await p.client.post("/api/setup", json=bad, headers=p.post_headers())
            assert r.status == 400
        r = await p.client.post("/api/setup", json={}, headers=p.auth())   # no CSRF header
        assert r.status == 403
        assert len(fake_system.setup_calls) == 1


@pytest.mark.asyncio
async def test_setup_cancelled_saves_nothing(fake_system):
    hooks = Hooks(gated=True)
    fake_system.setup_result = system.SetupResult(False, system.UAC_CANCELLED_MESSAGE,
                                                  cancelled=True)
    async with make_panel(hooks=hooks.make()) as p:
        r = await p.client.post("/api/setup", json={}, headers=p.post_headers())
        body = await r.json()
        assert body["ok"] is False and body["cancelled"] is True
        assert body["message"] == system.UAC_CANCELLED_MESSAGE
        assert hooks.setup_ok_calls == 0 and hooks.is_gated is True
        assert load_config().setup_version == 0


@pytest.mark.asyncio
async def test_setup_ok_but_port_busy(fake_system):
    hooks = Hooks(gated=True, start_result=(False, "Port 8443 is already in use."))
    async with make_panel(hooks=hooks.make()) as p:
        r = await p.client.post("/api/setup", json={}, headers=p.post_headers())
        body = await r.json()
        assert body["ok"] is False
        assert "Setup is finished (fake)." in body["message"]
        assert "Port 8443 is already in use." in body["message"]


@pytest.mark.asyncio
async def test_second_setup_while_busy_is_refused(fake_system):
    fake_system.setup_gate = threading.Event()
    async with make_panel() as p:
        first = asyncio.ensure_future(p.client.post("/api/setup", json={},
                                                    headers=p.post_headers()))
        await wait_until(lambda: len(fake_system.setup_calls) == 1)
        s = await get_state(p)
        assert s["setup"]["busy"] is True and s["settings_busy"] is True
        r = await p.client.post("/api/setup", json={}, headers=p.post_headers())
        assert r.status == 409
        r = await p.client.post("/api/uninstall", headers=p.post_headers())
        assert r.status == 409
        fake_system.setup_gate.set()
        assert (await (await first).json())["ok"] is True
        assert len(fake_system.setup_calls) == 1


@pytest.mark.asyncio
async def test_start_without_setup(fake_system):
    hooks = Hooks(gated=True)
    async with make_panel(hooks=hooks.make()) as p:
        r = await p.client.post("/api/setup/skip", headers=p.post_headers())
        body = await r.json()
        assert body["ok"] is True and body["message"] == "Started without setup (fake)."
        assert hooks.skip_calls == 1 and body["setup"]["gated"] is False
        assert fake_system.setup_calls == []


@pytest.mark.asyncio
async def test_uninstall_button_starts_the_uninstaller(fake_system):
    async with make_panel() as p:
        r = await p.client.post("/api/uninstall", headers=p.post_headers())
        body = await r.json()
        assert body == {"ok": True, "message": "PhoneCam's uninstaller has started (fake)."}
        assert fake_system.uninstaller_calls == 1 and fake_system.uninstaller_args == []
        r = await p.client.post("/api/uninstall", headers=p.auth())        # no CSRF header
        assert r.status == 403
        assert fake_system.uninstaller_calls == 1


@pytest.mark.asyncio
async def test_uninstall_button_passes_the_apps_test_flags(fake_system):
    flags = ["--no-tray", "--port", "18443", "--host", "127.0.0.1"]
    hooks = panel_server.SetupHooks(child_args=lambda: list(flags))
    async with make_panel(hooks=hooks) as p:
        r = await p.client.post("/api/uninstall", headers=p.post_headers())
        assert (await r.json())["ok"] is True
        assert fake_system.uninstaller_args == flags


@pytest.mark.asyncio
async def test_frozen_wording_for_setup_cmd_messages(fake_system, monkeypatch):
    from phonecam import vcam
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    fixed = panel_server.frozen_wording("Fix: double-click Setup.cmd in the PhoneCam folder again.")
    assert fixed == "Fix: click Finish setup in the PhoneCam window."
    fixed = panel_server.frozen_wording("Fix: double-click Setup.cmd in PhoneCam's source folder again.")
    assert fixed == "Fix: click Finish setup in the PhoneCam window."
    obs = panel_server.frozen_wording(vcam.MSG_NOT_INSTALLED)
    assert "Setup.cmd" not in obs and "by itself" in obs
    async with make_panel() as p:
        p.state.set_vcam(ok=False, error=vcam.MSG_NOT_INSTALLED)
        s = await get_state(p)
        assert "Setup.cmd" not in s["vcam"]["error"]
        assert s["frozen"] is True
    monkeypatch.delattr(sys, "frozen")
    assert panel_server.frozen_wording(vcam.MSG_NOT_INSTALLED) == vcam.MSG_NOT_INSTALLED


@pytest.mark.asyncio
async def test_panel_page_has_setup_controls_and_stays_csp_safe(fake_system):
    async with make_panel() as p:
        r = await p.client.get("/", headers=p.auth())
        html = await r.text()
        for element_id in ("setup-card", "setup-rename", "setup-desktop", "btn-setup", "setup-msg",
                           "btn-skip", "btn-fix", "btn-uninstall", "setup-done"):
            assert f'id="{element_id}"' in html, element_id
        assert "Finish setup" in html and "Uninstall PhoneCam" in html
        assert "Setup.cmd" not in html
        lowered = html.lower()
        assert "<script>" not in lowered and " onclick=" not in lowered and " style=" not in lowered
        r = await p.client.get("/static/panel.js", headers=p.auth())
        js = await r.text()
        for path in ("/api/setup", "/api/setup/skip", "/api/uninstall"):
            assert f'"{path}"' in js
        assert ".innerHTML" not in js
