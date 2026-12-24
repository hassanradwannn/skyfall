"""Official Google Antigravity Python SDK provider (`antigravity-sdk:<model>`).

Wraps `google-antigravity` (`Agent`, `LocalAgentConfig`, `LiteRTAgentConfig`,
`LocalOpenAIAgentConfig`) for programmatic localharness orchestration over
Gemini Developer API, Vertex AI, or on-device LiteRT Gemma 4.
"""

from __future__ import annotations

from typing import Any, AsyncIterator, Sequence

from ..types import Frame, Message, ToolSpec
from .base import ProviderError, StreamTiming


class AntigravitySDKProvider:
    supports_images = True
    supports_audio_in = False

    def __init__(self, model: str = "", *, api_key: str | None = None) -> None:
        self.model = model or "default"
        self.name = f"antigravity-sdk:{self.model}"
        self._api_key = api_key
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
        try:
            from google.antigravity import Agent, LocalAgentConfig  # type: ignore[import-not-found]
            from google.antigravity.types import from_bytes  # type: ignore[import-not-found]
        except ImportError as exc:
            raise ProviderError(
                "Install the Antigravity Python SDK first: `pip install google-antigravity` "
                "(or `uv pip install -e '.[antigravity]'`)."
            ) from exc

        system = "\n\n".join(m.content for m in messages if m.role == "system" and m.content)
        convo = "\n\n".join(m.content for m in messages if m.role != "system" and m.content)

        cfg_kwargs: dict[str, Any] = {"system_instructions": system}
        if self.model != "default":
            cfg_kwargs["model"] = self.model
        if self._api_key:
            cfg_kwargs["api_key"] = self._api_key

        config = LocalAgentConfig(**cfg_kwargs)
        async with Agent(config) as agent:
            self.timing.mark_headers()
            prompt = [convo, *(from_bytes(frame.jpeg, "image/jpeg") for frame in images)] if images else convo
            response = await agent.chat(prompt)
            async for token in response:
                if token:
                    self.timing.mark_token()
                    yield str(token)
        self.timing.mark_done()


def create(model: str, config: Any) -> AntigravitySDKProvider:
    return AntigravitySDKProvider(model=model, api_key=config.api_key("antigravity-sdk"))
