"""Direct streaming HTTP provider for Anthropic Claude (`anthropic:<model>`)."""

from __future__ import annotations

import json
from typing import Any, AsyncIterator, Sequence

import httpx

from ..types import Frame, Message, ToolSpec
from .base import ProviderError, StreamTiming


class AnthropicProvider:
    supports_images = True
    supports_audio_in = False

    def __init__(self, model: str, *, api_key: str | None, base_url: str) -> None:
        if not api_key:
            raise ProviderError("No Anthropic API key set (export ANTHROPIC_API_KEY).")
        self.model = model or "claude-haiku-5-5"
        self.name = f"anthropic:{self.model}"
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
        system = "\n\n".join(m.content for m in messages if m.role == "system" and m.content)
        api_msgs: list[dict[str, Any]] = []
        non_sys = [m for m in messages if m.role != "system"]
        for i, m in enumerate(non_sys):
            if i == len(non_sys) - 1 and images:
                content: list[dict[str, Any]] = [
                    {
                        "type": "image",
                        "source": {"type": "base64", "media_type": "image/jpeg", "data": f.b64()},
                    }
                    for f in images
                ]
                content.append({"type": "text", "text": m.content})
                api_msgs.append({"role": m.role, "content": content})
            else:
                api_msgs.append({"role": m.role, "content": m.content})

        payload: dict[str, Any] = {
            "model": self.model,
            "max_tokens": max_tokens,
            "stream": True,
            "messages": api_msgs,
        }
        if system:
            payload["system"] = system

        headers = {
            "x-api-key": self._api_key,
            "anthropic-version": "2023-06-01",
            "Content-Type": "application/json",
        }
        url = f"{self._base_url}/messages"

        async with httpx.AsyncClient(timeout=httpx.Timeout(180.0, connect=15.0)) as client:
            async with client.stream("POST", url, headers=headers, json=payload) as resp:
                self.timing.mark_headers()
                if resp.status_code >= 400:
                    body = (await resp.aread()).decode("utf-8", "replace")[:300]
                    raise ProviderError(f"Anthropic HTTP {resp.status_code}: {body}", status=resp.status_code)
                async for line in resp.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    try:
                        evt = json.loads(line[5:].strip())
                    except ValueError:
                        continue
                    if evt.get("type") == "content_block_delta":
                        delta = (evt.get("delta") or {}).get("text")
                        if delta:
                            self.timing.mark_token()
                            yield delta
        self.timing.mark_done()


def create(model: str, config: Any) -> AnthropicProvider:
    return AnthropicProvider(
        model=model or "claude-haiku-5-5",
        api_key=config.api_key("anthropic"),
        base_url=config.base_url("anthropic") or "https://api.anthropic.com/v1",
    )
