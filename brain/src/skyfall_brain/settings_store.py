"""User settings store & persistence (`~/.config/skyfall/config.toml`)."""

from __future__ import annotations

import json
import secrets
from pathlib import Path
from typing import Any

from .config import Config, default_config_path


def settings_json_path() -> Path:
    return default_config_path().with_name("settings.json")


def load_ui_settings(cfg: Config) -> dict[str, Any]:
    defaults: dict[str, Any] = {
        "onboarded": False,
        "provider": cfg.provider,
        "acp_command": cfg.acp_command,
        "effort": cfg.effort,
        "mode": cfg.mode.value,
        "cursor_pace": cfg.cursor_pace,
        "bubble_duration": "balanced",
        "speak_replies": cfg.speak_replies,
        "listen_for_steers": cfg.listen_for_steers,
        "mcp_http_enabled": cfg.mcp_http_enabled,
        "mcp_http_port": cfg.mcp_http_port,
        "mcp_token": cfg.mcp_token,
        "stt": cfg.stt,
        "stt_language": cfg.stt_language,
        "mic_device": cfg.mic_device,
        "tts": cfg.tts,
        "ask_before_foreground": False,
        "always_show_bubbles": True,
        "auto_check_updates": True,
        "start_on_login": False,
        "shortcuts": {
            "toggle_bar": "Control+Space",
            "toggle_listen": "Control+Shift+L",
            "emergency_stop": "Control+Shift+X",
            "toggle_guide": "Control+Shift+G",
            "toggle_mode": "Control+Shift+M",
        },
        "api_keys": {},
    }
    p = settings_json_path()
    if p.is_file():
        try:
            saved = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(saved, dict):
                saved_sc = saved.get("shortcuts")
                defaults.update(saved)
                if isinstance(saved_sc, dict):
                    merged_sc = {
                        "toggle_bar": "Control+Space",
                        "toggle_listen": "Control+Shift+L",
                        "emergency_stop": "Control+Shift+X",
                        "toggle_guide": "Control+Shift+G",
                        "toggle_mode": "Control+Shift+M",
                    }
                    merged_sc.update({str(k): str(v) for k, v in saved_sc.items()})
                    # Control+Shift+Escape is reserved by Windows Task Manager and blocks RegisterHotKey
                    if cfg.platform == "windows" and merged_sc.get("emergency_stop") == "Control+Shift+Escape":
                        merged_sc["emergency_stop"] = "Control+Shift+X"
                    defaults["shortcuts"] = merged_sc
        except Exception:
            pass
    # Reserve port (Brain WS, 8765) and port+1 (Desktop single-instance guard, 8766)
    reserved_ports = {cfg.port, cfg.port + 1}
    try:
        mcp_p = int(defaults.get("mcp_http_port") or (cfg.port + 2))
    except (TypeError, ValueError):
        mcp_p = cfg.port + 2
    if mcp_p in reserved_ports or not (1024 <= mcp_p <= 65535):
        defaults["mcp_http_port"] = cfg.port + 2
    return defaults


def save_ui_settings(patch: dict[str, Any], cfg: Config) -> dict[str, Any]:
    current = load_ui_settings(cfg)
    for k, v in patch.items():
        if k == "api_keys" and isinstance(v, dict):
            existing = dict(current.get("api_keys") or {})
            for vendor, key_val in v.items():
                if isinstance(key_val, str) and key_val.strip():
                    existing[vendor] = key_val.strip()
                    cfg.extra_keys[vendor] = key_val.strip()
            current["api_keys"] = existing
        elif k == "shortcuts" and isinstance(v, dict):
            sc = dict(current.get("shortcuts") or {})
            sc.update({str(sk): str(sv) for sk, sv in v.items()})
            current["shortcuts"] = sc
        elif k == "acp_command":
            if isinstance(v, list) and all(isinstance(arg, str) and "\0" not in arg for arg in v):
                current[k] = v
        elif k == "regenerate_mcp_token":
            if bool(v):
                current["mcp_token"] = secrets.token_urlsafe(24)
        elif k == "bubble_duration":
            if isinstance(v, str) and v.strip().lower() in ("brief", "balanced", "extended"):
                current["bubble_duration"] = v.strip().lower()
        elif k == "mcp_http_port":
            try:
                pnum = int(v)
                if 1024 <= pnum <= 65535 and pnum not in (cfg.port, cfg.port + 1):
                    current["mcp_http_port"] = pnum
            except (TypeError, ValueError):
                pass
        else:
            current[k] = v

    if int(current.get("mcp_http_port") or (cfg.port + 2)) in (cfg.port, cfg.port + 1):
        current["mcp_http_port"] = cfg.port + 2
    if bool(current.get("mcp_http_enabled")) and not str(current.get("mcp_token") or "").strip():
        current["mcp_token"] = secrets.token_urlsafe(24)

    # Apply live to runtime Config
    if isinstance(current.get("provider"), str):
        cfg.provider = current["provider"]
    if isinstance(current.get("acp_command"), list):
        cfg.acp_command = current["acp_command"]
    if isinstance(current.get("effort"), str) and current["effort"] in ("low", "medium", "high", "max"):
        cfg.effort = current["effort"]
    if isinstance(current.get("cursor_pace"), str):
        cfg.cursor_pace = current["cursor_pace"]
    if isinstance(current.get("ask_before_foreground"), bool):
        cfg.ask_before_foreground = current["ask_before_foreground"]
    if isinstance(current.get("speak_replies"), bool):
        cfg.speak_replies = current["speak_replies"]
    if isinstance(current.get("listen_for_steers"), bool):
        cfg.listen_for_steers = current["listen_for_steers"]
    if isinstance(current.get("mcp_http_enabled"), bool):
        cfg.mcp_http_enabled = current["mcp_http_enabled"]
    if isinstance(current.get("mcp_http_port"), int):
        cfg.mcp_http_port = current["mcp_http_port"]
    if isinstance(current.get("mcp_token"), str):
        cfg.mcp_token = current["mcp_token"]
    if isinstance(current.get("stt"), str):
        cfg.stt = current["stt"]
    if isinstance(current.get("stt_language"), str):
        cfg.stt_language = current["stt_language"]
    if isinstance(current.get("mic_device"), str):
        cfg.mic_device = current["mic_device"]
    if isinstance(current.get("tts"), str):
        cfg.tts = current["tts"]

    p = settings_json_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(current, indent=2), encoding="utf-8")
    return current


def redact_settings_for_ui(settings: dict[str, Any]) -> dict[str, Any]:
    """Never echo raw API keys back over WebSocket; send booleans indicating presence."""
    out = dict(settings)
    keys = settings.get("api_keys") or {}
    out["api_keys_set"] = {k: bool(v) for k, v in keys.items()} if isinstance(keys, dict) else {}
    out.pop("api_keys", None)
    return out
