"""ChatGPT subscription provider (`chatgpt:<model>`) via locked-down Codex CLI.

Inspired by Freefall's `chatgpt.py`: uses the user's own `codex` CLI login
(`codex login`) without requiring an OpenAI API key, while isolating the
subprocess from user `~/.codex/config.toml` plugins/MCP servers so Codex never
spawns external computer-use servers or triggers Linux screen readers (Orca).
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, AsyncIterator, Sequence

from ..types import Frame, Message, ToolSpec
from .base import ProviderError, StreamTiming

_CODEX_FLAG_CACHE: dict[str, set[str]] = {}


def find_codex(explicit: str = "") -> str | None:
    """Locate the Codex CLI across explicit path, standard dirs, and PATH (including Windows .cmd/.exe)."""
    if explicit:
        p = Path(os.path.expanduser(explicit))
        if p.is_file():
            return str(p)
        if found := shutil.which(explicit):
            return found
        return None

    home = Path.home()
    candidates: list[Path] = []
    if os.name == "nt":
        appdata = Path(os.environ.get("APPDATA", home / "AppData" / "Roaming"))
        local_app = Path(os.environ.get("LOCALAPPDATA", home / "AppData" / "Local"))
        candidates.extend([
            appdata / "npm" / "codex.cmd",
            appdata / "npm" / "codex.exe",
            local_app / "Programs" / "codex" / "codex.exe",
            home / ".local" / "bin" / "codex.exe",
            home / ".cargo" / "bin" / "codex.exe",
        ])
    else:
        candidates.extend([
            home / ".local" / "bin" / "codex",
            Path("/opt/homebrew/bin/codex"),
            Path("/usr/local/bin/codex"),
            home / ".npm-global" / "bin" / "codex",
        ])

    for c in candidates:
        if c.is_file():
            return str(c)

    return shutil.which("codex") or (shutil.which("codex.cmd") if os.name == "nt" else None)


def _detect_codex_exec_flags(exe_path: str) -> set[str]:
    """Detect supported lock-down flags on the installed `codex exec` binary."""
    cached = _CODEX_FLAG_CACHE.get(exe_path)
    if cached is not None:
        return cached
    flags: set[str] = set()
    try:
        res = subprocess.run(
            [exe_path, "exec", "--help"],
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
        help_txt = (res.stdout or "") + "\n" + (res.stderr or "")
        for flag in ("--ignore-user-config", "--ignore-rules"):
            if flag in help_txt:
                flags.add(flag)
    except Exception:
        pass
    _CODEX_FLAG_CACHE[exe_path] = flags
    return flags


def _codex_subprocess_env() -> dict[str, str]:
    env = os.environ.copy()
    if sys.platform.startswith("linux"):
        # Keep AT-SPI IsEnabled active for CUA without ever flipping ScreenReaderEnabled/Orca.
        env["CUA_DRIVER_RS_A11Y_ADVERTISE_MODE"] = "is_enabled_only"
    return env


class ChatGPTCodexProvider:
    supports_images = True
    supports_audio_in = False

    def __init__(self, model: str = "", *, codex_bin: str = "", effort: str = "low") -> None:
        self.model = "" if model in ("", "default") else model
        self.name = f"chatgpt:{self.model or 'default'}"
        self.codex_bin = codex_bin
        self.effort = effort or "low"
        self.timing = StreamTiming()

    def _build_argv(self, exe_path: str, image_files: Sequence[str] = ()) -> list[str]:
        supported = _detect_codex_exec_flags(exe_path)
        argv = [
            exe_path,
            "exec",
            "--sandbox",
            "read-only",
            "--json",
            "--ephemeral",
            "--skip-git-repo-check",
        ]
        # Isolate from ~/.codex/config.toml plugins & MCP servers (e.g. unified-computer-use,
        # cua-driver, cua) while keeping ~/.codex/auth.json ChatGPT login intact.
        if "--ignore-user-config" in supported:
            argv.append("--ignore-user-config")
        else:
            argv.extend(("-c", "mcp_servers={}"))
        if "--ignore-rules" in supported:
            argv.append("--ignore-rules")
        argv.extend(("-c", 'approval_policy="never"'))
        effort_val = "xhigh" if self.effort == "max" else (self.effort or "low")
        argv.extend(("-c", f'model_reasoning_effort="{effort_val}"'))
        if self.model:
            argv.extend(("--model", self.model))
        for filename in image_files:
            argv.extend(("--image", filename))
        return argv

    async def stream(
        self,
        messages: Sequence[Message],
        *,
        images: Sequence[Frame] = (),
        tools: Sequence[ToolSpec] = (),
        max_tokens: int = 800,
    ) -> AsyncIterator[str]:
        self.timing = StreamTiming()
        exe = find_codex(self.codex_bin)
        if not exe:
            raise ProviderError(
                "Codex CLI not found. Install Codex CLI (`npm i -g @openai/codex`) and run `codex login` to use `chatgpt:`."
            )

        prompt = "\n\n".join(m.content for m in messages if m.content)
        resolved_exe = str(Path(exe).resolve())

        with tempfile.TemporaryDirectory(prefix="skyfall-codex-") as directory:
            image_files: list[str] = []
            for index, frame in enumerate(images, 1):
                filename = f"desktop-{index}.jpg"
                (Path(directory) / filename).write_bytes(frame.jpeg)
                image_files.append(filename)
            argv = self._build_argv(resolved_exe, image_files)
            extra_kw: dict[str, Any] = {"creationflags": 0x08000000} if os.name == "nt" else {}
            proc = await asyncio.create_subprocess_exec(
                *argv,
                "--",
                "-",
                cwd=directory,
                env=_codex_subprocess_env(),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=2 * 1024 * 1024,
                **extra_kw,
            )
            self.timing.mark_headers()
            assert proc.stdin and proc.stdout and proc.stderr
            stderr = asyncio.create_task(proc.stderr.read())
            failure = ""
            try:
                try:
                    proc.stdin.write(prompt.encode("utf-8"))
                    await proc.stdin.drain()
                except (BrokenPipeError, ConnectionResetError):
                    pass
                finally:
                    proc.stdin.close()
                while line := await proc.stdout.readline():
                    try:
                        event = json.loads(line)
                    except ValueError:
                        continue
                    kind = event.get("type")
                    item = event.get("item") or {}
                    if kind == "item.completed" and item.get("type") == "agent_message":
                        if txt := item.get("text"):
                            self.timing.mark_token()
                            yield txt.rstrip() + "\n"
                    elif kind == "turn.failed":
                        failure = str((event.get("error") or {}).get("message") or failure)
                    elif kind == "error":
                        failure = str(event.get("message") or failure)
                code = await proc.wait()
                diagnostics = (await stderr).decode("utf-8", "replace").strip()
                if code or (failure and self.timing.first_token_at is None):
                    message = failure or diagnostics or f"Codex exited with status {code}."
                    raise ProviderError(f"ChatGPT: {message[:600]}")
            finally:
                if proc.returncode is None:
                    try:
                        proc.kill()
                    except ProcessLookupError:
                        pass
                    await proc.wait()
                stderr.cancel()
                self.timing.mark_done()


def create(model: str, config: Any) -> ChatGPTCodexProvider:
    return ChatGPTCodexProvider(
        model=model,
        codex_bin=getattr(config, "codex_bin", ""),
        effort=getattr(config, "effort", "low"),
    )
