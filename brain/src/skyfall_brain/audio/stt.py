"""Low-latency Speech-to-Text (STT) engine: local ONNX Parakeet v3 / Canary / Whisper
plus optional cloud transcription (OpenAI / Deepgram)."""

from __future__ import annotations

import asyncio
import io
import wave
from typing import Any

import httpx


def pcm16_to_wav(pcm: bytes, sample_rate: int = 16_000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm)
    return buf.getvalue()


def _normalize_quiet_pcm16(pcm16: bytes) -> bytes:
    """Gently normalize quiet microphone captures (`peak 0.015..0.35` -> target `0.65`)
    without amplifying dead silence (`peak < 0.015`) or clipping loud speech."""
    if not pcm16 or len(pcm16) < 4:
        return pcm16
    even_len = (len(pcm16) // 2) * 2
    try:
        import numpy as np  # type: ignore[import-not-found]

        arr = np.frombuffer(pcm16[:even_len], dtype=np.int16).astype(np.float32) / 32768.0
        peak = float(np.max(np.abs(arr))) if arr.size else 0.0
        if 0.015 <= peak < 0.35:
            gain = min(8.0, 0.65 / peak)
            arr = np.clip(arr * gain, -1.0, 1.0)
            return (arr * 32767.0).astype(np.int16).tobytes()
        return pcm16
    except Exception:
        import struct

        n = even_len // 2
        samples = struct.unpack_from(f"<{n}h", pcm16, 0)
        peak = max((abs(v) for v in samples), default=0) / 32768.0
        if 0.015 <= peak < 0.35:
            gain = min(8.0, 0.65 / peak)
            scaled = [max(-32768, min(32767, int(round(v * gain)))) for v in samples]
            return struct.pack(f"<{n}h", *scaled)
    return pcm16


class SpeechRecognizer:
    """Routes push-to-talk PCM16 audio to local ONNX (`parakeet:v3` / `whisper:small`)
    or cloud STT (`openai:gpt-4o-mini-transcribe` / `whisper-local`)."""

    def __init__(self, spec: str = "parakeet:v3", *, api_key: str | None = None, language: str = "") -> None:
        self.spec = spec
        self.api_key = api_key
        self.language = language
        self._onnx_model: Any = None

    def _load_onnx(self) -> Any:
        if self._onnx_model is not None:
            return self._onnx_model
        import onnx_asr  # type: ignore[import-not-found]
        from .models import ensure_stt_model, stt_model_name

        name = stt_model_name(self.spec)
        local_dir = ensure_stt_model(self.spec)
        try:
            self._onnx_model = onnx_asr.load_model(name, path=local_dir, quantization="int8")
        except Exception:
            self._onnx_model = onnx_asr.load_model(name, path=local_dir)
        return self._onnx_model

    async def prewarm(self) -> bool:
        """Preload local ONNX STT model asynchronously on startup so the first voice turn
        transcribes in ~200ms instead of stalling ~1.8s on cold ONNX initialization."""
        if not self.spec.startswith(("parakeet:", "canary:", "whisper:")):
            return False
        try:
            await asyncio.to_thread(self._load_onnx)
            return True
        except Exception:
            return False

    async def transcribe(self, pcm16: bytes, sample_rate: int = 16_000) -> str:
        if not pcm16:
            return ""
        if self.spec.startswith(("parakeet:", "canary:", "whisper:")):
            return await self._transcribe_onnx(pcm16, sample_rate)
        if self.spec == "whisper-local":
            return await self._transcribe_http("http://127.0.0.1:8178/v1/audio/transcriptions", pcm16, sample_rate, None)
        if self.spec.startswith("openai:"):
            model = self.spec.split(":", 1)[1] or "gpt-4o-mini-transcribe"
            return await self._transcribe_http(
                "https://api.openai.com/v1/audio/transcriptions",
                pcm16,
                sample_rate,
                self.api_key,
                model=model,
            )
        return ""

    async def _transcribe_onnx(self, pcm16: bytes, sample_rate: int) -> str:
        def _run() -> str:
            import numpy as np  # type: ignore[import-not-found]

            model = self._load_onnx()
            audio = np.frombuffer(pcm16[: (len(pcm16) // 2) * 2], dtype=np.int16).astype(np.float32) / 32768.0
            peak = float(np.max(np.abs(audio))) if audio.size else 0.0
            if 0.015 <= peak < 0.35:
                gain = min(8.0, 0.65 / peak)
                audio = np.clip(audio * gain, -1.0, 1.0)
            res = model.recognize(audio, sample_rate=sample_rate)
            return str(res).strip()

        return await asyncio.to_thread(_run)

    async def _transcribe_http(
        self,
        url: str,
        pcm16: bytes,
        sample_rate: int,
        api_key: str | None,
        model: str = "whisper-1",
    ) -> str:
        wav_bytes = pcm16_to_wav(_normalize_quiet_pcm16(pcm16), sample_rate)
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        data = {"model": model}
        if self.language:
            data["language"] = self.language
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.post(
                url,
                headers=headers,
                data=data,
                files={"file": ("clip.wav", wav_bytes, "audio/wav")},
            )
            resp.raise_for_status()
            return str(resp.json().get("text") or "").strip()
