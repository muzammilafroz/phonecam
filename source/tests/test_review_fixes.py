"""Tests for the fixes from the PhoneCam.exe review.

- Windows' own wide firewall rules for PhoneCam.exe are found, replaced by Finish setup and
  removed by uninstall (never Python's rules).
- Windows Firewall's "block all incoming connections" mode is recognised.
- The test hook (PHONECAM_FAKE_ELEVATION) also covers the default-camera switch and autostart.
- PhoneCam warns when PhoneCam.exe sits in a temporary, synced or removable folder.

Nothing here changes the laptop: scripts are only parsed, never run.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from phonecam import config, runtime, system

from test_system import ODD_DIR, _errors, _strings, inspect_ps_script, needs_powershell


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("PHONECAM_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv(system.FAKE_ELEVATION_ENV, raising=False)
    monkeypatch.delenv("PHONECAM_TEST_DIALOGS", raising=False)

    def no_window(*a, **k):
        raise AssertionError("tests must not show message boxes or UAC prompts")

    monkeypatch.setattr(system, "_message_box_w", no_window)
    monkeypatch.setattr(system, "_shell_execute_and_wait", no_window)


@pytest.fixture
def frozen_exe(tmp_path, monkeypatch):
    folder = tmp_path / ODD_DIR
    folder.mkdir()
    exe = folder / "PhoneCam.exe"
    exe.write_bytes(b"MZ" + b"\0" * 64)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(exe))
    return exe


def rule(program: str, *, group: str = "", action: str = "Allow", ports=("Any",),
         remote=("Any",), protocol: str = "TCP", profile: str = "Public",
         name: str = "PhoneCam - phone camera as webcam") -> dict:
    return {"id": "TCP Query User{x}" + program, "name": name, "group": group,
            "direction": "Inbound", "enabled": "True", "action": action, "profile": profile,
            "protocol": protocol, "ports": list(ports), "remote": list(remote), "program": program}


def strict(program: str, port: int = 8443) -> dict:
    return rule(program, group=system.FIREWALL_GROUP, ports=(str(port),), remote=("LocalSubnet",),
                profile="Any", name="PhoneCam - phone camera link (PhoneCam.exe)")


def scan(rules, *, allow_inbound: str = "NotConfigured") -> dict:
    profiles = [{"name": n, "enabled": "True", "allowInbound": allow_inbound}
                for n in ("Domain", "Private", "Public")]
    return {"categories": ["Public"], "profiles": profiles, "rules": list(rules)}


# ------------------------------------------------------------- wide rules from Windows

def test_wide_rule_for_the_exe_means_setup_is_needed(frozen_exe):
    exe = str(frozen_exe)
    status = system.evaluate_setup(scan([rule(exe), rule(exe, protocol="UDP")]), 8443)
    assert status["phone_can_connect"] is True and status["firewall_ok"] is False
    assert len(status["wide_rules"]) == 2
    needed, reason = system.setup_needed(status, config.Config())
    assert needed and "wider rule" in reason and "replaces it" in reason

    # PhoneCam's own rule added, Windows' wide rule still there: still offered.
    status = system.evaluate_setup(scan([rule(exe), strict(exe)]), 8443)
    assert status["firewall_ok"] is True and status["wide_rules"]
    cfg = config.Config()
    cfg.setup_version, cfg.setup_program = system.SETUP_VERSION, exe
    needed, reason = system.setup_needed(status, cfg)
    assert needed and "every port" in reason

    # Only the narrow rule: nothing to do.
    status = system.evaluate_setup(scan([strict(exe)]), 8443)
    assert status["wide_rules"] == [] and system.setup_needed(status, cfg) == (False, "")


def test_pythons_wide_rules_are_never_counted_from_source(monkeypatch):
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    python = system._python_programs()[0]
    status = system.evaluate_setup(scan([rule(python, name="python.exe")]), 8443)
    assert status["wide_rules"] == []
    needed, reason = system.setup_needed(status, config.Config())
    assert needed and "another rule for" in reason and "replaces" not in reason


@needs_powershell
def test_setup_script_replaces_every_other_rule_for_the_exe(frozen_exe, tmp_path):
    script = system.build_setup_admin_script(8443, [str(frozen_exe)], remove_block_rules=True)
    info = inspect_ps_script(script, tmp_path)
    assert _errors(info) == []
    assert _strings(info, "Programs") == [str(frozen_exe)]
    assert info["values"]["RemoveBlockRules"]["text"] == "$true"
    # Step b walks the application filters and keeps only PhoneCam's own group.
    assert "Get-NetFirewallApplicationFilter" in info["commands"]
    assert "[string]$rule.Group -eq 'PhoneCam'" in script
    assert "-Action Block" not in script.split("# b.", 1)[1].split("# c.", 1)[0]
    assert script.isascii() or all(ord(c) < 128 for c in system._SETUP_ADMIN_TEMPLATE)


@needs_powershell
def test_uninstall_script_removes_the_exes_own_rules(frozen_exe, tmp_path):
    script = system.build_uninstall_admin_script("OBS Virtual Camera", [], [str(frozen_exe)])
    info = inspect_ps_script(script, tmp_path)
    assert _errors(info) == []
    assert _strings(info, "Programs") == [str(frozen_exe)]
    assert "Get-NetFirewallApplicationFilter" in info["commands"]
    # From source: no programs, so Python's rules are never touched.
    script = system.build_uninstall_admin_script("", [], [])
    info = inspect_ps_script(script, tmp_path)
    assert _errors(info) == [] and info["values"]["Programs"]["text"] == "@()"


def test_uninstall_script_refuses_odd_program_paths():
    with pytest.raises(ValueError):
        system.build_uninstall_admin_script("", [], ["C:\\bad\npath\\PhoneCam.exe"])


@needs_powershell
def test_count_rules_script_with_programs_parses(tmp_path):
    script = system._COUNT_GROUP_RULES_PS.replace(
        "__PROGS__", system.ps_b64_text("c:\\users\\x\\phone cam's\\phonecam.exe"))
    info = inspect_ps_script(script, tmp_path)
    assert _errors(info) == []


def test_count_group_rules_passes_programs(monkeypatch):
    seen = {}

    def fake_ps(script, timeout=None):
        seen["script"] = script
        return 0, "4\n", ""

    monkeypatch.setattr(system, "IS_WINDOWS", True)
    monkeypatch.setattr(system, "run_powershell", fake_ps)
    assert system.count_group_rules(["C:\\PC\\PhoneCam.exe"]) == 4
    assert system.ps_b64_text("c:\\pc\\phonecam.exe") in seen["script"]


def test_setup_runs_the_admin_step_for_a_wide_rule(frozen_exe, monkeypatch):
    exe = str(frozen_exe)
    states = [system.evaluate_setup(scan([rule(exe), strict(exe)]), 8443),
              system.evaluate_setup(scan([strict(exe)]), 8443)]
    monkeypatch.setattr(system, "IS_WINDOWS", True)
    monkeypatch.setattr(system, "setup_status_sync",
                        lambda port, timeout=20.0, fresh=False: dict(states.pop(0)))
    monkeypatch.setattr(system, "read_camera_names", lambda: (None, None))
    monkeypatch.setattr(system, "invalidate_status", lambda: None)
    calls = []

    def elevated(script, success_code=0, confirm_text=None):
        calls.append(script)
        return "ok", system.ADMIN_MARKER | 1 | 2 | (2 << 4)

    monkeypatch.setattr(system, "run_elevated_script", elevated)
    monkeypatch.setattr(system.UserChanges, "create_shortcut", lambda self, *a, **k: True)
    monkeypatch.setattr(system.UserChanges, "set_uninstall_entry", lambda self, v: True)
    result = system.run_setup(8443, rename_camera=False, desktop_shortcut=False, confirm=False)
    assert len(calls) == 1 and result.ok and result.admin_step
    assert "replaced by PhoneCam's own, narrower rule" in result.message


# ------------------------------------------------------------- block all incoming

def test_shields_up_is_recognised_and_setup_does_not_claim_success(frozen_exe):
    exe = str(frozen_exe)
    data = scan([strict(exe)], allow_inbound="False")
    fw = system.evaluate_firewall(data, 8443)
    assert fw["ok"] is False and "Blocks all incoming connections" in fw["message"]
    assert "Public network" in fw["message"]
    status = system.evaluate_setup(data, 8443)
    assert status["shields_up"] and status["phone_can_connect"] is False
    cfg = config.Config()
    cfg.setup_version, cfg.setup_program = system.SETUP_VERSION, exe
    needed, reason = system.setup_needed(status, cfg)
    assert needed and "untick" in reason
    # NotConfigured / True: allow rules work as usual.
    assert system.evaluate_firewall(scan([strict(exe)]), 8443)["ok"] is True
    assert system.evaluate_firewall(scan([strict(exe)], allow_inbound="True"), 8443)["ok"] is True


def test_shields_up_on_another_network_kind_is_ignored(frozen_exe):
    data = scan([strict(str(frozen_exe))])
    data["profiles"][0]["allowInbound"] = "False"     # Domain only; the hotspot is Public
    assert system.evaluate_firewall(data, 8443)["ok"] is True


# ------------------------------------------------------------- test hook coverage

@pytest.mark.parametrize("mode, ok", [("decline", False), ("ok", True), ("plan", True)])
def test_fake_elevation_covers_the_default_camera_switch(mode, ok, monkeypatch, tmp_path):
    monkeypatch.setenv(system.FAKE_ELEVATION_ENV, mode)
    done, message = system.set_cameras_enabled(["USB\\VID_0000&PID_0000\\1"], False)
    assert done is ok
    if mode == "plan":
        plans = list((tmp_path / "data").glob("admin-plan-*.ps1"))
        assert plans and "Disable-PnpDevice" in plans[0].read_text(encoding="utf-8-sig")


def test_fake_elevation_never_touches_the_startup_folder(monkeypatch, tmp_path):
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    monkeypatch.setenv(system.FAKE_ELEVATION_ENV, "ok")
    monkeypatch.setattr(system, "create_shortcut", lambda *a, **k: pytest.fail("real shortcut"))
    ok, message = system.set_autostart(True)
    assert ok and "Pretend" in message
    assert not system.startup_shortcut_path().exists()


def test_autostart_clears_windows_startup_apps_mark(monkeypatch, tmp_path):
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    monkeypatch.setattr(system, "IS_WINDOWS", True)
    monkeypatch.setattr(system, "create_shortcut", lambda link, minimized=False: True)
    cleared = []
    monkeypatch.setattr(system, "clear_startup_disabled_flag", lambda: cleared.append(1))
    assert system.set_autostart(True)[0] and cleared == [1]


# ------------------------------------------------------------- risky folders

def test_risky_location(monkeypatch, tmp_path):
    local = tmp_path / "Local"
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    monkeypatch.setenv("OneDrive", str(tmp_path / "OneDrive"))
    monkeypatch.delenv("OneDriveCommercial", raising=False)
    monkeypatch.delenv("OneDriveConsumer", raising=False)
    monkeypatch.setattr(runtime, "_downloads_folder", lambda: str(tmp_path / "Downloads"))
    assert "inside" in runtime.risky_location(local / "Temp" / "Temp1_PhoneCam.zip" / "PhoneCam")
    assert runtime.risky_location(local / "Programs" / "PhoneCam") == ""
    assert "OneDrive" in runtime.risky_location(tmp_path / "OneDrive" / "Desktop" / "PhoneCam")
    # A work or school OneDrive that isn't in the environment.
    assert "OneDrive" in runtime.risky_location(tmp_path / "OneDrive - Contoso" / "Documents" / "x")
    assert "Downloads" in runtime.risky_location(tmp_path / "Downloads" / "PhoneCam")
    assert runtime.risky_location(tmp_path / "phone cam") == ""
    assert runtime.risky_location("\\\\server\\share\\PhoneCam") == "on a network share"


def test_setup_box_warns_about_a_risky_folder():
    text = system._setup_confirm_text(True, "inside your Downloads folder (C:\\D)")
    assert text.startswith("Note: PhoneCam.exe is inside your Downloads folder")
    assert "click Cancel" in text and "Windows PowerShell" in text
    assert not system._setup_confirm_text(True).startswith("Note:")
