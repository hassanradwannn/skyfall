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
import os
import shutil
import struct
import subprocess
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


def _pcm_peak(chunk: bytes) -> int:
    count = len(chunk) // 2
    if count <= 0:
        return 0
    samples = struct.unpack_from(f"<{count}h", chunk, 0)
    return max((abs(s) for s in samples), default=0)


def _resample_pcm16(pcm: bytes, src_rate: int, dst_rate: int = SAMPLE_RATE) -> bytes:
    """Fast mono int16 linear resampler from device native rate (e.g. 44.1/48 kHz) to 16 kHz."""
    if not pcm or src_rate <= 0 or src_rate == dst_rate:
        return pcm
    n_in = len(pcm) // 2
    if n_in <= 1:
        return pcm
    n_out = max(1, int(round(n_in * dst_rate / src_rate)))
    try:
        import numpy as np  # type: ignore[import-not-found]

        arr = np.frombuffer(pcm[: n_in * 2], dtype=np.int16).astype(np.float32)
        xp = np.linspace(0.0, float(n_in - 1), n_in, dtype=np.float32)
        x = np.linspace(0.0, float(n_in - 1), n_out, dtype=np.float32)
        out = np.clip(np.interp(x, xp, arr), -32768.0, 32767.0).astype(np.int16)
        return out.tobytes()
    except Exception:
        samples = struct.unpack_from(f"<{n_in}h", pcm, 0)
        scale = (n_in - 1) / max(1, n_out - 1)
        out_samples = []
        for i in range(n_out):
            pos = i * scale
            lo = int(pos)
            hi = min(n_in - 1, lo + 1)
            frac = pos - lo
            val = int(round(samples[lo] * (1.0 - frac) + samples[hi] * frac))
            out_samples.append(max(-32768, min(32767, val)))
        return struct.pack(f"<{len(out_samples)}h", *out_samples)


def _probe_sd_device_sync(sd: object, device_idx: int | None, sample_rate: int, duration_s: float = 0.28) -> tuple[int, int]:
    """Capture a brief snippet on `device_idx` at `sample_rate`; return `(bytes_captured, peak)`."""
    chunks: list[bytes] = []

    def _cb(indata: bytes, _frames: int, _t: object, _status: object) -> None:
        chunks.append(bytes(indata))

    try:
        with sd.RawInputStream(  # type: ignore[attr-defined]
            device=device_idx,
            samplerate=sample_rate,
            channels=1,
            dtype="int16",
            blocksize=0,
            callback=_cb,
        ):
            time.sleep(duration_s)
        raw = b"".join(chunks)
        return len(raw), _pcm_peak(raw)
    except Exception:
        return 0, 0


def _pick_sounddevice_input_sync(sd: object) -> tuple[int | None, int]:
    """Select a working input device + native sample rate.

    Fixes two common Windows/macOS issues:
    1. USB/WASAPI microphones that reject 16 kHz (PaErrorCode -9997) or return 0 bytes
       at 16 kHz work cleanly when opened at their native `default_samplerate` (44.1/48 kHz)
       and resampled down to 16 kHz.
    2. On Windows, the MME default input device is sometimes an unplugged 3.5mm jack
       producing digital zeros (peak <= 2) while the user's real USB/monitor mic is live;
       if the default input is dead silent, automatically fail over to the live input device.
    """
    try:
        devices = sd.query_devices()  # type: ignore[attr-defined]
        default_in = sd.default.device[0] if isinstance(sd.default.device, (list, tuple)) else sd.default.device  # type: ignore[attr-defined]
    except Exception:
        return None, SAMPLE_RATE

    candidates: list[tuple[int, int]] = []
    seen_ids: set[int] = set()

    def _add(idx: int) -> None:
        if idx is None or idx < 0 or idx >= len(devices) or idx in seen_ids:
            return
        d = devices[idx]
        if int(d.get("max_input_channels") or 0) <= 0:
            return
        seen_ids.add(idx)
        sr = int(round(float(d.get("default_samplerate") or SAMPLE_RATE)))
        candidates.append((idx, sr if sr >= 8000 else SAMPLE_RATE))

    if isinstance(default_in, int) and default_in >= 0:
        _add(default_in)

    # Prefer WASAPI / CoreAudio / MME non-mapper devices next
    try:
        hostapis = sd.query_hostapis()  # type: ignore[attr-defined]
    except Exception:
        hostapis = []

    def _dev_priority(idx: int, d: dict) -> tuple[int, int]:
        name = str(d.get("name") or "").lower()
        host_name = ""
        hi = int(d.get("hostapi") or 0)
        if 0 <= hi < len(hostapis):
            host_name = str(hostapis[hi].get("name") or "").lower()
        is_mapper = "sound mapper" in name or "primary sound capture" in name
        host_rank = 0 if "wasapi" in host_name or "core audio" in host_name else (1 if "mme" in host_name else 2)
        return (1 if is_mapper else 0, host_rank)

    ranked_others = sorted(
        [(i, d) for i, d in enumerate(devices) if int(d.get("max_input_channels") or 0) > 0 and i not in seen_ids],
        key=lambda item: _dev_priority(item[0], item[1]),
    )
    for i, _d in ranked_others:
        _add(i)

    if not candidates:
        return None, SAMPLE_RATE

    # Probe default device first at native rate
    first_idx, first_sr = candidates[0]
    n_bytes, peak = _probe_sd_device_sync(sd, first_idx, first_sr, duration_s=0.28)
    if n_bytes > 0 and peak >= 3:
        return first_idx, first_sr

    # Default input returned 0 bytes or dead digital silence (e.g. unplugged jack on Windows):
    # scan alternate input devices and pick the strongest live signal.
    best_working: tuple[int, int, int] | None = (first_idx, first_sr, peak) if n_bytes > 0 else None
    for idx, sr in candidates[1:]:
        nb, pk = _probe_sd_device_sync(sd, idx, sr, duration_s=0.28)
        if nb <= 0:
            continue
        if pk >= 4:
            return idx, sr
        if best_working is None or pk > best_working[2]:
            best_working = (idx, sr, pk)

    if best_working is not None:
        return best_working[0], best_working[1]
    return first_idx, first_sr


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


def _list_sounddevice_inputs_sync(sd: object, max_devices: int = 3) -> list[tuple[int, int]]:
    """Return up to `max_devices` distinct physical input devices `(device_idx, native_rate)`,
    with the OS default input first and WASAPI / Core Audio preferred over MME duplicates."""
    try:
        devices = sd.query_devices()  # type: ignore[attr-defined]
        default_in = sd.default.device[0] if isinstance(sd.default.device, (list, tuple)) else sd.default.device  # type: ignore[attr-defined]
    except Exception:
        return []
    try:
        hostapis = sd.query_hostapis()  # type: ignore[attr-defined]
    except Exception:
        hostapis = []

    def _host_rank(d: dict) -> int:
        hi = int(d.get("hostapi") or 0)
        hname = str(hostapis[hi].get("name") or "").lower() if 0 <= hi < len(hostapis) else ""
        if "wasapi" in hname or "core audio" in hname:
            return 0
        if "mme" in hname:
            return 1
        if "directsound" in hname:
            return 2
        return 3

    def _norm_key(name: str) -> str:
        # MME truncates Windows device names to 31 chars; compare normalized 24-char prefix
        cleaned = " ".join(name.lower().split())
        return cleaned[:24]

    default_key = ""
    if isinstance(default_in, int) and 0 <= default_in < len(devices):
        default_key = _norm_key(str(devices[default_in].get("name") or ""))

    # Pick the highest-ranked host API entry for each unique physical input device
    best_by_key: dict[str, tuple[int, int, int]] = {}
    for idx, d in enumerate(devices):
        if int(d.get("max_input_channels") or 0) <= 0:
            continue
        raw_name = str(d.get("name") or "")
        low = raw_name.lower()
        if "sound mapper" in low or "primary sound capture" in low or "stereo mix" in low:
            continue
        hr = _host_rank(d)
        if hr >= 3:
            # Skip WDM-KS raw kernel streams that frequently error with PaErrorCode -9985
            continue
        sr = int(round(float(d.get("default_samplerate") or SAMPLE_RATE)))
        sr = sr if sr >= 8000 else SAMPLE_RATE
        key = _norm_key(raw_name)
        prev = best_by_key.get(key)
        if prev is None or hr < prev[0]:
            best_by_key[key] = (hr, idx, sr)

    if not best_by_key:
        if isinstance(default_in, int) and 0 <= default_in < len(devices):
            sr = int(round(float(devices[default_in].get("default_samplerate") or SAMPLE_RATE)))
            return [(default_in, sr if sr >= 8000 else SAMPLE_RATE)]
        return []

    ordered = sorted(
        best_by_key.items(),
        key=lambda kv: (0 if kv[0] == default_key else 1, kv[1][0], kv[1][1]),
    )
    return [(idx, sr) for _k, (_hr, idx, sr) in ordered[:max_devices]]


def list_audio_inputs() -> list[dict[str, str]]:
    """Enumerate available input microphones across Windows, Linux (PulseAudio/ALSA), and macOS.

    Returns stable IDs (`auto`, `pa:<source>`, `alsa:<dev>`, `sd:<device_name>`) so the user
    can explicitly choose a microphone in Settings -> Voice without breaking when USB indices shift.
    """
    out: list[dict[str, str]] = [
        {
            "id": "auto",
            "label": "Auto (Recommended)",
            "detail": "Automatically uses your best live microphone",
        }
    ]
    backend = detect_mic_backend()

    if backend == "parecord" and shutil.which("pactl"):
        try:
            res = subprocess.run(
                ["pactl", "list", "sources"],
                capture_output=True,
                text=True,
                timeout=3.0,
                check=False,
            )
            cur_name = ""
            cur_desc = ""
            cur_state = ""

            def _flush() -> None:
                if not cur_name or cur_name.endswith(".monitor"):
                    return
                label = cur_desc or cur_name
                out.append(
                    {
                        "id": f"pa:{cur_name}",
                        "label": label,
                        "detail": cur_name if cur_desc and cur_desc != cur_name else (cur_state.lower() or "PulseAudio"),
                    }
                )

            for raw_line in (res.stdout or "").splitlines():
                line = raw_line.strip()
                if line.startswith("Source #"):
                    _flush()
                    cur_name = cur_desc = cur_state = ""
                elif line.startswith("Name:"):
                    cur_name = line.split(":", 1)[1].strip()
                elif line.startswith("Description:"):
                    cur_desc = line.split(":", 1)[1].strip()
                elif line.startswith("State:"):
                    cur_state = line.split(":", 1)[1].strip()
            _flush()
            if len(out) > 1:
                return out
        except Exception:
            pass

    if backend == "arecord" and shutil.which("arecord"):
        try:
            res = subprocess.run(
                ["arecord", "-l"],
                capture_output=True,
                text=True,
                timeout=3.0,
                check=False,
            )
            import re

            for line in (res.stdout or "").splitlines():
                m = re.match(r"card\s+(\d+):\s*[^[]+\[([^\]]+)\],\s*device\s+(\d+):\s*([^[]+)", line)
                if m:
                    card, card_name, dev, dev_name = m.groups()
                    out.append(
                        {
                            "id": f"alsa:plughw:{card},{dev}",
                            "label": f"{card_name.strip()} — {dev_name.strip()}",
                            "detail": f"ALSA plughw:{card},{dev}",
                        }
                    )
            if len(out) > 1:
                return out
        except Exception:
            pass

    try:
        import sounddevice as sd  # type: ignore[import-not-found]

        devices = sd.query_devices()
        try:
            hostapis = sd.query_hostapis()
        except Exception:
            hostapis = []
        picked = _list_sounddevice_inputs_sync(sd, max_devices=12)
        seen_ids: set[str] = set()
        for idx, sr in picked:
            if not (0 <= idx < len(devices)):
                continue
            d = devices[idx]
            name = str(d.get("name") or f"Microphone {idx}").strip()
            dev_id = f"sd:{name}"
            if dev_id in seen_ids:
                continue
            seen_ids.add(dev_id)
            hi = int(d.get("hostapi") or 0)
            hname = str(hostapis[hi].get("name") or "") if 0 <= hi < len(hostapis) else ""
            khz = f"{sr / 1000:.1f} kHz".replace(".0 kHz", " kHz")
            detail = f"{hname} · {khz}" if hname else khz
            out.append({"id": dev_id, "label": name, "detail": detail})
    except Exception:
        pass

    return out


def _resolve_preferred_sd_device_sync(sd: object, preferred: str) -> tuple[int, int] | None:
    """Resolve a saved `sd:<device_name>` preference to `(device_idx, native_rate)`."""
    if not preferred or preferred == "auto":
        return None
    target = preferred.removeprefix("sd:").strip().lower()
    if not target:
        return None
    try:
        devices = sd.query_devices()  # type: ignore[attr-defined]
    except Exception:
        return None
    picked = _list_sounddevice_inputs_sync(sd, max_devices=20)
    # Exact match first among deduplicated best-hostAPI inputs
    for idx, sr in picked:
        if 0 <= idx < len(devices) and str(devices[idx].get("name") or "").strip().lower() == target:
            return idx, sr
    # Prefix / substring match (handles MME 31-char truncation vs WASAPI full name)
    for idx, sr in picked:
        if 0 <= idx < len(devices):
            nm = str(devices[idx].get("name") or "").strip().lower()
            if nm.startswith(target[:24]) or target.startswith(nm[:24]):
                return idx, sr
    return None


class MicRecorder:
    """Captures 16 kHz mono PCM16 audio with automatic silence-after-speech stop."""

    def __init__(self, *, preferred_device: str = "auto") -> None:
        self._stop_event = asyncio.Event()
        self._proc: asyncio.subprocess.Process | None = None
        self.active = False
        self.preferred_device: str = (preferred_device or "auto").strip() or "auto"
        self._sd_device: tuple[int | None, int] | None = None
        self._sd_device_proven = False

    def set_preferred_device(self, device: str) -> None:
        cleaned = (device or "auto").strip() or "auto"
        if cleaned != self.preferred_device:
            self.preferred_device = cleaned
            self._sd_device = None
            self._sd_device_proven = False

    @property
    def backend(self) -> str | None:
        return detect_mic_backend()

    def request_stop(self) -> None:
        self._stop_event.set()

    async def record(
        self,
        *,
        on_level: LevelCallback | None = None,
        max_seconds: float = 15.0,
        silence_seconds: float = 1.15,
        no_speech_timeout: float = 8.0,
        speech_threshold: float = 0.014,
        min_speech_ms: float = 140.0,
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
                    min_speech_ms=min_speech_ms,
                    require_speech=require_speech,
                )
            return await self._record_sounddevice(
                on_level=on_level,
                max_seconds=max_seconds,
                silence_seconds=silence_seconds,
                no_speech_timeout=no_speech_timeout,
                speech_threshold=speech_threshold,
                min_speech_ms=min_speech_ms,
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
        min_speech_ms: float,
        require_speech: bool,
    ) -> bytes:
        pref = (self.preferred_device or "auto").strip()
        if backend == "parecord":
            argv = [
                "parecord",
                "--format=s16le",
                f"--rate={SAMPLE_RATE}",
                "--channels=1",
                "--raw",
                "--latency-msec=60",
            ]
            if pref.startswith("pa:") and len(pref) > 3:
                argv.append(f"--device={pref[3:]}")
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
            if pref.startswith("alsa:") and len(pref) > 5:
                argv[1:1] = ["-D", pref[5:]]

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
        noise_floor = speech_threshold * 0.45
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

            adaptive_thresh = max(speech_threshold, min(0.12, noise_floor * 2.2 + 0.008))
            if rms >= adaptive_thresh:
                speech_ms += chunk_ms
                last_voice_at = now
                if speech_ms >= min_speech_ms:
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
        min_speech_ms: float,
        require_speech: bool,
    ) -> bytes:
        import contextlib
        import sounddevice as sd  # type: ignore[import-not-found]

        # 1. Explicit user-selected microphone (`sd:<name>`) takes absolute priority.
        # 2. Otherwise, if we already locked onto a proven live mic on an earlier turn, open only that;
        # 3. Otherwise listen across up to 3 distinct physical input mics simultaneously so an unplugged
        #    OS default jack never silences a live USB/monitor/headset mic (even noise-gated ones!).
        explicit_pref = self.preferred_device if self.preferred_device not in ("", "auto") else ""
        explicit_resolved: tuple[int, int] | None = None
        if explicit_pref:
            explicit_resolved = await asyncio.to_thread(_resolve_preferred_sd_device_sync, sd, explicit_pref)

        if explicit_resolved is not None:
            targets: list[tuple[int | None, int]] = [explicit_resolved]
        elif self._sd_device is not None and self._sd_device_proven:
            targets = [self._sd_device]
        else:
            found = await asyncio.to_thread(_list_sounddevice_inputs_sync, sd, 3)
            if found:
                targets = [(idx, sr) for idx, sr in found]
            else:
                picked = await asyncio.to_thread(_pick_sounddevice_input_sync, sd)
                targets = [picked]

        loop = asyncio.get_running_loop()
        q: asyncio.Queue[tuple[int, bytes]] = asyncio.Queue()

        def _make_cb(sid: int):
            def _cb(indata: bytes, _frames: int, _t: object, _status: object) -> None:
                loop.call_soon_threadsafe(q.put_nowait, (sid, bytes(indata)))
            return _cb

        with contextlib.ExitStack() as stack:
            opened: dict[int, tuple[int | None, int]] = {}
            for sid, (dev_idx, sr) in enumerate(targets):
                try:
                    stream = sd.RawInputStream(
                        device=dev_idx,
                        samplerate=sr,
                        channels=1,
                        dtype="int16",
                        blocksize=0,
                        callback=_make_cb(sid),
                    )
                    stack.enter_context(stream)
                    opened[sid] = (dev_idx, sr)
                except Exception:
                    continue

            if not opened and self._sd_device_proven:
                # Previously proven mic was unplugged; re-enumerate all mics once
                self._sd_device = None
                self._sd_device_proven = False
                found = await asyncio.to_thread(_list_sounddevice_inputs_sync, sd, 3)
                for sid, (dev_idx, sr) in enumerate(found):
                    try:
                        stream = sd.RawInputStream(
                            device=dev_idx,
                            samplerate=sr,
                            channels=1,
                            dtype="int16",
                            blocksize=0,
                            callback=_make_cb(sid),
                        )
                        stack.enter_context(stream)
                        opened[sid] = (dev_idx, sr)
                    except Exception:
                        continue

            if not opened:
                raise RuntimeError("No working audio input device could be opened.")

            started_at = time.monotonic()
            last_level_at = 0.0
            locked_sid: int | None = next(iter(opened)) if len(opened) == 1 else None
            heard_speech = False
            last_voice_at = started_at

            # Per-stream buffers & adaptive VAD state
            bufs: dict[int, bytearray] = {sid: bytearray() for sid in opened}
            speech_ms_map: dict[int, float] = {sid: 0.0 for sid in opened}
            elapsed_ms_map: dict[int, float] = {sid: 0.0 for sid in opened}
            calib_map: dict[int, list[float]] = {sid: [] for sid in opened}
            noise_floor_map: dict[int, float] = {sid: speech_threshold * 0.45 for sid in opened}
            latest_rms: dict[int, float] = {sid: 0.0 for sid in opened}

            while not self._stop_event.is_set():
                now = time.monotonic()
                if now - started_at >= max_seconds:
                    break
                if not heard_speech and no_speech_timeout > 0 and (now - started_at >= no_speech_timeout):
                    break
                try:
                    sid, chunk = await asyncio.wait_for(q.get(), timeout=0.25)
                except TimeoutError:
                    continue
                if locked_sid is not None and sid != locked_sid:
                    continue
                if sid not in opened:
                    continue

                _dev_idx, sr = opened[sid]
                bufs[sid].extend(chunk)
                chunk_ms = (len(chunk) * 1000.0) / (sr * BYTES_PER_SAMPLE)
                elapsed_ms_map[sid] += chunk_ms
                rms = _pcm_rms(chunk)
                latest_rms[sid] = rms

                if on_level is not None and (now - last_level_at >= 0.06):
                    last_level_at = now
                    shown_rms = rms if locked_sid is not None else max(latest_rms.values(), default=rms)
                    await on_level(shown_rms)

                if elapsed_ms_map[sid] <= 160.0 and rms < 0.06:
                    calib_map[sid].append(rms)
                    ordered_cal = sorted(calib_map[sid])
                    noise_floor_map[sid] = min(0.06, ordered_cal[len(ordered_cal) // 2])
                    continue

                adaptive_thresh = max(speech_threshold, min(0.12, noise_floor_map[sid] * 2.2 + 0.008))
                if rms >= adaptive_thresh:
                    speech_ms_map[sid] += chunk_ms
                    last_voice_at = now
                    if speech_ms_map[sid] >= min_speech_ms:
                        heard_speech = True
                        if locked_sid is None:
                            locked_sid = sid
                            self._sd_device = opened[sid]
                            self._sd_device_proven = True
                else:
                    if not heard_speech:
                        noise_floor_map[sid] = min(0.06, noise_floor_map[sid] * 0.92 + rms * 0.08)
                    elif (locked_sid is None or sid == locked_sid) and (now - last_voice_at >= silence_seconds):
                        break

        if not heard_speech:
            self._sd_device_proven = False
            if require_speech:
                return b""

        chosen_sid = locked_sid if locked_sid is not None else max(
            opened.keys(), key=lambda s: _pcm_peak(bytes(bufs[s])) if bufs[s] else 0
        )
        self._sd_device = opened[chosen_sid]
        if heard_speech:
            self._sd_device_proven = True
        capture_rate = opened[chosen_sid][1]
        raw_pcm = bytes(bufs[chosen_sid])
        if capture_rate != SAMPLE_RATE:
            return await asyncio.to_thread(_resample_pcm16, raw_pcm, capture_rate, SAMPLE_RATE)
        return raw_pcm
