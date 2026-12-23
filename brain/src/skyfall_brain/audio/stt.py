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

        model_map = {
            "parakeet:v3": "nemo-parakeet-tdt-0.6b-v3",
            "canary:180m-flash": "nemo-canary-180m-flash",
            "whisper:small": "whisper-small",
            "whisper:turbo": "whisper-large-v3-turbo",
        }
        name = model_map.get(self.spec, "nemo-parakeet-tdt-0.6b-v3")
        self._onnx_model = onnx_asr.load_model(name)
        return self._onnx_model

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
            audio = np.frombuffer(pcm16, dtype=np.int16).astype(np.float32) / 32768.0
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
        wav_bytes = pcm16_to_wav(pcm16, sample_rate)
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
