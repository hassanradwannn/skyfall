"""Universal `vendor:model` provider registry for Skyfall."""

from __future__ import annotations

from typing import Any

from . import anthropic, antigravity, antigravity_sdk, chatgpt, fake, gemini, openai_compatible
from .base import Provider, ProviderError
from .custom_acp import CustomACPProvider
from .realtime import GeminiLiveProvider, OpenAIRealtimeProvider

OPENAI_COMPAT_VENDORS = {
    "openai",
    "openrouter",
    "deepseek",
    "vercel",
    "ollama",
    "lmstudio",
    "vllm",
    "openai-compatible",
}

SUPPORTED_VENDORS = (
    "antigravity",
    "antigravity-sdk",
    "chatgpt",
    "acp",
    "gemini",
    "gemini-live",
    "openai",
    "openai-realtime",
    "anthropic",
    "openrouter",
    "deepseek",
    "vercel",
    "ollama",
    "lmstudio",
    "vllm",
    "openai-compatible",
    "fake",
)


def parse_spec(spec: str) -> tuple[str, str]:
    raw = (spec or "").strip()
    if ":" not in raw:
        return raw.lower(), ""
    vendor, _, model = raw.partition(":")
    return vendor.strip().lower(), model.strip()


def create_provider(spec: str, config: Any) -> Provider:
    vendor, model = parse_spec(spec)
    if vendor == "antigravity":
        return antigravity.create(model, config)
    if vendor == "antigravity-sdk":
        return antigravity_sdk.create(model, config)
    if vendor == "chatgpt":
        return chatgpt.create(model, config)
    if vendor == "acp":
        return CustomACPProvider(model, config.acp_command)
    if vendor == "gemini":
        return gemini.create(model, config)
    if vendor == "gemini-live":
        return GeminiLiveProvider(model, config.api_key("gemini-live") or config.api_key("gemini"))
    if vendor == "openai-realtime":
        return OpenAIRealtimeProvider(model, config.api_key("openai-realtime") or config.api_key("openai"))
    if vendor == "anthropic":
        return anthropic.create(model, config)
    if vendor in OPENAI_COMPAT_VENDORS:
        return openai_compatible.create(vendor, model, config)
    if vendor == "fake":
        return fake.create(model, config)
    raise ProviderError(
        f"Unsupported provider '{spec}'. Supported vendors: {', '.join(SUPPORTED_VENDORS)}."
    )


__all__ = ["Provider", "ProviderError", "SUPPORTED_VENDORS", "create_provider", "parse_spec"]
