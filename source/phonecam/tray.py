"""Notification-area (tray) icon and the app icon artwork.

The icon shows a camera glyph, with a green dot while the phone is streaming.
Its tooltip says what PhoneCam is doing. Menu: "Open PhoneCam" (default, also
on left click), "Turn the laptop camera back on" (only while PhoneCam has the
built-in camera turned off) and "Quit PhoneCam". ``notify()`` shows a balloon
message (a new phone was paired, another phone connected).
"""

from __future__ import annotations

import logging
import os
import threading
from pathlib import Path
from typing import Any, Callable

from PIL import Image, ImageDraw

from .state import AppState

log = logging.getLogger(__name__)

APP_BLUE = (37, 99, 235, 255)
APP_BLUE_DARK = (23, 37, 84, 255)
WHITE = (255, 255, 255, 255)
LIVE_GREEN = (22, 163, 74, 255)

ICO_SIZES = [(16, 16), (20, 20), (24, 24), (32, 32), (40, 40), (48, 48), (64, 64),
             (128, 128), (256, 256)]

# Windows limits tray tooltips to 127 characters.
MAX_TOOLTIP = 120
# At most two icon/tooltip updates per second.
MIN_UPDATE_INTERVAL = 0.5


def make_icon_image(size: int = 64, live: bool = False) -> Image.Image:
    """Camera glyph on a transparent background; a green dot when ``live``.

    Drawn on a 64-unit grid at 4x resolution and scaled down for smooth edges.
    """
    size = max(8, int(size))
    scale = 4
    canvas = size * scale
    unit = canvas / 64.0
    img = Image.new("RGBA", (canvas, canvas), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    def box(x0: float, y0: float, x1: float, y1: float) -> list[float]:
        return [x0 * unit, y0 * unit, x1 * unit, y1 * unit]

    draw.rounded_rectangle(box(19, 10, 39, 22), radius=3 * unit, fill=APP_BLUE)   # viewfinder bump
    draw.rounded_rectangle(box(3, 16, 61, 55), radius=10 * unit, fill=APP_BLUE)   # body
    draw.ellipse(box(18, 20, 46, 48), fill=WHITE)                                  # lens ring
    draw.ellipse(box(23, 25, 41, 43), fill=APP_BLUE_DARK)                          # lens
    draw.ellipse(box(27, 28, 32, 33), fill=(255, 255, 255, 210))                   # glint
    draw.ellipse(box(50, 21, 55, 26), fill=WHITE)                                  # flash
    if live:
        draw.ellipse(box(38, 36, 63, 61), fill=WHITE)
        draw.ellipse(box(42, 40, 59, 57), fill=LIVE_GREEN)
    return img.resize((size, size), Image.Resampling.LANCZOS)


def write_ico(path: Path) -> None:
    """Write a multi-size .ico (16–256 px) for shortcuts and the panel favicon."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    try:
        make_icon_image(256).save(tmp, format="ICO", sizes=ICO_SIZES)
        os.replace(tmp, path)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def describe_state(state: AppState, needs_setup: bool = False) -> tuple[bool, str]:
    """(live, tooltip) for the current state. ``needs_setup``: the phone server waits
    for first-run setup."""
    snap = state.snapshot()
    phone = snap["phone"]
    vcam = snap["vcam"]
    live = bool(phone.get("streaming"))
    if snap.get("server_error"):
        text = "PhoneCam needs attention – open it for details"
    elif needs_setup:
        text = "PhoneCam – open it and click Finish setup"
    elif live:
        text = f"PhoneCam – streaming from {phone.get('device_name') or 'your phone'}"
    elif phone.get("connected"):
        text = "PhoneCam – phone connected, camera paused"
    else:
        text = "PhoneCam – waiting for your phone"
    if not vcam.get("ok") and vcam.get("error") and not snap.get("server_error"):
        text += " (virtual camera problem)"
    if len(text) > MAX_TOOLTIP:
        text = text[:MAX_TOOLTIP - 1] + "…"
    return live, text


class Tray:
    """The tray icon. ``on_open``/``on_quit``/``on_restore_camera`` are called on the
    tray thread; ``camera_off`` (cheap) says whether to show the restore item;
    ``needs_setup`` (cheap) whether the phone server waits for first-run setup."""

    def __init__(self, state: AppState, on_open: Callable[[], None],
                 on_quit: Callable[[], None],
                 on_restore_camera: Callable[[], None] | None = None,
                 camera_off: Callable[[], bool] | None = None,
                 needs_setup: Callable[[], bool] | None = None) -> None:
        self.state = state
        self.on_open = on_open
        self.on_quit = on_quit
        self.on_restore_camera = on_restore_camera
        self.camera_off = camera_off
        self.needs_setup = needs_setup
        self._pending: list[str] = []          # notifications sent before the icon was ready
        self._pending_lock = threading.Lock()
        self._menu_camera_off: bool | None = None
        self._icon = None
        self._thread: threading.Thread | None = None
        self._updater: threading.Thread | None = None
        self._ready = threading.Event()
        self._wake = threading.Event()
        self._stopping = threading.Event()
        self._images: dict[bool, Image.Image] = {}
        self._shown: tuple[bool, str] | None = None

    # ------------------------------------------------------------------ lifecycle
    def start(self) -> None:
        """Show the icon. Raises if pystray can't create it (the app logs and goes on)."""
        import pystray

        live, tooltip = self._describe()
        items = [pystray.MenuItem("Open PhoneCam", self._on_open, default=True)]
        if self.on_restore_camera is not None:
            items.append(pystray.MenuItem("Turn the laptop camera back on", self._on_restore,
                                          visible=lambda _item: self._camera_off_now()))
        items.append(pystray.MenuItem("Quit PhoneCam", self._on_quit))
        menu = pystray.Menu(*items)
        self._menu_camera_off = self._camera_off_now()
        self._icon = pystray.Icon("PhoneCam", icon=self._image(live), title=tooltip, menu=menu)
        self._shown = (live, tooltip)
        # pystray's run_detached() on Windows just runs the same message loop in a new
        # *non-daemon* thread. We run it in our own daemon thread instead, so a stuck
        # icon can never keep the process alive after Quit.
        self._thread = threading.Thread(target=self._run_icon, name="tray", daemon=True)
        self._thread.start()
        self._updater = threading.Thread(target=self._update_loop, name="tray-updates", daemon=True)
        self._updater.start()
        self.state.subscribe(self._wake.set)

    def stop(self) -> None:
        """Remove the icon (idempotent, safe to call from any thread)."""
        self._stopping.set()
        self._wake.set()
        icon = self._icon
        if icon is None:
            return
        # pystray ignores stop() until its window exists; give it a moment to get there.
        self._ready.wait(timeout=3.0)
        try:
            icon.stop()
        except Exception as exc:
            log.debug("Tray stop: %s", exc)
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=3.0)
        self._icon = None

    def notify(self, text: str) -> None:
        """Show a short balloon message from the tray icon (best effort, any thread).
        Messages sent before the icon is on screen are shown once it is."""
        icon = self._icon
        if icon is None or not self._ready.is_set():
            if not self._stopping.is_set():
                with self._pending_lock:
                    self._pending = (self._pending + [str(text)])[-3:]
            return
        self._show_notification(icon, str(text))

    @staticmethod
    def _show_notification(icon: Any, text: str) -> None:
        try:
            icon.notify(text[:250], "PhoneCam")
        except Exception as exc:
            log.debug("Tray notification failed: %s", exc)

    def _flush_pending(self) -> None:
        icon = self._icon
        if icon is None or not self._ready.is_set():
            return
        with self._pending_lock:
            pending, self._pending = self._pending, []
        for text in pending:
            self._show_notification(icon, text)

    # ------------------------------------------------------------------ internals
    def _describe(self) -> tuple[bool, str]:
        needs = False
        if self.needs_setup is not None:
            try:
                needs = bool(self.needs_setup())
            except Exception:
                needs = False
        return describe_state(self.state, needs)

    def _camera_off_now(self) -> bool:
        if self.camera_off is None:
            return False
        try:
            return bool(self.camera_off())
        except Exception:
            return False

    def _run_icon(self) -> None:
        icon = self._icon
        if icon is None:
            return

        def setup(i) -> None:
            i.visible = True
            self._ready.set()

        try:
            icon.run(setup=setup)
        except Exception:
            log.exception("The tray icon stopped unexpectedly")
        finally:
            self._ready.set()

    def _image(self, live: bool) -> Image.Image:
        if live not in self._images:
            self._images[live] = make_icon_image(64, live=live)
        return self._images[live]

    def _update_loop(self) -> None:
        # Woken by state changes, and polls every second anyway: "streaming" turns
        # false when frames stop arriving, which doesn't notify listeners.
        while not self._stopping.is_set():
            self._wake.wait(timeout=1.0)
            self._wake.clear()
            if self._stopping.is_set():
                break
            if self._apply():
                self._stopping.wait(MIN_UPDATE_INTERVAL)   # throttle to <= 2 updates/s

    def _apply(self) -> bool:
        icon = self._icon
        if icon is None or not self._ready.is_set():
            return False
        if self._pending:
            self._flush_pending()
        try:
            if self.on_restore_camera is not None:
                off = self._camera_off_now()
                if off != self._menu_camera_off:
                    self._menu_camera_off = off
                    icon.update_menu()          # show/hide "Turn the laptop camera back on"
            current = self._describe()
            if current == self._shown:
                return False
            live, tooltip = current
            if self._shown is None or self._shown[0] != live:
                icon.icon = self._image(live)
            if self._shown is None or self._shown[1] != tooltip:
                icon.title = tooltip
            self._shown = current
            return True
        except Exception as exc:
            log.debug("Tray update failed: %s", exc)
            return False

    def _on_open(self) -> None:
        try:
            self.on_open()
        except Exception:
            log.exception("Opening the control panel failed")

    def _on_quit(self) -> None:
        try:
            self.on_quit()
        except Exception:
            log.exception("Quit from the tray failed")

    def _on_restore(self) -> None:
        try:
            if self.on_restore_camera is not None:
                self.on_restore_camera()
        except Exception:
            log.exception("Turning the laptop camera back on failed")


__all__ = ["make_icon_image", "write_ico", "describe_state", "Tray"]

