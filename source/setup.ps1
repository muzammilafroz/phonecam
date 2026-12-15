#Requires -Version 5.1
<#
.SYNOPSIS
    One-time setup for PhoneCam: use your phone's camera as a webcam on this laptop.

.DESCRIPTION
    Easiest: double-click Setup.cmd in the PhoneCam folder (it runs this script with
    -ExecutionPolicy Bypass and keeps the window open at the end). Or type:

        powershell -ExecutionPolicy Bypass -File .\setup.ps1

    What it does (it explains each step and asks before anything optional):
      1. Finds a suitable Python (3.10 or newer, 64-bit).
      2. Creates PhoneCam's own Python environment in %LOCALAPPDATA%\PhoneCam\venv and
         installs the add-ons listed in requirements.txt.
      3. Checks that the OBS Studio virtual camera is installed.
      4. One administrator step: a Windows Firewall rule so the phone can connect, and
         (optional) showing the virtual camera as "Phone Camera (PhoneCam)".
      5. Creates the PhoneCam icon and Start menu (and optional desktop) shortcuts, and
         lists PhoneCam in Settings > Apps (with its own copy of uninstall.ps1).

    Run it from a normal (not administrator) PowerShell window, from a folder that stays
    put (for example C:\Users\<you>\PhoneCam): the shortcuts point into this folder.

    Running it again is safe: it repairs or updates whatever is missing or out of date.

.PARAMETER Port
    The network port the phone connects to. Default: the port PhoneCam already uses
    (8443 unless you changed it before).

.PARAMETER DryRun
    Only show what setup would do. Nothing is changed, nothing is created and no
    administrator prompt appears.

.PARAMETER Yes
    Accept the suggested answer to every question without asking.
#>
[CmdletBinding()]
param(
    [int]$Port = 8443,
    [switch]$DryRun,
    [switch]$Yes
)

Set-StrictMode -Version 1
$ErrorActionPreference = 'Stop'

# ----------------------------------------------------------------------------- constants

function Get-LocalAppDataDir {
    if ($env:LOCALAPPDATA) { return $env:LOCALAPPDATA }
    return [Environment]::GetFolderPath('LocalApplicationData')
}

function Get-RoamingAppDataDir {
    if ($env:APPDATA) { return $env:APPDATA }
    return [Environment]::GetFolderPath('ApplicationData')
}

function Get-SpecialFolder([string]$Name) {
    # [Environment]::GetFolderPath can return '' (seen for 'Startup' on some PCs), so every
    # folder has a fallback. The Startup fallback is the same path phonecam/system.py uses.
    $path = ''
    try { $path = [Environment]::GetFolderPath($Name) } catch { }
    if ($path) { return $path }
    $startMenuPrograms = Join-Path (Get-RoamingAppDataDir) 'Microsoft\Windows\Start Menu\Programs'
    switch ($Name) {
        'Programs' { return $startMenuPrograms }
        'Startup'  { return (Join-Path $startMenuPrograms 'Startup') }
        'Desktop'  { return (Join-Path $env:USERPROFILE 'Desktop') }
    }
    return ''
}

function Get-PhoneCamDataDir {
    # Same rule as phonecam/config.py data_dir(): PHONECAM_DATA_DIR wins (used by tests).
    if ($env:PHONECAM_DATA_DIR) { return $env:PHONECAM_DATA_DIR }
    return (Join-Path (Get-RoamingAppDataDir) 'PhoneCam')
}

$ProjectDir       = $PSScriptRoot
$PywPath          = Join-Path $ProjectDir 'PhoneCam.pyw'
$RequirementsPath = Join-Path $ProjectDir 'requirements.txt'
$InstallDir       = Join-Path (Get-LocalAppDataDir) 'PhoneCam'
$VenvDir          = Join-Path $InstallDir 'venv'
$IconPath         = Join-Path $InstallDir 'phonecam.ico'
$LogPath          = Join-Path $InstallDir 'setup.log'
$DataDir          = Get-PhoneCamDataDir
$SetupJsonPath    = Join-Path $DataDir 'setup.json'
$ConfigJsonPath   = Join-Path $DataDir 'config.json'

$DefaultPort         = 8443
$FirewallGroup       = 'PhoneCam'
$ObsClsid            = '{A3FCE0F5-3493-419F-958A-ABA1250EC20B}'
$VideoInputCategory  = '{860BB310-5D01-11d0-BD3B-00A0C911CE86}'
$PhoneCamCameraName  = 'Phone Camera (PhoneCam)'
$ObsCameraName       = 'OBS Virtual Camera'
$ShortcutName        = 'PhoneCam.lnk'
$ShortcutDescription = 'Use your phone camera as a webcam'
$TotalSteps          = 6
$UninstallKeyPath    = 'Software\Microsoft\Windows\CurrentVersion\Uninstall\PhoneCam'

# Things done, shown in the summary at the end.
$script:Summary = New-Object System.Collections.ArrayList

# ----------------------------------------------------------------------------- output helpers

function Write-Section([string]$Text) {
    Write-Host ''
    Write-Host $Text -ForegroundColor Cyan
}

function Write-Info([string]$Text) { Write-Host "  $Text" }
function Write-Good([string]$Text) { Write-Host "  OK  $Text" -ForegroundColor Green }
function Write-Caution([string]$Text) { Write-Host "  !   $Text" -ForegroundColor Yellow }
function Write-Problem([string]$Text) { Write-Host "  X   $Text" -ForegroundColor Red }
function Write-Plan([string]$Text) { Write-Host "  [dry run] Would $Text" -ForegroundColor Magenta }

function Add-Summary([string]$Status, [string]$Text) {
    # $Status: 'ok', 'warn' or 'skip'
    [void]$script:Summary.Add([pscustomobject]@{ Status = $Status; Text = $Text })
}

function Stop-Setup([string]$Message) {
    # Ends setup with a friendly message (caught in the main block at the bottom).
    throw (New-Object System.OperationCanceledException($Message))
}

function Read-YesNo {
    <# Asks a yes/no question. Enter alone picks the default. With -Yes the default is used
       without asking; in a dry run the question is only shown. #>
    param([string]$Question, [bool]$Default)
    $hint = if ($Default) { '[Y/n]' } else { '[y/N]' }
    $defaultWord = if ($Default) { 'Yes' } else { 'No' }
    if ($DryRun) {
        Write-Host "  [dry run] Would ask: $Question $hint  (assuming: $defaultWord)" -ForegroundColor Magenta
        return $Default
    }
    if ($Yes) {
        Write-Host "  $Question $hint $defaultWord (chosen automatically)"
        return $Default
    }
    while ($true) {
        try {
            $answer = Read-Host "  $Question $hint"
        } catch {
            return $Default   # no keyboard available (non-interactive run)
        }
        if ($null -eq $answer) { return $Default }
        $answer = $answer.Trim().ToLowerInvariant()
        if ($answer -eq '') { return $Default }
        if ($answer -in @('y', 'yes')) { return $true }
        if ($answer -in @('n', 'no')) { return $false }
        Write-Host '  Please type Y for yes or N for no, then press Enter.'
    }
}

# ----------------------------------------------------------------------------- small utilities

function Get-NormalizedPath([string]$Path) {
    # Lower-case, absolute, environment variables expanded: for comparing paths only.
    if (-not $Path) { return '' }
    $p = [Environment]::ExpandEnvironmentVariables($Path.Trim().Trim('"'))
    try { $p = [System.IO.Path]::GetFullPath($p) } catch { }
    return $p.TrimEnd('\').ToLowerInvariant()
}

function ConvertTo-CommandLineArgument([string]$Value) {
    # Quotes one argument so that the standard Windows (MSVC / CommandLineToArgvW) rules
    # give the program exactly $Value back.
    if ($null -eq $Value -or $Value -eq '') { return '""' }
    if ($Value -notmatch '[\s"]') { return $Value }
    $sb = New-Object System.Text.StringBuilder
    [void]$sb.Append('"')
    $backslashes = 0
    foreach ($ch in $Value.ToCharArray()) {
        if ($ch -eq '\') { $backslashes++; continue }
        if ($ch -eq '"') {
            [void]$sb.Append('\' * ($backslashes * 2 + 1))
            [void]$sb.Append('"')
        } else {
            if ($backslashes -gt 0) { [void]$sb.Append('\' * $backslashes) }
            [void]$sb.Append($ch)
        }
        $backslashes = 0
    }
    [void]$sb.Append('\' * ($backslashes * 2))
    [void]$sb.Append('"')
    return $sb.ToString()
}

function ConvertTo-PsLiteral([string]$Value) {
    # A single-quoted PowerShell string literal. PowerShell also treats the curly quote
    # characters as single quotes, so all of them are doubled.
    if ($null -eq $Value) { $Value = '' }
    # (Built from character codes so this file stays plain ASCII.)
    $quotes = "'" + [char]0x2018 + [char]0x2019 + [char]0x201A + [char]0x201B
    return "'" + ($Value -replace ('[' + $quotes + ']'), '$0$0') + "'"
}

function ConvertTo-PsArrayItems([object[]]$Values) {
    # Comma-separated literals for use inside @( ... ).
    $items = @(@($Values) | Where-Object { $null -ne $_ } | ForEach-Object { ConvertTo-PsLiteral ([string]$_) })
    return ($items -join ', ')
}

function Invoke-Program {
    <# Runs a program without a window and waits for it.
       Returns an object with ExitCode (-1: could not start, -2: timed out) and Output
       (standard output followed by standard error). #>
    param(
        [Parameter(Mandatory = $true)][string]$FilePath,
        [string[]]$ArgumentList = @(),
        [int]$TimeoutSeconds = 120
    )
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = $FilePath
    $psi.Arguments = (@($ArgumentList | ForEach-Object { ConvertTo-CommandLineArgument $_ }) -join ' ')
    $psi.UseShellExecute = $false
    $psi.CreateNoWindow = $true
    $psi.RedirectStandardInput = $true    # closed right away: the program can never wait for typing
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    $psi.StandardOutputEncoding = [System.Text.Encoding]::UTF8
    $psi.StandardErrorEncoding = [System.Text.Encoding]::UTF8
    $process = New-Object System.Diagnostics.Process
    $process.StartInfo = $psi
    try {
        [void]$process.Start()
    } catch {
        return [pscustomobject]@{ ExitCode = -1; Output = $_.Exception.Message }
    }
    # End of input right away. (On a UTF-8 console .NET may already have sent a BOM;
    # harmless, none of the programs setup runs read their input.)
    try { $process.StandardInput.Close() } catch { }
    # Read both streams asynchronously so a full pipe can never block the program.
    $stdout = $process.StandardOutput.ReadToEndAsync()
    $stderr = $process.StandardError.ReadToEndAsync()
    if (-not $process.WaitForExit($TimeoutSeconds * 1000)) {
        try { $process.Kill() } catch { }
        return [pscustomobject]@{ ExitCode = -2; Output = "Timed out after $TimeoutSeconds seconds." }
    }
    $process.WaitForExit()
    return [pscustomobject]@{ ExitCode = $process.ExitCode; Output = ($stdout.Result + $stderr.Result) }
}

function Write-Utf8File([string]$Path, [string]$Text) {
    # UTF-8 *without* BOM: Python's json module refuses a BOM.
    $dir = Split-Path -Parent $Path
    if ($dir -and -not (Test-Path -LiteralPath $dir)) { [void](New-Item -ItemType Directory -Path $dir -Force) }
    [System.IO.File]::WriteAllText($Path, $Text, (New-Object System.Text.UTF8Encoding($false)))
}

function Read-JsonFile([string]$Path) {
    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) { return $null }
    try {
        return (Get-Content -LiteralPath $Path -Raw -Encoding UTF8 | ConvertFrom-Json)
    } catch {
        return $null
    }
}

function Get-JsonValue($Object, [string]$Name, $Default) {
    if ($null -ne $Object -and $null -ne $Object.PSObject.Properties[$Name]) { return $Object.$Name }
    return $Default
}

function Write-SetupLog([string]$Title, [string]$Text) {
    if ($DryRun) { return }
    try {
        if (-not (Test-Path -LiteralPath $InstallDir)) { [void](New-Item -ItemType Directory -Path $InstallDir -Force) }
        $stamp = Get-Date -Format 'yyyy-MM-dd HH:mm:ss'
        [System.IO.File]::AppendAllText($LogPath, "`r`n===== $stamp  $Title`r`n$Text`r`n", (New-Object System.Text.UTF8Encoding($false)))
    } catch { }
}

function Get-LastLines([string]$Text, [int]$Count = 12) {
    $lines = @($Text -split "`r?`n" | Where-Object { $_.Trim() -ne '' })
    if ($lines.Count -le $Count) { return $lines }
    return $lines[($lines.Count - $Count)..($lines.Count - 1)]
}

function Test-IsTemporaryFolder([string]$Path) {
    $temp = Get-NormalizedPath ([System.IO.Path]::GetTempPath())
    $p = Get-NormalizedPath $Path
    return ($temp -and $p.StartsWith($temp + '\'))
}

function Test-PathUnder([string]$Path, [string]$Root) {
    # True when $Path is $Root or inside it (both normalized; '' never matches).
    $p = Get-NormalizedPath $Path
    $r = Get-NormalizedPath $Root
    if (-not $p -or -not $r) { return $false }
    return ($p -eq $r -or $p.StartsWith($r + '\'))
}

function Get-DownloadsFolder {
    # The Downloads known folder (it can be moved). Read-only.
    $guid = '{374DE290-123F-4565-9164-39C4925E467B}'
    try {
        $key = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders'
        $value = (Get-ItemProperty -LiteralPath $key -Name $guid -ErrorAction Stop).$guid
        if ($value) { return [Environment]::ExpandEnvironmentVariables([string]$value) }
    } catch { }
    return (Join-Path $env:USERPROFILE 'Downloads')
}

function Get-RiskyFolderReason([string]$Path) {
    <# Why $Path is a poor permanent home for PhoneCam ('' = fine). The shortcuts point
       into this folder: if it is cleaned up, synced away, moved or unplugged, PhoneCam
       silently stops starting (also at sign-in). #>
    $local = Get-LocalAppDataDir
    if ((Test-PathUnder $Path $local) -and -not (Test-PathUnder $Path (Join-Path $local 'Programs'))) {
        return "inside $local, where apps keep temporary and cached files that get cleaned up"
    }
    foreach ($root in @($env:OneDrive, $env:OneDriveCommercial, $env:OneDriveConsumer)) {
        if ($root -and (Test-PathUnder $Path $root)) {
            return "inside OneDrive ($root), where files can be moved to the cloud or removed together with the account"
        }
    }
    $downloads = Get-DownloadsFolder
    if (Test-PathUnder $Path $downloads) { return "inside your Downloads folder ($downloads), which is often cleaned up" }
    try {
        $root = [System.IO.Path]::GetPathRoot([System.IO.Path]::GetFullPath($Path))
        if ($root.StartsWith('\\')) { return 'on a network share' }
        $drive = New-Object System.IO.DriveInfo($root)
        if ([string]$drive.DriveType -eq 'Removable') { return "on a removable drive ($root)" }
        if ([string]$drive.DriveType -eq 'Network') { return "on a network drive ($root)" }
    } catch { }
    return ''
}

function Test-RunningElevated {
    # True when this PowerShell runs with administrator rights ("Run as administrator").
    try {
        $principal = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
        return $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
    } catch {
        return $false
    }
}

function Test-UacEnabled {
    # With UAC off every administrator process counts as elevated, so only refuse when it is on.
    try {
        $value = Get-ItemProperty -LiteralPath 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Policies\System' -Name 'EnableLUA' -ErrorAction Stop
        return ([int]$value.EnableLUA -ne 0)
    } catch {
        return $true
    }
}

function Test-LaunchedFromExplorer {
    # True when the user right-clicked the script and chose "Run with PowerShell": that
    # window closes as soon as the script ends, so we pause before exiting.
    try {
        $me = Get-CimInstance -ClassName Win32_Process -Filter "ProcessId=$PID" -ErrorAction Stop
        $parent = Get-CimInstance -ClassName Win32_Process -Filter "ProcessId=$($me.ParentProcessId)" -ErrorAction Stop
        return ($parent.Name -eq 'explorer.exe')
    } catch {
        return $false
    }
}

# ----------------------------------------------------------------------------- running PhoneCam

function Get-PhoneCamProcesses {
    # Python processes running PhoneCam.pyw (the venv launcher and the real interpreter).
    $filter = "Name LIKE 'python%' AND CommandLine LIKE '%PhoneCam.pyw%'"
    return @(Get-CimInstance -ClassName Win32_Process -Filter $filter -ErrorAction SilentlyContinue |
             Where-Object { $_.ProcessId -ne $PID })
}

function Request-PhoneCamQuit {
    # Polite first: ask the running app to quit through its loopback-only control panel,
    # so it can release the virtual camera and remove its tray icon cleanly.
    try {
        $file = Join-Path $DataDir 'panel.url'
        if (-not (Test-Path -LiteralPath $file)) { return }
        $url = (Get-Content -LiteralPath $file -Raw).Trim()
        if ($url -notmatch '^http://127\.0\.0\.1:(\d+)/\?k=[A-Za-z0-9_\-]+$') { return }
        $panelPort = $Matches[1]
        $session = $null
        [void](Invoke-WebRequest -Uri $url -UseBasicParsing -SessionVariable session -TimeoutSec 3)
        [void](Invoke-WebRequest -Uri "http://127.0.0.1:$panelPort/api/quit" -Method Post -Body '{}' `
                -ContentType 'application/json' -Headers @{ 'X-PhoneCam' = '1' } -WebSession $session `
                -UseBasicParsing -TimeoutSec 3)
    } catch { }
}

function Stop-PhoneCam {
    if (@(Get-PhoneCamProcesses).Count -eq 0) { return $true }
    Request-PhoneCamQuit
    $deadline = (Get-Date).AddSeconds(8)
    while ((Get-Date) -lt $deadline -and @(Get-PhoneCamProcesses).Count -gt 0) {
        Start-Sleep -Milliseconds 400
    }
    foreach ($p in @(Get-PhoneCamProcesses)) {
        try { Stop-Process -Id $p.ProcessId -Force -ErrorAction Stop } catch { }
    }
    Start-Sleep -Milliseconds 500
    return (@(Get-PhoneCamProcesses).Count -eq 0)
}

# ----------------------------------------------------------------------------- Python

function Get-CloudSdkPythonPaths {
    $paths = @(
        (Join-Path (Get-LocalAppDataDir) 'Google\Cloud SDK\google-cloud-sdk\platform\bundledpython\python.exe')
    )
    if (${env:ProgramFiles(x86)}) {
        $paths += (Join-Path ${env:ProgramFiles(x86)} 'Google\Cloud SDK\google-cloud-sdk\platform\bundledpython\python.exe')
    }
    return $paths
}

function Get-PythonProbe([string]$Path) {
    <# Runs a Python and reports its version, bitness and whether venv/ensurepip/ssl work. #>
    $code = "import sys, struct, venv, ensurepip, ssl; v = sys.version_info; " +
            "print(v[0], v[1], v[2], struct.calcsize('P') * 8, int(sys.prefix != sys.base_prefix)); " +
            "print(getattr(sys, '_base_executable', '') or sys.executable)"
    $r = Invoke-Program -FilePath $Path -ArgumentList @('-I', '-B', '-X', 'utf8', '-c', $code) -TimeoutSeconds 30
    $lines = @($r.Output -split "`r?`n" | Where-Object { $_.Trim() -ne '' })
    if ($r.ExitCode -ne 0 -or $lines.Count -lt 2 -or $lines[0] -notmatch '^(\d+) (\d+) (\d+) (\d+) ([01])$') {
        $why = 'it could not be started'
        if ($r.Output -match "No module named '?([A-Za-z_]+)'?") { $why = "its '$($Matches[1])' part is missing" }
        elseif ($r.Output -match 'DLL load failed') { $why = 'part of it is damaged (a DLL failed to load)' }
        return [pscustomobject]@{ Ok = $false; Problem = $why }
    }
    return [pscustomobject]@{
        Ok             = $true
        Problem        = ''
        Version        = [version]("{0}.{1}.{2}" -f $Matches[1], $Matches[2], $Matches[3])
        Bits           = [int]$Matches[4]
        InVenv         = ($Matches[5] -eq '1')
        BaseExecutable = $lines[1].Trim()
    }
}

function Add-PythonCandidate {
    param($List, [hashtable]$Seen, [string]$Path, [string]$Source, [string[]]$SdkKeys)
    if (-not $Path) { return }
    if ($Path -match '\\WindowsApps\\') { return }   # Microsoft Store stub / sandboxed Store Python
    $key = Get-NormalizedPath $Path
    if ($Seen.ContainsKey($key)) { return }
    $Seen[$key] = $true
    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) { return }

    $probe = Get-PythonProbe $Path
    if ($probe.Ok -and $probe.InVenv -and $probe.BaseExecutable -and
        (Get-NormalizedPath $probe.BaseExecutable) -ne $key) {
        # A virtual environment on PATH: use the real Python behind it instead.
        Add-PythonCandidate -List $List -Seen $Seen -Path $probe.BaseExecutable -Source $Source -SdkKeys $SdkKeys
        return
    }

    $hasPythonw = Test-Path -LiteralPath (Join-Path (Split-Path -Parent $Path) 'pythonw.exe')
    $isSdk = $SdkKeys -contains $key
    # Tier 1: python.org-style installs with pythonw.exe; 2: other Pythons (PATH);
    # 3: the Python bundled with the Google Cloud SDK (works, but has no pythonw.exe and
    # can change when the SDK updates itself).
    if ($isSdk) { $tier = 3 } elseif ($Source -ne 'PATH' -and $hasPythonw) { $tier = 1 } else { $tier = 2 }
    $label = if ($isSdk) { "the Google Cloud SDK's built-in Python" } else { 'Python' }

    $problem = $probe.Problem
    $version = $null
    $bits = 0
    if ($probe.Ok) {
        $version = $probe.Version
        $bits = $probe.Bits
        if ($version -lt [version]'3.10') { $problem = "version $($version.Major).$($version.Minor) is too old (3.10 or newer is needed)" }
        elseif ($bits -ne 64) { $problem = 'it is the 32-bit version (64-bit is needed)' }
    }
    $versionText = if ($version) { "$($version.Major).$($version.Minor).$($version.Build)" } else { '?' }
    # Prefer Python versions that all add-ons are known to ship ready-made packages for.
    $preference = if ($version -and $version.Minor -ge 10 -and $version.Minor -le 14) { 0 } else { 1 }
    [void]$List.Add([pscustomobject]@{
        Path        = $Path
        Source      = $Source
        Label       = $label
        Version     = $version
        VersionText = $versionText
        Bits        = $bits
        HasPythonw  = [bool]$hasPythonw
        Tier        = $tier
        Preference  = $preference
        Usable      = ($problem -eq '')
        Problem     = $problem
    })
}

function Find-PythonCandidates {
    $list = New-Object System.Collections.ArrayList
    $seen = @{}
    $sdkPaths = @(Get-CloudSdkPythonPaths)
    $sdkKeys = @($sdkPaths | ForEach-Object { Get-NormalizedPath $_ })

    # 1. Pythons registered with the Python launcher (py.exe), i.e. python.org installs.
    $py = Get-Command py.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($py) {
        $r = Invoke-Program -FilePath $py.Source -ArgumentList @('-0p') -TimeoutSeconds 20
        if ($r.ExitCode -eq 0) {
            foreach ($line in ($r.Output -split "`r?`n")) {
                if ($line -match '([A-Za-z]:\\.*?\.exe)\s*$') {
                    Add-PythonCandidate -List $list -Seen $seen -Path $Matches[1] -Source 'py launcher' -SdkKeys $sdkKeys
                }
            }
        }
    }

    # 2. The standard python.org install folders (per user, all users, Python install manager).
    $programFiles = if ($env:ProgramW6432) { $env:ProgramW6432 } else { $env:ProgramFiles }
    $folders = @(
        @{ Root = (Join-Path (Get-LocalAppDataDir) 'Programs\Python'); Filter = 'Python3*' },
        @{ Root = $programFiles; Filter = 'Python3*' },
        @{ Root = (Join-Path (Get-LocalAppDataDir) 'Python'); Filter = 'pythoncore-3*' }
    )
    foreach ($f in $folders) {
        if (-not $f.Root -or -not (Test-Path -LiteralPath $f.Root)) { continue }
        $dirs = @(Get-ChildItem -LiteralPath $f.Root -Directory -Filter $f.Filter -ErrorAction SilentlyContinue |
                  Sort-Object Name -Descending)
        foreach ($d in $dirs) {
            Add-PythonCandidate -List $list -Seen $seen -Path (Join-Path $d.FullName 'python.exe') -Source 'python.org' -SdkKeys $sdkKeys
        }
    }

    # 3. python.exe on PATH (the Microsoft Store stub is skipped).
    foreach ($cmd in @(Get-Command python.exe -CommandType Application -All -ErrorAction SilentlyContinue)) {
        Add-PythonCandidate -List $list -Seen $seen -Path $cmd.Source -Source 'PATH' -SdkKeys $sdkKeys
    }

    # 4. The Google Cloud SDK's bundled Python.
    foreach ($p in $sdkPaths) {
        Add-PythonCandidate -List $list -Seen $seen -Path $p -Source 'Google Cloud SDK' -SdkKeys $sdkKeys
    }
    return @($list)
}

function Get-BestPython([object[]]$Candidates) {
    $usable = @($Candidates | Where-Object { $_.Usable })
    if ($usable.Count -eq 0) { return $null }
    return ($usable | Sort-Object -Property @{ Expression = 'Tier'; Ascending = $true },
                                            @{ Expression = 'Preference'; Ascending = $true },
                                            @{ Expression = 'Version'; Descending = $true } |
            Select-Object -First 1)
}

function Invoke-Winget([string[]]$Arguments) {
    <# Runs winget in this console window so its progress and any questions are visible.
       Returns the exit code, or $null when winget is not available. #>
    $winget = Get-Command winget.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if (-not $winget) { return $null }
    $p = Start-Process -FilePath $winget.Source -ArgumentList ($Arguments -join ' ') -NoNewWindow -PassThru
    $null = $p.Handle   # keeps the handle open so ExitCode is available afterwards
    $p.WaitForExit()
    return $p.ExitCode
}

function Install-PythonWithWinget {
    $wingetArgs = @('install', '--id', 'Python.Python.3.13', '-e', '--source', 'winget', '--scope', 'user')
    if ($DryRun) {
        Write-Plan ('run: winget ' + ($wingetArgs -join ' '))
        return $false
    }
    Write-Info 'Installing Python 3.13 with winget. This can take a few minutes.'
    Write-Info 'If winget asks you to agree to its terms, type Y and press Enter.'
    $code = Invoke-Winget $wingetArgs
    if ($null -eq $code) {
        Write-Caution 'winget (the Windows app installer) is not available on this PC.'
        return $false
    }
    if ($code -ne 0) { Write-Caution "winget finished with code $code. Setup will check whether Python is there anyway." }
    return $true
}

function Show-PythonCandidates([object[]]$Candidates) {
    foreach ($c in $Candidates) {
        $extras = @()
        if ($c.HasPythonw) { $extras += 'has pythonw.exe' } else { $extras += 'no pythonw.exe' }
        $extras += "found via $($c.Source)"
        $text = "Python $($c.VersionText) at $($c.Path) ($($extras -join ', '))"
        if ($c.Usable) { Write-Info "  - $text" } else { Write-Info "  - $text - not usable: $($c.Problem)" }
    }
}

function Select-Python {
    $candidates = @(Find-PythonCandidates)
    if ($DryRun -and $candidates.Count -gt 0) {
        Write-Info 'Pythons found on this laptop:'
        Show-PythonCandidates $candidates
    }
    $best = Get-BestPython $candidates

    if ($null -eq $best) {
        Write-Caution 'No suitable Python was found. PhoneCam needs Python 3.10 or newer (64-bit).'
        if (-not $DryRun -and $candidates.Count -gt 0) { Show-PythonCandidates $candidates }
        Write-Info 'Setup can install Python 3.13 from python.org for you with winget (free, no administrator rights needed).'
        if (Read-YesNo 'Install Python 3.13 now?' $false) {
            if (Install-PythonWithWinget) { $best = Get-BestPython @(Find-PythonCandidates) }
        }
        if ($null -eq $best) {
            if ($DryRun) {
                Write-Caution 'Without Python, a real run would stop here.'
                return $null
            }
            Stop-Setup ("PhoneCam needs Python. Install it from https://www.python.org/downloads/windows/ " +
                        "(choose the 'Windows installer (64-bit)' for Python 3.13), then run setup.ps1 again.")
        }
    } elseif (-not $best.HasPythonw) {
        Write-Info "Found $($best.Label) $($best.VersionText):"
        Write-Info "  $($best.Path)"
        Write-Info 'This Python has no pythonw.exe (the "no console window" version of Python).'
        Write-Info 'That is fine: PhoneCam hides its own console window, so it works normally with it.'
        Write-Info 'If you prefer, setup can install the standard Python 3.13 from python.org instead'
        Write-Info '(free, about 30 MB, no administrator rights needed).'
        if (Read-YesNo 'Install Python 3.13 now?' $false) {
            if (Install-PythonWithWinget) {
                $newBest = Get-BestPython @(Find-PythonCandidates)
                if ($newBest) { $best = $newBest }
            }
        }
    }

    Write-Good "Using $($best.Label) $($best.VersionText) ($($best.Path))"
    return $best
}

# ----------------------------------------------------------------------------- PhoneCam's venv

function Read-PyvenvCfg([string]$Path) {
    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) { return $null }
    $values = @{}
    foreach ($line in (Get-Content -LiteralPath $Path -Encoding UTF8)) {
        if ($line -match '^\s*([^=]+?)\s*=\s*(.*?)\s*$') { $values[$Matches[1].ToLowerInvariant()] = $Matches[2] }
    }
    return $values
}

function Get-VenvPython([string]$Dir) { return (Join-Path $Dir 'Scripts\python.exe') }

function Get-VenvStatus {
    <# Can the existing venv be reused with this Python? Returns Usable + a plain-English Reason. #>
    param([string]$Dir, $Python)
    $venvPython = Get-VenvPython $Dir
    if (-not (Test-Path -LiteralPath $Dir)) { return [pscustomobject]@{ Exists = $false; Usable = $false; Reason = 'it does not exist yet' } }
    if (-not (Test-Path -LiteralPath $venvPython)) { return [pscustomobject]@{ Exists = $true; Usable = $false; Reason = 'it is incomplete' } }
    $cfg = Read-PyvenvCfg (Join-Path $Dir 'pyvenv.cfg')
    if ($null -eq $cfg -or -not $cfg.ContainsKey('home')) {
        return [pscustomobject]@{ Exists = $true; Usable = $false; Reason = 'its settings file is missing' }
    }
    if ((Get-NormalizedPath $cfg['home']) -ne (Get-NormalizedPath (Split-Path -Parent $Python.Path))) {
        return [pscustomobject]@{ Exists = $true; Usable = $false; Reason = 'it was made with a different Python' }
    }
    $cfgVersion = $null
    foreach ($k in @('version', 'version_info')) {
        if ($cfg.ContainsKey($k) -and $cfg[$k] -match '^(\d+)\.(\d+)') { $cfgVersion = "$($Matches[1]).$($Matches[2])"; break }
    }
    if ($cfgVersion -and $cfgVersion -ne "$($Python.Version.Major).$($Python.Version.Minor)") {
        return [pscustomobject]@{ Exists = $true; Usable = $false; Reason = 'Python was updated since it was made' }
    }
    $r = Invoke-Program -FilePath $venvPython -ArgumentList @('-I', '-B', '-c', 'import sys, pip') -TimeoutSeconds 60
    if ($r.ExitCode -ne 0) { return [pscustomobject]@{ Exists = $true; Usable = $false; Reason = 'it does not start any more' } }
    return [pscustomobject]@{ Exists = $true; Usable = $true; Reason = '' }
}

function New-PhoneCamVenv {
    param([string]$Dir, $Python)
    if (Test-Path -LiteralPath $Dir) {
        try {
            Remove-Item -LiteralPath $Dir -Recurse -Force
        } catch {
            Stop-Setup ("Could not remove the old PhoneCam environment at $Dir. Close PhoneCam (tray icon > Quit PhoneCam) " +
                        "and any other window that uses it, then run setup again.")
        }
    }
    Write-Info 'Creating it now...'
    $r = Invoke-Program -FilePath $Python.Path -ArgumentList @('-X', 'utf8', '-m', 'venv', $Dir) -TimeoutSeconds 300
    Write-SetupLog "python -m venv $Dir (exit $($r.ExitCode))" $r.Output
    if ($r.ExitCode -ne 0 -or -not (Test-Path -LiteralPath (Get-VenvPython $Dir))) {
        Stop-Setup "Could not create PhoneCam's Python environment. The details are in $LogPath."
    }
}

function Install-PhoneCamPackages([string]$VenvPython) {
    Write-Info 'Downloading and installing the add-ons PhoneCam needs (usually under a minute)...'
    $pipArgs = @('-X', 'utf8', '-m', 'pip', 'install', '--disable-pip-version-check', '--no-input',
                 '--only-binary=:all:', '-r', $RequirementsPath)
    $r = Invoke-Program -FilePath $VenvPython -ArgumentList $pipArgs -TimeoutSeconds 1200
    Write-SetupLog "pip install (exit $($r.ExitCode))" $r.Output
    return $r
}

function Test-PhoneCamPackages([string]$VenvPython) {
    $code = 'import aiohttp, numpy, PIL.Image, psutil, qrcode, pystray; ' +
            'from cryptography.hazmat.primitives.asymmetric import ec; print("imports ok")'
    $r = Invoke-Program -FilePath $VenvPython -ArgumentList @('-I', '-X', 'utf8', '-c', $code) -TimeoutSeconds 120
    Write-SetupLog "import check (exit $($r.ExitCode))" $r.Output
    return ($r.ExitCode -eq 0)
}

function Get-VenvBaseExecutable([string]$VenvPython) {
    # In a venv the process that really listens on the network is the *base* interpreter
    # (the venv's python.exe is only a small launcher), so the firewall rule targets it.
    $code = "import sys; print(getattr(sys, '_base_executable', '') or sys.executable)"
    $r = Invoke-Program -FilePath $VenvPython -ArgumentList @('-I', '-B', '-X', 'utf8', '-c', $code) -TimeoutSeconds 60
    if ($r.ExitCode -ne 0) { return $null }
    $path = @($r.Output -split "`r?`n" | Where-Object { $_.Trim() -ne '' } | Select-Object -First 1)
    if ($path.Count -eq 1 -and (Test-Path -LiteralPath $path[0].Trim())) { return $path[0].Trim() }
    return $null
}

function Set-ConfiguredPort([string]$VenvPython, [int]$NewPort) {
    # Uses PhoneCam's own config code so the file format always matches what the app expects.
    $code = 'import sys; sys.path.insert(0, sys.argv[1]); from phonecam.config import load_config, save_config; ' +
            'c = load_config(); c.port = int(sys.argv[2]); save_config(c); print(load_config().port)'
    $r = Invoke-Program -FilePath $VenvPython -ArgumentList @('-I', '-B', '-X', 'utf8', '-c', $code, $ProjectDir, [string]$NewPort) -TimeoutSeconds 60
    Write-SetupLog "save port $NewPort (exit $($r.ExitCode))" $r.Output
    $last = @(Get-LastLines $r.Output 1)
    return ($r.ExitCode -eq 0 -and $last.Count -eq 1 -and $last[0].Trim() -eq [string]$NewPort)
}

function Get-RequirementNames {
    if (-not (Test-Path -LiteralPath $RequirementsPath)) { return @() }
    return @(Get-Content -LiteralPath $RequirementsPath | ForEach-Object { $_.Trim() } |
             Where-Object { $_ -ne '' -and -not $_.StartsWith('#') })
}

# ----------------------------------------------------------------------------- OBS virtual camera

function Get-VirtualCameraInfo {
    <# Reads (never writes) the OBS virtual camera's registration and display names. #>
    $info = [ordered]@{ Installed = $false; DllPath = ''; Name64 = $null; Name32 = $null }
    try {
        $hkcr = [Microsoft.Win32.RegistryKey]::OpenBaseKey([Microsoft.Win32.RegistryHive]::ClassesRoot, [Microsoft.Win32.RegistryView]::Registry64)
        $key = $hkcr.OpenSubKey("CLSID\$ObsClsid\InprocServer32")
        if ($key) {
            $dll = [string]$key.GetValue('')
            $key.Close()
            $info.DllPath = $dll
            $info.Installed = [bool]($dll -and (Test-Path -LiteralPath $dll -PathType Leaf))
        }
        $hklm = [Microsoft.Win32.RegistryKey]::OpenBaseKey([Microsoft.Win32.RegistryHive]::LocalMachine, [Microsoft.Win32.RegistryView]::Registry64)
        $instance = "CLSID\$VideoInputCategory\Instance\$ObsClsid"
        $key = $hklm.OpenSubKey("SOFTWARE\Classes\$instance")
        if ($key) { $info.Name64 = [string]$key.GetValue('FriendlyName'); $key.Close() }
        $key = $hklm.OpenSubKey("SOFTWARE\WOW6432Node\Classes\$instance")
        if ($key) { $info.Name32 = [string]$key.GetValue('FriendlyName'); $key.Close() }
    } catch { }
    return [pscustomobject]$info
}

function Get-CurrentCameraName($Camera) {
    if ($Camera.Name64) { return $Camera.Name64 }
    if ($Camera.Name32) { return $Camera.Name32 }
    return $ObsCameraName
}

# ----------------------------------------------------------------------------- firewall (read-only checks)

function Get-ProgramFirewallRules([string[]]$Programs) {
    <# Enabled inbound firewall rules (any action) for these programs. Read-only. #>
    $targets = @($Programs | ForEach-Object { Get-NormalizedPath $_ })
    $found = @()
    foreach ($filter in @(Get-NetFirewallApplicationFilter -ErrorAction Stop)) {
        $program = [string]$filter.Program
        if (-not $program -or $program -eq 'Any' -or $program -eq 'System') { continue }
        if ($targets -notcontains (Get-NormalizedPath $program)) { continue }
        foreach ($rule in @($filter | Get-NetFirewallRule -ErrorAction SilentlyContinue)) {
            if ($rule.Direction -eq 'Inbound' -and $rule.Enabled -eq 'True') { $found += $rule }
        }
    }
    return $found
}

function Find-BlockingFirewallRules([object[]]$Rules) {
    <# The Block rules among $Rules. Windows creates them when someone clicks "Cancel" on
       a Windows Security Alert, and they win over any Allow rule. #>
    return @(@($Rules) | Where-Object { $null -ne $_ -and [string]$_.Action -eq 'Block' })
}

function Test-BroadAllowRule {
    <# An Allow rule (not one of PhoneCam's own) that opens more than PhoneCam's rule does:
       any other port or port list, or connections from anywhere but the local subnet. #>
    param([string]$Group, [string]$LocalPorts, [string]$RemoteAddresses, [int]$RulePort)
    if ($Group -eq $FirewallGroup) { return $false }
    return ($LocalPorts -ne [string]$RulePort -or $RemoteAddresses -ne 'LocalSubnet')
}

function Find-BroadAllowFirewallRules([object[]]$Rules, [int]$RulePort) {
    <# Enabled inbound Allow rules for PhoneCam's Python that open more than PhoneCam needs.
       Windows creates them when someone clicks "Allow" on a Windows Security Alert: they
       let every program run with this Python accept connections on any port, from any
       address. Returns objects with Rule and a plain-English Scope. #>
    $found = @()
    foreach ($rule in @($Rules)) {
        if ($null -eq $rule -or [string]$rule.Action -ne 'Allow') { continue }
        $ports = $rule | Get-NetFirewallPortFilter
        $addresses = $rule | Get-NetFirewallAddressFilter
        $localPorts = (@($ports.LocalPort) -join ',')
        $remote = (@($addresses.RemoteAddress) -join ',')
        if (Test-BroadAllowRule -Group ([string]$rule.Group) -LocalPorts $localPorts -RemoteAddresses $remote -RulePort $RulePort) {
            $scope = "$($ports.Protocol), port $localPorts, from $remote, network types: $($rule.Profile)"
            $found += [pscustomobject]@{ Rule = $rule; Scope = $scope }
        }
    }
    return $found
}

function Get-StillEnabledRuleNames([string[]]$Names) {
    <# Which of these firewall rules are still turned on (read-only re-check). #>
    $still = @()
    foreach ($name in @($Names)) {
        if (-not $name) { continue }
        $rule = Get-NetFirewallRule -Name $name -ErrorAction SilentlyContinue
        if ($rule -and [string]$rule.Enabled -eq 'True') { $still += $name }
    }
    return $still
}

function Test-PhoneCamFirewallRules([string[]]$Programs, [int]$RulePort) {
    <# True when the PhoneCam rules already exist exactly as setup would create them,
       so no administrator prompt is needed. #>
    try {
        $rules = @(Get-NetFirewallRule -Group $FirewallGroup -ErrorAction SilentlyContinue)
        if ($rules.Count -ne $Programs.Count) { return $false }
        foreach ($program in $Programs) {
            $ok = $false
            foreach ($rule in $rules) {
                if ($rule.Enabled -ne 'True' -or $rule.Direction -ne 'Inbound' -or $rule.Action -ne 'Allow') { continue }
                if ([string]$rule.Profile -ne 'Any') { continue }
                $app = $rule | Get-NetFirewallApplicationFilter
                if ((Get-NormalizedPath $app.Program) -ne (Get-NormalizedPath $program)) { continue }
                $ports = $rule | Get-NetFirewallPortFilter
                $addresses = $rule | Get-NetFirewallAddressFilter
                if ([string]$ports.Protocol -eq 'TCP' -and (@($ports.LocalPort) -join ',') -eq [string]$RulePort -and
                    (@($addresses.RemoteAddress) -join ',') -eq 'LocalSubnet') { $ok = $true; break }
            }
            if (-not $ok) { return $false }
        }
        return $true
    } catch {
        return $false
    }
}

function Test-PublicInboundAllowed {
    # "Block all incoming connections" (Windows Security) overrides every allow rule.
    try {
        $publicProfile = Get-NetFirewallProfile -Name Public -PolicyStore ActiveStore -ErrorAction Stop
        return ([string]$publicProfile.AllowInboundRules -ne 'False')
    } catch {
        return $true
    }
}

# ----------------------------------------------------------------------------- the administrator step

$SetupAdminTemplate = @'
# PhoneCam setup - administrator step. Run once with administrator rights by setup.ps1;
# the command Windows runs pins this script's SHA-256, so a changed copy never runs.
# First: use only Windows' own PowerShell modules (a module planted in a folder the
# user can write to must never be loaded with administrator rights).
$env:PSModulePath = $PSHOME + '\Modules'
$ErrorActionPreference = 'Stop'
$Port = __PORT__
$Programs = @(__PROGRAMS__)
$DisableRuleNames = @(__DISABLE_RULES__)
$CameraName = __CAMERA_NAME__
$Instance = 'CLSID\{860BB310-5D01-11d0-BD3B-00A0C911CE86}\Instance\{A3FCE0F5-3493-419F-958A-ABA1250EC20B}'
# 64-bit view (what HKCR shows 64-bit apps) and the 32-bit view (WOW6432Node) for 32-bit apps.
$CameraKeys = @(
    ('Registry::HKEY_LOCAL_MACHINE\SOFTWARE\Classes\' + $Instance),
    ('Registry::HKEY_LOCAL_MACHINE\SOFTWARE\WOW6432Node\Classes\' + $Instance)
)
$firewallOk = $false; $cameraOk = $true; $cameraKeys = 0; $disabled = 0

# a. Replace PhoneCam's firewall rules: inbound TCP on one port, only from the local
#    subnet (the phone on the hotspot), only for this Python.
try {
    Get-NetFirewallRule -Group 'PhoneCam' -ErrorAction SilentlyContinue | Remove-NetFirewallRule
    foreach ($program in $Programs) {
        $name = 'PhoneCam - phone camera link (' + [System.IO.Path]::GetFileName($program) + ')'
        $null = New-NetFirewallRule -DisplayName $name -Group 'PhoneCam' `
            -Description 'Lets your phone, on the same local network (for example its Wi-Fi hotspot), send its camera picture to PhoneCam. Added by PhoneCam setup.ps1; removed by uninstall.ps1.' `
            -Direction Inbound -Action Allow -Protocol TCP -LocalPort $Port -RemoteAddress LocalSubnet `
            -Profile Any -Program $program -Enabled True
    }
    $firewallOk = $true
} catch { }

# b. Turn off old Block rules for this Python (they override Allow rules) and, if the
#    user agreed, broader Allow rules for it.
foreach ($ruleName in $DisableRuleNames) {
    try {
        Disable-NetFirewallRule -Name $ruleName
        $disabled++
    } catch { }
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
# bit 1 camera ok, bits 2-3 camera keys updated, bits 4-11 rules turned off.
$code = 0x10000000
if ($firewallOk) { $code = $code -bor 1 }
if ($cameraOk) { $code = $code -bor 2 }
$code = $code -bor ([Math]::Min($cameraKeys, 3) -shl 2)
$code = $code -bor ([Math]::Min($disabled, 255) -shl 4)
exit $code
'@

function New-SetupAdminScript {
    <# Builds the elevated script. Every value is embedded as a single-quoted literal
       (quotes doubled), so paths can never break out of the string. #>
    param([int]$RulePort, [string[]]$Programs, [string[]]$DisableRuleNames, [string]$CameraName)
    $text = $SetupAdminTemplate.Replace('__PORT__', [string]$RulePort)
    $text = $text.Replace('__PROGRAMS__', (ConvertTo-PsArrayItems $Programs))
    $text = $text.Replace('__DISABLE_RULES__', (ConvertTo-PsArrayItems $DisableRuleNames))
    $text = $text.Replace('__CAMERA_NAME__', (ConvertTo-PsLiteral $CameraName))
    return $text
}

function ConvertFrom-SetupAdminExitCode([int]$Code) {
    <# Decodes the administrator step's exit code ($null when it did not finish). #>
    if (($Code -band 0xF0000000) -ne 0x10000000) { return $null }
    return [pscustomobject]@{
        FirewallOk    = [bool]($Code -band 1)
        CameraOk      = [bool]($Code -band 2)
        CameraKeys    = (($Code -shr 2) -band 3)
        RulesDisabled = (($Code -shr 4) -band 255)
    }
}

function Get-WindowsPowerShellPath {
    # Always the 64-bit powershell.exe, so registry paths are not redirected.
    $root = $env:SystemRoot
    if ([Environment]::Is64BitOperatingSystem -and -not [Environment]::Is64BitProcess) {
        $native = Join-Path $root 'Sysnative\WindowsPowerShell\v1.0\powershell.exe'
        if (Test-Path -LiteralPath $native) { return $native }
    }
    return (Join-Path $root 'System32\WindowsPowerShell\v1.0\powershell.exe')
}

function Test-UacCancelled($ErrorRecord) {
    $e = $ErrorRecord.Exception
    while ($e) {
        if ($e -is [System.ComponentModel.Win32Exception] -and $e.NativeErrorCode -eq 1223) { return $true }
        $e = $e.InnerException
    }
    return ($ErrorRecord.Exception.Message -match 'cancel')
}

function Get-Sha256Hex([byte[]]$Bytes) {
    $sha = [System.Security.Cryptography.SHA256]::Create()
    try {
        return ([System.BitConverter]::ToString($sha.ComputeHash($Bytes))).Replace('-', '')
    } finally {
        $sha.Dispose()
    }
}

function New-ElevationStub([string]$ScriptPath, [string]$Hash) {
    <# The short command the elevated PowerShell runs; it is part of the command line the
       user approves. It pins PSModulePath first (string concatenation: Join-Path itself
       would load a module), checks the script file's SHA-256 (exit 97 if it was changed)
       and then runs exactly the bytes it checked, so swapping the file while the
       permission prompt waits achieves nothing. Only .NET and language features. #>
    return ('$env:PSModulePath=$PSHOME+''\Modules'';' +
            '$b=[IO.File]::ReadAllBytes(' + (ConvertTo-PsLiteral $ScriptPath) + ');' +
            '$s=[Security.Cryptography.SHA256]::Create();' +
            '$h=[BitConverter]::ToString($s.ComputeHash($b)).Replace(''-'','''');' +
            'if($h -ne ''' + $Hash + '''){exit 97};' +
            '& ([ScriptBlock]::Create([Text.Encoding]::UTF8.GetString($b).TrimStart([char]0xFEFF)))')
}

function Get-ElevationArguments([string]$ScriptPath, [byte[]]$Bytes) {
    <# powershell.exe arguments that run the script file through the hash-pinning stub
       (all ASCII: the stub travels as -EncodedCommand, well under the length limit). #>
    $stub = New-ElevationStub -ScriptPath $ScriptPath -Hash (Get-Sha256Hex $Bytes)
    $encoded = [Convert]::ToBase64String([System.Text.Encoding]::Unicode.GetBytes($stub))
    return ('-NoProfile -NonInteractive -ExecutionPolicy Bypass -WindowStyle Hidden -EncodedCommand ' + $encoded)
}

function Invoke-ElevatedScript([string]$ScriptText) {
    <# Runs $ScriptText once with administrator rights (one UAC prompt) and returns
       Status ('ok' | 'cancelled' | 'failed'), Code (the script's exit code) and Message.
       The script file lives in the user's temp folder, which any program the user runs
       can write to; the hash-pinning stub (New-ElevationStub) makes that safe. Results
       come back only through the exit code (marker bit 28), never through a file. #>
    $dir = Join-Path ([System.IO.Path]::GetTempPath()) ('PhoneCam-admin-' + [guid]::NewGuid().ToString('N'))
    $scriptPath = Join-Path $dir 'phonecam-admin.ps1'
    try {
        [void](New-Item -ItemType Directory -Path $dir -Force)
        # UTF-8 without BOM; the stub decodes it as UTF-8, so non-English paths are kept.
        $bytes = (New-Object System.Text.UTF8Encoding($false)).GetBytes($ScriptText)
        [System.IO.File]::WriteAllBytes($scriptPath, $bytes)
        $argLine = Get-ElevationArguments -ScriptPath $scriptPath -Bytes $bytes
        try {
            $p = Start-Process -FilePath (Get-WindowsPowerShellPath) -ArgumentList $argLine -Verb RunAs -Wait -PassThru -WindowStyle Hidden
        } catch {
            if (Test-UacCancelled $_) {
                return [pscustomobject]@{ Status = 'cancelled'; Code = $null; Message = $_.Exception.Message }
            }
            return [pscustomobject]@{ Status = 'failed'; Code = $null; Message = $_.Exception.Message }
        }
        $exitCode = $null
        try { if ($p) { $exitCode = [int]$p.ExitCode } } catch { }
        if ($null -ne $exitCode -and ($exitCode -band 0xF0000000) -eq 0x10000000) {
            return [pscustomobject]@{ Status = 'ok'; Code = $exitCode; Message = '' }
        }
        if ($exitCode -eq 97) {
            return [pscustomobject]@{ Status = 'failed'; Code = $exitCode
                Message = 'Its script file was changed while Windows was asking for permission, so it was not run.' }
        }
        $shown = if ($null -eq $exitCode) { '?' } else { [string]$exitCode }
        return [pscustomobject]@{ Status = 'failed'; Code = $exitCode; Message = "The administrator step stopped early (exit code $shown)." }
    } finally {
        Remove-Item -LiteralPath $dir -Recurse -Force -ErrorAction SilentlyContinue
    }
}

# ----------------------------------------------------------------------------- shortcuts

function Get-LauncherCommand([string]$BaseExecutable) {
    <# Same rule as phonecam/system.py launcher_command(): use the venv's pythonw.exe only
       when the base Python really has pythonw.exe; otherwise python.exe, minimized (the
       app hides its console right away). #>
    $basePythonw = Join-Path (Split-Path -Parent $BaseExecutable) 'pythonw.exe'
    if (Test-Path -LiteralPath $basePythonw) {
        $target = Join-Path $VenvDir 'Scripts\pythonw.exe'
        $style = 1
    } else {
        $target = Join-Path $VenvDir 'Scripts\python.exe'
        $style = 7
    }
    return [pscustomobject]@{ Target = $target; Arguments = ('"' + $PywPath + '"'); WindowStyle = $style }
}

function Set-PhoneCamShortcut {
    param([string]$Path, $Launcher, [string]$ExtraArguments = '', [string]$Icon)
    $shell = New-Object -ComObject WScript.Shell
    try {
        $dir = Split-Path -Parent $Path
        if (-not (Test-Path -LiteralPath $dir)) { [void](New-Item -ItemType Directory -Path $dir -Force) }
        $link = $shell.CreateShortcut($Path)
        $link.TargetPath = $Launcher.Target
        $link.Arguments = ($Launcher.Arguments + $ExtraArguments)
        $link.WorkingDirectory = $ProjectDir
        $link.WindowStyle = $Launcher.WindowStyle
        $link.Description = $ShortcutDescription
        if ($Icon -and (Test-Path -LiteralPath $Icon)) { $link.IconLocation = "$Icon,0" }
        $link.Save()
    } finally {
        [void][System.Runtime.InteropServices.Marshal]::ReleaseComObject($shell)
    }
}

# ----------------------------------------------------------------------------- Settings > Apps entry

function Get-PhoneCamVersion {
    $init = Join-Path $ProjectDir 'phonecam\__init__.py'
    try {
        $m = Select-String -LiteralPath $init -Pattern '__version__\s*=\s*"([^"]+)"' -ErrorAction Stop | Select-Object -First 1
        if ($m) { return $m.Matches[0].Groups[1].Value }
    } catch { }
    return ''
}

function Register-PhoneCamUninstaller([string]$UninstallCommand, [string]$Icon) {
    <# Per-user entry (HKCU, no administrator rights) in Settings > Apps > Installed apps.
       uninstall.ps1 deletes it again. #>
    $key = [Microsoft.Win32.Registry]::CurrentUser.CreateSubKey($UninstallKeyPath)
    try {
        $key.SetValue('DisplayName', 'PhoneCam', [Microsoft.Win32.RegistryValueKind]::String)
        $version = Get-PhoneCamVersion
        if ($version) { $key.SetValue('DisplayVersion', $version, [Microsoft.Win32.RegistryValueKind]::String) }
        $key.SetValue('UninstallString', $UninstallCommand, [Microsoft.Win32.RegistryValueKind]::String)
        $key.SetValue('InstallLocation', $ProjectDir, [Microsoft.Win32.RegistryValueKind]::String)
        if ($Icon) { $key.SetValue('DisplayIcon', $Icon, [Microsoft.Win32.RegistryValueKind]::String) }
        $key.SetValue('NoModify', 1, [Microsoft.Win32.RegistryValueKind]::DWord)
        $key.SetValue('NoRepair', 1, [Microsoft.Win32.RegistryValueKind]::DWord)
    } finally {
        $key.Close()
    }
}

# ----------------------------------------------------------------------------- main

function Invoke-Setup {
    param([int]$RequestedPort, [bool]$PortGiven)

    Write-Host ''
    Write-Host 'PhoneCam setup' -ForegroundColor Cyan
    Write-Host '==============' -ForegroundColor Cyan
    Write-Info 'This sets up PhoneCam so your phone camera can be used as a webcam on this laptop.'
    if ($DryRun) {
        Write-Host '  DRY RUN: setup will only show what it would do. Nothing will be changed.' -ForegroundColor Magenta
    }
    # Release layout: <folder>\PhoneCam.exe next to <folder>\source\setup.ps1. The exe sets
    # itself up (its "Finish setup" button); this script is the run-from-source route.
    $releaseExe = Join-Path (Split-Path -Parent $ProjectDir) 'PhoneCam.exe'
    if ((Split-Path -Leaf $ProjectDir) -ieq 'source' -and (Test-Path -LiteralPath $releaseExe -PathType Leaf)) {
        Write-Info "Tip: to simply use PhoneCam you don't need this setup. Double-click PhoneCam.exe instead:"
        Write-Info "  $releaseExe"
        Write-Info 'This setup runs PhoneCam from its source code instead (with its own Python environment).'
        Write-Info 'Use one or the other: both create the same PhoneCam shortcuts.'
    }

    # ---------------------------------------------------------------- basic checks
    if ((Test-RunningElevated) -and (Test-UacEnabled)) {
        $why = ('Setup is running as administrator. Please run it from a normal PowerShell window ' +
                '(not "Run as administrator" or "Terminal (Admin)"): it asks for administrator permission ' +
                'itself, only for the one step that needs it. As administrator, PhoneCam would run with full ' +
                'administrator rights, and if the administrator is another account it would be set up for that account.')
        if ($DryRun) { Write-Caution ($why + ' (A real run would stop here.)') }
        else { Stop-Setup $why }
    }
    if (-not [Environment]::Is64BitOperatingSystem) { Stop-Setup 'PhoneCam needs 64-bit Windows 10 or 11.' }
    if (-not (Test-Path -LiteralPath $RequirementsPath)) {
        Stop-Setup "setup.ps1 must stay in the PhoneCam folder. The file requirements.txt is missing from $ProjectDir."
    }
    if (-not (Test-Path -LiteralPath $PywPath)) {
        if ($DryRun) {
            Write-Caution "PhoneCam.pyw was not found in $ProjectDir (a real run would stop here)."
        } else {
            Stop-Setup "setup.ps1 must stay in the PhoneCam folder, next to PhoneCam.pyw. It is missing from $ProjectDir."
        }
    }
    if (Test-IsTemporaryFolder $ProjectDir) {
        Stop-Setup ("The PhoneCam folder is inside a temporary folder (perhaps it was opened straight from a zip file). " +
                    "Copy or extract the PhoneCam folder to a permanent place, such as $(Join-Path $env:USERPROFILE 'PhoneCam'), and run setup.ps1 from there.")
    }
    # The shortcuts point into this folder, so it has to stay where it is.
    $riskyReason = Get-RiskyFolderReason $ProjectDir
    if ($riskyReason) {
        $suggested = Join-Path $env:USERPROFILE 'PhoneCam'
        Write-Caution "The PhoneCam folder is $riskyReason."
        Write-Caution 'The shortcuts (and "start with Windows") point into this folder, so if it is deleted, moved or'
        Write-Caution 'cleaned up, PhoneCam silently stops starting. Better: move the whole PhoneCam folder to a'
        Write-Caution "permanent place of your own, for example $suggested, and run setup.ps1 from there."
        if ($DryRun) {
            Write-Plan 'ask whether to set PhoneCam up from this folder anyway (suggested answer: No, which stops setup).'
        } elseif (-not (Read-YesNo 'Set PhoneCam up from this folder anyway?' $false)) {
            Stop-Setup "Setup stopped, nothing was changed. Move the PhoneCam folder to a permanent place (for example $suggested) and run setup.ps1 from there."
        }
    }

    # Port: an explicit -Port wins; otherwise keep the port PhoneCam already uses.
    $config = Read-JsonFile $ConfigJsonPath
    $appPort = $DefaultPort
    $configPort = Get-JsonValue $config 'port' $null
    if ($configPort -is [int] -or $configPort -is [long]) {
        if ($configPort -ge 1024 -and $configPort -le 65535) { $appPort = [int]$configPort }
    }
    if ($PortGiven) {
        if ($RequestedPort -lt 1024 -or $RequestedPort -gt 65535) { Stop-Setup 'The port must be a number from 1024 to 65535.' }
        $port = $RequestedPort
    } else {
        $port = $appPort
    }
    Write-Info "Project folder: $ProjectDir"
    Write-Info "Phone connection port: $port"

    # A running PhoneCam keeps its files in use, so close it first.
    if (@(Get-PhoneCamProcesses).Count -gt 0) {
        Write-Caution 'PhoneCam is running right now. It has to be closed so setup can update it.'
        if (Read-YesNo 'Close PhoneCam now?' $true) {
            if ($DryRun) {
                Write-Plan 'close PhoneCam.'
            } elseif (Stop-PhoneCam) {
                Write-Good 'PhoneCam was closed.'
            } else {
                Stop-Setup 'PhoneCam could not be closed. Quit it from its tray icon (right-click > Quit PhoneCam), then run setup again.'
            }
        } elseif (-not $DryRun) {
            Stop-Setup 'Setup stopped and PhoneCam keeps running. Quit PhoneCam from its tray icon, then run setup again.'
        }
    }

    # ---------------------------------------------------------------- 1. Python
    Write-Section "Step 1 of ${TotalSteps}: Finding Python"
    $python = Select-Python
    if ($null -eq $python) { return 1 }   # dry run without any Python

    # ---------------------------------------------------------------- 2. venv + add-ons
    Write-Section "Step 2 of ${TotalSteps}: Setting up PhoneCam's own Python environment"
    $venvPython = Get-VenvPython $VenvDir
    $status = Get-VenvStatus -Dir $VenvDir -Python $python
    $packages = Get-RequirementNames
    if ($DryRun) {
        if ($status.Usable) {
            Write-Plan "reuse the existing environment at $VenvDir."
        } elseif ($status.Exists) {
            Write-Plan "rebuild the environment at $VenvDir, because $($status.Reason)."
        } else {
            Write-Plan "create the environment at $VenvDir."
        }
        Write-Plan ("install or update these add-ons (ready-made packages only): " + ($packages -join ', '))
        Write-Plan 'check that all add-ons load.'
        $baseExe = $python.Path
    } else {
        if (-not (Test-Path -LiteralPath $InstallDir)) { [void](New-Item -ItemType Directory -Path $InstallDir -Force) }
        Write-Utf8File $LogPath ("PhoneCam setup log, started $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')`r`n" +
                                 "Python: $($python.Path) ($($python.VersionText))`r`n")
        $rebuilt = $false
        if ($status.Usable) {
            Write-Info "Reusing $VenvDir"
        } else {
            if ($status.Exists) { Write-Info "Rebuilding $VenvDir, because $($status.Reason)." }
            else { Write-Info "Location: $VenvDir" }
            New-PhoneCamVenv -Dir $VenvDir -Python $python
            $rebuilt = $true
        }
        $pip = Install-PhoneCamPackages $venvPython
        $importsOk = ($pip.ExitCode -eq 0) -and (Test-PhoneCamPackages $venvPython)
        if (-not $importsOk -and -not $rebuilt) {
            # A reused environment can be damaged in ways the quick check misses: start fresh once.
            Write-Caution 'The existing environment does not work properly. Rebuilding it from scratch...'
            New-PhoneCamVenv -Dir $VenvDir -Python $python
            $pip = Install-PhoneCamPackages $venvPython
            $importsOk = ($pip.ExitCode -eq 0) -and (Test-PhoneCamPackages $venvPython)
        }
        if (-not $importsOk) {
            if ($pip.ExitCode -ne 0) {
                Write-Problem 'The add-ons could not be installed. The last lines of the installer output were:'
                foreach ($line in (Get-LastLines $pip.Output 12)) { Write-Host "      $line" -ForegroundColor DarkGray }
                if ((@($pip.Output) -join "`n") -match 'No matching distribution|Could not find a version') {
                    # Not a network problem: this Python is too new for the add-ons (no ready-made packages yet).
                    Stop-Setup ("The add-ons PhoneCam needs are not available yet for Python $($python.VersionText). " +
                                "Install Python 3.13 (run: winget install --id Python.Python.3.13 -e --source winget --scope user), " +
                                "then run setup again; it will pick the new Python. Full details: $LogPath")
                }
                Stop-Setup ("Could not download or install the add-ons PhoneCam needs. Make sure this laptop is connected " +
                            "to the internet (your phone's hotspot needs mobile data turned on), then run setup again. " +
                            "Full details: $LogPath")
            }
            Stop-Setup "The add-ons were installed but do not load. Run setup again; if it keeps failing, the details are in $LogPath."
        }
        Write-Good 'All add-ons are installed and working.'
        Add-Summary 'ok' "PhoneCam's Python environment is ready ($VenvDir)."

        $baseExe = Get-VenvBaseExecutable $venvPython
        if (-not $baseExe) { $baseExe = $python.Path }

        if ($port -ne $appPort) {
            if (Set-ConfiguredPort -VenvPython $venvPython -NewPort $port) {
                Write-Good "PhoneCam will use port $port."
            } else {
                Write-Caution "Could not save port $port in PhoneCam's settings ($ConfigJsonPath)."
                Add-Summary 'warn' "Port $port could not be saved in PhoneCam's settings."
            }
        }
    }
    if ($DryRun -and $port -ne $appPort) { Write-Plan "save port $port in $ConfigJsonPath." }

    # ---------------------------------------------------------------- 3. OBS virtual camera
    Write-Section "Step 3 of ${TotalSteps}: Checking the virtual camera (OBS Studio)"
    $camera = Get-VirtualCameraInfo
    if ($camera.Installed) {
        Write-Good 'The OBS Studio virtual camera is installed.'
        Write-Info "Video apps currently list it as: $(Get-CurrentCameraName $camera)"
    } else {
        Write-Caution 'The OBS Studio virtual camera was not found.'
        Write-Info "PhoneCam passes your phone's picture to video apps through the free virtual camera"
        Write-Info 'that comes with OBS Studio. OBS Studio only needs to be installed: you never have to open it.'
        if (Read-YesNo 'Install OBS Studio now with winget?' $true) {
            if ($DryRun) {
                Write-Plan 'run: winget install --id OBSProject.OBSStudio -e --source winget'
            } else {
                Write-Info 'Installing OBS Studio. This can take a few minutes. If Windows asks for permission, click Yes.'
                Write-Info 'If winget asks you to agree to its terms, type Y and press Enter.'
                $code = Invoke-Winget @('install', '--id', 'OBSProject.OBSStudio', '-e', '--source', 'winget')
                if ($null -eq $code) { Write-Caution 'winget (the Windows app installer) is not available on this PC.' }
                $camera = Get-VirtualCameraInfo
                if ($camera.Installed) { Write-Good 'OBS Studio is installed and its virtual camera is ready.' }
            }
        }
        if (-not $camera.Installed) {
            Write-Caution 'Continuing without it. PhoneCam will start, but video apps will not see the phone camera'
            Write-Caution 'until OBS Studio is installed (https://obsproject.com). Run setup again afterwards.'
            Add-Summary 'warn' 'OBS Studio is not installed yet, so video apps cannot see the phone camera. Install it and run setup again.'
        }
    }

    # ---------------------------------------------------------------- 4. administrator step
    Write-Section "Step 4 of ${TotalSteps}: Letting your phone connect (one administrator step)"
    $programs = @($baseExe)
    $basePythonw = Join-Path (Split-Path -Parent $baseExe) 'pythonw.exe'
    if (Test-Path -LiteralPath $basePythonw) { $programs += $basePythonw }

    Write-Info "Your phone's hotspot counts as a Public network, so Windows Firewall blocks connections"
    Write-Info 'from the phone to this laptop. Setup adds a firewall rule that opens only:'
    Write-Info "  - TCP port $port,"
    Write-Info '  - only to devices on the same local network (your phone),'
    Write-Info '  - only for the Python that runs PhoneCam:'
    foreach ($program in $programs) { Write-Info "      $program" }

    $firewallReady = Test-PhoneCamFirewallRules -Programs $programs -RulePort $port
    if ($firewallReady) { Write-Good 'These firewall rules are already in place.' }
    elseif ($DryRun) {
        foreach ($program in $programs) {
            Write-Plan ("add firewall rule 'PhoneCam - phone camera link (" + [System.IO.Path]::GetFileName($program) +
                        ")': inbound, allow, TCP $port, remote LocalSubnet, all network types, program $program")
        }
        $existing = @(Get-NetFirewallRule -Group $FirewallGroup -ErrorAction SilentlyContinue)
        if ($existing.Count -gt 0) { Write-Plan "replace the $($existing.Count) existing PhoneCam firewall rule(s)." }
    }

    if (-not (Test-PublicInboundAllowed)) {
        Write-Caution 'Windows Firewall is set to "Block all incoming connections" on public networks.'
        Write-Caution 'While that is on, your phone cannot connect, even with the rule above. To change it, open'
        Write-Caution 'Windows Security > Firewall & network protection > Public network and untick "Blocks all incoming connections".'
        Add-Summary 'warn' 'Windows Firewall blocks all incoming connections on public networks; the phone cannot connect until that is turned off.'
    }

    # b. Other rules for this Python: leftover Block rules, and broader Allow rules.
    $pythonRules = @()
    $ruleCheckOk = $true
    try {
        $pythonRules = @(Get-ProgramFirewallRules -Programs $programs)
    } catch {
        $ruleCheckOk = $false
        Write-Caution 'Could not check the other firewall rules for this Python (Windows Firewall did not answer).'
    }
    $blockRules = @(Find-BlockingFirewallRules $pythonRules)
    $broadRules = @()
    if ($ruleCheckOk) {
        try {
            $broadRules = @(Find-BroadAllowFirewallRules -Rules $pythonRules -RulePort $port)
        } catch {
            $ruleCheckOk = $false
            Write-Caution 'Could not check the other firewall rules for this Python (Windows Firewall did not answer).'
        }
    }
    $blockNames = @()
    $broadNames = @()
    if ($ruleCheckOk -and $blockRules.Count -eq 0) {
        Write-Good 'No old firewall rules are blocking this Python.'
    }
    if ($blockRules.Count -gt 0) {
        Write-Caution "Found $($blockRules.Count) old firewall rule(s) that BLOCK this Python from receiving connections:"
        foreach ($rule in $blockRules) { Write-Info "    - $($rule.DisplayName) (network types: $($rule.Profile))" }
        Write-Info 'They are usually left over from clicking "Cancel" on a Windows Security Alert. Block rules'
        Write-Info 'win over allow rules, so your phone could not connect while they are on.'
        if (Read-YesNo 'Turn these blocking rules off (in the same administrator step)?' $true) {
            $blockNames = @($blockRules | ForEach-Object { $_.Name })
            if ($DryRun) { Write-Plan "turn off $($blockNames.Count) blocking rule(s)." }
        } else {
            Add-Summary 'warn' 'Old firewall rules still block this Python; the phone may not be able to connect.'
        }
    }
    if ($ruleCheckOk -and $broadRules.Count -eq 0) {
        Write-Info 'Nothing else is opened.'
    }
    if ($broadRules.Count -gt 0) {
        Write-Caution "Found $($broadRules.Count) other firewall rule(s) that let this Python accept connections far more widely:"
        foreach ($item in $broadRules) { Write-Info "    - $($item.Rule.DisplayName) ($($item.Scope))" }
        Write-Info 'They were most likely created when someone clicked "Allow" on a Windows Security Alert for'
        Write-Info 'Python. They apply to every program run with this Python, not only PhoneCam, and on public'
        Write-Info "Wi-Fi they let any device reach it. PhoneCam does not need them: its own rule is enough."
        Write-Info 'Programs talking to this laptop itself are not affected. uninstall.ps1 can turn them back on.'
        if (Read-YesNo 'Turn these broader rules off (in the same administrator step)?' $true) {
            $broadNames = @($broadRules | ForEach-Object { $_.Rule.Name })
            if ($DryRun) {
                foreach ($item in $broadRules) { Write-Plan "turn off firewall rule '$($item.Rule.DisplayName)' (and remember it for uninstall.ps1)." }
            }
        } else {
            Write-Caution 'They stay on, so this Python stays reachable more widely than PhoneCam needs.'
            Add-Summary 'warn' 'Other firewall rules still let this Python accept connections from any device (Windows Security > Firewall & network protection > Advanced settings > Inbound Rules).'
        }
    }
    $disableNames = @($blockNames) + @($broadNames)
    $disabledBroadNames = @()

    # c. Camera display name.
    $previousSetup = Read-JsonFile $SetupJsonPath
    $originalName = [string](Get-JsonValue $previousSetup 'original_camera_name' '')
    $currentName = Get-CurrentCameraName $camera
    if (-not $originalName -or $originalName -eq $PhoneCamCameraName) {
        $originalName = if ($currentName -ne $PhoneCamCameraName) { $currentName } else { $ObsCameraName }
    }
    $cameraNameToSet = ''
    if ($camera.Installed) {
        Write-Info ''
        Write-Info "Video apps list the virtual camera as `"$currentName`". Setup can show it as"
        Write-Info "`"$PhoneCamCameraName`" instead, so it is easy to find. (If you update or reinstall"
        Write-Info 'OBS Studio, the name goes back to "OBS Virtual Camera"; just run setup again.)'
        $wantRename = Read-YesNo "Show the camera as `"$PhoneCamCameraName`" in video apps?" $true
        $names = @($camera.Name64, $camera.Name32) | Where-Object { $null -ne $_ }
        if ($wantRename) {
            if (@($names | Where-Object { $_ -ne $PhoneCamCameraName }).Count -gt 0) { $cameraNameToSet = $PhoneCamCameraName }
        } elseif (@($names | Where-Object { $_ -eq $PhoneCamCameraName }).Count -gt 0) {
            $cameraNameToSet = $originalName   # undo an earlier rename
        }
        if ($DryRun -and $cameraNameToSet) { Write-Plan "set the virtual camera's display name to `"$cameraNameToSet`"." }
    }

    $firewallOk = $firewallReady
    $needAdmin = (-not $firewallReady) -or ($disableNames.Count -gt 0) -or ($cameraNameToSet -ne '')
    if (-not $needAdmin) {
        Write-Good 'Everything here is already set up. No administrator permission is needed this time.'
        Add-Summary 'ok' "Windows Firewall lets your phone reach PhoneCam on port $port."
    } elseif ($DryRun) {
        Write-Plan 'show ONE Windows administrator prompt (UAC) to make the changes above.'
    } else {
        Write-Info ''
        Write-Info 'Windows will now ask: "Do you want to allow this app to make changes to your device?"'
        Write-Info 'for Windows PowerShell. Click Yes to apply the changes above.'
        $adminScript = New-SetupAdminScript -RulePort $port -Programs $programs -DisableRuleNames $disableNames -CameraName $cameraNameToSet
        $admin = Invoke-ElevatedScript $adminScript
        if ($admin.Status -eq 'ok') {
            $r = ConvertFrom-SetupAdminExitCode $admin.Code
            Write-SetupLog "administrator step (exit $($admin.Code))" ("firewall_ok=$($r.FirewallOk) camera_ok=$($r.CameraOk) " +
                                                                     "camera_keys=$($r.CameraKeys) rules_disabled=$($r.RulesDisabled)")
            # Check what Windows reports now (read-only), instead of trusting the step blindly.
            if (Test-PhoneCamFirewallRules -Programs $programs -RulePort $port) {
                $firewallOk = $true
                if (-not $firewallReady) { Write-Good "Firewall rule added: your phone can reach PhoneCam on port $port." }
                Add-Summary 'ok' "Windows Firewall lets your phone reach PhoneCam on port $port."
            } else {
                Write-Problem 'The firewall rule could not be added.'
                Add-Summary 'warn' 'The firewall rule could not be added; the phone may not be able to connect. Run setup again.'
            }
            if ($blockNames.Count -gt 0) {
                $stillBlocking = @(Get-StillEnabledRuleNames $blockNames)
                if ($stillBlocking.Count -eq 0) {
                    Write-Good 'The old blocking rules were turned off.'
                    Add-Summary 'ok' 'Old firewall rules that blocked Python were turned off.'
                } else {
                    Write-Caution "$($stillBlocking.Count) of $($blockNames.Count) blocking rules are still on."
                    Add-Summary 'warn' 'Some old firewall rules that block Python are still on.'
                }
            }
            if ($broadNames.Count -gt 0) {
                $stillBroad = @(Get-StillEnabledRuleNames $broadNames)
                $disabledBroadNames = @($broadNames | Where-Object { $stillBroad -notcontains $_ })
                if ($stillBroad.Count -eq 0) {
                    Write-Good 'The broader rules were turned off. Nothing else is opened for this Python.'
                    Add-Summary 'ok' 'Broader firewall rules for this Python were turned off (uninstall.ps1 can turn them back on).'
                } else {
                    Write-Caution "$($stillBroad.Count) of $($broadNames.Count) broader rules are still on."
                    Add-Summary 'warn' 'Some broader firewall rules for this Python are still on.'
                }
            }
            if ($cameraNameToSet) {
                if ((Get-CurrentCameraName (Get-VirtualCameraInfo)) -eq $cameraNameToSet) {
                    Write-Good "Video apps will show the camera as `"$cameraNameToSet`" (restart open video apps to see it)."
                } else {
                    Write-Caution 'The camera name could not be changed.'
                }
            }
        } elseif ($admin.Status -eq 'cancelled') {
            Write-Caution 'The administrator step was cancelled, so nothing was changed in Windows Firewall.'
            Write-Caution "PhoneCam will still run, but your phone can't connect until this step is done."
            Write-Caution 'To finish it later, run setup.ps1 again and click Yes when Windows asks.'
            Add-Summary 'warn' "Administrator step skipped: the phone can't connect yet. Run setup again and click Yes."
        } else {
            Write-Problem "The administrator step did not finish: $($admin.Message)"
            Write-Caution "PhoneCam will still run, but your phone may not be able to connect. Run setup.ps1 again to retry."
            Add-Summary 'warn' 'The administrator step did not finish; the phone may not be able to connect. Run setup again.'
        }
    }

    # Broader firewall rules setup turned off (now or in an earlier run), for uninstall.ps1.
    $rememberedRules = @()
    $knownNames = @()
    foreach ($item in @(Get-JsonValue $previousSetup 'disabled_firewall_rules' @())) {
        $ruleName = [string](Get-JsonValue $item 'name' '')
        if ($ruleName -and $knownNames -notcontains $ruleName) {
            $knownNames += $ruleName
            $rememberedRules += [pscustomobject]@{ name = $ruleName; display_name = [string](Get-JsonValue $item 'display_name' '') }
        }
    }
    foreach ($item in $broadRules) {
        $ruleName = [string]$item.Rule.Name
        if ($disabledBroadNames -contains $ruleName -and $knownNames -notcontains $ruleName) {
            $knownNames += $ruleName
            $rememberedRules += [pscustomobject]@{ name = $ruleName; display_name = [string]$item.Rule.DisplayName }
        }
    }

    # Save setup choices for uninstall.ps1 (and for the next run of setup).
    $cameraAfter = Get-VirtualCameraInfo
    $launcher = Get-LauncherCommand $baseExe
    $setupInfo = [ordered]@{
        port                 = $port
        renamed_camera       = ((Get-CurrentCameraName $cameraAfter) -eq $PhoneCamCameraName)
        original_camera_name = $originalName
        python               = $baseExe
        python_version       = $python.VersionText
        venv                 = $VenvDir
        project_dir          = $ProjectDir
        launcher             = [ordered]@{ target = $launcher.Target; arguments = $launcher.Arguments; window_style = $launcher.WindowStyle }
        firewall_ok          = [bool]$firewallOk
        disabled_firewall_rules = @($rememberedRules)
        uninstaller          = (Join-Path $InstallDir 'uninstall.ps1')
        updated              = (Get-Date -Format 's')
    }
    if ($DryRun) {
        Write-Plan "save setup choices to $SetupJsonPath."
    } else {
        Write-Utf8File $SetupJsonPath ([pscustomobject]$setupInfo | ConvertTo-Json -Depth 4)
    }

    # ---------------------------------------------------------------- 5. icon + shortcuts
    Write-Section "Step 5 of ${TotalSteps}: Creating shortcuts"
    $iconToUse = ''
    if ($DryRun) {
        Write-Plan "create the PhoneCam icon: $venvPython `"$PywPath`" --write-icon `"$IconPath`""
    } else {
        $r = Invoke-Program -FilePath $venvPython -ArgumentList @('-X', 'utf8', $PywPath, '--write-icon', $IconPath) -TimeoutSeconds 120
        Write-SetupLog "write icon (exit $($r.ExitCode))" $r.Output
        if ($r.ExitCode -eq 0 -and (Test-Path -LiteralPath $IconPath)) { $iconToUse = $IconPath }
        else { Write-Caution 'Could not create the PhoneCam icon; the shortcuts will use the Python icon instead.' }
    }

    $startMenuLink = Join-Path (Get-SpecialFolder 'Programs') $ShortcutName
    $desktopLink = Join-Path (Get-SpecialFolder 'Desktop') $ShortcutName
    $startupLink = Join-Path (Get-SpecialFolder 'Startup') $ShortcutName
    $styleText = if ($launcher.WindowStyle -eq 7) { 'minimized' } else { 'normal window' }
    Write-Info "Shortcuts start: $($launcher.Target) $($launcher.Arguments) ($styleText)"

    if ($DryRun) {
        Write-Plan "create the Start menu shortcut: $startMenuLink"
    } else {
        Set-PhoneCamShortcut -Path $startMenuLink -Launcher $launcher -Icon $iconToUse
        Write-Good 'Start menu shortcut "PhoneCam" created.'
        Add-Summary 'ok' 'Start menu shortcut "PhoneCam" created.'
    }

    if (Test-Path -LiteralPath $desktopLink) {
        if ($DryRun) { Write-Plan "update the existing desktop shortcut: $desktopLink" }
        else {
            Set-PhoneCamShortcut -Path $desktopLink -Launcher $launcher -Icon $iconToUse
            Write-Good 'Desktop shortcut updated.'
        }
    } elseif (Read-YesNo 'Also put a PhoneCam shortcut on the desktop?' $true) {
        if ($DryRun) { Write-Plan "create the desktop shortcut: $desktopLink" }
        else {
            Set-PhoneCamShortcut -Path $desktopLink -Launcher $launcher -Icon $iconToUse
            Write-Good 'Desktop shortcut created.'
            Add-Summary 'ok' 'Desktop shortcut "PhoneCam" created.'
        }
    }

    # "Start with Windows" was turned on earlier: point it at the current folder/environment.
    if (Test-Path -LiteralPath $startupLink) {
        if ($DryRun) { Write-Plan "update the 'start with Windows' shortcut: $startupLink" }
        else {
            Set-PhoneCamShortcut -Path $startupLink -Launcher $launcher -ExtraArguments ' --minimized' -Icon $iconToUse
            Write-Good 'The "start with Windows" shortcut was updated.'
        }
    }

    # Settings > Apps entry with PhoneCam's own copy of uninstall.ps1, so PhoneCam can always
    # be removed (firewall rule, camera name, a turned-off webcam), even if this folder is gone.
    $uninstallSource = Join-Path $ProjectDir 'uninstall.ps1'
    $uninstallCopy = Join-Path $InstallDir 'uninstall.ps1'
    $uninstallCommand = '"' + (Get-WindowsPowerShellPath) + '" -NoProfile -ExecutionPolicy Bypass -File "' + $uninstallCopy + '" -PauseAtEnd'
    if ($DryRun) {
        Write-Plan "copy uninstall.ps1 to $uninstallCopy."
        Write-Plan "list PhoneCam in Settings > Apps (HKCU\$UninstallKeyPath), uninstall command: $uninstallCommand"
    } elseif (Test-Path -LiteralPath $uninstallSource) {
        try {
            Copy-Item -LiteralPath $uninstallSource -Destination $uninstallCopy -Force
            Register-PhoneCamUninstaller -UninstallCommand $uninstallCommand -Icon $iconToUse
            Write-Good 'PhoneCam is listed in Settings > Apps > Installed apps, so it can be uninstalled from there.'
            Add-Summary 'ok' 'PhoneCam can be removed from Settings > Apps > Installed apps.'
        } catch {
            Write-Caution "Could not list PhoneCam in Settings > Apps: $($_.Exception.Message)"
            Add-Summary 'warn' "PhoneCam is not listed in Settings > Apps; use uninstall.ps1 in $ProjectDir to remove it."
        }
    } else {
        Write-Caution 'uninstall.ps1 is missing from the PhoneCam folder, so PhoneCam was not listed in Settings > Apps.'
    }

    # ---------------------------------------------------------------- 6. summary
    Write-Section "Step 6 of ${TotalSteps}: Done"
    if ($DryRun) {
        Write-Host '  Dry run finished. Nothing was changed.' -ForegroundColor Magenta
        Write-Info 'Run setup.ps1 without -DryRun to set PhoneCam up.'
        return 0
    }
    foreach ($item in $script:Summary) {
        if ($item.Status -eq 'ok') { Write-Good $item.Text } else { Write-Caution $item.Text }
    }
    Write-Host ''
    Write-Host '  What to do next:' -ForegroundColor Cyan
    Write-Info "1. Connect this laptop to your phone's Wi-Fi hotspot."
    Write-Info '2. Open PhoneCam from the Start menu (or the desktop shortcut).'
    Write-Info '3. Scan the QR code in the PhoneCam window with your phone camera and follow the steps on the phone.'
    $nameHint = if ((Get-CurrentCameraName $cameraAfter) -eq $PhoneCamCameraName) { $PhoneCamCameraName } else { $ObsCameraName }
    Write-Info "4. In Zoom, Teams, Meet or another video app, choose `"$nameHint`" as the camera."
    Write-Host ''
    if (Read-YesNo 'Start PhoneCam now?' $true) {
        try {
            # Through Explorer, so PhoneCam always runs with normal rights (never elevated).
            Start-Process -FilePath (Join-Path $env:SystemRoot 'explorer.exe') -ArgumentList ('"' + $startMenuLink + '"')
            Write-Good 'PhoneCam is starting. Its window opens in a moment; its icon sits in the notification area.'
        } catch {
            Write-Caution 'PhoneCam could not be started from here. Open it from the Start menu instead.'
        }
    }
    return 0
}

# Dot-sourcing (". .\setup.ps1") only loads the functions above, for testing.
if ($MyInvocation.InvocationName -ne '.') {
    $exitCode = 1
    try {
        $outcome = @(Invoke-Setup -RequestedPort $Port -PortGiven ($PSBoundParameters.ContainsKey('Port')))
        $exitCode = [int]$outcome[-1]
    } catch [System.OperationCanceledException] {
        Write-Host ''
        Write-Problem $_.Exception.Message
        $exitCode = 1
    } catch {
        Write-Host ''
        Write-Problem 'Setup ran into an unexpected problem and stopped. Nothing harmful happened; you can run it again.'
        Write-Host "      Details: $($_.Exception.Message)" -ForegroundColor DarkGray
        Write-Host "      At: $($_.InvocationInfo.PositionMessage)" -ForegroundColor DarkGray
        $exitCode = 1
    }
    if (Test-LaunchedFromExplorer) {
        Write-Host ''
        try { [void](Read-Host '  Press Enter to close this window') } catch { }
    }
    exit $exitCode
}
