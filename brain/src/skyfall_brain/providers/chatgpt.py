"""ChatGPT subscription provider (`chatgpt:<model>`) via locked-down Codex CLI.

Inspired by Freefall's `chatgpt.py`: uses the user's own `codex` CLI login
(`codex login`) without requiring an OpenAI API key.
"""

from __future__ import annotations

import asyncio
import json
import shutil
from typing import Any, AsyncIterator, Sequence

from ..types import Frame, Message, ToolSpec
from .base import ProviderError, StreamTiming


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
        exe = self.codex_bin or shutil.which("codex")
        if not exe:
            raise ProviderError(
                "Codex CLI not found. Install Codex CLI and run `codex login` to use `chatgpt:`."
            )

        prompt = "\n\n".join(m.content for m in messages if m.content)
        argv = [exe, "exec", "--sandbox", "read-only", "--json", prompt]
        if self.model:
            argv[2:2] = ["--model", self.model]

        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        self.timing.mark_headers()
        assert proc.stdout is not None
        while line := await proc.stdout.readline():
            raw = line.decode("utf-8", "replace").strip()
            if not raw:
                continue
            try:
                evt = json.loads(raw)
                txt = (evt.get("delta") or evt.get("text") or (evt.get("item") or {}).get("text") or "")
                if isinstance(txt, str) and txt:
                    self.timing.mark_token()
                    yield txt
            except ValueError:
                self.timing.mark_token()
                yield raw + "\n"
        await proc.wait()
        self.timing.mark_done()


def create(model: str, config: Any) -> ChatGPTCodexProvider:
    return ChatGPTCodexProvider(model=model, codex_bin=getattr(config, "codex_bin", ""))
