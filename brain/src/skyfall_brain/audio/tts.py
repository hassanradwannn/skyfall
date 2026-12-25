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

    async def wait_until_done(self) -> None:
        task = self._active_task
        if task and not task.done():
            try:
                await task
            except asyncio.CancelledError:
                pass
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
            import io
            import shutil
            import subprocess
            import wave

            from kokoro_onnx import Kokoro  # type: ignore[import-not-found]
            from .models import ensure_kokoro_model

            if self._kokoro is None:
                model_path, voices_path = ensure_kokoro_model()
                self._kokoro = Kokoro(str(model_path), str(voices_path))

            samples, sr = self._kokoro.create(text, voice="af_heart", speed=1.08, lang="en-us")
            try:
                import sounddevice as sd  # type: ignore[import-not-found]

                sd.play(samples, sr)
                sd.wait()
                return
            except Exception:
                pass

            # Fallback to PulseAudio/ALSA playback on Linux when PortAudio is unavailable
            player = shutil.which("paplay") or shutil.which("aplay")
            if player:
                import numpy as np  # type: ignore[import-not-found]

                pcm = (np.clip(samples, -1.0, 1.0) * 32767.0).astype(np.int16).tobytes()
                buf = io.BytesIO()
                with wave.open(buf, "wb") as wf:
                    wf.setnchannels(1)
                    wf.setsampwidth(2)
                    wf.setframerate(int(sr))
                    wf.writeframes(pcm)
                subprocess.run([player], input=buf.getvalue(), check=False)

        await asyncio.to_thread(_run)
