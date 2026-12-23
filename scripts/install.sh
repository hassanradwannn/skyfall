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
  uv pip install -e ".[dev]"
else
  python3 -m venv .venv
  .venv/bin/pip install --upgrade pip
  .venv/bin/pip install -e ".[dev]"
fi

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
  if cargo build --release; then
    BIN_BUILT=1
  else
    echo "--> Warning: Tauri release build requires system GTK/WebKit2GTK dev headers on Linux:"
    echo "    sudo apt-get install -y libwebkit2gtk-4.1-dev libayatana-appindicator3-dev librsvg2-dev libgtk-3-dev libssl-dev libxdo-dev"
  fi
fi

# 5. Install Desktop Launcher, Icons, and CLI wrapper on Linux
if [ "$(uname -s)" = "Linux" ]; then
  mkdir -p "$HOME/.local/bin" "$HOME/.local/share/applications" "$HOME/.local/share/icons/hicolor/256x256/apps"
  cp "$ROOT_DIR/apps/desktop/src-tauri/icons/icon.png" "$HOME/.local/share/icons/hicolor/256x256/apps/skyfall.png"

  cat > "$HOME/.local/bin/skyfall" <<EOF
#!/usr/bin/env bash
export SKYFALL_BRAIN_DIR="$ROOT_DIR/brain"
export PATH="\$HOME/.local/bin:\$HOME/.cargo/bin:\$PATH"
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
