<#
.SYNOPSIS
    Install Vice on Windows.

.DESCRIPTION
    Creates a virtual environment in %LOCALAPPDATA%\Vice, installs Vice into
    it from this folder, adds a Start Menu shortcut and, if you agree, starts
    Vice at login. Installs ffmpeg with winget when it is missing (asks first).
    Nothing needs administrator rights.

    Run from a clone of the repository:
        powershell -ExecutionPolicy Bypass -File .\install.ps1

.PARAMETER Yes
    Answer yes to every question (ffmpeg install, start at login, launch).

.PARAMETER NoAutostart
    Do not start Vice at login.
#>
[CmdletBinding()]
param(
    [switch]$Yes,
    [switch]$NoAutostart
)

$ErrorActionPreference = 'Stop'
$Source = $PSScriptRoot
$Dest = Join-Path $env:LOCALAPPDATA 'Vice'
$Venv = Join-Path $Dest 'venv'

function Ask([string]$Question, [bool]$Default = $true) {
    if ($Yes) { return $true }
    $hint = if ($Default) { '[Y/n]' } else { '[y/N]' }
    $answer = Read-Host "$Question $hint"
    if ([string]::IsNullOrWhiteSpace($answer)) { return $Default }
    return $answer.Trim().ToLower().StartsWith('y')
}

function Step([string]$Text) { Write-Host "==> $Text" -ForegroundColor Cyan }

# ── Python ──────────────────────────────────────────────────────────────────
Step 'Looking for Python 3.11 or newer'
$Python = $null
$PythonArgs = @()
foreach ($candidate in @(@('py', '-3'), @('python'))) {
    $exe = $candidate[0]
    $extra = @($candidate | Select-Object -Skip 1)
    try {
        $version = & $exe @extra -c 'import sys; print("%d.%d" % sys.version_info[:2])' 2>$null
    } catch { continue }
    if ($version -and [version]$version -ge [version]'3.11') {
        $Python = $exe
        $PythonArgs = $extra
        Write-Host "    Python $version ($($candidate -join ' '))"
        break
    }
}
if (-not $Python) {
    Write-Host 'Python 3.11+ was not found.' -ForegroundColor Yellow
    if (Ask 'Install Python 3.13 with winget?') {
        winget install --id Python.Python.3.13 -e --accept-source-agreements --accept-package-agreements
        Write-Host 'Open a new terminal and run this installer again.'
    }
    exit 1
}

# ── ffmpeg ──────────────────────────────────────────────────────────────────
Step 'Looking for ffmpeg (6.1+ with ddagrab)'
$ffmpeg = Get-Command ffmpeg -ErrorAction SilentlyContinue
if (-not $ffmpeg) {
    $ffmpeg = Get-ChildItem "$env:LOCALAPPDATA\Microsoft\WinGet\Packages\*FFmpeg*\*\bin\ffmpeg.exe" -ErrorAction SilentlyContinue |
        Select-Object -First 1
}
if ($ffmpeg) {
    $where = if ($ffmpeg.Source) { $ffmpeg.Source } else { $ffmpeg.FullName }
    Write-Host "    $where"
} else {
    Write-Host '    ffmpeg is not installed. Vice records through it.' -ForegroundColor Yellow
    if (Ask 'Install ffmpeg (Gyan.FFmpeg, about 100 MB) with winget?') {
        winget install --id Gyan.FFmpeg -e --accept-source-agreements --accept-package-agreements
    } else {
        Write-Host '    Continuing without it; install it before recording.'
    }
}

# ── Virtual environment ─────────────────────────────────────────────────────
Step "Installing Vice into $Venv"
$daemonRunning = Get-CimInstance Win32_Process -Filter "Name like 'python%'" -ErrorAction SilentlyContinue |
    Where-Object { $_.CommandLine -match 'vice\.(main|app)' }
if ($daemonRunning) {
    Write-Host '    Stopping the running Vice first'
    $daemonRunning | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
    Start-Sleep -Seconds 1
}
New-Item -ItemType Directory -Force -Path $Dest | Out-Null
if (-not (Test-Path (Join-Path $Venv 'Scripts\python.exe'))) {
    & $Python @PythonArgs -m venv $Venv
}
$VenvPython = Join-Path $Venv 'Scripts\python.exe'
$VenvPythonW = Join-Path $Venv 'Scripts\pythonw.exe'
& $VenvPython -m pip install --quiet --upgrade pip
& $VenvPython -m pip install --quiet --upgrade $Source
if ($LASTEXITCODE -ne 0) { throw 'pip install failed' }

# ── Shortcut ────────────────────────────────────────────────────────────────
Step 'Adding the Start Menu shortcut'
$Icon = Join-Path $Dest 'vice.ico'
& $VenvPython -c "from pathlib import Path; from vice.win_tray import png_to_ico; png_to_ico(Path(r'$Source\assets\vice.png'), Path(r'$Icon'))"
$Programs = Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs'
$shell = New-Object -ComObject WScript.Shell
$link = $shell.CreateShortcut((Join-Path $Programs 'Vice.lnk'))
$link.TargetPath = $VenvPythonW
$link.Arguments = '-m vice.app'
$link.WorkingDirectory = $Dest
$link.IconLocation = $Icon
$link.Description = 'Vice game clipper'
$link.Save()
Write-Host "    $Programs\Vice.lnk"

# ── Start at login ──────────────────────────────────────────────────────────
if (-not $NoAutostart -and (Ask 'Start Vice in the background at login, so F9 always works?')) {
    & $VenvPython -m vice.main autostart on
}

# ── Command line ────────────────────────────────────────────────────────────
$scripts = Join-Path $Venv 'Scripts'
$userPath = [Environment]::GetEnvironmentVariable('Path', 'User')
if (-not ($userPath -split ';' | Where-Object { $_ -eq $scripts })) {
    if (Ask "Add the 'vice' command to your PATH?") {
        [Environment]::SetEnvironmentVariable('Path', "$userPath;$scripts", 'User')
        Write-Host '    Open a new terminal to use it.'
    }
}

Write-Host ''
Write-Host 'Vice is installed.' -ForegroundColor Green
Write-Host 'Open it from the Start Menu and press F9 in a game to save the last 20 seconds.'
Write-Host "Diagnostics: $VenvPython -m vice.main doctor"
if (Ask 'Open Vice now?') {
    Start-Process -FilePath $VenvPythonW -ArgumentList '-m', 'vice.app' -WorkingDirectory $Dest
}
