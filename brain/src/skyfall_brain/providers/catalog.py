"""Live model discovery for every Skyfall provider.

Queries actual available models from:
- `antigravity`: `agy models` CLI output (your signed-in Antigravity plan!)
- `ollama`: `GET <base_url>/api/tags` (actually installed local models)
- `openrouter`: `GET https://openrouter.ai/api/v1/models` (live vision models)
- `gemini` / `antigravity-sdk`: `GET https://generativelanguage.googleapis.com/v1beta/models`
- `openai`: `GET https://api.openai.com/v1/models`
- `anthropic`: `GET https://api.anthropic.com/v1/models`
- `deepseek`: `GET https://api.deepseek.com/v1/models`
- `lmstudio` / `vllm` / `openai-compatible`: `GET <base_url>/models`
- `chatgpt`: local `codex` CLI models

Always falls back gracefully to sensible defaults when offline or unauthenticated,
while clearly reporting `source` ("live" vs "fallback") and `note` to the UI.
"""

from __future__ import annotations

import asyncio
import json
import re
import subprocess
from dataclasses import asdict, dataclass
from typing import Any

import httpx

from ..config import Config
from .antigravity import find_agy
from .chatgpt import find_codex

FALLBACK_MODELS: dict[str, list[tuple[str, str]]] = {
    "antigravity": [
        ("hydrogen", "Gemini 4 Hydrogen (Fastest)"),
        ("helium", "Gemini 4 Helium (Efficient & Fast)"),
        ("neon", "Gemini 4 Neon (Flagship)"),
        ("carbon", "Gemini 4 Carbon"),
        ("orchestrator", "Orchestrator"),
    ],
    "antigravity-sdk": [("default", "Default SDK Model")],
    "chatgpt": [
        ("default", "ChatGPT Plan Default"),
        ("gpt-6.1-terra", "GPT-6.1 Terra"),
        ("gpt-6.3-astra", "GPT-6.3 Astra"),
    ],
    "gemini": [
        ("gemini-3.1-flash-lite", "Gemini 3.1 Flash Lite"),
        ("gemini-4-neon", "Gemini 4 Neon"),
        ("gemini-4-live", "Gemini 4 Live"),
    ],
    "openai": [
        ("gpt-6.1-terra", "GPT-6.1 Terra"),
        ("gpt-6.3-astra", "GPT-6.3 Astra"),
        ("gpt-4o-mini", "GPT-4o Mini"),
    ],
    "anthropic": [
        ("claude-haiku-5-5", "Claude Haiku 5.5"),
        ("claude-sonnet-4-6", "Claude Sonnet 4.6"),
    ],
    "openrouter": [
        ("anthropic/claude-haiku-5.5", "Claude Haiku 5.5"),
        ("google/gemini-3.1-flash-lite", "Gemini 3.1 Flash Lite"),
        ("openai/gpt-6.1-terra", "GPT-6.1 Terra"),
    ],
    "deepseek": [("deepseek-flash", "DeepSeek Flash")],
    "ollama": [
        ("qwen3-vl:2b", "Qwen3-VL 2B"),
        ("qwen3-vl:4b", "Qwen3-VL 4B"),
    ],
    "lmstudio": [("default", "Loaded LM Studio Model")],
    "vllm": [("default", "Served vLLM Model")],
    "openai-compatible": [("default", "Custom Gateway Model")],
    "fake": [("demo", "Offline Scripted Demo")],
}


@dataclass(slots=True)
class ModelEntry:
    id: str
    label: str
    meta: str = ""


@dataclass(slots=True)
class ModelListResult:
    vendor: str
    models: list[ModelEntry]
    source: str  # "live" | "fallback"
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "vendor": self.vendor,
            "models": [asdict(m) for m in self.models],
            "source": self.source,
            "note": self.note,
        }


def _fallback(vendor: str, note: str = "") -> ModelListResult:
    items = FALLBACK_MODELS.get(vendor, [("default", "Default Model")])
    return ModelListResult(
        vendor=vendor,
        models=[ModelEntry(id=i, label=lbl) for i, lbl in items],
        source="fallback",
        note=note,
    )


def _run_cli(argv: list[str], timeout: float = 8.0) -> tuple[int, str]:
    import os

    env = os.environ.copy()
    if os.name != "nt":
        uid = os.getuid() if hasattr(os, "getuid") else 1000
        bus = f"/run/user/{uid}/bus"
        if not env.get("DBUS_SESSION_BUS_ADDRESS") and os.path.exists(bus):
            env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={bus}"
        # Strip SSH_* vars when desktop keyring is available so `agy models` reads GNOME Keyring
        if env.get("DBUS_SESSION_BUS_ADDRESS") or env.get("DISPLAY"):
            for k in ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY"):
                env.pop(k, None)
    try:
        extra: dict[str, Any] = {"creationflags": 0x08000000} if os.name == "nt" else {}
        r = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, env=env, **extra)
        return r.returncode, (r.stdout or "").strip()
    except Exception:
        return 1, ""


_EFFORT_ID_RE = re.compile(r"-(?:xhigh|high|medium|med|low|max|minimal)$", re.IGNORECASE)
_EFFORT_LBL_RE = re.compile(r"\s*\((?:xhigh|high|medium|med|low|max|minimal)\)\s*$", re.IGNORECASE)


def collapse_effort_variants(entries: list[ModelEntry]) -> list[ModelEntry]:
    """Deduplicate per-effort model variants (e.g. `*-low`/`*-high`/`*-xhigh`)
    into one base model entry so the Reasoning Effort selector controls effort cleanly."""
    grouped: dict[str, ModelEntry] = {}
    order: list[str] = []
    for entry in entries:
        base_id = _EFFORT_ID_RE.sub("", entry.id).strip()
        base_lbl = _EFFORT_LBL_RE.sub("", entry.label).strip()
        key = base_id.lower()
        if key not in grouped:
            grouped[key] = ModelEntry(
                id=base_id or entry.id,
                label=base_lbl or base_id or entry.label,
                meta=entry.meta,
            )
            order.append(key)
    return [grouped[k] for k in order]


def parse_agy_models_output(raw: str) -> list[ModelEntry]:
    """Parse `agy models` stdout (JSON or formatted table/lines) into ModelEntry list."""
    raw = raw.strip()
    if not raw:
        return []
    # Try JSON first
    try:
        data = json.loads(raw)
        items = data.get("models") if isinstance(data, dict) else data
        if isinstance(items, list):
            out: list[ModelEntry] = []
            for item in items:
                if isinstance(item, str) and item.strip():
                    out.append(ModelEntry(id=item.strip(), label=item.strip()))
                elif isinstance(item, dict):
                    mid = str(item.get("id") or item.get("name") or item.get("model") or "").strip()
                    lbl = str(item.get("displayName") or item.get("label") or mid).strip()
                    if mid:
                        out.append(ModelEntry(id=mid, label=lbl))
            if out:
                return out
    except ValueError:
        pass

    # Parse table/bullet/tab-separated output from `agy models`
    out = []
    seen: set[str] = set()
    for line in raw.splitlines():
        clean = re.sub(r"\x1b\[[0-9;]*m", "", line).strip()
        if not clean:
            continue
        low = clean.lower()
        if (
            clean.startswith(("-", "=", "─"))
            or low.startswith(("fetching", "loading", "error:", "warning:", "available", "model ", "name ", "id "))
        ):
            continue
        clean = clean.lstrip("•*->✓● ").strip()
        # Split on tab, pipe, or 2+ spaces
        cols = [c.strip() for c in re.split(r"\t|\s{2,}|\|", clean) if c.strip()]
        if not cols:
            continue
        mid = cols[0]
        if len(mid) < 2 or " " in mid or mid in seen or mid.lower() in ("model", "models", "name"):
            continue
        seen.add(mid)
        label = cols[1] if len(cols) > 1 and not cols[1].startswith("(") else mid
        meta = cols[2] if len(cols) > 2 else ""
        out.append(ModelEntry(id=mid, label=label if label != mid else mid, meta=meta))
    return out


async def list_models_for_vendor(vendor: str, config: Config) -> ModelListResult:
    res = await _list_models_raw(vendor, config)
    res.models = collapse_effort_variants(res.models)
    return res


async def _list_models_raw(vendor: str, config: Config) -> ModelListResult:
    v = vendor.strip().lower()
    if v == "fake":
        return ModelListResult("fake", [ModelEntry("demo", "Offline Scripted Demo")], "live", "Built-in demo")

    # 1. Google Antigravity (`agy models`)
    if v == "antigravity":
        exe = find_agy(config.agy_bin)
        if not exe:
            return _fallback(v, "Install Antigravity CLI (`agy`) to pull your plan's live models.")
        rc, out = await asyncio.to_thread(_run_cli, [exe, "models"], 10.0)
        if rc == 0 and out:
            parsed = collapse_effort_variants(parse_agy_models_output(out))
            if parsed:
                return ModelListResult(v, parsed, "live", f"{len(parsed)} live models from Antigravity")
        return _fallback(v, "Sign in with `agy login` to query live Antigravity models.")

    # 2. Ollama (local HTTP `/api/tags`)
    if v == "ollama":
        base = config.base_url("ollama").removesuffix("/v1").rstrip("/")
        try:
            async with httpx.AsyncClient(timeout=4.0) as client:
                r = await client.get(f"{base}/api/tags")
                r.raise_for_status()
                models_raw = r.json().get("models") or []
                entries: list[ModelEntry] = []
                for m in models_raw:
                    name = str(m.get("name") or "").strip()
                    if not name:
                        continue
                    size_gb = (m.get("size") or 0) / (1024**3)
                    meta = f"{size_gb:.1f} GB" if size_gb > 0.1 else ""
                    entries.append(ModelEntry(id=name, label=name, meta=meta))
                if entries:
                    return ModelListResult(v, entries, "live", f"{len(entries)} local models installed in Ollama")
                return _fallback(v, "Ollama is running with no models pulled yet (`ollama pull qwen3-vl:2b`).")
        except Exception:
            return _fallback(v, "Ollama not reachable on 127.0.0.1:11434.")

    # 3. Google Gemini (`v1beta/models`)
    if v in ("gemini", "antigravity-sdk"):
        key = config.api_key("gemini")
        if not key:
            return _fallback(v, "Add GEMINI_API_KEY to fetch your live Gemini models.")
        base = config.base_url("gemini") or "https://generativelanguage.googleapis.com/v1beta"
        try:
            async with httpx.AsyncClient(timeout=8.0) as client:
                r = await client.get(f"{base}/models", params={"key": key, "pageSize": 100})
                r.raise_for_status()
                entries = []
                for m in r.json().get("models") or []:
                    methods = m.get("supportedGenerationMethods") or []
                    if "generateContent" not in methods:
                        continue
                    mid = str(m.get("name") or "").removeprefix("models/")
                    if not mid or "embedding" in mid.lower():
                        continue
                    lbl = str(m.get("displayName") or mid)
                    entries.append(ModelEntry(id=mid, label=lbl))
                if entries:
                    return ModelListResult(v, entries, "live", f"{len(entries)} live Gemini models")
        except Exception as exc:
            return _fallback(v, f"Could not fetch Gemini models: {exc}")
        return _fallback(v)

    # 4. OpenRouter (publicly readable live model catalog, filtered to image-capable models first!)
    if v == "openrouter":
        key = config.api_key("openrouter")
        headers = {"Authorization": f"Bearer {key}"} if key else {}
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                r = await client.get("https://openrouter.ai/api/v1/models", headers=headers)
                r.raise_for_status()
                raw_list = r.json().get("data") or []
                vision: list[ModelEntry] = []
                other: list[ModelEntry] = []
                for m in raw_list:
                    mid = str(m.get("id") or "").strip()
                    if not mid:
                        continue
                    lbl = str(m.get("name") or mid)
                    arch = m.get("architecture") or {}
                    inputs = arch.get("input_modalities") or []
                    modality = str(arch.get("modality") or "")
                    entry = ModelEntry(id=mid, label=lbl, meta="vision" if ("image" in inputs or "image" in modality) else "")
                    if entry.meta == "vision":
                        vision.append(entry)
                    else:
                        other.append(entry)
                combined = (vision + other)[:120]
                if combined:
                    return ModelListResult(v, combined, "live", f"{len(vision)} live vision models from OpenRouter")
        except Exception as exc:
            return _fallback(v, f"Could not reach OpenRouter: {exc}")
        return _fallback(v)

    # 5. Anthropic (`/v1/models`)
    if v == "anthropic":
        key = config.api_key("anthropic")
        if not key:
            return _fallback(v, "Add ANTHROPIC_API_KEY to fetch live Claude models.")
        base = config.base_url("anthropic") or "https://api.anthropic.com/v1"
        try:
            async with httpx.AsyncClient(timeout=8.0) as client:
                r = await client.get(
                    f"{base}/models",
                    headers={"x-api-key": key, "anthropic-version": "2023-06-01"},
                )
                r.raise_for_status()
                entries = [
                    ModelEntry(id=str(m["id"]), label=str(m.get("display_name") or m["id"]))
                    for m in (r.json().get("data") or [])
                    if m.get("id")
                ]
                if entries:
                    return ModelListResult(v, entries, "live", f"{len(entries)} live Anthropic models")
        except Exception as exc:
            return _fallback(v, f"Could not fetch Anthropic models: {exc}")
        return _fallback(v)

    # 6. OpenAI / DeepSeek / LM Studio / vLLM / OpenAI-compatible (`/v1/models`)
    if v in ("openai", "deepseek", "lmstudio", "vllm", "openai-compatible"):
        key = config.api_key(v)
        is_local = v in ("lmstudio", "vllm", "openai-compatible")
        if not is_local and not key:
            return _fallback(v, f"Add API key for {v} to fetch live models.")
        base = config.base_url(v)
        headers = {"Authorization": f"Bearer {key}"} if key else {}
        try:
            async with httpx.AsyncClient(timeout=8.0) as client:
                r = await client.get(f"{base}/models", headers=headers)
                r.raise_for_status()
                raw_models = r.json().get("data") or []
                entries = []
                for m in raw_models:
                    mid = str(m.get("id") or "").strip()
                    if not mid:
                        continue
                    if v == "openai" and any(
                        skip in mid.lower() for skip in ("embedding", "whisper", "tts", "dall-e", "moderation", "babbage", "davinci")
                    ):
                        continue
                    entries.append(ModelEntry(id=mid, label=mid))
                entries.sort(key=lambda e: e.id)
                if entries:
                    return ModelListResult(v, entries[:120], "live", f"{len(entries)} live models from {v}")
        except Exception as exc:
            return _fallback(v, f"Could not fetch {v} models: {exc}")
        return _fallback(v)

    # 7. ChatGPT (Codex CLI)
    if v == "chatgpt":
        exe = find_codex(getattr(config, "codex_bin", ""))
        if not exe:
            return _fallback(v, "Codex CLI not found — install with `npm i -g @openai/codex` and run `codex login`.")
        return _fallback(v, f"Codex CLI detected ({exe}); uses models on your ChatGPT plan.")

    return _fallback(v)
