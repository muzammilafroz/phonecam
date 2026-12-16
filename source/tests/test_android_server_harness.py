"""End-to-end tests of tests/android_server_harness.py (ANDROID_APP_BRIEF.md 9.2, option A).

The harness is started as a subprocess, exactly as the Android app's JVM tests start it,
and driven over its stdin/stdout JSON protocol. A Python client then does what the app
does: pins the certificate from the "fp" value (never trusting names), pairs, opens the
WebSocket with the right Origin, streams real JPEGs within max_in_flight, and checks the
close codes for revoke (4403), quit (1001), busy (4423) and replaced (4409).
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import io
import json
import re
import signal
import ssl
import sys
import tempfile
import time
from pathlib import Path

import aiohttp
import pytest
from aiohttp import WSMsgType
from PIL import Image, ImageDraw

HARNESS = Path(__file__).resolve().parent / "android_server_harness.py"
TIMEOUT = 15.0
CODE_RE = re.compile(r"[A-Za-z0-9_-]{22}")


# ------------------------------------------------------------------ helpers
class Harness:
    """A running android_server_harness.py subprocess."""

    def __init__(self, proc: asyncio.subprocess.Process, stderr_file) -> None:
        self.proc = proc
        self.stderr_file = stderr_file
        self.ready: dict = {}

    @classmethod
    async def start(cls, *args: str) -> "Harness":
        # stderr goes to a file, never to a pipe nobody reads: a full pipe would block
        # the harness in the middle of writing a log line (the JVM tests must do the same).
        stderr_file = tempfile.TemporaryFile()
        try:
            proc = await asyncio.create_subprocess_exec(
                sys.executable, str(HARNESS), *args, stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE, stderr=stderr_file)
        except BaseException:
            stderr_file.close()
            raise
        harness = cls(proc, stderr_file)
        harness.ready = await harness.event()
        return harness

    def stderr_text(self) -> str:
        self.stderr_file.flush()
        self.stderr_file.seek(0)
        return self.stderr_file.read().decode(errors="replace")

    async def event(self) -> dict:
        line = await asyncio.wait_for(self.proc.stdout.readline(), TIMEOUT)
        if not line:
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self.proc.wait(), TIMEOUT)
            raise AssertionError(f"the harness exited: {self.stderr_text()[-2000:]}")
        return json.loads(line)

    async def expect(self, kind: str) -> dict:
        event = await self.event()
        assert event.get("event") == kind, event
        return event

    async def send(self, obj: dict | str) -> None:
        text = obj if isinstance(obj, str) else json.dumps(obj)
        self.proc.stdin.write(text.encode("utf-8") + b"\n")
        await self.proc.stdin.drain()

    async def command(self, obj: dict, expect: str) -> dict:
        await self.send(obj)
        return await self.expect(expect)

    @property
    def port(self) -> int:
        return int(self.ready["port"])

    @property
    def host(self) -> str:
        return str(self.ready["host"])

    @property
    def base(self) -> str:
        return f"https://{self.host}:{self.port}"

    @property
    def pin(self) -> aiohttp.Fingerprint:
        return aiohttp.Fingerprint(fp_bytes(self.ready["fp"]))

    async def exit(self) -> int:
        if self.proc.returncode is None:
            with contextlib.suppress(ConnectionError, RuntimeError):
                await self.send({"cmd": "exit"})
                self.proc.stdin.close()
            try:
                await asyncio.wait_for(self.proc.wait(), TIMEOUT)
            except asyncio.TimeoutError:
                self.proc.kill()
                await self.proc.wait()
        self.stderr_file.close()
        return self.proc.returncode


@contextlib.asynccontextmanager
async def running(*args: str):
    harness = await Harness.start(*args)
    try:
        yield harness
    finally:
        await harness.exit()


def fp_bytes(fp: str) -> bytes:
    return base64.urlsafe_b64decode(fp + "=" * (-len(fp) % 4))


def make_jpegs(count: int, width: int = 1280, height: int = 720) -> list[bytes]:
    frames = []
    for i in range(count):
        img = Image.new("RGB", (width, height), (255, 0, 255) if i % 2 else (0, 200, 0))
        ImageDraw.Draw(img).rectangle((40 + i * 8, 40, 200 + i * 8, 200), fill=(255, 255, 255))
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=70)
        frames.append(buf.getvalue())
    return frames


async def pair(http: aiohttp.ClientSession, harness: Harness, code: str, name: str) -> dict:
    async with http.post(f"{harness.base}/api/pair", json={"code": code, "name": name},
                         ssl=harness.pin) as resp:
        body = await resp.json()
        assert resp.status == 200, body
        return body


async def open_ws(http: aiohttp.ClientSession, harness: Harness, token: str) -> tuple:
    ws = await http.ws_connect(f"wss://{harness.host}:{harness.port}/ws", ssl=harness.pin,
                               headers={"Origin": harness.base})
    await ws.send_json({"type": "hello", "version": 1, "token": token,
                        "client": {"name": "Test phone (app)",
                                   "ua": "PhoneCam-Android/1.0.0 (Android 14; pytest)"}})
    first = await ws.receive_json(timeout=TIMEOUT)
    return ws, first


async def stream(ws: aiohttp.ClientWebSocketResponse, frames: list[bytes],
                 max_in_flight: int) -> tuple[list[dict], int]:
    """Send frames like the app: never more than max_in_flight unacknowledged."""
    pending, acks, in_flight, peak = list(frames), [], 0, 0
    while pending or in_flight:
        while pending and in_flight < max_in_flight:
            await ws.send_bytes(pending.pop(0))
            in_flight += 1
            peak = max(peak, in_flight)
        msg = await ws.receive_json(timeout=TIMEOUT)
        if msg.get("type") == "ack":
            acks.append(msg)
            in_flight -= 1
    return acks, peak


async def expect_close(ws: aiohttp.ClientWebSocketResponse, code: int,
                       before: dict | None = None) -> None:
    if before is not None:
        assert await ws.receive_json(timeout=TIMEOUT) == before
    msg = await ws.receive(timeout=TIMEOUT)
    assert msg.type == WSMsgType.CLOSE, msg
    assert msg.data == code


async def harness_state(harness: Harness) -> dict:
    return await harness.command({"cmd": "state"}, "state")


def session() -> aiohttp.ClientSession:
    # A fresh connection per request, so nothing pooled survives a server restart.
    return aiohttp.ClientSession(connector=aiohttp.TCPConnector(force_close=True),
                                 timeout=aiohttp.ClientTimeout(total=TIMEOUT))


# ------------------------------------------------------------------ tests
@pytest.mark.asyncio
async def test_pair_stream_revoke_quit_restart():
    async with running() as h, session() as http:
        ready = h.ready
        assert ready["event"] == "ready" and ready["host"] == "127.0.0.1" and h.port > 0
        assert CODE_RE.fullmatch(ready["code"])
        assert re.fullmatch(r"[A-Za-z0-9_-]{43}", ready["fp"])
        assert fp_bytes(ready["fp"]) == bytes.fromhex(ready["fp_hex"].replace(":", ""))
        assert re.fullmatch(r"([0-9A-F]{2}:){31}[0-9A-F]{2}", ready["fp_hex"])
        assert ready["laptop"] == "test-laptop"
        data_dir = Path(ready["data_dir"])
        assert data_dir.is_dir()

        # The certificate the server presents is the pinned one (and TLS is 1.2+).
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        _reader, writer = await asyncio.open_connection(h.host, h.port, ssl=ctx)
        try:
            tls = writer.get_extra_info("ssl_object")
            assert hashlib.sha256(tls.getpeercert(binary_form=True)).digest() == fp_bytes(ready["fp"])
            assert tls.version() in ("TLSv1.2", "TLSv1.3")
        finally:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()
        # A wrong pin is refused before any request is sent.
        with pytest.raises(aiohttp.ServerFingerprintMismatch):
            await http.get(f"{h.base}/api/info", ssl=aiohttp.Fingerprint(b"\x00" * 32))

        paired = await pair(http, h, ready["code"], "Pixel test (app)")
        assert set(paired) == {"token", "device_id", "device_name", "laptop"}
        assert paired["device_name"] == "Pixel test (app)" and paired["laptop"] == "test-laptop"
        async with http.post(f"{h.base}/api/pair", json={"code": ready["code"], "name": "again"},
                             ssl=h.pin) as resp:
            assert resp.status == 401 and await resp.json() == {"error": "invalid_code"}

        ws, welcome = await open_ws(http, h, paired["token"])
        assert welcome == {"type": "welcome", "laptop": "test-laptop",
                           "device_name": "Pixel test (app)", "width": 1280, "height": 720,
                           "fps": 30, "max_in_flight": 2}
        await ws.send_json({"type": "state", "state": "live", "camera": "Back camera"})
        frames = make_jpegs(10)
        acks, peak = await stream(ws, frames, welcome["max_in_flight"])
        assert acks == [{"type": "ack", "ok": True}] * len(frames)
        assert peak == welcome["max_in_flight"]
        await ws.send_bytes(b"\xff\xd8 not really a JPEG")
        assert await ws.receive_json(timeout=TIMEOUT) == {"type": "ack", "ok": False,
                                                           "reason": "bad_frame"}
        state = await harness_state(h)
        assert state == {"event": "state", "running": True, "streaming": True, "connected": True,
                         "paused": False, "frames": 10, "dropped": 1,
                         "device_id": paired["device_id"], "camera_label": "Back camera"}

        await ws.send_json({"type": "ping", "t": 12345})
        assert await ws.receive_json(timeout=TIMEOUT) == {"type": "pong", "t": 12345}
        await ws.send_json({"type": "state", "state": "paused", "camera": "Back camera"})
        await ws.send_json({"type": "ping", "t": 2})          # the state was handled before the pong
        assert await ws.receive_json(timeout=TIMEOUT) == {"type": "pong", "t": 2}
        state = await harness_state(h)
        assert state["paused"] is True and state["streaming"] is False

        devices = await h.command({"cmd": "devices"}, "devices")
        assert devices["devices"] == [{"id": paired["device_id"], "name": "Pixel test (app)"}]

        # Removed on the laptop: {"type":"revoked"} and close 4403.
        await h.send({"cmd": "revoke", "device_id": paired["device_id"]})
        await expect_close(ws, 4403, before={"type": "revoked"})
        assert (await h.expect("revoked"))["removed"] is True
        assert (await h.command({"cmd": "devices"}, "devices"))["devices"] == []
        ws_old, reply = await open_ws(http, h, paired["token"])
        assert reply == {"type": "error", "code": "unauthorized"}
        await expect_close(ws_old, 4401)

        # A second phone needs a fresh code (codes are single use).
        code2 = (await h.command({"cmd": "new_code"}, "code"))["code"]
        assert CODE_RE.fullmatch(code2) and code2 != ready["code"]
        paired2 = await pair(http, h, code2, "Second phone (app)")
        ws2, welcome2 = await open_ws(http, h, paired2["token"])
        assert welcome2["type"] == "welcome"

        # The laptop app quits: {"type":"bye"} and close 1001; nothing listens any more.
        await h.send({"cmd": "quit"})
        await expect_close(ws2, 1001, before={"type": "bye"})
        await h.expect("stopped")
        with pytest.raises(aiohttp.ClientConnectorError):
            await http.get(f"{h.base}/api/info", ssl=h.pin)
        assert (await harness_state(h))["running"] is False

        # Started again: same address, certificate and paired phones; a new code.
        again = await h.command({"cmd": "restart"}, "ready")
        assert (again["host"], again["port"], again["fp"]) == (h.host, h.port, ready["fp"])
        assert again["code"] not in (ready["code"], code2)
        ws3, welcome3 = await open_ws(http, h, paired2["token"])
        assert welcome3["type"] == "welcome" and welcome3["device_name"] == "Second phone (app)"
        acks, _ = await stream(ws3, frames[:3], welcome3["max_in_flight"])
        assert all(a["ok"] for a in acks)
        await ws3.close()

        assert await h.exit() == 0
        assert not data_dir.exists(), "the temporary data folder must be removed on exit"


@pytest.mark.asyncio
async def test_busy_replaced_and_expired_codes():
    async with running() as h, session() as http:
        a = await pair(http, h, h.ready["code"], "Phone A (app)")
        code_b = (await h.command({"cmd": "new_code"}, "code"))["code"]
        b = await pair(http, h, code_b, "Phone B (app)")
        frames = make_jpegs(4)

        ws_a, welcome = await open_ws(http, h, a["token"])
        await ws_a.send_json({"type": "state", "state": "live", "camera": "Back camera"})
        await stream(ws_a, frames, welcome["max_in_flight"])
        assert (await harness_state(h))["streaming"] is True
        # A streams (last frame < 2 s ago, not paused): B is refused with "busy" / 4423.
        ws_b, reply = await open_ws(http, h, b["token"])
        assert reply == {"type": "error", "code": "busy"}
        await expect_close(ws_b, 4423)
        state = await harness_state(h)
        assert state["device_id"] == a["device_id"] and state["connected"] is True

        # A pauses: now B may take over, and A is told it was replaced (4409).
        await ws_a.send_json({"type": "state", "state": "paused", "camera": "Back camera"})
        await ws_a.send_json({"type": "ping", "t": 1})
        assert await ws_a.receive_json(timeout=TIMEOUT) == {"type": "pong", "t": 1}
        ws_b, welcome_b = await open_ws(http, h, b["token"])
        assert welcome_b["type"] == "welcome"
        await expect_close(ws_a, 4409, before={"type": "replaced"})

        # The same pairing connecting twice: the older connection gets 4409.
        ws_b2, welcome_b2 = await open_ws(http, h, b["token"])
        assert welcome_b2["type"] == "welcome"
        await expect_close(ws_b, 4409, before={"type": "replaced"})
        assert (await harness_state(h))["device_id"] == b["device_id"]
        await ws_b2.close()

        # A code with a 1 s lifetime has expired a moment later: 401 invalid_code.
        short = await h.command({"cmd": "new_code", "ttl": 1}, "code")
        assert short["expires_in"] <= 1
        await asyncio.sleep(1.2)
        async with http.post(f"{h.base}/api/pair", json={"code": short["code"], "name": "late"},
                             ssl=h.pin) as resp:
            assert resp.status == 401 and await resp.json() == {"error": "invalid_code"}


@pytest.mark.asyncio
async def test_restart_while_running_and_commands_while_stopped():
    async with running() as h, session() as http:
        a = await pair(http, h, h.ready["code"], "Phone A (app)")
        code_b = (await h.command({"cmd": "new_code"}, "code"))["code"]
        b = await pair(http, h, code_b, "Phone B (app)")
        ws, welcome = await open_ws(http, h, a["token"])
        await stream(ws, make_jpegs(2), welcome["max_in_flight"])

        # restart while running: stopped (phones get bye + 1001), then ready again on the
        # same address with the same certificate, and a new code.
        await h.send({"cmd": "restart"})
        await expect_close(ws, 1001, before={"type": "bye"})
        await h.expect("stopped")
        again = await h.expect("ready")
        assert (again["host"], again["port"], again["fp"]) == (h.host, h.port, h.ready["fp"])
        assert again["code"] not in (h.ready["code"], code_b)
        state = await harness_state(h)
        assert state["running"] is True and state["connected"] is False and state["frames"] == 0
        ws, welcome = await open_ws(http, h, a["token"])           # the phone reconnects
        assert welcome["type"] == "welcome" and welcome["device_name"] == "Phone A (app)"
        await ws.close()

        # While stopped: no new codes (the restart would throw them away), but the list of
        # paired phones can still be read and changed, and the restart loads it.
        await h.command({"cmd": "quit"}, "stopped")
        assert (await h.command({"cmd": "new_code"}, "error"))["message"] == "not running"
        listed = (await h.command({"cmd": "devices"}, "devices"))["devices"]
        assert {d["id"] for d in listed} == {a["device_id"], b["device_id"]}
        revoked = await h.command({"cmd": "revoke", "device_id": b["device_id"]}, "revoked")
        assert revoked["removed"] is True
        third = await h.command({"cmd": "restart"}, "ready")
        assert third["code"] != again["code"]
        assert [d["id"] for d in (await h.command({"cmd": "devices"}, "devices"))["devices"]] \
            == [a["device_id"]]
        ws_b, reply = await open_ws(http, h, b["token"])
        assert reply == {"type": "error", "code": "unauthorized"}
        await expect_close(ws_b, 4401)
        # Codes work again once running.
        code_c = (await h.command({"cmd": "new_code"}, "code"))["code"]
        assert (await pair(http, h, code_c, "Phone C (app)"))["device_name"] == "Phone C (app)"


@pytest.mark.asyncio
async def test_wrong_code_limit_and_restart_resets_it(tmp_path):
    log_file = tmp_path / "harness.log"
    async with running("--log-file", str(log_file)) as h, session() as http:
        async def try_code(code: str) -> aiohttp.ClientResponse:
            async with http.post(f"{h.base}/api/pair", json={"code": code, "name": "guess"},
                                 ssl=h.pin) as resp:
                await resp.read()
                return resp

        wrong = "x" * 22
        for _ in range(5):                                  # 5 wrong codes are only "invalid"
            resp = await try_code(wrong)
            assert resp.status == 401
        async with http.post(f"{h.base}/api/pair", json={"code": wrong, "name": "guess"},
                             ssl=h.pin) as resp:
            assert resp.status == 429
            body = await resp.json()
            assert body["error"] == "rate_limited" and 1 <= body["retry_after"] <= 300
            assert resp.headers["Retry-After"] == str(body["retry_after"])
        # The right code is never refused, even now.
        assert (await pair(http, h, h.ready["code"], "Right code (app)"))["device_id"]

        # A restart is a fresh start of the laptop app: the limit starts again.
        await h.command({"cmd": "restart"}, "stopped")
        await h.expect("ready")
        assert (await try_code(wrong)).status == 401

        # --log-file: the log went there (not to stderr), without any code.
        log_text = log_file.read_text(encoding="utf-8")
        assert "Too many wrong pairing codes" in log_text
        assert wrong not in log_text and h.ready["code"] not in log_text
        assert "Too many wrong pairing codes" not in h.stderr_text()


@pytest.mark.asyncio
async def test_127_0_0_2_is_not_in_the_certificate_but_pinning_works(tmp_path):
    data_dir = tmp_path / "harness-data"
    harness = await Harness.start("--host", "127.0.0.2", "--data-dir", str(data_dir))
    try:
        if harness.ready.get("event") != "ready":
            pytest.skip(f"127.0.0.2 is not usable here: {harness.ready}")
        assert harness.ready["host"] == "127.0.0.2" and harness.ready["data_dir"] == str(data_dir)
        cert_file = data_dir / "tls" / "phonecam-cert.pem"
        strict = ssl.create_default_context(cafile=str(cert_file))
        strict.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
        async with session() as http:
            # A client that checks names refuses this address (the certificate names only
            # localhost and 127.0.0.1)...
            with pytest.raises(aiohttp.ClientConnectorCertificateError):
                await http.get(f"{harness.base}/api/info", ssl=strict)
            # ...while the pinned client (what the app does) works.
            paired = await pair(http, harness, harness.ready["code"], "Pinned phone (app)")
            ws, welcome = await open_ws(http, harness, paired["token"])
            assert welcome["type"] == "welcome"
            acks, _ = await stream(ws, make_jpegs(2), welcome["max_in_flight"])
            assert all(a["ok"] for a in acks)
            await ws.close()
        assert await harness.exit() == 0
        # A given --data-dir is kept: the next start reuses its certificate and phones.
        assert cert_file.is_file() and (data_dir / "devices.json").is_file()
        async with running("--host", "127.0.0.2", "--data-dir", str(data_dir)) as again, \
                session() as http:
            assert again.ready["fp"] == harness.ready["fp"]
            ws, welcome = await open_ws(http, again, paired["token"])
            assert welcome["type"] == "welcome"
            await ws.close()
    finally:
        await harness.exit()


@pytest.mark.asyncio
async def test_bad_commands_and_end_of_input():
    async with running() as h:
        for line, expected in [
            ("not json", "commands must be JSON objects"),
            ("[1, 2]", "expected"),
            ('{"cmd": 5}', "expected"),
            ('{"cmd": "fly"}', "unknown command"),
            ('{"cmd": "revoke"}', "device_id"),
            ('{"cmd": "new_code", "ttl": "soon"}', "ttl"),
            ('{"cmd": "new_code", "ttl": 0}', "ttl"),
            ('{"cmd": "new_code", "ttl": true}', "ttl"),
        ]:
            await h.send(line)
            event = await h.expect("error")
            assert expected in event["message"], (line, event)
        assert (await h.command({"cmd": "revoke", "device_id": "nope"}, "revoked"))["removed"] is False
        # Still serving after all that.
        assert (await harness_state(h))["running"] is True
        data_dir = Path(h.ready["data_dir"])
        h.proc.stdin.close()                                   # end of input = exit
        assert await asyncio.wait_for(h.proc.wait(), TIMEOUT) == 0
        assert not data_dir.exists()


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
async def test_sigterm_shuts_down_cleanly():
    h = await Harness.start()
    data_dir = Path(h.ready["data_dir"])
    async with session() as http:
        paired = await pair(http, h, h.ready["code"], "Phone (app)")
        ws, _welcome = await open_ws(http, h, paired["token"])
        started = time.monotonic()
        h.proc.send_signal(signal.SIGTERM)
        await expect_close(ws, 1001, before={"type": "bye"})   # like quitting the laptop app
        assert await asyncio.wait_for(h.proc.wait(), TIMEOUT) == 0
        assert time.monotonic() - started < 10
    assert await h.exit() == 0
    assert not data_dir.exists()
