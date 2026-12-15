"""Paths and persisted settings.

All app data lives in one per-user folder (``%APPDATA%\\PhoneCam``) unless the
``PHONECAM_DATA_DIR`` environment variable points somewhere else (used by tests).
Nothing secret is ever written outside this folder.
"""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

from . import APP_NAME

PROJECT_DIR = Path(__file__).resolve().parent.parent
WEB_DIR = Path(__file__).resolve().parent / "web"

ALLOWED_RESOLUTIONS = ((1280, 720), (1920, 1080), (960, 540), (640, 360))
ALLOWED_FPS = (15, 24, 25, 30)


def data_dir() -> Path:
    """Return the per-user data folder, creating it if needed."""
    override = os.environ.get("PHONECAM_DATA_DIR")
    if override:
        path = Path(override)
    else:
        base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        path = Path(base) / APP_NAME
    path.mkdir(parents=True, exist_ok=True)
    return path


def config_path() -> Path:
    return data_dir() / "config.json"


def devices_path() -> Path:
    return data_dir() / "devices.json"


def log_path() -> Path:
    return data_dir() / "phonecam.log"


def panel_url_path() -> Path:
    """File holding the running instance's control-panel URL (contains a secret)."""
    return data_dir() / "panel.url"


@dataclass
class Config:
    # HTTPS port the phone connects to. setup.ps1 opens exactly this port in the
    # firewall, so change both together.
    port: int = 8443
    # Size and frame rate of the virtual camera output. The phone scales its
    # picture to this size before sending.
    width: int = 1280
    height: int = 720
    fps: int = 30
    # Open the control panel window when the app starts (ignored with --minimized).
    open_panel_on_start: bool = True
    # PnP instance ids of built-in cameras that PhoneCam turned off so the phone
    # becomes the default camera. Used to turn them back on.
    disabled_cameras: list[str] = field(default_factory=list)
    # False (default): only the phone whose hotspot this laptop is on (the laptop's
    # default gateway) may open the phone page. True: any device on the laptop's
    # local subnet (same home Wi-Fi). Changed from the control panel; no UAC.
    allow_lan: bool = False
    # In-app setup (PhoneCam.exe's "Finish setup"): which PhoneCam was set up (the exe's
    # full path; if the exe moves, setup is offered again) and which version of the
    # setup steps ran (0 = never).
    setup_program: str = ""
    setup_version: int = 0
    # The virtual camera's display name before PhoneCam renamed it to
    # "Phone Camera (PhoneCam)" ("" = PhoneCam didn't rename it). Uninstall restores it.
    camera_original_name: str = ""

    def validate(self) -> "Config":
        if not (1024 <= int(self.port) <= 65535):
            self.port = 8443
        if (int(self.width), int(self.height)) not in ALLOWED_RESOLUTIONS:
            self.width, self.height = 1280, 720
        if int(self.fps) not in ALLOWED_FPS:
            self.fps = 30
        self.port, self.width, self.height, self.fps = (
            int(self.port), int(self.width), int(self.height), int(self.fps))
        self.open_panel_on_start = bool(self.open_panel_on_start)
        self.disabled_cameras = [str(x) for x in (self.disabled_cameras or []) if isinstance(x, str)]
        self.allow_lan = self.allow_lan is True          # only a real JSON true turns it on
        self.setup_program = self.setup_program if isinstance(self.setup_program, str) else ""
        try:
            self.setup_version = max(0, int(self.setup_version))
        except (TypeError, ValueError):
            self.setup_version = 0
        name = self.camera_original_name
        self.camera_original_name = name.strip()[:128] if isinstance(name, str) else ""
        return self


def load_config() -> Config:
    path = config_path()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raw = {}
    except (OSError, ValueError):
        raw = {}
    known = {f.name for f in fields(Config)}
    cfg = Config(**{k: v for k, v in raw.items() if k in known})
    return cfg.validate()


def save_config(cfg: Config) -> None:
    write_json_atomic(config_path(), asdict(cfg.validate()))


def write_json_atomic(path: Path, data) -> None:
    """Write JSON so a crash never leaves a half-written file behind."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name, suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
