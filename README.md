# Skyfall

Cross-platform (**Windows, Linux, and macOS**) open-source desktop AI agent inspired by OpenAI Skydive, unifying the best MIT-licensed foundations from **Freefall**, **Opensky**, and **Cua Driver** (`trycua/cua`).

## Highlights

- **Visible Cloud-Orb Companion Cursor & Streaming Speech Bubbles:** Always-on-top, click-through, capture-excluded (`WDA_EXCLUDEFROMCAPTURE` / `NSWindow.sharingType = .none` / Wayland Layer-Shell) overlay featuring the animated glowing blue cloud cursor, dark `"Working ■"` status pill, and real-time type-on dark response bubbles with a live streaming dot (`●`).
- **Background by Default + Ask-to-Escalate Foreground:** Launches in **Background Mode** via embedded `cua-driver` (Windows UIA/UWP/CDP, Linux AT-SPI/X11/Wayland, macOS AX) so your physical mouse stays free. Whenever a target surface requires foreground input (`background_unavailable`), Skyfall asks you right beside the cursor (`Cancel` / `Allow Once` / `Allow for Task`).
- **Universal `vendor:model` Providers + First-Class Antigravity:**
  - `antigravity:<model>` — Persistent warm `agy acp` (Agent Client Protocol) reusing your cached Google Antigravity sign-in (no API key).
  - `antigravity-sdk:<model>` — Official `google-antigravity` Python SDK (Gemini API, Vertex, or local LiteRT Gemma 4).
  - `gemini-live:<model>` & `openai-realtime:<model>` — Full-duplex live voice + continuous screen streaming.
  - `openai:`, `anthropic:`, `gemini:`, `openrouter:`, `deepseek:`, `chatgpt:` (Codex CLI), `ollama:`, `lmstudio:`, `vllm:`, `openai-compatible:`, and `fake:demo` (offline test mode).
- **4-Tier Ultra-Low-Latency Pipeline:**
  - **Tier 0 (<25 ms):** Instant local command grammar (`scroll down`, `next tab`, `zoom in`, `open downloads`, `click`, `again`) — zero LLM calls.
  - **Tier 1:** Cached UIA / AT-SPI / AX element tokens (`#N`) + Set-of-Mark (`show numbers`).
  - **Tier 2:** Always-warm `ChangeGate` continuous screen ring buffer + streaming line-by-line DSL execution + parallel safety/decision gate.
  - **Tier 3:** Full-duplex Gemini Live / OpenAI Realtime + speculative local ONNX STT (`parakeet:v3` / `whisper`) & local `Kokoro-82M` / `Cartesia Sonic` TTS.

## Custom ACP and text-only models

In **Settings → Providers → Custom ACP**, enter the launch command as a JSON array, such as `["my-agent", "acp"]`. Use the agent's default model or enter its model ID. For source and CLI setups, the equivalent is `provider = "acp:default"` and `acp_command = ["my-agent", "acp"]` in Skyfall's `config.toml`. Sign in to the agent using its own CLI first when required.

Vision-capable models receive a desktop image. Models that cannot accept images receive local screen text and accessibility observations. Source installs can add local screen text recognition with `uv pip install -e '.[screen-ocr]'` from the `brain` directory.

## Optional External Agent MCP & Portable Skill

External agents (Antigravity, Claude Code, Codex, Cursor, Hermes, etc.) can optionally connect to a running Skyfall instance over **strictly loopback-only (`127.0.0.1`) MCP** without affecting Skyfall's normal voice, typed, or `agy` CLI workflow:

- **Delegation (`skyfall_do`, `skyfall_steer`, `skyfall_status`, `skyfall_stop`):** Delegate full multi-step visual tasks to Skyfall's own configured backend.
- **Direct Computer Use (`skyfall_observe`, `skyfall_act`, `skyfall_guide`, `skyfall_say`, `skyfall_set_mode`):** Let vision-capable agents read the live `0..1000` gridded screen, windows, monitors, cursor position, and `#N` AX elements and execute batched actions or non-clicking Guide annotations directly through Skyfall's `cua-driver` + Cloud Cursor.
- **Setup:** Use stdio (`skyfall-brain mcp`) on demand, or opt in to the loopback-only Bearer-authenticated HTTP endpoint (`http://127.0.0.1:8767/mcp`, off by default) under **Settings → Agents / MCP**.
- **Portable Agent Skill:** Drop [`skills/skyfall-computer-use/SKILL.md`](skills/skyfall-computer-use/SKILL.md) into any agent's skills directory (or click **Copy Agent Skill** in Settings).

## Keyboard Shortcuts

| Shortcut (Win/Linux · macOS) | Action |
| :--- | :--- |
| `Ctrl+Space` · `⌃Space` | Tap = toggle Command Bar · Hold = Push-to-Talk |
| `Ctrl+D` · `⌘D` | Toggle Live Voice/Screen Mode |
| `Ctrl+Shift+M` · `⌃⇧M` | Toggle Background Mode ↔ Visible Drive Mode |
| `Ctrl+Shift+G` · `⌃⇧G` | Toggle Guide Mode (draws arrows/circles, never clicks) |
| `Ctrl+Shift+N` · `⌃⇧N` | Show Control Numbers (Set-of-Mark) |
| `Esc` (single) | Silence speech / clear bubble & Guide ink |
| `Esc` × 2 (within 1 s) | Hard OS-level emergency kill switch |

## Quick Start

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
