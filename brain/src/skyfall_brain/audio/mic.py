"""Cross-platform native microphone capture with simple energy VAD.

Allows hands-free voice listening even in webviews that do not implement the
browser Web Speech API (such as WebKit2GTK on Ubuntu/Linux).

Backends (auto-detected in order):
- Linux: `parecord` (PulseAudio/PipeWire, preinstalled on Ubuntu) -> `arecord` (ALSA)
- Cross-platform: `sounddevice` (PortAudio) if installed
"""

from __future__ import annotations

import asyncio
import math
import shutil
import struct
import sys
import time
from typing import Awaitable, Callable

LevelCallback = Callable[[float], Awaitable[None]]

SAMPLE_RATE = 16_000
BYTES_PER_SAMPLE = 2
CHUNK_MS = 80
CHUNK_BYTES = int(SAMPLE_RATE * BYTES_PER_SAMPLE * CHUNK_MS / 1000)


def _pcm_rms(chunk: bytes) -> float:
    count = len(chunk) // 2
    if count <= 0:
        return 0.0
    samples = struct.unpack_from(f"<{count}h", chunk, 0)
    sq = sum(s * s for s in samples) / count
    return min(1.0, math.sqrt(sq) / 14000.0)


def detect_mic_backend() -> str | None:
    """Return the name of the first usable local microphone capture backend."""
    if sys.platform.startswith("linux"):
        if shutil.which("parecord"):
            return "parecord"
        if shutil.which("arecord"):
            return "arecord"
    try:
        import sounddevice  # type: ignore[import-not-found]  # noqa: F401

        return "sounddevice"
    except Exception:
        pass
    if shutil.which("parecord"):
        return "parecord"
    if shutil.which("arecord"):
        return "arecord"
    return None


class MicRecorder:
    """Captures 16 kHz mono PCM16 audio with automatic silence-after-speech stop."""

    def __init__(self) -> None:
        self._stop_event = asyncio.Event()
        self._proc: asyncio.subprocess.Process | None = None
        self.active = False

    def request_stop(self) -> None:
        self._stop_event.set()

    async def record(
        self,
        *,
        on_level: LevelCallback | None = None,
        max_seconds: float = 15.0,
        silence_seconds: float = 1.25,
        no_speech_timeout: float = 8.0,
        speech_threshold: float = 0.022,
        require_speech: bool = True,
    ) -> bytes:
        backend = detect_mic_backend()
        if backend is None:
            raise RuntimeError(
                "No microphone capture tool found (install PulseAudio/ALSA tools or `sounddevice`)."
            )

        self._stop_event.clear()
        self.active = True
        try:
            if backend in ("parecord", "arecord"):
                return await self._record_subprocess(
                    backend,
                    on_level=on_level,
                    max_seconds=max_seconds,
                    silence_seconds=silence_seconds,
                    no_speech_timeout=no_speech_timeout,
                    speech_threshold=speech_threshold,
                    require_speech=require_speech,
                )
            return await self._record_sounddevice(
                on_level=on_level,
                max_seconds=max_seconds,
                silence_seconds=silence_seconds,
                no_speech_timeout=no_speech_timeout,
                speech_threshold=speech_threshold,
                require_speech=require_speech,
            )
        finally:
            self.active = False
            await self._terminate_proc()

    async def _terminate_proc(self) -> None:
        p = self._proc
        self._proc = None
        if p is not None and p.returncode is None:
            try:
                p.terminate()
                async with asyncio.timeout(1.0):
                    await p.wait()
            except Exception:
                try:
                    p.kill()
                except Exception:
                    pass

    async def _record_subprocess(
        self,
        backend: str,
        *,
        on_level: LevelCallback | None,
        max_seconds: float,
        silence_seconds: float,
        no_speech_timeout: float,
        speech_threshold: float,
        require_speech: bool,
    ) -> bytes:
        if backend == "parecord":
            argv = [
                "parecord",
                "--format=s16le",
                f"--rate={SAMPLE_RATE}",
                "--channels=1",
                "--raw",
                "--latency-msec=60",
            ]
        else:
            argv = [
                "arecord",
                "-q",
                "-f",
                "S16_LE",
                "-r",
                str(SAMPLE_RATE),
                "-c",
                "1",
                "-t",
                "raw",
            ]

        self._proc = await asyncio.create_subprocess_exec(
            *argv,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        assert self._proc.stdout is not None

        buf = bytearray()
        started_at = time.monotonic()
        heard_speech = False
        speech_ms = 0.0
        elapsed_audio_ms = 0.0
        calib_samples: list[float] = []
        noise_floor = speech_threshold * 0.5
        last_voice_at = started_at

        while not self._stop_event.is_set():
            now = time.monotonic()
            if now - started_at >= max_seconds:
                break
            if not heard_speech and no_speech_timeout > 0 and (now - started_at >= no_speech_timeout):
                break
            try:
                chunk = await asyncio.wait_for(self._proc.stdout.read(CHUNK_BYTES), timeout=0.25)
            except TimeoutError:
                continue
            if not chunk:
                break
            buf.extend(chunk)
            chunk_ms = (len(chunk) * 1000.0) / (SAMPLE_RATE * BYTES_PER_SAMPLE)
            elapsed_audio_ms += chunk_ms

            rms = _pcm_rms(chunk)
            if on_level is not None:
                await on_level(rms)

            if elapsed_audio_ms <= 160.0 and rms < 0.06:
                calib_samples.append(rms)
                ordered = sorted(calib_samples)
                noise_floor = min(0.06, ordered[len(ordered) // 2])
                continue

            adaptive_thresh = max(speech_threshold, min(0.12, noise_floor * 2.0 + 0.012))
            if rms >= adaptive_thresh:
                speech_ms += chunk_ms
                last_voice_at = now
                if speech_ms >= 120.0:
                    heard_speech = True
            else:
                if not heard_speech:
                    noise_floor = min(0.06, noise_floor * 0.92 + rms * 0.08)
                elif now - last_voice_at >= silence_seconds:
                    break

        if require_speech and not heard_speech:
            return b""
        return bytes(buf)

    async def _record_sounddevice(
        self,
        *,
        on_level: LevelCallback | None,
        max_seconds: float,
        silence_seconds: float,
        no_speech_timeout: float,
        speech_threshold: float,
        require_speech: bool,
    ) -> bytes:
        import sounddevice as sd  # type: ignore[import-not-found]

        loop = asyncio.get_running_loop()
        q: asyncio.Queue[bytes] = asyncio.Queue()

        def _cb(indata: bytes, _frames: int, _t: object, _status: object) -> None:
            loop.call_soon_threadsafe(q.put_nowait, bytes(indata))

        buf = bytearray()
        started_at = time.monotonic()
        heard_speech = False
        speech_ms = 0.0
        elapsed_audio_ms = 0.0
        calib_samples: list[float] = []
        noise_floor = speech_threshold * 0.5
        last_voice_at = started_at

        with sd.RawInputStream(
            samplerate=SAMPLE_RATE,
            channels=1,
            dtype="int16",
            blocksize=int(SAMPLE_RATE * CHUNK_MS / 1000),
            callback=_cb,
        ):
            while not self._stop_event.is_set():
                now = time.monotonic()
                if now - started_at >= max_seconds:
                    break
                if not heard_speech and no_speech_timeout > 0 and (now - started_at >= no_speech_timeout):
                    break
                try:
                    chunk = await asyncio.wait_for(q.get(), timeout=0.25)
                except TimeoutError:
                    continue
                buf.extend(chunk)
                chunk_ms = (len(chunk) * 1000.0) / (SAMPLE_RATE * BYTES_PER_SAMPLE)
                elapsed_audio_ms += chunk_ms
                rms = _pcm_rms(chunk)
                if on_level is not None:
                    await on_level(rms)
                if elapsed_audio_ms <= 160.0 and rms < 0.06:
                    calib_samples.append(rms)
                    ordered = sorted(calib_samples)
                    noise_floor = min(0.06, ordered[len(ordered) // 2])
                    continue
                adaptive_thresh = max(speech_threshold, min(0.12, noise_floor * 2.0 + 0.012))
                if rms >= adaptive_thresh:
                    speech_ms += chunk_ms
                    last_voice_at = now
                    if speech_ms >= 120.0:
                        heard_speech = True
                else:
                    if not heard_speech:
                        noise_floor = min(0.06, noise_floor * 0.92 + rms * 0.08)
                    elif now - last_voice_at >= silence_seconds:
                        break

        if require_speech and not heard_speech:
            return b""
        return bytes(buf)
