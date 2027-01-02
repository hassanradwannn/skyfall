"""Automatic cross-platform CLI installer & PATH configurator for CLI-backed providers.

Handles zero-friction setup on Windows, Linux, and macOS:
- `antigravity`: installs `agy` via official install.ps1 / install.sh and adds to PATH
- `chatgpt`: installs `@openai/codex` via npm (auto-installing Node.js LTS via winget/brew if needed) and adds to PATH
- `ollama`: installs Ollama via winget / brew / official script and adds to PATH
"""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Awaitable, Callable

from ..config import Config
from .antigravity import find_agy
from .chatgpt import find_codex

AUTO_INSTALLABLE_VENDORS = ("antigravity", "chatgpt", "ollama")

ProgressCallback = Callable[[dict[str, Any]], Awaitable[None]]


def _popen_hidden_kwargs() -> dict[str, Any]:
    if os.name == "nt":
        return {"creationflags": 0x08000000}  # CREATE_NO_WINDOW
    return {}


def _find_ollama() -> str | None:
    if found := shutil.which("ollama"):
        return found
    home = Path.home()
    if os.name == "nt":
        local_app = Path(os.environ.get("LOCALAPPDATA", home / "AppData" / "Local"))
        for cand in (
            local_app / "Programs" / "Ollama" / "ollama.exe",
            Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Ollama" / "ollama.exe",
        ):
            if cand.is_file():
                return str(cand)
    else:
        for cand in (Path("/usr/local/bin/ollama"), Path("/opt/homebrew/bin/ollama"), home / ".local" / "bin" / "ollama"):
            if cand.is_file():
                return str(cand)
    return None


def find_provider_cli(vendor: str, config: Config) -> str | None:
    v = vendor.strip().lower()
    if v == "antigravity":
        return find_agy(config.agy_bin)
    if v == "chatgpt":
        return find_codex(config.codex_bin)
    if v == "ollama":
        return _find_ollama()
    return None


def add_dir_to_user_path(bin_dir: Path) -> bool:
    """Idempotently prepend `bin_dir` to current process PATH and persist to user PATH."""
    target = str(bin_dir.resolve()) if bin_dir.exists() else str(bin_dir)
    if not target:
        return False

    # 1. Update running Brain process PATH immediately
    cur_parts = [p for p in os.environ.get("PATH", "").split(os.pathsep) if p]
    norm_cmp = (lambda s: s.rstrip("\\/").lower()) if os.name == "nt" else (lambda s: s.rstrip("/"))
    if not any(norm_cmp(p) == norm_cmp(target) for p in cur_parts):
        os.environ["PATH"] = os.pathsep.join([target, *cur_parts])

    # 2. Persist for future terminals / sessions
    if os.name == "nt":
        try:
            import ctypes
            import winreg

            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0, winreg.KEY_READ | winreg.KEY_WRITE) as key:
                try:
                    existing, reg_type = winreg.QueryValueEx(key, "Path")
                except FileNotFoundError:
                    existing, reg_type = "", winreg.REG_EXPAND_SZ
                parts = [p for p in str(existing).split(";") if p.strip()]
                if not any(p.rstrip("\\/").lower() == target.rstrip("\\/").lower() for p in parts):
                    new_val = ";".join([*parts, target])
                    winreg.SetValueEx(key, "Path", 0, reg_type, new_val)
                    # Notify Explorer / shells of environment update
                    ctypes.windll.user32.SendMessageTimeoutW(
                        0xFFFF, 0x001A, 0, "Environment", 0x0002, 2000, None
                    )
            return True
        except Exception:
            return False

    # Linux & macOS shell rc persistence
    line = f'export PATH="{target}:$PATH"'
    rc_files = [Path.home() / ".bashrc", Path.home() / ".zshrc"]
    if sys.platform == "darwin":
        rc_files.append(Path.home() / ".bash_profile")
    changed = False
    for rc in rc_files:
        try:
            txt = rc.read_text(encoding="utf-8") if rc.is_file() else ""
            if target not in txt:
                with rc.open("a", encoding="utf-8") as fh:
                    fh.write(f"\n# Added by Skyfall\n{line}\n")
                changed = True
        except OSError:
            pass
    return changed


async def _run_install_cmd(argv: list[str], *, timeout: float = 300.0) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(
        *argv,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        env=os.environ.copy(),
        **_popen_hidden_kwargs(),
    )
    try:
        async with asyncio.timeout(timeout):
            out, _ = await proc.communicate()
    except TimeoutError:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
        return 124, "Installation timed out."
    text = (out or b"").decode("utf-8", "replace").strip()
    return int(proc.returncode or 0), text


async def install_provider_cli(
    vendor: str,
    config: Config,
    *,
    on_progress: ProgressCallback | None = None,
) -> dict[str, Any]:
    """Install the CLI for `vendor`, add it to PATH, and return structured status."""
    v = vendor.strip().lower()

    async def report(active: bool, stage: str, message: str, *, path: str = "", login_command: str = "") -> dict[str, Any]:
        payload = {
            "vendor": v,
            "active": active,
            "stage": stage,
            "message": message,
            "path": path,
            "login_command": login_command,
        }
        if on_progress:
            await on_progress(payload)
        return payload

    if v not in AUTO_INSTALLABLE_VENDORS:
        return await report(False, "noop", f"{v} does not require a CLI installation.")

    existing = find_provider_cli(v, config)
    if existing:
        add_dir_to_user_path(Path(existing).parent)
        login_cmd = "agy login" if v == "antigravity" else ("codex login" if v == "chatgpt" else "")
        return await report(False, "done", f"{v} CLI is already installed and on PATH.", path=existing, login_command=login_cmd)

    if v == "antigravity":
        await report(True, "installing", "Installing Google Antigravity CLI (agy) and adding to PATH…")
        if os.name == "nt":
            rc, out = await _run_install_cmd([
                "powershell",
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-Command",
                "irm https://antigravity.google/cli/install.ps1 | iex",
            ])
        else:
            rc, out = await _run_install_cmd(["bash", "-lc", "curl -fsSL https://antigravity.google/cli/install.sh | bash"])

        found = find_agy(config.agy_bin)
        if found:
            add_dir_to_user_path(Path(found).parent)
            return await report(
                False,
                "done",
                "Antigravity CLI (agy) installed & added to PATH. Click Sign in to connect your account.",
                path=found,
                login_command="agy",
            )
        tail = " | ".join(out.splitlines()[-2:]) if out else f"exit code {rc}"
        return await report(False, "error", f"Could not auto-install Antigravity CLI: {tail[:260]}")

    if v == "chatgpt":
        npm = shutil.which("npm") or (shutil.which("npm.cmd") if os.name == "nt" else None)
        if not npm and os.name == "nt" and shutil.which("winget"):
            await report(True, "installing", "Installing Node.js LTS (needed for Codex CLI)…")
            await _run_install_cmd([
                "winget",
                "install",
                "--id",
                "OpenJS.NodeJS.LTS",
                "-e",
                "--silent",
                "--accept-package-agreements",
                "--accept-source-agreements",
            ])
            nodejs_dir = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "nodejs"
            if nodejs_dir.is_dir():
                add_dir_to_user_path(nodejs_dir)
            npm = shutil.which("npm") or shutil.which("npm.cmd")
        elif not npm and sys.platform == "darwin" and shutil.which("brew"):
            await report(True, "installing", "Installing Node.js via Homebrew (needed for Codex CLI)…")
            await _run_install_cmd(["brew", "install", "node"])
            npm = shutil.which("npm")

        if not npm:
            return await report(
                False,
                "error",
                "Node.js / npm is required for Codex CLI. Install Node.js, then click Install CLI again.",
            )

        await report(True, "installing", "Installing OpenAI Codex CLI (@openai/codex) and adding to PATH…")
        rc, out = await _run_install_cmd([npm, "install", "-g", "@openai/codex"])

        # Add npm global bin dir to PATH so `codex` is discoverable everywhere
        if os.name == "nt":
            npm_bin = Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming")) / "npm"
            if npm_bin.is_dir():
                add_dir_to_user_path(npm_bin)
        else:
            rc_p, prefix_out = await _run_install_cmd([npm, "prefix", "-g"], timeout=15.0)
            if rc_p == 0 and prefix_out.strip():
                gbin = Path(prefix_out.strip()) / "bin"
                if gbin.is_dir():
                    add_dir_to_user_path(gbin)

        found = find_codex(config.codex_bin)
        if found:
            add_dir_to_user_path(Path(found).parent)
            return await report(
                False,
                "done",
                "Codex CLI installed & added to PATH. Click Sign in to connect your ChatGPT plan.",
                path=found,
                login_command="codex login",
            )
        tail = " | ".join(out.splitlines()[-2:]) if out else f"exit code {rc}"
        return await report(False, "error", f"Could not auto-install Codex CLI: {tail[:260]}")

    if v == "ollama":
        await report(True, "installing", "Installing Ollama and adding to PATH…")
        if os.name == "nt" and shutil.which("winget"):
            rc, out = await _run_install_cmd([
                "winget",
                "install",
                "--id",
                "Ollama.Ollama",
                "-e",
                "--silent",
                "--accept-package-agreements",
                "--accept-source-agreements",
            ])
        elif sys.platform == "darwin" and shutil.which("brew"):
            rc, out = await _run_install_cmd(["brew", "install", "ollama"])
        elif sys.platform.startswith("linux"):
            rc, out = await _run_install_cmd(["bash", "-lc", "curl -fsSL https://ollama.com/install.sh | sh"])
        else:
            return await report(False, "error", "Install Ollama from https://ollama.com/download.")

        found = _find_ollama()
        if found:
            add_dir_to_user_path(Path(found).parent)
            return await report(
                False,
                "done",
                "Ollama installed & added to PATH. Pull a vision model like `ollama pull qwen3-vl:2b`.",
                path=found,
            )
        tail = " | ".join(out.splitlines()[-2:]) if out else f"exit code {rc}"
        return await report(False, "error", f"Could not auto-install Ollama: {tail[:260]}")

    return await report(False, "noop", "")


def launch_provider_login(vendor: str, config: Config) -> tuple[bool, str]:
    """Open an interactive terminal so the user can complete OAuth sign-in for `agy` or `codex`."""
    v = vendor.strip().lower()
    if v == "antigravity":
        exe = find_agy(config.agy_bin)
        if not exe:
            return False, "Antigravity CLI is not installed yet."
        cmd_args = ["agy"]
        cmd_display = "agy"
    elif v == "chatgpt":
        exe = find_codex(config.codex_bin)
        if not exe:
            return False, "Codex CLI is not installed yet."
        cmd_args = ["codex", "login"]
        cmd_display = "codex login"
    else:
        return False, f"{v} does not use CLI login."

    bin_dir = Path(exe).parent
    add_dir_to_user_path(bin_dir)
    env = os.environ.copy()
    is_win = sys.platform == "win32"
    cur_path = env.get("PATH", "")
    bin_dir_str = str(bin_dir)
    existing_dirs = [p.strip().lower() if is_win else p.strip() for p in cur_path.split(os.pathsep) if p.strip()]
    needle = bin_dir_str.lower() if is_win else bin_dir_str
    if needle not in existing_dirs:
        env["PATH"] = f"{bin_dir_str}{os.pathsep}{cur_path}" if cur_path else bin_dir_str

    try:
        if is_win:
            subprocess.Popen(
                ["cmd.exe", "/k", *cmd_args],
                env=env,
                creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0),
                close_fds=True,
            )
            return True, f"Opened terminal for `{cmd_display}`. Complete sign-in there — Skyfall will detect it automatically."
        if sys.platform == "darwin":
            subprocess.Popen(
                [
                    "osascript",
                    "-e",
                    f'tell application "Terminal" to do script "{cmd_display}"',
                    "-e",
                    'tell application "Terminal" to activate',
                ],
                close_fds=True,
            )
            return True, f"Opened Terminal for `{cmd_display}`. Complete sign-in there — Skyfall will detect it automatically."
        shell_cmd = f"{cmd_display}; echo ''; read -p 'Press Enter to close...'"
        for term, args in (
            ("x-terminal-emulator", ["-e", "bash", "-lc", shell_cmd]),
            ("gnome-terminal", ["--", "bash", "-lc", shell_cmd]),
            ("konsole", ["-e", "bash", "-lc", shell_cmd]),
            ("xterm", ["-e", "bash", "-lc", shell_cmd]),
        ):
            if shutil.which(term):
                subprocess.Popen([term, *args], env=env, close_fds=True, start_new_session=True)
                return True, f"Opened terminal for `{cmd_display}`. Complete sign-in there — Skyfall will detect it automatically."
        return False, f"Run `{cmd_display}` in your terminal to sign in."
    except Exception as exc:
        return False, str(exc)
