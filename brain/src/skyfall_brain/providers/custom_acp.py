"""User-configured ACP agent over stdio."""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

from .antigravity import ACPClient, AntigravityProvider
from .base import ProviderError


class CustomACPProvider(AntigravityProvider):
    def __init__(self, model: str, command: list[str]) -> None:
        super().__init__(model or "default")
        self.name = f"acp:{self.raw_model}"
        self.command = command

    def _build_argv(self) -> list[str]:
        if (
            not isinstance(self.command, list) or not self.command
            or not all(isinstance(arg, str) and "\0" not in arg for arg in self.command)
            or not self.command[0].strip()
        ):
            raise ProviderError("Set a command for Custom ACP in Skyfall's provider settings.")
        executable = shutil.which(str(Path(self.command[0]).expanduser()))
        if not executable:
            raise ProviderError("The executable configured for Custom ACP was not found.")
        if Path(executable).suffix.lower() in (".cmd", ".bat"):
            raise ProviderError("Use the agent's executable or its interpreter with the script path for Custom ACP.")
        return [str(Path(executable).resolve()), *self.command[1:]]

    async def _apply_session_preferences(
        self, client: ACPClient, session_id: str, sess_result: Any,
    ) -> None:
        if self.raw_model == "default" or not isinstance(sess_result, dict):
            return
        for option in sess_result.get("configOptions") or []:
            if option.get("category") == "model" and option.get("id"):
                await client.request("session/set_config_option", {
                    "sessionId": session_id, "configId": option["id"], "value": self.raw_model,
                }, timeout=5.0)
                return
        await client.request("session/set_model", {
            "sessionId": session_id, "modelId": self.raw_model,
        }, timeout=5.0)
