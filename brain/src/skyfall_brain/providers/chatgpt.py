"""ChatGPT subscription provider (`chatgpt:<model>`) via locked-down Codex CLI.

Inspired by Freefall's `chatgpt.py`: uses the user's own `codex` CLI login
(`codex login`) without requiring an OpenAI API key.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import tempfile
from pathlib import Path
from typing import Any, AsyncIterator, Sequence

from ..types import Frame, Message, ToolSpec
from .base import ProviderError, StreamTiming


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


class ChatGPTCodexProvider:
    supports_images = True
    supports_audio_in = False

    def __init__(self, model: str = "", *, codex_bin: str = "") -> None:
        self.model = "" if model in ("", "default") else model
        self.name = f"chatgpt:{self.model or 'default'}"
        self.codex_bin = codex_bin
        self.timing = StreamTiming()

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
        argv = [str(Path(exe).resolve()), "exec", "--sandbox", "read-only", "--json",
                "--ephemeral", "--skip-git-repo-check"]
        if self.model:
            argv.extend(("--model", self.model))

        with tempfile.TemporaryDirectory(prefix="skyfall-codex-") as directory:
            for index, frame in enumerate(images, 1):
                filename = f"desktop-{index}.jpg"
                (Path(directory) / filename).write_bytes(frame.jpeg)
                argv.extend(("--image", filename))
            proc = await asyncio.create_subprocess_exec(
                *argv, "--", "-", cwd=directory,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE, limit=2 * 1024 * 1024,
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
    return ChatGPTCodexProvider(model=model, codex_bin=getattr(config, "codex_bin", ""))
