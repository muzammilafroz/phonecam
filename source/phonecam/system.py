"""Small Windows helpers: Wi-Fi name, built-in cameras, firewall, autostart, windows.

Rules for everything in this module:

* Never raise to callers. Failures are logged and turned into a default value
  or an ``(ok, message)`` pair whose message is a friendly sentence.
* Be fast or cached. Anything that shells out has a timeout; the slowest check
  (firewall) runs in a background thread and is cached.
* Subprocesses never flash a console window (``CREATE_NO_WINDOW``) and
  PowerShell scripts are passed with ``-EncodedCommand`` (base64 of UTF-16LE).
  Values such as device ids are embedded as base64 too, so no quoting of
  untrusted strings is ever needed.
* In-app setup and uninstall (PhoneCam.exe) run their administrator part as ONE
  hash-pinned elevated PowerShell script (see run_elevated_script), and everything
  else without administrator rights.

Test hooks (environment variables, never set in normal use):

* ``PHONECAM_FAKE_ELEVATION=decline|ok|plan``: never elevate. ``decline`` behaves as if
  the UAC prompt was cancelled; ``ok`` pretends success without changing anything;
  ``plan`` writes the admin script it WOULD run to ``<data dir>\\admin-plan-<n>.ps1``,
  the non-admin changes it would make to ``<data dir>\\user-plan-<n>.json`` and
  pretends success. Any other non-empty value counts as ``decline``.
* ``PHONECAM_TEST_DIALOGS=yes,no,...``: no message box is shown; questions take
  their answers from this list in order (then the first choice: yes / OK), and every
  box is logged to ``<data dir>\\dialogs.log``. Implied by PHONECAM_FAKE_ELEVATION.
"""

from __future__ import annotations

import base64
import hashlib
import http.client
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import webbrowser
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from . import APP_NAME, __version__, runtime
# Never use config.PROJECT_DIR here: inside PhoneCam.exe it is the temporary folder the
# exe unpacks itself to. runtime.app_dir() is where PhoneCam really lives.
from .config import Config, data_dir, load_config, panel_url_path, save_config

log = logging.getLogger(__name__)

IS_WINDOWS = os.name == "nt"

CREATE_NO_WINDOW = 0x08000000
CREATE_NEW_PROCESS_GROUP = 0x00000200
ERROR_ACCESS_DENIED = 5
ERROR_ALREADY_EXISTS = 183
ERROR_CANCELLED = 1223
SYNCHRONIZE = 0x00100000

# MessageBoxW
MB_OK, MB_OKCANCEL, MB_YESNOCANCEL, MB_YESNO = 0x0, 0x1, 0x3, 0x4
MB_ICONQUESTION, MB_ICONWARNING, MB_ICONINFORMATION = 0x20, 0x30, 0x40
MB_DEFBUTTON2 = 0x100
MB_SETFOREGROUND, MB_TOPMOST = 0x10000, 0x40000
IDOK, IDCANCEL, IDYES, IDNO = 1, 2, 6, 7

# How long the elevated camera script may run after the user said Yes.
ELEVATED_WAIT_S = 180.0
# ShellExecuteEx refuses (or truncates) longer parameter strings.
MAX_ELEVATED_PARAMETERS = 2047
# Exit code of the elevation stub when the script file changed after it was approved.
EXIT_TAMPERED = 97
# Marker bit 28 in the exit code of the in-app setup / uninstall administrator steps.
ADMIN_MARKER = 0x10000000

# ShowWindow styles used in .lnk shortcuts.
SW_SHOWNORMAL = runtime.SW_SHOWNORMAL
SW_SHOWMINNOACTIVE = runtime.SW_SHOWMINNOACTIVE

CM_PROB_DISABLED = 22

UAC_CANCELLED_MESSAGE = "Windows asked for permission and it was cancelled, so nothing changed."
CONFIRM_CANCELLED_MESSAGE = "Cancelled, so nothing changed."
# Source-mode wording; PhoneCam.exe uses runtime.setup_hint() ("Click Finish setup ...").
FIREWALL_FIX_HINT = runtime.SOURCE_SETUP_HINT

SHORTCUT_NAME = f"{APP_NAME}.lnk"

# In-app setup (PhoneCam.exe).
FIREWALL_GROUP = "PhoneCam"
SETUP_VERSION = 1
PHONECAM_CAMERA_NAME = "Phone Camera (PhoneCam)"
DEFAULT_CAMERA_NAME = "OBS Virtual Camera"
UNINSTALL_KEY = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\PhoneCam"
PUBLISHER = "PhoneCam"
OBS_CAMERA_INSTANCE = (r"CLSID\{860BB310-5D01-11d0-BD3B-00A0C911CE86}\Instance"
                       r"\{A3FCE0F5-3493-419F-958A-ABA1250EC20B}")

FAKE_ELEVATION_ENV = "PHONECAM_FAKE_ELEVATION"
TEST_DIALOGS_ENV = "PHONECAM_TEST_DIALOGS"


def fix_hint() -> str:
    """How to re-run setup, for messages (frozen: the panel's Finish setup button)."""
    return runtime.setup_hint()


# --------------------------------------------------------------------------- subprocess

def _no_window_flags() -> int:
    return CREATE_NO_WINDOW if IS_WINDOWS else 0


def _run(args: list[str], timeout: float) -> subprocess.CompletedProcess | None:
    """Run a program without a console window. Returns None on any failure/timeout."""
    try:
        return subprocess.run(args, capture_output=True, timeout=timeout, stdin=subprocess.DEVNULL,
                              creationflags=_no_window_flags(), env=runtime.child_env())
    except subprocess.TimeoutExpired:
        log.warning("%s did not finish within %.0f s", Path(args[0]).name, timeout)
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        log.warning("Could not run %s: %s", Path(args[0]).name, exc)
    return None


def powershell_exe() -> str:
    """Absolute path of Windows PowerShell 5.1 (avoids PATH lookups)."""
    root = os.environ.get("SystemRoot") or r"C:\Windows"
    path = Path(root) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    return str(path) if path.exists() else "powershell.exe"


def encode_ps(script: str) -> str:
    """Encode a script for ``powershell -EncodedCommand`` (base64 of UTF-16LE)."""
    return base64.b64encode(script.encode("utf-16-le")).decode("ascii")


def ps_b64_text(text: str) -> str:
    """PowerShell expression that evaluates to ``text`` without any quoting issues.

    The value travels as base64 (alphabet ``A-Za-z0-9+/=``), which is always
    safe inside a single-quoted PowerShell string.
    """
    b64 = base64.b64encode(text.encode("utf-8")).decode("ascii")
    return f"[Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{b64}'))"


# Every script starts with this: UTF-8 output (device names can be non-ASCII) and no
# progress records (they would be serialised to stderr as CLIXML and slow things down).
_PS_PRELUDE = (
    "$ProgressPreference = 'SilentlyContinue'\n"
    "[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding $false\n"
)


def run_powershell(script: str, timeout: float = 30.0) -> tuple[int, str, str] | None:
    """Run a PowerShell script hidden. Returns (exit code, stdout, stderr) or None."""
    if not IS_WINDOWS:
        return None
    args = [powershell_exe(), "-NoProfile", "-NonInteractive", "-EncodedCommand",
            encode_ps(_PS_PRELUDE + script)]
    proc = _run(args, timeout)
    if proc is None:
        return None
    out = proc.stdout.decode("utf-8", errors="replace").lstrip("\ufeff")
    err = proc.stderr.decode("utf-8", errors="replace")
    return proc.returncode, out, err


# --------------------------------------------------------------------------- tiny cache

class _TTLCache:
    """Remember one value for ``ttl`` seconds (thread-safe)."""

    def __init__(self, ttl: float) -> None:
        self.ttl = ttl
        self._lock = threading.Lock()
        self._value: Any = None
        self._at = 0.0

    def get(self, max_age: float | None = None) -> tuple[bool, Any]:
        age_limit = self.ttl if max_age is None else max_age
        with self._lock:
            if self._at and time.monotonic() - self._at < age_limit:
                return True, self._value
        return False, None

    def put(self, value: Any) -> None:
        with self._lock:
            self._value, self._at = value, time.monotonic()

    def clear(self) -> None:
        with self._lock:
            self._value, self._at = None, 0.0


# --------------------------------------------------------------------------- Wi-Fi

_SSID_LINE = re.compile(r"^\s*SSID\s*:\s?(.*?)\s*$")   # "SSID", never "BSSID"/"AP BSSID"
_ssid_cache = _TTLCache(ttl=5.0)


def parse_netsh_ssid(text: str) -> str | None:
    """Return the first connected network name from ``netsh wlan show interfaces``."""
    for line in text.splitlines():
        match = _SSID_LINE.match(line)
        if match and match.group(1):
            return match.group(1)
    return None


def _decode_console(data: bytes) -> str:
    """netsh writes in the console (OEM) code page."""
    for encoding in ("oem", "utf-8"):
        try:
            return data.decode(encoding)
        except (LookupError, UnicodeDecodeError):
            continue
    return data.decode("utf-8", errors="replace")


def wifi_ssid() -> str | None:
    """Name of the Wi-Fi network this laptop is connected to, or None (cached 5 s)."""
    hit, value = _ssid_cache.get()
    if hit:
        return value
    ssid: str | None = None
    if IS_WINDOWS:
        netsh = Path(os.environ.get("SystemRoot") or r"C:\Windows") / "System32" / "netsh.exe"
        proc = _run([str(netsh) if netsh.exists() else "netsh", "wlan", "show", "interfaces"], 5.0)
        if proc is not None and proc.returncode == 0:
            try:
                ssid = parse_netsh_ssid(_decode_console(proc.stdout))
            except Exception:  # pragma: no cover - parsing never raises, but be safe
                log.exception("Could not parse netsh output")
    _ssid_cache.put(ssid)
    return ssid


# --------------------------------------------------------------------------- cameras

_cameras_cache = _TTLCache(ttl=10.0)

# Lists present Camera/Image devices as JSON. ConfigManagerErrorCode is an enum in
# PowerShell 5.1, so it is cast to int explicitly (22 = CM_PROB_DISABLED).
_LIST_CAMERAS_PS = r"""
$devices = @(Get-PnpDevice -Class Camera,Image -PresentOnly -ErrorAction SilentlyContinue)
$out = @($devices | ForEach-Object {
    $code = 0
    try { $code = [int]$_.ConfigManagerErrorCode } catch { $code = -1 }
    [pscustomobject]@{
        InstanceId = [string]$_.InstanceId
        FriendlyName = [string]$_.FriendlyName
        Status = [string]$_.Status
        ConfigManagerErrorCode = $code
        Class = [string]$_.Class
    }
})
ConvertTo-Json -InputObject $out -Compress -Depth 3
"""

# Image-class devices can also be scanners; only treat ones that look like cameras as such.
_CAMERA_NAME_HINT = re.compile(r"cam|video|uvc|\bir\b|infrared", re.IGNORECASE)
# Software / root-enumerated devices are virtual cameras, not the built-in webcam.
_VIRTUAL_PREFIXES = ("SWD\\", "ROOT\\")


def _error_code(value: Any) -> int:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        text = value.strip()
        if text.isdigit():
            return int(text)
        if text.upper() == "CM_PROB_DISABLED":
            return CM_PROB_DISABLED
        if text.upper() == "CM_PROB_NONE":
            return 0
    return -1


def parse_pnp_cameras(text: str) -> list[dict]:
    """Parse the JSON printed by the camera listing script.

    PowerShell prints a single object (not a one-element array) in some cases, an
    empty string when nothing matched, and ``null`` for an empty pipeline; all of
    those are handled. Returns ``[{"instance_id", "name", "status", "disabled"}]``.
    """
    text = (text or "").strip().lstrip("\ufeff")
    if not text:
        return []
    try:
        data = json.loads(text)
    except ValueError:
        log.warning("Camera list was not valid JSON")
        return []
    if isinstance(data, dict):
        # PowerShell sometimes wraps arrays as {"value": [...], "Count": n}.
        data = data["value"] if isinstance(data.get("value"), list) else [data]
    if not isinstance(data, list):
        return []
    cameras: list[dict] = []
    seen: set[str] = set()
    for item in data:
        if not isinstance(item, dict):
            continue
        instance_id = str(item.get("InstanceId") or "").strip()
        if not instance_id or instance_id in seen:
            continue
        name = str(item.get("FriendlyName") or "").strip() or "Camera"
        cls = str(item.get("Class") or "Camera")
        if instance_id.upper().startswith(_VIRTUAL_PREFIXES):
            continue
        if cls.lower() == "image" and not _CAMERA_NAME_HINT.search(name):
            continue
        code = _error_code(item.get("ConfigManagerErrorCode"))
        seen.add(instance_id)
        cameras.append({
            "instance_id": instance_id,
            "name": name,
            "status": str(item.get("Status") or "Unknown"),
            "disabled": code == CM_PROB_DISABLED,
        })
    return cameras


def list_builtin_cameras(max_age: float | None = None) -> list[dict]:
    """Present built-in cameras: ``[{"instance_id", "name", "status", "disabled"}]``.

    Cached for 10 s; pass ``max_age=0`` to force a fresh lookup. ``disabled`` is an
    addition to the contract (ConfigManagerErrorCode 22).
    """
    hit, value = _cameras_cache.get(max_age)
    if hit:
        return [dict(c) for c in value]
    cameras: list[dict] = []
    result = run_powershell(_LIST_CAMERAS_PS, timeout=20.0)
    if result is not None:
        code, out, err = result
        if code == 0:
            cameras = parse_pnp_cameras(out)
        else:
            log.warning("Listing cameras failed (exit %s): %s", code, err.strip()[:300])
    _cameras_cache.put(cameras)
    return [dict(c) for c in cameras]


def build_camera_toggle_script(instance_ids: list[str], enabled: bool) -> str:
    """The elevated PowerShell script: exits 0 on success or 10 + number of devices
    that failed. Kept compact because it travels on the elevated command line.

    Its first statement pins PSModulePath to Windows' own module folder, so a module
    planted in a user-writable folder (e.g. Documents\\WindowsPowerShell\\Modules)
    can't shadow PnpDevice and run as administrator. String concatenation, not
    Join-Path: Join-Path itself would auto-load through the hijackable path.
    """
    verb = "Enable-PnpDevice" if enabled else "Disable-PnpDevice"
    id_list = "\n".join(instance_ids)
    return (
        "$env:PSModulePath=$PSHOME+'\\Modules'\n"
        "$ErrorActionPreference='Stop'\n"
        f"$ids=@(({ps_b64_text(id_list)}) -split \"`n\"|Where-Object{{$_}})\n"
        "$failed=0\n"
        f"foreach($id in $ids){{try{{{verb} -InstanceId $id -Confirm:$false -ErrorAction Stop}}"
        "catch{$failed++}}\n"
        "if($failed -gt 0){exit (10+$failed)}\n"
        "exit 0\n"
    )


def elevated_parameters(script: str) -> str:
    """powershell.exe parameters for running ``script`` hidden (all ASCII/base64)."""
    return ("-NoProfile -NonInteractive -WindowStyle Hidden -EncodedCommand "
            + encode_ps(script))


def build_camera_toggle_scripts(instance_ids: list[str], enabled: bool) -> tuple[str, str]:
    """Return (outer, inner) PowerShell scripts: the fallback used only when
    ShellExecuteExW can't be called (see set_cameras_enabled).

    The outer script starts the inner one through UAC and exits with the inner exit
    code, or 1223 when Start-Process throws (UAC prompt cancelled).
    """
    inner = build_camera_toggle_script(instance_ids, enabled)
    inner_args = ["-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden",
                  "-EncodedCommand", encode_ps(inner)]
    arg_list = ", ".join(f"'{a}'" for a in inner_args)   # all plain ASCII / base64
    outer = (
        "try {\n"
        f"    $p = Start-Process -FilePath '{powershell_exe()}' -ArgumentList @({arg_list}) "
        "-Verb RunAs -Wait -PassThru -WindowStyle Hidden -ErrorAction Stop\n"
        "} catch {\n"
        "    [Console]::Error.WriteLine(\"Start-Process failed: $($_.Exception.Message)\")\n"
        f"    exit {ERROR_CANCELLED}\n"
        "}\n"
        "exit $p.ExitCode\n"
    )
    return outer, inner


class ElevationUnavailable(Exception):
    """ShellExecuteExW can't be used here (not Windows, or ctypes setup failed)."""


def _shell_execute_and_wait(file: str, parameters: str, verb: str = "runas",
                            timeout_s: float = ELEVATED_WAIT_S,
                            hwnd: int | None = None) -> tuple[str, int | None]:
    """Start ``file`` with ShellExecuteExW (hidden) and wait for it.

    Returns ("ok", exit code), ("cancelled", None) when the user said No at the UAC
    prompt, ("timeout", None) or ("error", Windows error code). Raises
    ElevationUnavailable if the Windows API can't be set up.

    For "runas", pass the foreground window as ``hwnd``: with no owner window,
    Windows treats the request as coming from the background and may only flash a
    shield button on the taskbar instead of showing the prompt.
    """
    if not IS_WINDOWS:
        raise ElevationUnavailable("not Windows")
    try:
        import ctypes
        from ctypes import wintypes

        class SHELLEXECUTEINFOW(ctypes.Structure):
            _fields_ = [("cbSize", wintypes.DWORD), ("fMask", ctypes.c_ulong),
                        ("hwnd", wintypes.HWND), ("lpVerb", wintypes.LPCWSTR),
                        ("lpFile", wintypes.LPCWSTR), ("lpParameters", wintypes.LPCWSTR),
                        ("lpDirectory", wintypes.LPCWSTR), ("nShow", ctypes.c_int),
                        ("hInstApp", wintypes.HINSTANCE), ("lpIDList", ctypes.c_void_p),
                        ("lpClass", wintypes.LPCWSTR), ("hkeyClass", wintypes.HKEY),
                        ("dwHotKey", wintypes.DWORD), ("hIconOrMonitor", wintypes.HANDLE),
                        ("hProcess", wintypes.HANDLE)]

        shell32 = ctypes.WinDLL("shell32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        ole32 = ctypes.WinDLL("ole32")
        shell32.ShellExecuteExW.argtypes = [ctypes.POINTER(SHELLEXECUTEINFOW)]
        shell32.ShellExecuteExW.restype = wintypes.BOOL
        kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel32.WaitForSingleObject.restype = wintypes.DWORD
        kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel32.GetExitCodeProcess.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, wintypes.DWORD]
        ole32.CoInitializeEx.restype = ctypes.c_long
        ole32.CoUninitialize.argtypes = []
        ole32.CoUninitialize.restype = None
    except (AttributeError, OSError, ImportError) as exc:
        raise ElevationUnavailable(str(exc)) from exc

    SEE_MASK_NOCLOSEPROCESS, SEE_MASK_NOASYNC, SEE_MASK_FLAG_NO_UI = 0x40, 0x100, 0x400
    SW_HIDE, WAIT_OBJECT_0, WAIT_TIMEOUT = 0, 0x0, 0x102
    COINIT_APARTMENTTHREADED, COINIT_DISABLE_OLE1DDE = 0x2, 0x4

    info = SHELLEXECUTEINFOW()
    info.cbSize = ctypes.sizeof(SHELLEXECUTEINFOW)
    info.fMask = SEE_MASK_NOCLOSEPROCESS | SEE_MASK_NOASYNC | SEE_MASK_FLAG_NO_UI
    info.hwnd = hwnd
    info.lpVerb = verb
    info.lpFile = file
    info.lpParameters = parameters
    info.nShow = SW_HIDE
    co = ole32.CoInitializeEx(None, COINIT_APARTMENTTHREADED | COINIT_DISABLE_OLE1DDE)
    try:
        if not shell32.ShellExecuteExW(ctypes.byref(info)):
            error = ctypes.get_last_error()
            if error == ERROR_CANCELLED:
                return "cancelled", None
            return "error", error
    finally:
        if co in (0, 1):          # S_OK / S_FALSE: balance the call
            ole32.CoUninitialize()
    handle = info.hProcess
    if not handle:
        return "error", 0
    try:
        waited = kernel32.WaitForSingleObject(handle, int(max(0.0, timeout_s) * 1000))
        if waited == WAIT_TIMEOUT:
            return "timeout", None
        if waited != WAIT_OBJECT_0:
            return "error", ctypes.get_last_error()
        code = wintypes.DWORD(0)
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return "error", ctypes.get_last_error()
        return "ok", int(code.value)
    finally:
        kernel32.CloseHandle(handle)


def _foreground_window() -> int | None:
    try:
        import ctypes
        from ctypes import wintypes
        user32 = ctypes.WinDLL("user32")
        user32.GetForegroundWindow.restype = wintypes.HWND
        return user32.GetForegroundWindow() or None
    except Exception:
        return None


def _confirm_elevation(enabled: bool) -> bool:
    """PhoneCam's own OK/Cancel box before the UAC prompt. Clicking it gives this
    process the user's last input, so the UAC prompt that follows (owned by the
    then-foreground window) is shown in front instead of only on the taskbar."""
    action = "on" if enabled else "off"
    return ask_ok_cancel(
        APP_NAME,
        f"Windows will now ask for permission to turn your laptop's own camera {action}.\n\n"
        + UAC_PROMPT_HELP)


# The UAC prompt names the program that runs the step, Windows PowerShell, not PhoneCam.
UAC_PROMPT_HELP = ("The Windows prompt is for \"Windows PowerShell\" (Verified publisher: "
                   "Microsoft Windows), which PhoneCam uses for this step: click Yes. If no "
                   "prompt appears, click the flashing shield (User Account Control) button on "
                   "the taskbar.")


def set_cameras_enabled(instance_ids: list[str], enabled: bool,
                        confirm: bool = True) -> tuple[bool, str]:
    """Turn cameras on/off with one elevated PowerShell (shows a UAC prompt; blocks).

    With ``confirm`` (default) PhoneCam first shows its own OK/Cancel box; pass
    False when the user has just answered another PhoneCam box (the tray's Quit
    question). The elevation is requested with ShellExecuteExW from this process,
    owned by the foreground window; the old hidden "Start-Process -Verb RunAs"
    route is only a fallback. Returns (ok, friendly message).
    """
    ids = [str(i) for i in instance_ids if str(i).strip()]
    if not ids:
        return True, "There was nothing to change."
    if fake_elevation_mode() is not None:
        # Test hook: never elevate (decline / ok / plan, exactly like setup's step).
        status, _code = run_elevated_script(build_camera_toggle_script(ids, enabled),
                                            success_code=0)
        if status != "ok":
            return False, UAC_CANCELLED_MESSAGE
        return True, "Pretend change (test mode): no camera was turned on or off."
    if not IS_WINDOWS:
        return False, "Turning cameras on or off only works on Windows."
    if "'" in powershell_exe():   # can't happen for C:\Windows, but never build bad scripts
        return False, "PowerShell could not be found, so nothing changed."
    if confirm and not _confirm_elevation(enabled):
        return False, CONFIRM_CANCELLED_MESSAGE
    log.info("Asking Windows to %s %d camera(s)", "enable" if enabled else "disable", len(ids))
    _cameras_cache.clear()
    err = ""
    try:
        status, value = _shell_execute_and_wait(
            powershell_exe(), elevated_parameters(build_camera_toggle_script(ids, enabled)),
            "runas", ELEVATED_WAIT_S, _foreground_window())
    except ElevationUnavailable as exc:
        log.warning("ShellExecuteExW unavailable (%s); using Start-Process instead", exc)
        outer, _inner = build_camera_toggle_scripts(ids, enabled)
        result = run_powershell(outer, timeout=300.0)   # the user may take a while at the prompt
        if result is None:
            status, value = "timeout", None
        else:
            value, _out, err = result
            status = "cancelled" if value == ERROR_CANCELLED else "ok"
    finally:
        _cameras_cache.clear()
    if status == "timeout":
        return False, ("Windows took too long to answer, so PhoneCam can't tell whether the "
                       "camera setting changed.")
    if status == "cancelled":
        log.info("Camera change cancelled at the UAC prompt %s", err.strip()[:200])
        return False, UAC_CANCELLED_MESSAGE
    if status == "error":
        log.warning("Could not ask Windows for permission (error %s)", value)
        return False, "Something went wrong while changing the camera setting."
    code = int(value or 0)
    if code == 0:
        if enabled:
            return True, "Your built-in camera is turned back on."
        return True, "Your built-in camera is turned off, so video apps will use the phone."
    if code == ERROR_CANCELLED:
        log.info("Camera change cancelled at the UAC prompt (%s)", err.strip()[:200])
        return False, UAC_CANCELLED_MESSAGE
    if code > 10:
        failed = code - 10
        action = "turn on" if enabled else "turn off"
        if failed >= len(ids):
            return False, f"Windows couldn't {action} the built-in camera."
        return False, f"Windows couldn't {action} {failed} of {len(ids)} cameras."
    log.warning("Camera change failed (exit %s): %s", code, err.strip()[:300])
    return False, "Something went wrong while changing the camera setting."


# --------------------------------------------------------------------------- autostart

def startup_shortcut_path() -> Path:
    """%APPDATA%\\Microsoft\\Windows\\Start Menu\\Programs\\Startup\\PhoneCam.lnk"""
    appdata = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
    return (Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"
            / SHORTCUT_NAME)


def autostart_enabled() -> bool:
    try:
        return startup_shortcut_path().is_file()
    except OSError:
        return False


def _in_venv() -> bool:
    return sys.prefix != getattr(sys, "base_prefix", sys.prefix)


def launcher_command() -> tuple[str, str, int]:
    """(target exe, arguments, window style) for shortcuts that start PhoneCam.

    PhoneCam.exe when frozen; from source, the pythonw/python rule described in
    runtime.launch_command (setup.ps1 uses the same rule).
    """
    return runtime.launch_command(minimized=False)


def icon_path() -> Path:
    return data_dir() / "PhoneCam.ico"


def _ensure_icon() -> Path | None:
    path = icon_path()
    if path.is_file():
        return path
    try:
        from .tray import write_ico   # lazy: keeps this module free of Pillow at import
        write_ico(path)
        return path
    except Exception as exc:
        log.warning("Could not write the shortcut icon: %s", exc)
        return None


def build_shortcut_script(link: Path, target: str, arguments: str, workdir: str, style: int,
                          icon: str | None) -> str:
    """PowerShell that creates a .lnk with WScript.Shell (values passed as base64 JSON)."""
    spec = {"link": str(link), "target": target, "args": arguments, "workdir": workdir,
            "style": int(style), "icon": icon or "",
            "description": "PhoneCam - use your phone as a webcam"}
    return (
        "$ErrorActionPreference = 'Stop'\n"
        f"$s = ConvertFrom-Json ({ps_b64_text(json.dumps(spec))})\n"
        "$dir = Split-Path -Parent $s.link\n"
        "if (-not (Test-Path -LiteralPath $dir)) { New-Item -ItemType Directory -Path $dir | Out-Null }\n"
        "$shell = New-Object -ComObject WScript.Shell\n"
        "$lnk = $shell.CreateShortcut($s.link)\n"
        "$lnk.TargetPath = $s.target\n"
        "$lnk.Arguments = $s.args\n"
        "$lnk.WorkingDirectory = $s.workdir\n"
        "$lnk.WindowStyle = [int]$s.style\n"
        "$lnk.Description = $s.description\n"
        "if ($s.icon) { $lnk.IconLocation = $s.icon + ',0' }\n"
        "$lnk.Save()\n"
    )


def create_shortcut(link: Path, minimized: bool = False) -> bool:
    """Create (or replace) a PhoneCam shortcut at ``link``. True on success."""
    if not IS_WINDOWS:
        return False
    target, args, style = runtime.launch_command(minimized=minimized)
    # PhoneCam.exe carries its own icon; from source, draw one into the data folder.
    icon = runtime.executable() if runtime.is_frozen() else _ensure_icon()
    script = build_shortcut_script(link, target, args, str(runtime.app_dir()), style,
                                   str(icon) if icon else None)
    result = run_powershell(script, timeout=30.0)
    if result is None or result[0] != 0 or not Path(link).is_file():
        if result is not None:
            log.warning("Creating the shortcut %s failed (exit %s): %s",
                        Path(link).name, result[0], result[2].strip()[:300])
        return False
    return True


STARTUP_APPROVED_KEY = r"Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\StartupFolder"


def clear_startup_disabled_flag() -> None:
    """Windows remembers "turned off in Startup apps" (Task Manager or Settings) per
    shortcut file name, even after the shortcut is deleted and made again. Forget
    PhoneCam's mark (HKCU, no administrator rights), so turning autostart on in
    PhoneCam really turns it on, and an uninstall leaves nothing behind."""
    if not IS_WINDOWS or fake_elevation_mode() is not None:
        return
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, STARTUP_APPROVED_KEY, 0,
                            winreg.KEY_SET_VALUE) as key:
            winreg.DeleteValue(key, SHORTCUT_NAME)
        log.info("Cleared Windows' Startup apps mark for %s", SHORTCUT_NAME)
    except OSError:
        pass        # no mark (the usual case)


def set_autostart(enabled: bool) -> tuple[bool, str]:
    """Create or remove the Startup-folder shortcut (starts PhoneCam --minimized)."""
    link = startup_shortcut_path()
    if fake_elevation_mode() is not None:
        # Test hook: a test copy must never start by itself at the next sign-in.
        log.info("Pretend change (test mode): autostart %s, Startup folder not touched",
                 "on" if enabled else "off")
        return True, "Pretend change (test mode): the Startup folder wasn't touched."
    if not enabled:
        try:
            link.unlink(missing_ok=True)
        except OSError as exc:
            log.warning("Could not remove the startup shortcut: %s", exc)
            return False, "Windows wouldn't let PhoneCam remove its startup shortcut."
        return True, "PhoneCam won't start by itself any more."
    if not IS_WINDOWS:
        return False, "Starting with Windows only works on Windows."
    if not create_shortcut(link, minimized=True):
        return False, "PhoneCam couldn't create its startup shortcut."
    clear_startup_disabled_flag()
    return True, "PhoneCam will start quietly (in the tray) when you sign in."


# --------------------------------------------------------------------------- firewall

_FIREWALL_TTL = 60.0
_fw_lock = threading.Lock()
_fw_cache: dict[int, tuple[float, dict]] = {}
_fw_running: set[int] = set()

# One read-only scan serves both the firewall row (firewall_status) and the in-app
# setup check (setup_status): network categories, firewall profiles, and the inbound
# rules that matter to PhoneCam (named PhoneCam*, in group PhoneCam, or for one of
# PhoneCam's programs).
_FIREWALL_PS = r"""
$ErrorActionPreference = 'SilentlyContinue'
$progs = @((__PROGS__) -split "`n" | Where-Object { $_ } | ForEach-Object { $_.ToLowerInvariant() })
$categories = @(Get-NetConnectionProfile | ForEach-Object { [string]$_.NetworkCategory })
$profiles = @(Get-NetFirewallProfile | ForEach-Object {
    [pscustomobject]@{ name = [string]$_.Name; enabled = [string]$_.Enabled
                       allowInbound = [string]$_.AllowInboundRules }
})
$rules = @()
$rules += @(Get-NetFirewallRule -DisplayName 'PhoneCam*' -Direction Inbound)
$rules += @(Get-NetFirewallRule -Group 'PhoneCam')
$rules += @(Get-NetFirewallApplicationFilter | Where-Object {
    $p = [Environment]::ExpandEnvironmentVariables([string]$_.Program).ToLowerInvariant()
    $progs -contains $p
} | Get-NetFirewallRule | Where-Object { [string]$_.Direction -eq 'Inbound' })
$seen = @{}
$out = @()
foreach ($r in $rules) {
    if ($null -eq $r -or $seen.ContainsKey($r.Name)) { continue }
    $seen[$r.Name] = $true
    $pf = $r | Get-NetFirewallPortFilter
    $af = $r | Get-NetFirewallApplicationFilter
    $ad = $r | Get-NetFirewallAddressFilter
    $out += [pscustomobject]@{
        id = [string]$r.Name
        name = [string]$r.DisplayName
        group = [string]$r.Group
        direction = [string]$r.Direction
        enabled = [string]$r.Enabled
        action = [string]$r.Action
        profile = [string]$r.Profile
        protocol = [string]$pf.Protocol
        ports = @($pf.LocalPort | ForEach-Object { [string]$_ })
        remote = @($ad.RemoteAddress | ForEach-Object { [string]$_ })
        program = [Environment]::ExpandEnvironmentVariables([string]$af.Program)
    }
}
ConvertTo-Json -Depth 4 -Compress -InputObject ([pscustomobject]@{
    categories = $categories; profiles = $profiles; rules = $out })
"""

_CATEGORY_TO_PROFILE = {"public": "Public", "private": "Private", "domainauthenticated": "Domain"}

# The raw scan is shared for a few seconds (the firewall row and the setup check ask
# for it at about the same time); the lock makes concurrent callers wait for one run.
_SCAN_TTL = 10.0
_scan_lock = threading.Lock()
_scan_cache = _TTLCache(ttl=_SCAN_TTL)


def _python_programs() -> list[str]:
    """Program paths Windows Firewall sees for this app (lower-case).

    Frozen: PhoneCam.exe. From source: python.exe / pythonw.exe next to both the base
    interpreter and the running one (a venv's own copies are only launchers).
    """
    if runtime.is_frozen():
        return [p.lower() for p in runtime.listening_programs()]
    paths: set[Path] = set()
    for exe in {getattr(sys, "_base_executable", "") or "", sys.executable or ""}:
        if exe:
            folder = Path(exe).parent
            paths.add(folder / "python.exe")
            paths.add(folder / "pythonw.exe")
    return sorted(str(p).lower() for p in paths)


def _as_list(value: Any) -> list:
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def _port_covered(ports: list[str], port: int) -> bool:
    for item in ports:
        text = str(item).strip()
        if text.lower() == "any":
            return True
        if "-" in text:
            low, _, high = text.partition("-")
            if low.strip().isdigit() and high.strip().isdigit() and \
                    int(low) <= port <= int(high):
                return True
        elif text.isdigit() and int(text) == port:
            return True
    return False


def _profile_covered(rule_profile: str, wanted: set[str]) -> bool:
    names = {p.strip().lower() for p in str(rule_profile).split(",")}
    return "any" in names or bool({w.lower() for w in wanted} & names)


def _rule_applies(rule: dict, port: int, wanted: set[str]) -> bool:
    return (str(rule.get("enabled")).lower() == "true"
            and str(rule.get("direction") or "Inbound").lower() == "inbound"
            and str(rule.get("protocol") or "Any").lower() in ("tcp", "any", "6")
            and _port_covered([str(p) for p in _as_list(rule.get("ports"))] or ["Any"], port)
            and _profile_covered(str(rule.get("profile") or "Any"), wanted))


def _rule_program(rule: dict) -> str:
    return str(rule.get("program") or "").strip().strip('"').lower()


def shields_up_profiles(data: dict, wanted: set[str]) -> list[str]:
    """Firewall profiles of this network that are on and set to "Blocks all incoming
    connections, including those in the list of allowed apps" (AllowInboundRules
    False): no allow rule works there, PhoneCam's included."""
    found = []
    for p in _as_list(data.get("profiles")):
        if not isinstance(p, dict):
            continue
        name = str(p.get("name"))
        if (name in wanted and str(p.get("enabled")).lower() == "true"
                and str(p.get("allowInbound") or "").lower() == "false"):
            found.append(name)
    return sorted(found)


def shields_up_message(profiles: list[str]) -> str:
    where = " and ".join(f"{p} network" for p in profiles) or "this network"
    return ("Windows Firewall is set to block ALL incoming connections on this network, so your "
            "phone can't connect, whatever PhoneCam sets up. To fix it: open Windows Security > "
            f"Firewall & network protection > {where}, and untick \"Blocks all incoming "
            "connections, including those in the list of allowed apps\".")


def evaluate_firewall(data: dict, port: int, programs: list[str] | None = None) -> dict:
    """Decide whether phones can reach ``port`` given the data printed by _FIREWALL_PS."""
    programs = [p.lower() for p in (programs if programs is not None else _python_programs())]
    label = runtime.program_label()
    hint = fix_hint()
    categories = [str(c) for c in _as_list(data.get("categories"))]
    wanted = {_CATEGORY_TO_PROFILE.get(c.lower(), "Public") for c in categories} or {"Public"}

    profiles = {str(p.get("name")): str(p.get("enabled")).lower() == "true"
                for p in _as_list(data.get("profiles")) if isinstance(p, dict)}
    if profiles and not any(profiles.get(name, True) for name in wanted):
        return {"ok": True, "message": "Windows Firewall is off for this network."}
    shields = shields_up_profiles(data, wanted)
    if shields:
        return {"ok": False, "shields_up": True, "message": shields_up_message(shields)}

    rules = [r for r in _as_list(data.get("rules")) if isinstance(r, dict)]
    applicable = [r for r in rules if _rule_applies(r, port, wanted)]
    is_ours = [_rule_program(r) in programs for r in applicable]

    # Block rules always win over allow rules in Windows Firewall. Windows creates
    # them when someone clicks "Cancel" on its firewall prompt for this program.
    if any(ours and str(r.get("action")).lower() == "block" for r, ours in zip(applicable, is_ours)):
        return {"ok": False, "message": f"Windows Firewall is blocking {label}, so your phone can't "
                                        f"connect. {hint} to fix it."}
    # A PhoneCam rule only helps if it is for this program (or for any program): a rule
    # for setup.ps1's Python does nothing for PhoneCam.exe, and vice versa.
    if any(str(r.get("name", "")).lower().startswith("phonecam")
           and str(r.get("action")).lower() == "allow"
           and (_rule_program(r) in ("", "any") or ours)
           for r, ours in zip(applicable, is_ours)):
        return {"ok": True, "message": f"Phones on this network are allowed to connect (port {port})."}
    if any(ours and str(r.get("action")).lower() == "allow" for r, ours in zip(applicable, is_ours)):
        return {"ok": True, "message": f"Phones can connect (allowed by a Windows Firewall rule for {label})."}
    if any(str(r.get("name", "")).lower().startswith("phonecam") for r in rules):
        return {"ok": False, "message": f"The PhoneCam firewall rule doesn't cover port {port} on this "
                                        f"network, so your phone may not connect. {hint}."}
    return {"ok": False, "message": "Windows Firewall will probably block your phone. "
                                    f"{hint} to allow PhoneCam."}


def _run_firewall_scan() -> dict | None:
    """Run the read-only firewall scan (a few seconds). None if it failed."""
    script = _FIREWALL_PS.replace("__PROGS__", ps_b64_text("\n".join(_python_programs())))
    result = run_powershell(script, timeout=45.0)
    if result is None:
        return None
    code, out, err = result
    try:
        data = json.loads(out.strip() or "{}")
    except ValueError:
        log.warning("Firewall check returned no JSON (exit %s): %s", code, err.strip()[:300])
        return None
    return data if isinstance(data, dict) else {}


def scan_firewall(max_age: float | None = None) -> dict | None:
    """The firewall scan, shared for up to ``max_age`` (default 10) seconds. Blocks."""
    with _scan_lock:
        hit, value = _scan_cache.get(max_age)
        if hit:
            return value
        value = _run_firewall_scan()
        _scan_cache.put(value)
        return value


# Counting PhoneCam's own rules through the firewall's COM API takes about a second;
# the NetSecurity cmdlets (Get-NetFirewallRule -Group) take 10 s or more on this laptop.
_COUNT_GROUP_RULES_PS = r"""
$ErrorActionPreference = 'Stop'
$progs = @((__PROGS__) -split "`n" | Where-Object { $_ } | ForEach-Object { $_.ToLowerInvariant() })
$policy = New-Object -ComObject HNetCfg.FwPolicy2
$n = 0
foreach ($rule in $policy.Rules) {
    if ([string]$rule.Grouping -ieq 'PhoneCam') { $n++; continue }
    # Direction 1 = inbound. Rules Windows made for PhoneCam.exe itself.
    if ($progs.Count -gt 0 -and $rule.Direction -eq 1 -and $rule.ApplicationName) {
        $p = [Environment]::ExpandEnvironmentVariables([string]$rule.ApplicationName).ToLowerInvariant()
        if ($progs -contains $p) { $n++ }
    }
}
$n
"""


def count_group_rules(programs: list[str] | None = None) -> int | None:
    """How many Windows Firewall rules uninstall would remove (read-only): those in
    group PhoneCam, plus inbound rules for ``programs`` (PhoneCam.exe; none from
    source). None if that couldn't be found out. Falls back to the slow full scan."""
    if not IS_WINDOWS:
        return None
    progs = [p.lower() for p in (programs or [])]
    script = _COUNT_GROUP_RULES_PS.replace("__PROGS__", ps_b64_text("\n".join(progs)))
    result = run_powershell(script, timeout=30.0)
    if result is not None and result[0] == 0:
        lines = [line.strip() for line in result[1].splitlines() if line.strip()]
        if lines and lines[-1].isdigit():
            return int(lines[-1])
    log.info("Counting firewall rules the quick way failed; using the full scan")
    scan = scan_firewall(0)
    if scan is None:
        return None
    return sum(1 for r in _as_list(scan.get("rules"))
               if isinstance(r, dict) and (
                   str(r.get("group") or "").lower() == FIREWALL_GROUP.lower()
                   or (_rule_program(r) in progs
                       and str(r.get("direction") or "Inbound").lower() == "inbound")))


def _check_firewall(port: int) -> dict:
    data = scan_firewall()
    if data is None:
        return {"ok": None, "message": "PhoneCam couldn't check Windows Firewall."}
    return evaluate_firewall(data, port)


def _firewall_worker(port: int) -> None:
    try:
        status = _check_firewall(port)
    except Exception:
        log.exception("Firewall check failed")
        status = {"ok": None, "message": "PhoneCam couldn't check Windows Firewall."}
    with _fw_lock:
        _fw_cache[port] = (time.monotonic(), status)
        _fw_running.discard(port)


def firewall_status(port: int) -> dict:
    """``{"ok": True/False/None, "message": str}``; never blocks.

    The real check takes a few seconds, so it runs in a background thread and the
    result is cached for 60 s. Until the first result is known this returns
    ``{"ok": None, "message": "Checking…"}``.
    """
    if not IS_WINDOWS:
        return {"ok": None, "message": "Firewall check is only available on Windows."}
    with _fw_lock:
        cached = _fw_cache.get(port)
        fresh = cached is not None and time.monotonic() - cached[0] < _FIREWALL_TTL
        if not fresh and port not in _fw_running:
            _fw_running.add(port)
            try:
                threading.Thread(target=_firewall_worker, args=(port,), name="firewall-check",
                                 daemon=True).start()
            except RuntimeError:
                _fw_running.discard(port)
        if cached is not None:
            return dict(cached[1])
    return {"ok": None, "message": "Checking…"}


# --------------------------------------------------------------------------- setup check

_SETUP_TTL = 120.0
_setup_lock = threading.Lock()
_setup_cache: dict[int, tuple[float, dict]] = {}
_setup_running: set[int] = set()
# Set by a pretend setup (PHONECAM_FAKE_ELEVATION=ok|plan) so the app behaves as if the
# firewall were ready (and, if it pretended to rename the camera, as if the camera had the
# new name); cleared by a pretend uninstall. Never set in normal use.
_fake_setup_done = False
_fake_camera_renamed = False


def setup_unknown(message: str = "Checking…") -> dict:
    """The setup status while (or because) it can't be determined."""
    return {"known": False, "firewall_ok": None, "phone_can_connect": None, "block_rules": [],
            "wide_rules": [], "shields_up": False, "group_rules": 0, "camera_name": None, "camera_installed": False,
            "shortcuts": {"start_menu": False, "desktop": False, "startup": False},
            "programs": runtime.listening_programs(), "message": message, "fake": False}


def _strict_rule_ok(rule: dict, port: int, program: str) -> bool:
    """Exactly the rule PhoneCam's setup creates for ``program``."""
    remote = [str(a).strip().lower() for a in _as_list(rule.get("remote"))]
    ports = [str(p).strip() for p in _as_list(rule.get("ports"))]
    return (str(rule.get("group") or "").lower() == FIREWALL_GROUP.lower()
            and str(rule.get("enabled")).lower() == "true"
            and str(rule.get("direction") or "Inbound").lower() == "inbound"
            and str(rule.get("action")).lower() == "allow"
            and str(rule.get("protocol") or "").lower() in ("tcp", "6")
            and ports == [str(port)]
            and remote == ["localsubnet"]
            and str(rule.get("profile") or "").strip().lower() == "any"
            and _rule_program(rule) == program.lower())


def evaluate_setup(data: dict | None, port: int, programs: list[str] | None = None) -> dict:
    """Setup facts from a firewall scan.

    ``firewall_ok``: for EVERY listening program there is an enabled inbound Allow rule
    in group PhoneCam for TCP ``port`` from LocalSubnet on all profiles.
    ``phone_can_connect``: the firewall row's (more lenient) verdict, which also counts
    e.g. a rule Windows made when someone clicked Allow; it decides first-run gating.
    ``block_rules``: enabled inbound Block rules for one of PhoneCam's programs.
    """
    if data is None:
        return setup_unknown("PhoneCam couldn't check Windows Firewall.")
    programs = list(programs if programs is not None else runtime.listening_programs())
    ours = [p.lower() for p in _python_programs()]
    rules = [r for r in _as_list(data.get("rules")) if isinstance(r, dict)]
    firewall_ok = bool(programs) and all(any(_strict_rule_ok(r, port, p) for r in rules)
                                         for p in programs)
    block_rules = [{"name": str(r.get("name") or ""), "program": str(r.get("program") or "")}
                   for r in rules
                   if str(r.get("enabled")).lower() == "true"
                   and str(r.get("direction") or "Inbound").lower() == "inbound"
                   and str(r.get("action")).lower() == "block"
                   and _rule_program(r) in ours]
    # Rules Windows creates when someone clicks Allow on its own firewall question for
    # this program: every port, any address, outside group PhoneCam. Setup replaces them
    # with PhoneCam's narrow rule, but only for PhoneCam.exe: Python's rules belong to
    # every Python program, so they are never touched.
    wide_rules = [{"name": str(r.get("name") or ""), "program": str(r.get("program") or "")}
                  for r in rules
                  if runtime.is_frozen()
                  and str(r.get("enabled")).lower() == "true"
                  and str(r.get("direction") or "Inbound").lower() == "inbound"
                  and str(r.get("action")).lower() == "allow"
                  and str(r.get("group") or "").lower() != FIREWALL_GROUP.lower()
                  and _rule_program(r) in ours]
    group_rules = sum(1 for r in rules if str(r.get("group") or "").lower() == FIREWALL_GROUP.lower())
    lenient = evaluate_firewall(data, port, ours)
    status = setup_unknown()
    status.update({"known": True, "firewall_ok": firewall_ok,
                   "phone_can_connect": bool(lenient["ok"]) and not block_rules,
                   "block_rules": block_rules, "wide_rules": wide_rules,
                   "shields_up": bool(lenient.get("shields_up")),
                   "group_rules": group_rules,
                   "programs": programs, "message": lenient["message"]})
    return status


def read_camera_names() -> tuple[str | None, str | None]:
    """The OBS virtual camera's display name in the 64-bit and 32-bit registry views
    (None where it isn't registered). Read-only."""
    if not IS_WINDOWS:
        return None, None
    try:
        import winreg
    except ImportError:  # pragma: no cover
        return None, None
    names: list[str | None] = []
    for view in (getattr(winreg, "KEY_WOW64_64KEY", 0), getattr(winreg, "KEY_WOW64_32KEY", 0)):
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, "SOFTWARE\\Classes\\" + OBS_CAMERA_INSTANCE,
                                0, winreg.KEY_READ | view) as key:
                value, _kind = winreg.QueryValueEx(key, "FriendlyName")
                names.append(str(value) if value else None)
        except OSError:
            names.append(None)
    return names[0], names[1]


def current_camera_name() -> str | None:
    """What video apps call the virtual camera, or None if it isn't registered."""
    name64, name32 = read_camera_names()
    return name64 or name32


def _check_setup(port: int, max_age: float | None = None) -> dict:
    status = evaluate_setup(scan_firewall(max_age), port)
    try:
        name = current_camera_name()
    except Exception:
        name = None
    try:
        shortcuts = {key: path.is_file() for key, path in shortcut_paths().items()}
    except Exception:
        shortcuts = {"start_menu": False, "desktop": False, "startup": False}
    status.update({"camera_name": name, "camera_installed": name is not None,
                   "shortcuts": shortcuts})
    if _fake_setup_done:
        status.update({"known": True, "firewall_ok": True, "phone_can_connect": True,
                       "block_rules": [], "fake": True,
                       "message": "Pretend setup (PHONECAM_FAKE_ELEVATION): treated as allowed."})
        if _fake_camera_renamed and name is not None:
            status["camera_name"] = PHONECAM_CAMERA_NAME
    return status


def _setup_worker(port: int) -> None:
    try:
        status = _check_setup(port)
    except Exception:
        log.exception("Setup check failed")
        status = setup_unknown("PhoneCam couldn't check its setup.")
    with _setup_lock:
        _setup_cache[port] = (time.monotonic(), status)
        _setup_running.discard(port)


def setup_status(port: int) -> dict:
    """Is PhoneCam set up on this laptop? Never blocks (like firewall_status).

    Returns ``{"known", "firewall_ok", "phone_can_connect", "block_rules": [{"name",
    "program"}], "group_rules", "camera_name", "camera_installed", "shortcuts":
    {"start_menu", "desktop", "startup"}, "programs", "message", "fake"}``; the check
    runs in a background thread and is cached for two minutes.
    """
    if not IS_WINDOWS:
        return setup_unknown("Setup is only available on Windows.")
    with _setup_lock:
        cached = _setup_cache.get(port)
        fresh = cached is not None and time.monotonic() - cached[0] < _SETUP_TTL
        if not fresh and port not in _setup_running:
            _setup_running.add(port)
            try:
                threading.Thread(target=_setup_worker, args=(port,), name="setup-check",
                                 daemon=True).start()
            except RuntimeError:
                _setup_running.discard(port)
        if cached is not None:
            return dict(cached[1])
    return setup_unknown()


def setup_status_sync(port: int, timeout: float = 20.0, fresh: bool = False) -> dict:
    """Blocking variant for startup (and after setup): waits up to ``timeout`` seconds,
    then returns an unknown status (``known`` False) if the check isn't done."""
    if not IS_WINDOWS:
        return setup_unknown("Setup is only available on Windows.")
    box: dict[str, dict] = {}

    def work() -> None:
        try:
            box["status"] = _check_setup(port, 0 if fresh else None)
        except Exception:
            log.exception("Setup check failed")
            box["status"] = setup_unknown("PhoneCam couldn't check its setup.")

    thread = threading.Thread(target=work, name="setup-check-sync", daemon=True)
    thread.start()
    thread.join(max(0.0, timeout))
    status = box.get("status")
    if status is None:
        log.warning("The setup check took longer than %.0f s", timeout)
        return setup_unknown("PhoneCam couldn't check Windows Firewall in time.")
    with _setup_lock:
        _setup_cache[port] = (time.monotonic(), status)
    with _fw_lock:
        if status.get("known") and not status.get("fake"):
            _fw_cache[port] = (time.monotonic(), {"ok": status["phone_can_connect"],
                                                  "message": status["message"]})
    return dict(status)


def invalidate_status() -> None:
    """Forget cached firewall / setup results (after PhoneCam changed something)."""
    _scan_cache.clear()
    with _fw_lock:
        _fw_cache.clear()
    with _setup_lock:
        _setup_cache.clear()


# --------------------------------------------------------------------------- windows

def find_edge() -> str | None:
    """Path of msedge.exe, or None."""
    candidates: list[Path] = []
    for env in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA"):
        base = os.environ.get(env)
        if base:
            candidates.append(Path(base) / "Microsoft" / "Edge" / "Application" / "msedge.exe")
    if IS_WINDOWS:
        try:
            import winreg
            for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
                try:
                    with winreg.OpenKey(hive, r"SOFTWARE\Microsoft\Windows\CurrentVersion"
                                              r"\App Paths\msedge.exe") as key:
                        value, _ = winreg.QueryValueEx(key, "")
                        if value:
                            candidates.append(Path(str(value).strip('"')))
                except OSError:
                    continue
        except ImportError:  # pragma: no cover
            pass
    for path in candidates:
        try:
            if path.is_file():
                return str(path)
        except OSError:
            continue
    return None


def panel_browser_profile() -> Path:
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    return Path(base) / APP_NAME / "panel-browser"


def open_app_window(url: str) -> None:
    """Open the control panel in a chrome-less Edge window (own profile); else the browser."""
    try:
        edge = find_edge()
        if edge:
            args = [edge, f"--app={url}", f"--user-data-dir={panel_browser_profile()}",
                    "--window-size=1040,780", "--no-first-run", "--no-default-browser-check"]
            subprocess.Popen(args, close_fds=True, stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             env=runtime.child_env())
            return
    except Exception as exc:
        log.warning("Could not start Edge for the control panel: %s", exc)
    try:
        webbrowser.open(url)
    except Exception as exc:
        log.warning("Could not open the control panel in a browser: %s", exc)


def _message_box_w(title: str, text: str, flags: int) -> int:
    import ctypes
    return int(ctypes.WinDLL("user32", use_last_error=True).MessageBoxW(
        None, str(text), str(title), flags | MB_SETFOREGROUND | MB_TOPMOST))


_dialog_lock = threading.Lock()
_dialog_questions = 0          # questions answered from PHONECAM_TEST_DIALOGS so far


def scripted_dialogs() -> bool:
    """True when message boxes must not be shown (automated tests of PhoneCam.exe)."""
    return TEST_DIALOGS_ENV in os.environ or fake_elevation_mode() is not None


def _scripted_dialog(kind: str, title: str, text: str, choices: tuple[str, ...] = ()) -> str:
    """Answer a box without showing it and log it to <data dir>\\dialogs.log."""
    global _dialog_questions
    with _dialog_lock:
        answer = ""
        if choices:
            given = [a.strip().lower() for a in os.environ.get(TEST_DIALOGS_ENV, "").split(",")
                     if a.strip()]
            index = _dialog_questions
            _dialog_questions += 1
            answer = given[index] if index < len(given) and given[index] in choices else choices[0]
        log.info("Dialog (%s, not shown: test mode) answered %r: %s", kind, answer or "-",
                 " ".join(str(text).split())[:300])
        try:
            with open(data_dir() / "dialogs.log", "a", encoding="utf-8") as fh:
                fh.write(json.dumps({"kind": kind, "answer": answer, "title": str(title),
                                     "text": str(text)}) + "\n")
        except OSError:
            pass
        return answer


def message_box(title: str, text: str, error: bool = False) -> None:
    """Show a simple modal message (blocks until closed; call from a worker thread)."""
    if scripted_dialogs():
        _scripted_dialog("error" if error else "message", title, text)
        return
    if not IS_WINDOWS:
        log.info("%s: %s", title, text)
        return
    try:
        _message_box_w(title, text, MB_OK | (MB_ICONWARNING if error else MB_ICONINFORMATION))
    except Exception as exc:
        log.warning("Could not show a message box: %s", exc)


def ask_ok_cancel(title: str, text: str) -> bool:
    """OK/Cancel box (blocks; call from a worker thread). True for OK, and when no
    box can be shown (the UAC prompt that follows still asks the user)."""
    if scripted_dialogs():
        return _scripted_dialog("ok_cancel", title, text, ("ok", "cancel")) == "ok"
    if not IS_WINDOWS:
        return True
    try:
        return _message_box_w(title, text, MB_OKCANCEL | MB_ICONINFORMATION) == IDOK
    except Exception as exc:
        log.warning("Could not show a message box: %s", exc)
        return True


def ask_yes_no(title: str, text: str, default_no: bool = False) -> bool:
    """Yes/No box (blocks; call from a worker thread). ``default_no`` makes No the
    default button. When no box can be shown: the default answer."""
    if scripted_dialogs():
        choices = ("no", "yes") if default_no else ("yes", "no")
        return _scripted_dialog("yes_no", title, text, choices) == "yes"
    if not IS_WINDOWS:
        return not default_no
    try:
        flags = MB_YESNO | MB_ICONQUESTION | (MB_DEFBUTTON2 if default_no else 0)
        return _message_box_w(title, text, flags) == IDYES
    except Exception as exc:
        log.warning("Could not show a message box: %s", exc)
        return not default_no


def ask_yes_no_cancel(title: str, text: str) -> str:
    """Yes/No/Cancel box (blocks; call from a worker thread): "yes", "no" or
    "cancel". "no" when no box can be shown."""
    if scripted_dialogs():
        return _scripted_dialog("yes_no_cancel", title, text, ("yes", "no", "cancel"))
    if not IS_WINDOWS:
        return "no"
    try:
        answer = _message_box_w(title, text, MB_YESNOCANCEL | MB_ICONQUESTION)
    except Exception as exc:
        log.warning("Could not show a message box: %s", exc)
        return "no"
    return {IDYES: "yes", IDNO: "no"}.get(answer, "cancel")


def is_elevated() -> bool:
    """True when this process runs with an administrator token (elevated)."""
    if not IS_WINDOWS:
        return False
    try:
        import ctypes
        return bool(ctypes.WinDLL("shell32").IsUserAnAdmin())
    except Exception:
        return False


# --------------------------------------------------------------------------- single instance

def _kernel32():
    """kernel32 with the prototypes we use (64-bit handles must not be truncated)."""
    import ctypes
    from ctypes import wintypes
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexExW.restype = wintypes.HANDLE
    kernel32.CreateMutexExW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR, wintypes.DWORD,
                                        wintypes.DWORD]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    return kernel32


class InstanceLock:
    """Holds the named mutex for as long as this object (or the process) lives."""

    def __init__(self, handle: int | None) -> None:
        self._handle = handle

    def release(self) -> None:
        handle, self._handle = self._handle, None
        if handle and IS_WINDOWS:
            try:
                _kernel32().CloseHandle(handle)
            except Exception:
                pass

    def __del__(self) -> None:  # pragma: no cover - best effort
        self.release()


def acquire_single_instance(name: str = "Local\\PhoneCam.SingleInstance") -> object | None:
    """Return a lock object, or None if another PhoneCam already holds ``name``.

    CreateMutexExW asks only for SYNCHRONIZE access, so opening a mutex created by
    an elevated PhoneCam (whose default DACL gives a normal process no
    MUTEX_ALL_ACCESS) still reports "already exists". "Access denied" also means
    another PhoneCam holds it. If the mutex can't be created for any other
    reason, PhoneCam runs anyway (a lock without a handle is returned).
    """
    if not IS_WINDOWS:
        return InstanceLock(None)
    try:
        import ctypes
        kernel32 = _kernel32()
        handle = kernel32.CreateMutexExW(None, name, 0, SYNCHRONIZE)
        error = ctypes.get_last_error()
        if not handle:
            if error == ERROR_ACCESS_DENIED:
                log.info("Another PhoneCam (running as administrator) holds the instance lock")
                return None
            log.warning("CreateMutexExW failed (error %s); not enforcing a single instance", error)
            return InstanceLock(None)
        if error == ERROR_ALREADY_EXISTS:
            kernel32.CloseHandle(handle)
            return None
        return InstanceLock(handle)
    except Exception as exc:
        log.warning("Single-instance check failed: %s", exc)
        return InstanceLock(None)


# --------------------------------------------------------------------------- elevation (hash-pinned)

# PowerShell ends a single-quoted string at ' and also at the curly single quotes.
_PS_QUOTES = "'\u2018\u2019\u201a\u201b"


def ps_literal(value: str) -> str:
    """A single-quoted PowerShell string literal for ``value`` (every quote doubled,
    so the value can never end the string early)."""
    return "'" + "".join(ch * 2 if ch in _PS_QUOTES else ch for ch in str(value)) + "'"


def fake_elevation_mode() -> str | None:
    """PHONECAM_FAKE_ELEVATION: None (normal), "decline", "ok" or "plan".

    Any other non-empty value counts as "decline": a typo must never lead to a real
    UAC prompt during an automated test.
    """
    raw = os.environ.get(FAKE_ELEVATION_ENV)
    if raw is None or not raw.strip():
        return None
    value = raw.strip().lower()
    if value in ("decline", "ok", "plan"):
        return value
    log.warning("Unknown %s value %r; treating it as 'decline'", FAKE_ELEVATION_ENV, raw)
    return "decline"


def _next_numbered(prefix: str, suffix: str) -> Path:
    folder = data_dir()
    n = 1
    while (folder / f"{prefix}-{n}{suffix}").exists():
        n += 1
    return folder / f"{prefix}-{n}{suffix}"


def build_elevation_stub(script_path: str, sha256_hex: str) -> str:
    """The short command the elevated PowerShell runs (it is part of what the user
    approves). It pins PSModulePath first (string concatenation: Join-Path itself
    would load a module), checks the script file's SHA-256 (exit 97 if it changed
    while the UAC prompt waited) and then runs exactly the bytes it checked. Same
    design as setup.ps1's New-ElevationStub."""
    if not re.fullmatch(r"[0-9A-Fa-f]{64}", sha256_hex or ""):
        raise ValueError("not a SHA-256 hex digest")
    return ("$env:PSModulePath=$PSHOME+'\\Modules';"
            f"$b=[IO.File]::ReadAllBytes({ps_literal(script_path)});"
            "$s=[Security.Cryptography.SHA256]::Create();"
            "$h=[BitConverter]::ToString($s.ComputeHash($b)).Replace('-','');"
            f"if($h -ne '{sha256_hex.upper()}'){{exit {EXIT_TAMPERED}}};"
            "& ([ScriptBlock]::Create([Text.Encoding]::UTF8.GetString($b).TrimStart([char]0xFEFF)))")


def elevated_file_parameters(script_path: str, data: bytes) -> str:
    """powershell.exe parameters that run the script file through the hash-pinning
    stub (all ASCII; well under ShellExecuteEx's ~2 KB limit for normal paths)."""
    stub = build_elevation_stub(script_path, hashlib.sha256(data).hexdigest())
    return ("-NoProfile -NonInteractive -ExecutionPolicy Bypass -WindowStyle Hidden "
            "-EncodedCommand " + encode_ps(stub))


def _start_process_runas_script(parameters: str) -> str:
    """Fallback when ShellExecuteExW can't be called: Start-Process -Verb RunAs."""
    return (
        "try {\n"
        f"    $p = Start-Process -FilePath {ps_literal(powershell_exe())} "
        f"-ArgumentList {ps_literal(parameters)} -Verb RunAs -Wait -PassThru "
        "-WindowStyle Hidden -ErrorAction Stop\n"
        "} catch {\n"
        f"    exit {ERROR_CANCELLED}\n"
        "}\n"
        "exit $p.ExitCode\n"
    )


def run_elevated_script(script: str, *, success_code: int,
                        confirm_text: str | None = None) -> tuple[str, int | None]:
    """Run ``script`` once with administrator rights: ONE UAC prompt. Blocks.

    The script is written to a fresh folder in %TEMP% and run through the
    hash-pinning stub with ShellExecuteExW("runas") owned by the foreground window;
    with ``confirm_text`` PhoneCam first shows its own OK/Cancel box, which gives it
    the foreground so the UAC prompt appears in front (the RT-2 fix). Results come
    back only through the exit code.

    Returns ("ok", exit code), ("declined", None) for Cancel in PhoneCam's own box,
    ("cancelled", None) for No at the UAC prompt, ("timeout", None),
    ("tampered", 97) or ("error", code or None).

    PHONECAM_FAKE_ELEVATION never elevates: "decline" returns ("cancelled", None);
    "ok" returns ("ok", success_code); "plan" also writes the script to
    <data dir>\\admin-plan-<n>.ps1 (UTF-8 with BOM, so PowerShell 5.1 reads it right).
    """
    fake = fake_elevation_mode()
    if fake is not None:
        if fake == "decline":
            log.info("Pretend elevation (%s=decline): the permission prompt was cancelled",
                     FAKE_ELEVATION_ENV)
            return "cancelled", None
        if fake == "plan":
            path = _next_numbered("admin-plan", ".ps1")
            try:
                path.write_bytes(b"\xef\xbb\xbf" + script.encode("utf-8"))
                log.info("Pretend elevation (plan): wrote %s", path.name)
            except OSError as exc:
                log.warning("Could not write %s: %s", path, exc)
        else:
            log.info("Pretend elevation (%s=ok): nothing was changed", FAKE_ELEVATION_ENV)
        return "ok", success_code
    if not IS_WINDOWS:
        return "error", None
    if "'" in powershell_exe():   # can't happen for C:\Windows, but never build bad scripts
        return "error", None
    if confirm_text is not None and not ask_ok_cancel(APP_NAME, confirm_text):
        return "declined", None
    try:
        folder = Path(tempfile.mkdtemp(prefix="PhoneCam-admin-"))
    except OSError as exc:
        log.warning("Could not create a temporary folder: %s", exc)
        return "error", None
    try:
        path = folder / "phonecam-admin.ps1"
        data = script.encode("utf-8")
        path.write_bytes(data)
        params = elevated_file_parameters(str(path), data)
        if len(params) > MAX_ELEVATED_PARAMETERS:
            log.warning("The elevated command line is too long (%d characters)", len(params))
            return "error", None
        err = ""
        try:
            status, value = _shell_execute_and_wait(powershell_exe(), params, "runas",
                                                    ELEVATED_WAIT_S, _foreground_window())
        except ElevationUnavailable as exc:
            log.warning("ShellExecuteExW unavailable (%s); using Start-Process instead", exc)
            result = run_powershell(_start_process_runas_script(params), timeout=300.0)
            if result is None:
                status, value = "timeout", None
            else:
                value, _out, err = result
                status = "ok"
        if status == "ok" and value == ERROR_CANCELLED:
            log.info("Administrator step cancelled at the UAC prompt %s", err.strip()[:200])
            return "cancelled", None
        if status == "ok" and value == EXIT_TAMPERED:
            log.warning("The administrator script changed while Windows asked for permission")
            return "tampered", value
        return status, value
    finally:
        shutil.rmtree(folder, ignore_errors=True)


# --------------------------------------------------------------------------- admin scripts

_ADMIN_PRELUDE = r"""$env:PSModulePath = $PSHOME + '\Modules'
$ErrorActionPreference = 'Stop'
Import-Module ($PSHOME + '\Modules\Microsoft.PowerShell.Management\Microsoft.PowerShell.Management.psd1')
Import-Module ($PSHOME + '\Modules\NetSecurity\NetSecurity.psd1')
"""

_CAMERA_KEYS_PS = r"""$Instance = 'CLSID\{860BB310-5D01-11d0-BD3B-00A0C911CE86}\Instance\{A3FCE0F5-3493-419F-958A-ABA1250EC20B}'
# 64-bit view (what 64-bit apps see) and the 32-bit view (WOW6432Node) for 32-bit apps.
$CameraKeys = @(
    ('Registry::HKEY_LOCAL_MACHINE\SOFTWARE\Classes\' + $Instance),
    ('Registry::HKEY_LOCAL_MACHINE\SOFTWARE\WOW6432Node\Classes\' + $Instance)
)
"""

_SETUP_ADMIN_TEMPLATE = (
    "# PhoneCam setup - administrator step, run once by PhoneCam's \"Finish setup\".\n"
    "# The command Windows runs pins this script's SHA-256, so a changed copy never runs.\n"
    "# First: only Windows' own PowerShell modules, loaded by full path.\n"
    + _ADMIN_PRELUDE + r"""$Port = __PORT__
$Programs = @(__PROGRAMS__)
$RemoveBlockRules = __REMOVE_BLOCKS__
$CameraName = __CAMERA_NAME__
""" + _CAMERA_KEYS_PS + r"""$Targets = @($Programs | ForEach-Object { $_.ToLowerInvariant() })
$firewallOk = $false; $cameraOk = $true; $cameraKeys = 0
$blocksRemoved = 0; $blocksFailed = 0; $oldRemoved = 0

function Get-RuleProgram($Rule) {
    $filter = $Rule | Get-NetFirewallApplicationFilter
    return [Environment]::ExpandEnvironmentVariables([string]$filter.Program)
}

# a. Replace PhoneCam's own rules for these programs (and rules of PhoneCam copies that
#    no longer exist): inbound TCP on one port, only from the local subnet.
try {
    foreach ($rule in @(Get-NetFirewallRule -Group 'PhoneCam' -ErrorAction SilentlyContinue)) {
        $program = Get-RuleProgram $rule
        $gone = ($program -ne '') -and ($program -ne 'Any') -and -not (Test-Path -LiteralPath $program)
        if (($Targets -contains $program.ToLowerInvariant()) -or $gone) {
            $rule | Remove-NetFirewallRule
            $oldRemoved++
        }
    }
    foreach ($program in $Programs) {
        $name = 'PhoneCam - phone camera link (' + [System.IO.Path]::GetFileName($program) + ')'
        $null = New-NetFirewallRule -DisplayName $name -Group 'PhoneCam' `
            -Description 'Lets your phone, on the same local network (for example its Wi-Fi hotspot), send its camera picture to PhoneCam. Added by PhoneCam setup; removed when PhoneCam is uninstalled.' `
            -Direction Inbound -Action Allow -Protocol TCP -LocalPort $Port -RemoteAddress LocalSubnet `
            -Profile Any -Program $program -Enabled True
    }
    $firewallOk = $true
} catch { }

# b. Every other inbound rule for exactly these programs (PhoneCam.exe only, never
#    Python's). Windows creates them when someone answers its own firewall question for
#    PhoneCam: Cancel makes Block rules, which win over Allow rules; Allow makes rules
#    for every port from any address. PhoneCam's narrow rules from step a replace them.
if ($RemoveBlockRules) {
    foreach ($filter in @(Get-NetFirewallApplicationFilter -ErrorAction SilentlyContinue)) {
        try {
            $program = [Environment]::ExpandEnvironmentVariables([string]$filter.Program)
            if (-not ($Targets -contains $program.ToLowerInvariant())) { continue }
            foreach ($rule in @($filter | Get-NetFirewallRule -ErrorAction SilentlyContinue)) {
                if (([string]$rule.Direction -ne 'Inbound') -or ([string]$rule.Group -eq 'PhoneCam')) { continue }
                $rule | Remove-NetFirewallRule
                $blocksRemoved++
            }
        } catch {
            $blocksFailed++
        }
    }
}

# c. The name video apps show for the OBS virtual camera ('' = leave it alone).
if ($CameraName -ne '') {
    try {
        foreach ($key in $CameraKeys) {
            if (Test-Path -LiteralPath $key) {
                $null = New-ItemProperty -LiteralPath $key -Name 'FriendlyName' -Value $CameraName -PropertyType String -Force
                $cameraKeys++
            }
        }
    } catch {
        $cameraOk = $false
    }
}

# The result travels back only as the exit code: marker bit 28, bit 0 firewall ok,
# bit 1 camera ok, bits 2-3 camera keys updated, bits 4-11 other rules for PhoneCam.exe
# removed (Block or wide Allow), bits 12-15 rules that could not be removed, bits 16-23
# old PhoneCam rules replaced.
$code = 0x10000000
if ($firewallOk) { $code = $code -bor 1 }
if ($cameraOk) { $code = $code -bor 2 }
$code = $code -bor ([Math]::Min($cameraKeys, 3) -shl 2)
$code = $code -bor ([Math]::Min($blocksRemoved, 255) -shl 4)
$code = $code -bor ([Math]::Min($blocksFailed, 15) -shl 12)
$code = $code -bor ([Math]::Min($oldRemoved, 255) -shl 16)
exit $code
""")

_UNINSTALL_ADMIN_TEMPLATE = (
    "# PhoneCam uninstall - administrator step, run once by \"PhoneCam --uninstall\".\n"
    "# The command Windows runs pins this script's SHA-256, so a changed copy never runs.\n"
    "# First: only Windows' own PowerShell modules, loaded by full path.\n"
    + _ADMIN_PRELUDE + r"""__PNP_IMPORT__$CameraName = __CAMERA_NAME__
$CameraIds = @(__CAMERA_IDS__)
$Programs = @(__PROGRAMS__)
""" + _CAMERA_KEYS_PS + r"""$firewallOk = $true; $rulesRemoved = 0; $cameraOk = $true; $cameraKeys = 0; $enableFailed = 0
$Targets = @($Programs | ForEach-Object { $_.ToLowerInvariant() })

# a. All of PhoneCam's firewall rules (group PhoneCam).
try {
    $rules = @(Get-NetFirewallRule -Group 'PhoneCam' -ErrorAction SilentlyContinue)
    if ($rules.Count -gt 0) { $rules | Remove-NetFirewallRule }
    $rulesRemoved = $rules.Count
} catch {
    $firewallOk = $false
}

# a2. Inbound rules Windows made for exactly PhoneCam.exe (its own firewall question).
#     Empty for a PhoneCam run from source: Python's rules are never touched.
if ($Targets.Count -gt 0) {
    foreach ($filter in @(Get-NetFirewallApplicationFilter -ErrorAction SilentlyContinue)) {
        try {
            $program = [Environment]::ExpandEnvironmentVariables([string]$filter.Program)
            if (-not ($Targets -contains $program.ToLowerInvariant())) { continue }
            foreach ($rule in @($filter | Get-NetFirewallRule -ErrorAction SilentlyContinue)) {
                if ([string]$rule.Direction -ne 'Inbound') { continue }
                $rule | Remove-NetFirewallRule
                $rulesRemoved++
            }
        } catch {
            $firewallOk = $false
        }
    }
}

# b. The virtual camera's original display name ('' = leave it alone).
if ($CameraName -ne '') {
    try {
        foreach ($key in $CameraKeys) {
            if (Test-Path -LiteralPath $key) {
                $null = New-ItemProperty -LiteralPath $key -Name 'FriendlyName' -Value $CameraName -PropertyType String -Force
                $cameraKeys++
            }
        }
    } catch {
        $cameraOk = $false
    }
}

# c. Built-in cameras to turn back on ("make the phone my default camera").
foreach ($id in $CameraIds) {
    try {
        Enable-PnpDevice -InstanceId $id -Confirm:$false -ErrorAction Stop
    } catch {
        $enableFailed++
    }
}

# The result travels back only as the exit code: marker bit 28, bit 0 firewall ok,
# bit 1 camera name ok, bits 2-3 camera keys updated, bits 4-11 PhoneCam rules removed,
# bits 12-19 cameras that could not be turned on.
$code = 0x10000000
if ($firewallOk) { $code = $code -bor 1 }
if ($cameraOk) { $code = $code -bor 2 }
$code = $code -bor ([Math]::Min($cameraKeys, 3) -shl 2)
$code = $code -bor ([Math]::Min($rulesRemoved, 255) -shl 4)
$code = $code -bor ([Math]::Min($enableFailed, 255) -shl 12)
exit $code
""")

_PNP_IMPORT = "Import-Module ($PSHOME + '\\Modules\\PnpDevice\\PnpDevice.psd1')\n"

_SAFE_TEXT = re.compile(r"^[^\x00-\x1f\x7f]{1,260}$")


def _fill(template: str, values: dict[str, str]) -> str:
    """Replace every __NAME__ placeholder in one pass, so a value can never be
    mistaken for another placeholder."""
    return re.sub(r"__([A-Z_]+)__", lambda m: values[m.group(1)], template)


def safe_camera_name(name: Any) -> str:
    """``name`` if it is a sensible display name, else "" (never embed odd text)."""
    if isinstance(name, str) and name == name.strip() and len(name) <= 128 and \
            _SAFE_TEXT.match(name):
        return name
    return ""


def build_setup_admin_script(port: int, programs: list[str], *, remove_block_rules: bool,
                             camera_name: str = "") -> str:
    """The elevated setup script. Paths are embedded only as single-quoted literals
    (quotes doubled), the port as an int; no value comes from the user."""
    port = int(port)
    if not 1 <= port <= 65535:
        raise ValueError("bad port")
    if not programs or any(not isinstance(p, str) or not _SAFE_TEXT.match(p) for p in programs):
        raise ValueError("bad program path")
    if camera_name and safe_camera_name(camera_name) != camera_name:
        raise ValueError("bad camera name")
    return _fill(_SETUP_ADMIN_TEMPLATE, {
        "PORT": str(port),
        "PROGRAMS": ", ".join(ps_literal(p) for p in programs),
        "REMOVE_BLOCKS": "$true" if remove_block_rules else "$false",
        "CAMERA_NAME": ps_literal(camera_name),
    })


def decode_setup_exit_code(code: int | None) -> dict | None:
    """The setup administrator step's results, or None if it didn't finish."""
    if code is None or (int(code) & 0xF0000000) != ADMIN_MARKER:
        return None
    code = int(code)
    return {"firewall_ok": bool(code & 1), "camera_ok": bool(code & 2),
            "camera_keys": (code >> 2) & 3, "blocks_removed": (code >> 4) & 255,
            "blocks_failed": (code >> 12) & 15, "old_removed": (code >> 16) & 255}


_DEVICE_ID = re.compile(r"^[A-Za-z0-9\\&_.#{}\- ]{1,200}$")


def build_uninstall_admin_script(camera_name: str = "", camera_ids: list[str] | None = None,
                                 programs: list[str] | None = None) -> str:
    """The elevated uninstall script (firewall rules, camera name, built-in cameras).
    ``programs``: PhoneCam.exe paths whose other inbound rules (made by Windows' own
    firewall question) are removed too; empty from source."""
    ids = [str(i) for i in (camera_ids or [])]
    if any(not _DEVICE_ID.match(i) for i in ids):
        raise ValueError("bad device id")
    if camera_name and safe_camera_name(camera_name) != camera_name:
        raise ValueError("bad camera name")
    progs = list(programs or [])
    if any(not isinstance(p, str) or not _SAFE_TEXT.match(p) for p in progs):
        raise ValueError("bad program path")
    return _fill(_UNINSTALL_ADMIN_TEMPLATE, {
        "PNP_IMPORT": _PNP_IMPORT if ids else "",
        "CAMERA_NAME": ps_literal(camera_name),
        "CAMERA_IDS": ", ".join(ps_literal(i) for i in ids),
        "PROGRAMS": ", ".join(ps_literal(p) for p in progs),
    })


def decode_uninstall_exit_code(code: int | None) -> dict | None:
    if code is None or (int(code) & 0xF0000000) != ADMIN_MARKER:
        return None
    code = int(code)
    return {"firewall_ok": bool(code & 1), "camera_ok": bool(code & 2),
            "camera_keys": (code >> 2) & 3, "rules_removed": (code >> 4) & 255,
            "cameras_failed": (code >> 12) & 255}


# --------------------------------------------------------------------------- shortcuts, Settings > Apps

CSIDL_PROGRAMS = 0x02
CSIDL_DESKTOPDIRECTORY = 0x10


def _shell_folder(csidl: int, fallback: Path) -> Path:
    """A shell folder (handles Desktop redirected to OneDrive), else ``fallback``."""
    if IS_WINDOWS:
        try:
            import ctypes
            from ctypes import wintypes
            shell32 = ctypes.WinDLL("shell32")
            shell32.SHGetFolderPathW.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.HANDLE,
                                                 wintypes.DWORD, wintypes.LPWSTR]
            shell32.SHGetFolderPathW.restype = ctypes.c_long
            buf = ctypes.create_unicode_buffer(1024)
            if shell32.SHGetFolderPathW(None, csidl, None, 0, buf) == 0 and buf.value:
                return Path(buf.value)
        except Exception as exc:
            log.debug("SHGetFolderPathW(%#x) failed: %s", csidl, exc)
    return fallback


def shortcut_paths() -> dict[str, Path]:
    """Where PhoneCam's shortcuts live: Start menu, desktop, Startup (sign-in)."""
    appdata = Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming")
    programs = _shell_folder(CSIDL_PROGRAMS, appdata / "Microsoft" / "Windows" / "Start Menu" / "Programs")
    desktop = _shell_folder(CSIDL_DESKTOPDIRECTORY, Path.home() / "Desktop")
    return {"start_menu": programs / SHORTCUT_NAME, "desktop": desktop / SHORTCUT_NAME,
            "startup": startup_shortcut_path()}


_REMOVE_SHORTCUTS_PS = r"""
$ErrorActionPreference = 'Stop'
$spec = ConvertFrom-Json (__SPEC__)
$shell = New-Object -ComObject WScript.Shell
$removed = @()
foreach ($p in @($spec.paths)) {
    if (-not $p -or -not (Test-Path -LiteralPath $p)) { continue }
    $ours = $false
    try {
        $link = $shell.CreateShortcut($p)
        $target = [string]$link.TargetPath
        $ours = ($link.Arguments -match 'PhoneCam\.pyw') -or
                ([System.IO.Path]::GetFileName($target) -ieq 'PhoneCam.exe') -or
                ($spec.exe -and ($target -ieq [string]$spec.exe))
    } catch { }
    if ($ours) {
        Remove-Item -LiteralPath $p -Force
        $removed += [string]$p
    }
}
ConvertTo-Json -Compress -InputObject @($removed)
"""


def remove_phonecam_shortcuts(links: list[Path]) -> tuple[list[str], bool]:
    """Delete these .lnk files if they really start PhoneCam (PhoneCam.exe, this very
    exe even if renamed, or PhoneCam.pyw): another program's shortcut with the same
    name is left alone. Returns (removed paths, ok)."""
    existing = [str(p) for p in links if Path(p).exists()]
    if not existing:
        return [], True
    spec = {"paths": existing, "exe": str(runtime.executable()) if runtime.is_frozen() else ""}
    script = _REMOVE_SHORTCUTS_PS.replace("__SPEC__", ps_b64_text(json.dumps(spec)))
    result = run_powershell(script, timeout=30.0)
    if result is None or result[0] != 0:
        if result is not None:
            log.warning("Removing shortcuts failed (exit %s): %s", result[0], result[2].strip()[:300])
        return [], False
    try:
        removed = json.loads(result[1].strip() or "[]")
    except ValueError:
        removed = []
    return [str(p) for p in _as_list(removed)], True


def uninstall_entry_values() -> dict[str, str | int]:
    """The Settings > Apps entry for PhoneCam.exe (str = REG_SZ, int = REG_DWORD)."""
    exe = runtime.executable()
    values: dict[str, str | int] = {
        "DisplayName": APP_NAME,
        "DisplayVersion": __version__,
        "Publisher": PUBLISHER,
        "DisplayIcon": str(exe),
        "InstallLocation": str(runtime.app_dir()),
        "UninstallString": f'"{exe}" --uninstall',
        "NoModify": 1,
        "NoRepair": 1,
    }
    try:
        values["EstimatedSize"] = max(1, exe.stat().st_size // 1024)
    except OSError:
        pass
    return values


def set_uninstall_entry(values: dict[str, str | int]) -> bool:
    """Write HKCU\\...\\Uninstall\\PhoneCam (per user: no administrator rights)."""
    if not IS_WINDOWS:
        return False
    try:
        import winreg
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, UNINSTALL_KEY, 0,
                                winreg.KEY_SET_VALUE) as key:
            for name, value in values.items():
                if isinstance(value, int):
                    winreg.SetValueEx(key, name, 0, winreg.REG_DWORD, int(value))
                else:
                    winreg.SetValueEx(key, name, 0, winreg.REG_SZ, str(value))
        return True
    except OSError as exc:
        log.warning("Could not register PhoneCam in Settings > Apps: %s", exc)
        return False


def remove_uninstall_entry() -> bool:
    if not IS_WINDOWS:
        return True
    try:
        import winreg
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, UNINSTALL_KEY)
        return True
    except FileNotFoundError:
        return True
    except OSError as exc:
        log.warning("Could not remove PhoneCam from Settings > Apps: %s", exc)
        return False


def stop_panel_browser() -> int:
    """Close PhoneCam's control-panel window (Edge with PhoneCam's own profile), which
    keeps files in the profile folder in use. Returns how many processes were asked."""
    marker = str(panel_browser_profile()).lower()
    try:
        import psutil
    except ImportError:
        return 0
    procs = []
    for proc in psutil.process_iter(["name", "cmdline"]):
        try:
            if str(proc.info.get("name") or "").lower() != "msedge.exe":
                continue
            if marker in " ".join(proc.info.get("cmdline") or []).lower():
                proc.terminate()
                procs.append(proc)
        except (psutil.Error, OSError):
            continue
    if procs:
        try:
            psutil.wait_procs(procs, timeout=3)
        except Exception:
            pass
    return len(procs)


def remove_folder(path: Path, attempts: int = 3, delay: float = 1.0) -> bool:
    """Delete a folder tree; files can stay locked for a moment, so retry."""
    path = Path(path)
    for attempt in range(max(1, attempts)):
        try:
            shutil.rmtree(path)
            return True
        except FileNotFoundError:
            return True
        except OSError as exc:
            log.warning("Could not delete %s (attempt %d): %s", path, attempt + 1, exc)
            if attempt + 1 < attempts:
                time.sleep(delay)
    return not path.exists()


class UserChanges:
    """The changes setup / uninstall make WITHOUT administrator rights.

    Normally they are made at once. With PHONECAM_FAKE_ELEVATION they are only
    recorded ("plan" writes them to <data dir>\\user-plan-<n>.json), so automated
    tests of PhoneCam.exe never touch the real Start menu, desktop or registry.
    """

    def __init__(self, purpose: str) -> None:
        self.purpose = purpose
        self.mode = fake_elevation_mode()
        self.actions: list[dict] = []

    @property
    def pretend(self) -> bool:
        return self.mode is not None

    def _record(self, action: str, **details: Any) -> None:
        self.actions.append({"action": action, **details})
        log.info("Pretend change (%s): %s %s", self.mode, action, details)

    def create_shortcut(self, link: Path, minimized: bool = False) -> bool:
        if self.pretend:
            target, args, style = runtime.launch_command(minimized=minimized)
            self._record("create_shortcut", path=str(link), target=target, arguments=args,
                         workdir=str(runtime.app_dir()), window_style=style)
            return True
        return create_shortcut(link, minimized=minimized)

    def remove_shortcuts(self, links: list[Path]) -> tuple[list[str], bool]:
        if self.pretend:
            for link in links:
                self._record("remove_shortcut_if_phonecam", path=str(link))
            return [], True
        return remove_phonecam_shortcuts(links)

    def set_uninstall_entry(self, values: dict[str, str | int]) -> bool:
        if self.pretend:
            self._record("set_registry_key", key="HKCU\\" + UNINSTALL_KEY, values=values)
            return True
        return set_uninstall_entry(values)

    def remove_uninstall_entry(self) -> bool:
        if self.pretend:
            self._record("delete_registry_key", key="HKCU\\" + UNINSTALL_KEY)
            return True
        return remove_uninstall_entry()

    def stop_panel_browser(self) -> int:
        if self.pretend:
            self._record("close_panel_window", profile=str(panel_browser_profile()))
            return 0
        return stop_panel_browser()

    def remove_folder(self, path: Path) -> bool:
        if self.pretend:
            self._record("delete_folder", path=str(path))
            return True
        return remove_folder(path)

    def finish(self) -> Path | None:
        """Write the plan file (plan mode only)."""
        if self.mode != "plan":
            return None
        path = _next_numbered("user-plan", ".json")
        try:
            path.write_text(json.dumps({"purpose": self.purpose, "actions": self.actions},
                                       indent=2), encoding="utf-8")
            log.info("Pretend changes written to %s", path.name)
        except OSError as exc:
            log.warning("Could not write %s: %s", path, exc)
        return path


# --------------------------------------------------------------------------- in-app setup

@dataclass
class SetupResult:
    ok: bool
    message: str
    cancelled: bool = False
    firewall_ok: bool = False
    camera_renamed: bool = False
    camera_original_name: str = ""     # save as cfg.camera_original_name when not ""
    shortcuts_ok: bool = True
    registered: bool = False
    admin_step: bool = False           # False: nothing needed administrator rights
    status: dict = field(default_factory=dict)     # setup_status after the change
    fake: bool = False


def _setup_confirm_text(rename: bool, risky: str = "") -> str:
    what = "a Windows Firewall rule that lets your phone connect"
    if rename:
        what += f', and the camera name "{PHONECAM_CAMERA_NAME}"'
    warning = ""
    if risky:
        warning = (f"Note: PhoneCam.exe is {risky}. Its shortcuts and firewall rule will point "
                   "here, so PhoneCam stops working if this folder is cleaned up or moved. To "
                   "move it first, click Cancel, quit PhoneCam and move the whole PhoneCam "
                   f"folder (for example to {runtime.suggested_folder()}).\n\n")
    return (warning + f"Windows will now ask for permission to finish setting up PhoneCam "
            f"({what}).\n\n" + UAC_PROMPT_HELP)


def run_setup(port: int, rename_camera: bool = True, desktop_shortcut: bool = True,
              saved_original_name: str = "", confirm: bool = True) -> SetupResult:
    """Everything setup.ps1 did that PhoneCam.exe still needs, with ONE UAC prompt.

    Administrator step (only if something needs it): PhoneCam's firewall rules for
    every listening program (port, TCP, LocalSubnet, all profiles; old PhoneCam rules
    for these programs replaced), Block rules for PhoneCam.exe removed (frozen only:
    from source, Python's Block rules are left alone and the user is sent to
    Setup.cmd), and optionally the camera name "Phone Camera (PhoneCam)". Then without
    administrator rights: Start menu shortcut, optional desktop shortcut (and the
    Startup one refreshed if present), and the Settings > Apps entry (frozen only).
    Blocks (call from a worker thread); never raises.
    """
    try:
        return _run_setup(port, bool(rename_camera), bool(desktop_shortcut),
                          str(saved_original_name or ""), confirm)
    except Exception:
        log.exception("Setup failed")
        return SetupResult(False, "Something went wrong while setting up PhoneCam. "
                                  "Please try again.")


def _run_setup(port: int, rename_camera: bool, desktop_shortcut: bool,
               saved_original_name: str, confirm: bool) -> SetupResult:
    global _fake_setup_done, _fake_camera_renamed
    frozen = runtime.is_frozen()
    fake = fake_elevation_mode()
    if not IS_WINDOWS and fake is None:
        return SetupResult(False, "Setup only works on Windows.")
    programs = runtime.listening_programs()
    # The firewall scan takes several seconds. A recent result that says setup is
    # needed is good enough here (the administrator step is safe to repeat); a result
    # that says all is well is checked again, so a needed step is never skipped.
    with _setup_lock:
        cached = _setup_cache.get(port)
    if (cached is not None and time.monotonic() - cached[0] < _SETUP_TTL
            and cached[1].get("known") and not cached[1].get("fake")
            and (not cached[1].get("firewall_ok") or cached[1].get("block_rules")
                 or cached[1].get("wide_rules"))):
        before = dict(cached[1])
    else:
        before = setup_status_sync(port, timeout=60.0, fresh=True)    # read-only

    name64, name32 = read_camera_names()
    names = [n for n in (name64, name32) if n is not None]
    current = names[0] if names else None
    original = safe_camera_name(saved_original_name)
    if not original or original == PHONECAM_CAMERA_NAME:
        original = (current if current and current != PHONECAM_CAMERA_NAME
                    and safe_camera_name(current) else DEFAULT_CAMERA_NAME)
    camera_to_set = PHONECAM_CAMERA_NAME if (
        rename_camera and any(n != PHONECAM_CAMERA_NAME for n in names)) else ""

    blocks_before = list(before.get("block_rules") or [])
    wide_before = list(before.get("wide_rules") or []) if frozen else []
    need_admin = (not before.get("known") or not before.get("firewall_ok")
                  or (frozen and bool(blocks_before or wide_before)) or bool(camera_to_set))
    bits = {"firewall_ok": bool(before.get("firewall_ok")), "camera_ok": True, "camera_keys": 0,
            "blocks_removed": 0, "blocks_failed": 0, "old_removed": 0}
    if need_admin:
        script = build_setup_admin_script(port, programs, remove_block_rules=frozen,
                                          camera_name=camera_to_set)
        keys = len(names) if camera_to_set else 0
        success = ADMIN_MARKER | 1 | 2 | (min(keys, 3) << 2) | \
            (min(len(blocks_before) + len(wide_before), 255) << 4 if frozen else 0)
        status, code = run_elevated_script(
            script, success_code=success,
            confirm_text=_setup_confirm_text(
                bool(camera_to_set), runtime.risky_location() if frozen else ""
            ) if confirm else None)
        if status == "declined":
            return SetupResult(False, CONFIRM_CANCELLED_MESSAGE, cancelled=True, status=before)
        if status == "cancelled":
            return SetupResult(False, UAC_CANCELLED_MESSAGE, cancelled=True, status=before)
        if status == "timeout":
            return SetupResult(False, "Windows took too long to answer, so PhoneCam can't tell "
                                      "whether setup finished. Please try again.", status=before)
        if status == "tampered":
            return SetupResult(False, "PhoneCam's setup step was changed while Windows was asking "
                                      "for permission, so it was not run. Please try again.",
                               status=before)
        decoded = decode_setup_exit_code(code) if status == "ok" else None
        if decoded is None:
            log.warning("Setup administrator step failed (%s, exit %s)", status, code)
            return SetupResult(False, "Something went wrong while setting up PhoneCam, so setup "
                                      "didn't finish. Please try again.", status=before)
        bits = decoded
        log.info("Setup administrator step done: %s", bits)
        if fake is not None:
            _fake_setup_done = True
            if camera_to_set and bits["camera_ok"]:
                _fake_camera_renamed = True
    invalidate_status()
    after = setup_status_sync(port, timeout=60.0, fresh=True)          # read-only re-check
    if after.get("known"):
        firewall_ok = bool(after.get("firewall_ok"))
        blocks_left = list(after.get("block_rules") or [])
        wide_left = list(after.get("wide_rules") or []) if frozen else []
        shields_up = bool(after.get("shields_up"))
    else:
        firewall_ok = bits["firewall_ok"]
        blocks_left = [] if frozen else blocks_before
        wide_left = []
        shields_up = False

    camera_renamed = False
    if camera_to_set:
        if fake is not None:
            camera_renamed = bits["camera_ok"]
        else:
            camera_renamed = current_camera_name() == PHONECAM_CAMERA_NAME
    keep_original = original if (camera_renamed or current == PHONECAM_CAMERA_NAME) else ""

    changes = UserChanges("setup")
    paths = shortcut_paths()
    failed: list[str] = []
    if not changes.create_shortcut(paths["start_menu"]):
        failed.append("the Start menu")
    desktop_ok = False
    if desktop_shortcut:
        desktop_ok = changes.create_shortcut(paths["desktop"])
        if not desktop_ok:
            failed.append("the desktop")
    try:
        startup_present = paths["startup"].is_file()
    except OSError:
        startup_present = False
    if startup_present and not changes.create_shortcut(paths["startup"], minimized=True):
        failed.append("your sign-in apps")
    registered = changes.set_uninstall_entry(uninstall_entry_values()) if frozen else False
    changes.finish()

    ok = firewall_ok and not blocks_left and not shields_up
    parts: list[str] = []
    if ok:
        parts.append(f"Setup is finished: your phone can now connect to PhoneCam (port {port}).")
    elif shields_up:
        # PhoneCam's rule is in place, but Windows ignores every allow rule in this mode.
        parts.append(str(after.get("message") or shields_up_message([])))
    elif not firewall_ok:
        parts.append("Windows Firewall didn't accept PhoneCam's rule, so your phone may not be able "
                     "to connect. Please try again; if it keeps failing, restart the laptop and try "
                     "once more.")
    if blocks_left and frozen:
        parts.append("Windows Firewall still has an old rule that blocks PhoneCam, so your phone "
                     "can't connect. Please try again.")
    elif blocks_left:
        parts.append("Windows Firewall also has old rules that block Python, and they win over "
                     "PhoneCam's rule. Double-click Setup.cmd in PhoneCam's source folder to turn "
                     "them off.")
    if bits["blocks_removed"]:
        parts.append(f"{bits['blocks_removed']} firewall rule(s) that Windows had made for PhoneCam "
                     "were replaced by PhoneCam's own, narrower rule.")
    if wide_left:
        parts.append("Windows Firewall still has a wider rule for PhoneCam that setup couldn't "
                     "remove: please click Finish setup again.")
    if camera_to_set:
        if camera_renamed:
            parts.append(f'Video apps now list the camera as "{PHONECAM_CAMERA_NAME}".')
        else:
            parts.append(f'PhoneCam couldn\'t rename the camera, so video apps still call it '
                         f'"{current or DEFAULT_CAMERA_NAME}".')
    elif rename_camera and not names:
        parts.append("The OBS virtual camera isn't installed yet, so it wasn't renamed.")
    if failed:
        parts.append("PhoneCam couldn't add its shortcut to " + " and ".join(failed) + ".")
    else:
        places = "the Start menu" + (" and the desktop" if desktop_ok else "")
        parts.append(f"PhoneCam is in {places}.")
    message = " ".join(parts)
    log.info("Setup %s: %s", "finished" if ok else "incomplete", message)
    return SetupResult(ok, message, firewall_ok=firewall_ok, camera_renamed=camera_renamed,
                       camera_original_name=keep_original, shortcuts_ok=not failed,
                       registered=registered, admin_step=need_admin, status=after,
                       fake=fake is not None)


def setup_needed(status: dict, cfg: Config | None) -> tuple[bool, str]:
    """Should the panel offer "Finish setup"? (needed, plain-English reason)."""
    if not status.get("known"):
        return False, ""
    label = runtime.program_label()
    frozen = runtime.is_frozen()
    if status.get("block_rules"):
        return True, (f"Windows Firewall has an old rule that blocks {label}, so your phone "
                      "can't connect.")
    if not status.get("firewall_ok"):
        if status.get("phone_can_connect"):
            if frozen:
                return True, ("PhoneCam's own Windows Firewall rule is missing. Your phone can "
                              "connect now through a wider rule Windows made; Finish setup "
                              "replaces it with PhoneCam's rule, which only opens PhoneCam's "
                              "port to devices on your local network.")
            return True, ("PhoneCam's own Windows Firewall rule is missing. Your phone can connect "
                          f"now through another rule for {label}; Finish setup adds PhoneCam's own.")
        return True, "Windows Firewall would block your phone until PhoneCam is set up."
    if frozen and status.get("wide_rules"):
        return True, ("Windows made its own, wider firewall rule for PhoneCam (every port, from "
                      "any network). Finish setup replaces it with PhoneCam's rule, which only "
                      "opens PhoneCam's port to devices on your local network.")
    if status.get("shields_up"):
        return True, str(status.get("message") or shields_up_message([]))
    if runtime.is_frozen() and cfg is not None:
        if cfg.setup_version < SETUP_VERSION:
            return True, "A few one-time steps are still needed."
        if cfg.setup_program and os.path.normcase(cfg.setup_program) != \
                os.path.normcase(runtime.program_identity()):
            return True, ("PhoneCam.exe was moved to a new folder, so its shortcuts and firewall "
                          "rule need updating.")
    # Setup renamed the camera (it kept the old name for uninstall), but it has another
    # name now: updating OBS Studio puts its own name back.
    name = status.get("camera_name")
    if cfg is not None and cfg.camera_original_name and name and name != PHONECAM_CAMERA_NAME:
        return True, (f'Video apps call the camera "{name}" again (updating OBS Studio does '
                      f'that). Finish setup names it "{PHONECAM_CAMERA_NAME}" again.')
    return False, ""


# --------------------------------------------------------------------------- uninstall

_PANEL_URL = re.compile(r"^http://127\.0\.0\.1:(\d{1,5})/\?k=[A-Za-z0-9_\-]+$")


def request_running_instance_quit(timeout: float = 3.0) -> bool:
    """Ask a running PhoneCam to quit through its loopback-only control panel
    (panel.url, then POST /api/quit), like setup.ps1's Request-PhoneCamQuit."""
    try:
        url = panel_url_path().read_text(encoding="utf-8").strip()
    except OSError:
        return False
    match = _PANEL_URL.match(url)
    if not match:
        return False
    port = int(match.group(1))
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        conn.request("GET", url.split(f":{port}", 1)[1])
        resp = conn.getresponse()
        resp.read()
        cookie = (resp.getheader("Set-Cookie") or "").split(";", 1)[0]
        if resp.status != 303 or not cookie:
            return False
        conn.request("POST", "/api/quit", body="{}",
                     headers={"Cookie": cookie, "X-PhoneCam": "1",
                              "Content-Type": "application/json"})
        resp = conn.getresponse()
        resp.read()
        return resp.status == 200
    except (OSError, http.client.HTTPException) as exc:
        log.info("Could not ask the running PhoneCam to quit: %s", exc)
        return False
    finally:
        conn.close()


def start_uninstaller(extra_args: list[str] | None = None) -> tuple[bool, str]:
    """The panel's "Uninstall PhoneCam..." button: start ``PhoneCam.exe --uninstall``
    as its own process (it asks the running PhoneCam to quit). ``extra_args`` are
    passed on after ``--uninstall``, which ignores them (a test copy started with
    ``--no-tray --port ... --host 127.0.0.1`` starts its uninstaller the same way)."""
    if not runtime.is_frozen():
        return False, ("This copy of PhoneCam runs from its source folder. To remove it, quit "
                       "PhoneCam and double-click Uninstall.cmd in PhoneCam's source folder.")
    try:
        # child_env(): a PhoneCam.exe started with this app's PyInstaller variables would
        # run from THIS app's temporary folder, which is deleted when this app quits
        # (and the uninstaller asks it to quit).
        args = [str(runtime.executable()), "--uninstall", *[str(a) for a in (extra_args or [])]]
        subprocess.Popen(args, cwd=str(runtime.app_dir()),
                         close_fds=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, env=runtime.child_env(),
                         creationflags=CREATE_NEW_PROCESS_GROUP | _no_window_flags())
    except (OSError, ValueError) as exc:
        log.warning("Could not start the uninstaller: %s", exc)
        return False, "PhoneCam couldn't start its uninstaller."
    log.info("Uninstaller started")
    return True, "PhoneCam's uninstaller has started. Answer its questions to remove PhoneCam."


def _uninstall_question() -> str:
    return ("Remove PhoneCam from this laptop?\n\n"
            "PhoneCam will:\n"
            "- close PhoneCam if it is running\n"
            "- remove its Windows Firewall rules\n"
            f'- give the virtual camera back its old name (if PhoneCam named it "{PHONECAM_CAMERA_NAME}")\n'
            "- turn your laptop's own camera back on (if PhoneCam turned it off)\n"
            "- remove PhoneCam from the Start menu, the desktop, your sign-in apps and "
            "Settings > Apps\n\n"
            "Windows will ask for permission once, for \"Windows PowerShell\" (Microsoft Windows), "
            "which PhoneCam uses for this step: click Yes. Afterwards you can choose whether to "
            "keep your paired phones.")


def removed_message() -> str:
    """The last uninstall message: what the user can delete now.

    The whole folder is named only when it holds nothing but PhoneCam's own items
    (PhoneCam.exe, README.md, the ``source`` folder); otherwise those items are named,
    so the user is never told to delete a folder with other things in it (the
    Desktop or Documents, say)."""
    if not runtime.is_frozen():
        return "PhoneCam has been removed. You can now delete the PhoneCam folder."
    folder = runtime.app_dir()
    exe_name = runtime.executable().name
    try:
        has_source = (folder / "source" / runtime.LAUNCHER_NAME).is_file()
        entries = {p.name.lower() for p in folder.iterdir()}
    except OSError:
        has_source, entries = False, {"?"}
    own = {exe_name.lower(), "readme.md", "source", "phonecam.exe"}
    if has_source and entries <= own:
        return f"PhoneCam has been removed. You can now delete the PhoneCam folder:\n{folder}"
    items = [exe_name]
    if "readme.md" in entries:
        items.append("README.md")
    if has_source:
        items.append("the source folder")
    listed = items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]
    return f"PhoneCam has been removed. You can now delete {listed} in:\n{folder}"


def _saved_setup_json_name() -> str:
    """original_camera_name recorded by setup.ps1 (source installs), if any."""
    try:
        data = json.loads((data_dir() / "setup.json").read_text(encoding="utf-8"))
        return safe_camera_name(data.get("original_camera_name")) if isinstance(data, dict) else ""
    except (OSError, ValueError):
        return ""


def run_uninstall(instance_running: Callable[[], bool] | None = None,
                  close_logs: Callable[[], None] | None = None,
                  quit_wait_s: float = 10.0) -> int:
    """``PhoneCam --uninstall``: remove PhoneCam from this laptop. Blocks; shows boxes.

    Order: confirm (Yes/No) → ONE elevated step (firewall rules, camera name,
    built-in cameras) → ask a running PhoneCam to quit → shortcuts, Settings > Apps
    entry, panel window profile → ask whether to delete the data folder → final
    message. If the UAC prompt is declined nothing else changes. Returns an exit code.
    """
    try:
        return _run_uninstall(instance_running, close_logs, quit_wait_s)
    except Exception as exc:
        log.exception("Uninstall failed")
        message_box(APP_NAME, f"PhoneCam couldn't finish uninstalling because of an unexpected "
                              f"error:\n\n{exc}", True)
        return 1


def _run_uninstall(instance_running: Callable[[], bool] | None,
                   close_logs: Callable[[], None] | None, quit_wait_s: float) -> int:
    global _fake_setup_done, _fake_camera_renamed
    fake = fake_elevation_mode()
    if not ask_yes_no(APP_NAME, _uninstall_question()):
        log.info("Uninstall cancelled; nothing changed")
        return 0
    cfg = load_config()

    # What needs administrator rights (all read-only checks).
    cameras = list_builtin_cameras(max_age=0)
    present = {c["instance_id"]: c for c in cameras if c.get("instance_id")}
    enable_ids = [i for i in cfg.disabled_cameras if i in present and present[i].get("disabled")]
    others = [c for c in cameras if c.get("disabled") and c["instance_id"] not in enable_ids]
    if others:
        names = ", ".join(str(c.get("name") or "Camera") for c in others)
        if ask_yes_no(APP_NAME, f"This built-in camera is turned off: {names}.\n\nTurn it back on "
                                "now? Choose No if you turned it off on purpose."):
            enable_ids += [c["instance_id"] for c in others]
    enable_ids = [i for i in enable_ids if _DEVICE_ID.match(i)]
    name64, name32 = read_camera_names()
    renamed = PHONECAM_CAMERA_NAME in (name64, name32)
    restore_name = ""
    if renamed:
        restore_name = (safe_camera_name(cfg.camera_original_name) or _saved_setup_json_name()
                        or DEFAULT_CAMERA_NAME)
        if restore_name == PHONECAM_CAMERA_NAME:
            restore_name = DEFAULT_CAMERA_NAME
    # PhoneCam.exe's own rules outside group PhoneCam (Windows' firewall question) go too;
    # from source the programs are Python's, whose rules belong to every Python program.
    exe_programs = runtime.listening_programs() if runtime.is_frozen() else []
    group_rules = count_group_rules(exe_programs)   # None = unknown: run the admin step anyway
    need_admin = fake is not None or group_rules != 0 or bool(restore_name) or bool(enable_ids)

    problems: list[str] = []
    enabled_ok: list[str] = []
    if need_admin:
        script = build_uninstall_admin_script(restore_name, enable_ids, exe_programs)
        keys = sum(1 for n in (name64, name32) if n is not None) if restore_name else 0
        success = ADMIN_MARKER | 1 | 2 | (min(keys, 3) << 2) | (min(group_rules or 0, 255) << 4)
        status, code = run_elevated_script(script, success_code=success)
        if status in ("cancelled", "declined"):
            message_box(APP_NAME, "Windows asked for permission and it was cancelled, so nothing "
                                  "was removed. PhoneCam is still installed: to try again, choose "
                                  "Uninstall PhoneCam in its window or in Settings > Apps.")
            return 1
        bits = decode_uninstall_exit_code(code) if status == "ok" else None
        if bits is None:
            log.warning("Uninstall administrator step failed (%s, exit %s)", status, code)
            reason = ("Windows took too long to answer" if status == "timeout"
                      else "the administrator step didn't finish")
            message_box(APP_NAME, f"PhoneCam couldn't be removed: {reason}. Nothing else was "
                                  "changed. Please try again.", True)
            return 1
        log.info("Uninstall administrator step done: %s", bits)
        if not bits["firewall_ok"]:
            problems.append("PhoneCam's Windows Firewall rules couldn't be removed (Windows Security > "
                            "Firewall & network protection > Advanced settings > Inbound Rules, "
                            "group PhoneCam).")
        if restore_name and not bits["camera_ok"]:
            problems.append("The virtual camera's name couldn't be changed back.")
        if bits["cameras_failed"]:
            problems.append(f"Windows couldn't turn {bits['cameras_failed']} built-in camera(s) back "
                            "on. Use Start > Device Manager > Cameras, right-click the camera, "
                            "Enable device.")
            after = {c["instance_id"]: c for c in list_builtin_cameras(max_age=0)}
            enabled_ok = [i for i in enable_ids if i in after and not after[i].get("disabled")]
        else:
            enabled_ok = list(enable_ids)
        if fake is not None:
            _fake_setup_done = _fake_camera_renamed = False
    invalidate_status()

    # Close a running PhoneCam (it may hold the panel window and its files).
    still_running = False
    if instance_running is not None and instance_running():
        request_running_instance_quit()
        deadline = time.monotonic() + max(0.0, quit_wait_s)
        while instance_running() and time.monotonic() < deadline:
            time.sleep(0.25)
        still_running = instance_running()
        if still_running:
            problems.append("PhoneCam is still running: quit it from its tray icon (near the "
                            "clock) before deleting it.")

    changes = UserChanges("uninstall")
    paths = shortcut_paths()
    _removed, shortcuts_ok = changes.remove_shortcuts(list(paths.values()))
    if not shortcuts_ok:
        problems.append("Some PhoneCam shortcuts couldn't be removed.")
    clear_startup_disabled_flag()     # no-op under the test hook
    if not changes.remove_uninstall_entry():
        problems.append("PhoneCam couldn't remove itself from Settings > Apps.")
    changes.stop_panel_browser()
    browser = panel_browser_profile()
    if browser.exists() and not changes.remove_folder(browser):
        problems.append(f"Some files in {browser} couldn't be deleted; you can delete that "
                        "folder yourself.")
    local_root = browser.parent
    try:
        if not changes.pretend and local_root.is_dir() and not any(local_root.iterdir()):
            local_root.rmdir()
    except OSError:
        pass

    folder = data_dir()
    delete_data = ask_yes_no(
        APP_NAME,
        "Also delete your PhoneCam settings, paired phones and PhoneCam's security certificate?\n\n"
        "Yes: delete them (phones must be paired again if you install PhoneCam again).\n"
        "No: keep them, in case you install PhoneCam again.\n\n"
        f"Folder: {folder}", default_no=True)
    if delete_data:
        if close_logs is not None and not changes.pretend:
            close_logs()
        if not changes.remove_folder(folder):
            problems.append(f"Some files in {folder} couldn't be deleted; you can delete that "
                            "folder yourself.")
    else:
        try:
            on_disk = load_config()
            on_disk.disabled_cameras = [i for i in on_disk.disabled_cameras if i not in enabled_ok]
            on_disk.setup_program, on_disk.setup_version = "", 0
            if restore_name:
                on_disk.camera_original_name = ""
            save_config(on_disk)
        except Exception:
            log.exception("Could not update the saved settings")
    changes.finish()

    done = removed_message()
    if problems:
        message_box(APP_NAME, done + "\n\nBut:\n- " + "\n- ".join(problems), True)
    else:
        message_box(APP_NAME, done)
    log.info("Uninstall finished (%d problem(s))", len(problems))
    return 0
