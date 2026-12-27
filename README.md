# Skyfall

Skyfall is an open-source desktop assistant for Windows, Linux, and macOS. Speak or type a request to work with apps on your screen. The animated cursor shows what Skyfall is doing, and the command bar follows the active display during a task. Guide mode can demonstrate a step while you stay in control.

## Install and try it

1. Download a base installer from [the latest release](https://github.com/hassanradwannn/skyfall/releases/latest). Choose `.exe` or `.msi` on Windows, `.AppImage` or `.deb` on Linux, or `.dmg` on macOS.
2. Open Skyfall and finish setup. Choose a provider and microphone in Settings. Antigravity can use the sign-in from your `agy` CLI. Use **Demo** to try the interface offline.
3. Open the command bar, type a request, or select the microphone. Use **Stop** or press **Esc twice** to cancel. Global shortcuts depend on your desktop session and the permissions you grant to Skyfall.
4. Get future builds from **Check for Updates** in the tray or the update controls in Settings. Supported installations use the smaller update capsules automatically.

## What you can do

- In **Drive**, Skyfall visibly moves the cursor between actions. In **Background**, it uses supported background controls and can ask before switching to foreground input. **Guide** draws read-only instructions.
- A vision model sees the active display, including visible controls without accessibility entries. Skyfall can batch consecutive actions from that screenshot, check their targets, and re-observe when a step fails or changes the screen.
- When a verified app window opens on another display, Skyfall follows it. It can then locate a unique named control in the current window, or take a fresh screenshot when another decision is needed.
- Bundled offline speech models support voice input and optional spoken replies. The chosen provider receives the text and screen context it needs for planning. Text-only models can use local screen text and accessibility observations.

Skyfall builds on [Freefall](https://github.com/walidboulanouar/freefall), [OpenSky](https://github.com/saadkamal/opensky), and [Cua Driver](https://github.com/trycua/cua). See the [license](LICENSE).

## Custom ACP and text-only models

In **Settings → Providers → Custom ACP**, enter the launch command as a JSON array, such as `["my-agent", "acp"]`. Use the agent's default model or enter its model ID. For source and CLI setups, the equivalent is `provider = "acp:default"` and `acp_command = ["my-agent", "acp"]` in Skyfall's `config.toml`. Sign in to the agent using its own CLI first when required.

Vision-capable models receive a desktop image. Models that cannot accept images receive local screen text and accessibility observations. Source installs can add local screen text recognition with `uv pip install -e '.[screen-ocr]'` from the `brain` directory.

## Optional External Agent MCP & Portable Skill

External agents (Antigravity, Claude Code, Codex, Cursor, Hermes, etc.) can optionally connect to a running Skyfall instance over **strictly loopback-only (`127.0.0.1`) MCP** without affecting Skyfall's normal voice, typed, or `agy` CLI workflow:

- **Delegation (`skyfall_do`, `skyfall_steer`, `skyfall_status`, `skyfall_stop`):** Delegate full multi-step visual tasks to Skyfall's own configured backend.
- **Direct Computer Use (`skyfall_observe`, `skyfall_act`, `skyfall_guide`, `skyfall_say`, `skyfall_set_mode`):** Let vision-capable agents read the live `0..1000` gridded screen, windows, monitors, cursor position, and `#N` AX elements and execute batched actions or non-clicking Guide annotations directly through Skyfall's `cua-driver` + Cloud Cursor.
- **Setup:** Use stdio (`skyfall-brain mcp`) on demand, or opt in to the loopback-only Bearer-authenticated HTTP endpoint (`http://127.0.0.1:8767/mcp`, off by default) under **Settings → Agents / MCP**.
- **Portable Agent Skill:** Drop [`skills/skyfall-computer-use/SKILL.md`](skills/skyfall-computer-use/SKILL.md) into any agent's skills directory (or click **Copy Agent Skill** in Settings).

## Default keyboard shortcuts

| Shortcut (Win/Linux · macOS) | Action |
| :--- | :--- |
| `Ctrl+Space` · `⌃Space` | Open or hide the command bar |
| `Ctrl+Shift+L` · `⌃⇧L` | Start or stop listening |
| `Ctrl+Shift+M` · `⌃⇧M` | Toggle Background Mode ↔ Visible Drive Mode |
| `Ctrl+Shift+G` · `⌃⇧G` | Toggle Guide Mode (draws arrows/circles, never clicks) |
| `Esc` × 2 | Abort current work, including work from an external agent |

## Build from source

Use Python 3.12 with `uv`, Node.js 22, and a stable Rust toolchain. The [CI workflow](.github/workflows/ci.yml) lists the native dependencies by platform.

### 1. Python Brain
```bash
cd brain
uv venv && uv pip install -e ".[dev]"
uv run skyfall-brain serve --provider antigravity:hydrogen   # or fake:demo / gemini:... / openrouter:...
```

### 2. Tauri v2 Desktop App (Windows, Linux, macOS)
```bash
cd apps/desktop
npm install
npm run tauri dev
```

> **Windows Rust Linker Note:** Compiling Tauri v2 with `stable-x86_64-pc-windows-msvc` requires Visual Studio C++ Build Tools (`winget install Microsoft.VisualStudio.2022.BuildTools --override "--add Microsoft.VisualStudio.Workload.VCTools --includeRecommended"`). If MSYS2 is on your `PATH`, ensure `C:\msys64\usr\bin\link.exe` does not shadow MSVC's `link.exe` (or use `rustup default stable-x86_64-pc-windows-gnu` with `C:\msys64\mingw64\bin` on `PATH`).
