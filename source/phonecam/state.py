"""Shared, thread-safe runtime state.

The phone server (asyncio thread), the frame worker thread, the virtual-camera
output thread, the tray thread and the control panel all read or update this
object. Every public method takes the lock, so callers never need to.
"""

from __future__ import annotations

import threading
import time
from dataclasses import asdict, dataclass, field
from typing import Callable

# How long without a frame before a connected phone counts as "not streaming".
STALE_AFTER_S = 2.0


@dataclass
class PhoneStatus:
    connected: bool = False          # an authenticated WebSocket is open
    paused: bool = False             # phone said it paused (page hidden / Stop pressed)
    device_id: str | None = None
    device_name: str | None = None
    remote_ip: str | None = None
    connected_at: float | None = None
    frames: int = 0                  # frames received in this session
    dropped: int = 0                 # frames rejected (bad data / decode error)
    fps: float = 0.0                 # measured over the last ~2 s
    kbps: float = 0.0                # measured over the last ~2 s
    last_frame_at: float | None = None
    source_width: int | None = None  # size of the JPEGs the phone sends
    source_height: int | None = None
    camera_label: str | None = None  # e.g. "Back camera" as reported by the phone


@dataclass
class VCamStatus:
    ok: bool = False
    error: str | None = None
    width: int = 0
    height: int = 0
    fps: int = 0
    mode: str = "waiting"            # "live" | "paused" | "waiting" (what is being shown)


class AppState:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._listeners: list[Callable[[], None]] = []
        self.started_at = time.time()
        self.phone = PhoneStatus()
        self.vcam = VCamStatus()
        self.phone_urls: list[str] = []      # e.g. ["https://10.42.7.35:8443/"]
        self.server_error: str | None = None # e.g. port already in use
        self._latest_jpeg: bytes | None = None
        self._latest_jpeg_at: float = 0.0
        # rolling window for fps/kbps: (timestamp, nbytes)
        self._window: list[tuple[float, int]] = []

    # ---------------------------------------------------------------- listeners
    def subscribe(self, callback: Callable[[], None]) -> None:
        """Register a no-arg callback run (on the updating thread) after changes."""
        with self._lock:
            self._listeners.append(callback)

    def _notify(self) -> None:
        for cb in list(self._listeners):
            try:
                cb()
            except Exception:  # a broken listener must not break the stream
                pass

    # -------------------------------------------------------------------- phone
    def phone_connected(self, device_id: str, device_name: str, remote_ip: str) -> None:
        with self._lock:
            self.phone = PhoneStatus(connected=True, device_id=device_id, device_name=device_name,
                                     remote_ip=remote_ip, connected_at=time.time())
            self._window.clear()
        self._notify()

    def phone_disconnected(self) -> None:
        with self._lock:
            self.phone = PhoneStatus()
            self._window.clear()
            self._latest_jpeg = None
        self._notify()

    def phone_update(self, **changes) -> None:
        """Set PhoneStatus fields, e.g. phone_update(paused=True, camera_label="Back")."""
        with self._lock:
            for key, value in changes.items():
                if hasattr(self.phone, key):
                    setattr(self.phone, key, value)
        self._notify()

    def frame_received(self, jpeg: bytes, width: int, height: int) -> None:
        """Record one good frame (called from the frame worker thread)."""
        now = time.time()
        with self._lock:
            p = self.phone
            first = p.frames == 0
            p.frames += 1
            p.last_frame_at = now
            p.source_width, p.source_height = width, height
            self._latest_jpeg = jpeg
            self._latest_jpeg_at = now
            self._window.append((now, len(jpeg)))
            cutoff = now - 2.0
            while self._window and self._window[0][0] < cutoff:
                self._window.pop(0)
            span = max(now - self._window[0][0], 0.5) if self._window else 1.0
            p.fps = round(len(self._window) / span, 1)
            p.kbps = round(sum(n for _, n in self._window) * 8 / 1000 / span, 1)
        if first:
            self._notify()

    def frame_dropped(self) -> None:
        with self._lock:
            self.phone.dropped += 1

    def is_streaming(self) -> bool:
        """True when a phone is connected, not paused, and frames are fresh."""
        with self._lock:
            p = self.phone
            return bool(p.connected and not p.paused and p.last_frame_at
                        and time.time() - p.last_frame_at < STALE_AFTER_S)

    def latest_jpeg(self) -> tuple[bytes | None, float]:
        with self._lock:
            return self._latest_jpeg, self._latest_jpeg_at

    # --------------------------------------------------------------------- misc
    def set_vcam(self, **changes) -> None:
        with self._lock:
            for key, value in changes.items():
                if hasattr(self.vcam, key):
                    setattr(self.vcam, key, value)
        self._notify()

    def set_phone_urls(self, urls: list[str]) -> None:
        with self._lock:
            changed = urls != self.phone_urls
            self.phone_urls = list(urls)
        if changed:
            self._notify()

    def set_server_error(self, message: str | None) -> None:
        with self._lock:
            self.server_error = message
        self._notify()

    def snapshot(self) -> dict:
        """JSON-safe copy of everything (no frame bytes, no secrets)."""
        with self._lock:
            phone = asdict(self.phone)
            phone["streaming"] = bool(self.phone.connected and not self.phone.paused
                                      and self.phone.last_frame_at
                                      and time.time() - self.phone.last_frame_at < STALE_AFTER_S)
            if not phone["streaming"]:
                phone["fps"] = 0.0
                phone["kbps"] = 0.0
            return {
                "phone": phone,
                "vcam": asdict(self.vcam),
                "phone_urls": list(self.phone_urls),
                "server_error": self.server_error,
                "uptime_s": round(time.time() - self.started_at),
            }
