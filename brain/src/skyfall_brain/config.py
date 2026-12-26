"""Skyfall brain configuration: env vars, ~/.config/skyfall/config.toml, and key lookup."""

from __future__ import annotations

import os
import platform
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .types import ExecutionMode

ENV_KEYS: dict[str, str] = {
    "openai": "OPENAI_API_KEY",
    "openai-realtime": "OPENAI_API_KEY",
    "anthropic": "ANTHROPIC_API_KEY",
    "gemini": "GEMINI_API_KEY",
    "gemini-live": "GEMINI_API_KEY",
    "gemini-computer-use": "GEMINI_API_KEY",
    "antigravity-sdk": "GEMINI_API_KEY",
    "openrouter": "OPENROUTER_API_KEY",
    "deepseek": "DEEPSEEK_API_KEY",
    "vercel": "AI_GATEWAY_API_KEY",
    "cartesia": "CARTESIA_API_KEY",
    "deepgram": "DEEPGRAM_API_KEY",
}

DEFAULT_BASE_URLS: dict[str, str] = {
    "openai": "https://api.openai.com/v1",
    "anthropic": "https://api.anthropic.com/v1",
    "gemini": "https://generativelanguage.googleapis.com/v1beta",
    "openrouter": "https://openrouter.ai/api/v1",
    "deepseek": "https://api.deepseek.com/v1",
    "vercel": "https://ai-gateway.vercel.sh/v1",
    "ollama": "http://127.0.0.1:11434/v1",
    "lmstudio": "http://127.0.0.1:1234/v1",
    "vllm": "http://127.0.0.1:8000/v1",
    "openai-compatible": "http://127.0.0.1:8080/v1",
}


def default_config_path() -> Path:
    if os.name == "nt":
        base = Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming"))
        return base / "Skyfall" / "config.toml"
    xdg = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    return xdg / "skyfall" / "config.toml"


def detect_platform() -> str:
    sys_name = platform.system().lower()
    if sys_name == "darwin":
        return "macos"
    if sys_name == "windows":
        return "windows"
    return "linux"


@dataclass
class Config:
    provider: str = "antigravity:hydrogen"
    live_provider: str = "gemini-live:gemini-4-live"
    decider: str = "local"
    mode: ExecutionMode = ExecutionMode.DRIVE
    ask_before_foreground: bool = False
    stt: str = "parakeet:v3"
    stt_language: str = ""
    mic_device: str = "auto"
    tts: str = "kokoro"          # "kokoro" | "cartesia" | "none"
    speak_replies: bool = False  # Text bubbles always shown; voice replies opt-in
    listen_for_steers: bool = False  # Off by default; press listen shortcut while working to steer by voice
    mcp_http_enabled: bool = False  # Off by default; loopback-only (127.0.0.1) Streamable HTTP MCP server
    mcp_http_port: int = 8767       # 8765 = Brain WS, 8766 = Desktop single-instance guard, 8767 = Local MCP HTTP
    mcp_token: str = ""
    cursor_pace: str = "balanced"  # "deliberate" | "balanced" | "fastest"
    host: str = "127.0.0.1"
    port: int = 8765
    platform: str = field(default_factory=detect_platform)
    agy_bin: str = ""
    codex_bin: str = ""
    acp_command: list[str] = field(default_factory=list)
    cua_driver_bin: str = ""
    cua_socket: str = ""
    effort: str = "low"
    base_urls: dict[str, str] = field(default_factory=dict)
    key_env_overrides: dict[str, str] = field(default_factory=dict)
    extra_keys: dict[str, str] = field(default_factory=dict)

    @classmethod
    def load(cls, path: Path | None = None) -> Config:
        cfg = cls()
        p = path or default_config_path()
        if p.is_file():
            try:
                raw: dict[str, Any] = tomllib.loads(p.read_text(encoding="utf-8"))
            except Exception:
                raw = {}
            for k in (
                "provider",
                "live_provider",
                "decider",
                "ask_before_foreground",
                "stt",
                "stt_language",
                "mic_device",
                "tts",
                "speak_replies",
                "listen_for_steers",
                "mcp_http_enabled",
                "mcp_http_port",
                "mcp_token",
                "cursor_pace",
                "host",
                "port",
                "agy_bin",
                "codex_bin",
                "acp_command",
                "cua_driver_bin",
                "cua_socket",
                "effort",
            ):
                if k in raw:
                    setattr(cfg, k, raw[k])
            if "mode" in raw:
                try:
                    cfg.mode = ExecutionMode(raw["mode"])
                except ValueError:
                    pass
            if isinstance(raw.get("base_urls"), dict):
                cfg.base_urls.update({str(k): str(v) for k, v in raw["base_urls"].items()})
        # Env overrides
        if env_p := os.environ.get("SKYFALL_PROVIDER"):
            cfg.provider = env_p
        if env_agy := os.environ.get("SKYFALL_AGY_BIN"):
            cfg.agy_bin = env_agy
        if env_cua := os.environ.get("SKYFALL_CUA_DRIVER_BIN"):
            cfg.cua_driver_bin = env_cua
        if env_sock := os.environ.get("SKYFALL_CUA_SOCKET"):
            cfg.cua_socket = env_sock
        return cfg

    def api_key(self, vendor: str) -> str | None:
        v = vendor.lower()
        if v in self.extra_keys and self.extra_keys[v]:
            return self.extra_keys[v]
        env_name = self.key_env_overrides.get(v) or ENV_KEYS.get(v)
        if not env_name:
            return None
        val = os.environ.get(env_name, "").strip()
        return val or None

    def base_url(self, vendor: str) -> str:
        v = vendor.lower()
        if v in self.base_urls and self.base_urls[v]:
            return self.base_urls[v].rstrip("/")
        env_var = f"SKYFALL_{v.upper().replace('-', '_')}_BASE_URL"
        if env_val := os.environ.get(env_var, "").strip():
            return env_val.rstrip("/")
        return DEFAULT_BASE_URLS.get(v, "").rstrip("/")
