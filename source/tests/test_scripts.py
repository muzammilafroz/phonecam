"""Checks for setup.ps1 and uninstall.ps1 that need no administrator rights.

The scripts are dot-sourced (which only loads their functions) in a Windows PowerShell
5.1 child process. Nothing here changes the system: the elevation stub is exercised with
a plain (non-elevated) hidden PowerShell, and only pure helper functions are called.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = [ROOT / "setup.ps1", ROOT / "uninstall.ps1"]

pytestmark = pytest.mark.skipif(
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


@pytest.mark.parametrize("path", SCRIPTS, ids=lambda p: p.name)
def test_script_is_ascii_and_parses(path: Path) -> None:
    # Windows PowerShell 5.1 reads BOM-less files as ANSI, so the scripts stay ASCII.
    data = path.read_bytes()
    assert all(b < 128 for b in data), f"{path.name} contains non-ASCII bytes"
    code = (
        "$t=$null;$e=$null;"
        f"[void][System.Management.Automation.Language.Parser]::ParseFile({ps_literal(str(path))},[ref]$t,[ref]$e);"
        "$e.Count"
    )
    result = run_ps(code)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "0", result.stdout + result.stderr


@pytest.mark.parametrize("path", SCRIPTS, ids=lambda p: p.name)
def test_admin_step_is_hash_pinned_and_reports_by_exit_code(path: Path, tmp_path: Path) -> None:
    """SEC-2: the elevated command runs only the exact bytes it was given (a script
    swapped while the UAC prompt waits is refused with 97), the exit code carries the
    result, and the admin script pins PSModulePath before anything else."""
    work = tmp_path / "it's caf\u00e9"
    work.mkdir()
    if path.name == "setup.ps1":
        build = ("New-SetupAdminScript -RulePort 8443 -Programs @('C:\\x\\python.exe') "
                 "-DisableRuleNames @('{r1}') -CameraName 'Phone Camera (PhoneCam)'")
        decode = "ConvertFrom-SetupAdminExitCode"
    else:
        build = ("New-UninstallAdminScript -RemoveFirewall $true -CameraName 'OBS Virtual Camera' "
                 "-CameraIds @('USB\\VID_1&PID_2\\3') -EnableRuleNames @('{r1}')")
        decode = "ConvertFrom-UninstallAdminExitCode"
    code = f"""
$ErrorActionPreference = 'Stop'
. {ps_literal(str(path))}
$admin = {build}
$errs = $null; $tok = $null
[void][System.Management.Automation.Language.Parser]::ParseInput($admin, [ref]$tok, [ref]$errs)
$first = @($admin -split "`n" | Where-Object {{ $_.Trim() -and $_ -notmatch '^\\s*#' }})[0].Trim()
$body = "`$env:PSModulePath = `$PSHOME + '\\Modules'`nif (`$env:PSModulePath -ne (`$PSHOME + '\\Modules')) {{ exit 5 }}`nexit 0x10000033`n"
$bytes = (New-Object System.Text.UTF8Encoding($false)).GetBytes($body)
$file = Join-Path {ps_literal(str(work))} 'phonecam-admin.ps1'
[IO.File]::WriteAllBytes($file, $bytes)
$argLine = Get-ElevationArguments -ScriptPath $file -Bytes $bytes
$p = Start-Process -FilePath (Get-WindowsPowerShellPath) -ArgumentList $argLine -Wait -PassThru -WindowStyle Hidden
$good = $p.ExitCode
[IO.File]::WriteAllText($file, "exit 0x10000000`n")
$p = Start-Process -FilePath (Get-WindowsPowerShellPath) -ArgumentList $argLine -Wait -PassThru -WindowStyle Hidden
$tampered = $p.ExitCode
[pscustomobject]@{{
    ParseErrors = $errs.Count
    First = $first
    UsesResultFile = ($admin -match 'result\\.json|ResultPath|WriteAllText')
    ArgLength = $argLine.Length
    Good = $good
    Tampered = $tampered
    Decoded = ({decode} $good)
    NotFinished = ($null -eq ({decode} 1))
}} | ConvertTo-Json -Compress -Depth 4
"""
    result = run_ps(code, timeout=180.0)
    assert result.returncode == 0, result.stderr
    info = json.loads(result.stdout.strip().splitlines()[-1])
    assert info["ParseErrors"] == 0
    assert info["First"] == "$env:PSModulePath = $PSHOME + '\\Modules'"
    assert info["UsesResultFile"] is False
    assert info["ArgLength"] < 2048          # ShellExecuteEx parameter limit
    assert info["Good"] == 0x10000033
    assert info["Tampered"] == 97
    assert info["NotFinished"] is True
    decoded = info["Decoded"]
    assert decoded["FirewallOk"] is True and decoded["CameraOk"] is True   # 0x33 = 0b110011
    assert decoded["CameraKeys"] == 0


def test_setup_helpers() -> None:
    """SETUP-3 (broad Allow rules), SETUP-2 (risky folders), SETUP-5 (elevation)."""
    code = f"""
$ErrorActionPreference = 'Stop'
. {ps_literal(str(ROOT / 'setup.ps1'))}
[pscustomobject]@{{
    AnyAny = (Test-BroadAllowRule -Group '' -LocalPorts 'Any' -RemoteAddresses 'Any' -RulePort 8443)
    PortAny = (Test-BroadAllowRule -Group '' -LocalPorts 'Any' -RemoteAddresses 'LocalSubnet' -RulePort 8443)
    OtherPort = (Test-BroadAllowRule -Group '' -LocalPorts '5000' -RemoteAddresses 'LocalSubnet' -RulePort 8443)
    RemoteAny = (Test-BroadAllowRule -Group '' -LocalPorts '8443' -RemoteAddresses 'Any' -RulePort 8443)
    Narrow = (Test-BroadAllowRule -Group '' -LocalPorts '8443' -RemoteAddresses 'LocalSubnet' -RulePort 8443)
    Own = (Test-BroadAllowRule -Group 'PhoneCam' -LocalPorts 'Any' -RemoteAddresses 'Any' -RulePort 8443)
    Blocks = @(Find-BlockingFirewallRules @([pscustomobject]@{{Action='Block'; Name='b'}}, [pscustomobject]@{{Action='Allow'; Name='a'}}) | ForEach-Object {{ $_.Name }})
    LocalAppData = (Get-RiskyFolderReason (Join-Path $env:LOCALAPPDATA 'Claude-Data\\x\\PhoneCam'))
    Programs = (Get-RiskyFolderReason (Join-Path $env:LOCALAPPDATA 'Programs\\PhoneCam'))
    Downloads = (Get-RiskyFolderReason (Join-Path (Get-DownloadsFolder) 'PhoneCam'))
    Home = (Get-RiskyFolderReason (Join-Path $env:USERPROFILE 'PhoneCam'))
    UacKnown = ((Test-UacEnabled) -is [bool])
    ElevatedKnown = ((Test-RunningElevated) -is [bool])
}} | ConvertTo-Json -Compress
"""
    result = run_ps(code)
    assert result.returncode == 0, result.stderr
    info = json.loads(result.stdout.strip().splitlines()[-1])
    assert info["AnyAny"] and info["PortAny"] and info["OtherPort"] and info["RemoteAny"]
    assert not info["Narrow"] and not info["Own"]
    assert info["Blocks"] == "b" or info["Blocks"] == ["b"]
    assert "AppData" in info["LocalAppData"] or "Local" in info["LocalAppData"]
    assert info["Programs"] == ""
    assert "Downloads" in info["Downloads"]
    assert info["UacKnown"] and info["ElevatedKnown"]


def test_setup_text_contract() -> None:
    """Behaviour that can only be checked in the text: PhoneCam is started through
    Explorer (never inherits an elevated token), the Settings > Apps entry, and the
    'Nothing else is opened' claim is no longer unconditional."""
    text = (ROOT / "setup.ps1").read_text(encoding="ascii")
    assert "explorer.exe" in text and "Start-Process -FilePath $startMenuLink" not in text
    assert "Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\PhoneCam" in text
    assert "-PauseAtEnd" in text
    assert "disabled_firewall_rules" in text
    assert "result.json" not in text
    un = (ROOT / "uninstall.ps1").read_text(encoding="ascii")
    assert "DeleteSubKeyTree($UninstallKeyPath" in un
    assert "[Environment]::CurrentDirectory = $env:SystemRoot" in un
    assert "disabled_firewall_rules" in un and "result.json" not in un
