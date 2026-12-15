#Requires -Version 5.1
<#
.SYNOPSIS
    Builds PhoneCam.exe: the whole PhoneCam app in one file that runs without a
    console window.

.DESCRIPTION
    You only need this to rebuild PhoneCam.exe from this source code, for example after
    changing the code. To use PhoneCam, just double-click PhoneCam.exe.

    Run it from a normal (not administrator) PowerShell window in this folder:

        powershell -ExecutionPolicy Bypass -File .\build_exe.ps1

    What it does (no administrator rights; nothing outside the folders named here is
    changed):
      1. Finds a 64-bit Python 3.10 or newer in the same places setup.ps1 looks: the py
         launcher, %LOCALAPPDATA%\Programs\Python and Program Files, python.exe on PATH
         (not the Microsoft Store stub in WindowsApps), and the Python that comes with
         the Google Cloud SDK. Or give one with -Python.
      2. Creates (or reuses) a private build environment in
         %LOCALAPPDATA%\PhoneCam\build-venv and installs requirements.txt and PyInstaller
         into it (ready-made packages only, --only-binary=:all:; needs the internet the
         first time). With -UseThisPython the Python is used as it is: nothing is
         installed into it.
      3. Writes PhoneCam's icon (PhoneCam.pyw --write-icon) and a Windows version
         resource (the version comes from phonecam\__init__.py).
      4. Runs PyInstaller: one file (--onefile), no console window (--windowed), no
         UPX, with phonecam\web bundled as phonecam\web. This takes a few minutes.
      5. Checks that the new PhoneCam.exe starts: "PhoneCam.exe --write-icon" makes an
         icon and exits at once (no server, no window, no tray icon).
      6. Copies PhoneCam.exe to the output folder.

    Temporary build files (and build.log) go to %LOCALAPPDATA%\PhoneCam\build, or to
    -WorkDir. Paths are relative to this script, so it works in both layouts: next to
    PhoneCam.pyw in a plain source folder (PhoneCam.exe goes to .\dist), or in the
    'source' folder of a release (<folder>\source\build_exe.ps1; PhoneCam.exe goes to
    <folder>, next to the source folder).

.PARAMETER Python
    Full path of the python.exe to build with. A virtual environment's python.exe is
    replaced by the Python it was made from, unless -UseThisPython is given.

.PARAMETER UseThisPython
    Build with that Python (-Python, or the one found) directly instead of the build
    environment. It must already have the packages from requirements.txt and
    PyInstaller; nothing is installed into it.

.PARAMETER OutDir
    Folder that receives PhoneCam.exe. Default: the parent folder when this script is in
    a folder named 'source', otherwise a 'dist' folder next to this script.

.PARAMETER WorkDir
    Folder for temporary build files. Default: %LOCALAPPDATA%\PhoneCam\build.

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\build_exe.ps1

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\build_exe.ps1 -Python C:\dev\venv\Scripts\python.exe -UseThisPython
#>
[CmdletBinding()]
param(
    [string]$Python = '',
    [switch]$UseThisPython,
    [string]$OutDir = '',
    [string]$WorkDir = ''
)

Set-StrictMode -Version 1
$ErrorActionPreference = 'Stop'

# ----------------------------------------------------------------------------- what goes into the exe

# Modules PyInstaller can't see by reading the code (imported by name at run time).
$HiddenImports = @(
    'pystray._win32',          # pystray picks its backend at run time
    'qrcode.image.svg',        # the panel's QR code
    'PIL.JpegImagePlugin',     # phone frames
    'PIL.PngImagePlugin',
    'PIL.BmpImagePlugin',
    'PIL.IcoImagePlugin'       # --write-icon
)

# Test-only or unused modules that would only make the exe bigger and slower to start.
$ExcludedModules = @(
    'cv2', 'pytest', '_pytest', 'pytest_asyncio', 'pytest_aiohttp', 'pluggy', 'iniconfig',
    'pygments', 'tkinter', '_tkinter', 'PIL.ImageTk', 'PIL._avif', 'PIL.AvifImagePlugin',
    'IPython', 'matplotlib', 'scipy', 'pandas', 'PyQt5', 'PyQt6', 'PySide2', 'PySide6'
)

$PyInstallerRequirement = 'pyinstaller>=6.16,<7'   # 6.16 is the first with Python 3.14 support
$FileDescription        = 'PhoneCam - phone camera as webcam'

# Flags for every PhoneCam start during the build. --write-icon exits before anything
# starts; the rest only guarantee that, whatever happens, nothing listens on the
# network (no firewall prompt), no window or tray icon appears, and the user's own
# settings (PHONECAM_DATA_DIR is set too) are never touched.
$SafeAppFlags = @('--no-tray', '--minimized', '--port', '18443', '--host', '127.0.0.1')

$script:LogPath = ''        # build.log in the work folder, set by Invoke-Build

# ----------------------------------------------------------------------------- small helpers

function Get-LocalAppDataDir {
    if ($env:LOCALAPPDATA) { return $env:LOCALAPPDATA }
    return [Environment]::GetFolderPath('LocalApplicationData')
}

function Write-Step([string]$Text) { Write-Host ''; Write-Host $Text -ForegroundColor Cyan }
function Write-Info([string]$Text) { Write-Host "  $Text" }
function Write-Good([string]$Text) { Write-Host "  OK  $Text" -ForegroundColor Green }

function Stop-Build([string]$Message) {
    throw (New-Object System.OperationCanceledException($Message))
}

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

function Invoke-Program {
    <# Runs a program without a window and waits for it.
       Returns an object with ExitCode (-1: could not start, -2: timed out) and Output
       (standard output followed by standard error). #>
    param(
        [Parameter(Mandatory = $true)][string]$FilePath,
        [string[]]$ArgumentList = @(),
        [int]$TimeoutSeconds = 120,
        [string]$WorkingDirectory = '',
        [hashtable]$Environment = @{}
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
    if ($WorkingDirectory) { $psi.WorkingDirectory = $WorkingDirectory }
    foreach ($key in $Environment.Keys) { $psi.EnvironmentVariables[$key] = [string]$Environment[$key] }
    $process = New-Object System.Diagnostics.Process
    $process.StartInfo = $psi
    try {
        [void]$process.Start()
    } catch {
        return [pscustomobject]@{ ExitCode = -1; Output = $_.Exception.Message }
    }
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
    # UTF-8 *without* BOM (PyInstaller reads the version file as plain text).
    $dir = Split-Path -Parent $Path
    if ($dir -and -not (Test-Path -LiteralPath $dir)) { [void](New-Item -ItemType Directory -Path $dir -Force) }
    [System.IO.File]::WriteAllText($Path, $Text, (New-Object System.Text.UTF8Encoding($false)))
}

function Write-BuildLog([string]$Title, [string]$Text) {
    if (-not $script:LogPath) { return }
    $stamp = (Get-Date).ToString('yyyy-MM-dd HH:mm:ss')
    $entry = "===== $stamp $Title`r`n$Text`r`n"
    try {
        [System.IO.File]::AppendAllText($script:LogPath, $entry, (New-Object System.Text.UTF8Encoding($false)))
    } catch { }
}

function Get-LastLines([string]$Text, [int]$Count = 15) {
    $lines = @($Text -split "`r?`n" | Where-Object { $_.Trim() -ne '' })
    if ($lines.Count -le $Count) { return $lines }
    return $lines[($lines.Count - $Count)..($lines.Count - 1)]
}

# ----------------------------------------------------------------------------- layout and version

function Get-DefaultOutDir([string]$ScriptDir) {
    # Release layout: <folder>\source\build_exe.ps1 -> PhoneCam.exe goes to <folder>.
    # Plain source folder: -> <script folder>\dist.
    $dir = $ScriptDir.TrimEnd('\')
    if ((Split-Path -Leaf $dir) -ieq 'source') { return (Split-Path -Parent $dir) }
    return (Join-Path $dir 'dist')
}

function Get-PhoneCamVersion([string]$SourceDir) {
    $init = Join-Path $SourceDir 'phonecam\__init__.py'
    try {
        $m = Select-String -LiteralPath $init -Pattern '__version__\s*=\s*[''"]([^''"]+)[''"]' -ErrorAction Stop |
             Select-Object -First 1
        if ($m) { return $m.Matches[0].Groups[1].Value }
    } catch { }
    return '0.0.0'
}

function ConvertTo-VersionTuple([string]$Version) {
    # "1.2.3" -> 1,2,3,0 ; "1.3.0rc1" -> 1,3,0,0 (Windows versions are four numbers).
    $parts = @()
    foreach ($piece in ($Version -split '[.\-+]')) {
        if ($parts.Count -ge 4) { break }
        if ($piece -match '^(\d+)') {
            $n = [int64]$Matches[1]
            if ($n -gt 65535) { $n = 65535 }
            $parts += [int]$n
        } else {
            break
        }
    }
    while ($parts.Count -lt 4) { $parts += 0 }
    return ,$parts
}

function New-VersionInfoText([string]$Version) {
    <# PyInstaller --version-file contents: the Windows version resource (Properties >
       Details in File Explorer, and the name Task Manager shows). #>
    $tuple = '(' + ((ConvertTo-VersionTuple $Version) -join ', ') + ')'
    $text = ($Version -replace '[^0-9A-Za-z.+\-]', '')
    if (-not $text) { $text = '0.0.0' }
    return @"
# Generated by build_exe.ps1 for PyInstaller --version-file.
VSVersionInfo(
  ffi=FixedFileInfo(filevers=$tuple, prodvers=$tuple, mask=0x3f, flags=0x0,
                    OS=0x40004, fileType=0x1, subtype=0x0, date=(0, 0)),
  kids=[
    StringFileInfo([
      StringTable('040904B0', [
        StringStruct('FileDescription', '$FileDescription'),
        StringStruct('FileVersion', '$text'),
        StringStruct('InternalName', 'PhoneCam'),
        StringStruct('OriginalFilename', 'PhoneCam.exe'),
        StringStruct('ProductName', 'PhoneCam'),
        StringStruct('ProductVersion', '$text')])
    ]),
    VarFileInfo([VarStruct('Translation', [1033, 1200])])
  ]
)
"@
}

function Get-PackageModules([string]$SourceDir) {
    <# 'phonecam.<name>' for every module of the phonecam package. They are passed as
       hidden imports, so a module that is only imported inside a function (or a new
       one, like phonecam.runtime) can never be left out of PhoneCam.exe. #>
    $dir = Join-Path $SourceDir 'phonecam'
    if (-not (Test-Path -LiteralPath $dir -PathType Container)) { return @() }
    return @(Get-ChildItem -LiteralPath $dir -File -ErrorAction SilentlyContinue |
             Where-Object { $_.Extension -ieq '.py' -and $_.BaseName -notlike '__*' } |
             Sort-Object Name | ForEach-Object { 'phonecam.' + $_.BaseName })
}

function Get-PyInstallerArguments {
    <# Arguments after "python": one file, no console, no UPX, icon, version resource,
       phonecam\web at phonecam\web inside the bundle (config.WEB_DIR is
       <package folder>\web), hidden imports (including every phonecam module) and
       exclusions. All build output stays in $WorkDir; the finished exe is
       <WorkDir>\dist\PhoneCam.exe. #>
    param(
        [Parameter(Mandatory = $true)][string]$SourceDir,
        [Parameter(Mandatory = $true)][string]$WorkDir,
        [Parameter(Mandatory = $true)][string]$IconFile,
        [Parameter(Mandatory = $true)][string]$VersionFile
    )
    $list = @(
        '-X', 'utf8', '-m', 'PyInstaller',
        '--noconfirm', '--clean',
        '--onefile', '--windowed', '--noupx',
        '--name', 'PhoneCam',
        '--icon', $IconFile,
        '--version-file', $VersionFile,
        '--distpath', (Join-Path $WorkDir 'dist'),
        '--workpath', (Join-Path $WorkDir 'pyinstaller'),
        '--specpath', $WorkDir,
        '--paths', $SourceDir,
        '--add-data', ((Join-Path $SourceDir 'phonecam\web') + ';phonecam\web')
    )
    foreach ($m in @($HiddenImports + @(Get-PackageModules $SourceDir))) { $list += @('--hidden-import', $m) }
    foreach ($m in $ExcludedModules) { $list += @('--exclude-module', $m) }
    $list += (Join-Path $SourceDir 'PhoneCam.pyw')
    return ,$list
}

# ----------------------------------------------------------------------------- finding Python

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
    <# Version, bitness, whether it is a venv, and the real Python behind a venv. #>
    $code = "import sys, struct; v = sys.version_info; " +
            "print(v[0], v[1], v[2], struct.calcsize('P') * 8, int(sys.prefix != sys.base_prefix)); " +
            "print(getattr(sys, '_base_executable', '') or sys.executable)"
    $r = Invoke-Program -FilePath $Path -ArgumentList @('-I', '-B', '-c', $code) -TimeoutSeconds 30
    $lines = @($r.Output -split "`r?`n" | Where-Object { $_.Trim() -ne '' })
    if ($r.ExitCode -ne 0 -or $lines.Count -lt 2 -or $lines[0] -notmatch '^(\d+) (\d+) (\d+) (\d+) ([01])$') {
        return [pscustomobject]@{ Ok = $false; Problem = 'it could not be started' }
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

function New-PythonInfo([string]$Path, [string]$Source, [int]$Tier, $Probe) {
    $problem = $Probe.Problem
    $version = $null
    if ($Probe.Ok) {
        $version = $Probe.Version
        if ($version -lt [version]'3.10') { $problem = "version $($version.Major).$($version.Minor) is too old (3.10 or newer is needed)" }
        elseif ($Probe.Bits -ne 64) { $problem = 'it is the 32-bit version (64-bit is needed)' }
    }
    # Prefer versions that PyInstaller and every add-on are known to support.
    $preference = if ($version -and $version.Minor -ge 10 -and $version.Minor -le 14) { 0 } else { 1 }
    return [pscustomobject]@{
        Path        = $Path
        Source      = $Source
        Tier        = $Tier
        Preference  = $preference
        Version     = $version
        VersionText = $(if ($version) { "$($version.Major).$($version.Minor).$($version.Build)" } else { '?' })
        InVenv      = [bool]($Probe.Ok -and $Probe.InVenv)
        Base        = $(if ($Probe.Ok) { $Probe.BaseExecutable } else { '' })
        Usable      = ($problem -eq '')
        Problem     = $problem
    }
}

function Add-PythonCandidate {
    param($List, [hashtable]$Seen, [string]$Path, [string]$Source, [int]$Tier)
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
        Add-PythonCandidate -List $List -Seen $Seen -Path $probe.BaseExecutable -Source $Source -Tier $Tier
        return
    }
    # The Cloud SDK's Python is the last choice however it was found (it may also be on
    # PATH), as in setup.ps1: it works, but changes whenever the SDK updates itself.
    $sdkKeys = @(Get-CloudSdkPythonPaths | ForEach-Object { Get-NormalizedPath $_ })
    if ($sdkKeys -contains $key) { $Tier = 3 }
    [void]$List.Add((New-PythonInfo -Path $Path -Source $Source -Tier $Tier -Probe $probe))
}

function Find-PythonCandidates {
    $list = New-Object System.Collections.ArrayList
    $seen = @{}

    # 1. Pythons registered with the Python launcher (py.exe), i.e. python.org installs.
    $py = Get-Command py.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($py) {
        $r = Invoke-Program -FilePath $py.Source -ArgumentList @('-0p') -TimeoutSeconds 20
        if ($r.ExitCode -eq 0) {
            foreach ($line in ($r.Output -split "`r?`n")) {
                if ($line -match '([A-Za-z]:\\.*?\.exe)\s*$') {
                    Add-PythonCandidate -List $list -Seen $seen -Path $Matches[1] -Source 'py launcher' -Tier 1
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
            Add-PythonCandidate -List $list -Seen $seen -Path (Join-Path $d.FullName 'python.exe') -Source 'python.org' -Tier 1
        }
    }

    # 3. python.exe on PATH (the Microsoft Store stub is skipped).
    foreach ($cmd in @(Get-Command python.exe -CommandType Application -All -ErrorAction SilentlyContinue)) {
        Add-PythonCandidate -List $list -Seen $seen -Path $cmd.Source -Source 'PATH' -Tier 2
    }

    # 4. The Google Cloud SDK's bundled Python.
    foreach ($p in (Get-CloudSdkPythonPaths)) {
        Add-PythonCandidate -List $list -Seen $seen -Path $p -Source 'Google Cloud SDK' -Tier 3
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

function Select-BuildPython {
    if ($Python) {
        $path = [Environment]::ExpandEnvironmentVariables($Python.Trim().Trim('"'))
        if (-not (Test-Path -LiteralPath $path -PathType Leaf)) { Stop-Build "-Python: there is no file $path" }
        $path = (Resolve-Path -LiteralPath $path).ProviderPath
        $info = New-PythonInfo -Path $path -Source '-Python' -Tier 0 -Probe (Get-PythonProbe $path)
        if (-not $info.Usable) { Stop-Build "-Python $path can't be used: $($info.Problem)." }
        if ($info.InVenv -and -not $UseThisPython -and $info.Base -and (Test-Path -LiteralPath $info.Base -PathType Leaf)) {
            Write-Info "$path is a virtual environment; the build environment is made from the Python behind it:"
            Write-Info "  $($info.Base)"
            $info = New-PythonInfo -Path $info.Base -Source '-Python (base)' -Tier 0 -Probe (Get-PythonProbe $info.Base)
            if (-not $info.Usable) { Stop-Build "$($info.Path) can't be used: $($info.Problem)." }
        }
        return $info
    }
    $candidates = @(Find-PythonCandidates)
    $best = Get-BestPython $candidates
    if ($null -eq $best) {
        foreach ($c in $candidates) { Write-Info "  - Python $($c.VersionText) at $($c.Path): $($c.Problem)" }
        Stop-Build ("No suitable Python was found. Install Python 3.13 (64-bit) from " +
                    "https://www.python.org/downloads/windows/ or give one with -Python.")
    }
    return $best
}

# ----------------------------------------------------------------------------- build environment

function Read-PyvenvCfg([string]$Path) {
    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) { return $null }
    $values = @{}
    foreach ($line in (Get-Content -LiteralPath $Path -Encoding UTF8)) {
        if ($line -match '^\s*([^=]+?)\s*=\s*(.*?)\s*$') { $values[$Matches[1].ToLowerInvariant()] = $Matches[2] }
    }
    return $values
}

function Test-BuildVenv([string]$Dir, $PythonInfo) {
    <# '' if the build environment can be reused with this Python, else the reason why not. #>
    $venvPython = Join-Path $Dir 'Scripts\python.exe'
    if (-not (Test-Path -LiteralPath $Dir)) { return 'it does not exist yet' }
    if (-not (Test-Path -LiteralPath $venvPython -PathType Leaf)) { return 'it is incomplete' }
    $cfg = Read-PyvenvCfg (Join-Path $Dir 'pyvenv.cfg')
    if ($null -eq $cfg -or -not $cfg.ContainsKey('home')) { return 'its settings file is missing' }
    if ((Get-NormalizedPath $cfg['home']) -ne (Get-NormalizedPath (Split-Path -Parent $PythonInfo.Path))) {
        return 'it was made with a different Python'
    }
    foreach ($k in @('version', 'version_info')) {
        if ($cfg.ContainsKey($k) -and $cfg[$k] -match '^(\d+)\.(\d+)') {
            if ("$($Matches[1]).$($Matches[2])" -ne "$($PythonInfo.Version.Major).$($PythonInfo.Version.Minor)") {
                return 'Python was updated since it was made'
            }
            break
        }
    }
    $r = Invoke-Program -FilePath $venvPython -ArgumentList @('-I', '-B', '-c', 'import sys, pip') -TimeoutSeconds 60
    if ($r.ExitCode -ne 0) { return 'it does not start any more' }
    return ''
}

function Initialize-BuildVenv([string]$Dir, $PythonInfo, [string]$Requirements) {
    $why = Test-BuildVenv -Dir $Dir -PythonInfo $PythonInfo
    if ($why) {
        Write-Info "Creating the build environment ($why): $Dir"
        if (Test-Path -LiteralPath $Dir) {
            try {
                Remove-Item -LiteralPath $Dir -Recurse -Force
            } catch {
                Stop-Build "Could not remove the old build environment at $Dir. Close any program using it and try again."
            }
        }
        $r = Invoke-Program -FilePath $PythonInfo.Path -ArgumentList @('-X', 'utf8', '-m', 'venv', $Dir) -TimeoutSeconds 300
        Write-BuildLog "python -m venv $Dir (exit $($r.ExitCode))" $r.Output
        if ($r.ExitCode -ne 0) {
            Stop-Build "Could not create the build environment with $($PythonInfo.Path). Details are in $script:LogPath."
        }
    } else {
        Write-Info "Reusing the build environment: $Dir"
    }
    $venvPython = Join-Path $Dir 'Scripts\python.exe'
    Write-Info 'Installing the add-ons and PyInstaller (only downloads what is missing)...'
    $pipArgs = @('-X', 'utf8', '-m', 'pip', 'install', '--disable-pip-version-check', '--no-input',
                 '--only-binary=:all:', '-r', $Requirements, $PyInstallerRequirement)
    $r = Invoke-Program -FilePath $venvPython -ArgumentList $pipArgs -TimeoutSeconds 1800
    Write-BuildLog "pip install (exit $($r.ExitCode))" $r.Output
    if ($r.ExitCode -ne 0) {
        foreach ($line in (Get-LastLines $r.Output 8)) { Write-Info "    $line" }
        Stop-Build ("Installing the add-ons failed (no internet, or no ready-made packages for Python " +
                    "$($PythonInfo.VersionText) yet). Details are in $script:LogPath.")
    }
    return $venvPython
}

function Test-BuildPackages([string]$PythonExe) {
    <# '' if PyInstaller and everything PhoneCam imports are there, else the error text. #>
    $code = 'import PyInstaller, aiohttp, numpy, PIL.Image, psutil, qrcode, pystray; ' +
            'from cryptography.hazmat.primitives.asymmetric import ec; print(PyInstaller.__version__)'
    $r = Invoke-Program -FilePath $PythonExe -ArgumentList @('-X', 'utf8', '-c', $code) -TimeoutSeconds 120
    Write-BuildLog "import check (exit $($r.ExitCode))" $r.Output
    if ($r.ExitCode -ne 0) {
        $last = @(Get-LastLines $r.Output 1)
        return [pscustomobject]@{ Ok = $false; Text = ($last -join '') }
    }
    return [pscustomobject]@{ Ok = $true; Text = (@(Get-LastLines $r.Output 1) -join '').Trim() }
}

# ----------------------------------------------------------------------------- the build

function Test-IconFile([string]$Path) {
    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) { return $false }
    $bytes = [System.IO.File]::ReadAllBytes($Path)
    return ($bytes.Length -gt 6 -and $bytes[0] -eq 0 -and $bytes[1] -eq 0 -and $bytes[2] -eq 1 -and $bytes[3] -eq 0)
}

function Invoke-Build {
    $started = Get-Date
    $sourceDir = $PSScriptRoot
    $pyw = Join-Path $sourceDir 'PhoneCam.pyw'
    $requirements = Join-Path $sourceDir 'requirements.txt'
    foreach ($needed in @($pyw, $requirements, (Join-Path $sourceDir 'phonecam\__init__.py'),
                          (Join-Path $sourceDir 'phonecam\web\phone\index.html'),
                          (Join-Path $sourceDir 'phonecam\web\panel\index.html'))) {
        if (-not (Test-Path -LiteralPath $needed -PathType Leaf)) {
            Stop-Build "This script must stay next to PhoneCam.pyw and the phonecam folder; $needed is missing."
        }
    }

    $out = if ($OutDir) { [Environment]::ExpandEnvironmentVariables($OutDir) } else { Get-DefaultOutDir $sourceDir }
    $work = if ($WorkDir) { [Environment]::ExpandEnvironmentVariables($WorkDir) } else { Join-Path (Get-LocalAppDataDir) 'PhoneCam\build' }
    $out = [System.IO.Path]::GetFullPath($out)
    $work = [System.IO.Path]::GetFullPath($work)
    if (-not (Test-Path -LiteralPath $work)) { [void](New-Item -ItemType Directory -Path $work -Force) }
    $script:LogPath = Join-Path $work 'build.log'
    Write-Utf8File $script:LogPath ''
    $version = Get-PhoneCamVersion $sourceDir

    Write-Host "Building PhoneCam.exe $version" -ForegroundColor Cyan
    Write-Info "Source:     $sourceDir"
    Write-Info "Output:     $(Join-Path $out 'PhoneCam.exe')"
    Write-Info "Build files: $work"

    Write-Step '1. Python'
    $pythonInfo = Select-BuildPython
    Write-Good "Python $($pythonInfo.VersionText) ($($pythonInfo.Path))"

    Write-Step '2. Build environment'
    if ($UseThisPython) {
        $buildPython = $pythonInfo.Path
        Write-Info "Using this Python directly (-UseThisPython): $buildPython"
    } else {
        $venvDir = Join-Path (Get-LocalAppDataDir) 'PhoneCam\build-venv'
        $buildPython = Initialize-BuildVenv -Dir $venvDir -PythonInfo $pythonInfo -Requirements $requirements
    }
    $check = Test-BuildPackages $buildPython
    if (-not $check.Ok) {
        if ($UseThisPython) {
            Stop-Build ("This Python is missing something PhoneCam or the build needs ($($check.Text)). " +
                        "Install them with: `"$buildPython`" -m pip install -r `"$requirements`" `"$PyInstallerRequirement`", " +
                        "or run this script without -UseThisPython.")
        }
        Stop-Build "The build environment is incomplete ($($check.Text)). Details are in $script:LogPath."
    }
    Write-Good "PyInstaller $($check.Text) and PhoneCam's add-ons are ready"

    Write-Step '3. Icon and version information'
    $checkData = Join-Path $work 'check-data'      # PHONECAM_DATA_DIR for every start below
    $appEnv = @{ PHONECAM_DATA_DIR = $checkData; PYINSTALLER_CONFIG_DIR = (Join-Path $work 'cache') }
    $icon = Join-Path $work 'PhoneCam.ico'
    if (Test-Path -LiteralPath $icon) { Remove-Item -LiteralPath $icon -Force }
    $r = Invoke-Program -FilePath $buildPython -ArgumentList (@('-B', '-X', 'utf8', $pyw, '--write-icon', $icon) + $SafeAppFlags) `
                        -WorkingDirectory $sourceDir -Environment $appEnv -TimeoutSeconds 120
    Write-BuildLog "PhoneCam.pyw --write-icon (exit $($r.ExitCode))" $r.Output
    if ($r.ExitCode -ne 0 -or -not (Test-IconFile $icon)) {
        Stop-Build "Could not make PhoneCam's icon (exit $($r.ExitCode)). Details are in $script:LogPath."
    }
    $versionFile = Join-Path $work 'version-info.txt'
    Write-Utf8File $versionFile (New-VersionInfoText $version)
    Write-Good "Icon and version $version"

    Write-Step '4. PyInstaller (this takes a few minutes)'
    $built = Join-Path $work 'dist\PhoneCam.exe'
    if (Test-Path -LiteralPath $built) { Remove-Item -LiteralPath $built -Force }
    $pyiArgs = Get-PyInstallerArguments -SourceDir $sourceDir -WorkDir $work -IconFile $icon -VersionFile $versionFile
    Write-BuildLog 'PyInstaller command' ("`"$buildPython`" " + (($pyiArgs | ForEach-Object { ConvertTo-CommandLineArgument $_ }) -join ' '))
    $r = Invoke-Program -FilePath $buildPython -ArgumentList $pyiArgs -WorkingDirectory $work -Environment $appEnv -TimeoutSeconds 1800
    Write-BuildLog "PyInstaller (exit $($r.ExitCode))" $r.Output
    if ($r.ExitCode -ne 0 -or -not (Test-Path -LiteralPath $built -PathType Leaf)) {
        foreach ($line in (Get-LastLines $r.Output 12)) { Write-Info "    $line" }
        Stop-Build "PyInstaller failed (exit $($r.ExitCode)). Details are in $script:LogPath."
    }
    $sizeMb = [math]::Round((Get-Item -LiteralPath $built).Length / 1MB, 1)
    Write-Good "Built $built ($sizeMb MB)"

    Write-Step '5. Quick check of the new PhoneCam.exe'
    $checkIcon = Join-Path $work 'check.ico'
    if (Test-Path -LiteralPath $checkIcon) { Remove-Item -LiteralPath $checkIcon -Force }
    $r = Invoke-Program -FilePath $built -ArgumentList (@('--write-icon', $checkIcon) + $SafeAppFlags) `
                        -WorkingDirectory $work -Environment $appEnv -TimeoutSeconds 180
    Write-BuildLog "PhoneCam.exe --write-icon (exit $($r.ExitCode))" $r.Output
    if ($r.ExitCode -ne 0 -or -not (Test-IconFile $checkIcon)) {
        Stop-Build ("The new PhoneCam.exe did not start properly (exit $($r.ExitCode)). If your antivirus " +
                    "removed or blocked it, check its quarantine. Details are in $script:LogPath.")
    }
    Write-Good 'PhoneCam.exe starts'

    Write-Step '6. Copy to the output folder'
    $target = Join-Path $out 'PhoneCam.exe'
    $running = @(Get-Process -Name PhoneCam -ErrorAction SilentlyContinue | Where-Object {
        try { (Get-NormalizedPath $_.Path) -eq (Get-NormalizedPath $target) } catch { $false }
    })
    if ($running.Count -gt 0) {
        Stop-Build ("PhoneCam is running from $target, so it can't be replaced. Quit it (tray icon > Quit " +
                    "PhoneCam) and run this script again. The new build is at $built.")
    }
    if (-not (Test-Path -LiteralPath $out)) { [void](New-Item -ItemType Directory -Path $out -Force) }
    try {
        Copy-Item -LiteralPath $built -Destination $target -Force
    } catch {
        Stop-Build "Could not copy PhoneCam.exe to $target ($($_.Exception.Message)). The new build is at $built."
    }
    $seconds = [int]((Get-Date) - $started).TotalSeconds
    Write-Good "PhoneCam.exe $version is ready: $target ($sizeMb MB, built in $seconds s)"
    Write-BuildLog 'done' "$target ($sizeMb MB)"
    return 0
}

# Dot-sourcing (". .\build_exe.ps1") only loads the functions above, for testing.
if ($MyInvocation.InvocationName -ne '.') {
    $exitCode = 1
    try {
        $exitCode = [int](@(Invoke-Build)[-1])
    } catch [System.OperationCanceledException] {
        Write-Host ''
        Write-Host "  X   $($_.Exception.Message)" -ForegroundColor Red
        $exitCode = 1
    } catch {
        Write-Host ''
        Write-Host '  X   The build stopped because of an unexpected problem.' -ForegroundColor Red
        Write-Host "      Details: $($_.Exception.Message)" -ForegroundColor DarkGray
        Write-Host "      At: $($_.InvocationInfo.PositionMessage)" -ForegroundColor DarkGray
        $exitCode = 1
    }
    exit $exitCode
}
