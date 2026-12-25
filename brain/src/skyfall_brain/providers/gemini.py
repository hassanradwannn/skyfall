"""Direct streaming HTTP provider for Google Gemini (`gemini:<model>`)."""

from __future__ import annotations

import json
from typing import Any, AsyncIterator, Sequence

import httpx

from ..types import Frame, Message, ToolSpec
from .base import ProviderError, StreamTiming


class GeminiProvider:
    supports_images = True
    supports_audio_in = True

    def __init__(self, model: str, *, api_key: str | None, base_url: str) -> None:
        if not api_key:
            raise ProviderError("No Gemini API key set (export GEMINI_API_KEY).")
        self.model = (model or "gemini-3.1-flash-lite").removeprefix("models/")
        self.name = f"gemini:{self.model}"
        self._api_key = api_key
        self._base_url = base_url.rstrip("/")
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
        system_parts = [{"text": m.content} for m in messages if m.role == "system" and m.content]
        contents: list[dict[str, Any]] = []
        non_sys = [m for m in messages if m.role != "system"]
        for idx, m in enumerate(non_sys):
            parts: list[dict[str, Any]] = []
            if idx == len(non_sys) - 1:
                for f in images:
                    parts.append({"inline_data": {"mime_type": "image/jpeg", "data": f.b64()}})
            parts.append({"text": m.content})
            role = "model" if m.role == "assistant" else "user"
            contents.append({"role": role, "parts": parts})

        payload: dict[str, Any] = {
            "contents": contents,
            "generationConfig": {"maxOutputTokens": max_tokens, "temperature": 0.2},
        }
        if system_parts:
            payload["system_instruction"] = {"parts": system_parts}

        url = f"{self._base_url}/models/{self.model}:streamGenerateContent?alt=sse"
        headers = {"x-goog-api-key": self._api_key, "Content-Type": "application/json"}

        async with httpx.AsyncClient(timeout=httpx.Timeout(180.0, connect=15.0)) as client:
            async with client.stream("POST", url, headers=headers, json=payload) as resp:
                self.timing.mark_headers()
                if resp.status_code >= 400:
                    body = (await resp.aread()).decode("utf-8", "replace")[:300]
                    raise ProviderError(f"Gemini HTTP {resp.status_code}: {body}", status=resp.status_code)
                async for line in resp.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    raw = line[5:].strip()
                    if not raw or raw == "[DONE]":
                        continue
                    try:
                        chunk = json.loads(raw)
                    except ValueError:
                        continue
                    for cand in chunk.get("candidates") or []:
                        for part in (cand.get("content") or {}).get("parts") or []:
                            if part.get("thought"):
                                continue
                            text = part.get("text")
                            if text:
                                self.timing.mark_token()
                                yield text
        self.timing.mark_done()


def create(model: str, config: Any) -> GeminiProvider:
    return GeminiProvider(
        model=model or "gemini-3.1-flash-lite",
        api_key=config.api_key("gemini"),
        base_url=config.base_url("gemini") or "https://generativelanguage.googleapis.com/v1beta",
    )
