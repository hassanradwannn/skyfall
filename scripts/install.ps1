$ErrorActionPreference = "Stop"
$Root = Resolve-Path (Join-Path $PSScriptRoot "..")
Write-Host "==> Installing Skyfall from $Root" -ForegroundColor Cyan

# 1. Python Brain
Push-Location (Join-Path $Root "brain")
if (Get-Command uv -ErrorAction SilentlyContinue) {
    uv venv --allow-existing
    uv pip install -e ".[dev,local-stt,local-tts,screen-ocr]"
    if ($LASTEXITCODE -ne 0) { uv pip install -e ".[dev,local-stt,screen-ocr]" }
    if ($LASTEXITCODE -ne 0) { uv pip install -e ".[dev]" }
} else {
    python -m venv .venv
    .\.venv\Scripts\pip.exe install -e ".[dev,local-stt,local-tts,screen-ocr]"
    if ($LASTEXITCODE -ne 0) { .\.venv\Scripts\pip.exe install -e ".[dev,local-stt,screen-ocr]" }
    if ($LASTEXITCODE -ne 0) { .\.venv\Scripts\pip.exe install -e ".[dev]" }
}

# 1b. Download offline STT (Parakeet v3) & TTS (Kokoro-82M) voice models
Write-Host "==> Installing offline STT & TTS voice models..." -ForegroundColor Cyan
.\.venv\Scripts\python.exe -m skyfall_brain download-models
Pop-Location

# 2. Register SKYFALL_BRAIN_DIR for installed Windows desktop binaries
$BrainDir = (Resolve-Path (Join-Path $Root "brain")).Path
[Environment]::SetEnvironmentVariable("SKYFALL_BRAIN_DIR", $BrainDir, "User")
$env:SKYFALL_BRAIN_DIR = $BrainDir
Write-Host "--> Registered SKYFALL_BRAIN_DIR=$BrainDir" -ForegroundColor DarkGray

# 3. Desktop Frontend
Push-Location (Join-Path $Root "apps\desktop")
npm install
npm run build
Pop-Location

Write-Host "==> Skyfall setup complete!" -ForegroundColor Green
Write-Host "    Launch the installed Skyfall app or run: cd `"$Root\apps\desktop`" && npm run tauri dev"
