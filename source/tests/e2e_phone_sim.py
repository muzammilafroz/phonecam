"""End-to-end test: a simulated phone drives the real PhoneCam app.

Standalone script (pytest does not collect it: the file name does not start
with ``test_``, and nothing runs unless it is executed directly):

    python tests\\e2e_phone_sim.py                     # shared memory checks only
    set PHONECAM_DSHOW_TEST=1 & python tests\\e2e_phone_sim.py   # + real DirectShow reader
    set PHONECAM_E2E_EXE=C:\\path\\PhoneCam.exe & python tests\\e2e_phone_sim.py
                                                      # test the built PhoneCam.exe instead

What it does:

1. Pre-flight: port 18443 free, no PhoneCam running (single-instance mutex),
   nobody holding the OBS virtual camera queue.
2. Starts ``PhoneCam.pyw --minimized --no-tray --port 18443 --host 127.0.0.1
   --detached`` (or, with ``PHONECAM_E2E_EXE``, that ``PhoneCam.exe`` with the same
   flags minus ``--detached``) with ``PHONECAM_DATA_DIR`` set to a fresh temp folder
   (no tray, no window, no relaunch, so the process can be stopped). ``--host
   127.0.0.1`` keeps the phone server inside the laptop: a program without a firewall
   rule that listens on all networks makes Windows show a Windows Firewall prompt.
   For the exe, it also checks that the one-file bundle's ``%TEMP%\\_MEI*``
   extraction folder is removed after the quit.
3. Logs in to the control panel with the URL from ``panel.url`` and reads the
   pairing code from ``/api/state`` (its QR URL is ``#pair=<code>&fp=<fingerprint>``;
   the fingerprint must pin the phone server's certificate, as the Android app does).
4. Pairs like the phone page does (``POST /api/pair`` with the page's Origin),
   opens ``wss://127.0.0.1:18443/ws``, says hello and gets the welcome.
5. Streams Pillow-made 1280x720 JPEGs (left half magenta, right half green, a
   frame counter) at the laptop's frame rate, never more than ``max_in_flight``
   unacknowledged; measures achieved fps and ack latency.
6. While streaming: checks ``/api/state``, ``/api/preview.jpg``, and reads the
   ``OBSVirtualCamVideo`` shared memory read-only (never creating it) to check
   the colours and the output frame rate. With ``PHONECAM_DSHOW_TEST=1`` it also
   opens the OBS Virtual Camera through DirectShow with OpenCV and checks the
   colours a real camera app receives.
7. Pings, sends ``state: paused`` (expects the paused card), disconnects
   (expects the waiting card), reconnects with the saved token and streams again,
   then quits through the panel *while streaming*: the phone must get ``bye`` +
   close 1001, the process must exit within 5 s, and the queue must be left
   STOPPING and then disappear. Finally the app log is checked for secrets/errors.

Prints a PASS/FAIL summary; exit code 0 only if every check passed.
Every process this script starts is stopped before it exits.
"""

from __future__ import annotations

import asyncio
import base64
import ctypes
import io
import json
import os
import shutil
import socket
import statistics
import struct
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from ctypes import wintypes
from pathlib import Path
from urllib.parse import urlsplit

PROJECT_DIR = Path(__file__).resolve().parent.parent
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

PORT = 18443
HOST = "127.0.0.1"               # never 0.0.0.0 here: that triggers a Windows Firewall prompt
PHONE_ORIGIN = f"https://{HOST}:{PORT}"
MIN_FRAMES = 150
DSHOW = os.environ.get("PHONECAM_DSHOW_TEST") == "1"
EXE = os.environ.get("PHONECAM_E2E_EXE", "").strip().strip('"')   # test PhoneCam.exe instead
INSTANCE_MUTEX = "Local\\PhoneCam.SingleInstance"
QUEUE_NAME = "OBSVirtualCamVideo"
STATE_NAMES = {0: "INVALID", 1: "STARTING", 2: "READY", 3: "STOPPING"}

MAGENTA = (255, 0, 255)
GREEN = (0, 255, 0)
COLOUR_TOLERANCE = 24            # per channel, after JPEG + NV12 round trips
CREATE_NO_WINDOW = 0x08000000


# =========================================================================== results
class Results:
    def __init__(self) -> None:
        self.items: list[tuple[str, bool, str]] = []
        self.info: list[tuple[str, str]] = []
        self._lock = threading.Lock()

    def check(self, name: str, ok: bool, detail: str = "") -> bool:
        with self._lock:
            self.items.append((name, bool(ok), detail))
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f": {detail}" if detail else ""),
              flush=True)
        return bool(ok)

    def note(self, name: str, detail: str) -> None:
        with self._lock:
            self.info.append((name, detail))
        print(f"  [info] {name}: {detail}", flush=True)

    @property
    def failed(self) -> list[tuple[str, bool, str]]:
        return [item for item in self.items if not item[1]]


R = Results()


def parse_pair_url(url: str) -> tuple[str, str | None]:
    """Split the panel's pairing URL ``https://<ip>:<port>/#pair=<code>&fp=<fp>`` into
    (code, fp); fp is None when the URL has none. Plain string handling only, so
    tests/test_phone_web.py can check it on Linux (this script needs Windows)."""
    params = url.split("#", 1)[1].split("&") if "#" in url else [""]
    code = params[0][len("pair="):] if params[0].startswith("pair=") else ""
    fp = next((p[len("fp="):] for p in params[1:] if p.startswith("fp=")), None)
    return code, fp


def colour_close(got, want, tol: int = COLOUR_TOLERANCE) -> bool:
    return all(abs(int(g) - int(w)) <= tol for g, w in zip(got, want))


def fmt_rgb(rgb) -> str:
    return "(" + ",".join(str(int(round(c))) for c in rgb) + ")"


# =========================================================================== Win32 helpers
_k32 = ctypes.WinDLL("kernel32", use_last_error=True)
_k32.OpenFileMappingW.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR)
_k32.OpenFileMappingW.restype = wintypes.HANDLE
_k32.MapViewOfFile.argtypes = (wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
                               ctypes.c_size_t)
_k32.MapViewOfFile.restype = ctypes.c_void_p
_k32.UnmapViewOfFile.argtypes = (ctypes.c_void_p,)
_k32.UnmapViewOfFile.restype = wintypes.BOOL
_k32.CloseHandle.argtypes = (wintypes.HANDLE,)
_k32.CloseHandle.restype = wintypes.BOOL
_k32.OpenMutexW.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR)
_k32.OpenMutexW.restype = wintypes.HANDLE
FILE_MAP_READ = 0x0004
SYNCHRONIZE = 0x00100000


class QueueReader:
    """Read-only view of OBSVirtualCamVideo opened with OpenFileMappingW, so this
    script can never *create* the mapping (Python's mmap(tagname=...) would)."""

    HEADER_FORMAT = "<9I4xQ8I"

    def __init__(self) -> None:
        self.handle = None
        self.view = None

    @staticmethod
    def exists() -> bool:
        handle = _k32.OpenFileMappingW(FILE_MAP_READ, False, QUEUE_NAME)
        if handle:
            _k32.CloseHandle(handle)
            return True
        return False

    def open(self) -> bool:
        self.handle = _k32.OpenFileMappingW(FILE_MAP_READ, False, QUEUE_NAME)
        if not self.handle:
            return False
        self.view = _k32.MapViewOfFile(self.handle, FILE_MAP_READ, 0, 0, 0)   # whole mapping
        if not self.view:
            self.close()
            return False
        return True

    def header(self) -> dict:
        raw = ctypes.string_at(self.view, struct.calcsize(self.HEADER_FORMAT))
        v = struct.unpack(self.HEADER_FORMAT, raw)
        return {"write_idx": v[0], "read_idx": v[1], "state": v[2], "offsets": v[3:6],
                "type": v[6], "cx": v[7], "cy": v[8], "interval": v[9]}

    def frame(self):
        """(header, NV12 bytes of slot read_idx % 3)."""
        hdr = self.header()
        size = hdr["cx"] * hdr["cy"] * 3 // 2
        start = hdr["offsets"][hdr["read_idx"] % 3] + 32
        return hdr, ctypes.string_at(self.view + start, size)

    def close(self) -> None:
        if self.view:
            _k32.UnmapViewOfFile(self.view)
            self.view = None
        if self.handle:
            _k32.CloseHandle(self.handle)
            self.handle = None


def mutex_exists(name: str) -> bool:
    handle = _k32.OpenMutexW(SYNCHRONIZE, False, name)
    if handle:
        _k32.CloseHandle(handle)
        return True
    return False


def port_free(port: int) -> bool:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, getattr(socket, "SO_EXCLUSIVEADDRUSE", socket.SO_REUSEADDR), 1)
        sock.bind(("0.0.0.0", port))
        return True
    except OSError:
        return False
    finally:
        sock.close()


# =========================================================================== DirectShow device names
def dshow_video_devices() -> list[str]:
    """FriendlyNames of DirectShow video input devices, in the order OpenCV's
    CAP_DSHOW backend numbers them. Empty list if enumeration fails."""
    from ctypes import POINTER, WINFUNCTYPE, byref, c_void_p, c_ulong

    class GUID(ctypes.Structure):
        _fields_ = [("Data1", wintypes.DWORD), ("Data2", wintypes.WORD),
                    ("Data3", wintypes.WORD), ("Data4", ctypes.c_ubyte * 8)]

    class VARIANT(ctypes.Structure):
        _fields_ = [("vt", ctypes.c_ushort), ("r1", ctypes.c_ushort), ("r2", ctypes.c_ushort),
                    ("r3", ctypes.c_ushort), ("val", c_void_p), ("val2", c_void_p)]

    ole32 = ctypes.OleDLL("ole32")
    oleaut32 = ctypes.WinDLL("oleaut32")

    def guid(text: str) -> GUID:
        g = GUID()
        ole32.CLSIDFromString(ctypes.c_wchar_p(text), byref(g))
        return g

    def method(ptr, index, *argtypes):
        vtbl = ctypes.cast(ptr, POINTER(POINTER(c_void_p)))[0]
        return WINFUNCTYPE(ctypes.HRESULT, c_void_p, *argtypes)(vtbl[index])

    def release(ptr) -> None:
        if ptr:
            vtbl = ctypes.cast(ptr, POINTER(POINTER(c_void_p)))[0]
            WINFUNCTYPE(c_ulong, c_void_p)(vtbl[2])(ptr)

    names: list[str] = []
    ole32.CoInitializeEx(None, 2)            # apartment threaded (S_FALSE if already)
    dev_enum = c_void_p()
    enum_monikers = c_void_p()
    try:
        ole32.CoCreateInstance(byref(guid("{62BE5D10-60EB-11d0-BD3B-00A0C911CE86}")), None, 1,
                               byref(guid("{29840822-5B84-11D0-BD3B-00A0C911CE86}")),
                               byref(dev_enum))
        create = method(dev_enum, 3, POINTER(GUID), POINTER(c_void_p), wintypes.DWORD)
        hr = create(dev_enum, byref(guid("{860BB310-5D01-11d0-BD3B-00A0C911CE86}")),
                    byref(enum_monikers), 0)
        if hr != 0 or not enum_monikers:
            return names
        nxt = method(enum_monikers, 3, c_ulong, POINTER(c_void_p), POINTER(c_ulong))
        iid_bag = guid("{55272A00-42CB-11CE-8135-00AA004BB851}")
        while True:
            moniker = c_void_p()
            fetched = c_ulong()
            if nxt(enum_monikers, 1, byref(moniker), byref(fetched)) != 0 or not fetched.value:
                break
            bag = c_void_p()
            name = "?"
            try:
                bind = method(moniker, 9, c_void_p, c_void_p, POINTER(GUID), POINTER(c_void_p))
                bind(moniker, None, None, byref(iid_bag), byref(bag))
                read = method(bag, 3, ctypes.c_wchar_p, POINTER(VARIANT), c_void_p)
                var = VARIANT()
                read(bag, "FriendlyName", byref(var), None)
                if var.vt == 8 and var.val:        # VT_BSTR
                    name = ctypes.wstring_at(var.val)
                oleaut32.VariantClear(byref(var))
            except OSError:
                pass
            finally:
                release(bag)
                release(moniker)
            names.append(name)
    except OSError:
        return names
    finally:
        release(enum_monikers)
        release(dev_enum)
        ole32.CoUninitialize()
    return names


# =========================================================================== test frames
def make_frames(count: int, width: int = 1280, height: int = 720) -> list[bytes]:
    """JPEGs like the phone sends: left half magenta, right half green, a counter.

    Mild sensor-like noise makes them about as large (and as slow to decode) as
    real camera JPEGs, instead of the tiny files a flat picture compresses to."""
    import numpy as np
    from PIL import Image, ImageDraw, ImageFont

    base = np.empty((height, width, 3), dtype=np.int16)
    base[:, : width // 2] = MAGENTA
    base[:, width // 2:] = GREEN
    rng = np.random.default_rng(1234)
    noisy = [Image.fromarray(np.clip(base + rng.normal(0, 7, base.shape), 0, 255).astype(np.uint8))
             for _ in range(4)]
    try:
        font = ImageFont.truetype(os.path.join(os.environ.get("WINDIR", r"C:\Windows"),
                                               "Fonts", "consola.ttf"), 40)
    except OSError:
        font = ImageFont.load_default()
    out = []
    for i in range(count):
        img = noisy[i % len(noisy)].copy()
        draw = ImageDraw.Draw(img)
        draw.rectangle((16, 16, 330, 80), fill=(0, 0, 0))
        draw.text((28, 22), f"frame {i:04d}", font=font, fill=(255, 255, 255))
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=80)
        out.append(buf.getvalue())
    return out


# Sample points (fractions of width/height): middle of each half, away from the
# counter box and from the magenta/green edge.
LEFT_POINT = (0.25, 0.6)
RIGHT_POINT = (0.75, 0.6)


def sample_rgb(img, point, radius: int = 6) -> tuple[float, float, float]:
    """Mean RGB of a small square around point (PIL image)."""
    import numpy as np
    arr = np.asarray(img.convert("RGB"), dtype=np.float32)
    h, w = arr.shape[:2]
    x, y = int(point[0] * w), int(point[1] * h)
    patch = arr[max(0, y - radius):y + radius + 1, max(0, x - radius):x + radius + 1]
    return tuple(float(c) for c in patch.reshape(-1, 3).mean(axis=0))


# =========================================================================== the phone
class SimPhone:
    """The streaming half of the phone page, as a coroutine-driven client."""

    def __init__(self, ws, welcome: dict, frames: list[bytes]) -> None:
        self.ws = ws
        self.welcome = welcome
        self.frames = frames
        self.max_in_flight = int(welcome.get("max_in_flight") or 2)
        self.fps = int(welcome.get("fps") or 30)
        self.sent_at: list[float] = []         # unacknowledged frames, oldest first
        self.latencies: list[float] = []
        self.acked_ok = 0
        self.acked_bad = 0
        self.sent = 0
        self.max_seen_in_flight = 0
        self.first_send: float | None = None
        self.last_ack: float | None = None
        self.other: list[dict] = []
        self.pongs: list[dict] = []
        self.closed_code: int | None = None
        self._ack_event = asyncio.Event()
        self._reader: asyncio.Task | None = None

    def start_reader(self) -> None:
        self._reader = asyncio.create_task(self._read_loop())

    async def _read_loop(self) -> None:
        import aiohttp
        async for msg in self.ws:
            if msg.type != aiohttp.WSMsgType.TEXT:
                continue
            obj = json.loads(msg.data)
            kind = obj.get("type")
            if kind == "ack":
                t = time.perf_counter()
                if self.sent_at:
                    self.latencies.append(t - self.sent_at.pop(0))
                if obj.get("ok") is True:
                    self.acked_ok += 1
                else:
                    self.acked_bad += 1
                self.last_ack = t
                self._ack_event.set()
            elif kind == "pong":
                self.pongs.append(obj)
            else:
                self.other.append(obj)
        self.closed_code = self.ws.close_code
        self._ack_event.set()

    @property
    def in_flight(self) -> int:
        return len(self.sent_at)

    async def stream(self, min_frames: int, keep_going: asyncio.Event) -> None:
        """Send frames at the laptop's rate until at least ``min_frames`` were sent and
        ``keep_going`` is cleared; then wait for the remaining acks."""
        interval = 1.0 / self.fps
        next_due = time.perf_counter()
        while self.sent < min_frames or keep_going.is_set():
            if self.ws.closed:
                raise RuntimeError(f"WebSocket closed while streaming (code {self.ws.close_code})")
            while self.in_flight >= self.max_in_flight:
                self._ack_event.clear()
                await asyncio.wait_for(self._ack_event.wait(), 5.0)
                if self.ws.closed:
                    raise RuntimeError("WebSocket closed while waiting for an ack")
            now = time.perf_counter()
            if next_due > now:
                await asyncio.sleep(next_due - now)
            next_due = max(next_due + interval, time.perf_counter() - interval)
            data = self.frames[self.sent % len(self.frames)]
            t = time.perf_counter()
            self.sent_at.append(t)
            self.max_seen_in_flight = max(self.max_seen_in_flight, self.in_flight)
            await self.ws.send_bytes(data)
            self.sent += 1
            if self.first_send is None:
                self.first_send = t
        deadline = time.monotonic() + 5.0
        while self.in_flight and time.monotonic() < deadline:
            self._ack_event.clear()
            try:
                await asyncio.wait_for(self._ack_event.wait(), 1.0)
            except asyncio.TimeoutError:
                pass

    async def stop_reader(self) -> None:
        if self._reader is not None:
            try:
                await asyncio.wait_for(self._reader, 5.0)
            except (asyncio.TimeoutError, Exception):
                self._reader.cancel()


# =========================================================================== checks run in threads
def check_shared_memory_live(results: Results, fps: int) -> None:
    from phonecam.frames import nv12_to_rgb
    reader = QueueReader()
    if not results.check("shared memory: OBSVirtualCamVideo exists", reader.open()):
        return
    try:
        hdr = reader.header()
        results.check("shared memory: header", hdr["cx"] == 1280 and hdr["cy"] == 720
                      and hdr["type"] == 0 and hdr["interval"] == 10_000_000 // fps
                      and hdr["state"] == 2,
                      f"{hdr['cx']}x{hdr['cy']}, type {hdr['type']}, interval {hdr['interval']}, "
                      f"state {STATE_NAMES.get(hdr['state'], hdr['state'])}, "
                      f"offsets {list(hdr['offsets'])}")
        # Output frame rate: read_idx counts every frame the writer published.
        t0, i0 = time.perf_counter(), reader.header()["read_idx"]
        time.sleep(2.0)
        t1, i1 = time.perf_counter(), reader.header()["read_idx"]
        rate = ((i1 - i0) & 0xFFFFFFFF) / (t1 - t0)
        results.check("shared memory: output frame rate", abs(rate - fps) <= max(2.0, fps * 0.1),
                      f"{rate:.1f} frames/s written (target {fps})")
        # Colours of the frame a DirectShow reader would show right now.
        good = False
        left = right = (0, 0, 0)
        for _ in range(20):
            hdr, nv12 = reader.frame()
            img = nv12_to_rgb(nv12, hdr["cx"], hdr["cy"])
            left, right = sample_rgb(img, LEFT_POINT), sample_rgb(img, RIGHT_POINT)
            if colour_close(left, MAGENTA) and colour_close(right, GREEN):
                good = True
                break
            time.sleep(0.1)
        results.check("shared memory: live picture colours", good,
                      f"left {fmt_rgb(left)} (want magenta), right {fmt_rgb(right)} (want green)")
    finally:
        reader.close()


def check_shared_memory_card(results: Results, label: str) -> None:
    """The idle card (dark navy background) instead of the phone picture."""
    from phonecam.frames import nv12_to_rgb
    reader = QueueReader()
    if not reader.open():
        results.check(f"shared memory: {label} card", False, "queue not found")
        return
    try:
        corner = (0, 0, 0)
        left = (0, 0, 0)
        ok = False
        for _ in range(20):
            hdr, nv12 = reader.frame()
            img = nv12_to_rgb(nv12, hdr["cx"], hdr["cy"])
            corner = sample_rgb(img, (0.03, 0.05))
            left = sample_rgb(img, LEFT_POINT)
            if colour_close(corner, (13, 24, 43), 12) and not colour_close(left, MAGENTA):
                ok = True
                break
            time.sleep(0.1)
        results.check(f"shared memory: {label} card shown", ok,
                      f"corner {fmt_rgb(corner)} (want navy (13,24,43)), state "
                      f"{STATE_NAMES.get(hdr['state'], hdr['state'])}")
    finally:
        reader.close()


def check_dshow(results: Results) -> None:
    """Open the OBS Virtual Camera like a video app (DirectShow via OpenCV)."""
    import cv2
    from phonecam.vcam import virtual_camera_name

    names = []
    try:
        names = dshow_video_devices()
    except Exception as exc:     # enumeration is a convenience; fall back to scanning
        results.note("dshow: device enumeration failed", repr(exc))
    vname = virtual_camera_name()
    results.note("dshow: video devices", ", ".join(f"{i}={n}" for i, n in enumerate(names)) or "?")
    order = [i for i, n in enumerate(names) if n == vname]
    if not order:
        # Unknown order: scan (this may briefly open the built-in webcam).
        order = list(range(max(len(names), 5)))
    tried = []
    for index in order:
        cap = cv2.VideoCapture(index, cv2.CAP_DSHOW)
        try:
            if not cap.isOpened():
                tried.append(f"{index}: not opened")
                continue
            cap.set(cv2.CAP_PROP_FRAME_WIDTH, 1280)
            cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 720)
            frame = None
            left = right = (0, 0, 0)
            matched = False
            t0 = time.perf_counter()
            reads = 0
            while time.perf_counter() - t0 < 4.0:
                ok, frame = cap.read()
                if not ok or frame is None:
                    time.sleep(0.05)
                    continue
                reads += 1
                from PIL import Image
                img = Image.fromarray(frame[:, :, ::-1].copy())        # BGR -> RGB
                left, right = sample_rgb(img, LEFT_POINT), sample_rgb(img, RIGHT_POINT)
                if colour_close(left, MAGENTA) and colour_close(right, GREEN):
                    matched = True
                    break
            size = f"{frame.shape[1]}x{frame.shape[0]}" if frame is not None else "no frame"
            tried.append(f"{index}: {size}, left {fmt_rgb(left)}, right {fmt_rgb(right)}")
            if matched:
                name = names[index] if index < len(names) else "?"
                results.check("dshow: real DirectShow reader sees the phone picture", True,
                              f"index {index} ({name}), {size}, left {fmt_rgb(left)}, "
                              f"right {fmt_rgb(right)}, {reads} reads")
                results.check("dshow: frame size", size == "1280x720", size)
                return
        finally:
            cap.release()
    results.check("dshow: real DirectShow reader sees the phone picture", False,
                  "; ".join(tried) or "no devices")


# =========================================================================== the scenario
async def get_state(session, panel_base: str, cookie: str) -> dict:
    async with session.get(panel_base + "/api/state", headers={"Cookie": cookie}) as resp:
        if resp.status != 200:
            raise RuntimeError(f"/api/state returned {resp.status}")
        return await resp.json()


async def wait_state(session, panel_base, cookie, predicate, timeout: float) -> tuple[bool, dict]:
    deadline = time.monotonic() + timeout
    state: dict = {}
    while True:
        state = await get_state(session, panel_base, cookie)
        if predicate(state):
            return True, state
        if time.monotonic() > deadline:
            return False, state
        await asyncio.sleep(0.1)


async def scenario(proc: subprocess.Popen, data_dir: Path, secrets_seen: list[str],
                   t_start: float | None = None) -> None:
    import aiohttp

    # ---------------------------------------------------------------- panel login
    url_file = data_dir / "panel.url"
    deadline = time.monotonic() + 30
    while not url_file.exists():
        if proc.poll() is not None:
            raise RuntimeError(f"PhoneCam exited early with code {proc.returncode}")
        if time.monotonic() > deadline:
            raise RuntimeError("panel.url did not appear within 30 s")
        await asyncio.sleep(0.05)
    if t_start is not None:
        R.note("start-up time", f"{time.perf_counter() - t_start:.2f} s from launch to panel.url")
    panel_url = url_file.read_text(encoding="utf-8").strip()
    parts = urlsplit(panel_url)
    panel_base = f"{parts.scheme}://{parts.netloc}"
    secrets_seen.append(parts.query.split("k=", 1)[1])
    R.check("panel.url written", panel_url.startswith("http://127.0.0.1:") and "?k=" in panel_url,
            f"{panel_base}/?k=<secret>")

    connector = aiohttp.TCPConnector(ssl=False)
    async with aiohttp.ClientSession(connector=connector, cookie_jar=aiohttp.DummyCookieJar(),
                                     timeout=aiohttp.ClientTimeout(total=15)) as http:
        async with http.get(panel_url, allow_redirects=False) as resp:
            cookie_value = resp.cookies.get("phonecam_panel")
            R.check("panel login (GET /?k=)", resp.status == 303 and cookie_value is not None,
                    f"status {resp.status}, Set-Cookie {'present' if cookie_value else 'missing'}")
        if cookie_value is None:
            raise RuntimeError("no panel cookie")
        cookie = f"phonecam_panel={cookie_value.value}"
        async with http.get(panel_base + "/api/state") as resp:
            R.check("panel refuses requests without the cookie", resp.status == 403,
                    f"status {resp.status}")

        ok, state = await wait_state(http, panel_base, cookie,
                                     lambda s: s["vcam"]["ok"] and s["pairing"]["url"], 15)
        R.check("virtual camera running before any phone", ok and state["vcam"]["mode"] == "waiting",
                f"vcam {state['vcam']}")
        pair_url = state["pairing"]["url"]
        if not pair_url or "#pair=" not in pair_url:
            raise RuntimeError(f"no pairing URL in /api/state (network: {state.get('network')})")
        code, fp = parse_pair_url(pair_url)
        secrets_seen.append(code)
        R.check("pairing URL", pair_url.startswith("https://") and f":{PORT}/#pair=" in pair_url
                and bool(code), pair_url.split("#")[0] + "#pair=<code>&fp=<fingerprint>")
        # The QR code's fingerprint (for the Android app) must pin the server's certificate.
        pinned = False
        if fp:
            try:
                digest = base64.urlsafe_b64decode(fp + "=" * (-len(fp) % 4))
                async with http.get(PHONE_ORIGIN + "/api/info",
                                    ssl=aiohttp.Fingerprint(digest)) as resp:
                    pinned = resp.status == 200
            except (ValueError, aiohttp.ClientError) as exc:
                R.note("pinned request failed", f"{type(exc).__name__}: {exc}")
        R.check("pairing URL carries the certificate fingerprint (&fp=)", pinned,
                "matches the server's certificate" if pinned else f"fp {'present' if fp else 'missing'}")
        async with http.get(panel_base + "/api/qr.svg", headers={"Cookie": cookie}) as resp:
            body = await resp.text()
            R.check("panel QR code", resp.status == 200 and "<svg" in body,
                    f"status {resp.status}, {resp.content_type}")

        # ---------------------------------------------------------------- phone page
        async with http.get(PHONE_ORIGIN + "/") as resp:
            page = await resp.text()
            csp = resp.headers.get("Content-Security-Policy", "")
            R.check("phone page served over HTTPS", resp.status == 200
                    and "/static/app.js" in page and f"wss://127.0.0.1:{PORT}" in csp,
                    f"status {resp.status}, CSP connect-src has wss://127.0.0.1:{PORT}")
        async with http.get(PHONE_ORIGIN + "/static/app.js") as resp:
            await resp.read()
            R.check("phone app.js content type", resp.status == 200
                    and resp.content_type == "text/javascript", resp.content_type)
        async with http.get(PHONE_ORIGIN + "/api/info") as resp:
            info = await resp.json()
            R.check("phone /api/info", resp.status == 200 and info.get("app") == "PhoneCam", str(info))

        # ---------------------------------------------------------------- pairing
        headers = {"Origin": PHONE_ORIGIN}
        async with http.post(PHONE_ORIGIN + "/api/pair", json={"code": code, "name": "E2E simulator"},
                             headers=headers) as resp:
            paired = await resp.json()
            R.check("pairing with the QR code", resp.status == 200 and bool(paired.get("token")),
                    f"status {resp.status}, device_name {paired.get('device_name')!r}, "
                    f"laptop {paired.get('laptop')!r}")
        token = paired.get("token")
        if not token:
            raise RuntimeError(f"pairing failed: {paired}")
        secrets_seen.append(token)
        async with http.post(PHONE_ORIGIN + "/api/pair", json={"code": code, "name": "again"},
                             headers=headers) as resp:
            again = await resp.json()
            R.check("pairing code is single use", resp.status == 401
                    and again.get("error") == "invalid_code", f"status {resp.status}, {again}")

        # ---------------------------------------------------------------- WebSocket guards
        ws_url = f"wss://127.0.0.1:{PORT}/ws"
        try:
            async with http.ws_connect(ws_url, origin="https://evil.example") as _ws:
                R.check("WebSocket refuses a foreign Origin", False, "connected")
        except aiohttp.WSServerHandshakeError as exc:
            R.check("WebSocket refuses a foreign Origin", exc.status == 403, f"status {exc.status}")
        async with http.ws_connect(ws_url, origin=PHONE_ORIGIN) as bad:
            await bad.send_str(json.dumps({"type": "hello", "version": 1, "token": "x" * 43,
                                           "client": {"name": "intruder"}}))
            msg = await bad.receive(timeout=5)
            reply = json.loads(msg.data) if msg.type == aiohttp.WSMsgType.TEXT else {}
            await bad.receive(timeout=5)
            R.check("WebSocket rejects an unknown token", reply.get("code") == "unauthorized"
                    and bad.close_code == 4401, f"{reply}, close {bad.close_code}")

        # ---------------------------------------------------------------- hello / welcome
        frames = await asyncio.to_thread(make_frames, MIN_FRAMES)
        R.note("test frames", f"{len(frames)} JPEGs, {statistics.mean(map(len, frames)) / 1024:.0f} KiB "
                              "average, 1280x720, left magenta / right green + counter")
        ws = await http.ws_connect(ws_url, origin=PHONE_ORIGIN, max_msg_size=0, heartbeat=None)
        await ws.send_str(json.dumps({"type": "hello", "version": 1, "token": token,
                                      "client": {"name": "E2E simulator", "ua": "e2e_phone_sim.py"}}))
        msg = await ws.receive(timeout=5)
        welcome = json.loads(msg.data) if msg.type == aiohttp.WSMsgType.TEXT else {}
        R.check("welcome", welcome.get("type") == "welcome" and welcome.get("width") == 1280
                and welcome.get("height") == 720 and welcome.get("max_in_flight", 0) >= 1,
                json.dumps(welcome))
        if welcome.get("type") != "welcome":
            raise RuntimeError("no welcome")
        fps = int(welcome["fps"])
        phone = SimPhone(ws, welcome, frames)
        phone.start_reader()
        await ws.send_str(json.dumps({"type": "state", "state": "live", "camera": "E2E test pattern"}))

        ok, state = await wait_state(http, panel_base, cookie, lambda s: s["phone"]["connected"], 3)
        R.check("panel shows the phone connected", ok and state["phone"]["device_name"] == "E2E simulator",
                f"device {state['phone']['device_name']!r} from {state['phone']['remote_ip']}")

        # ---------------------------------------------------------------- stream + checks
        keep_going = asyncio.Event()
        keep_going.set()
        stream_task = asyncio.create_task(phone.stream(MIN_FRAMES, keep_going))
        try:
            await asyncio.sleep(1.5)
            ok, state = await wait_state(
                http, panel_base, cookie,
                lambda s: s["phone"]["streaming"] and s["vcam"]["mode"] == "live", 3)
            p = state["phone"]
            R.check("panel: streaming and virtual camera live", ok,
                    f"phone fps {p['fps']}, {p['kbps']} kbit/s, source {p['source_width']}x"
                    f"{p['source_height']}, camera {p['camera_label']!r}, vcam mode {state['vcam']['mode']}")
            async with http.get(panel_base + "/api/preview.jpg", headers={"Cookie": cookie}) as resp:
                body = await resp.read()
                good = resp.status == 200 and resp.content_type == "image/jpeg" and body[:2] == b"\xff\xd8"
                size = "?"
                if good:
                    from PIL import Image
                    size = "%dx%d" % Image.open(io.BytesIO(body)).size
                R.check("panel preview.jpg while streaming", good and size == "1280x720",
                        f"status {resp.status}, {resp.content_type}, {len(body)} bytes, {size}")
            await asyncio.to_thread(check_shared_memory_live, R, fps)
            if DSHOW:
                await asyncio.to_thread(check_dshow, R)
        finally:
            keep_going.clear()
            try:
                await asyncio.wait_for(stream_task, 30)
            except Exception as exc:
                R.check("streaming", False, f"{type(exc).__name__}: {exc}")
                raise

        elapsed = (phone.last_ack or time.perf_counter()) - (phone.first_send or time.perf_counter())
        achieved = phone.acked_ok / elapsed if elapsed > 0 else 0.0
        lat = sorted(phone.latencies)
        R.check("all frames acknowledged OK", phone.acked_ok == phone.sent and phone.acked_bad == 0,
                f"sent {phone.sent}, ok {phone.acked_ok}, bad {phone.acked_bad}")
        R.check("never more than max_in_flight unacknowledged",
                phone.max_seen_in_flight <= phone.max_in_flight,
                f"max seen {phone.max_seen_in_flight}, allowed {phone.max_in_flight}")
        R.check("achieved frame rate", achieved >= fps * 0.9,
                f"{achieved:.1f} fps over {elapsed:.1f} s (target {fps})")
        if lat:
            R.note("ack latency", f"median {statistics.median(lat) * 1000:.1f} ms, "
                                  f"p95 {lat[int(len(lat) * 0.95) - 1] * 1000:.1f} ms, "
                                  f"max {lat[-1] * 1000:.1f} ms over {len(lat)} frames")
            R.check("ack latency median < 60 ms", statistics.median(lat) < 0.060,
                    f"{statistics.median(lat) * 1000:.1f} ms")

        # ---------------------------------------------------------------- ping
        await ws.send_str(json.dumps({"type": "ping", "t": 12345}))
        for _ in range(50):
            if phone.pongs:
                break
            await asyncio.sleep(0.05)
        R.check("ping -> pong", bool(phone.pongs) and phone.pongs[-1].get("t") == 12345,
                str(phone.pongs[-1:] or "no pong"))

        # ---------------------------------------------------------------- paused
        await ws.send_str(json.dumps({"type": "state", "state": "paused", "camera": "E2E test pattern"}))
        ok, state = await wait_state(
            http, panel_base, cookie,
            lambda s: s["phone"]["paused"] and s["vcam"]["mode"] == "paused", 3)
        R.check("paused: panel phone.paused and vcam.mode == 'paused'", ok,
                f"paused {state['phone']['paused']}, vcam mode {state['vcam']['mode']}")
        await asyncio.to_thread(check_shared_memory_card, R, "paused")

        # ---------------------------------------------------------------- disconnect
        await ws.close()
        await phone.stop_reader()
        R.check("no unexpected server messages", not phone.other, str(phone.other))
        ok, state = await wait_state(
            http, panel_base, cookie,
            lambda s: not s["phone"]["connected"] and s["vcam"]["mode"] == "waiting", 3)
        R.check("disconnect: vcam.mode back to 'waiting'", ok,
                f"connected {state['phone']['connected']}, vcam mode {state['vcam']['mode']}")
        await asyncio.to_thread(check_shared_memory_card, R, "waiting")
        devices = state.get("devices", [])
        R.check("paired device listed with last_seen", any(
            d["name"] == "E2E simulator" and d["last_seen"] for d in devices),
            json.dumps(devices))
        async with http.get(panel_base + "/api/preview.jpg", headers={"Cookie": cookie}) as resp:
            R.check("preview.jpg empty after disconnect", resp.status == 204, f"status {resp.status}")

        # ---------------------------------------------------------------- reconnect, quit mid-stream
        # The phone reconnects with its saved token, and PhoneCam is quit (tray / panel)
        # while video is flowing: the phone must be told "bye" and closed with 1001.
        ws2 = await http.ws_connect(ws_url, origin=PHONE_ORIGIN, max_msg_size=0, heartbeat=None)
        await ws2.send_str(json.dumps({"type": "hello", "version": 1, "token": token,
                                       "client": {"name": "E2E simulator", "ua": "e2e_phone_sim.py"}}))
        msg = await ws2.receive(timeout=5)
        welcome2 = json.loads(msg.data) if msg.type == aiohttp.WSMsgType.TEXT else {}
        R.check("reconnect with the saved token", welcome2.get("type") == "welcome", str(welcome2)[:120])
        phone2 = SimPhone(ws2, welcome2, frames)
        phone2.start_reader()
        await ws2.send_str(json.dumps({"type": "state", "state": "live", "camera": "E2E test pattern"}))
        keep2 = asyncio.Event()
        keep2.set()
        stream2 = asyncio.create_task(phone2.stream(10 ** 9, keep2))
        ok, state = await wait_state(http, panel_base, cookie, lambda s: s["vcam"]["mode"] == "live", 4)
        R.check("streaming again before quit", ok, f"vcam {state['vcam']['mode']}, phone fps "
                                                   f"{state['phone']['fps']}")

        reader = QueueReader()
        held = reader.open()        # hold the mapping so its final state can be read
        try:
            t0 = time.perf_counter()
            async with http.post(panel_base + "/api/quit", headers={"Cookie": cookie, "X-PhoneCam": "1"},
                                 json={}) as resp:
                R.check("POST /api/quit (phone streaming)", resp.status == 200, f"status {resp.status}")
            try:
                code_ = await asyncio.to_thread(proc.wait, 5)
                took = time.perf_counter() - t0
                R.check("process exits within 5 s", code_ == 0, f"exit code {code_} after {took:.2f} s")
            except subprocess.TimeoutExpired:
                R.check("process exits within 5 s", False, "still running after 5 s")
            if held:
                st = reader.header()["state"]
                R.check("queue state after quit is STOPPING", st == 3, STATE_NAMES.get(st, str(st)))
        finally:
            reader.close()
        keep2.clear()
        try:
            await asyncio.wait_for(stream2, 10)
        except Exception:
            pass                     # the stream ends with "WebSocket closed": expected here
        await phone2.stop_reader()
        R.check("streaming phone told 'bye' and closed with 1001",
                any(m.get("type") == "bye" for m in phone2.other) and phone2.closed_code == 1001,
                f"messages {phone2.other}, close code {phone2.closed_code}, {phone2.acked_ok} frames acked")
        gone = not QueueReader.exists()
        if proc.poll() is not None:
            R.check("queue mapping released after quit", gone, "gone" if gone else "still exists")
        R.check("panel.url removed on exit", not url_file.exists())


def app_command() -> tuple[list[str], Path]:
    """(command line, working folder) that starts PhoneCam for this test.

    Both modes pass ``--host 127.0.0.1``: the phone server then only listens inside
    the laptop, so Windows never shows a firewall prompt for the test run."""
    flags = ["--minimized", "--no-tray", "--port", str(PORT), "--host", HOST]
    if EXE:
        exe = Path(EXE).resolve()
        return [str(exe), *flags], exe.parent
    return [sys.executable, str(PROJECT_DIR / "PhoneCam.pyw"), *flags, "--detached"], PROJECT_DIR


def mei_folders() -> set[str]:
    """PyInstaller one-file extraction folders (%TEMP%\\_MEI*) that exist right now."""
    temp = Path(tempfile.gettempdir())
    try:
        return {str(p) for p in temp.glob("_MEI*") if p.is_dir()}
    except OSError:
        return set()


def kill_tree(proc: subprocess.Popen) -> None:
    """Stop the app and any child (the venv launcher starts the real python as a child;
    a one-file PhoneCam.exe runs the app in a child of its unpacking parent)."""
    if proc.poll() is not None:
        return
    try:
        import psutil
        parent = psutil.Process(proc.pid)
        for child in parent.children(recursive=True):
            child.kill()
        parent.kill()
    except Exception:
        proc.kill()
    try:
        proc.wait(5)
    except subprocess.TimeoutExpired:
        pass


def main() -> int:
    if sys.platform != "win32":
        print("This end-to-end test needs Windows (OBS virtual camera).")
        return 2
    print(f"PhoneCam end-to-end phone simulation (port {PORT}, DirectShow check "
          f"{'ON' if DSHOW else 'off: set PHONECAM_DSHOW_TEST=1'}, app: "
          f"{EXE or 'PhoneCam.pyw (set PHONECAM_E2E_EXE to test PhoneCam.exe)'})", flush=True)

    # ---------------------------------------------------------------- pre-flight
    problems = []
    if EXE and not Path(EXE).is_file():
        problems.append(f"PHONECAM_E2E_EXE is not a file: {EXE}")
    if not port_free(PORT):
        problems.append(f"port {PORT} is in use")
    if mutex_exists(INSTANCE_MUTEX):
        problems.append("PhoneCam is already running (starting another would open its panel)")
    if QueueReader.exists():
        problems.append("the OBS virtual camera queue is in use (OBS Studio's virtual camera "
                        "or another PhoneCam)")
    if problems:
        for p in problems:
            print(f"  [FAIL] pre-flight: {p}")
        print("RESULT: FAIL (pre-flight)")
        return 1

    data_dir = Path(tempfile.mkdtemp(prefix="phonecam-e2e-"))
    env = dict(os.environ, PHONECAM_DATA_DIR=str(data_dir))
    out = open(data_dir / "stdout.txt", "wb")
    err = open(data_dir / "stderr.txt", "wb")
    cmd, cwd = app_command()
    shown = cmd if EXE else cmd[1:]
    print(f"  starting: {' '.join(shown)}  (data dir {data_dir})", flush=True)
    mei_before = mei_folders() if EXE else set()
    t_start = time.perf_counter()
    proc = subprocess.Popen(cmd, cwd=str(cwd), env=env, stdin=subprocess.DEVNULL,
                            stdout=out, stderr=err, creationflags=CREATE_NO_WINDOW)
    secrets_seen: list[str] = []
    crashed = None
    try:
        asyncio.run(asyncio.wait_for(scenario(proc, data_dir, secrets_seen, t_start), 180))
    except BaseException as exc:          # report, then clean up
        crashed = exc
        R.check("scenario completed", False, f"{type(exc).__name__}: {exc}")
        traceback.print_exc()
    finally:
        kill_tree(proc)
        out.close()
        err.close()

    if EXE:
        # The one-file exe unpacks itself to %TEMP%\_MEI<n> and its parent process
        # deletes that folder after the app exits (the parent exits last).
        left = sorted(mei_folders() - mei_before)
        R.check("exe: %TEMP%\\_MEI extraction folder removed after quit", not left,
                ", ".join(left) or "removed")
        R.check("exe: PhoneCam.exe still exists after the run (not quarantined)",
                Path(EXE).is_file(), EXE)

    log_file = data_dir / "phonecam.log"
    log_text = log_file.read_text(encoding="utf-8", errors="replace") if log_file.exists() else ""
    leaked = [s for s in secrets_seen if s and s in log_text]
    R.check("log never contains the token, pairing code or panel secret", not leaked,
            f"{len(secrets_seen)} secrets checked")
    bad_lines = [line for line in log_text.splitlines()
                 if (" ERROR " in line or " CRITICAL " in line or "Traceback" in line)]
    R.check("no errors in the app log", not bad_lines, "; ".join(bad_lines[:3]))
    stderr_text = (data_dir / "stderr.txt").read_text(encoding="utf-8", errors="replace").strip()
    if stderr_text:
        R.note("app stderr", stderr_text[:600])

    failed = R.failed
    print()
    print("=" * 72)
    for name, detail in R.info:
        print(f"  {name}: {detail}")
    print(f"  checks: {len(R.items) - len(failed)} passed, {len(failed)} failed")
    for name, _ok, detail in failed:
        print(f"  FAILED: {name}: {detail}")
    if failed or crashed:
        print(f"RESULT: FAIL (app data and log kept in {data_dir})")
        return 1
    shutil.rmtree(data_dir, ignore_errors=True)
    print("RESULT: PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
