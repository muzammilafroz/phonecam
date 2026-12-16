#!/usr/bin/env python3
"""Serve the real PhoneCam phone server on loopback over TLS, for the Android app's
JVM end-to-end tests (ANDROID_APP_BRIEF.md 9.2, option A). Runs on Linux.

This is the real ``phone_server.build_phone_app`` with the real security objects
(``DeviceStore`` and ``PairingManager`` in a data folder, ``ensure_certificate``,
``PeerFilter``) and the real frame decoder (``frames.jpeg_to_nv12``). Only the
OBS virtual camera is left out: frames are decoded, counted and dropped.

    python tests/android_server_harness.py [--host 127.0.0.1] [--port 0] [--data-dir DIR]
                                           [--log-file FILE] [--verbose]

``--host`` may be any loopback address, e.g. 127.0.0.2, which is NOT in the
certificate (it names only localhost and 127.0.0.1): a client that connects
there works only if it pins the certificate instead of checking the name.
``--port 0`` picks a free port (kept for ``restart``). Without ``--data-dir`` a
new temporary folder is used and removed on exit.

Protocol (stdout: one JSON object per line, flushed; stdin: one JSON command per line):

    -> {"event":"ready","host":..,"port":..,"code":..,"fp":<base64url, 43 chars>,
        "fp_hex":"AB:CD:..","laptop":"test-laptop","data_dir":..}
    {"cmd":"new_code","ttl":S?}       -> {"event":"code","code":..,"expires_in":S}
                                         (default lifetime 600 s; codes are single use)
    {"cmd":"revoke","device_id":..}   -> {"event":"revoked","removed":bool}  (phones get 4403)
    {"cmd":"devices"}                 -> {"event":"devices","devices":[{"id","name"}, ...]}
    {"cmd":"state"}                   -> {"event":"state","running","streaming","connected",
                                          "paused","frames","dropped","device_id","camera_label"}
    {"cmd":"quit"}                    -> app shutdown (phones get bye + 1001) -> {"event":"stopped"}
    {"cmd":"restart"}                 -> (stops first if running: {"event":"stopped"}) same host,
                                          port, data folder, certificate and paired phones
                                          -> a new "ready" event with a new code
    {"cmd":"exit"} or end of stdin    -> shut down if running and exit with code 0
    anything else                     -> {"event":"error","message":..}

Like the real laptop app, every start has a new PairingManager: a new code and a
fresh wrong-code limit (after 5 wrong codes from one address within 5 minutes, more
wrong codes get 429 with Retry-After; the right code always works). While stopped
(after "quit"), new_code answers {"event":"error","message":"not running"}: a code
made then would be lost by the restart. devices and revoke still work then, on the
saved list of paired phones that restart loads.

The pairing code IS printed here, unlike anywhere else in PhoneCam: this is a test
tool that serves only loopback with throwaway codes, certificates and devices in a
temporary folder. Logs go to stderr (warnings only; --verbose for more), or to
--log-file, and never contain tokens, codes or frames (phone_server's rule).
A test that starts this harness must read stderr or send it elsewhere (for a Java
ProcessBuilder: redirectError(Redirect.DISCARD), Redirect.INHERIT or a file; or pass
--log-file): an unread pipe fills up and then blocks the harness in mid-log.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import shutil
import signal
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

PROJECT_DIR = Path(__file__).resolve().parent.parent
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

from aiohttp import web  # noqa: E402

from phonecam import frames, security  # noqa: E402
from phonecam.config import Config  # noqa: E402
from phonecam.panel_server import fingerprint_for_qr  # noqa: E402
from phonecam.phone_server import build_phone_app  # noqa: E402
from phonecam.security import DeviceStore, PairingManager, PeerFilter  # noqa: E402
from phonecam.state import AppState  # noqa: E402

HOSTNAME = "test-laptop"          # the "laptop" name the app sees in welcome and /api/pair
SHUTDOWN_TIMEOUT_S = 3.0          # like app.py: don't wait long for phones that don't answer

log = logging.getLogger("android_server_harness")


class HarnessSink:
    """Stands in for vcam.VideoSink: decodes each JPEG exactly like the real app
    (so bad frames are acked ``bad_frame``) and records it in the AppState, which
    is what makes ``state.is_streaming()`` true (needed for the "busy" 4423 test)."""

    def __init__(self, state: AppState, width: int, height: int) -> None:
        self.state = state
        self.width = width
        self.height = height

    def process_jpeg(self, data: bytes) -> tuple[int, int]:
        try:
            _nv12, src_w, src_h = frames.jpeg_to_nv12(data, self.width, self.height)
        except frames.FrameError:          # a ValueError: phone_server acks it bad_frame
            self.state.frame_dropped()
            raise
        self.state.frame_received(bytes(data), src_w, src_h)
        return src_w, src_h


def emit(obj: dict[str, Any]) -> None:
    """One JSON event line on stdout."""
    try:
        sys.stdout.write(json.dumps(obj, separators=(",", ":")) + "\n")
        sys.stdout.flush()
    except (BrokenPipeError, ValueError):   # the test went away; nothing left to tell
        pass


class Harness:
    def __init__(self, host: str, port: int, data_dir: Path) -> None:
        self.host = host
        self.port = port
        self.data_dir = data_dir
        self.cfg = Config()
        self.state: AppState | None = None
        self.devices: DeviceStore | None = None
        self.pairing: PairingManager | None = None
        self.runner: web.AppRunner | None = None
        self.hub: Any = None

    @property
    def running(self) -> bool:
        return self.runner is not None

    async def start(self) -> None:
        """Start the server like a fresh PhoneCam start: certificate and paired phones
        are loaded from the data folder, everything else (codes, state) is new."""
        cert = security.ensure_certificate(self.data_dir / "tls")
        self.state = AppState()
        self.devices = DeviceStore(self.data_dir / "devices.json")
        self.pairing = PairingManager(self.devices)
        app = build_phone_app(state=self.state, devices=self.devices, pairing=self.pairing,
                              sink=HarnessSink(self.state, self.cfg.width, self.cfg.height),
                              peer_filter=PeerFilter(), cfg=self.cfg, hostname=HOSTNAME)
        runner = web.AppRunner(app, access_log=None, handle_signals=False,
                               shutdown_timeout=SHUTDOWN_TIMEOUT_S)
        await runner.setup()
        try:
            site = web.TCPSite(runner, self.host, self.port,
                               ssl_context=security.make_ssl_context(cert))
            await site.start()
        except BaseException:
            await runner.cleanup()
            raise
        self.runner = runner
        self.hub = app["hub"]
        if self.port == 0:
            self.port = int(runner.addresses[0][1])
        code, _expires_at = self.pairing.current()
        emit({"event": "ready", "host": self.host, "port": self.port, "code": code,
              "fp": fingerprint_for_qr(cert.fingerprint), "fp_hex": cert.fingerprint,
              "laptop": HOSTNAME, "data_dir": str(self.data_dir)})

    async def stop(self) -> None:
        """Shut down like the real app quitting: phones get {"type":"bye"} and 1001."""
        runner, self.runner, self.hub = self.runner, None, None
        if runner is not None:
            await runner.cleanup()

    # ------------------------------------------------------------- commands
    async def handle(self, line: str) -> bool:
        """Run one command line. Returns False when the harness should exit."""
        try:
            cmd = json.loads(line)
        except ValueError:
            emit({"event": "error", "message": "commands must be JSON objects, one per line"})
            return True
        if not isinstance(cmd, dict) or not isinstance(cmd.get("cmd"), str):
            emit({"event": "error", "message": 'expected {"cmd": "<name>", ...}'})
            return True
        name = cmd["cmd"]
        if name == "exit":
            return False
        if name == "restart":
            if self.running:
                await self.stop()
                emit({"event": "stopped"})
            try:
                await self.start()
            except OSError as exc:
                emit({"event": "error", "message": f"could not listen on {self.host}:{self.port}: {exc}"})
            return True
        if name == "quit":
            await self.stop()
            emit({"event": "stopped"})
            return True
        if name == "state":
            emit(self.state_event())
            return True
        if self.devices is None or self.pairing is None:      # can't happen after start()
            emit({"event": "error", "message": "the server never started"})
            return True
        if name == "new_code":
            if not self.running:
                # restart makes a new PairingManager (like the real app), so a code made
                # now would never be valid: say so instead of printing a useless code.
                emit({"event": "error", "message": "not running"})
                return True
            ttl = cmd.get("ttl")
            if ttl is not None and (isinstance(ttl, bool) or not isinstance(ttl, (int, float))
                                    or not 0 < ttl <= 86400):
                emit({"event": "error", "message": "ttl must be a number of seconds (0 < ttl <= 86400)"})
                return True
            code, expires_at = self.pairing.rotate(ttl)
            emit({"event": "code", "code": code,
                  "expires_in": max(0, round(expires_at - time.time()))})
            return True
        if name == "revoke":
            device_id = cmd.get("device_id")
            if not isinstance(device_id, str) or not device_id:
                emit({"event": "error", "message": "revoke needs a device_id"})
                return True
            removed = self.devices.revoke(device_id)
            if self.hub is not None:
                await self.hub.kick_device(device_id, "revoked")
            emit({"event": "revoked", "removed": removed})
            return True
        if name == "devices":
            emit({"event": "devices",
                  "devices": [{"id": d.id, "name": d.name} for d in self.devices.list()]})
            return True
        emit({"event": "error", "message": "unknown command"})
        return True

    def state_event(self) -> dict[str, Any]:
        state = self.state
        if state is None:
            return {"event": "state", "running": False, "streaming": False, "connected": False,
                    "paused": False, "frames": 0, "dropped": 0, "device_id": None,
                    "camera_label": None}
        snap = state.snapshot()["phone"]
        return {"event": "state", "running": self.running,
                "streaming": bool(self.running and state.is_streaming()),
                "connected": bool(snap["connected"]), "paused": bool(snap["paused"]),
                "frames": int(snap["frames"]), "dropped": int(snap["dropped"]),
                "device_id": snap["device_id"], "camera_label": snap["camera_label"]}


def _stdin_lines(loop: asyncio.AbstractEventLoop, queue: asyncio.Queue) -> None:
    """Reads stdin on a daemon thread (works for pipes, files and terminals alike and
    never keeps the process alive); None marks the end of input."""
    try:
        for line in sys.stdin:
            loop.call_soon_threadsafe(queue.put_nowait, line)
    except (OSError, ValueError):
        pass
    finally:
        try:
            loop.call_soon_threadsafe(queue.put_nowait, None)
        except RuntimeError:       # the loop is already closed
            pass


async def run(args: argparse.Namespace, data_dir: Path) -> int:
    harness = Harness(args.host, args.port, data_dir)
    try:
        await harness.start()
    except OSError as exc:
        emit({"event": "error", "message": f"could not listen on {args.host}:{args.port}: {exc}"})
        return 1

    loop = asyncio.get_running_loop()
    queue: asyncio.Queue[str | None] = asyncio.Queue()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:   # a killed test still gets an orderly shutdown and its temp folder removed
            loop.add_signal_handler(sig, queue.put_nowait, None)
        except (NotImplementedError, RuntimeError, ValueError):   # Windows
            pass
    threading.Thread(target=_stdin_lines, args=(loop, queue), name="harness-stdin",
                     daemon=True).start()
    try:
        while True:
            line = await queue.get()
            if line is None:
                break
            if not line.strip():
                continue
            try:
                if not await harness.handle(line):
                    break
            except Exception as exc:       # keep serving; the test sees what went wrong
                log.exception("Command failed")
                emit({"event": "error", "message": f"{type(exc).__name__}: {exc}"})
    finally:
        await harness.stop()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--host", default="127.0.0.1",
                        help="loopback address to listen on (default 127.0.0.1; 127.0.0.2 also works)")
    parser.add_argument("--port", type=int, default=0, help="TCP port (default 0: pick a free one)")
    parser.add_argument("--data-dir", type=Path, default=None,
                        help="data folder (default: a new temporary folder, removed on exit)")
    parser.add_argument("--log-file", type=Path, default=None,
                        help="write the log to this file instead of stderr")
    parser.add_argument("--verbose", action="store_true", help="log more")
    args = parser.parse_args(argv)
    if not 0 <= args.port <= 65535:
        parser.error("--port must be 0..65535")

    where: dict[str, Any] = ({"filename": str(args.log_file), "encoding": "utf-8"}
                             if args.log_file else {"stream": sys.stderr})
    logging.basicConfig(level=logging.INFO if args.verbose else logging.WARNING,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s", **where)
    temporary = args.data_dir is None
    data_dir = Path(tempfile.mkdtemp(prefix="phonecam-harness-")) if temporary else args.data_dir
    data_dir.mkdir(parents=True, exist_ok=True)
    try:
        return asyncio.run(run(args, data_dir))
    finally:
        if temporary:
            shutil.rmtree(data_dir, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
