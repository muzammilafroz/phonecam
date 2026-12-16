"""Feed video to the "OBS Virtual Camera" DirectShow device.

OBS Studio installs a DirectShow camera filter (obs-virtualcam-module64.dll)
that apps such as Zoom, Teams or Meet see as a normal webcam. The filter
reads frames from a named shared-memory queue, ``OBSVirtualCamVideo``, that
OBS itself normally writes. PhoneCam writes that same queue instead, so no
driver of our own is needed. The memory layout and write protocol mirror
obs-studio 32.1.2 ``plugins/win-dshow/shared-memory-queue.c``; see DESIGN.md,
section "OBS virtual camera shared memory".

Reader behaviour we must respect: the filter re-reads ``read_idx`` on every
one of its frames and re-opens the queue (a visible flicker) if it sees the
same index 10 times in a row, and it shows OBS's placeholder once the state
is STOPPING. So :class:`VCamOutput` keeps the queue open for the whole app
lifetime and writes a frame at a steady ``fps``, showing an idle card when
no phone video is available.
"""

from __future__ import annotations

import logging
import mmap
import os
import struct
import sys
import threading
import time

import numpy as np

from .frames import FrameError, black_nv12, jpeg_to_nv12, render_card
from .state import AppState

log = logging.getLogger(__name__)

__all__ = [
    "VCamError",
    "QUEUE_NAME",
    "OBS_VCAM_CLSID",
    "obs_virtualcam_installed",
    "virtual_camera_name",
    "queue_layout",
    "ObsSharedQueue",
    "VCamOutput",
    "VideoSink",
]


class VCamError(RuntimeError):
    """The virtual camera cannot be used; ``str(e)`` is a friendly sentence for the user."""


QUEUE_NAME = "OBSVirtualCamVideo"
OBS_VCAM_CLSID = "{A3FCE0F5-3493-419F-958A-ABA1250EC20B}"
# DirectShow "video input device" category, where the camera's display name lives.
_VIDEO_INPUT_CATEGORY = "{860BB310-5D01-11d0-BD3B-00A0C911CE86}"
DEFAULT_CAMERA_NAME = "OBS Virtual Camera"

# How long VCamOutput waits between attempts to open the queue.
RETRY_OPEN_S = 5.0

# queue_header.state values
STATE_INVALID, STATE_STARTING, STATE_READY, STATE_STOPPING = 0, 1, 2, 3

# struct queue_header, MSVC x64 layout (80 bytes):
#   u32 write_idx, read_idx, state, offsets[3], type, cx, cy; 4 bytes padding;
#   u64 interval; u32 reserved[8]
HEADER_FORMAT = "<9I4xQ8I"
HEADER_SIZE = struct.calcsize(HEADER_FORMAT)
assert HEADER_SIZE == 80
_OFF_WRITE_IDX, _OFF_READ_IDX, _OFF_STATE = 0, 4, 8
FRAME_HEADER_SIZE = 32          # per-slot header; the u64 timestamp sits at its start
_QUEUE_TYPE_VIDEO = 0

MSG_IN_USE = ("The OBS Virtual Camera is already being used by another program (probably "
              "OBS Studio's own 'Start Virtual Camera'). Stop it there and PhoneCam will "
              "take over automatically.")
MSG_RELEASING = ("The OBS Virtual Camera is still being released by an app that had it open. "
                 "PhoneCam will take over automatically in a few seconds.")
# VCamOutput retries every few seconds, so nothing has to be run after installing OBS.
MSG_NOT_INSTALLED = ("The OBS Virtual Camera is not installed. Please install OBS Studio "
                     "(free, from https://obsproject.com). PhoneCam starts using it by itself "
                     "a few seconds later.")
MSG_WINDOWS_ONLY = "The virtual camera only works on Windows."


# ------------------------------------------------------------------- Win32 bits
if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    # A private WinDLL instance so our argtypes never clash with other modules
    # that use ctypes.windll.kernel32.
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    _OpenFileMappingW = _kernel32.OpenFileMappingW
    _OpenFileMappingW.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR)
    _OpenFileMappingW.restype = wintypes.HANDLE          # HANDLE is c_void_p; None = failure

    _MapViewOfFile = _kernel32.MapViewOfFile
    _MapViewOfFile.argtypes = (wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD,
                               wintypes.DWORD, ctypes.c_size_t)
    _MapViewOfFile.restype = ctypes.c_void_p

    _UnmapViewOfFile = _kernel32.UnmapViewOfFile
    _UnmapViewOfFile.argtypes = (ctypes.c_void_p,)
    _UnmapViewOfFile.restype = wintypes.BOOL

    _CloseHandle = _kernel32.CloseHandle
    _CloseHandle.argtypes = (wintypes.HANDLE,)
    _CloseHandle.restype = wintypes.BOOL

    FILE_MAP_READ = 0x0004


def _existing_queue_state(name: str = QUEUE_NAME) -> int | None:
    """None if no mapping called `name` exists, else its header state (-1 if unreadable).

    This is the check OBS's own writer does (OpenFileMappingW with FILE_MAP_READ)
    before creating the queue. Python's mmap would silently attach to an existing
    mapping, so this check is what stops us from writing into OBS's queue.
    """
    if sys.platform != "win32":
        return None
    handle = _OpenFileMappingW(FILE_MAP_READ, False, name)
    if not handle:
        return None
    try:
        view = _MapViewOfFile(handle, FILE_MAP_READ, 0, 0, HEADER_SIZE)
        if not view:
            return -1
        try:
            return struct.unpack("<I", ctypes.string_at(view + _OFF_STATE, 4))[0]
        finally:
            _UnmapViewOfFile(view)
    finally:
        _CloseHandle(handle)


def _registry_value(path: str, value: str = "") -> str | None:
    """Read a string value under HKEY_CLASSES_ROOT (read-only); None if missing."""
    if sys.platform != "win32":
        return None
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, path) as key:
            data, kind = winreg.QueryValueEx(key, value)
    except OSError:
        return None
    if not isinstance(data, str) or not data.strip():
        return None
    if kind == winreg.REG_EXPAND_SZ:
        data = os.path.expandvars(data)
    return data.strip()


def obs_virtualcam_installed() -> bool:
    """True if OBS's virtual camera filter is registered and its DLL exists."""
    dll = _registry_value(rf"CLSID\{OBS_VCAM_CLSID}\InprocServer32")
    return bool(dll) and os.path.isfile(dll.strip('"'))


def virtual_camera_name() -> str:
    """The name video apps show for the camera (normally "OBS Virtual Camera")."""
    name = _registry_value(rf"CLSID\{_VIDEO_INPUT_CATEGORY}\Instance\{OBS_VCAM_CLSID}",
                           "FriendlyName")
    return name or DEFAULT_CAMERA_NAME


def queue_layout(width: int, height: int) -> tuple[tuple[int, int, int], int]:
    """Slot offsets and total mapping size, computed exactly like video_queue_create()."""
    def align32(n: int) -> int:
        return (n + 31) & ~31

    frame_size = width * height * 3 // 2
    size = align32(HEADER_SIZE)
    offsets = []
    for _ in range(3):
        offsets.append(size)
        size = align32(size + frame_size + FRAME_HEADER_SIZE)
    return (offsets[0], offsets[1], offsets[2]), size


def _frame_view(nv12: np.ndarray | bytes | bytearray | memoryview) -> memoryview:
    """A flat byte view of an NV12 frame without copying when possible."""
    if isinstance(nv12, np.ndarray):
        if nv12.dtype != np.uint8:
            raise ValueError(f"NV12 frames must be uint8, got {nv12.dtype}.")
        return memoryview(np.ascontiguousarray(nv12)).cast("B")
    view = memoryview(nv12)
    return view if (view.ndim == 1 and view.format == "B") else view.cast("B")


# ------------------------------------------------------------- shared queue
class ObsSharedQueue:
    """Writer side of OBS's ``OBSVirtualCamVideo`` shared-memory frame queue.

    Three frame slots; each write goes to slot ``(write_idx + 1) % 3`` and then
    publishes it through ``read_idx``. Thread-safe: write() and close() may be
    called from different threads.
    """

    def __init__(self, width: int, height: int, fps: int) -> None:
        if (not isinstance(width, int) or not isinstance(height, int) or width <= 0
                or height <= 0 or width % 2 or height % 2):
            raise ValueError(f"Virtual camera size must be positive and even, got {width}x{height}.")
        if not isinstance(fps, int) or not 1 <= fps <= 120:
            raise ValueError(f"Virtual camera frame rate must be 1-120, got {fps!r}.")
        self.width = width
        self.height = height
        self.fps = fps
        self.interval = 10_000_000 // fps        # 100 ns units, like OBS
        self.frame_size = width * height * 3 // 2
        self.offsets, self.size = queue_layout(width, height)
        self.frames_written = 0
        self._mm: mmap.mmap | None = None
        self._lock = threading.Lock()

    @property
    def is_open(self) -> bool:
        return self._mm is not None

    def open(self) -> None:
        """Create the queue (state STARTING). Raises VCamError with a friendly message."""
        if sys.platform != "win32":
            raise VCamError(MSG_WINDOWS_ONLY)
        if not obs_virtualcam_installed():
            raise VCamError(MSG_NOT_INSTALLED)
        with self._lock:
            if self._mm is not None:
                return
            self._check_not_in_use()
            try:
                mm = mmap.mmap(-1, self.size, tagname=QUEUE_NAME)
            except OSError as exc:
                # Typically: someone created a (smaller) queue in the meantime.
                self._check_not_in_use()
                raise VCamError("PhoneCam could not start the virtual camera "
                                f"({exc.strerror or exc}). It will try again shortly.") from exc
            # A brand-new mapping is all zeros. Anything else means another writer
            # created it between our check and mmap() (mmap attaches silently).
            if any(mm[:HEADER_SIZE]):
                mm.close()
                raise VCamError(MSG_IN_USE)
            struct.pack_into(HEADER_FORMAT, mm, 0,
                             0, 0, STATE_STARTING,                 # write_idx, read_idx, state
                             *self.offsets, _QUEUE_TYPE_VIDEO,
                             self.width, self.height, self.interval,
                             *([0] * 8))
            self._mm = mm
        log.info("Virtual camera queue created (%dx%d, %d fps).", self.width, self.height, self.fps)

    @staticmethod
    def _check_not_in_use() -> None:
        state = _existing_queue_state(QUEUE_NAME)
        if state is None:
            return
        # A STOPPING queue that still exists is one whose writer has gone but
        # that a camera app has not let go of yet; it disappears on its own.
        raise VCamError(MSG_RELEASING if state == STATE_STOPPING else MSG_IN_USE)

    def write(self, nv12: np.ndarray | bytes) -> None:
        """Publish one NV12 frame (exactly width*height*3/2 bytes)."""
        view = _frame_view(nv12)
        if view.nbytes != self.frame_size:
            raise ValueError(f"NV12 frame for {self.width}x{self.height} must be "
                             f"{self.frame_size} bytes, got {view.nbytes}.")
        timestamp = time.perf_counter_ns() // 100     # 100 ns units (the filter ignores it)
        with self._lock:
            mm = self._mm
            if mm is None:
                raise VCamError("The virtual camera is not running.")
            # Same order as video_queue_write(): claim the next slot, fill it,
            # then publish it via read_idx and mark the queue READY.
            inc = (struct.unpack_from("<I", mm, _OFF_WRITE_IDX)[0] + 1) & 0xFFFFFFFF
            struct.pack_into("<I", mm, _OFF_WRITE_IDX, inc)
            slot = self.offsets[inc % 3]
            struct.pack_into("<Q", mm, slot, timestamp)
            start = slot + FRAME_HEADER_SIZE
            mm[start:start + self.frame_size] = view
            struct.pack_into("<I", mm, _OFF_READ_IDX, inc)
            struct.pack_into("<I", mm, _OFF_STATE, STATE_READY)
            self.frames_written += 1

    def close(self) -> None:
        """Mark the queue STOPPING and release it. Safe to call more than once."""
        with self._lock:
            mm, self._mm = self._mm, None
            if mm is None:
                return
            try:
                struct.pack_into("<I", mm, _OFF_STATE, STATE_STOPPING)
            finally:
                # We never keep memoryviews/numpy views of the mapping around,
                # so close() cannot fail with "exported pointers exist".
                mm.close()
        log.info("Virtual camera queue closed.")

    def __enter__(self) -> "ObsSharedQueue":
        self.open()
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()


# ------------------------------------------------------------- output thread
CARD_MODES = ("waiting", "paused")

DEFAULT_CARDS: dict[str, tuple[str, list[str]]] = {
    "waiting": ("Waiting for your phone",
                ["Open the PhoneCam window on this laptop and scan the QR code with your phone.",
                 "The laptop must be connected to your phone's Wi-Fi hotspot."]),
    "paused": ("Camera paused",
               ["Your phone is connected but is not sending video right now.",
                "Keep PhoneCam running on your phone (the page needs the screen on)."]),
}


class VCamOutput:
    """Owns an ObsSharedQueue and a daemon thread writing exactly `fps` frames/s.

    Each tick it shows 'live' (the latest submitted frame) if state.is_streaming();
    else the 'paused' card if a phone is connected; else the 'waiting' card.
    Status goes to ``state.set_vcam(...)`` whenever it changes. If the queue
    cannot be opened (e.g. OBS's own virtual camera is running) the error is
    recorded and opening is retried every RETRY_OPEN_S seconds until it works
    or stop() is called.
    """

    def __init__(self, width: int, height: int, fps: int, state: AppState) -> None:
        self.width = width
        self.height = height
        self.fps = fps
        self.state = state
        self._queue = ObsSharedQueue(width, height, fps)   # validates the arguments
        self._lock = threading.Lock()
        self._latest: np.ndarray | None = None
        self._cards: dict[str, np.ndarray] = {}
        self._black = black_nv12(width, height)
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._mode = "waiting"
        self._last_error: str | None = None

    # ------------------------------------------------------------ public API
    @property
    def frames_written(self) -> int:
        return self._queue.frames_written

    @property
    def mode(self) -> str:
        return self._mode

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        # Default idle cards, unless the app already provided its own via set_card().
        with self._lock:
            missing = [mode for mode in CARD_MODES if mode not in self._cards]
        for mode in missing:
            title, lines = DEFAULT_CARDS[mode]
            card = render_card(self.width, self.height, title, lines)
            with self._lock:
                self._cards.setdefault(mode, card)   # a concurrent set_card() wins
        self._stop_event.clear()
        self._mode = "waiting"
        self._last_error = None
        self.state.set_vcam(ok=False, error=None, width=self.width, height=self.height,
                            fps=self.fps, mode=self._mode)
        self._thread = threading.Thread(target=self._run, name="PhoneCam-vcam", daemon=True)
        self._thread.start()

    def submit(self, nv12: np.ndarray) -> None:
        """Hand over the newest phone frame (thread-safe; only the latest is kept).

        The array is used as-is (no copy), so do not modify it afterwards;
        jpeg_to_nv12() always returns a fresh array.
        """
        self._latest_ok(nv12)
        with self._lock:
            self._latest = nv12

    def set_card(self, mode: str, nv12: np.ndarray) -> None:
        """Replace the idle picture for `mode` ("waiting" or "paused")."""
        if mode not in CARD_MODES:
            raise ValueError(f"Card mode must be one of {CARD_MODES}, got {mode!r}.")
        self._latest_ok(nv12)
        with self._lock:
            self._cards[mode] = nv12

    def stop(self) -> None:
        """Stop the thread and close the queue (OBS then shows its placeholder)."""
        self._stop_event.set()
        thread, self._thread = self._thread, None
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=5.0)
            if thread.is_alive():
                log.warning("Virtual camera thread did not stop within 5 s.")
        self._queue.close()
        if thread is not None:
            self.state.set_vcam(ok=False)

    # ------------------------------------------------------------- internals
    def _latest_ok(self, nv12: np.ndarray) -> None:
        if (not isinstance(nv12, np.ndarray) or nv12.dtype != np.uint8
                or nv12.size != self._queue.frame_size or not nv12.flags.c_contiguous):
            raise ValueError(f"Expected a contiguous uint8 NV12 array for "
                             f"{self.width}x{self.height} ({self._queue.frame_size} bytes).")

    def _pick(self) -> tuple[str, np.ndarray]:
        """Decide what to show this tick."""
        with self._lock:
            latest = self._latest
            paused = self._cards.get("paused", self._black)
            waiting = self._cards.get("waiting", self._black)
        # AppState takes its own lock; we deliberately do not hold ours meanwhile.
        if latest is not None and self.state.is_streaming():
            return "live", latest
        if self.state.phone.connected:
            return "paused", paused
        return "waiting", waiting

    def _report_error(self, message: str) -> None:
        if message != self._last_error:
            log.warning("Virtual camera unavailable: %s", message)
            self._last_error = message
            self.state.set_vcam(ok=False, error=message)

    def _try_open(self) -> bool:
        try:
            self._queue.open()
        except VCamError as exc:
            self._report_error(str(exc))
            return False
        except Exception:  # unexpected (bug or odd system state): keep retrying
            log.exception("Unexpected error while starting the virtual camera")
            self._report_error("PhoneCam could not start the virtual camera because of an "
                               "unexpected error. It will keep trying.")
            return False
        self._last_error = None
        self.state.set_vcam(ok=True, error=None, width=self.width, height=self.height,
                            fps=self.fps, mode=self._mode)
        return True

    def _run(self) -> None:
        period = 1.0 / self.fps
        next_due = time.perf_counter()
        try:
            while not self._stop_event.is_set():
                if not self._queue.is_open:
                    if not self._try_open():
                        self._stop_event.wait(RETRY_OPEN_S)
                        continue
                    next_due = time.perf_counter()

                mode, frame = self._pick()
                try:
                    self._queue.write(frame)
                except Exception:
                    log.exception("Writing to the virtual camera failed")
                    self._queue.close()
                    self._report_error("The virtual camera stopped unexpectedly. "
                                       "PhoneCam will restart it in a few seconds.")
                    self._stop_event.wait(RETRY_OPEN_S)
                    continue
                if mode != self._mode:
                    self._mode = mode
                    self.state.set_vcam(mode=mode)

                # Deadline scheduling keeps the long-run rate at exactly `fps`
                # despite sleep jitter. If we fall far behind (laptop busy or
                # resumed from sleep) resynchronise instead of bursting frames.
                next_due += period
                now = time.perf_counter()
                if now - next_due > 2 * period:
                    next_due = now
                elif next_due > now:
                    time.sleep(next_due - now)   # <= one period, so stop() stays responsive
        except Exception:
            log.exception("Virtual camera thread crashed")
            self.state.set_vcam(ok=False, error="The virtual camera stopped because of an "
                                                "unexpected error. Restart PhoneCam to recover.")
        finally:
            self._queue.close()


# ------------------------------------------------------------------ the sink
class VideoSink:
    """Called by the phone server's single worker thread for every binary WebSocket message."""

    def __init__(self, output: VCamOutput, state: AppState, width: int, height: int) -> None:
        self.output = output
        self.state = state
        self.width = width
        self.height = height

    def process_jpeg(self, data: bytes) -> tuple[int, int]:
        """jpeg_to_nv12 -> output.submit -> state.frame_received; returns the JPEG's (w, h).

        On FrameError the drop is counted (state.frame_dropped()) and the error re-raised.
        """
        try:
            nv12, src_w, src_h = jpeg_to_nv12(data, self.width, self.height)
        except FrameError:
            self.state.frame_dropped()
            raise
        self.output.submit(nv12)
        self.state.frame_received(data if isinstance(data, bytes) else bytes(data), src_w, src_h)
        return src_w, src_h
