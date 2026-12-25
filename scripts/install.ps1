$ErrorActionPreference = "Stop"
$Root = Resolve-Path (Join-Path $PSScriptRoot "..")
Write-Host "==> Installing Skyfall from $Root (Windows)" -ForegroundColor Cyan

function Add-UserPathEntry([string]$Entry) {
    $current = [Environment]::GetEnvironmentVariable("Path", "User")
    $parts = @()
    if ($current) {
        $parts = $current.Split(";") | Where-Object { $_.Trim() -ne "" }
    }
    if (-not ($parts | Where-Object { $_.TrimEnd("\") -ieq $Entry.TrimEnd("\") })) {
        $newPath = (($parts + $Entry) -join ";")
        [Environment]::SetEnvironmentVariable("Path", $newPath, "User")
        $env:Path = "$Entry;$env:Path"
        Write-Host "--> Added to User PATH: $Entry" -ForegroundColor DarkGray
    }
}

# 0. Ensure uv is installed for fast Python setup
if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
    Write-Host "==> Installing uv (fast Python package manager)..." -ForegroundColor Cyan
    try {
        irm https://astral.sh/uv/install.ps1 | iex
        $uvBin = Join-Path $env:USERPROFILE ".local\bin"
        if (Test-Path $uvBin) { Add-UserPathEntry $uvBin }
    } catch {
        Write-Host "--> Could not auto-install uv; falling back to system python." -ForegroundColor Yellow
    }
}

# 1. Python Brain + local STT/TTS/OCR
Push-Location (Join-Path $Root "brain")
if (Get-Command uv -ErrorAction SilentlyContinue) {
    uv venv --allow-existing
    uv pip install -e ".[dev,local-stt,local-tts,screen-ocr]"
    if ($LASTEXITCODE -ne 0) { uv pip install -e ".[dev,local-stt,screen-ocr]" }
    if ($LASTEXITCODE -ne 0) { uv pip install -e ".[dev]" }
} else {
    python -m venv .venv
    .\.venv\Scripts\pip.exe install --upgrade pip
    .\.venv\Scripts\pip.exe install -e ".[dev,local-stt,local-tts,screen-ocr]"
    if ($LASTEXITCODE -ne 0) { .\.venv\Scripts\pip.exe install -e ".[dev,local-stt,screen-ocr]" }
    if ($LASTEXITCODE -ne 0) { .\.venv\Scripts\pip.exe install -e ".[dev]" }
}

# 1b. Download offline STT (Parakeet v3 INT8) & TTS (Kokoro-82M INT8) voice models
Write-Host "==> Installing offline STT & TTS voice models..." -ForegroundColor Cyan
.\.venv\Scripts\python.exe -m skyfall_brain download-models
Pop-Location

# 1c. Ensure native cua-driver is installed (reuse if already present)
$CuaExe = Join-Path $env:LOCALAPPDATA "Programs\Cua\cua-driver\bin\cua-driver.exe"
if ((Get-Command cua-driver -ErrorAction SilentlyContinue) -or (Test-Path $CuaExe)) {
    Write-Host "--> Found cua-driver (reusing existing install)" -ForegroundColor DarkGray
} else {
    Write-Host "==> Installing native cua-driver for desktop clicks & background control..." -ForegroundColor Cyan
    try {
        irm https://cua.ai/driver/install.ps1 | iex
    } catch {
        Write-Host "--> Warning: could not auto-install cua-driver; Skyfall will retry on update." -ForegroundColor Yellow
    }
}

# 2. Register SKYFALL_BRAIN_DIR and install CLI wrappers on User PATH
$BrainDir = (Resolve-Path (Join-Path $Root "brain")).Path
[Environment]::SetEnvironmentVariable("SKYFALL_BRAIN_DIR", $BrainDir, "User")
$env:SKYFALL_BRAIN_DIR = $BrainDir
Write-Host "--> Registered SKYFALL_BRAIN_DIR=$BrainDir" -ForegroundColor DarkGray

$SkyfallBinDir = Join-Path $env:LOCALAPPDATA "Skyfall\bin"
New-Item -ItemType Directory -Force -Path $SkyfallBinDir | Out-Null

$VenvPy = Join-Path $BrainDir ".venv\Scripts\python.exe"
$InstalledExe = Join-Path $env:LOCALAPPDATA "Skyfall\skyfall-desktop.exe"
$LocalBuiltExe = Join-Path $Root "apps\desktop\src-tauri\target\release\skyfall-desktop.exe"

@"
@echo off
"$VenvPy" -m skyfall_brain %*
"@ | Set-Content -Encoding ASCII (Join-Path $SkyfallBinDir "skyfall-brain.cmd")

@"
@echo off
set "SKYFALL_BRAIN_DIR=$BrainDir"
if exist "$LocalBuiltExe" (
    start "" "$LocalBuiltExe" %*
) else if exist "$InstalledExe" (
    start "" "$InstalledExe" %*
) else (
    cd /d "$Root\apps\desktop" && npm run tauri dev
)
"@ | Set-Content -Encoding ASCII (Join-Path $SkyfallBinDir "skyfall.cmd")

Add-UserPathEntry $SkyfallBinDir

# 3. Desktop Frontend
Push-Location (Join-Path $Root "apps\desktop")
npm install
npm run build
Pop-Location

Write-Host "==> Skyfall setup complete! (`skyfall` and `skyfall-brain` added to PATH)" -ForegroundColor Green
