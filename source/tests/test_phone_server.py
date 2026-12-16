"""Tests for phonecam.phone_server: HTTP routes, headers, pairing API, WebSocket protocol."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import ssl
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import AsyncIterator, Callable

import aiohttp
import pytest
from aiohttp import WSMsgType, web
from aiohttp.test_utils import TestClient, TestServer
from yarl import URL

from phonecam import __version__, phone_server, security
from phonecam.config import Config
from phonecam.phone_server import build_phone_app, content_security_policy
from phonecam.security import DeviceStore, PairingManager
from phonecam.state import AppState

HOSTNAME = "TEST-LAPTOP"
TIMEOUT = 5.0

SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "Permissions-Policy": "camera=(self), microphone=(), geolocation=()",
    "Cache-Control": "no-store",
    "Cross-Origin-Opener-Policy": "same-origin",
}


# ------------------------------------------------------------------ fakes
class FakeFrameError(ValueError):
    """Stands in for frames.FrameError (a ValueError subclass)."""


class FakeSink:
    """Records frames; b"BAD..." frames raise like a bad JPEG, b"BOOM..." crash."""

    def __init__(self, state: AppState, delay_for: Callable[[bytes], float] | None = None) -> None:
        self.state = state
        self.delay_for = delay_for or (lambda _data: 0.0)
        self.received: list[bytes] = []
        self.thread_ids: set[int] = set()
        self.max_concurrency = 0
        self._active = 0
        self._lock = threading.Lock()

    def process_jpeg(self, data: bytes) -> tuple[int, int]:
        with self._lock:
            self._active += 1
            self.max_concurrency = max(self.max_concurrency, self._active)
        try:
            self.thread_ids.add(threading.get_ident())
            time.sleep(self.delay_for(data))
            if data.startswith(b"BAD"):
                self.state.frame_dropped()
                raise FakeFrameError("not a JPEG")
            if data.startswith(b"BOOM"):
                raise RuntimeError("unexpected failure")
            self.received.append(bytes(data))
            self.state.frame_received(bytes(data), 640, 360)
            return 640, 360
        finally:
            with self._lock:
                self._active -= 1


class FakePeerFilter:
    def __init__(self, allow: bool = True, lan: bool = True) -> None:
        self.allow = allow
        self.lan = lan
        self.seen: list[str] = []

    def is_allowed(self, ip: str) -> bool:
        self.seen.append(ip)
        return self.allow

    def subnet_mode(self) -> bool:
        return self.lan


@dataclass
class Env:
    tmp_path: Path
    state: AppState
    devices: DeviceStore
    pairing: PairingManager
    sink: FakeSink
    peer_filter: FakePeerFilter
    cfg: Config
    web_dir: Path
    clock: list = field(default_factory=lambda: [1_000_000.0])
    notices: list = field(default_factory=list)
    apk_path: Path | None = None          # /app/PhoneCam.apk (not created by the fixture)

    def build(self) -> web.Application:
        return build_phone_app(state=self.state, devices=self.devices, pairing=self.pairing,
                               sink=self.sink, peer_filter=self.peer_filter, cfg=self.cfg,
                               hostname=HOSTNAME, web_dir=self.web_dir,
                               notify=self.notices.append, apk_path=self.apk_path)


@pytest.fixture(autouse=True)
def _data_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("PHONECAM_DATA_DIR", str(tmp_path / "data"))


@pytest.fixture
def env(tmp_path) -> Env:
    web_dir = tmp_path / "web" / "phone"
    web_dir.mkdir(parents=True)
    (web_dir / "index.html").write_text("<!doctype html><title>PhoneCam test</title>", encoding="utf-8")
    (web_dir / "app.js").write_text("console.log('app');", encoding="utf-8")
    (web_dir / "style.css").write_text("body{}", encoding="utf-8")
    (web_dir / "manifest.webmanifest").write_text('{"name":"PhoneCam"}', encoding="utf-8")
    (web_dir / "icon-192.png").write_bytes(b"\x89PNG\r\n\x1a\nfake")
    (web_dir / "logo.svg").write_text("<svg xmlns='http://www.w3.org/2000/svg'/>", encoding="utf-8")
    (web_dir / "notes.txt").write_text("not served", encoding="utf-8")
    (web_dir / "sub").mkdir()
    (web_dir / "sub" / "nested.js").write_text("nested", encoding="utf-8")
    (tmp_path / "web" / "secret.txt").write_text("TOP-SECRET", encoding="utf-8")

    state = AppState()
    devices = DeviceStore(tmp_path / "devices.json")
    clock = [1_000_000.0]
    pairing = PairingManager(devices, ttl=600, clock=lambda: clock[0])
    cfg = Config(width=1280, height=720, fps=30)
    return Env(tmp_path=tmp_path, state=state, devices=devices, pairing=pairing,
               sink=FakeSink(state), peer_filter=FakePeerFilter(), cfg=cfg,
               web_dir=web_dir, clock=clock, apk_path=tmp_path / "web" / "android" / "PhoneCam.apk")


@contextlib.asynccontextmanager
async def serve(env: Env) -> AsyncIterator[tuple[TestClient, web.Application]]:
    app = env.build()
    async with TestClient(TestServer(app)) as client:
        yield client, app


def origin(client: TestClient) -> str:
    return f"https://{client.host}:{client.port}"


def host(client: TestClient) -> str:
    return f"{client.host}:{client.port}"


def assert_security_headers(resp: aiohttp.ClientResponse, client: TestClient) -> None:
    for name, value in SECURITY_HEADERS.items():
        assert resp.headers.get(name) == value, name
    csp = resp.headers.get("Content-Security-Policy")
    assert csp == content_security_policy(host(client))
    assert f"connect-src 'self' wss://{host(client)};" in csp


async def wait_until(predicate: Callable[[], bool], timeout: float = TIMEOUT) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("condition not met in time")
        await asyncio.sleep(0.01)


async def ws_open(client: TestClient, **headers) -> aiohttp.ClientWebSocketResponse:
    hdrs = {"Origin": origin(client)}
    hdrs.update(headers)
    return await client.ws_connect("/ws", headers=hdrs)


async def say_hello(ws: aiohttp.ClientWebSocketResponse, token: str) -> dict:
    await ws.send_json({"type": "hello", "version": 1, "token": token,
                        "client": {"name": "Test phone", "ua": "pytest"}})
    return await ws.receive_json(timeout=TIMEOUT)


async def expect_close(ws: aiohttp.ClientWebSocketResponse, code: int) -> None:
    msg = await ws.receive(timeout=TIMEOUT)
    assert msg.type == WSMsgType.CLOSE, msg
    assert msg.data == code
    assert ws.close_code == code


# =================================================================== HTTP
@pytest.mark.asyncio
async def test_index_and_headers(env):
    async with serve(env) as (client, _app):
        resp = await client.get("/")
        assert resp.status == 200
        assert resp.headers["Content-Type"] == "text/html; charset=utf-8"
        assert "PhoneCam test" in await resp.text()
        assert_security_headers(resp, client)


@pytest.mark.asyncio
@pytest.mark.parametrize("path, ctype, body", [
    ("/static/app.js", "text/javascript; charset=utf-8", b"console.log('app');"),
    ("/static/style.css", "text/css; charset=utf-8", b"body{}"),
    ("/static/manifest.webmanifest", "application/manifest+json; charset=utf-8", b'{"name":"PhoneCam"}'),
    ("/manifest.webmanifest", "application/manifest+json; charset=utf-8", b'{"name":"PhoneCam"}'),
    ("/static/icon-192.png", "image/png", b"\x89PNG\r\n\x1a\nfake"),
    ("/static/logo.svg", "image/svg+xml", b"<svg xmlns='http://www.w3.org/2000/svg'/>"),
    ("/static/index.html", "text/html; charset=utf-8", b"<!doctype html><title>PhoneCam test</title>"),
])
async def test_static_files(env, path, ctype, body):
    async with serve(env) as (client, _app):
        resp = await client.get(path)
        assert resp.status == 200
        assert resp.headers["Content-Type"] == ctype
        assert await resp.read() == body
        assert_security_headers(resp, client)


@pytest.mark.asyncio
@pytest.mark.parametrize("raw_path", [
    "/static/..%2Fsecret.txt",
    "/static/%2e%2e%2fsecret.txt",
    "/static/..%5Csecret.txt",
    "/static/..%5C..%5Csecret.txt",
    "/static/%2e%2e",
    "/static/../secret.txt",        # dot segments are normalised to /secret.txt: no route
    "/static/../../secret.txt",
    "/static/sub%2Fnested.js",
    "/static/sub%5Cnested.js",
    "/static/sub/nested.js",
    "/static/notes.txt",            # exists, but .txt is not a served type
    "/static/.hidden.js",
    "/static/APP.JS",               # Windows would open app.js; we require an exact name
    "/static/app.js.",
    "/static/app.js%20",
    "/static/app.js::$DATA",
    "/static/app.js%00",
    "/static/nul.js",
    "/static/CON.css",
    "/static/C:%5CWindows%5Cwin.ini",
    "/static/missing.js",
    "/static/",
])
async def test_static_traversal_rejected(env, raw_path):
    async with serve(env) as (client, _app):
        resp = await client.get(URL(raw_path, encoded=True))
        body = await resp.read()
        assert resp.status == 404
        assert b"TOP-SECRET" not in body and b"nested" not in body and b"not served" not in body
        assert_security_headers(resp, client)


@pytest.mark.asyncio
async def test_unknown_route_404_has_headers(env):
    async with serve(env) as (client, _app):
        resp = await client.get("/nope")
        assert resp.status == 404
        assert_security_headers(resp, client)
        resp = await client.post("/api/info")                     # wrong method
        assert resp.status == 405
        assert_security_headers(resp, client)


@pytest.mark.asyncio
async def test_missing_index_gives_404(env):
    (env.web_dir / "index.html").unlink()
    async with serve(env) as (client, _app):
        resp = await client.get("/")
        assert resp.status == 404
        assert_security_headers(resp, client)


@pytest.mark.asyncio
async def test_peer_filter_blocks_everything_and_logs_once(env, caplog):
    env.peer_filter.allow = False
    async with serve(env) as (client, _app):
        with caplog.at_level(logging.WARNING, logger="phonecam.phone_server"):
            for path in ("/", "/api/info", "/static/app.js", "/nope"):
                resp = await client.get(path)
                assert resp.status == 403
                assert resp.headers["Content-Type"].startswith("text/plain")
                assert "same Wi-Fi network" in await resp.text()
                assert_security_headers(resp, client)
            resp = await client.post("/api/pair", json={"code": "x", "name": "y"})
            assert resp.status == 403
            with pytest.raises(aiohttp.WSServerHandshakeError) as info:
                await ws_open(client)
            assert info.value.status == 403
        blocked = [r for r in caplog.records if "Blocked a connection" in r.getMessage()]
        assert len(blocked) == 1                                    # once per IP per minute
        assert env.peer_filter.seen and set(env.peer_filter.seen) == {"127.0.0.1"}


@pytest.mark.asyncio
async def test_peer_filter_hotspot_mode_explains_the_setting(env):
    env.peer_filter.allow = False
    env.peer_filter.lan = False
    async with serve(env) as (client, _app):
        resp = await client.get("/")
        assert resp.status == 403
        text = await resp.text()
        assert "hotspot" in text and "Allow phones on the same Wi-Fi" in text


@pytest.mark.asyncio
async def test_peer_filter_exception_means_deny(env):
    class Broken:
        def is_allowed(self, ip):
            raise RuntimeError("boom")
    env.peer_filter = Broken()  # type: ignore[assignment]
    async with serve(env) as (client, _app):
        assert (await client.get("/api/info")).status == 403


@pytest.mark.asyncio
async def test_api_info(env):
    async with serve(env) as (client, _app):
        resp = await client.get("/api/info")
        assert resp.status == 200
        assert resp.headers["Content-Type"].startswith("application/json")
        # No laptop name before pairing: anyone who reaches the port may ask.
        assert await resp.json() == {"app": "PhoneCam", "version": __version__}
        assert HOSTNAME not in await resp.text()
        assert_security_headers(resp, client)


def test_csp_rejects_injected_host():
    assert "wss://" not in content_security_policy("evil; script-src *")
    assert "wss://" not in content_security_policy(None)
    assert "wss://[fe80::1]:8443" in content_security_policy("[fe80::1]:8443")
    assert "wss://10.42.7.35:8443;" in content_security_policy("10.42.7.35:8443")


# ------------------------------------------------------------- /api/pair
@pytest.mark.asyncio
async def test_pair_success(env, caplog):
    code, _ = env.pairing.current()
    async with serve(env) as (client, _app):
        with caplog.at_level(logging.DEBUG, logger="phonecam"):
            resp = await client.post("/api/pair", json={"code": code, "name": " Pixel\n8 "},
                                     headers={"Origin": origin(client)})
            assert resp.status == 200
            data = await resp.json()
        assert set(data) == {"token", "device_id", "device_name", "laptop"}
        assert data["device_name"] == "Pixel 8" and data["laptop"] == HOSTNAME
        assert env.devices.verify(data["token"]).id == data["device_id"]
        assert_security_headers(resp, client)
        # Logged with name and IP, never the token or the code.
        assert "Pixel 8" in caplog.text and "127.0.0.1" in caplog.text
        assert data["token"] not in caplog.text and code not in caplog.text
        # The laptop's user is told (tray message), so a pairing they didn't make shows up.
        assert env.notices and "New phone paired: Pixel 8" in env.notices[-1]

        # The code is single use.
        resp = await client.post("/api/pair", json={"code": code, "name": "again"})
        assert resp.status == 401
        assert await resp.json() == {"error": "invalid_code"}


@pytest.mark.asyncio
async def test_pair_without_origin_and_default_name(env):
    code, _ = env.pairing.current()
    async with serve(env) as (client, _app):
        resp = await client.post("/api/pair", json={"code": code})
        assert resp.status == 200
        assert (await resp.json())["device_name"] == "Phone"


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_origin", ["https://evil.example", "http://{host}", "null",
                                        "https://{host}.evil.example"])
async def test_pair_bad_origin(env, bad_origin):
    code, _ = env.pairing.current()
    async with serve(env) as (client, _app):
        resp = await client.post("/api/pair", json={"code": code, "name": "x"},
                                 headers={"Origin": bad_origin.format(host=host(client))})
        assert resp.status == 403
        assert_security_headers(resp, client)
    assert env.devices.list() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("body, ctype", [
    (b'{"code": "abc", "name": "x"}', "text/plain"),
    (b'{"code": "abc", "name": "x"}', "application/x-www-form-urlencoded"),
    (b"{not json", "application/json"),
    (b"\xff\xfe", "application/json"),
    (b"[1, 2]", "application/json"),
    (b'{"name": "x"}', "application/json"),
    (b'{"code": 5, "name": "x"}', "application/json"),
    (b'{"code": "", "name": "x"}', "application/json"),
    (b'{"code": "abc", "name": 7}', "application/json"),
    (b"", "application/json"),
])
async def test_pair_bad_requests(env, body, ctype):
    async with serve(env) as (client, _app):
        resp = await client.post("/api/pair", data=body, headers={"Content-Type": ctype})
        assert resp.status == 400
        assert await resp.json() == {"error": "bad_request"}
        assert_security_headers(resp, client)


@pytest.mark.asyncio
async def test_pair_oversized_body(env):
    code, _ = env.pairing.current()
    big = json.dumps({"code": code, "name": "x" * 3000}).encode()
    async with serve(env) as (client, _app):
        resp = await client.post("/api/pair", data=big, headers={"Content-Type": "application/json"})
        assert resp.status == 400

        async def chunks():                       # chunked: no Content-Length to trust
            for _ in range(3):
                yield b'{"code": "' + code.encode() + b'", "name": "' + b"y" * 1000
            yield b'"}'
        resp = await client.post("/api/pair", data=chunks(),
                                 headers={"Content-Type": "application/json"})
        assert resp.status == 400
    assert env.devices.list() == []


@pytest.mark.asyncio
async def test_pair_body_exactly_at_limit_is_accepted(env):
    code, _ = env.pairing.current()
    prefix = json.dumps({"code": code, "name": ""}).encode()
    body = prefix[:-2] + b" " * (2048 - len(prefix)) + prefix[-2:]     # pad inside the JSON
    assert len(body) == 2048
    async with serve(env) as (client, _app):
        resp = await client.post("/api/pair", data=body, headers={"Content-Type": "application/json"})
        assert resp.status == 200, await resp.text()


@pytest.mark.asyncio
async def test_default_web_dir_is_config_web_dir(env, monkeypatch):
    monkeypatch.setattr(phone_server.config, "WEB_DIR", env.web_dir.parent)
    app = build_phone_app(state=env.state, devices=env.devices, pairing=env.pairing,
                          sink=env.sink, peer_filter=env.peer_filter, cfg=env.cfg,
                          hostname=HOSTNAME)
    async with TestClient(TestServer(app)) as client:
        resp = await client.get("/")
        assert resp.status == 200 and "PhoneCam test" in await resp.text()


# ============================================================ Android app (APK)
APK_BYTES = b"PK\x03\x04" + bytes(range(256)) * 300        # stands in for a real APK


def write_apk(env: Env, data: bytes = APK_BYTES) -> Path:
    assert env.apk_path is not None
    env.apk_path.parent.mkdir(parents=True, exist_ok=True)
    env.apk_path.write_bytes(data)
    return env.apk_path


@pytest.mark.asyncio
async def test_apk_download(env):
    write_apk(env)
    async with serve(env) as (client, _app):
        resp = await client.get("/app/PhoneCam.apk")
        assert resp.status == 200
        assert resp.headers["Content-Type"] == "application/vnd.android.package-archive"
        assert resp.headers["Content-Disposition"] == 'attachment; filename="PhoneCam.apk"'
        assert resp.headers["Content-Length"] == str(len(APK_BYTES))
        assert await resp.read() == APK_BYTES
        assert_security_headers(resp, client)          # incl. nosniff and Cache-Control: no-store


@pytest.mark.asyncio
async def test_apk_head_gives_the_size_without_the_body(env):
    write_apk(env)
    async with serve(env) as (client, _app):
        resp = await client.head("/app/PhoneCam.apk")
        assert resp.status == 200
        assert resp.headers["Content-Length"] == str(len(APK_BYTES))
        assert resp.headers["Content-Type"] == "application/vnd.android.package-archive"
        assert await resp.read() == b""
        assert_security_headers(resp, client)


@pytest.mark.asyncio
async def test_apk_missing_is_404(env):
    async with serve(env) as (client, _app):
        for method in ("GET", "HEAD"):
            resp = await client.request(method, "/app/PhoneCam.apk")
            assert resp.status == 404, method
            assert resp.headers["Content-Type"].startswith("text/plain")
            assert_security_headers(resp, client)
    env.apk_path.mkdir(parents=True)                 # a folder by that name isn't served either
    async with serve(env) as (client, _app):
        assert (await client.get("/app/PhoneCam.apk")).status == 404


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/app/phonecam.apk", "/app/PhoneCam.apk/", "/app/",
                                  "/app/..%2Fphone%2Findex.html", "/static/PhoneCam.apk"])
async def test_apk_only_at_its_exact_path(env, path):
    write_apk(env)
    (env.web_dir / "PhoneCam.apk").write_bytes(APK_BYTES)    # .apk is never a static file
    async with serve(env) as (client, _app):
        resp = await client.get(URL(path, encoded=True))
        assert resp.status == 404
        assert await resp.read() != APK_BYTES


@pytest.mark.asyncio
async def test_apk_post_not_allowed(env):
    write_apk(env)
    async with serve(env) as (client, _app):
        resp = await client.post("/app/PhoneCam.apk")
        assert resp.status == 405


@pytest.mark.asyncio
async def test_apk_size_cap(env, monkeypatch, caplog):
    write_apk(env)
    monkeypatch.setattr(phone_server, "MAX_APK_BYTES", len(APK_BYTES) - 1)
    async with serve(env) as (client, _app):
        with caplog.at_level(logging.WARNING, logger="phonecam.phone_server"):
            for method in ("GET", "HEAD", "GET"):
                assert (await client.request(method, "/app/PhoneCam.apk")).status == 404, method
    too_big = [r for r in caplog.records if "larger than" in r.getMessage()]
    assert len(too_big) == 1, "the warning is logged once, not on every request"
    monkeypatch.setattr(phone_server, "MAX_APK_BYTES", len(APK_BYTES))
    async with serve(env) as (client, _app):
        assert (await client.get("/app/PhoneCam.apk")).status == 200


@pytest.mark.asyncio
async def test_apk_is_checked_off_the_event_loop(env, monkeypatch):
    write_apk(env)
    loop_threads: list[int] = []
    real = phone_server._apk_size

    def spy(path):
        loop_threads.append(threading.get_ident())
        return real(path)
    monkeypatch.setattr(phone_server, "_apk_size", spy)
    async with serve(env) as (client, _app):
        assert (await client.get("/app/PhoneCam.apk")).status == 200
        assert (await client.head("/app/PhoneCam.apk")).status == 200
    assert len(loop_threads) == 2 and threading.get_ident() not in loop_threads


@pytest.mark.asyncio
async def test_apk_download_can_resume(env):
    """Range requests: Chrome can resume a download the hotspot interrupted."""
    write_apk(env)
    async with serve(env) as (client, _app):
        resp = await client.get("/app/PhoneCam.apk", headers={"Range": "bytes=1000-"})
        assert resp.status == 206
        assert resp.headers["Content-Range"] == f"bytes 1000-{len(APK_BYTES) - 1}/{len(APK_BYTES)}"
        assert resp.headers["Content-Type"] == "application/vnd.android.package-archive"
        assert await resp.read() == APK_BYTES[1000:]


@pytest.mark.asyncio
async def test_apk_blocked_by_the_peer_filter(env):
    write_apk(env)
    env.peer_filter.allow = False
    async with serve(env) as (client, _app):
        resp = await client.get("/app/PhoneCam.apk")
        assert resp.status == 403
        assert APK_BYTES not in await resp.read()


@pytest.mark.asyncio
async def test_default_apk_path_is_config_web_dir(env, monkeypatch):
    web_root = env.tmp_path / "default-web"
    (web_root / "android").mkdir(parents=True)
    (web_root / "android" / "PhoneCam.apk").write_bytes(APK_BYTES)
    monkeypatch.setattr(phone_server.config, "WEB_DIR", web_root)
    app = build_phone_app(state=env.state, devices=env.devices, pairing=env.pairing,
                          sink=env.sink, peer_filter=env.peer_filter, cfg=env.cfg,
                          hostname=HOSTNAME, web_dir=env.web_dir)
    async with TestClient(TestServer(app)) as client:
        resp = await client.get("/app/PhoneCam.apk")
        assert resp.status == 200 and await resp.read() == APK_BYTES


@pytest.mark.asyncio
async def test_real_phone_pages_are_served(env):
    """The real web/phone files, including the app install page and its script."""
    app = build_phone_app(state=env.state, devices=env.devices, pairing=env.pairing,
                          sink=env.sink, peer_filter=env.peer_filter, cfg=env.cfg,
                          hostname=HOSTNAME)
    async with TestClient(TestServer(app)) as client:
        for path, ctype, needle in [
            ("/", "text/html; charset=utf-8", "/static/app.js"),
            ("/static/app.html", "text/html; charset=utf-8", "/static/app-install.js"),
            ("/static/app-install.js", "text/javascript; charset=utf-8", "phonecam.v1.pendingPair"),
            ("/static/app.js", "text/javascript; charset=utf-8", "phonecam.v1.useApp"),
        ]:
            resp = await client.get(path)
            assert resp.status == 200, path
            assert resp.headers["Content-Type"] == ctype, path
            assert needle in await resp.text(), path
            assert_security_headers(resp, client)


@pytest.mark.asyncio
async def test_pair_rate_limited(env):
    code, _ = env.pairing.current()
    async with serve(env) as (client, _app):
        for _ in range(5):
            resp = await client.post("/api/pair", json={"code": "wrong", "name": "x"})
            assert resp.status == 401
        resp = await client.post("/api/pair", json={"code": "still wrong", "name": "x"})
        assert resp.status == 429
        data = await resp.json()
        assert data["error"] == "rate_limited"
        assert isinstance(data["retry_after"], int) and 1 <= data["retry_after"] <= 300
        assert resp.headers["Retry-After"] == str(data["retry_after"])
        assert_security_headers(resp, client)
        # The right code is never refused, not even from the rate-limited address.
        resp = await client.post("/api/pair", json={"code": code, "name": "x"})
        assert resp.status == 200


@pytest.mark.asyncio
async def test_pair_save_failure_is_500(env, monkeypatch):
    code, _ = env.pairing.current()

    def boom(*_a, **_k):
        raise OSError("disk full")
    monkeypatch.setattr(security, "write_json_atomic", boom)
    async with serve(env) as (client, _app):
        resp = await client.post("/api/pair", json={"code": code, "name": "x"})
        assert resp.status == 500
        assert await resp.json() == {"error": "server_error"}


# ============================================================== WebSocket
@pytest.mark.asyncio
async def test_ws_welcome_and_state_transitions(env, caplog):
    device, token = env.devices.add("Pixel 8")
    async with serve(env) as (client, _app):
        with caplog.at_level(logging.DEBUG, logger="phonecam"):
            ws = await ws_open(client)
            welcome = await say_hello(ws, token)
            assert welcome == {"type": "welcome", "laptop": HOSTNAME, "device_name": "Pixel 8",
                               "width": 1280, "height": 720, "fps": 30, "max_in_flight": 2}
            phone = env.state.phone
            assert phone.connected and phone.device_id == device.id
            assert phone.device_name == "Pixel 8" and phone.remote_ip == "127.0.0.1"
            assert env.devices.get(device.id).last_seen is not None        # touched

            await ws.send_json({"type": "state", "state": "paused", "camera": "Back\ncamera"})
            await wait_until(lambda: env.state.phone.paused)
            assert env.state.phone.camera_label == "Back camera"
            await ws.send_json({"type": "state", "state": "live"})
            await wait_until(lambda: not env.state.phone.paused)
            assert env.state.phone.camera_label == "Back camera"            # unchanged
            await ws.send_json({"type": "state", "state": "bogus"})           # ignored

            await ws.send_json({"type": "something-new", "x": 1})            # ignored
            await ws.send_str("not json")                                    # ignored
            await ws.send_json({"type": "ping", "t": 123.5})
            assert await ws.receive_json(timeout=TIMEOUT) == {"type": "pong", "t": 123.5}
            await ws.send_json({"type": "ping", "t": {"nested": True}})
            assert await ws.receive_json(timeout=TIMEOUT) == {"type": "pong", "t": None}
            assert env.state.phone.connected

            await ws.close()
            await wait_until(lambda: not env.state.phone.connected)
        assert token not in caplog.text
        assert "Pixel 8" in caplog.text


@pytest.mark.asyncio
async def test_ws_requires_matching_origin(env):
    async with serve(env) as (client, _app):
        for hdrs in ({}, {"Origin": "https://evil.example"}, {"Origin": f"http://{host(client)}"}):
            with pytest.raises(aiohttp.WSServerHandshakeError) as info:
                await client.ws_connect("/ws", headers=hdrs)
            assert info.value.status == 403
        # A plain GET (no upgrade) is refused politely.
        resp = await client.get("/ws", headers={"Origin": origin(client)})
        assert resp.status == 400
        assert_security_headers(resp, client)


@pytest.mark.asyncio
async def test_ws_hello_timeout(env, monkeypatch):
    monkeypatch.setattr(phone_server, "HELLO_TIMEOUT_S", 0.2)
    async with serve(env) as (client, _app):
        ws = await ws_open(client)
        assert await ws.receive_json(timeout=TIMEOUT) == {"type": "error", "code": "timeout"}
        await expect_close(ws, 4408)
    assert not env.state.phone.connected


@pytest.mark.asyncio
@pytest.mark.parametrize("hello", [
    "not json",
    "[1, 2, 3]",
    '{"type": "ping", "t": 1}',
    '{"type": "hello", "version": 1}',
    '{"type": "hello", "version": 2, "token": "abc"}',
    '{"type": "hello", "version": true, "token": "abc"}',
    '{"type": "hello", "version": 1, "token": 12345}',
    '{"type": "hello", "version": 1, "token": ""}',
])
async def test_ws_bad_hello(env, hello):
    async with serve(env) as (client, _app):
        ws = await ws_open(client)
        await ws.send_str(hello)
        assert await ws.receive_json(timeout=TIMEOUT) == {"type": "error", "code": "bad_hello"}
        await expect_close(ws, 4400)


@pytest.mark.asyncio
async def test_ws_unknown_and_revoked_tokens(env):
    device, token = env.devices.add("Phone")
    env.devices.revoke(device.id)
    async with serve(env) as (client, _app):
        for bad in ("x" * 43, token):
            ws = await ws_open(client)
            assert await say_hello(ws, bad) == {"type": "error", "code": "unauthorized"}
            await expect_close(ws, 4401)
    assert not env.state.phone.connected


@pytest.mark.asyncio
async def test_ws_binary_before_hello(env):
    async with serve(env) as (client, _app):
        ws = await ws_open(client)
        await ws.send_bytes(b"\xff\xd8\xff")
        assert await ws.receive_json(timeout=TIMEOUT) == {"type": "error", "code": "bad_hello"}
        await expect_close(ws, 4400)
    assert env.sink.received == []


@pytest.mark.asyncio
async def test_ws_oversized_text(env):
    _device, token = env.devices.add("Phone")
    async with serve(env) as (client, _app):
        ws = await ws_open(client)                                 # before hello
        await ws.send_str("x" * (16 * 1024 + 1))
        await expect_close(ws, 1009)

        ws = await ws_open(client)                                 # after hello
        assert (await say_hello(ws, token))["type"] == "welcome"
        await ws.send_str(json.dumps({"type": "ping", "pad": "é" * 9000}))   # > 16 KiB as UTF-8
        await expect_close(ws, 1009)
        await wait_until(lambda: not env.state.phone.connected)


@pytest.mark.asyncio
async def test_ws_frames_processed_and_acked_in_order(env):
    # Earlier frames take longer, so any parallelism would reorder them.
    env.sink.delay_for = lambda data: 0.06 - 0.01 * int(data.split(b"-")[1])
    _device, token = env.devices.add("Phone")
    frames = [b"JPEG-0", b"JPEG-1", b"BAD-2", b"JPEG-3", b"BOOM-4", b"JPEG-5"]
    async with serve(env) as (client, _app):
        ws = await ws_open(client)
        assert (await say_hello(ws, token))["type"] == "welcome"
        for frame in frames:                       # more than max_in_flight: server must cope
            await ws.send_bytes(frame)
        acks = [await ws.receive_json(timeout=TIMEOUT) for _ in frames]
        assert acks == [
            {"type": "ack", "ok": True},
            {"type": "ack", "ok": True},
            {"type": "ack", "ok": False, "reason": "bad_frame"},
            {"type": "ack", "ok": True},
            {"type": "ack", "ok": False, "reason": "bad_frame"},
            {"type": "ack", "ok": True},
        ]
        assert env.sink.received == [b"JPEG-0", b"JPEG-1", b"JPEG-3", b"JPEG-5"]
        assert len(env.sink.thread_ids) == 1 and env.sink.max_concurrency == 1
        assert threading.get_ident() not in env.sink.thread_ids     # never on the event loop
        assert env.state.phone.frames == 4 and env.state.phone.dropped == 2

        # A second session reuses the same single worker thread.
        ws2 = await ws_open(client)
        assert (await say_hello(ws2, token))["type"] == "welcome"
        await ws2.send_bytes(b"JPEG-0")
        assert await ws2.receive_json(timeout=TIMEOUT) == {"type": "ack", "ok": True}
        assert len(env.sink.thread_ids) == 1


@pytest.mark.asyncio
async def test_ws_oversized_frames(env, monkeypatch):
    monkeypatch.setattr(phone_server, "MAX_FRAME", 1000)
    _device, token = env.devices.add("Phone")
    async with serve(env) as (client, _app):
        ws = await ws_open(client)
        assert (await say_hello(ws, token))["type"] == "welcome"
        await ws.send_bytes(b"JPEG" + b"x" * 1500)     # over MAX_FRAME, under max_msg_size
        assert await ws.receive_json(timeout=TIMEOUT) == {"type": "ack", "ok": False,
                                                          "reason": "bad_frame"}
        assert env.sink.received == [] and env.state.phone.dropped == 1
        await ws.send_bytes(b"JPEG" + b"x" * 5000)     # over max_msg_size: aiohttp closes
        await expect_close(ws, 1009)


@pytest.mark.asyncio
async def test_ws_newest_session_replaces_old(env):
    dev_a, token_a = env.devices.add("Phone A")
    dev_b, token_b = env.devices.add("Phone B")
    async with serve(env) as (client, _app):
        ws_a = await ws_open(client)
        assert (await say_hello(ws_a, token_a))["type"] == "welcome"
        ws_b = await ws_open(client)
        assert (await say_hello(ws_b, token_b))["type"] == "welcome"

        assert await ws_a.receive_json(timeout=TIMEOUT) == {"type": "replaced"}
        await expect_close(ws_a, 4409)
        await asyncio.sleep(0.1)                  # let the old handler finish
        assert env.state.phone.connected and env.state.phone.device_id == dev_b.id

        await ws_b.send_bytes(b"JPEG-1")
        assert await ws_b.receive_json(timeout=TIMEOUT) == {"type": "ack", "ok": True}
        await ws_b.send_json({"type": "state", "state": "paused"})
        await wait_until(lambda: env.state.phone.paused)

        # The same phone reconnecting also replaces its own stale session.
        ws_b2 = await ws_open(client)
        assert (await say_hello(ws_b2, token_b))["type"] == "welcome"
        assert await ws_b.receive_json(timeout=TIMEOUT) == {"type": "replaced"}
        await expect_close(ws_b, 4409)
        await asyncio.sleep(0.1)
        assert env.state.phone.connected and not env.state.phone.paused   # fresh session


@pytest.mark.asyncio
async def test_ws_other_phone_cannot_take_over_while_streaming(env):
    dev_a, token_a = env.devices.add("Phone A")
    _dev_b, token_b = env.devices.add("Phone B")
    async with serve(env) as (client, _app):
        ws_a = await ws_open(client)
        assert (await say_hello(ws_a, token_a))["type"] == "welcome"
        await ws_a.send_bytes(b"JPEG-1")
        assert await ws_a.receive_json(timeout=TIMEOUT) == {"type": "ack", "ok": True}
        assert env.state.is_streaming()

        # Another paired phone is refused while A is live: no silent picture swap.
        ws_b = await ws_open(client)
        assert await say_hello(ws_b, token_b) == {"type": "error", "code": "busy"}
        await expect_close(ws_b, phone_server.CLOSE_BUSY)
        assert phone_server.CLOSE_BUSY == 4423
        assert env.state.phone.device_id == dev_a.id
        await ws_a.send_bytes(b"JPEG-2")                       # A keeps streaming
        assert await ws_a.receive_json(timeout=TIMEOUT) == {"type": "ack", "ok": True}

        # The same phone (a reload, a second tab) may still replace its own session.
        ws_a2 = await ws_open(client)
        assert (await say_hello(ws_a2, token_a))["type"] == "welcome"
        assert await ws_a.receive_json(timeout=TIMEOUT) == {"type": "replaced"}
        await expect_close(ws_a, 4409)


@pytest.mark.asyncio
async def test_ws_notifies_when_a_different_phone_connects(env):
    _dev_a, token_a = env.devices.add("Phone A")
    async with serve(env) as (client, _app):
        ws = await ws_open(client)
        assert (await say_hello(ws, token_a))["type"] == "welcome"
        assert env.notices == []                  # the only paired phone: nothing to say
        await ws.close()
        ws = await ws_open(client)
        assert (await say_hello(ws, token_a))["type"] == "welcome"
        assert env.notices == []                  # same phone again
        _dev_b, token_b = env.devices.add("Phone B")
        ws_b = await ws_open(client)
        assert (await say_hello(ws_b, token_b))["type"] == "welcome"
        assert env.notices == ["Phone B is now connected to PhoneCam."]


@pytest.mark.asyncio
async def test_notify_errors_are_ignored(env):
    def broken(_text):
        raise RuntimeError("tray gone")
    env.notices = None  # type: ignore[assignment]
    app = build_phone_app(state=env.state, devices=env.devices, pairing=env.pairing,
                          sink=env.sink, peer_filter=env.peer_filter, cfg=env.cfg,
                          hostname=HOSTNAME, web_dir=env.web_dir, notify=broken)
    code, _ = env.pairing.current()
    async with TestClient(TestServer(app)) as client:
        resp = await client.post("/api/pair", json={"code": code, "name": "Phone"})
        assert resp.status == 200


@pytest.mark.asyncio
async def test_ws_kick_device(env):
    device, token = env.devices.add("Phone")
    other, other_token = env.devices.add("Other")
    async with serve(env) as (client, app):
        hub = app["hub"]
        ws = await ws_open(client)
        assert (await say_hello(ws, token))["type"] == "welcome"
        await hub.kick_device(other.id)            # not connected: nothing happens
        assert env.state.phone.connected

        env.devices.revoke(device.id)
        await hub.kick_device(device.id)
        assert not env.state.phone.connected      # updated by the time kick_device returns
        assert await ws.receive_json(timeout=TIMEOUT) == {"type": "revoked"}
        await expect_close(ws, 4403)

        ws = await ws_open(client)                 # and the token no longer works
        assert await say_hello(ws, token) == {"type": "error", "code": "unauthorized"}
        await expect_close(ws, 4401)


@pytest.mark.asyncio
async def test_ws_close_all(env):
    _device, token = env.devices.add("Phone")
    async with serve(env) as (client, app):
        ws = await ws_open(client)
        assert (await say_hello(ws, token))["type"] == "welcome"
        waiting = await ws_open(client)            # connected but has not said hello yet
        await asyncio.sleep(0.05)
        await app["hub"].close_all()
        assert not env.state.phone.connected
        for sock in (ws, waiting):
            assert await sock.receive_json(timeout=TIMEOUT) == {"type": "bye"}
            await expect_close(sock, 1001)


@pytest.mark.asyncio
async def test_server_shutdown_says_bye_and_stops_worker(env):
    _device, token = env.devices.add("Phone")
    app = env.build()
    hub = app["hub"]
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        ws = await ws_open(client)
        assert (await say_hello(ws, token))["type"] == "welcome"
        await ws.send_bytes(b"JPEG-1")
        assert (await ws.receive_json(timeout=TIMEOUT))["ok"] is True
        received: list = []

        async def reader():
            while True:
                msg = await ws.receive()
                received.append(msg)
                if msg.type in (WSMsgType.CLOSE, WSMsgType.CLOSED, WSMsgType.ERROR):
                    return
        task = asyncio.create_task(reader())
        await asyncio.wait_for(client.server.close(), TIMEOUT)     # runs on_shutdown/on_cleanup
        await asyncio.wait_for(task, TIMEOUT)
        assert json.loads(received[0].data) == {"type": "bye"}
        assert received[1].type == WSMsgType.CLOSE and received[1].data == 1001
        assert hub._executor._shutdown
        assert not env.state.phone.connected
    finally:
        await client.close()


# ============================================================ TLS smoke test
@pytest.mark.asyncio
async def test_real_tls_server(env, monkeypatch):
    monkeypatch.setattr(security, "list_local_ipv4", lambda: [])
    cert = security.ensure_certificate(env.tmp_path / "tls", "test-laptop")
    big_apk = bytes(range(256)) * 4096 + b"end"          # 1 MB: several chunks over TLS
    write_apk(env, big_apk)
    _device, token = env.devices.add("TLS phone")
    runner = web.AppRunner(env.build())
    await runner.setup()
    try:
        site = web.TCPSite(runner, "127.0.0.1", 0, ssl_context=security.make_ssl_context(cert))
        await site.start()
        port = runner.addresses[0][1]
        base = f"https://127.0.0.1:{port}"

        # A client that really verifies the certificate (pinned, hostname = IP SAN).
        verify_ctx = ssl.create_default_context(cafile=str(cert.cert_path))
        verify_ctx.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN

        async with aiohttp.ClientSession() as http:
            async with http.get(f"{base}/api/info", ssl=False) as resp:
                assert resp.status == 200
                assert (await resp.json())["app"] == "PhoneCam"
                assert resp.headers["Content-Security-Policy"].count(f"wss://127.0.0.1:{port}") == 1
            async with http.get(f"{base}/api/info", ssl=verify_ctx) as resp:
                assert resp.status == 200
            async with http.get(f"{base}/app/PhoneCam.apk", ssl=verify_ctx) as resp:
                assert resp.status == 200 and await resp.read() == big_apk
            _reader, writer = await asyncio.open_connection("127.0.0.1", port, ssl=verify_ctx)
            try:
                assert writer.get_extra_info("ssl_object").version() in ("TLSv1.2", "TLSv1.3")
            finally:
                writer.close()
                with contextlib.suppress(Exception):
                    await writer.wait_closed()
            async with http.ws_connect(f"wss://127.0.0.1:{port}/ws", ssl=False,
                                       headers={"Origin": base}) as ws:
                welcome = await say_hello(ws, token)
                assert welcome["type"] == "welcome" and welcome["device_name"] == "TLS phone"
                await ws.send_bytes(b"JPEG-1")
                assert await ws.receive_json(timeout=TIMEOUT) == {"type": "ack", "ok": True}
                await ws.send_json({"type": "ping", "t": 7})
                assert await ws.receive_json(timeout=TIMEOUT) == {"type": "pong", "t": 7}
        await wait_until(lambda: not env.state.phone.connected)
    finally:
        await runner.cleanup()
