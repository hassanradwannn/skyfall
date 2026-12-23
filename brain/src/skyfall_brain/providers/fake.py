"""Offline scripted streaming demo provider (`fake:demo`).

Lets anyone experience Skyfall's animated cloud cursor, live type-on speech
bubbles, Guide mode ink, and foreground escalation pill with zero API keys.
"""

from __future__ import annotations

import asyncio
from typing import Any, AsyncIterator, Sequence

from ..types import Frame, Message, ToolSpec
from .base import StreamTiming


class FakeDemoProvider:
    supports_images = True
    supports_audio_in = False

    def __init__(self, model: str = "demo") -> None:
        self.model = model or "demo"
        self.name = f"fake:{self.model}"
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
        self.timing.mark_headers()

        last = messages[-1].content.lower() if messages else ""
        if "guide" in last or "where" in last or "show me" in last:
            script = [
                'say "Look right here — I highlighted the target area in Guide mode without clicking."',
                "move 260 220",
                "circle 260 220 46",
                "arrow 130 130 225 196",
                "wait 1100",
                "done",
            ]
        elif "foreground" in last:
            script = [
                'say "I will try clicking in the background first, and ask by voice if foreground is needed."',
                "move 300 240",
                "click 300 240 left",
                "done",
            ]
        else:
            script = [
                'say "I\'m ready! Watch the stalkless cursor glide and read my live replies right on screen."',
                "move 240 210",
                "wait 700",
                "move 340 260",
                "wait 900",
                "done",
            ]

        for line in script:
            for i in range(0, len(line), 8):
                self.timing.mark_token()
                yield line[i : i + 8]
                await asyncio.sleep(0.015)
            yield "\n"
        self.timing.mark_done()


def create(model: str, config: Any) -> FakeDemoProvider:
    return FakeDemoProvider(model=model or "demo")
