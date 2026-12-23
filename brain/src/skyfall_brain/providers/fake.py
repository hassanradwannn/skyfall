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
                'say "Look right here — I highlighted the target area for you."',
                "move 640 360",
                "circle 640 360 44",
                "arrow 480 260 605 335",
                'done "Highlighted target in Guide mode"',
            ]
        elif "foreground" in last:
            script = [
                'say "I will try clicking in the background first, and ask you if foreground is needed."',
                "move 720 420",
                "click 720 420 left",
                'done "Completed click"',
            ]
        else:
            script = [
                'say "I\'m doing well! Skyfall is running in Background Mode with the animated cloud cursor."',
                "move 640 340",
                "wait 250",
                'done "Ready whenever you are."',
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
