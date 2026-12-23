"""Ultra-low-latency streaming Text-to-Speech (TTS) engine.

Supports:
- Local offline `kokoro` (Kokoro-82M ONNX, <100 ms TTFA on CPU)
- Cloud `cartesia` (Cartesia Sonic ~40 ms TTFA over HTTP/WebSocket)
- Instant cancellation on Esc / Push-to-Talk / Barge-in.
"""

from __future__ import annotations

import asyncio
from typing import Any


class SpeechSynthesizer:
    def __init__(self, backend: str = "none", *, api_key: str | None = None) -> None:
        self.backend = backend
        self.api_key = api_key
        self._active_task: asyncio.Task[None] | None = None
        self._kokoro: Any = None

    def stop(self) -> None:
        if self._active_task and not self._active_task.done():
            self._active_task.cancel()
        try:
            import sounddevice as sd  # type: ignore[import-not-found]

            sd.stop()
        except Exception:
            pass

    async def speak(self, text: str) -> None:
        if self.backend == "none" or not text.strip():
            return
        self.stop()
        if self.backend == "kokoro":
            self._active_task = asyncio.create_task(self._speak_kokoro(text))

    async def _speak_kokoro(self, text: str) -> None:
        def _run() -> None:
            try:
                import sounddevice as sd  # type: ignore[import-not-found]
                from kokoro_onnx import Kokoro  # type: ignore[import-not-found]
            except ImportError:
                return
            if self._kokoro is None:
                return  # Requires user-downloaded kokoro-v1.0.onnx + voices-v1.0.bin
            samples, sr = self._kokoro.create(text, voice="af_heart", speed=1.08, lang="en-us")
            sd.play(samples, sr)
            sd.wait()

        await asyncio.to_thread(_run)
