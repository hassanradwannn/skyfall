#!/usr/bin/env bash
set -euo pipefail

# Skyfall Installer for Linux & macOS
# Installs Python Brain (.venv), Desktop Frontend, Rust/Tauri v2 binary,
# desktop icon, application menu launcher (.desktop), and ~/.local/bin/skyfall.

export PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH"
ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
echo "==> Installing Skyfall from $ROOT_DIR"

# 1. Python Brain
echo "==> Setting up Skyfall Brain (Python)..."
cd "$ROOT_DIR/brain"
if command -v uv >/dev/null 2>&1; then
  uv venv --python 3.12 --allow-existing || uv venv --allow-existing
  uv pip install -e ".[dev,local-stt,local-tts,screen-ocr]" || uv pip install -e ".[dev,local-stt,screen-ocr]" || uv pip install -e ".[dev]"
else
  python3 -m venv .venv
  .venv/bin/pip install --upgrade pip
  .venv/bin/pip install -e ".[dev,local-stt,local-tts,screen-ocr]" || .venv/bin/pip install -e ".[dev,local-stt,screen-ocr]" || .venv/bin/pip install -e ".[dev]"
fi

# 1b. Download offline STT (Parakeet v3) & TTS (Kokoro-82M) voice models
echo "==> Installing offline STT & TTS voice models..."
.venv/bin/python -m skyfall_brain download-models || echo "--> Warning: voice model download failed (will retry on first use)"

# 2. Check cua-driver
if command -v cua-driver >/dev/null 2>&1; then
  echo "--> Found cua-driver: $(cua-driver --version)"
else
  echo "--> Note: cua-driver not found on PATH. Install for native background control:"
  echo '    /bin/bash -c "$(curl -fsSL https://cua.ai/driver/install.sh)"'
fi

# 3. Desktop Frontend
echo "==> Building Desktop Frontend..."
cd "$ROOT_DIR/apps/desktop"
npm install
npm run build

# 4. Desktop Binary (Rust / Tauri v2)
BIN_BUILT=0
if command -v cargo >/dev/null 2>&1; then
  echo "==> Compiling Skyfall Desktop (Tauri v2)..."
  cd "$ROOT_DIR/apps/desktop/src-tauri"
  if cargo build --release --features custom-protocol; then
    BIN_BUILT=1
  else
    echo "--> Warning: Tauri release build requires system GTK/WebKit2GTK dev headers on Linux:"
    echo "    sudo apt-get install -y libwebkit2gtk-4.1-dev libayatana-appindicator3-dev librsvg2-dev libgtk-3-dev libssl-dev libxdo-dev"
  fi
fi

# 5. Install Desktop Launcher, Multi-Size Hicolor Icons, Top-Bar AppIndicator support, and CLI wrapper on Linux
if [ "$(uname -s)" = "Linux" ]; then
  mkdir -p "$HOME/.local/bin" "$HOME/.local/share/applications" "$HOME/.cache/skyfall/tray"
  for sz in 16x16 24x24 32x32 48x48 128x128 256x256; do
    mkdir -p "$HOME/.local/share/icons/hicolor/$sz/apps"
  done
  cp "$ROOT_DIR/apps/desktop/src-tauri/icons/16x16.png" "$HOME/.local/share/icons/hicolor/16x16/apps/skyfall.png"
  cp "$ROOT_DIR/apps/desktop/src-tauri/icons/24x24.png" "$HOME/.local/share/icons/hicolor/24x24/apps/skyfall.png"
  cp "$ROOT_DIR/apps/desktop/src-tauri/icons/32x32.png" "$HOME/.local/share/icons/hicolor/32x32/apps/skyfall.png"
  cp "$ROOT_DIR/apps/desktop/src-tauri/icons/48x48.png" "$HOME/.local/share/icons/hicolor/48x48/apps/skyfall.png"
  cp "$ROOT_DIR/apps/desktop/src-tauri/icons/128x128.png" "$HOME/.local/share/icons/hicolor/128x128/apps/skyfall.png"
  cp "$ROOT_DIR/apps/desktop/src-tauri/icons/icon.png" "$HOME/.local/share/icons/hicolor/256x256/apps/skyfall.png"
  command -v gtk-update-icon-cache >/dev/null 2>&1 && gtk-update-icon-cache -f -t "$HOME/.local/share/icons/hicolor" 2>/dev/null || true

  # Ensure Ubuntu GNOME Top Bar AppIndicators extension is enabled when present
  if command -v gnome-extensions >/dev/null 2>&1 && [ -d "/usr/share/gnome-shell/extensions/ubuntu-appindicators@ubuntu.com" ]; then
    gnome-extensions enable ubuntu-appindicators@ubuntu.com 2>/dev/null || true
  fi

  cat > "$HOME/.local/bin/skyfall" <<EOF
#!/usr/bin/env bash
export SKYFALL_BRAIN_DIR="$ROOT_DIR/brain"
export PATH="\$HOME/.local/bin:\$HOME/.cargo/bin:\$PATH"
if [ -z "\${DBUS_SESSION_BUS_ADDRESS:-}" ] && [ -S "/run/user/\$(id -u)/bus" ]; then
  export DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/\$(id -u)/bus"
fi
unset SSH_CONNECTION SSH_CLIENT SSH_TTY
# Cleanly replace any stale Skyfall instance so updates always take effect immediately
pkill -f "[s]kyfall-desktop" 2>/dev/null || true
pkill -f "skyfall_brain serve" 2>/dev/null || true
sleep 0.2
if [ -x "$ROOT_DIR/apps/desktop/src-tauri/target/release/skyfall-desktop" ]; then
  exec "$ROOT_DIR/apps/desktop/src-tauri/target/release/skyfall-desktop" "\$@"
else
  cd "$ROOT_DIR/apps/desktop" && exec npm run tauri dev
fi
EOF
  chmod +x "$HOME/.local/bin/skyfall"

  sed "s|^Exec=.*|Exec=$HOME/.local/bin/skyfall|" "$ROOT_DIR/packaging/linux/skyfall.desktop" \
    > "$HOME/.local/share/applications/skyfall.desktop"
  chmod +x "$HOME/.local/share/applications/skyfall.desktop"

  if [ -d "$HOME/Desktop" ]; then
    cp "$HOME/.local/share/applications/skyfall.desktop" "$HOME/Desktop/skyfall.desktop"
    chmod +x "$HOME/Desktop/skyfall.desktop"
  fi
  command -v update-desktop-database >/dev/null 2>&1 && update-desktop-database "$HOME/.local/share/applications" || true
  echo "--> Installed Linux launcher (~/.local/share/applications/skyfall.desktop), icon, and ~/.local/bin/skyfall"
fi

echo "==> Skyfall installation complete! (binary built: $BIN_BUILT)"
