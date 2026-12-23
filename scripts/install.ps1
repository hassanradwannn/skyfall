$ErrorActionPreference = "Stop"
$Root = Resolve-Path (Join-Path $PSScriptRoot "..")
Write-Host "==> Installing Skyfall from $Root" -ForegroundColor Cyan

# 1. Python Brain
Push-Location (Join-Path $Root "brain")
if (Get-Command uv -ErrorAction SilentlyContinue) {
    uv venv --allow-existing
    uv pip install -e ".[dev]"
} else {
    python -m venv .venv
    .\.venv\Scripts\pip.exe install -e ".[dev]"
}
Pop-Location

# 2. Desktop Frontend
Push-Location (Join-Path $Root "apps\desktop")
npm install
npm run build
Pop-Location

Write-Host "==> Skyfall setup complete!" -ForegroundColor Green
Write-Host "    Start Skyfall: cd `"$Root\apps\desktop`" && npm run tauri dev"
