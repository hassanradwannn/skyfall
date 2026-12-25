#!/usr/bin/env bash
set -euo pipefail

# Skyfall Installer for Linux & macOS
# - Installs uv (if missing), Python Brain (.venv) with local STT + TTS + OCR
# - Downloads offline Parakeet v3 INT8 (STT) & Kokoro-82M INT8 (TTS) models
# - Builds Desktop Frontend + Tauri v2 release binary
# - Installs CLI commands (`skyfall`, `skyfall-brain`) to ~/.local/bin and adds to PATH
# - Installs desktop launcher, hicolor icons, and GNOME AppIndicator support on Linux

export PATH="$HOME/.local/bin:$HOME/.cargo/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"
ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OS_NAME="$(uname -s)"
if [ "$OS_NAME" = "Linux" ]; then
  # Keep AT-SPI IsEnabled active for CUA without ever flipping ScreenReaderEnabled (Orca).
  export CUA_DRIVER_RS_A11Y_ADVERTISE_MODE="is_enabled_only"
  mkdir -p "$HOME/.config/environment.d"
  printf 'CUA_DRIVER_RS_A11Y_ADVERTISE_MODE=is_enabled_only\n' > "$HOME/.config/environment.d/90-skyfall-cua-no-orca.conf"
fi
echo "==> Installing Skyfall from $ROOT_DIR ($OS_NAME)"

ensure_path_rc() {
  local rc_file="$1"
  local line='export PATH="$HOME/.local/bin:$PATH"'
  if [ -f "$rc_file" ] || [ "$rc_file" = "$HOME/.bashrc" ] || [ "$rc_file" = "$HOME/.zshrc" ]; then
    touch "$rc_file"
    if ! grep -Fq '.local/bin' "$rc_file" 2>/dev/null; then
      printf '\n# Added by Skyfall installer\n%s\n' "$line" >> "$rc_file"
      echo "--> Added ~/.local/bin to PATH in $rc_file"
    fi
  fi
}

# 0. Check OS system dependencies
if [ "$OS_NAME" = "Darwin" ]; then
  if command -v brew >/dev/null 2>&1; then
    BREW_MISSING=""
    command -v node >/dev/null 2>&1 || BREW_MISSING="$BREW_MISSING node"
    command -v cargo >/dev/null 2>&1 || BREW_MISSING="$BREW_MISSING rust"
    command -v uv >/dev/null 2>&1 || BREW_MISSING="$BREW_MISSING uv"
    brew list portaudio >/dev/null 2>&1 || BREW_MISSING="$BREW_MISSING portaudio"
    if [ -n "$BREW_MISSING" ]; then
      echo "==> Installing macOS prerequisites via Homebrew:$BREW_MISSING"
      brew install $BREW_MISSING || true
    fi
  else
    echo "--> Note: Homebrew not found; ensure node, rust (cargo), uv, and portaudio are installed."
  fi
elif [ "$OS_NAME" = "Linux" ] && command -v dpkg >/dev/null 2>&1; then
  MISSING_APT=""
  for pkg in libwebkit2gtk-4.1-dev libayatana-appindicator3-dev librsvg2-dev libgtk-3-dev libssl-dev libxdo-dev libportaudio2 pulseaudio-utils; do
    if ! dpkg -s "$pkg" >/dev/null 2>&1; then
      MISSING_APT="$MISSING_APT $pkg"
    fi
  done
  if [ -n "$MISSING_APT" ]; then
    echo "==> Missing Linux system packages:$MISSING_APT"
    if command -v sudo >/dev/null 2>&1 && [ -t 0 ]; then
      sudo apt-get update && sudo apt-get install -y $MISSING_APT || true
    else
      echo "--> Install with: sudo apt-get update && sudo apt-get install -y$MISSING_APT"
    fi
  fi
fi

# 0b. Ensure uv is installed for fast, reliable Python setup
if ! command -v uv >/dev/null 2>&1; then
  echo "==> Installing uv (fast Python package manager)..."
  if command -v curl >/dev/null 2>&1; then
    curl -LsSf https://astral.sh/uv/install.sh | sh || true
    export PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH"
  fi
fi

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

# 1b. Download offline STT (Parakeet v3 INT8) & TTS (Kokoro-82M INT8) voice models
echo "==> Installing offline STT & TTS voice models..."
.venv/bin/python -m skyfall_brain download-models || echo "--> Warning: voice model download failed (can retry from Settings -> Voice)"

# 2. Ensure cua-driver is installed (reuse if already present)
if command -v cua-driver >/dev/null 2>&1; then
  echo "--> Found cua-driver: $(cua-driver --version)"
else
  echo "==> Installing native cua-driver for background & foreground desktop control..."
  curl -fsSL https://cua.ai/driver/install.sh | bash || echo "--> Warning: cua-driver install failed; retry later from Settings"
fi

# 3. Desktop Frontend
echo "==> Building Desktop Frontend..."
cd "$ROOT_DIR/apps/desktop"
npm ci --no-audit --no-fund || npm install --no-save
npm run build

# 4. Desktop Binary / Bundle (Rust / Tauri v2)
BIN_BUILT=0
if command -v cargo >/dev/null 2>&1; then
  echo "==> Compiling Skyfall Desktop (Tauri v2)..."
  if [ "$OS_NAME" = "Darwin" ]; then
    cd "$ROOT_DIR/apps/desktop"
    if npx tauri build --bundles app; then
      BIN_BUILT=1
    else
      echo "--> Warning: macOS Tauri .app bundle build failed; falling back to cargo build..."
      cd "$ROOT_DIR/apps/desktop/src-tauri"
      cargo build --release --features custom-protocol && BIN_BUILT=1 || true
    fi
  else
    cd "$ROOT_DIR/apps/desktop/src-tauri"
    if cargo build --release --features custom-protocol; then
      BIN_BUILT=1
    else
      echo "--> Warning: Tauri release build requires system dev headers on Linux:"
      echo "    sudo apt-get install -y libwebkit2gtk-4.1-dev libayatana-appindicator3-dev librsvg2-dev libgtk-3-dev libssl-dev libxdo-dev"
    fi
  fi
fi

# 5. Install CLI wrappers (`skyfall`, `skyfall-brain`) and add ~/.local/bin to PATH on Linux & macOS
mkdir -p "$HOME/.local/bin"

cat > "$HOME/.local/bin/skyfall-brain" <<EOF
#!/usr/bin/env bash
export PATH="\$HOME/.local/bin:\$HOME/.cargo/bin:/opt/homebrew/bin:/usr/local/bin:\$PATH"
exec "$ROOT_DIR/brain/.venv/bin/python" -m skyfall_brain "\$@"
EOF
chmod +x "$HOME/.local/bin/skyfall-brain"

cat > "$HOME/.local/bin/skyfall" <<EOF
#!/usr/bin/env bash
export SKYFALL_BRAIN_DIR="$ROOT_DIR/brain"
export PATH="\$HOME/.local/bin:\$HOME/.cargo/bin:/opt/homebrew/bin:/usr/local/bin:\$PATH"
if [ "\$(uname -s)" = "Darwin" ]; then
  if [ -d "/Applications/Skyfall.app" ]; then
    exec open -a "/Applications/Skyfall.app" "\$@"
  elif [ -d "\$HOME/Applications/Skyfall.app" ]; then
    exec open -a "\$HOME/Applications/Skyfall.app" "\$@"
  fi
elif [ "\$(uname -s)" = "Linux" ]; then
  export CUA_DRIVER_RS_A11Y_ADVERTISE_MODE="is_enabled_only"
  if [ -z "\${DBUS_SESSION_BUS_ADDRESS:-}" ] && [ -S "/run/user/\$(id -u)/bus" ]; then
    export DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/\$(id -u)/bus"
  fi
fi
unset SSH_CONNECTION SSH_CLIENT SSH_TTY
pkill -x "skyfall-desktop" 2>/dev/null || true
pkill -f "[s]kyfall_brain serve" 2>/dev/null || true
sleep 0.2
if [ -x "$ROOT_DIR/apps/desktop/src-tauri/target/release/skyfall-desktop" ]; then
  exec "$ROOT_DIR/apps/desktop/src-tauri/target/release/skyfall-desktop" "\$@"
else
  cd "$ROOT_DIR/apps/desktop" && exec npm run tauri dev
fi
EOF
chmod +x "$HOME/.local/bin/skyfall"

ensure_path_rc "$HOME/.bashrc"
ensure_path_rc "$HOME/.zshrc"
[ "$OS_NAME" = "Darwin" ] && ensure_path_rc "$HOME/.bash_profile"

# 6. Platform desktop integration
if [ "$OS_NAME" = "Linux" ]; then
  mkdir -p "$HOME/.local/share/applications" "$HOME/.cache/skyfall/tray"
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

  if command -v gnome-extensions >/dev/null 2>&1 && [ -d "/usr/share/gnome-shell/extensions/ubuntu-appindicators@ubuntu.com" ]; then
    gnome-extensions enable ubuntu-appindicators@ubuntu.com 2>/dev/null || true
  fi

  sed "s|^Exec=.*|Exec=$HOME/.local/bin/skyfall|" "$ROOT_DIR/packaging/linux/skyfall.desktop" \
    > "$HOME/.local/share/applications/skyfall.desktop"
  chmod +x "$HOME/.local/share/applications/skyfall.desktop"

  if [ -d "$HOME/Desktop" ]; then
    cp "$HOME/.local/share/applications/skyfall.desktop" "$HOME/Desktop/skyfall.desktop"
    chmod +x "$HOME/Desktop/skyfall.desktop"
  fi
  command -v update-desktop-database >/dev/null 2>&1 && update-desktop-database "$HOME/.local/share/applications" || true
  echo "--> Installed Linux launcher (~/.local/share/applications/skyfall.desktop), icons, and ~/.local/bin/{skyfall,skyfall-brain}"
elif [ "$OS_NAME" = "Darwin" ]; then
  APP_BUNDLE="$ROOT_DIR/apps/desktop/src-tauri/target/release/bundle/macos/Skyfall.app"
  if [ -d "$APP_BUNDLE" ]; then
    if command -v codesign >/dev/null 2>&1; then
      echo "==> Ad-hoc signing Skyfall.app for local macOS TCC permissions..."
      codesign --force --deep --sign - "$APP_BUNDLE" || true
    fi
    INSTALL_TARGET="/Applications/Skyfall.app"
    if [ -w "/Applications" ]; then
      rm -rf "$INSTALL_TARGET"
      cp -R "$APP_BUNDLE" "$INSTALL_TARGET"
      echo "--> Installed $INSTALL_TARGET"
    else
      mkdir -p "$HOME/Applications"
      INSTALL_TARGET="$HOME/Applications/Skyfall.app"
      rm -rf "$INSTALL_TARGET"
      cp -R "$APP_BUNDLE" "$INSTALL_TARGET"
      echo "--> Installed $INSTALL_TARGET"
    fi
  fi
  echo "--> Installed macOS CLI wrappers in ~/.local/bin/{skyfall,skyfall-brain}"
fi

echo "==> Skyfall installation complete! (binary built: $BIN_BUILT)"
