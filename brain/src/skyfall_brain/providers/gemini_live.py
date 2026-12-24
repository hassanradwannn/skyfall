"""Full-duplex Gemini Live WebSocket backend (`gemini-live:<model>`).

Streams 16 kHz PCM audio and 1 FPS change-gated desktop frames over a single
persistent WebSocket session with native barge-in (`interrupted` event) and
function calling while the user is still speaking.
"""

from __future__ import annotations

import base64
import json
from dataclasses import dataclass
from typing import Any, AsyncIterator, Sequence

import websockets

from ..types import Frame, ToolSpec
from .base import ProviderError

DEFAULT_LIVE_WS = (
    "wss://generativelanguage.googleapis.com/ws/"
    "google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent"
)


@dataclass(slots=True)
class LiveEvent:
    kind: str  # "transcript_in" | "transcript_out" | "audio_out" | "tool_call" | "interrupted" | "turn_complete" | "error"
    text: str = ""
    audio: bytes = b""
    call_id: str = ""
    name: str = ""
    args: dict[str, Any] | None = None
    final: bool = False


class GeminiLiveSession:
    """Persistent bidirectional Gemini Live session for Tier 3 Skydive mode."""

    audio_rate = 16_000

    def __init__(self, model: str = "gemini-4-live", *, api_key: str | None) -> None:
        if not api_key:
            raise ProviderError("No Gemini API key set for Gemini Live (export GEMINI_API_KEY).")
        self.model = model.removeprefix("models/")
        self.name = f"gemini-live:{self.model}"
        self._api_key = api_key
        self._ws: Any = None

    async def connect(self, system: str, tools: Sequence[ToolSpec] = ()) -> None:
        url = f"{DEFAULT_LIVE_WS}?key={self._api_key}"
        self._ws = await websockets.connect(url, max_size=16 * 1024 * 1024)
        setup: dict[str, Any] = {
            "setup": {
                "model": f"models/{self.model}",
                "generationConfig": {"responseModalities": ["AUDIO"]},
                "systemInstruction": {"parts": [{"text": system}]},
                "inputAudioTranscription": {},
                "outputAudioTranscription": {},
            }
        }
        if tools:
            setup["setup"]["tools"] = [
                {
                    "functionDeclarations": [
                        {"name": t.name, "description": t.description, "parameters": t.parameters}
                        for t in tools
                    ]
                }
            ]
        await self._ws.send(json.dumps(setup))
        reply = json.loads(await self._ws.recv())
        if "setupComplete" not in reply:
            raise ProviderError(f"Gemini Live could not start: {reply.get('error', 'no setup confirmation')}")

    async def send_audio(self, pcm16: bytes) -> None:
        if not self._ws:
            return
        await self._ws.send(
            json.dumps({
                "realtimeInput": {
                    "mediaChunks": [
                        {
                            "mimeType": f"audio/pcm;rate={self.audio_rate}",
                            "data": base64.b64encode(pcm16).decode("ascii"),
                        }
                    ]
                }
            })
        )

    async def send_frame(self, frame: Frame) -> None:
        if not self._ws:
            return
        await self._ws.send(
            json.dumps({
                "realtimeInput": {
                    "video": {"mimeType": "image/jpeg", "data": frame.b64()}
                }
            })
        )

    async def send_text(self, text: str) -> None:
        if not self._ws:
            return
        await self._ws.send(
            json.dumps({
                "realtimeInput": {"text": text}
            })
        )

    async def send_tool_result(self, call_id: str, name: str, result: dict[str, Any]) -> None:
        if not self._ws:
            return
        await self._ws.send(
            json.dumps({
                "toolResponse": {
                    "functionResponses": [{"id": call_id, "name": name, "response": result}]
                }
            })
        )

    async def events(self) -> AsyncIterator[LiveEvent]:
        assert self._ws is not None
        async for raw in self._ws:
            msg = json.loads(raw)
            if "error" in msg:
                error = msg["error"]
                raise ProviderError(f"Gemini Live: {error.get('message', error)}")
            if tc := msg.get("toolCall"):
                for fc in tc.get("functionCalls") or []:
                    yield LiveEvent(
                        "tool_call",
                        call_id=str(fc.get("id", "")),
                        name=str(fc.get("name", "")),
                        args=fc.get("args") or {},
                    )
            if sc := msg.get("serverContent"):
                if sc.get("interrupted"):
                    yield LiveEvent("interrupted")
                if tx := sc.get("inputTranscription"):
                    if tx.get("text"):
                        yield LiveEvent("transcript_in", text=tx["text"], final=bool(tx.get("finished")))
                if ox := sc.get("outputTranscription"):
                    if ox.get("text"):
                        yield LiveEvent("transcript_out", text=ox["text"])
                for part in (sc.get("modelTurn") or {}).get("parts") or []:
                    if part.get("thought"):
                        continue
                    if inline := part.get("inlineData"):
                        if inline.get("data"):
                            yield LiveEvent("audio_out", audio=base64.b64decode(inline["data"]))
                    if part.get("text"):
                        yield LiveEvent("transcript_out", text=part["text"])
                if sc.get("turnComplete"):
                    yield LiveEvent("turn_complete")

    async def close(self) -> None:
        if self._ws:
            await self._ws.close()
            self._ws = None
