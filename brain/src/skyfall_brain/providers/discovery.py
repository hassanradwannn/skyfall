"""Unified cross-platform discovery for all Skyfall AI providers.

Probes local CLIs (`agy`, `codex`, `ollama`, custom ACP), installed SDKs
(`google-antigravity`), local model servers (`ollama`, `lmstudio`, `vllm`,
`openai-compatible`), and cloud API keys (`gemini`, `openai`, `anthropic`,
`openrouter`, `deepseek`, `vercel`) concurrently in <350ms.
"""

from __future__ import annotations

import asyncio
import importlib.util
import os
import shutil
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import httpx

from .antigravity import find_agy
from .chatgpt import find_codex


@dataclass(slots=True)
class ProviderStatus:
    vendor: str
    ready: bool
    detail: str
    path: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _find_ollama_bin() -> str | None:
    if found := shutil.which("ollama"):
        return found
    home = Path.home()
    candidates = (
        [Path(os.environ.get("LOCALAPPDATA", home / "AppData" / "Local")) / "Programs" / "Ollama" / "ollama.exe"]
        if os.name == "nt"
        else [Path("/usr/local/bin/ollama"), Path("/opt/homebrew/bin/ollama"), home / ".local" / "bin" / "ollama"]
    )
    for c in candidates:
        if c.is_file():
            return str(c)
    return None


async def _probe_ollama(base_url: str) -> ProviderStatus:
    root = base_url.removesuffix("/v1").rstrip("/")
    ollama_bin = _find_ollama_bin() or ""
    try:
        async with httpx.AsyncClient(timeout=0.45) as client:
            r = await client.get(f"{root}/api/tags")
            if r.status_code == 200:
                models = r.json().get("models") or []
                if models:
                    return ProviderStatus("ollama", True, f"Running · {len(models)} models", ollama_bin)
                return ProviderStatus("ollama", True, "Running · no models pulled", ollama_bin)
    except Exception:
        pass
    if ollama_bin:
        return ProviderStatus("ollama", False, "Installed (not running)", ollama_bin)
    return ProviderStatus("ollama", False, "Not running")


async def _probe_openai_local(vendor: str, base_url: str, label: str) -> ProviderStatus:
    root = base_url.rstrip("/")
    try:
        async with httpx.AsyncClient(timeout=0.45) as client:
            r = await client.get(f"{root}/models")
            if r.status_code == 200:
                data = r.json().get("data") or []
                count = len(data) if isinstance(data, list) else 0
                detail = f"Running · {count} models" if count else "Running"
                return ProviderStatus(vendor, True, detail, root)
    except Exception:
        pass
    return ProviderStatus(vendor, False, f"{label} not running", root)


def _has_module(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except (ModuleNotFoundError, ValueError):
        return False


def _discover_sync_providers(config: Any) -> dict[str, ProviderStatus]:
    out: dict[str, ProviderStatus] = {}

    # 1. Antigravity CLI (`agy`)
    agy_path = find_agy(getattr(config, "agy_bin", "")) or ""
    out["antigravity"] = ProviderStatus(
        "antigravity",
        ready=bool(agy_path),
        detail="Ready (agy CLI)" if agy_path else "CLI missing",
        path=agy_path,
    )

    # 2. Antigravity Python SDK (`google-antigravity` installs under `google.antigravity`)
    sdk_installed = _has_module("google.antigravity") or _has_module("google_antigravity")
    gemini_key = bool(config.api_key("gemini"))
    if sdk_installed and gemini_key:
        out["antigravity-sdk"] = ProviderStatus("antigravity-sdk", True, "Ready (SDK + key)")
    elif sdk_installed:
        out["antigravity-sdk"] = ProviderStatus("antigravity-sdk", False, "No API key")
    else:
        out["antigravity-sdk"] = ProviderStatus("antigravity-sdk", False, "SDK not installed")

    # 3. ChatGPT Plan (Codex CLI)
    codex_path = find_codex(getattr(config, "codex_bin", "")) or ""
    out["chatgpt"] = ProviderStatus(
        "chatgpt",
        ready=bool(codex_path),
        detail="Ready (Codex CLI)" if codex_path else "CLI missing",
        path=codex_path,
    )

    # 4. Custom ACP agent
    acp_cmd = getattr(config, "acp_command", None) or []
    if isinstance(acp_cmd, list) and acp_cmd and isinstance(acp_cmd[0], str) and acp_cmd[0].strip():
        exe = shutil.which(str(Path(acp_cmd[0]).expanduser())) or ""
        out["acp"] = ProviderStatus(
            "acp",
            ready=bool(exe),
            detail="Ready" if exe else "Command not found",
            path=exe,
        )
    else:
        out["acp"] = ProviderStatus("acp", False, "Not configured")

    # 5. Cloud API-key providers
    cloud_map = (
        ("gemini", "gemini"),
        ("gemini-live", "gemini"),
        ("openai", "openai"),
        ("openai-realtime", "openai"),
        ("anthropic", "anthropic"),
        ("openrouter", "openrouter"),
        ("deepseek", "deepseek"),
        ("vercel", "vercel"),
    )
    for vendor, key_vendor in cloud_map:
        has_key = bool(config.api_key(vendor) or config.api_key(key_vendor))
        out[vendor] = ProviderStatus(
            vendor,
            ready=has_key,
            detail="API key saved" if has_key else "No API key",
        )

    # 6. Offline demo
    out["fake"] = ProviderStatus("fake", True, "Offline demo")
    return out


async def discover_all_providers(config: Any) -> dict[str, dict[str, Any]]:
    """Concurrently discover readiness for every supported provider (<500ms total)."""
    statuses = _discover_sync_providers(config)

    local_results = await asyncio.gather(
        _probe_ollama(config.base_url("ollama")),
        _probe_openai_local("lmstudio", config.base_url("lmstudio"), "LM Studio"),
        _probe_openai_local("vllm", config.base_url("vllm"), "vLLM"),
        _probe_openai_local("openai-compatible", config.base_url("openai-compatible"), "Server"),
        return_exceptions=True,
    )
    for item in local_results:
        if isinstance(item, ProviderStatus):
            statuses[item.vendor] = item

    return {vendor: status.to_dict() for vendor, status in statuses.items()}
