"""Desktop planner turns over the OpenAI and Gemini Realtime transports."""

from __future__ import annotations

import asyncio
import json
from typing import Any, AsyncIterator, Sequence
from urllib.parse import urlencode

import websockets

from ..types import Frame, Message, ToolSpec
from .base import ProviderError, StreamTiming
from .gemini_live import GeminiLiveSession


class OpenAIRealtimeProvider:
    supports_images = True
    supports_audio_in = False

    def __init__(self, model: str, api_key: str | None) -> None:
        if not api_key:
            raise ProviderError("Add an OpenAI API key to use OpenAI Realtime.")
        self.model = "gpt-realtime-2.1" if model in ("", "default") else model
        self.name = f"openai-realtime:{self.model}"
        self.api_key = api_key
        self.timing = StreamTiming()

    async def stream(
        self, messages: Sequence[Message], *, images: Sequence[Frame] = (),
        tools: Sequence[ToolSpec] = (), max_tokens: int = 800,
    ) -> AsyncIterator[str]:
        self.timing = StreamTiming()
        url = "wss://api.openai.com/v1/realtime?" + urlencode({"model": self.model})
        instructions = "\n\n".join(m.content for m in messages if m.role == "system")
        user = "\n\n".join(m.content for m in messages if m.role != "system")
        content = [{"type": "input_text", "text": user}]
        content.extend({"type": "input_image", "image_url": frame.data_url()} for frame in images)
        try:
            async with asyncio.timeout(90), websockets.connect(
                url, additional_headers={"Authorization": f"Bearer {self.api_key}"},
            ) as ws:
                self.timing.mark_headers()
                await ws.send(json.dumps({"type": "conversation.item.create", "item": {
                    "type": "message", "role": "user", "content": content,
                }}))
                await ws.send(json.dumps({"type": "response.create", "response": {
                    "instructions": instructions, "output_modalities": ["text"], "max_output_tokens": max_tokens,
                }}))
                async for raw in ws:
                    event = json.loads(raw)
                    if event.get("type") == "response.output_text.delta" and event.get("delta"):
                        self.timing.mark_token()
                        yield event["delta"]
                    elif event.get("type") == "error":
                        raise ProviderError(f"OpenAI Realtime: {(event.get('error') or {}).get('message')}")
                    elif event.get("type") == "response.done":
                        response = event.get("response") or {}
                        if response.get("status") != "completed":
                            raise ProviderError(f"OpenAI Realtime ended: {response.get('status_details')}")
                        return
                raise ProviderError("OpenAI Realtime closed before completing the turn.")
        finally:
            self.timing.mark_done()


class GeminiLiveProvider:
    supports_images = True
    supports_audio_in = False

    def __init__(self, model: str, api_key: str | None) -> None:
        self.model = "gemini-3.1-flash-live-preview" if model in ("", "default") else model
        self.name = f"gemini-live:{self.model}"
        self.api_key = api_key
        self.timing = StreamTiming()

    async def stream(
        self, messages: Sequence[Message], *, images: Sequence[Frame] = (),
        tools: Sequence[ToolSpec] = (), max_tokens: int = 800,
    ) -> AsyncIterator[str]:
        self.timing = StreamTiming()
        session = GeminiLiveSession(self.model, api_key=self.api_key)
        system = "\n\n".join(m.content for m in messages if m.role == "system")
        user = "\n\n".join(m.content for m in messages if m.role != "system")
        submit = ToolSpec("submit_plan", "Return the action or reply lines for Skyfall.", {
            "type": "object", "properties": {"lines": {"type": "string"}}, "required": ["lines"],
        })
        system += "\nSend all Skyfall command lines using submit_plan, including conversational replies."
        try:
            async with asyncio.timeout(90):
                await session.connect(system, [submit])
                self.timing.mark_headers()
                for image in images:
                    await session.send_frame(image)
                await session.send_text(user)
                async for event in session.events():
                    if event.kind == "tool_call" and event.name == submit.name:
                        lines = (event.args or {}).get("lines")
                        if isinstance(lines, str) and lines.strip():
                            self.timing.mark_token()
                            yield lines.rstrip() + "\n"
                            return
                    elif event.kind == "turn_complete":
                        raise ProviderError("Gemini Live did not return an executable Skyfall plan.")
                raise ProviderError("Gemini Live closed before completing the turn.")
        finally:
            await session.close()
            self.timing.mark_done()
