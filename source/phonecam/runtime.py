"""How PhoneCam is running: as PhoneCam.exe (PyInstaller, "frozen") or from source.

Everything that depends on that difference asks this module:

* ``app_dir()``: the folder PhoneCam lives in (the exe's folder, or the project folder).
* ``listening_programs()``: the executables Windows Firewall sees owning the phone
  server's listening socket. Firewall rules must name exactly these.
* ``launch_command(minimized)``: what Start menu / desktop / Startup shortcuts run.
* ``setup_hint()``: what to tell the user when something needs setting up again.
* ``child_env()``: the environment for programs PhoneCam starts (PhoneCam.exe must
  not hand its PyInstaller variables to another PhoneCam.exe).

Functions read ``sys.frozen`` / ``sys.executable`` on every call (nothing is cached),
so tests can switch modes with monkeypatch.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from . import config

# ShowWindow styles used in .lnk shortcuts.
SW_SHOWNORMAL = 1
SW_SHOWMINNOACTIVE = 7

LAUNCHER_NAME = "PhoneCam.pyw"


def is_frozen() -> bool:
    """True when running as PhoneCam.exe (PyInstaller sets ``sys.frozen``)."""
    return bool(getattr(sys, "frozen", False))


def executable() -> Path:
    """The running program (PhoneCam.exe when frozen, else the Python interpreter)."""
    return Path(sys.executable)


def app_dir() -> Path:
    """Folder PhoneCam lives in: the exe's folder when frozen, else the project folder."""
    if is_frozen():
        return executable().parent
    return Path(config.PROJECT_DIR)


def _path_under(path: str, root: str | None) -> bool:
    if not root:
        return False
    try:
        p = os.path.normcase(os.path.abspath(path)).rstrip("\\/")
        r = os.path.normcase(os.path.abspath(root)).rstrip("\\/")
    except (OSError, ValueError):
        return False
    return p == r or p.startswith(r + os.sep)


def _downloads_folder() -> str:
    """The user's Downloads folder (it can be moved, so ask Windows first)."""
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes
            import uuid

            guid = uuid.UUID("{374DE290-123F-4565-9164-39C4925E467B}")   # FOLDERID_Downloads
            buf = (ctypes.c_byte * 16).from_buffer_copy(guid.bytes_le)
            out = ctypes.c_wchar_p()
            shell32 = ctypes.WinDLL("shell32")
            shell32.SHGetKnownFolderPath.argtypes = [ctypes.c_void_p, wintypes.DWORD,
                                                     wintypes.HANDLE, ctypes.POINTER(ctypes.c_wchar_p)]
            if shell32.SHGetKnownFolderPath(ctypes.byref(buf), 0, None, ctypes.byref(out)) == 0:
                try:
                    return str(out.value or "")
                finally:
                    ctypes.WinDLL("ole32").CoTaskMemFree(out)
        except (OSError, AttributeError, ValueError):
            pass
    return str(Path.home() / "Downloads")


def risky_location(folder: Path | str | None = None) -> str:
    """Why ``folder`` (default: PhoneCam's own folder) is a poor permanent home for
    PhoneCam ('' = fine): its shortcuts, sign-in start, firewall rule and Settings >
    Apps entry all point into it. Mirrors setup.ps1's Get-RiskyFolderReason."""
    path = str(folder if folder is not None else app_dir())
    local = os.environ.get("LOCALAPPDATA")
    if _path_under(path, local) and not _path_under(path, os.path.join(local or "", "Programs")):
        return (f"inside {local}, where apps keep temporary files that get cleaned up "
                "(this is also where Windows unpacks a zip file you open without extracting it)")
    roots = [os.environ.get(n) for n in ("OneDrive", "OneDriveCommercial", "OneDriveConsumer")]
    # Work or school OneDrive folders ("OneDrive - <organisation>") aren't always in the
    # environment: recognise them by name too.
    parts = Path(os.path.abspath(path)).parts
    for i, part in enumerate(parts):
        if part.lower().startswith("onedrive"):
            roots.append(str(Path(*parts[:i + 1])))
            break
    for root in roots:
        if _path_under(path, root):
            return (f"inside OneDrive ({root}; on many laptops the Desktop and Documents are "
                    "there too), where files can be moved to the cloud or removed with the account")
    downloads = _downloads_folder()
    if _path_under(path, downloads):
        return f"inside your Downloads folder ({downloads}), which often gets cleaned up"
    if path.startswith("\\\\"):
        return "on a network share"
    if os.name == "nt":
        try:
            import ctypes
            root = os.path.splitdrive(os.path.abspath(path))[0] + "\\"
            kind = ctypes.windll.kernel32.GetDriveTypeW(ctypes.c_wchar_p(root))
            if kind == 2:
                return f"on a removable drive ({root})"
            if kind == 4:
                return f"on a network drive ({root})"
        except (OSError, AttributeError, ValueError):
            pass
    return ""


def suggested_folder() -> Path:
    """A good permanent home for the PhoneCam folder."""
    return Path(os.environ.get("USERPROFILE") or str(Path.home())) / "PhoneCam"


def program_identity() -> str:
    """What setup records as "the PhoneCam that was set up" (cfg.setup_program).
    When frozen it is the exe's full path, so moving the exe offers setup again."""
    if is_frozen():
        return str(executable())
    return str(app_dir() / LAUNCHER_NAME)


def _in_venv() -> bool:
    return sys.prefix != getattr(sys, "base_prefix", sys.prefix)


def base_interpreter() -> Path:
    """The real Python executable (a venv's python.exe only starts this one)."""
    return Path(getattr(sys, "_base_executable", "") or sys.executable)


def listening_programs() -> list[str]:
    """Executables that will own PhoneCam's listening socket.

    Frozen: just PhoneCam.exe. From source: the base interpreter's python.exe, plus
    its pythonw.exe when one exists (shortcuts may start either). A venv's own
    python.exe is only a launcher, so firewall rules must name the base interpreter.
    """
    if is_frozen():
        return [str(executable())]
    folder = base_interpreter().parent
    programs = [str(folder / "python.exe")]
    pythonw = folder / "pythonw.exe"
    if pythonw.is_file():
        programs.append(str(pythonw))
    return programs


def launch_command(minimized: bool = False) -> tuple[str, str, int]:
    """(target, arguments, window style) for shortcuts that start PhoneCam.

    Frozen: PhoneCam.exe itself (a windowed exe: no console, style normal).
    From source: the Cloud SDK Python has no working ``pythonw.exe``, and a venv made
    from it gets a ``Scripts\\pythonw.exe`` that fails. So use ``pythonw.exe`` only
    when the base interpreter really has one; otherwise ``python.exe`` with a
    minimized window (PhoneCam.pyw immediately relaunches itself without a console,
    so only a brief minimized flash remains). setup.ps1 uses the same rule.
    """
    extra = "--minimized" if minimized else ""
    if is_frozen():
        return str(executable()), extra, SW_SHOWNORMAL
    exe = executable()
    base = base_interpreter() if _in_venv() else exe
    has_pythonw = (base.parent / "pythonw.exe").is_file()
    args = f'"{app_dir() / LAUNCHER_NAME}"'
    if extra:
        args = f"{args} {extra}"
    if has_pythonw:
        candidate = exe.parent / "pythonw.exe"
        if candidate.is_file():
            return str(candidate), args, SW_SHOWNORMAL
    candidate = exe.parent / "python.exe"
    target = candidate if candidate.is_file() else exe
    return str(target), args, SW_SHOWMINNOACTIVE


def setup_hint() -> str:
    """How the user re-runs setup (no trailing full stop)."""
    if is_frozen():
        return "Click Finish setup in the PhoneCam window"
    return SOURCE_SETUP_HINT


# Running from source, Setup.cmd sits next to PhoneCam.pyw: in a release that is the
# "source" folder next to PhoneCam.exe.
SOURCE_SETUP_HINT = "Double-click Setup.cmd in PhoneCam's source folder again"

# Environment variables a PyInstaller one-file program passes to its own copies. A
# PhoneCam.exe started with them would not unpack itself but run from the CALLER's
# temporary folder (%TEMP%\_MEI...), which the caller deletes when it quits.
_PYINSTALLER_PREFIX = "_PYI_"
PYINSTALLER_RESET_ENV = "PYINSTALLER_RESET_ENVIRONMENT"


def child_env() -> dict[str, str] | None:
    """Environment for programs PhoneCam starts (``env=`` of subprocess calls).

    From source: None (inherit everything, as before). As PhoneCam.exe: a copy of
    the environment without PyInstaller's ``_PYI_*`` variables and with
    ``PYINSTALLER_RESET_ENVIRONMENT=1``, so another PhoneCam.exe (``--uninstall``)
    starts as an independent program with its own unpacked files, and nothing of
    PhoneCam's bundle leaks into PowerShell or Edge.
    """
    if not is_frozen():
        return None
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(_PYINSTALLER_PREFIX)}
    env[PYINSTALLER_RESET_ENV] = "1"
    return env


def program_label() -> str:
    """How firewall messages name the program that listens for the phone."""
    return "PhoneCam" if is_frozen() else "Python"


__all__ = ["is_frozen", "executable", "app_dir", "program_identity", "base_interpreter",
           "listening_programs", "launch_command", "setup_hint", "program_label", "child_env",
           "SOURCE_SETUP_HINT", "SW_SHOWNORMAL", "SW_SHOWMINNOACTIVE"]
