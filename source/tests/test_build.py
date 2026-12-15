"""Checks for the PhoneCam.exe build (build_exe.ps1), the launcher's frozen mode
(PhoneCam.pyw inside PhoneCam.exe) and the end-to-end script's command line.

Nothing here runs PyInstaller or starts PhoneCam: build_exe.ps1 is dot-sourced (which
only loads its functions) and its pure helpers are called.
"""

from __future__ import annotations

import importlib.util
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
BUILD_SCRIPT = ROOT / "build_exe.ps1"
LAUNCHER = ROOT / "PhoneCam.pyw"

needs_powershell = pytest.mark.skipif(
    sys.platform != "win32" or shutil.which("powershell.exe") is None,
    reason="needs Windows PowerShell",
)


def run_ps(code: str, timeout: float = 120.0) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
         "-Command", code],
        capture_output=True, text=True, timeout=timeout, cwd=str(ROOT),
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def ps_literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


# --------------------------------------------------------------------------- build_exe.ps1

@needs_powershell
def test_build_script_is_ascii_and_parses() -> None:
    # Windows PowerShell 5.1 reads BOM-less files as ANSI, so the script stays ASCII.
    data = BUILD_SCRIPT.read_bytes()
    assert all(b < 128 for b in data), "build_exe.ps1 contains non-ASCII bytes"
    code = (
        "$t=$null;$e=$null;"
        f"[void][System.Management.Automation.Language.Parser]::ParseFile({ps_literal(str(BUILD_SCRIPT))},[ref]$t,[ref]$e);"
        "$e.Count"
    )
    result = run_ps(code)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "0", result.stdout + result.stderr


@needs_powershell
def test_build_script_helpers() -> None:
    code = f"""
$ErrorActionPreference = 'Stop'
. {ps_literal(str(BUILD_SCRIPT))}
[pscustomobject]@{{
    Flat = (Get-DefaultOutDir 'C:\\Users\\me\\PhoneCam')
    FlatSlash = (Get-DefaultOutDir 'C:\\Users\\me\\PhoneCam\\')
    Release = (Get-DefaultOutDir 'C:\\Users\\me\\PhoneCam\\source')
    ReleaseCase = (Get-DefaultOutDir 'C:\\Users\\me\\PhoneCam\\Source\\')
    Version = (Get-PhoneCamVersion {ps_literal(str(ROOT))})
    Tuple = ((ConvertTo-VersionTuple '1.2.3') -join ',')
    TupleRc = ((ConvertTo-VersionTuple '2.10rc1') -join ',')
    TupleLong = ((ConvertTo-VersionTuple '1.2.3.4.5') -join ',')
    Info = (New-VersionInfoText '1.2.3')
    Args = (Get-PyInstallerArguments -SourceDir 'C:\\src' -WorkDir 'C:\\work' -IconFile 'C:\\work\\PhoneCam.ico' -VersionFile 'C:\\work\\v.txt')
    Safe = @($SafeAppFlags)
}} | ConvertTo-Json -Compress -Depth 4
"""
    result = run_ps(code)
    assert result.returncode == 0, result.stderr
    info = json.loads(result.stdout.strip().splitlines()[-1])

    # Flat source folder -> .\dist; release layout <folder>\source -> <folder>.
    assert info["Flat"] == "C:\\Users\\me\\PhoneCam\\dist"
    assert info["FlatSlash"] == "C:\\Users\\me\\PhoneCam\\dist"
    assert info["Release"] == "C:\\Users\\me\\PhoneCam"
    assert info["ReleaseCase"] == "C:\\Users\\me\\PhoneCam"

    import phonecam
    assert info["Version"] == phonecam.__version__
    assert info["Tuple"] == "1,2,3,0"
    assert info["TupleRc"] == "2,10,0,0"
    assert info["TupleLong"] == "1,2,3,4"
    assert "filevers=(1, 2, 3, 0)" in info["Info"]
    assert "StringStruct('FileDescription', 'PhoneCam - phone camera as webcam')" in info["Info"]
    assert "StringStruct('ProductName', 'PhoneCam')" in info["Info"]
    assert "StringStruct('ProductVersion', '1.2.3')" in info["Info"]

    args = info["Args"]
    for flag in ("--onefile", "--windowed", "--noupx", "--noconfirm", "--clean"):
        assert flag in args
    assert "--onedir" not in args and "--console" not in args

    def value(flag: str) -> list[str]:
        return [args[i + 1] for i, a in enumerate(args) if a == flag]

    assert value("--name") == ["PhoneCam"]
    assert value("--icon") == ["C:\\work\\PhoneCam.ico"]
    assert value("--version-file") == ["C:\\work\\v.txt"]
    # The web files must land at phonecam\web inside the bundle (config.WEB_DIR).
    assert value("--add-data") == ["C:\\src\\phonecam\\web;phonecam\\web"]
    # Every build output stays in the work folder, never in the source folder.
    for flag in ("--distpath", "--workpath", "--specpath"):
        assert value(flag)[0].startswith("C:\\work"), flag
    hidden = value("--hidden-import")
    assert "pystray._win32" in hidden and "qrcode.image.svg" in hidden
    excluded = value("--exclude-module")
    for module in ("cv2", "pytest", "tkinter", "PIL._avif"):
        assert module in excluded
    assert args[-1] == "C:\\src\\PhoneCam.pyw"
    assert args[:4] == ["-X", "utf8", "-m", "PyInstaller"]

    # Starting PhoneCam during the build must never listen on all networks (firewall
    # prompt), show a window or a tray icon.
    safe = info["Safe"]
    assert safe[safe.index("--host") + 1] == "127.0.0.1"
    assert "--no-tray" in safe and "--minimized" in safe and "--port" in safe


@needs_powershell
def test_every_phonecam_module_is_a_hidden_import() -> None:
    """Modules imported only inside functions (or new ones such as phonecam.runtime) must
    still be in PhoneCam.exe: build_exe.ps1 lists the whole package."""
    code = f"""
$ErrorActionPreference = 'Stop'
. {ps_literal(str(BUILD_SCRIPT))}
$a = Get-PyInstallerArguments -SourceDir {ps_literal(str(ROOT))} -WorkDir 'C:\\work' -IconFile 'C:\\i.ico' -VersionFile 'C:\\v.txt'
ConvertTo-Json -Compress -InputObject @($a)
"""
    result = run_ps(code)
    assert result.returncode == 0, result.stderr
    args = json.loads(result.stdout.strip().splitlines()[-1])
    hidden = {args[i + 1] for i, a in enumerate(args) if a == "--hidden-import"}
    package = ROOT / "phonecam"
    expected = {f"phonecam.{p.stem}" for p in package.glob("*.py") if not p.stem.startswith("__")}
    assert {"phonecam.runtime", "phonecam.app", "phonecam.system", "phonecam.tray"} <= expected
    assert expected <= hidden, sorted(expected - hidden)
    assert "pystray._win32" in hidden


def test_build_script_text_contract() -> None:
    text = BUILD_SCRIPT.read_text(encoding="ascii")
    assert "--only-binary=:all:" in text
    assert "build-venv" in text
    assert "PHONECAM_DATA_DIR" in text and "PYINSTALLER_CONFIG_DIR" in text
    assert "$PSScriptRoot" in text
    assert "[switch]$UseThisPython" in text and "[string]$OutDir" in text
    # Same Python search as setup.ps1: py launcher, Programs\Python, PATH minus the
    # Store stub, the Google Cloud SDK's Python.
    for needle in ("py.exe", "Programs\\Python", "WindowsApps", "bundledpython"):
        assert needle in text, needle
    # Dot-sourcing only loads the functions (tests rely on it).
    assert "if ($MyInvocation.InvocationName -ne '.')" in text


def test_version_info_text_is_valid_for_pyinstaller(tmp_path: Path) -> None:
    """The generated version resource text is what PyInstaller's loader accepts."""
    versioninfo = pytest.importorskip("PyInstaller.utils.win32.versioninfo")
    if shutil.which("powershell.exe") is None:
        pytest.skip("needs Windows PowerShell")
    out = tmp_path / "v.txt"
    code = (f". {ps_literal(str(BUILD_SCRIPT))}; "
            f"Write-Utf8File {ps_literal(str(out))} (New-VersionInfoText '1.0.0')")
    result = run_ps(code)
    assert result.returncode == 0, result.stderr
    info = versioninfo.load_version_info_from_text_file(str(out))
    assert info.ffi.fileVersionMS == (1 << 16) and info.ffi.fileVersionLS == 0
    assert "PhoneCam - phone camera as webcam" in str(info)


# --------------------------------------------------------------------------- PhoneCam.pyw

def load_launcher(monkeypatch, frozen: bool, meipass: str = "C:\\Temp\\_MEI12345") -> dict:
    if frozen:
        monkeypatch.setattr(sys, "frozen", True, raising=False)
        monkeypatch.setattr(sys, "_MEIPASS", meipass, raising=False)
    else:
        monkeypatch.delattr(sys, "frozen", raising=False)
    namespace: dict = {"__name__": "phonecam_launcher_test", "__file__": str(LAUNCHER)}
    exec(compile(LAUNCHER.read_text(encoding="utf-8"), str(LAUNCHER), "exec"), namespace)
    return namespace


def test_launcher_frozen_never_relaunches(monkeypatch) -> None:
    ns = load_launcher(monkeypatch, frozen=True)
    assert ns["FROZEN"] is True
    assert ns["HERE"] == "C:\\Temp\\_MEI12345"

    def no_popen(*_a, **_k):
        raise AssertionError("PhoneCam.exe must not relaunch itself")

    monkeypatch.setattr(subprocess, "Popen", no_popen)
    assert ns["_relaunch_without_console"]([]) is False
    assert ns["_relaunch_without_console"](["--minimized"]) is False


def test_launcher_source_mode_unchanged(monkeypatch) -> None:
    ns = load_launcher(monkeypatch, frozen=False)
    assert ns["FROZEN"] is False
    assert ns["HERE"] == str(ROOT)
    stays = ns["_stays_in_console"]
    assert stays(["--selftest"]) and stays(["--detached"]) and stays(["--write-icon=x.ico"])
    assert not stays(["--minimized"])


@pytest.mark.parametrize("frozen", [True, False], ids=["exe", "source"])
def test_startup_failure_report_without_console(monkeypatch, frozen) -> None:
    """PhoneCam.exe has no console: sys.stderr is None. The report must not crash and
    still shows a message box (mocked here, so nothing appears on screen)."""
    ctypes = pytest.importorskip("ctypes")
    if not hasattr(ctypes, "windll"):
        pytest.skip("needs Windows")
    ns = load_launcher(monkeypatch, frozen=frozen)
    shown: list[str] = []
    monkeypatch.setattr(ctypes.windll.user32, "MessageBoxW",
                        lambda hwnd, text, title, flags: shown.append(text) or 1)
    monkeypatch.setattr(sys, "stderr", None)
    ns["_report_startup_failure"](ImportError("No module named 'aiohttp'"))
    assert len(shown) == 1 and "aiohttp" in shown[0]
    if frozen:
        assert "PhoneCam.exe" in shown[0] and "Setup.cmd" not in shown[0]
    else:
        assert "Setup.cmd" in shown[0]


# --------------------------------------------------------------------------- e2e command line

def load_e2e():
    if sys.platform != "win32":
        pytest.skip("the end-to-end script needs Windows")
    spec = importlib.util.spec_from_file_location("e2e_phone_sim_for_test", ROOT / "tests" / "e2e_phone_sim.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("exe", ["", "C:\\PhoneCam\\PhoneCam.exe"], ids=["source", "exe"])
def test_e2e_always_listens_on_loopback_only(monkeypatch, exe) -> None:
    e2e = load_e2e()
    monkeypatch.setattr(e2e, "EXE", exe)
    cmd, cwd = e2e.app_command()
    assert cmd[cmd.index("--host") + 1] == "127.0.0.1"
    assert cmd[cmd.index("--port") + 1] == "18443"
    assert "--no-tray" in cmd and "--minimized" in cmd
    if exe:
        assert Path(cmd[0]) == Path(exe).resolve() and "--detached" not in cmd
        assert cwd == Path(exe).resolve().parent
    else:
        assert cmd[0] == sys.executable and cmd[1].endswith("PhoneCam.pyw")
        assert "--detached" in cmd and cwd == ROOT
