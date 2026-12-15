#Requires -Version 5.1
<#
.SYNOPSIS
    Removes PhoneCam from this laptop and undoes the changes setup.ps1 made.

.DESCRIPTION
    Run it from Settings > Apps > Installed apps > PhoneCam > Uninstall (setup.ps1 keeps a
    copy of this script in %LOCALAPPDATA%\PhoneCam for that), or by right-clicking
    uninstall.ps1 and choosing "Run with PowerShell", or with:

        powershell -ExecutionPolicy Bypass -File .\uninstall.ps1

    It:
      1. Closes PhoneCam if it is running.
      2. One administrator step: removes PhoneCam's Windows Firewall rules, gives the
         virtual camera back its "OBS Virtual Camera" name, and turns built-in cameras
         back on if PhoneCam turned them off (or, asking first, built-in cameras that are
         off with no record of why). It can also turn back on firewall rules for Python
         that setup turned off (asking first).
      3. Removes the Start menu, desktop and "start with Windows" shortcuts, the
         Settings > Apps entry and the program files in %LOCALAPPDATA%\PhoneCam.
      4. Asks before deleting your PhoneCam data in %APPDATA%\PhoneCam (paired phones and
         the laptop's security certificate).

    The PhoneCam folder itself and OBS Studio are left alone.

.PARAMETER Yes
    Accept the suggested answer to every question without asking.

.PARAMETER DryRun
    Only show what would be removed. Nothing is changed and no administrator prompt appears.

.PARAMETER PauseAtEnd
    Wait for Enter before the window closes (used by the Settings > Apps entry).
#>
[CmdletBinding()]
param(
    [switch]$Yes,
    [switch]$DryRun,
    [switch]$PauseAtEnd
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

$InstallDir         = Join-Path (Get-LocalAppDataDir) 'PhoneCam'
$PanelBrowserDir    = Join-Path $InstallDir 'panel-browser'
$DataDir            = Get-PhoneCamDataDir
$SetupJsonPath      = Join-Path $DataDir 'setup.json'
$ConfigJsonPath     = Join-Path $DataDir 'config.json'
$FirewallGroup      = 'PhoneCam'
$ObsClsid           = '{A3FCE0F5-3493-419F-958A-ABA1250EC20B}'
$VideoInputCategory = '{860BB310-5D01-11d0-BD3B-00A0C911CE86}'
$PhoneCamCameraName = 'Phone Camera (PhoneCam)'
$ObsCameraName      = 'OBS Virtual Camera'
$ShortcutName       = 'PhoneCam.lnk'
$TotalSteps         = 4
$UninstallKeyPath   = 'Software\Microsoft\Windows\CurrentVersion\Uninstall\PhoneCam'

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
    [void]$script:Summary.Add([pscustomobject]@{ Status = $Status; Text = $Text })
}

function Stop-Uninstall([string]$Message) {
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
            return $Default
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
    if (-not $Path) { return '' }
    $p = [Environment]::ExpandEnvironmentVariables($Path.Trim().Trim('"'))
    try { $p = [System.IO.Path]::GetFullPath($p) } catch { }
    return $p.TrimEnd('\').ToLowerInvariant()
}

function ConvertTo-PsLiteral([string]$Value) {
    # A single-quoted PowerShell string literal. PowerShell also treats the curly quote
    # characters as single quotes, so all of them are doubled.
    # (Built from character codes so this file stays plain ASCII.)
    if ($null -eq $Value) { $Value = '' }
    $quotes = "'" + [char]0x2018 + [char]0x2019 + [char]0x201A + [char]0x201B
    return "'" + ($Value -replace ('[' + $quotes + ']'), '$0$0') + "'"
}

function ConvertTo-PsArrayItems([object[]]$Values) {
    $items = @(@($Values) | Where-Object { $null -ne $_ } | ForEach-Object { ConvertTo-PsLiteral ([string]$_) })
    return ($items -join ', ')
}

function Write-Utf8File([string]$Path, [string]$Text) {
    # UTF-8 *without* BOM: Python's json module refuses a BOM.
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

function Test-LaunchedFromExplorer {
    # "Run with PowerShell" windows close as soon as the script ends, so we pause first.
    try {
        $me = Get-CimInstance -ClassName Win32_Process -Filter "ProcessId=$PID" -ErrorAction Stop
        $parent = Get-CimInstance -ClassName Win32_Process -Filter "ProcessId=$($me.ParentProcessId)" -ErrorAction Stop
        return ($parent.Name -eq 'explorer.exe')
    } catch {
        return $false
    }
}

function Remove-FolderWithRetry([string]$Path) {
    # Files can stay locked for a moment after a program closes, so try a few times.
    for ($attempt = 1; $attempt -le 3; $attempt++) {
        try {
            Remove-Item -LiteralPath $Path -Recurse -Force -ErrorAction Stop
            return $true
        } catch {
            if (-not (Test-Path -LiteralPath $Path)) { return $true }
            Start-Sleep -Seconds 2
        }
    }
    return (-not (Test-Path -LiteralPath $Path))
}

# ----------------------------------------------------------------------------- running PhoneCam

function Get-PhoneCamProcesses {
    # Python processes running PhoneCam.pyw (the venv launcher and the real interpreter).
    $filter = "Name LIKE 'python%' AND CommandLine LIKE '%PhoneCam.pyw%'"
    return @(Get-CimInstance -ClassName Win32_Process -Filter $filter -ErrorAction SilentlyContinue |
             Where-Object { $_.ProcessId -ne $PID })
}

function Get-PanelBrowserProcesses {
    # PhoneCam's control-panel window is Microsoft Edge with its own private profile folder
    # inside %LOCALAPPDATA%\PhoneCam; it keeps files there in use until it closes.
    $marker = (Get-NormalizedPath $PanelBrowserDir)
    return @(Get-CimInstance -ClassName Win32_Process -Filter "Name='msedge.exe'" -ErrorAction SilentlyContinue |
             Where-Object { $_.CommandLine -and $_.CommandLine.ToLowerInvariant().Contains($marker) })
}

function Request-PhoneCamQuit {
    # Polite first: ask the running app to quit through its loopback-only control panel,
    # so it releases the virtual camera and removes its tray icon cleanly.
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
    if (@(Get-PhoneCamProcesses).Count -gt 0) {
        Request-PhoneCamQuit
        $deadline = (Get-Date).AddSeconds(8)
        while ((Get-Date) -lt $deadline -and @(Get-PhoneCamProcesses).Count -gt 0) {
            Start-Sleep -Milliseconds 400
        }
        foreach ($p in @(Get-PhoneCamProcesses)) {
            try { Stop-Process -Id $p.ProcessId -Force -ErrorAction Stop } catch { }
        }
    }
    foreach ($p in @(Get-PanelBrowserProcesses)) {
        try { Stop-Process -Id $p.ProcessId -Force -ErrorAction Stop } catch { }
    }
    Start-Sleep -Milliseconds 500
    return (@(Get-PhoneCamProcesses).Count -eq 0)
}

# ----------------------------------------------------------------------------- what is installed

function Get-VirtualCameraNames {
    <# Reads (never writes) the virtual camera's display names (64-bit and 32-bit views). #>
    $names = [ordered]@{ Name64 = $null; Name32 = $null }
    try {
        $hklm = [Microsoft.Win32.RegistryKey]::OpenBaseKey([Microsoft.Win32.RegistryHive]::LocalMachine, [Microsoft.Win32.RegistryView]::Registry64)
        $instance = "CLSID\$VideoInputCategory\Instance\$ObsClsid"
        $key = $hklm.OpenSubKey("SOFTWARE\Classes\$instance")
        if ($key) { $names.Name64 = [string]$key.GetValue('FriendlyName'); $key.Close() }
        $key = $hklm.OpenSubKey("SOFTWARE\WOW6432Node\Classes\$instance")
        if ($key) { $names.Name32 = [string]$key.GetValue('FriendlyName'); $key.Close() }
    } catch { }
    return [pscustomobject]$names
}

function Get-PhoneCamShortcuts {
    <# PhoneCam.lnk in the Start menu, on the desktop and in Startup - only if they really
       start PhoneCam (a different program's shortcut with the same name is left alone). #>
    $found = @()
    $places = @(
        @{ Name = 'Start menu'; Path = (Join-Path (Get-SpecialFolder 'Programs') $ShortcutName) },
        @{ Name = 'Desktop'; Path = (Join-Path (Get-SpecialFolder 'Desktop') $ShortcutName) },
        @{ Name = 'Start with Windows'; Path = (Join-Path (Get-SpecialFolder 'Startup') $ShortcutName) }
    )
    $shell = $null
    try {
        foreach ($place in $places) {
            if (-not (Test-Path -LiteralPath $place.Path)) { continue }
            $ours = $false
            try {
                if ($null -eq $shell) { $shell = New-Object -ComObject WScript.Shell }
                $link = $shell.CreateShortcut($place.Path)
                $ours = ($link.Arguments -match 'PhoneCam\.pyw') -or
                        ((Get-NormalizedPath $link.TargetPath).StartsWith((Get-NormalizedPath $InstallDir) + '\'))
            } catch { }
            $found += [pscustomobject]@{ Name = $place.Name; Path = $place.Path; Ours = $ours }
        }
    } finally {
        if ($shell) { [void][System.Runtime.InteropServices.Marshal]::ReleaseComObject($shell) }
    }
    return $found
}

function Get-BuiltinCameras {
    <# Present built-in cameras (read-only), by the same rules as phonecam/system.py
       list_builtin_cameras(): Camera or Image class, no software/virtual devices, and
       Image-class devices only when the name looks like a camera. #>
    $found = @()
    try {
        foreach ($d in @(Get-PnpDevice -Class Camera, Image -PresentOnly -ErrorAction SilentlyContinue)) {
            $id = [string]$d.InstanceId
            if (-not $id -or $id -match '^(SWD|ROOT)\\') { continue }
            $name = ([string]$d.FriendlyName).Trim()
            if (-not $name) { $name = 'Camera' }
            if ([string]$d.Class -eq 'Image' -and $name -notmatch 'cam|video|uvc|\bir\b|infrared') { continue }
            $code = 0
            try { $code = [int]$d.ConfigManagerErrorCode } catch { $code = -1 }
            $found += [pscustomobject]@{ InstanceId = $id; Name = $name; Disabled = ($code -eq 22) }
        }
    } catch { }
    return $found
}

function Get-CamerasNotConfirmedOn([string[]]$Ids) {
    <# The cameras among $Ids that are not plugged in and on right now (read-only re-check). #>
    $onNow = @(Get-BuiltinCameras | Where-Object { -not $_.Disabled } | ForEach-Object { $_.InstanceId })
    return @(@($Ids) | Where-Object { $_ -and $onNow -notcontains $_ })
}

function Get-RememberedFirewallRules($SetupInfo) {
    <# Broader firewall rules for Python that setup turned off (setup.json), and that
       are still off. Read-only. #>
    $found = @()
    foreach ($item in @(Get-JsonValue $SetupInfo 'disabled_firewall_rules' @())) {
        $ruleName = [string](Get-JsonValue $item 'name' '')
        if (-not $ruleName) { continue }
        try {
            $rule = Get-NetFirewallRule -Name $ruleName -ErrorAction SilentlyContinue
            if ($rule -and [string]$rule.Enabled -eq 'False') {
                $found += [pscustomobject]@{ Name = $ruleName; DisplayName = [string]$rule.DisplayName }
            }
        } catch { }
    }
    return $found
}

function Test-UninstallEntry {
    # Is PhoneCam listed in Settings > Apps (per-user entry written by setup.ps1)?
    try {
        $key = [Microsoft.Win32.Registry]::CurrentUser.OpenSubKey($UninstallKeyPath)
        if ($key) { $key.Close(); return $true }
    } catch { }
    return $false
}

# ----------------------------------------------------------------------------- the administrator step

$UninstallAdminTemplate = @'
# PhoneCam uninstall - administrator step. Run once with administrator rights by
# uninstall.ps1; the command Windows runs pins this script's SHA-256, so a changed copy
# never runs. First: use only Windows' own PowerShell modules (a module planted in a
# folder the user can write to must never be loaded with administrator rights).
$env:PSModulePath = $PSHOME + '\Modules'
$ErrorActionPreference = 'Stop'
$RemoveFirewall = __REMOVE_FIREWALL__
$CameraName = __CAMERA_NAME__
$CameraIds = @(__CAMERA_IDS__)
$EnableRuleNames = @(__ENABLE_RULES__)
$Instance = 'CLSID\{860BB310-5D01-11d0-BD3B-00A0C911CE86}\Instance\{A3FCE0F5-3493-419F-958A-ABA1250EC20B}'
$CameraKeys = @(
    ('Registry::HKEY_LOCAL_MACHINE\SOFTWARE\Classes\' + $Instance),
    ('Registry::HKEY_LOCAL_MACHINE\SOFTWARE\WOW6432Node\Classes\' + $Instance)
)
$firewallOk = $true; $rulesRemoved = 0; $cameraOk = $true; $cameraKeys = 0
$enableFailed = 0; $rulesEnabled = 0

# a. PhoneCam's firewall rules.
if ($RemoveFirewall) {
    try {
        $rules = @(Get-NetFirewallRule -Group 'PhoneCam' -ErrorAction SilentlyContinue)
        if ($rules.Count -gt 0) { $rules | Remove-NetFirewallRule }
        $rulesRemoved = $rules.Count
    } catch {
        $firewallOk = $false
    }
}

# b. Firewall rules setup turned off, if the user wants them back.
foreach ($ruleName in $EnableRuleNames) {
    try {
        Enable-NetFirewallRule -Name $ruleName
        $rulesEnabled++
    } catch { }
}

# c. The virtual camera's original display name ('' = leave it alone).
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

# d. Built-in cameras to turn back on ("make the phone the default camera").
foreach ($id in $CameraIds) {
    try {
        Enable-PnpDevice -InstanceId $id -Confirm:$false -ErrorAction Stop
    } catch {
        $enableFailed++
    }
}

# The result travels back only as the exit code: marker bit 28, bit 0 firewall ok,
# bit 1 camera name ok, bits 2-3 camera keys updated, bits 4-11 PhoneCam rules removed,
# bits 12-19 cameras that could not be turned on, bits 20-27 rules turned back on.
$code = 0x10000000
if ($firewallOk) { $code = $code -bor 1 }
if ($cameraOk) { $code = $code -bor 2 }
$code = $code -bor ([Math]::Min($cameraKeys, 3) -shl 2)
$code = $code -bor ([Math]::Min($rulesRemoved, 255) -shl 4)
$code = $code -bor ([Math]::Min($enableFailed, 255) -shl 12)
$code = $code -bor ([Math]::Min($rulesEnabled, 255) -shl 20)
exit $code
'@

function New-UninstallAdminScript {
    <# Builds the elevated script; every value is embedded as a single-quoted literal. #>
    param([bool]$RemoveFirewall, [string]$CameraName, [string[]]$CameraIds, [string[]]$EnableRuleNames)
    $flag = if ($RemoveFirewall) { '$true' } else { '$false' }
    $text = $UninstallAdminTemplate.Replace('__REMOVE_FIREWALL__', $flag)
    $text = $text.Replace('__CAMERA_NAME__', (ConvertTo-PsLiteral $CameraName))
    $text = $text.Replace('__CAMERA_IDS__', (ConvertTo-PsArrayItems $CameraIds))
    $text = $text.Replace('__ENABLE_RULES__', (ConvertTo-PsArrayItems $EnableRuleNames))
    return $text
}

function ConvertFrom-UninstallAdminExitCode([int]$Code) {
    <# Decodes the administrator step's exit code ($null when it did not finish). #>
    if (($Code -band 0xF0000000) -ne 0x10000000) { return $null }
    return [pscustomobject]@{
        FirewallOk    = [bool]($Code -band 1)
        CameraOk      = [bool]($Code -band 2)
        CameraKeys    = (($Code -shr 2) -band 3)
        RulesRemoved  = (($Code -shr 4) -band 255)
        CamerasFailed = (($Code -shr 12) -band 255)
        RulesEnabled  = (($Code -shr 20) -band 255)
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

# ----------------------------------------------------------------------------- main

function Invoke-Uninstall {
    Write-Host ''
    Write-Host 'PhoneCam uninstall' -ForegroundColor Cyan
    Write-Host '==================' -ForegroundColor Cyan
    if ($DryRun) {
        Write-Host '  DRY RUN: this only shows what would be removed. Nothing will be changed.' -ForegroundColor Magenta
    }

    # ---------------------------------------------------------------- look around (read-only)
    $setupInfo = Read-JsonFile $SetupJsonPath
    $config = Read-JsonFile $ConfigJsonPath
    $running = @(Get-PhoneCamProcesses)
    $panelWindows = @(Get-PanelBrowserProcesses)
    $rules = @()
    $firewallReadable = $true
    try {
        $rules = @(Get-NetFirewallRule -Group $FirewallGroup -ErrorAction SilentlyContinue)
    } catch {
        $firewallReadable = $false
    }
    $camera = Get-VirtualCameraNames
    $cameraRenamed = ($camera.Name64 -eq $PhoneCamCameraName) -or ($camera.Name32 -eq $PhoneCamCameraName)
    $restoreName = [string](Get-JsonValue $setupInfo 'original_camera_name' '')
    if (-not $restoreName -or $restoreName -eq $PhoneCamCameraName) { $restoreName = $ObsCameraName }
    $disabledIds = @(@(Get-JsonValue $config 'disabled_cameras' @()) |
                     Where-Object { $_ -is [string] -and $_.Trim() -ne '' })
    # Built-in cameras that are off although PhoneCam has no record of it (it can lose
    # track, e.g. when closed while Windows was still asking for permission).
    $unrecordedOff = @()
    if ($disabledIds.Count -eq 0) { $unrecordedOff = @(Get-BuiltinCameras | Where-Object { $_.Disabled }) }
    $rememberedRules = @(Get-RememberedFirewallRules $setupInfo)
    $uninstallEntry = Test-UninstallEntry
    $shortcuts = @(Get-PhoneCamShortcuts)
    $ourShortcuts = @($shortcuts | Where-Object { $_.Ours })
    $installExists = Test-Path -LiteralPath $InstallDir
    $dataExists = Test-Path -LiteralPath $DataDir

    Write-Info 'Found on this laptop:'
    if ($running.Count -gt 0) { Write-Info '  - PhoneCam is running (it will be closed)' }
    if ($firewallReadable) {
        Write-Info "  - PhoneCam firewall rules: $($rules.Count)"
    } else {
        Write-Info '  - PhoneCam firewall rules: could not be checked (they will be removed if present)'
    }
    if ($cameraRenamed) { Write-Info "  - The virtual camera is shown as `"$PhoneCamCameraName`" (will become `"$restoreName`" again)" }
    if ($disabledIds.Count -gt 0) { Write-Info "  - Built-in cameras PhoneCam turned off: $($disabledIds.Count) (they will be turned back on)" }
    if ($unrecordedOff.Count -gt 0) { Write-Info "  - Built-in cameras that are turned off, with no record of why: $($unrecordedOff.Count) (you will be asked)" }
    if ($rememberedRules.Count -gt 0) { Write-Info "  - Firewall rules for Python that setup turned off: $($rememberedRules.Count) (you will be asked)" }
    if ($uninstallEntry) { Write-Info '  - The PhoneCam entry in Settings > Apps' }
    foreach ($s in $ourShortcuts) { Write-Info "  - Shortcut ($($s.Name)): $($s.Path)" }
    foreach ($s in @($shortcuts | Where-Object { -not $_.Ours })) {
        Write-Info "  - $($s.Path) does not start PhoneCam, so it will be left alone"
    }
    if ($installExists) { Write-Info "  - Program files: $InstallDir" }
    if ($dataExists) { Write-Info "  - Your PhoneCam data (paired phones, certificate, settings): $DataDir (you will be asked)" }

    $needAdmin = ($rules.Count -gt 0) -or (-not $firewallReadable) -or $cameraRenamed -or ($disabledIds.Count -gt 0) -or
                 ($rememberedRules.Count -gt 0)
    if (-not ($needAdmin -or $running.Count -gt 0 -or $ourShortcuts.Count -gt 0 -or $installExists -or $dataExists -or $uninstallEntry)) {
        Write-Good 'PhoneCam is not installed on this laptop. There is nothing to remove.'
        return 0
    }

    Write-Host ''
    if (-not (Read-YesNo 'Remove PhoneCam from this laptop?' $true)) {
        Write-Info 'OK, nothing was changed.'
        return 0
    }

    # ---------------------------------------------------------------- 1. close PhoneCam
    Write-Section "Step 1 of ${TotalSteps}: Closing PhoneCam"
    if ($running.Count -eq 0 -and $panelWindows.Count -eq 0) {
        Write-Good 'PhoneCam is not running.'
    } elseif ($DryRun) {
        if ($running.Count -gt 0) { Write-Plan "close PhoneCam ($($running.Count) process(es))." }
        if ($panelWindows.Count -gt 0) { Write-Plan 'close the PhoneCam control panel window.' }
    } elseif (Stop-PhoneCam) {
        Write-Good 'PhoneCam was closed.'
    } else {
        Stop-Uninstall 'PhoneCam could not be closed. Quit it from its tray icon (right-click > Quit PhoneCam), then run uninstall.ps1 again.'
    }

    # ---------------------------------------------------------------- 2. administrator step
    Write-Section "Step 2 of ${TotalSteps}: Undoing system changes (one administrator step)"
    $failedIds = @()
    $cameraNameToSet = if ($cameraRenamed) { $restoreName } else { '' }
    $enableIds = @($disabledIds)
    if ($unrecordedOff.Count -gt 0) {
        Write-Info 'These built-in cameras are turned off, but PhoneCam has no record of turning them off:'
        foreach ($c in $unrecordedOff) { Write-Info "    - $($c.Name)" }
        Write-Info 'PhoneCam turns the built-in camera off for "Make the phone the default camera" and can lose'
        Write-Info 'track of that (for example when it was closed while Windows was still asking for permission).'
        Write-Info 'If you turned one off yourself on purpose, answer N.'
        if (Read-YesNo 'Turn them back on?' $true) {
            $enableIds += @($unrecordedOff | ForEach-Object { $_.InstanceId })
        }
    }
    $enableRuleNames = @()
    if ($rememberedRules.Count -gt 0) {
        Write-Info 'Setup turned off these firewall rules, which let Python accept connections from any device:'
        foreach ($rr in $rememberedRules) { Write-Info "    - $($rr.DisplayName)" }
        Write-Info 'PhoneCam does not need them. Turn them back on only if another program needs them.'
        if (Read-YesNo 'Turn these firewall rules back on?' $false) {
            $enableRuleNames = @($rememberedRules | ForEach-Object { $_.Name })
        }
    }
    $needAdmin = ($rules.Count -gt 0) -or (-not $firewallReadable) -or $cameraRenamed -or
                 ($enableIds.Count -gt 0) -or ($enableRuleNames.Count -gt 0)
    if (-not $needAdmin) {
        Write-Good 'There are no firewall rules or camera changes to undo. No administrator permission is needed.'
    } else {
        Write-Info 'This needs administrator permission once, to:'
        if ($rules.Count -gt 0 -or -not $firewallReadable) { Write-Info '  - remove the PhoneCam rules from Windows Firewall' }
        if ($enableRuleNames.Count -gt 0) { Write-Info '  - turn the firewall rules above back on' }
        if ($cameraRenamed) { Write-Info "  - show the virtual camera as `"$restoreName`" again" }
        if ($enableIds.Count -gt 0) { Write-Info '  - turn your built-in camera(s) back on' }
        if ($DryRun) {
            if ($rules.Count -gt 0) {
                foreach ($rule in $rules) { Write-Plan "remove firewall rule '$($rule.DisplayName)'." }
            }
            foreach ($rr in @($rememberedRules | Where-Object { $enableRuleNames -contains $_.Name })) {
                Write-Plan "turn firewall rule '$($rr.DisplayName)' back on."
            }
            if ($cameraRenamed) { Write-Plan "set the virtual camera's display name to `"$restoreName`"." }
            foreach ($id in $enableIds) { Write-Plan "turn this camera back on: $id" }
            Write-Plan 'show ONE Windows administrator prompt (UAC) for these changes.'
        } else {
            Write-Info 'Windows will now ask: "Do you want to allow this app to make changes to your device?"'
            Write-Info 'for Windows PowerShell. Click Yes.'
            $adminScript = New-UninstallAdminScript -RemoveFirewall $true -CameraName $cameraNameToSet -CameraIds $enableIds -EnableRuleNames $enableRuleNames
            $admin = Invoke-ElevatedScript $adminScript
            if ($admin.Status -ne 'ok') {
                $why = if ($admin.Status -eq 'cancelled') { 'the administrator step was cancelled' } else { "the administrator step did not finish ($($admin.Message))" }
                Stop-Uninstall ("Uninstall stopped because $why. Nothing else was removed. " +
                                'Run uninstall.ps1 again and click Yes when Windows asks, to finish removing PhoneCam.')
            }
            $r = ConvertFrom-UninstallAdminExitCode $admin.Code
            # Check what Windows reports now (read-only) where that is possible.
            $leftRules = @()
            try { $leftRules = @(Get-NetFirewallRule -Group $FirewallGroup -ErrorAction SilentlyContinue) } catch { }
            if ($r.FirewallOk -and $leftRules.Count -eq 0) {
                Write-Good "Removed $($r.RulesRemoved) PhoneCam firewall rule(s)."
                Add-Summary 'ok' 'PhoneCam firewall rules removed.'
            } else {
                Write-Caution 'The PhoneCam firewall rules could not all be removed.'
                Add-Summary 'warn' 'Some PhoneCam firewall rules may remain (Windows Security > Firewall > Advanced settings, group "PhoneCam").'
            }
            if ($enableRuleNames.Count -gt 0) {
                $stillOff = @(@(Get-RememberedFirewallRules $setupInfo) | Where-Object { $enableRuleNames -contains $_.Name })
                if ($stillOff.Count -eq 0) {
                    Write-Good 'The firewall rules setup had turned off are on again.'
                    Add-Summary 'ok' 'Firewall rules that setup had turned off are on again.'
                } else {
                    Write-Caution "$($stillOff.Count) firewall rule(s) could not be turned back on."
                    Add-Summary 'warn' 'Some firewall rules that setup turned off are still off.'
                }
            }
            if ($cameraRenamed) {
                $namesNow = Get-VirtualCameraNames
                if ($namesNow.Name64 -ne $PhoneCamCameraName -and $namesNow.Name32 -ne $PhoneCamCameraName) {
                    Write-Good "The virtual camera is shown as `"$restoreName`" again."
                    Add-Summary 'ok' "Virtual camera name restored to `"$restoreName`"."
                } else {
                    Write-Caution 'The camera name could not be restored.'
                    Add-Summary 'warn' 'The virtual camera name could not be restored; reinstalling OBS Studio also restores it.'
                }
            }
            if ($enableIds.Count -gt 0) {
                if ($r.CamerasFailed -gt 0) { $failedIds = @(Get-CamerasNotConfirmedOn $enableIds) }
                if ($failedIds.Count -eq 0) {
                    Write-Good 'Your built-in camera(s) are turned on again.'
                    Add-Summary 'ok' 'Built-in camera(s) turned back on.'
                } else {
                    Write-Caution "$($failedIds.Count) camera(s) could not be turned back on (maybe not plugged in right now):"
                    foreach ($id in $failedIds) { Write-Info "    $id" }
                    Write-Caution 'To turn one on yourself: Start > Device Manager > Cameras > right-click it > Enable device.'
                    Add-Summary 'warn' 'Some built-in cameras are still off: enable them in Device Manager > Cameras.'
                }
            }
        }
    }

    # ---------------------------------------------------------------- 3. shortcuts + program files
    Write-Section "Step 3 of ${TotalSteps}: Removing shortcuts and program files"
    foreach ($s in $ourShortcuts) {
        if ($DryRun) { Write-Plan "delete the $($s.Name) shortcut: $($s.Path)" }
        else {
            try {
                Remove-Item -LiteralPath $s.Path -Force
                Write-Good "Removed the $($s.Name) shortcut."
            } catch {
                Write-Caution "Could not remove $($s.Path): $($_.Exception.Message)"
            }
        }
    }
    if ($ourShortcuts.Count -gt 0 -and -not $DryRun) { Add-Summary 'ok' 'Shortcuts removed.' }
    if ($uninstallEntry) {
        if ($DryRun) { Write-Plan "remove PhoneCam from Settings > Apps (HKCU\$UninstallKeyPath)." }
        else {
            try {
                [Microsoft.Win32.Registry]::CurrentUser.DeleteSubKeyTree($UninstallKeyPath, $false)
                Write-Good 'Removed PhoneCam from Settings > Apps.'
            } catch {
                Write-Caution "Could not remove PhoneCam from Settings > Apps: $($_.Exception.Message)"
            }
        }
    }
    if ($installExists) {
        if (-not $DryRun) {
            # Settings > Apps runs the copy of this script inside that folder. PowerShell has
            # already read it; only the working folder must not be in there.
            Set-Location -LiteralPath $env:SystemRoot
            [Environment]::CurrentDirectory = $env:SystemRoot
        }
        if ($DryRun) {
            Write-Plan "delete $InstallDir (PhoneCam's Python environment, icon, uninstaller copy and control-panel browser profile)."
        } elseif (Remove-FolderWithRetry $InstallDir) {
            Write-Good "Deleted $InstallDir"
            Add-Summary 'ok' 'Program files removed.'
        } else {
            Write-Caution "Some files in $InstallDir are still in use and could not be deleted."
            Write-Caution 'Restart the laptop and delete that folder yourself.'
            Add-Summary 'warn' "Delete $InstallDir yourself after restarting."
        }
    } else {
        Write-Good 'No program files to remove.'
    }

    # ---------------------------------------------------------------- 4. user data
    Write-Section "Step 4 of ${TotalSteps}: Your PhoneCam data"
    if (-not $dataExists) {
        Write-Good 'There is no PhoneCam data to remove.'
    } else {
        Write-Info "$DataDir holds the list of paired phones, this laptop's security certificate,"
        Write-Info "PhoneCam's settings and its log. If you keep it, installing PhoneCam again later"
        Write-Info 'keeps your phones paired. No pictures are ever stored there.'
        if (Read-YesNo 'Delete your PhoneCam data too?' $false) {
            if ($DryRun) { Write-Plan "delete $DataDir" }
            elseif (Remove-FolderWithRetry $DataDir) {
                Write-Good "Deleted $DataDir"
                Add-Summary 'ok' 'Your PhoneCam data was deleted.'
            } else {
                Write-Caution "Could not delete $DataDir completely. You can delete it yourself."
                Add-Summary 'warn' "Delete $DataDir yourself if you like."
            }
        } else {
            # Keep the data, but forget what this installation changed.
            if ($DryRun) {
                if (Test-Path -LiteralPath $SetupJsonPath) { Write-Plan "delete $SetupJsonPath (setup choices of this installation)." }
                if ($disabledIds.Count -gt 0) { Write-Plan "clear the list of turned-off cameras in $ConfigJsonPath." }
            } else {
                Remove-Item -LiteralPath $SetupJsonPath -Force -ErrorAction SilentlyContinue
                if ($disabledIds.Count -gt 0 -and $null -ne $config) {
                    try {
                        # Only cameras that are still off stay listed (so a later install can turn them on).
                        $config.disabled_cameras = @($failedIds | Where-Object { $disabledIds -contains $_ })
                        Write-Utf8File $ConfigJsonPath ($config | ConvertTo-Json -Depth 5)
                    } catch {
                        Write-Caution "Could not update $ConfigJsonPath."
                    }
                }
            }
            Write-Good "Kept $DataDir"
            if (-not $DryRun) { Add-Summary 'ok' "Your PhoneCam data was kept in $DataDir." }
        }
    }

    # ---------------------------------------------------------------- done
    Write-Section 'Done'
    if ($DryRun) {
        Write-Host '  Dry run finished. Nothing was changed.' -ForegroundColor Magenta
        Write-Info 'Run uninstall.ps1 without -DryRun to remove PhoneCam.'
        return 0
    }
    foreach ($item in $script:Summary) {
        if ($item.Status -eq 'ok') { Write-Good $item.Text } else { Write-Caution $item.Text }
    }
    Write-Info ''
    $projectDir = [string](Get-JsonValue $setupInfo 'project_dir' '')
    if ($projectDir -and (Test-Path -LiteralPath $projectDir)) {
        Write-Info "PhoneCam has been removed. The PhoneCam folder itself ($projectDir) was left in place: you can delete it yourself."
    } else {
        Write-Info 'PhoneCam has been removed. The PhoneCam folder itself was left in place: you can delete it yourself.'
    }
    Write-Info 'OBS Studio was not changed; uninstall it from Settings > Apps if you no longer need it.'
    return 0
}

# Dot-sourcing (". .\uninstall.ps1") only loads the functions above, for testing.
if ($MyInvocation.InvocationName -ne '.') {
    $exitCode = 1
    try {
        $outcome = @(Invoke-Uninstall)
        $exitCode = [int]$outcome[-1]
    } catch [System.OperationCanceledException] {
        Write-Host ''
        Write-Problem $_.Exception.Message
        $exitCode = 1
    } catch {
        Write-Host ''
        Write-Problem 'Uninstall ran into an unexpected problem and stopped. You can run it again.'
        Write-Host "      Details: $($_.Exception.Message)" -ForegroundColor DarkGray
        Write-Host "      At: $($_.InvocationInfo.PositionMessage)" -ForegroundColor DarkGray
        $exitCode = 1
    }
    if ($PauseAtEnd -or (Test-LaunchedFromExplorer)) {
        Write-Host ''
        try { [void](Read-Host '  Press Enter to close this window') } catch { }
    }
    exit $exitCode
}
