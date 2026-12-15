"""PhoneCam launcher: shortcuts and double-clicks run this file.

It is also the entry point of PhoneCam.exe (built by build_exe.ps1 with PyInstaller).

Source mode: the Python PhoneCam uses has no working pythonw.exe, so shortcuts may
start this file with python.exe, which opens a console window. In that case we
immediately start a second copy of ourselves with no console at all
(CREATE_NO_WINDOW) and exit, so the console disappears. --selftest and
--write-icon keep the console because they print results.

PhoneCam.exe (frozen): it is built without a console (--windowed), so there is
nothing to hide and no relaunch; sys.stdout and sys.stderr may be None.

Keep the code before the relaunch light: it runs on every start.
"""

import os
import sys

# True inside PhoneCam.exe (PyInstaller sets sys.frozen; the code lives in its bundle).
FROZEN = bool(getattr(sys, "frozen", False))

if FROZEN:
    HERE = getattr(sys, "_MEIPASS", None) or os.path.dirname(os.path.abspath(sys.executable))
else:
    HERE = os.path.dirname(os.path.abspath(__file__))

CREATE_NO_WINDOW = 0x08000000
CREATE_NEW_PROCESS_GROUP = 0x00000200

# Flags that mean "stay in this console" (the relaunched copy carries --detached).
_STAY_FLAGS = ("--detached", "--selftest", "--write-icon", "-h", "--help")


def _stays_in_console(argv):
    return any(arg in _STAY_FLAGS or arg.startswith("--write-icon=") for arg in argv)


def _relaunch_without_console(argv):
    """True if a console-less copy was started (this process should just exit)."""
    if FROZEN:
        return False                # PhoneCam.exe never has a console to get rid of
    if os.name != "nt" or _stays_in_console(argv):
        return False
    try:
        import ctypes
        if not ctypes.windll.kernel32.GetConsoleWindow():
            return False            # already windowless (e.g. started by pythonw.exe)
        import subprocess
        subprocess.Popen(
            [sys.executable, os.path.abspath(__file__), *argv, "--detached"],
            creationflags=CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP,
            close_fds=True, cwd=HERE,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True
    except Exception:
        return False                # couldn't detach: just run here, console and all


def _report_startup_failure(exc):
    """PhoneCam couldn't even be imported (e.g. a missing package): tell the user."""
    if FROZEN:
        hint = ("PhoneCam.exe couldn't unpack itself. Check that your antivirus didn't block "
                "or quarantine PhoneCam.exe and that drive C: has free space, then start it "
                "again. If it still fails, PhoneCam.exe has to be rebuilt (see \"Rebuild "
                "PhoneCam.exe\" in README.md).")
    else:
        hint = "Double-click Setup.cmd (in the same folder as PhoneCam.pyw) to repair it."
    text = "PhoneCam couldn't start:\n\n%s: %s\n\n%s" % (type(exc).__name__, exc, hint)
    try:
        stream = sys.stderr         # None in PhoneCam.exe (no console)
        if stream is not None:
            stream.write(text + "\n")
            stream.flush()
    except Exception:
        pass
    try:
        import ctypes
        ctypes.windll.user32.MessageBoxW(None, text, "PhoneCam", 0x10 | 0x10000)
    except Exception:
        pass


def main():
    argv = sys.argv[1:]
    if _relaunch_without_console(argv):
        return None
    if not FROZEN and HERE not in sys.path:
        sys.path.insert(0, HERE)    # PhoneCam.exe imports from its own bundle
    try:
        from phonecam.app import run_and_exit
    except Exception as exc:
        _report_startup_failure(exc)
        return 1
    run_and_exit(argv)         # never returns
    return None


if __name__ == "__main__":
    sys.exit(main())
