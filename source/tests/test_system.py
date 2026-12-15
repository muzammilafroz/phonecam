"""Tests for phonecam.system.

Nothing here changes the laptop: PowerShell / netsh calls are replaced by fakes
fed with captured sample outputs, and the Startup folder is redirected to tmp.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

import pytest

from phonecam import config, system

REAL_RUN = system._run          # the autouse fixture replaces system._run
REAL_ELEVATE = system._shell_execute_and_wait

NETSH_SAMPLE = """
There is 1 interface on the system:

    Name                   : Wi-Fi
    Description            : Intel(R) Wireless-AC 9560 160MHz
    GUID                   : 66a85487-f162-4b38-9b81-14cf737b224e
    Physical address       : d4:d2:52:a4:a6:e1
    Interface type         : Primary
    State                  : connected
    SSID                   : Phone Hotspot
    AP BSSID               : ae:de:43:73:dd:d6
    Band                   : 5 GHz
    Channel                : 161
    Network type           : Infrastructure
    Radio type             : 802.11ac
    Authentication         : WPA3-Personal
    Signal                 : 97%
    Profile                : Phone Hotspot

    Hosted network status  : Not available
"""

NETSH_OLD_STYLE = """
    Name                   : Wi-Fi
    State                  : connected
    BSSID                  : ae:de:43:73:dd:d6
    SSID                   : Home Net 2.4
"""

NETSH_DISCONNECTED = """
There is 1 interface on the system:

    Name                   : Wi-Fi
    Description            : Intel(R) Wireless-AC 9560 160MHz
    State                  : disconnected
    Radio status           : Hardware On
"""

# Captured from this laptop (Get-PnpDevice ... | ConvertTo-Json -Compress).
PNP_SINGLE_OBJECT = ('{"InstanceId":"USB\\\\VID_13D3\\u0026PID_56D3\\u0026MI_00\\\\6\\u0026114757E0\\u00260\\u00260000",'
                     '"FriendlyName":"USB2.0 HD UVC WebCam","Status":"OK","ConfigManagerErrorCode":0,"Class":"Camera"}')
PNP_ARRAY = json.dumps([
    {"InstanceId": "USB\\VID_13D3&PID_56D3&MI_00\\6&114757E0&0&0000", "FriendlyName": "USB2.0 HD UVC WebCam",
     "Status": "Error", "ConfigManagerErrorCode": 22, "Class": "Camera"},
    {"InstanceId": "USB\\VID_04F2&PID_B6DD&MI_02\\6&2&0&0002", "FriendlyName": "Integrated IR Camera",
     "Status": "OK", "ConfigManagerErrorCode": 0, "Class": "Camera"},
    {"InstanceId": "SWD\\VCAMDEVAPI\\{1234}", "FriendlyName": "Windows Virtual Camera",
     "Status": "OK", "ConfigManagerErrorCode": 0, "Class": "Camera"},
    {"InstanceId": "USB\\VID_03F0&PID_1234\\SCANNER", "FriendlyName": "HP LaserJet MFP (scan)",
     "Status": "OK", "ConfigManagerErrorCode": 0, "Class": "Image"},
    {"InstanceId": "USB\\VID_046D&PID_0825\\OLDCAM", "FriendlyName": "Logitech Webcam C270",
     "Status": "Error", "ConfigManagerErrorCode": "CM_PROB_DISABLED", "Class": "Image"},
])


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("PHONECAM_DATA_DIR", str(tmp_path / "data"))
    # Test hooks for PhoneCam.exe must not leak in from the environment.
    monkeypatch.delenv(system.FAKE_ELEVATION_ENV, raising=False)
    monkeypatch.delenv(system.TEST_DIALOGS_ENV, raising=False)
    monkeypatch.delattr(sys, "frozen", raising=False)
    # Never let a test reach real PowerShell / netsh by accident.
    def no_subprocess(*args, **kwargs):
        raise AssertionError("tests must not start real subprocesses")
    monkeypatch.setattr(system, "_run", no_subprocess)

    def no_window(*args, **kwargs):
        raise AssertionError("tests must not show message boxes or UAC prompts")
    monkeypatch.setattr(system, "_message_box_w", no_window)
    monkeypatch.setattr(system, "_shell_execute_and_wait", no_window)
    system._ssid_cache.clear()
    system._cameras_cache.clear()
    system._fw_cache.clear()
    system._fw_running.clear()
    system._scan_cache.clear()
    system._setup_cache.clear()
    system._setup_running.clear()
    monkeypatch.setattr(system, "_fake_setup_done", False)
    monkeypatch.setattr(system, "_fake_camera_renamed", False)
    monkeypatch.setattr(system, "_dialog_questions", 0)
    yield
    system._ssid_cache.clear()
    system._cameras_cache.clear()
    system._fw_cache.clear()
    system._scan_cache.clear()
    system._setup_cache.clear()


class FakePowerShell:
    def __init__(self, results):
        self.results = list(results)
        self.scripts: list[str] = []

    def __call__(self, script: str, timeout: float = 30.0):
        self.scripts.append(script)
        result = self.results.pop(0) if self.results else (0, "", "")
        return result(script) if callable(result) else result


def decode_inner(outer: str) -> str:
    """Pull the elevated script out of the outer Start-Process script."""
    match = re.search(r"'-EncodedCommand', '([A-Za-z0-9+/=]+)'", outer)
    assert match, outer
    return base64.b64decode(match.group(1)).decode("utf-16-le")


def decode_b64_values(script: str) -> list[str]:
    return [base64.b64decode(m).decode("utf-8")
            for m in re.findall(r"FromBase64String\('([A-Za-z0-9+/=]+)'\)", script)]


# --------------------------------------------------------------------------- Wi-Fi

def test_parse_netsh_ssid():
    assert system.parse_netsh_ssid(NETSH_SAMPLE) == "Phone Hotspot"
    assert system.parse_netsh_ssid(NETSH_OLD_STYLE) == "Home Net 2.4"     # not the BSSID
    assert system.parse_netsh_ssid(NETSH_DISCONNECTED) is None
    assert system.parse_netsh_ssid("") is None


def test_wifi_ssid_runs_netsh_once_and_caches(monkeypatch):
    calls = []

    def fake_run(args, timeout):
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, NETSH_SAMPLE.encode("ascii"), b"")

    monkeypatch.setattr(system, "_run", fake_run)
    monkeypatch.setattr(system, "IS_WINDOWS", True)
    assert system.wifi_ssid() == "Phone Hotspot"
    assert system.wifi_ssid() == "Phone Hotspot"
    assert len(calls) == 1
    assert calls[0][-3:] == ["wlan", "show", "interfaces"]


def test_wifi_ssid_failure_returns_none(monkeypatch):
    monkeypatch.setattr(system, "_run", lambda args, timeout: None)
    monkeypatch.setattr(system, "IS_WINDOWS", True)
    assert system.wifi_ssid() is None


# --------------------------------------------------------------------------- cameras

def test_parse_pnp_single_object():
    cams = system.parse_pnp_cameras(PNP_SINGLE_OBJECT)
    assert cams == [{"instance_id": "USB\\VID_13D3&PID_56D3&MI_00\\6&114757E0&0&0000",
                     "name": "USB2.0 HD UVC WebCam", "status": "OK", "disabled": False}]


def test_parse_pnp_array_filters_virtual_and_scanners():
    cams = system.parse_pnp_cameras(PNP_ARRAY)
    ids = [c["instance_id"] for c in cams]
    assert ids == ["USB\\VID_13D3&PID_56D3&MI_00\\6&114757E0&0&0000",
                   "USB\\VID_04F2&PID_B6DD&MI_02\\6&2&0&0002",
                   "USB\\VID_046D&PID_0825\\OLDCAM"]
    assert [c["disabled"] for c in cams] == [True, False, True]
    assert cams[0]["status"] == "Error"


@pytest.mark.parametrize("text", ["", "   ", "null", "[]", "not json", '"just a string"'])
def test_parse_pnp_empty_or_garbage(text):
    assert system.parse_pnp_cameras(text) == []


def test_parse_pnp_value_wrapper():
    wrapped = json.dumps({"value": json.loads(PNP_ARRAY)[:1], "Count": 1})
    assert len(system.parse_pnp_cameras(wrapped)) == 1


def test_list_builtin_cameras_uses_powershell_and_caches(monkeypatch):
    fake = FakePowerShell([(0, PNP_SINGLE_OBJECT, ""), (0, "[]", "")])
    monkeypatch.setattr(system, "run_powershell", fake)
    first = system.list_builtin_cameras()
    assert len(first) == 1
    first[0]["name"] = "mutated"                         # callers get copies
    assert system.list_builtin_cameras()[0]["name"] == "USB2.0 HD UVC WebCam"
    assert len(fake.scripts) == 1
    assert "Get-PnpDevice -Class Camera,Image -PresentOnly" in fake.scripts[0]
    assert system.list_builtin_cameras(max_age=0) == []    # forced refresh
    assert len(fake.scripts) == 2


def test_list_builtin_cameras_failure_is_empty(monkeypatch):
    monkeypatch.setattr(system, "run_powershell", FakePowerShell([None]))
    assert system.list_builtin_cameras() == []


class FakeElevate:
    """Stands in for ShellExecuteExW + wait (never shows a UAC prompt)."""

    def __init__(self, results=()):
        self.results = list(results)
        self.calls: list[tuple] = []

    def __call__(self, file, parameters, verb="runas", timeout_s=0.0, hwnd=None):
        self.calls.append((file, parameters, verb, hwnd))
        result = self.results.pop(0) if self.results else ("ok", 0)
        if isinstance(result, Exception):
            raise result
        return result


def decode_params(parameters: str) -> str:
    match = re.fullmatch(r"-NoProfile -NonInteractive -WindowStyle Hidden -EncodedCommand "
                         r"([A-Za-z0-9+/=]+)", parameters)
    assert match, parameters
    return base64.b64decode(match.group(1)).decode("utf-16-le")


@pytest.fixture
def elevate(monkeypatch):
    fake = FakeElevate()
    monkeypatch.setattr(system, "_shell_execute_and_wait", fake)
    monkeypatch.setattr(system, "_foreground_window", lambda: 0x1234)
    monkeypatch.setattr(system, "IS_WINDOWS", True)
    boxes: list[tuple[str, int]] = []

    def box(title, text, flags):
        boxes.append((text, flags))
        return system.IDOK
    monkeypatch.setattr(system, "_message_box_w", box)
    fake.boxes = boxes
    return fake


def test_set_cameras_enabled_builds_elevated_script(elevate):
    tricky = "USB\\VID_1&PID_2\\it's \"quoted\" $(evil)"
    ok, message = system.set_cameras_enabled(["USB\\VID_13D3&PID_56D3&MI_00\\6&1", tricky], False)
    assert ok is True
    assert "turned off" in message
    file, params, verb, hwnd = elevate.calls[0]
    assert verb == "runas" and file == system.powershell_exe()
    assert hwnd == 0x1234                          # owned by the foreground window (RT-2)
    assert tricky not in params                    # ids never appear as quoted text
    assert len(params) < 2048                      # ShellExecuteEx parameter limit
    inner = decode_params(params)
    # Module-hijack defence: the very first statement pins PSModulePath (SEC-2).
    assert inner.splitlines()[0] == "$env:PSModulePath=$PSHOME+'\\Modules'"
    assert "Join-Path" not in inner
    assert "Disable-PnpDevice -InstanceId $id -Confirm:$false" in inner
    assert decode_b64_values(inner) == ["USB\\VID_13D3&PID_56D3&MI_00\\6&1\n" + tricky]
    # PhoneCam's own box came first and mentions the taskbar shield.
    assert len(elevate.boxes) == 1
    text, flags = elevate.boxes[0]
    assert "flashing shield" in text and flags & system.MB_OKCANCEL


def test_set_cameras_enabled_enable_uses_enable_cmdlet(elevate):
    ok, message = system.set_cameras_enabled(["X\\1"], True)
    assert ok and "back on" in message
    assert "Enable-PnpDevice -InstanceId $id -Confirm:$false" in decode_params(elevate.calls[0][1])


def test_set_cameras_enabled_confirm_cancel_changes_nothing(elevate, monkeypatch):
    monkeypatch.setattr(system, "_message_box_w", lambda title, text, flags: system.IDCANCEL)
    assert system.set_cameras_enabled(["X\\1"], False) == (False, system.CONFIRM_CANCELLED_MESSAGE)
    assert elevate.calls == []


def test_set_cameras_enabled_without_confirm_box(elevate):
    assert system.set_cameras_enabled(["X\\1"], True, confirm=False)[0] is True
    assert elevate.boxes == [] and len(elevate.calls) == 1


@pytest.mark.parametrize("result, ok, needle", [
    (("cancelled", None), False, "cancelled"),
    (("ok", 11), False, "couldn't turn off"),
    (("ok", 12), False, "couldn't turn off the built-in camera"),
    (("timeout", None), False, "too long"),
    (("ok", 1), False, "Something went wrong"),
    (("error", 2), False, "Something went wrong"),
])
def test_set_cameras_enabled_failures(elevate, result, ok, needle):
    elevate.results = [result]
    got_ok, message = system.set_cameras_enabled(["A\\1", "B\\2"], False)
    assert got_ok is ok
    assert needle in message


def test_uac_cancel_message_is_exact(elevate):
    elevate.results = [("cancelled", None)]
    assert system.set_cameras_enabled(["A\\1"], True) == (
        False, "Windows asked for permission and it was cancelled, so nothing changed.")


def test_set_cameras_enabled_falls_back_to_start_process(elevate, monkeypatch):
    elevate.results = [system.ElevationUnavailable("no shell32"), system.ElevationUnavailable("x")]
    fake = FakePowerShell([(0, "", ""), (1223, "", "Start-Process failed: canceled")])
    monkeypatch.setattr(system, "run_powershell", fake)
    assert system.set_cameras_enabled(["A\\1"], False)[0] is True
    outer = fake.scripts[0]
    assert "-Verb RunAs" in outer and "-Wait" in outer and "-PassThru" in outer
    assert "-WindowStyle Hidden" in outer
    inner = decode_inner(outer)
    assert inner.splitlines()[0] == "$env:PSModulePath=$PSHOME+'\\Modules'"
    assert "Disable-PnpDevice -InstanceId $id -Confirm:$false" in inner
    assert system.set_cameras_enabled(["A\\1"], False) == (False, system.UAC_CANCELLED_MESSAGE)


def test_set_cameras_enabled_nothing_to_do(elevate):
    assert system.set_cameras_enabled([], False)[0] is True
    assert elevate.calls == [] and elevate.boxes == []


@pytest.mark.skipif(sys.platform != "win32", reason="ShellExecuteExW")
def test_shell_execute_and_wait_real_call_without_elevation(monkeypatch):
    """The ctypes structure and wait/exit-code path, with the harmless "open" verb on
    cmd.exe started hidden (SW_HIDE: its console is never shown; no UAC). The
    "runas" path itself is not run in tests."""
    import os
    monkeypatch.setattr(system, "IS_WINDOWS", True)
    cmd = Path(os.environ.get("SystemRoot", r"C:\\Windows")) / "System32" / "cmd.exe"
    status = REAL_ELEVATE(str(cmd), "/d /c exit 7", "open", 60.0, None)
    assert status == ("ok", 7)
    missing = REAL_ELEVATE(str(cmd.with_name("no-such-program-phonecam.exe")), "", "open", 5.0, None)
    assert missing[0] == "error" and missing[1] == 2          # ERROR_FILE_NOT_FOUND


def test_shell_execute_unavailable_off_windows(monkeypatch):
    monkeypatch.setattr(system, "IS_WINDOWS", False)
    with pytest.raises(system.ElevationUnavailable):
        REAL_ELEVATE("x.exe", "", "open", 1.0, None)


def test_message_boxes_are_never_shown_by_tests():
    with pytest.raises(AssertionError):
        system._message_box_w("t", "x", 0)


def test_ask_helpers_map_buttons(monkeypatch):
    monkeypatch.setattr(system, "IS_WINDOWS", True)
    for answer, expected in ((system.IDYES, "yes"), (system.IDNO, "no"), (system.IDCANCEL, "cancel")):
        monkeypatch.setattr(system, "_message_box_w", lambda t, x, f, a=answer: a)
        assert system.ask_yes_no_cancel("PhoneCam", "?") == expected
    monkeypatch.setattr(system, "_message_box_w", lambda t, x, f: system.IDCANCEL)
    assert system.ask_ok_cancel("PhoneCam", "?") is False

    def broken(*_a):
        raise OSError("no desktop")
    monkeypatch.setattr(system, "_message_box_w", broken)
    assert system.ask_yes_no_cancel("PhoneCam", "?") == "no"
    assert system.ask_ok_cancel("PhoneCam", "?") is True


# --------------------------------------------------------------------------- launcher / autostart

def _make_python(folder: Path, pythonw: bool) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "python.exe").write_bytes(b"")
    if pythonw:
        (folder / "pythonw.exe").write_bytes(b"")


@pytest.fixture
def fake_pythons(tmp_path, monkeypatch):
    base = tmp_path / "base"
    venv = tmp_path / "venv"
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.setattr(config, "PROJECT_DIR", project)      # runtime.app_dir() reads it
    monkeypatch.setattr(sys, "executable", str(venv / "Scripts" / "python.exe"))
    monkeypatch.setattr(sys, "_base_executable", str(base / "python.exe"), raising=False)
    monkeypatch.setattr(sys, "prefix", str(venv))
    monkeypatch.setattr(sys, "base_prefix", str(base))
    return base, venv, project


def test_launcher_uses_pythonw_when_base_has_one(fake_pythons):
    base, venv, project = fake_pythons
    _make_python(base, pythonw=True)
    _make_python(venv / "Scripts", pythonw=True)
    target, args, style = system.launcher_command()
    assert target == str(venv / "Scripts" / "pythonw.exe")
    assert args == f'"{project / "PhoneCam.pyw"}"'
    assert style == 1


def test_launcher_uses_minimized_python_without_base_pythonw(fake_pythons):
    """Cloud SDK Python: no pythonw.exe in the base, and the venv's copy is broken."""
    base, venv, project = fake_pythons
    _make_python(base, pythonw=False)
    _make_python(venv / "Scripts", pythonw=True)
    target, args, style = system.launcher_command()
    assert target == str(venv / "Scripts" / "python.exe")
    assert args == f'"{project / "PhoneCam.pyw"}"'
    assert style == 7


def test_launcher_without_venv(fake_pythons, monkeypatch):
    base, _venv, project = fake_pythons
    _make_python(base, pythonw=True)
    monkeypatch.setattr(sys, "executable", str(base / "python.exe"))
    monkeypatch.setattr(sys, "prefix", str(base))
    monkeypatch.setattr(sys, "_base_executable", str(base / "python.exe"), raising=False)
    target, _args, style = system.launcher_command()
    assert target == str(base / "pythonw.exe")
    assert style == 1


def test_set_autostart_creates_and_removes_shortcut(tmp_path, monkeypatch, fake_pythons):
    base, venv, project = fake_pythons
    _make_python(base, pythonw=False)
    _make_python(venv / "Scripts", pythonw=False)
    link = tmp_path / "Startup" / "PhoneCam.lnk"
    monkeypatch.setattr(system, "startup_shortcut_path", lambda: link)
    monkeypatch.setattr(system, "_ensure_icon", lambda: tmp_path / "PhoneCam.ico")
    monkeypatch.setattr(system, "IS_WINDOWS", True)

    def create(script: str):
        link.parent.mkdir(parents=True, exist_ok=True)
        link.write_bytes(b"lnk")
        return 0, "", ""

    fake = FakePowerShell([create])
    monkeypatch.setattr(system, "run_powershell", fake)

    assert system.autostart_enabled() is False
    ok, message = system.set_autostart(True)
    assert ok, message
    assert system.autostart_enabled() is True
    spec = json.loads(decode_b64_values(fake.scripts[0])[0])
    assert spec["link"] == str(link)
    assert spec["target"] == str(venv / "Scripts" / "python.exe")
    assert spec["args"] == f'"{project / "PhoneCam.pyw"}" --minimized'
    assert spec["style"] == 7
    assert spec["workdir"] == str(project)
    assert "WScript.Shell" in fake.scripts[0]

    ok, _ = system.set_autostart(False)
    assert ok
    assert not link.exists()
    assert system.autostart_enabled() is False
    assert len(fake.scripts) == 1          # removing needs no PowerShell


def test_set_autostart_reports_failure(tmp_path, monkeypatch, fake_pythons):
    base, venv, _ = fake_pythons
    _make_python(base, pythonw=False)
    _make_python(venv / "Scripts", pythonw=False)
    monkeypatch.setattr(system, "startup_shortcut_path", lambda: tmp_path / "S" / "PhoneCam.lnk")
    monkeypatch.setattr(system, "_ensure_icon", lambda: None)
    monkeypatch.setattr(system, "IS_WINDOWS", True)
    monkeypatch.setattr(system, "run_powershell", FakePowerShell([(1, "", "denied")]))
    ok, message = system.set_autostart(True)
    assert ok is False
    assert "couldn't" in message


def test_startup_shortcut_path_uses_appdata(monkeypatch, tmp_path):
    monkeypatch.setenv("APPDATA", str(tmp_path))
    assert system.startup_shortcut_path() == (
        tmp_path / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup" / "PhoneCam.lnk")


# --------------------------------------------------------------------------- firewall

PROGRAMS = [r"c:\python\python.exe", r"c:\python\pythonw.exe"]


def _rule(name="PhoneCam (TCP 8443)", action="Allow", enabled="True", profile="Any",
          protocol="TCP", ports=("8443",), program="Any"):
    return {"name": name, "enabled": enabled, "action": action, "profile": profile,
            "protocol": protocol, "ports": list(ports), "program": program}


@pytest.mark.parametrize("data, ok, needle", [
    ({"categories": ["Public"], "rules": [_rule()]}, True, "allowed"),
    ({"categories": ["Public"], "rules": [_rule(ports=["8000-9000"], profile="Private, Public")]}, True, "allowed"),
    ({"categories": ["Public"], "rules": []}, False, "Double-click Setup.cmd"),
    ({"categories": ["Public"], "rules": [_rule(ports=["9443"])]}, False, "doesn't cover port 8443"),
    ({"categories": ["Public"], "rules": [_rule(profile="Private")]}, False, "doesn't cover"),
    ({"categories": ["Public"], "rules": [_rule(enabled="False")]}, False, "Double-click Setup.cmd"),
    ({"categories": ["Public"], "rules": [_rule(protocol="UDP")]}, False, "doesn't cover"),
    ({"categories": ["Public"], "rules": [
        _rule(),
        _rule(name="python.exe", action="Block", ports=["Any"], program=r"C:\Python\python.exe")]},
     False, "blocking Python"),
    ({"categories": ["Public"], "rules": [
        _rule(name="python.exe", action="Block", ports=["Any"], enabled="False",
              program=r"C:\Python\python.exe"),
        _rule()]}, True, "allowed"),
    ({"categories": ["Public"], "rules": [
        _rule(name="python.exe", action="Allow", ports=["Any"], profile="Public",
              program=r"c:\python\python.exe")]}, True, "rule for Python"),
    ({"categories": ["Public"], "profiles": [{"name": "Public", "enabled": "False"}], "rules": []},
     True, "off"),
    ({"categories": ["DomainAuthenticated"], "rules": [_rule(profile="Domain")]}, True, "allowed"),
])
def test_evaluate_firewall(data, ok, needle):
    result = system.evaluate_firewall(data, 8443, PROGRAMS)
    assert result["ok"] is ok, result
    assert needle in result["message"]


def test_firewall_status_runs_in_background_and_caches(monkeypatch):
    monkeypatch.setattr(system, "IS_WINDOWS", True)
    release = threading.Event()
    calls = []

    def fake_check(port):
        calls.append(port)
        release.wait(5)
        return {"ok": True, "message": "fine"}

    monkeypatch.setattr(system, "_check_firewall", fake_check)
    start = time.perf_counter()
    assert system.firewall_status(8443) == {"ok": None, "message": "Checking…"}
    assert system.firewall_status(8443) == {"ok": None, "message": "Checking…"}
    assert time.perf_counter() - start < 0.1
    release.set()
    deadline = time.monotonic() + 3
    while system.firewall_status(8443)["ok"] is None and time.monotonic() < deadline:
        time.sleep(0.02)
    assert system.firewall_status(8443) == {"ok": True, "message": "fine"}
    assert calls == [8443]                     # one check, then cached for 60 s


def test_check_firewall_parses_powershell_json(monkeypatch):
    # PowerShell collapses 1-element arrays into plain values; that must still work.
    rule = _rule()
    rule["ports"] = "8443"
    data = {"categories": "Public", "profiles": [{"name": "Public", "enabled": "True"}],
            "rules": rule}
    fake = FakePowerShell([(0, json.dumps(data), "")])
    monkeypatch.setattr(system, "run_powershell", fake)
    result = system._check_firewall(8443)
    assert result["ok"] is True
    assert "Get-NetFirewallRule -DisplayName 'PhoneCam*'" in fake.scripts[0]


def test_check_firewall_handles_garbage(monkeypatch):
    monkeypatch.setattr(system, "run_powershell", FakePowerShell([(1, "oops", "err")]))
    assert system._check_firewall(8443)["ok"] is None
    monkeypatch.setattr(system, "run_powershell", FakePowerShell([None]))
    assert system._check_firewall(8443)["ok"] is None


# --------------------------------------------------------------------------- misc

def test_encode_ps_roundtrip():
    script = "Write-Output 'héllo' # ünïcode"
    assert base64.b64decode(system.encode_ps(script)).decode("utf-16-le") == script


def test_run_powershell_uses_encoded_command_without_window(monkeypatch):
    seen = {}

    def fake_run(args, timeout):
        seen["args"], seen["timeout"] = args, timeout
        return subprocess.CompletedProcess(args, 0, "\ufeffhi\n".encode("utf-8"), b"")

    monkeypatch.setattr(system, "_run", fake_run)
    monkeypatch.setattr(system, "IS_WINDOWS", True)
    code, out, _err = system.run_powershell("Write-Output hi", timeout=7)
    assert (code, out) == (0, "hi\n")
    args = seen["args"]
    assert args[1:4] == ["-NoProfile", "-NonInteractive", "-EncodedCommand"]
    assert "Write-Output hi" in base64.b64decode(args[4]).decode("utf-16-le")
    assert seen["timeout"] == 7


def test_real_run_helper_uses_create_no_window(monkeypatch):
    captured = {}

    def fake_subprocess_run(args, **kwargs):
        captured.update(kwargs)
        return subprocess.CompletedProcess(args, 0, b"", b"")

    monkeypatch.setattr(system, "IS_WINDOWS", True)
    monkeypatch.setattr(system.subprocess, "run", fake_subprocess_run)
    REAL_RUN(["x.exe"], 3)
    assert captured["creationflags"] & system.CREATE_NO_WINDOW
    assert captured["timeout"] == 3


def test_run_helper_never_raises(monkeypatch):
    def boom(*args, **kwargs):
        raise subprocess.TimeoutExpired("x", 1)

    monkeypatch.setattr(system.subprocess, "run", boom)
    assert REAL_RUN(["x.exe"], 1) is None

    def missing(*args, **kwargs):
        raise OSError("not found")

    monkeypatch.setattr(system.subprocess, "run", missing)
    assert REAL_RUN(["x.exe"], 1) is None


@pytest.mark.skipif(sys.platform != "win32", reason="Windows named mutex")
def test_single_instance_mutex():
    name = f"Local\\PhoneCamTest-{uuid.uuid4().hex}"
    first = system.acquire_single_instance(name)
    assert first is not None
    assert system.acquire_single_instance(name) is None
    first.release()
    again = system.acquire_single_instance(name)
    assert again is not None
    again.release()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows named mutex")
def test_single_instance_sees_a_mutex_it_may_only_synchronize():
    """Like the mutex of a PhoneCam running as administrator: a normal process may
    not open it with full access, so the old CreateMutexW call failed with
    "access denied" and a second copy started (RT-4 / SETUP-5)."""
    import ctypes
    from ctypes import wintypes

    class SecurityAttributes(ctypes.Structure):
        _fields_ = [("nLength", wintypes.DWORD), ("lpSecurityDescriptor", ctypes.c_void_p),
                    ("bInheritHandle", wintypes.BOOL)]

    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    convert = advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW
    convert.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p),
                        ctypes.c_void_p]
    convert.restype = wintypes.BOOL
    kernel32.CreateMutexW.restype = wintypes.HANDLE
    kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    sd = ctypes.c_void_p()
    assert convert("D:(A;;0x00100000;;;WD)", 1, ctypes.byref(sd), None)   # SYNCHRONIZE only
    sa = SecurityAttributes(ctypes.sizeof(SecurityAttributes), sd, False)
    name = f"Local\\PhoneCamTest-{uuid.uuid4().hex}"
    held = kernel32.CreateMutexW(ctypes.byref(sa), False, name)
    assert held
    try:
        refused = kernel32.CreateMutexW(None, False, name)     # the old call
        assert not refused and ctypes.get_last_error() == 5
        assert system.acquire_single_instance(name) is None      # seen as "already running"
    finally:
        kernel32.CloseHandle(held)
        kernel32.LocalFree(sd)


def test_single_instance_access_denied_means_running(monkeypatch):
    import ctypes
    errors = [5, 87]

    class FakeKernel32:
        def CreateMutexExW(self, attributes, name, flags, access):
            assert access == system.SYNCHRONIZE and flags == 0
            ctypes.set_last_error(errors.pop(0))
            return None

        def CloseHandle(self, handle):
            return True

    monkeypatch.setattr(system, "_kernel32", lambda: FakeKernel32())
    monkeypatch.setattr(system, "IS_WINDOWS", True)
    assert system.acquire_single_instance("Local\\x") is None               # access denied
    lock = system.acquire_single_instance("Local\\x")                       # other error:
    assert lock is not None                                                 # run anyway


def test_open_app_window_prefers_edge(monkeypatch, tmp_path):
    launched = []
    monkeypatch.setattr(system, "find_edge", lambda: r"C:\Edge\msedge.exe")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(system.subprocess, "Popen", lambda args, **kw: launched.append(args))
    monkeypatch.setattr(system.webbrowser, "open", lambda url: pytest.fail("should use Edge"))
    system.open_app_window("http://127.0.0.1:5000/?k=abc")
    args = launched[0]
    assert args[0] == r"C:\Edge\msedge.exe"
    assert "--app=http://127.0.0.1:5000/?k=abc" in args
    assert f"--user-data-dir={tmp_path / 'PhoneCam' / 'panel-browser'}" in args
    assert "--window-size=1040,780" in args


def test_open_app_window_falls_back_to_browser(monkeypatch):
    opened = []
    monkeypatch.setattr(system, "find_edge", lambda: None)
    monkeypatch.setattr(system.webbrowser, "open", lambda url: opened.append(url))
    system.open_app_window("http://127.0.0.1:5000/")
    assert opened == ["http://127.0.0.1:5000/"]


# =========================================================================== in-app setup / uninstall
#
# Nothing below elevates, changes the firewall or the registry, or creates real
# shortcuts: elevation is either PHONECAM_FAKE_ELEVATION or a FakeElevate, and every
# non-administrator change goes through mocks or UserChanges' pretend mode.
# PowerShell is started only to PARSE generated scripts, and to run the hash-pinning
# stub on a harmless script without elevation (like tests/test_scripts.py does).

HAS_POWERSHELL = sys.platform == "win32" and shutil.which("powershell.exe") is not None
needs_powershell = pytest.mark.skipif(not HAS_POWERSHELL, reason="needs Windows PowerShell")

# A folder name with a space, a straight apostrophe, a curly one and a non-ASCII letter.
ODD_DIR = "Phone Cam's caf\u00e9 \u2019x\u2019"


def ps_subprocess(args: list[str], timeout: float = 120.0) -> subprocess.CompletedProcess:
    return subprocess.run(["powershell.exe", *args], capture_output=True, timeout=timeout,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def inspect_ps_script(script: str, tmp_path: Path) -> dict:
    """Parse ``script`` with Windows PowerShell's own parser (nothing runs) and return
    the parse errors, the commands it calls, and the string values assigned to its
    top-level variables."""
    path = tmp_path / f"inspect-{uuid.uuid4().hex}.ps1"
    path.write_bytes(b"\xef\xbb\xbf" + script.encode("utf-8"))
    code = (
        "[Console]::OutputEncoding = [Text.Encoding]::UTF8\n"
        "$t = $null; $e = $null\n"
        "$ast = [System.Management.Automation.Language.Parser]::ParseFile("
        f"{system.ps_literal(str(path))}, [ref]$t, [ref]$e)\n"
        "$values = @{}\n"
        "foreach ($a in $ast.EndBlock.Statements) {\n"
        "    if ($a -isnot [System.Management.Automation.Language.AssignmentStatementAst]) { continue }\n"
        "    $strings = @($a.Right.FindAll({ param($n) $n -is "
        "[System.Management.Automation.Language.StringConstantExpressionAst] }, $true) | "
        "ForEach-Object { $_.Value })\n"
        "    $values[$a.Left.Extent.Text.TrimStart('$')] = @{ text = $a.Right.Extent.Text; strings = $strings }\n"
        "}\n"
        "$cmds = @($ast.FindAll({ param($n) $n -is [System.Management.Automation.Language.CommandAst] }, "
        "$true) | ForEach-Object { $_.GetCommandName() })\n"
        "ConvertTo-Json -Depth 6 -Compress -InputObject @{ errors = @($e | ForEach-Object { $_.Message }); "
        "commands = $cmds; values = $values }\n"
    )
    result = ps_subprocess(["-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                            "-EncodedCommand", system.encode_ps(code)])
    assert result.returncode == 0, result.stderr.decode("utf-8", "replace")
    return json.loads(result.stdout.decode("utf-8-sig"))


def _strings(info: dict, name: str) -> list[str]:
    value = info["values"][name]["strings"]
    return value if isinstance(value, list) else [value]


def _errors(info: dict) -> list:
    value = info.get("errors") or []
    return value if isinstance(value, list) else [value]


@pytest.fixture
def frozen_exe(tmp_path, monkeypatch):
    """Pretend to be PhoneCam.exe in a folder with an awkward name."""
    folder = tmp_path / ODD_DIR
    folder.mkdir()
    exe = folder / "PhoneCam.exe"
    exe.write_bytes(b"MZ" + b"\0" * 4096)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(exe))
    return exe


@pytest.fixture
def links(tmp_path, monkeypatch):
    """Shortcut locations redirected into tmp."""
    paths = {"start_menu": tmp_path / "Start" / "PhoneCam.lnk",
             "desktop": tmp_path / "Desktop" / "PhoneCam.lnk",
             "startup": tmp_path / "Startup" / "PhoneCam.lnk"}
    monkeypatch.setattr(system, "shortcut_paths", lambda: dict(paths))
    monkeypatch.setattr(system, "startup_shortcut_path", lambda: paths["startup"])
    return paths


@pytest.fixture
def no_real_changes(monkeypatch):
    """Any real change attempted by code under test fails the test."""
    def forbidden(name):
        def fail(*_a, **_k):
            raise AssertionError(f"tests must not call {name}")
        return fail
    for name in ("create_shortcut", "remove_phonecam_shortcuts", "set_uninstall_entry",
                 "remove_uninstall_entry", "stop_panel_browser", "remove_folder"):
        monkeypatch.setattr(system, name, forbidden(name))


def scan(rules=(), categories=("Public",)) -> dict:
    return {"categories": list(categories), "profiles": [{"name": "Public", "enabled": "True"}],
            "rules": list(rules)}


def group_rule(program, port=8443, **overrides) -> dict:
    rule = {"id": "{x}", "name": "PhoneCam - phone camera link", "group": "PhoneCam",
            "enabled": "True", "direction": "Inbound", "action": "Allow", "profile": "Any",
            "protocol": "TCP", "ports": [str(port)], "remote": ["LocalSubnet"], "program": program}
    rule.update(overrides)
    return rule


def block_rule(program) -> dict:
    return {"name": "PhoneCam.exe", "group": "", "enabled": "True", "direction": "Inbound",
            "action": "Block", "profile": "Public", "protocol": "TCP", "ports": ["Any"],
            "remote": ["Any"], "program": program}


# --------------------------------------------------------------------------- quoting / stub

def test_ps_literal_doubles_every_kind_of_single_quote():
    assert system.ps_literal("a'b") == "'a''b'"
    assert system.ps_literal("x\u2019y\u2018z\u201a\u201b") == \
        "'x\u2019\u2019y\u2018\u2018z\u201a\u201a\u201b\u201b'"
    assert system.ps_literal("$env:x `n") == "'$env:x `n'"     # no expansion in '...'


def test_elevation_stub_pins_modules_and_hash(tmp_path):
    stub = system.build_elevation_stub(str(tmp_path / "it's.ps1"), "ab" * 32)
    assert stub.startswith("$env:PSModulePath=$PSHOME+'\\Modules';")
    assert "it''s.ps1" in stub
    assert "if($h -ne '" + "AB" * 32 + "'){exit 97}" in stub
    with pytest.raises(ValueError):
        system.build_elevation_stub("x.ps1", "not-a-hash")


def test_elevated_parameters_stay_short_for_long_paths(tmp_path):
    long_path = str(tmp_path / ("d" * 120) / ODD_DIR / "phonecam-admin.ps1")
    params = system.elevated_file_parameters(long_path, b"exit 0")
    assert params.startswith("-NoProfile -NonInteractive -ExecutionPolicy Bypass -WindowStyle Hidden "
                             "-EncodedCommand ")
    assert len(params) < 2048
    assert params.isascii()


@needs_powershell
def test_elevation_stub_runs_only_the_exact_bytes(tmp_path):
    """Run the stub WITHOUT elevation on a harmless script: it returns the script's exit
    code, and 97 when the file changed after the hash was taken."""
    work = tmp_path / ODD_DIR
    work.mkdir()
    script = work / "phonecam-admin.ps1"
    data = "# caf\u00e9\nexit 42\n".encode("utf-8")
    script.write_bytes(data)
    args = system.elevated_file_parameters(str(script), data).split(" ")
    assert ps_subprocess(args).returncode == 42
    script.write_bytes(b"exit 43\n")
    assert ps_subprocess(args).returncode == system.EXIT_TAMPERED


# --------------------------------------------------------------------------- admin scripts

def test_setup_admin_script_contents(frozen_exe):
    script = system.build_setup_admin_script(8443, [str(frozen_exe)], remove_block_rules=True,
                                             camera_name=system.PHONECAM_CAMERA_NAME)
    first_code = [line for line in script.split("\n") if line and not line.startswith("#")][0]
    assert first_code == "$env:PSModulePath = $PSHOME + '\\Modules'"
    assert "Import-Module ($PSHOME + '\\Modules\\NetSecurity\\NetSecurity.psd1')" in script
    assert "$Port = 8443\n" in script
    assert system.ps_literal(str(frozen_exe)) in script
    assert "$RemoveBlockRules = $true" in script
    assert ("-Direction Inbound -Action Allow -Protocol TCP -LocalPort $Port "
            "-RemoteAddress LocalSubnet") in script
    assert "-Profile Any -Program $program -Enabled True" in script
    assert "-Group 'PhoneCam'" in script
    assert "$CameraName = 'Phone Camera (PhoneCam)'" in script
    # Only the embedded paths can be non-ASCII; the template itself is pure ASCII.
    plain = system.build_setup_admin_script(1, [r"C:\P\PhoneCam.exe"], remove_block_rules=False)
    assert plain.isascii()
    assert "$RemoveBlockRules = $false" in plain and "$CameraName = ''" in plain


@pytest.mark.parametrize("port, programs, camera", [
    (0, ["C:\\a.exe"], ""),
    (70000, ["C:\\a.exe"], ""),
    (8443, [], ""),
    (8443, ["C:\\a\nb.exe"], ""),
    (8443, ["C:\\a.exe"], "x\ny"),
])
def test_setup_admin_script_refuses_odd_values(port, programs, camera):
    with pytest.raises(ValueError):
        system.build_setup_admin_script(port, programs, remove_block_rules=True,
                                        camera_name=camera)


@needs_powershell
def test_setup_admin_script_parses_with_exact_rules_and_paths(frozen_exe, tmp_path):
    other = str(tmp_path / ODD_DIR / "pythonw.exe")
    script = system.build_setup_admin_script(18443, [str(frozen_exe), other],
                                             remove_block_rules=True,
                                             camera_name=system.PHONECAM_CAMERA_NAME)
    info = inspect_ps_script(script, tmp_path)
    assert _errors(info) == []
    assert _strings(info, "Programs") == [str(frozen_exe), other]     # quotes survive exactly
    assert info["values"]["Port"]["text"] == "18443"
    assert info["values"]["RemoveBlockRules"]["text"] == "$true"
    assert _strings(info, "CameraName") == ["Phone Camera (PhoneCam)"]
    commands = info["commands"]
    assert commands.count("New-NetFirewallRule") == 1                  # once, in the loop
    assert "Remove-NetFirewallRule" in commands
    assert "Set-NetFirewallRule" not in commands and "Disable-NetFirewallRule" not in commands
    assert "New-ItemProperty" in commands
    for forbidden in ("Invoke-WebRequest", "Invoke-Expression", "Start-Process", "iex"):
        assert forbidden not in commands


@needs_powershell
def test_uninstall_admin_script_parses(tmp_path):
    ids = ["USB\\VID_13D3&PID_56D3&MI_00\\6&114757E0&0&0000"]
    script = system.build_uninstall_admin_script("My cam's name", ids)
    info = inspect_ps_script(script, tmp_path)
    assert _errors(info) == []
    assert _strings(info, "CameraName") == ["My cam's name"]
    assert _strings(info, "CameraIds") == ids
    assert "Remove-NetFirewallRule" in info["commands"]
    assert "Enable-PnpDevice" in info["commands"]
    assert "PnpDevice.psd1" in script
    bare = system.build_uninstall_admin_script("", [])
    assert "PnpDevice.psd1" not in bare and bare.isascii()
    assert _errors(inspect_ps_script(bare, tmp_path)) == []


def test_uninstall_admin_script_refuses_odd_device_ids():
    with pytest.raises(ValueError):
        system.build_uninstall_admin_script("", ["USB\\x'; Remove-Item C:\\ -Recurse; '"])


def test_exit_code_decoding():
    assert system.decode_setup_exit_code(None) is None
    assert system.decode_setup_exit_code(1) is None                        # no marker bit
    code = 0x10000000 | 1 | 2 | (2 << 2) | (3 << 4) | (1 << 12) | (4 << 16)
    assert system.decode_setup_exit_code(code) == {
        "firewall_ok": True, "camera_ok": True, "camera_keys": 2, "blocks_removed": 3,
        "blocks_failed": 1, "old_removed": 4}
    code = 0x10000000 | 2 | (5 << 4) | (1 << 12)
    assert system.decode_uninstall_exit_code(code) == {
        "firewall_ok": False, "camera_ok": True, "camera_keys": 0, "rules_removed": 5,
        "cameras_failed": 1}
    assert system.decode_uninstall_exit_code(97) is None


# --------------------------------------------------------------------------- elevation

@pytest.mark.parametrize("raw, mode", [(None, None), ("", None), ("ok", "ok"), ("PLAN", "plan"),
                                       ("decline", "decline"), ("yes-please", "decline")])
def test_fake_elevation_mode(monkeypatch, raw, mode):
    if raw is None:
        monkeypatch.delenv(system.FAKE_ELEVATION_ENV, raising=False)
    else:
        monkeypatch.setenv(system.FAKE_ELEVATION_ENV, raw)
    assert system.fake_elevation_mode() == mode


def test_run_elevated_script_fake_modes(monkeypatch, tmp_path):
    monkeypatch.setenv(system.FAKE_ELEVATION_ENV, "decline")
    assert system.run_elevated_script("exit 1", success_code=5) == ("cancelled", None)
    monkeypatch.setenv(system.FAKE_ELEVATION_ENV, "ok")
    assert system.run_elevated_script("exit 1", success_code=5) == ("ok", 5)
    assert not list((tmp_path / "data").glob("admin-plan-*"))
    monkeypatch.setenv(system.FAKE_ELEVATION_ENV, "plan")
    assert system.run_elevated_script("# caf\u00e9\nexit 1", success_code=7) == ("ok", 7)
    assert system.run_elevated_script("exit 2", success_code=7) == ("ok", 7)
    first = (tmp_path / "data" / "admin-plan-1.ps1").read_bytes()
    assert first.startswith(b"\xef\xbb\xbf")             # BOM: PowerShell 5.1 reads it as UTF-8
    assert first[3:].decode("utf-8") == "# caf\u00e9\nexit 1"
    assert (tmp_path / "data" / "admin-plan-2.ps1").is_file()


def test_run_elevated_script_real_path(elevate, monkeypatch):
    seen = {}

    def fake(file, parameters, verb="runas", timeout_s=0.0, hwnd=None):
        stub = base64.b64decode(parameters.rsplit(" ", 1)[1]).decode("utf-16-le")
        path = re.search(r"ReadAllBytes\('(.+?)'\);", stub).group(1).replace("''", "'")
        seen.update(stub=stub, path=path, data=Path(path).read_bytes(), verb=verb, hwnd=hwnd,
                    file=file, parameters=parameters)
        return "ok", 0x10000003

    monkeypatch.setattr(system, "_shell_execute_and_wait", fake)
    status = system.run_elevated_script("exit 3", success_code=1, confirm_text="Windows will ask")
    assert status == ("ok", 0x10000003)
    assert elevate.boxes and elevate.boxes[0][0] == "Windows will ask"  # PhoneCam's box first
    assert seen["verb"] == "runas" and seen["hwnd"] == 0x1234
    assert seen["file"].lower().endswith("powershell.exe")
    assert seen["data"] == b"exit 3"
    assert hashlib.sha256(b"exit 3").hexdigest().upper() in seen["stub"]
    assert seen["parameters"].startswith("-NoProfile -NonInteractive -ExecutionPolicy Bypass "
                                         "-WindowStyle Hidden -EncodedCommand ")
    assert not Path(seen["path"]).exists()              # the temp folder is removed afterwards


def test_run_elevated_script_outcomes(elevate, monkeypatch):
    elevate.results = [("ok", system.ERROR_CANCELLED), ("ok", 97), ("timeout", None)]
    assert system.run_elevated_script("x", success_code=1) == ("cancelled", None)
    assert system.run_elevated_script("x", success_code=1) == ("tampered", 97)
    assert system.run_elevated_script("x", success_code=1) == ("timeout", None)
    assert elevate.boxes == []                           # no confirm_text: no box
    monkeypatch.setattr(system, "_message_box_w", lambda t, x, f: system.IDCANCEL)
    assert system.run_elevated_script("x", success_code=1, confirm_text="?") == ("declined", None)
    assert len(elevate.calls) == 3


def test_run_elevated_script_start_process_fallback(elevate, monkeypatch):
    elevate.results = [system.ElevationUnavailable("no ctypes")]
    fake = FakePowerShell([(0x10000001, "", "")])
    monkeypatch.setattr(system, "run_powershell", fake)
    assert system.run_elevated_script("x", success_code=1) == ("ok", 0x10000001)
    assert "-Verb RunAs" in fake.scripts[0]


# --------------------------------------------------------------------------- dialogs

def test_scripted_dialogs_answer_in_order_and_log(monkeypatch, tmp_path):
    monkeypatch.setenv(system.TEST_DIALOGS_ENV, "no, yes ,cancel")
    assert system.ask_yes_no("PhoneCam", "first?") is False
    assert system.ask_yes_no("PhoneCam", "second?", default_no=True) is True
    assert system.ask_ok_cancel("PhoneCam", "third?") is False          # "cancel"
    assert system.ask_yes_no_cancel("PhoneCam", "fourth?") == "yes"     # list used up: default
    system.message_box("PhoneCam", "done", True)
    log = [json.loads(line) for line in
           (tmp_path / "data" / "dialogs.log").read_text(encoding="utf-8").splitlines()]
    assert [e["kind"] for e in log] == ["yes_no", "yes_no", "ok_cancel", "yes_no_cancel", "error"]
    assert [e["answer"] for e in log] == ["no", "yes", "cancel", "yes", ""]
    assert log[0]["text"] == "first?" and log[-1]["text"] == "done"


def test_fake_elevation_implies_scripted_dialogs(monkeypatch):
    monkeypatch.setenv(system.FAKE_ELEVATION_ENV, "ok")
    assert system.scripted_dialogs() is True
    assert system.ask_yes_no("PhoneCam", "?", default_no=True) is False   # default: No
    assert system.ask_yes_no("PhoneCam", "?") is True


def test_ask_yes_no_real_box_flags(monkeypatch):
    monkeypatch.setattr(system, "IS_WINDOWS", True)
    seen = []
    monkeypatch.setattr(system, "_message_box_w", lambda t, x, f: seen.append(f) or system.IDNO)
    assert system.ask_yes_no("PhoneCam", "?", default_no=True) is False
    assert seen[0] & system.MB_YESNO and seen[0] & system.MB_DEFBUTTON2


# --------------------------------------------------------------------------- setup status

def test_evaluate_setup_strict_and_lenient(frozen_exe):
    exe = str(frozen_exe)
    ok = system.evaluate_setup(scan([group_rule(exe)]), 8443)
    assert ok["known"] and ok["firewall_ok"] is True and ok["phone_can_connect"] is True
    assert ok["programs"] == [exe] and ok["block_rules"] == [] and ok["group_rules"] == 1

    wide = system.evaluate_setup(scan([group_rule(exe, remote=["Any"])]), 8443)
    assert wide["firewall_ok"] is False                   # not exactly PhoneCam's rule

    other_port = system.evaluate_setup(scan([group_rule(exe, port=9000)]), 8443)
    assert other_port["firewall_ok"] is False and other_port["phone_can_connect"] is False

    blocked = system.evaluate_setup(scan([group_rule(exe), block_rule(exe.upper())]), 8443)
    assert blocked["firewall_ok"] is True
    assert blocked["phone_can_connect"] is False
    assert blocked["block_rules"] == [{"name": "PhoneCam.exe", "program": exe.upper()}]
    assert "PhoneCam" in blocked["message"]

    assert system.evaluate_setup(None, 8443)["known"] is False


def test_firewall_message_points_at_finish_setup_when_frozen(frozen_exe):
    result = system.evaluate_firewall(scan([]), 8443, [str(frozen_exe).lower()])
    assert result["ok"] is False
    assert "Click Finish setup in the PhoneCam window" in result["message"]
    assert "Setup.cmd" not in result["message"]


def test_setup_status_sync_and_cache(frozen_exe, links, monkeypatch):
    monkeypatch.setattr(system, "IS_WINDOWS", True)
    monkeypatch.setattr(system, "scan_firewall",
                        lambda max_age=None: scan([group_rule(str(frozen_exe))]))
    monkeypatch.setattr(system, "read_camera_names", lambda: ("OBS Virtual Camera", None))
    links["start_menu"].parent.mkdir(parents=True)
    links["start_menu"].write_bytes(b"lnk")
    status = system.setup_status_sync(8443, timeout=5)
    assert status["firewall_ok"] is True and status["camera_name"] == "OBS Virtual Camera"
    assert status["shortcuts"] == {"start_menu": True, "desktop": False, "startup": False}
    assert system.setup_status(8443)["firewall_ok"] is True     # served from the cache
    assert system.firewall_status(8443)["ok"] is True            # primed for the panel row


def test_setup_status_sync_times_out(monkeypatch):
    monkeypatch.setattr(system, "IS_WINDOWS", True)
    release = threading.Event()
    monkeypatch.setattr(system, "_check_setup", lambda port, max_age=None: release.wait(5) or {})
    start = time.monotonic()
    status = system.setup_status_sync(8443, timeout=0.2)
    release.set()
    assert time.monotonic() - start < 2
    assert status["known"] is False and status["phone_can_connect"] is None


def test_setup_needed(frozen_exe, monkeypatch):
    good = {"known": True, "firewall_ok": True, "phone_can_connect": True, "block_rules": []}
    cfg = config.Config()
    assert system.setup_needed(good, cfg)[0] is True               # never set up (version 0)
    cfg.setup_version, cfg.setup_program = system.SETUP_VERSION, str(frozen_exe)
    assert system.setup_needed(good, cfg) == (False, "")
    cfg.setup_program = r"C:\Old place\PhoneCam.exe"
    needed, reason = system.setup_needed(good, cfg)
    assert needed and "moved" in reason
    cfg.setup_program = str(frozen_exe)
    assert system.setup_needed(dict(good, firewall_ok=False, phone_can_connect=False), cfg)[0]
    assert system.setup_needed(dict(good, block_rules=[{"name": "x", "program": "y"}]), cfg)[0]
    assert system.setup_needed({"known": False}, cfg) == (False, "")
    # Setup renamed the camera, then an OBS Studio update put the old name back.
    cfg.camera_original_name = "OBS Virtual Camera"
    assert system.setup_needed(dict(good, camera_name=system.PHONECAM_CAMERA_NAME), cfg) == (False, "")
    needed, reason = system.setup_needed(dict(good, camera_name="OBS Virtual Camera"), cfg)
    assert needed and "OBS Studio" in reason and system.PHONECAM_CAMERA_NAME in reason
    assert system.setup_needed(dict(good, camera_name=None), cfg) == (False, "")   # OBS removed
    cfg.camera_original_name = ""                                      # the user didn't rename it
    assert system.setup_needed(dict(good, camera_name="OBS Virtual Camera"), cfg) == (False, "")
    monkeypatch.delattr(sys, "frozen")
    assert system.setup_needed(good, config.Config()) == (False, "")  # source: firewall only


# --------------------------------------------------------------------------- run_setup

@pytest.fixture
def setup_env(frozen_exe, links, monkeypatch):
    """Windows with no PhoneCam rule yet and the OBS camera installed (both views)."""
    monkeypatch.setattr(system, "IS_WINDOWS", True)
    state = {"scan": scan([]), "names": ("OBS Virtual Camera", "OBS Virtual Camera")}
    monkeypatch.setattr(system, "scan_firewall", lambda max_age=None: state["scan"])
    monkeypatch.setattr(system, "read_camera_names", lambda: state["names"])
    return state


def test_run_setup_plan_mode_records_everything(setup_env, frozen_exe, links, monkeypatch,
                                                tmp_path, no_real_changes):
    monkeypatch.setenv(system.FAKE_ELEVATION_ENV, "plan")
    result = system.run_setup(18443, rename_camera=True, desktop_shortcut=True)
    assert result.ok, result.message
    assert result.fake and result.admin_step
    assert result.camera_original_name == "OBS Virtual Camera"
    # The app now behaves as if the camera had been renamed (no "Finish setup" card again).
    assert result.status["camera_name"] == system.PHONECAM_CAMERA_NAME
    cfg = config.Config(setup_version=system.SETUP_VERSION, setup_program=str(frozen_exe),
                        camera_original_name=result.camera_original_name)
    assert system.setup_needed(result.status, cfg) == (False, "")
    assert "Setup is finished" in result.message
    data = tmp_path / "data"
    admin = (data / "admin-plan-1.ps1").read_text(encoding="utf-8-sig")
    assert "$Port = 18443\n" in admin
    assert f"$Programs = @({system.ps_literal(str(frozen_exe))})" in admin
    assert "$RemoveBlockRules = $true" in admin
    assert "$CameraName = 'Phone Camera (PhoneCam)'" in admin
    plan = json.loads((data / "user-plan-1.json").read_text(encoding="utf-8"))
    assert plan["purpose"] == "setup"
    made = [a for a in plan["actions"] if a["action"] == "create_shortcut"]
    assert [a["path"] for a in made] == [str(links["start_menu"]), str(links["desktop"])]
    assert made[0]["target"] == str(frozen_exe) and made[0]["arguments"] == ""
    assert made[0]["workdir"] == str(frozen_exe.parent)
    reg = [a for a in plan["actions"] if a["action"] == "set_registry_key"][0]
    assert reg["key"] == "HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\PhoneCam"
    values = reg["values"]
    assert values["UninstallString"] == f'"{frozen_exe}" --uninstall'
    assert values["DisplayIcon"] == str(frozen_exe)
    assert values["InstallLocation"] == str(frozen_exe.parent)
    assert values["NoModify"] == 1 and values["NoRepair"] == 1
    assert values["DisplayName"] == "PhoneCam" and values["Publisher"] == "PhoneCam"
    assert values["DisplayVersion"]
    # The app now behaves as if the firewall were ready (pretend setup).
    assert system.setup_status_sync(18443, timeout=5)["phone_can_connect"] is True


def test_run_setup_without_options(setup_env, frozen_exe, links, monkeypatch, tmp_path,
                                   no_real_changes):
    monkeypatch.setenv(system.FAKE_ELEVATION_ENV, "plan")
    result = system.run_setup(8443, rename_camera=False, desktop_shortcut=False)
    assert result.ok
    admin = (tmp_path / "data" / "admin-plan-1.ps1").read_text(encoding="utf-8-sig")
    assert "$CameraName = ''" in admin
    plan = json.loads((tmp_path / "data" / "user-plan-1.json").read_text(encoding="utf-8"))
    assert [a["path"] for a in plan["actions"] if a["action"] == "create_shortcut"] == [
        str(links["start_menu"])]


def test_run_setup_declined_changes_nothing(setup_env, monkeypatch, tmp_path, no_real_changes):
    monkeypatch.setenv(system.FAKE_ELEVATION_ENV, "decline")
    result = system.run_setup(8443)
    assert not result.ok and result.cancelled
    assert result.message == system.UAC_CANCELLED_MESSAGE
    assert not list((tmp_path / "data").glob("user-plan-*"))
    assert system._fake_setup_done is False


def test_run_setup_real_flow_with_mocks(setup_env, frozen_exe, links, monkeypatch):
    """Not pretend: elevation and the non-admin helpers are mocked one level down."""
    calls = {"shortcuts": [], "entry": None}

    def elevated(script, success_code, confirm_text=None):
        assert confirm_text and "click Yes" in confirm_text and "Windows PowerShell" in confirm_text
        calls["script"] = script
        setup_env["scan"] = scan([group_rule(str(frozen_exe))])       # the rule now exists
        setup_env["names"] = (system.PHONECAM_CAMERA_NAME, system.PHONECAM_CAMERA_NAME)
        return "ok", 0x10000000 | 1 | 2 | (2 << 2)

    def shortcut(link, minimized=False):
        calls["shortcuts"].append((link, minimized))
        return True

    def entry(values):
        calls["entry"] = values
        return True

    monkeypatch.setattr(system, "run_elevated_script", elevated)
    monkeypatch.setattr(system, "create_shortcut", shortcut)
    monkeypatch.setattr(system, "set_uninstall_entry", entry)
    result = system.run_setup(8443, rename_camera=True, desktop_shortcut=False)
    assert result.ok and result.firewall_ok and result.camera_renamed, result.message
    assert result.registered and not result.fake
    assert result.camera_original_name == "OBS Virtual Camera"
    assert calls["shortcuts"] == [(links["start_menu"], False)]
    assert calls["entry"]["UninstallString"] == f'"{frozen_exe}" --uninstall'
    assert 'Video apps now list the camera as "Phone Camera (PhoneCam)"' in result.message
    assert "PhoneCam is in the Start menu." in result.message


def test_run_setup_reuses_a_recent_needed_status(setup_env, frozen_exe, links, monkeypatch):
    """The panel's recent "setup needed" result saves one slow scan; the check after the
    administrator step is always fresh."""
    scans = []
    monkeypatch.setattr(system, "scan_firewall",
                        lambda max_age=None: scans.append(max_age) or setup_env["scan"])
    system._setup_cache[8443] = (time.monotonic(), dict(
        system.evaluate_setup(scan([]), 8443), camera_name="OBS Virtual Camera"))

    def elevated(script, success_code, confirm_text=None):
        setup_env["scan"] = scan([group_rule(str(frozen_exe))])
        return "ok", 0x10000003

    monkeypatch.setattr(system, "run_elevated_script", elevated)
    monkeypatch.setattr(system, "create_shortcut", lambda link, minimized=False: True)
    monkeypatch.setattr(system, "set_uninstall_entry", lambda values: True)
    result = system.run_setup(8443, rename_camera=False, desktop_shortcut=False)
    assert result.ok, result.message
    assert scans == [0]                                    # only the fresh check afterwards
    # A cached "all fine" is never trusted to skip the administrator step.
    scans.clear()
    system._setup_cache[8443] = (time.monotonic(), dict(
        system.evaluate_setup(scan([group_rule(str(frozen_exe))]), 8443)))
    setup_env["scan"] = scan([])
    system.run_setup(8443, rename_camera=False, desktop_shortcut=False)
    assert scans[0] == 0


def test_run_setup_refreshes_an_existing_startup_shortcut(setup_env, frozen_exe, links,
                                                          monkeypatch):
    setup_env["scan"] = scan([group_rule(str(frozen_exe))])
    links["startup"].parent.mkdir(parents=True)
    links["startup"].write_bytes(b"old")
    made = []
    monkeypatch.setattr(system, "create_shortcut",
                        lambda link, minimized=False: made.append((link, minimized)) or True)
    monkeypatch.setattr(system, "set_uninstall_entry", lambda values: True)
    monkeypatch.setattr(system, "run_elevated_script",
                        lambda *a, **k: pytest.fail("no UAC prompt needed"))
    result = system.run_setup(8443, rename_camera=False, desktop_shortcut=False)
    assert result.ok and not result.admin_step
    assert made == [(links["start_menu"], False), (links["startup"], True)]


def test_run_setup_reports_failures_plainly(setup_env, frozen_exe, links, monkeypatch):
    monkeypatch.setattr(system, "run_elevated_script", lambda *a, **k: ("ok", 0x10000002))
    monkeypatch.setattr(system, "create_shortcut", lambda link, minimized=False: False)
    monkeypatch.setattr(system, "set_uninstall_entry", lambda values: True)
    result = system.run_setup(8443, rename_camera=False, desktop_shortcut=True)
    assert not result.ok
    assert "Windows Firewall didn't accept PhoneCam's rule" in result.message
    assert "couldn't add its shortcut to the Start menu and the desktop" in result.message

    for status, needle in ((("timeout", None), "took too long"), (("tampered", 97), "changed"),
                           (("error", None), "didn't finish"), (("declined", None), "Cancelled")):
        monkeypatch.setattr(system, "run_elevated_script", lambda *a, s=status, **k: s)
        result = system.run_setup(8443)
        assert not result.ok and needle in result.message, result.message


def test_run_setup_never_raises(setup_env, monkeypatch):
    def boom(*_a, **_k):
        raise RuntimeError("unexpected")
    monkeypatch.setattr(system, "build_setup_admin_script", boom)
    result = system.run_setup(8443)
    assert not result.ok and "Something went wrong" in result.message


def test_run_setup_from_source_leaves_python_block_rules(setup_env, links, monkeypatch, tmp_path):
    monkeypatch.delattr(sys, "frozen")
    base = tmp_path / "py"
    base.mkdir()
    (base / "python.exe").write_bytes(b"")
    python = str(base / "python.exe")
    monkeypatch.setattr(sys, "executable", python)
    monkeypatch.setattr(sys, "_base_executable", python, raising=False)
    monkeypatch.setattr(sys, "prefix", str(base))
    monkeypatch.setattr(sys, "base_prefix", str(base))
    block = block_rule(python)
    setup_env["scan"] = scan([block])

    def elevated(script, success_code, confirm_text=None):
        assert "$RemoveBlockRules = $false" in script
        setup_env["scan"] = scan([block, group_rule(python)])
        return "ok", 0x10000003

    monkeypatch.setattr(system, "run_elevated_script", elevated)
    monkeypatch.setattr(system, "create_shortcut", lambda link, minimized=False: True)
    monkeypatch.setattr(system, "set_uninstall_entry", lambda v: pytest.fail("frozen only"))
    result = system.run_setup(8443, rename_camera=False, desktop_shortcut=False)
    assert not result.ok and result.firewall_ok
    assert "Double-click Setup.cmd" in result.message and "block Python" in result.message


# --------------------------------------------------------------------------- uninstall

@pytest.fixture
def uninstall_env(setup_env, frozen_exe, monkeypatch):
    monkeypatch.setattr(system, "list_builtin_cameras", lambda max_age=None: [])
    setup_env["names"] = (system.PHONECAM_CAMERA_NAME, None)
    setup_env["scan"] = scan([group_rule(str(frozen_exe))])
    monkeypatch.setattr(system, "count_group_rules", lambda programs=None: sum(
        1 for r in setup_env["scan"]["rules"] if r.get("group") == system.FIREWALL_GROUP))
    cfg = config.Config()
    cfg.setup_version, cfg.setup_program = 1, str(frozen_exe)
    cfg.camera_original_name = "My Cam"
    config.save_config(cfg)
    return setup_env


def _dialogs(tmp_path) -> list[dict]:
    path = tmp_path / "data" / "dialogs.log"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_uninstall_plan_mode(uninstall_env, monkeypatch, tmp_path, links, no_real_changes):
    monkeypatch.setenv(system.FAKE_ELEVATION_ENV, "plan")
    monkeypatch.setenv(system.TEST_DIALOGS_ENV, "yes,no")      # remove: yes; delete data: no
    assert system.run_uninstall(instance_running=lambda: False) == 0
    data = tmp_path / "data"
    admin = (data / "admin-plan-1.ps1").read_text(encoding="utf-8-sig")
    assert "Get-NetFirewallRule -Group 'PhoneCam'" in admin and "Remove-NetFirewallRule" in admin
    assert "$CameraName = 'My Cam'" in admin
    assert "$CameraIds = @()" in admin and "PnpDevice.psd1" not in admin
    plan = json.loads((data / "user-plan-1.json").read_text(encoding="utf-8"))
    assert plan["purpose"] == "uninstall"
    actions = [a["action"] for a in plan["actions"]]
    assert actions.count("remove_shortcut_if_phonecam") == 3
    assert "delete_registry_key" in actions and "close_panel_window" in actions
    assert not [a for a in plan["actions"]
                if a["action"] == "delete_folder" and a["path"] == str(data)]
    dialogs = _dialogs(tmp_path)
    assert dialogs[0]["kind"] == "yes_no" and "Remove PhoneCam" in dialogs[0]["text"]
    assert dialogs[1]["kind"] == "yes_no" and "settings, paired phones" in dialogs[1]["text"]
    assert dialogs[-1]["text"] == system.removed_message()
    assert dialogs[-1]["text"].startswith("PhoneCam has been removed. You can now delete PhoneCam.exe in:")
    cfg = config.load_config()
    assert cfg.setup_version == 0 and cfg.setup_program == "" and cfg.camera_original_name == ""


def test_uninstall_declined_uac_changes_nothing(uninstall_env, monkeypatch, tmp_path,
                                                no_real_changes):
    monkeypatch.setenv(system.FAKE_ELEVATION_ENV, "decline")
    monkeypatch.setenv(system.TEST_DIALOGS_ENV, "yes")
    code = system.run_uninstall(instance_running=lambda: pytest.fail("must not ask it to quit"))
    assert code == 1
    assert not list((tmp_path / "data").glob("user-plan-*"))
    assert "nothing was removed" in _dialogs(tmp_path)[-1]["text"]
    assert config.load_config().setup_version == 1


def test_uninstall_no_means_no(uninstall_env, monkeypatch, tmp_path, no_real_changes):
    monkeypatch.setenv(system.FAKE_ELEVATION_ENV, "plan")
    monkeypatch.setenv(system.TEST_DIALOGS_ENV, "no")
    assert system.run_uninstall() == 0
    assert not list((tmp_path / "data").glob("*-plan-*"))
    assert len(_dialogs(tmp_path)) == 1


def test_uninstall_real_flow_with_mocks(uninstall_env, frozen_exe, links, monkeypatch, tmp_path):
    """Not pretend: every side effect is mocked one level down."""
    cams = [{"instance_id": "USB\\VID_1&PID_2\\3", "name": "Webcam", "status": "Error",
             "disabled": True},
            {"instance_id": "USB\\VID_9&PID_9\\9", "name": "IR Camera", "status": "Error",
             "disabled": True}]
    cfg = config.load_config()
    cfg.disabled_cameras = ["USB\\VID_1&PID_2\\3"]
    config.save_config(cfg)
    monkeypatch.setattr(system, "list_builtin_cameras", lambda max_age=None: list(cams))
    answers = iter([True, False, True])   # remove? / turn the IR camera on too? / delete data?
    monkeypatch.setattr(system, "ask_yes_no", lambda *a, **k: next(answers))
    messages = []
    monkeypatch.setattr(system, "message_box",
                        lambda t, x, error=False: messages.append((x, error)))
    seen = {}

    def elevated(script, success_code, confirm_text=None):
        seen["script"] = script
        return "ok", 0x10000000 | 1 | 2 | (1 << 2) | (1 << 4)

    monkeypatch.setattr(system, "run_elevated_script", elevated)
    monkeypatch.setattr(system, "request_running_instance_quit",
                        lambda timeout=3.0: seen.setdefault("quit", True))
    removed = {}

    def remove_links(paths):
        removed["links"] = paths
        return [], True

    def remove_entry():
        removed["entry"] = True
        return True

    monkeypatch.setattr(system, "remove_phonecam_shortcuts", remove_links)
    monkeypatch.setattr(system, "remove_uninstall_entry", remove_entry)
    monkeypatch.setattr(system, "stop_panel_browser", lambda: 0)
    profile = tmp_path / "local" / "PhoneCam" / "panel-browser"
    profile.mkdir(parents=True)
    monkeypatch.setattr(system, "panel_browser_profile", lambda: profile)
    folders = []
    monkeypatch.setattr(system, "remove_folder", lambda p: folders.append(Path(p)) or True)
    closed = []
    running = {"n": 2}

    def instance_running():
        running["n"] -= 1
        return running["n"] >= 0

    code = system.run_uninstall(instance_running=instance_running,
                                close_logs=lambda: closed.append(1), quit_wait_s=2)
    assert code == 0
    assert "$CameraName = 'My Cam'" in seen["script"]
    assert "'USB\\VID_1&PID_2\\3'" in seen["script"]                 # the camera PhoneCam turned off
    assert "VID_9" not in seen["script"]                              # the user said No to this one
    assert seen.get("quit") is True
    assert removed["links"] == list(links.values()) and removed["entry"] is True
    assert folders == [profile, tmp_path / "data"]
    assert closed == [1]                                              # logs closed before deleting
    assert messages[-1] == (system.removed_message(), False)
    assert messages[-1][0].startswith("PhoneCam has been removed. You can now delete PhoneCam.exe in:")


def test_removed_message_names_the_release_folder(frozen_exe, monkeypatch):
    folder = frozen_exe.parent
    # PhoneCam.exe on its own (e.g. on the desktop): only the exe may be deleted.
    assert system.removed_message() == ("PhoneCam has been removed. You can now delete "
                                        f"PhoneCam.exe in:\n{folder}")
    # Release layout: <folder>\PhoneCam.exe, README.md, source\PhoneCam.pyw.
    (folder / "README.md").write_text("# PhoneCam\n", encoding="utf-8")
    (folder / "source").mkdir()
    (folder / "source" / "PhoneCam.pyw").write_text("# launcher\n", encoding="utf-8")
    assert system.removed_message() == ("PhoneCam has been removed. You can now delete the "
                                        f"PhoneCam folder:\n{folder}")
    # The same three items inside a folder with the user's own files (Documents, say):
    # never tell them to delete the whole folder.
    (folder / "Budget.xlsx").write_bytes(b"x")
    assert system.removed_message() == (
        "PhoneCam has been removed. You can now delete PhoneCam.exe, README.md and the source "
        f"folder in:\n{folder}")
    monkeypatch.setattr(sys, "frozen", False)
    assert system.removed_message() == ("PhoneCam has been removed. You can now delete the "
                                        "PhoneCam folder.")


def test_uninstall_reports_partial_failures(uninstall_env, monkeypatch, tmp_path):
    monkeypatch.setattr(system, "ask_yes_no", lambda *a, **k: not k.get("default_no"))
    messages = []
    monkeypatch.setattr(system, "message_box",
                        lambda t, x, error=False: messages.append((x, error)))
    monkeypatch.setattr(system, "run_elevated_script", lambda *a, **k: ("ok", 0x10000000 | 2))
    monkeypatch.setattr(system, "remove_phonecam_shortcuts", lambda paths: ([], False))
    monkeypatch.setattr(system, "remove_uninstall_entry", lambda: True)
    monkeypatch.setattr(system, "stop_panel_browser", lambda: 0)
    monkeypatch.setattr(system, "panel_browser_profile", lambda: tmp_path / "nothing-here")
    assert system.run_uninstall(instance_running=lambda: False) == 0
    text, error = messages[-1]
    assert error and text.startswith("PhoneCam has been removed.")
    assert "Firewall rules couldn't be removed" in text
    assert "shortcuts couldn't be removed" in text


def test_request_running_instance_quit(tmp_path):
    import http.server

    hits = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            hits.append(("GET", self.path))
            self.send_response(303)
            self.send_header("Set-Cookie", "phonecam_panel=s3cret; HttpOnly; Path=/")
            self.send_header("Location", "/")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            hits.append(("POST", self.path, self.headers.get("Cookie"),
                         self.headers.get("X-PhoneCam")))
            body = b'{"ok": true}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.server_address[1]
        url_file = config.panel_url_path()
        url_file.write_text(f"http://127.0.0.1:{port}/?k=abc_DEF-123", encoding="utf-8")
        assert system.request_running_instance_quit() is True
        assert hits == [("GET", "/?k=abc_DEF-123"),
                        ("POST", "/api/quit", "phonecam_panel=s3cret", "1")]
        url_file.write_text("http://evil.example:80/?k=x", encoding="utf-8")
        assert system.request_running_instance_quit() is False
        assert len(hits) == 2
    finally:
        server.shutdown()
        server.server_close()


def test_start_uninstaller(frozen_exe, monkeypatch):
    started = []
    monkeypatch.setattr(system.subprocess, "Popen", lambda args, **kw: started.append((args, kw)))
    # What a one-file PhoneCam.exe has in its environment while it runs.
    monkeypatch.setenv("_PYI_APPLICATION_HOME_DIR", r"C:\Temp\_MEI1234")
    monkeypatch.setenv("_PYI_ARCHIVE_FILE", str(frozen_exe))
    monkeypatch.setenv("_PYI_PARENT_PROCESS_LEVEL", "1")
    monkeypatch.setenv("PHONECAM_DATA_DIR_MARKER", "kept")
    ok, message = system.start_uninstaller()
    assert ok and "uninstaller has started" in message
    args, kw = started[0]
    assert args == [str(frozen_exe), "--uninstall"] and kw["cwd"] == str(frozen_exe.parent)
    # The uninstaller must unpack its own copy: this app deletes its temporary folder
    # when the uninstaller asks it to quit.
    env = kw["env"]
    assert not [k for k in env if k.upper().startswith("_PYI_")]
    assert env["PYINSTALLER_RESET_ENVIRONMENT"] == "1"
    assert env["PHONECAM_DATA_DIR_MARKER"] == "kept"           # everything else is inherited
    # A test copy hands its isolation flags on (--uninstall ignores them).
    ok, _ = system.start_uninstaller(["--no-tray", "--host", "127.0.0.1"])
    assert ok and started[1][0] == [str(frozen_exe), "--uninstall", "--no-tray", "--host", "127.0.0.1"]
    del started[1]
    monkeypatch.delattr(sys, "frozen")
    ok, message = system.start_uninstaller()
    assert not ok and "Uninstall.cmd" in message and len(started) == 1


def test_subprocesses_get_the_child_environment(frozen_exe, monkeypatch):
    """Every program PhoneCam.exe starts (PowerShell, Edge) gets the cleaned environment."""
    calls = []

    def fake_run(args, **kw):
        calls.append(kw)
        return subprocess.CompletedProcess(args, 0, b"", b"")

    monkeypatch.setattr(system.subprocess, "run", fake_run)
    monkeypatch.setenv("_PYI_ARCHIVE_FILE", str(frozen_exe))
    assert REAL_RUN(["powershell.exe"], 5) is not None
    assert calls[-1]["env"]["PYINSTALLER_RESET_ENVIRONMENT"] == "1"
    assert "_PYI_ARCHIVE_FILE" not in calls[-1]["env"]
    monkeypatch.delattr(sys, "frozen")
    REAL_RUN(["powershell.exe"], 5)
    assert calls[-1]["env"] is None                                     # source: inherit

    popens = []
    monkeypatch.setattr(system, "find_edge", lambda: r"C:\Edge\msedge.exe")
    monkeypatch.setattr(system.subprocess, "Popen", lambda args, **kw: popens.append(kw))
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    system.open_app_window("http://127.0.0.1:1/?k=x")
    assert popens[-1]["env"]["PYINSTALLER_RESET_ENVIRONMENT"] == "1"


def test_count_group_rules(monkeypatch):
    monkeypatch.setattr(system, "IS_WINDOWS", True)
    fake = FakePowerShell([(0, "3\r\n", "")])
    monkeypatch.setattr(system, "run_powershell", fake)
    monkeypatch.setattr(system, "scan_firewall", lambda max_age=None: pytest.fail("not needed"))
    assert system.count_group_rules() == 3
    # The quick COM count is read-only and names only PhoneCam's group.
    assert "HNetCfg.FwPolicy2" in fake.scripts[0] and "'PhoneCam'" in fake.scripts[0]
    for word in ("Remove", "Set-", "New-NetFirewallRule", ".Add(", "Enabled ="):
        assert word not in fake.scripts[0]
    # If it fails, the full scan answers; if that fails too: unknown.
    monkeypatch.setattr(system, "run_powershell", FakePowerShell([(1, "", "COM error")]))
    monkeypatch.setattr(system, "scan_firewall", lambda max_age=None: scan(
        [group_rule("C:\\a.exe"), group_rule("C:\\b.exe", group="Other"), group_rule("C:\\c.exe")]))
    assert system.count_group_rules() == 2
    monkeypatch.setattr(system, "run_powershell", FakePowerShell([None]))
    monkeypatch.setattr(system, "scan_firewall", lambda max_age=None: None)
    assert system.count_group_rules() is None


@needs_powershell
def test_count_group_rules_script_parses(tmp_path):
    assert _errors(inspect_ps_script(system._COUNT_GROUP_RULES_PS, tmp_path)) == []


def test_remove_shortcuts_only_touches_phonecam_links(tmp_path, monkeypatch):
    present = tmp_path / "a" / "PhoneCam.lnk"
    present.parent.mkdir()
    present.write_bytes(b"lnk")
    fake = FakePowerShell([(0, json.dumps(str(present)), "")])
    monkeypatch.setattr(system, "run_powershell", fake)
    removed, ok = system.remove_phonecam_shortcuts([present, tmp_path / "missing.lnk"])
    assert ok and removed == [str(present)]
    spec = json.loads(decode_b64_values(fake.scripts[0])[0])
    assert spec == {"paths": [str(present)], "exe": ""}             # missing ones skipped
    assert "PhoneCam\\.pyw" in fake.scripts[0] and "'PhoneCam.exe'" in fake.scripts[0]
    assert system.remove_phonecam_shortcuts([tmp_path / "none.lnk"]) == ([], True)
    assert len(fake.scripts) == 1


@needs_powershell
def test_remove_shortcuts_script_parses(tmp_path, frozen_exe, monkeypatch):
    present = tmp_path / "PhoneCam.lnk"
    present.write_bytes(b"lnk")
    fake = FakePowerShell([(0, "[]", "")])
    monkeypatch.setattr(system, "run_powershell", fake)
    system.remove_phonecam_shortcuts([present])
    assert json.loads(decode_b64_values(fake.scripts[0])[0])["exe"] == str(frozen_exe)
    assert _errors(inspect_ps_script(fake.scripts[0], tmp_path)) == []


@needs_powershell
def test_other_generated_scripts_parse(tmp_path):
    scripts = {
        "firewall scan": system._FIREWALL_PS.replace(
            "__PROGS__", system.ps_b64_text("C:\\Python\\python.exe")),
        "runas fallback": system._start_process_runas_script(
            system.elevated_file_parameters(str(tmp_path / ODD_DIR / "a.ps1"), b"exit 0")),
    }
    for name, script in scripts.items():
        info = inspect_ps_script(script, tmp_path)
        assert _errors(info) == [], name
    assert "Get-NetFirewallRule -Group 'PhoneCam'" in scripts["firewall scan"]


def test_shortcut_paths_have_all_three(monkeypatch, tmp_path):
    monkeypatch.setattr(system, "_shell_folder", lambda csidl, fallback: tmp_path / str(csidl))
    monkeypatch.setenv("APPDATA", str(tmp_path / "roaming"))
    paths = system.shortcut_paths()
    assert paths["start_menu"] == tmp_path / "2" / "PhoneCam.lnk"
    assert paths["desktop"] == tmp_path / "16" / "PhoneCam.lnk"
    assert paths["startup"] == system.startup_shortcut_path()


def test_create_shortcut_frozen_uses_exe(frozen_exe, tmp_path, monkeypatch):
    monkeypatch.setattr(system, "IS_WINDOWS", True)
    link = tmp_path / "S" / "PhoneCam.lnk"

    def create(script):
        link.parent.mkdir(parents=True, exist_ok=True)
        link.write_bytes(b"lnk")
        return 0, "", ""

    fake = FakePowerShell([create])
    monkeypatch.setattr(system, "run_powershell", fake)
    monkeypatch.setattr(system, "_ensure_icon", lambda: pytest.fail("the exe has its own icon"))
    assert system.create_shortcut(link, minimized=True)
    spec = json.loads(decode_b64_values(fake.scripts[0])[0])
    assert spec["target"] == str(frozen_exe) and spec["args"] == "--minimized"
    assert spec["workdir"] == str(frozen_exe.parent) and spec["icon"] == str(frozen_exe)
    assert spec["style"] == 1
