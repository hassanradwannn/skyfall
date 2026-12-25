"""Direct streaming HTTP provider for OpenAI, OpenRouter, DeepSeek, Vercel AI Gateway,
Ollama, LM Studio, vLLM, and any OpenAI-compatible server."""

from __future__ import annotations

import json
from typing import Any, AsyncIterator, Sequence

import httpx

from ..types import Frame, Message, ToolSpec
from .base import ProviderError, StreamTiming

LOCAL_VENDORS = {"ollama", "lmstudio", "vllm", "openai-compatible"}


class OpenAICompatibleProvider:
    supports_images = True
    supports_audio_in = False

    def __init__(
        self,
        vendor: str,
        model: str,
        *,
        api_key: str | None,
        base_url: str,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        if vendor not in LOCAL_VENDORS and not api_key:
            raise ProviderError(f"No API key configured for {vendor}.")
        self.vendor = vendor
        self.model = model
        self.name = f"{vendor}:{model}"
        self._api_key = api_key or "local"
        self._base_url = base_url.rstrip("/")
        self._extra_headers = extra_headers or {}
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
        api_msgs: list[dict[str, Any]] = []
        last_user = max((i for i, m in enumerate(messages) if m.role == "user"), default=-1)
        for i, m in enumerate(messages):
            if i == last_user and images:
                content: list[dict[str, Any]] = [
                    {"type": "image_url", "image_url": {"url": f.data_url()}} for f in images
                ]
                content.append({"type": "text", "text": m.content})
                api_msgs.append({"role": m.role, "content": content})
            else:
                api_msgs.append({"role": m.role, "content": m.content})

        payload: dict[str, Any] = {
            "model": self.model,
            "messages": api_msgs,
            "stream": True,
            "max_tokens": max_tokens,
            "temperature": 0.2,
        }
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
            **self._extra_headers,
        }
        url = f"{self._base_url}/chat/completions"

        async with httpx.AsyncClient(timeout=httpx.Timeout(180.0, connect=15.0)) as client:
            async with client.stream("POST", url, headers=headers, json=payload) as resp:
                self.timing.mark_headers()
                if resp.status_code >= 400:
                    body = (await resp.aread()).decode("utf-8", "replace")[:300]
                    raise ProviderError(f"{self.vendor} HTTP {resp.status_code}: {body}", status=resp.status_code)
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
                    if error := chunk.get("error"):
                        message = error.get("message") if isinstance(error, dict) else error
                        raise ProviderError(str(message or error)[:400])
                    for ch in chunk.get("choices") or []:
                        delta = (ch.get("delta") or {}).get("content")
                        if delta:
                            self.timing.mark_token()
                            yield delta
        self.timing.mark_done()


def create(vendor: str, model: str, config: Any) -> OpenAICompatibleProvider:
    defaults = {
        "openai": "gpt-6.1-terra",
        "openrouter": "anthropic/claude-haiku-5.5",
        "deepseek": "deepseek-flash",
        "vercel": "openai/gpt-6.1-terra",
        "ollama": "qwen3-vl:2b",
        "lmstudio": "qwen3-vl-2b",
        "vllm": "qwen3-vl-2b",
        "openai-compatible": "default",
    }
    extra: dict[str, str] = {}
    if vendor == "openrouter":
        extra = {"HTTP-Referer": "https://skyfall.local", "X-Title": "Skyfall"}
    return OpenAICompatibleProvider(
        vendor=vendor,
        model=model or defaults.get(vendor, "default"),
        api_key=config.api_key(vendor),
        base_url=config.base_url(vendor),
        extra_headers=extra,
    )
