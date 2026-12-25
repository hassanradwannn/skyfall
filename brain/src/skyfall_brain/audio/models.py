"""Bundled and cached offline voice models (STT: Parakeet v3 ONNX, TTS: Kokoro-82M INT8)."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any, Callable

import httpx

ProgressCallback = Callable[[str, str], None]

DEFAULT_STT_SPEC = "parakeet:v3"

STT_MODEL_MAP: dict[str, str] = {
    "parakeet:v3": "nemo-parakeet-tdt-0.6b-v3",
    "parakeet:v2": "nemo-parakeet-tdt-0.6b-v2",
    "canary:180m-flash": "nemo-canary-1b-v2",
    "whisper:small": "whisper-base",
    "whisper:base": "whisper-base",
}

KOKORO_RELEASE_BASE = (
    "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0"
)
KOKORO_MODEL_FILENAME = "kokoro-v1.0.int8.onnx"
KOKORO_VOICES_FILENAME = "voices-v1.0.bin"


def user_models_dir() -> Path:
    """Standard per-user writable directory for cached voice models."""
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
        return base / "Skyfall" / "models"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "Skyfall" / "models"
    xdg = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share"))
    return xdg / "skyfall" / "models"


def _bundled_candidates() -> list[Path]:
    cands: list[Path] = []
    if env_dir := os.environ.get("SKYFALL_MODELS_DIR", "").strip():
        cands.append(Path(env_dir))
    # Frozen PyInstaller bundle layout (`<resources>/brain/skyfall-brain` -> `<resources>/models`)
    if getattr(sys, "frozen", False):
        exe_parent = Path(sys.executable).resolve().parent
        cands.append(exe_parent.parent / "models")
        cands.append(exe_parent / "models")
    else:
        # Relative to source repo layout (`brain/src/skyfall_brain/audio/models.py`)
        repo_root = Path(__file__).resolve().parents[4]
        cands.append(repo_root / "apps" / "desktop" / "src-tauri" / "resources" / "models")
    # Standard system/user data directory
    cands.append(user_models_dir())
    return cands


def resolve_models_dir(override: Path | str | None = None) -> Path:
    """Return the first existing models directory with content, or the writable user dir."""
    if override is not None:
        return Path(override)
    for cand in _bundled_candidates():
        if (cand / "stt").is_dir() or (cand / "tts").is_dir():
            return cand
    return user_models_dir()


def stt_model_name(spec: str = DEFAULT_STT_SPEC) -> str:
    return STT_MODEL_MAP.get(spec, "nemo-parakeet-tdt-0.6b-v3")


def find_stt_model_dir(spec: str = DEFAULT_STT_SPEC, models_dir: Path | str | None = None) -> Path | None:
    name = stt_model_name(spec)
    roots = [Path(models_dir)] if models_dir is not None else _bundled_candidates()
    for root in roots:
        cand = root / "stt" / name
        if cand.is_dir() and any(cand.glob("*.onnx")):
            return cand
    return None


def find_kokoro_paths(models_dir: Path | str | None = None) -> tuple[Path, Path] | None:
    roots = [Path(models_dir)] if models_dir is not None else _bundled_candidates()
    for root in roots:
        tts_dir = root / "tts" / "kokoro"
        voices = tts_dir / KOKORO_VOICES_FILENAME
        if not voices.is_file() or voices.stat().st_size == 0:
            continue
        for model_name in (KOKORO_MODEL_FILENAME, "kokoro-v1.0.onnx", "kokoro-v1.0.fp16.onnx"):
            model = tts_dir / model_name
            if model.is_file() and model.stat().st_size > 0:
                return model, voices
    return None


def _stream_download(
    url: str,
    dest: Path,
    *,
    label: str = "",
    on_progress: ProgressCallback | None = None,
) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    name = label or dest.name
    with httpx.stream("GET", url, follow_redirects=True, timeout=180.0) as resp:
        resp.raise_for_status()
        total = int(resp.headers.get("content-length") or 0)
        done = 0
        last_pct = -1
        with tmp.open("wb") as fh:
            for chunk in resp.iter_bytes(chunk_size=1024 * 256):
                if not chunk:
                    continue
                fh.write(chunk)
                done += len(chunk)
                if total > 0:
                    pct = int(done * 100 / total)
                    if pct != last_pct and (pct == 100 or pct % 5 == 0):
                        last_pct = pct
                        msg = f"{name}: {done / 1_048_576:.1f} / {total / 1_048_576:.1f} MB ({pct}%)"
                        print(f"    {msg}", flush=True)
                        if on_progress:
                            on_progress("downloading", msg)
    tmp.replace(dest)


def ensure_stt_model(
    spec: str = DEFAULT_STT_SPEC,
    models_dir: Path | str | None = None,
    *,
    quantization: str = "int8",
) -> Path:
    """Ensure the ONNX STT model is present locally, downloading it if missing."""
    existing = find_stt_model_dir(spec, models_dir=models_dir)
    if existing is not None:
        return existing

    import onnx_asr  # type: ignore[import-not-found]

    name = stt_model_name(spec)
    root = Path(models_dir) if models_dir is not None else user_models_dir()
    target = root / "stt" / name
    target.parent.mkdir(parents=True, exist_ok=True)
    # Remove empty placeholder dir so onnx-asr triggers Hub download into `target`
    if target.is_dir() and not any(target.iterdir()):
        target.rmdir()

    try:
        from onnx_asr.resolver import create_asr_resolver  # type: ignore[import-not-found]

        resolver = create_asr_resolver(name, local_dir=target)
        try:
            resolver._download_model(quantization, local_files_only=False)
        except Exception:
            resolver._download_model(None, local_files_only=False)
    except Exception:
        # Fallback for older onnx-asr versions
        try:
            onnx_asr.load_model(name, path=target, quantization=quantization)
        except Exception:
            onnx_asr.load_model(name, path=target)
    return target


def ensure_kokoro_model(
    models_dir: Path | str | None = None,
    *,
    on_progress: ProgressCallback | None = None,
) -> tuple[Path, Path]:
    """Ensure Kokoro-82M INT8 ONNX + voices.bin are present locally."""
    existing = find_kokoro_paths(models_dir=models_dir)
    if existing is not None:
        return existing

    root = Path(models_dir) if models_dir is not None else user_models_dir()
    tts_dir = root / "tts" / "kokoro"
    tts_dir.mkdir(parents=True, exist_ok=True)

    model_path = tts_dir / KOKORO_MODEL_FILENAME
    voices_path = tts_dir / KOKORO_VOICES_FILENAME

    if not model_path.is_file() or model_path.stat().st_size == 0:
        _stream_download(
            f"{KOKORO_RELEASE_BASE}/{KOKORO_MODEL_FILENAME}",
            model_path,
            label="Kokoro-82M INT8 TTS",
            on_progress=on_progress,
        )
    if not voices_path.is_file() or voices_path.stat().st_size == 0:
        _stream_download(
            f"{KOKORO_RELEASE_BASE}/{KOKORO_VOICES_FILENAME}",
            voices_path,
            label="Kokoro voices",
            on_progress=on_progress,
        )

    return model_path, voices_path


def download_all_voice_models(
    dest: Path | str | None = None,
    *,
    stt_spec: str = DEFAULT_STT_SPEC,
    include_stt: bool = True,
    include_tts: bool = True,
    on_progress: ProgressCallback | None = None,
) -> dict[str, Any]:
    """Download both local STT and local TTS models into `dest` (or user models dir)."""
    root = Path(dest) if dest is not None else user_models_dir()
    root.mkdir(parents=True, exist_ok=True)
    result: dict[str, Any] = {"models_dir": str(root)}

    if include_stt:
        msg = f"Installing offline STT ({stt_spec})…"
        print(f"==> [1/2] {msg} -> {root / 'stt'}", flush=True)
        if on_progress:
            on_progress("stt", msg)
        stt_path = ensure_stt_model(stt_spec, models_dir=root)
        result["stt_path"] = str(stt_path)
        print(f"--> STT model ready: {stt_path}", flush=True)

    if include_tts:
        msg = "Installing offline TTS (Kokoro-82M INT8)…"
        print(f"==> [2/2] {msg} -> {root / 'tts' / 'kokoro'}", flush=True)
        if on_progress:
            on_progress("tts", msg)
        model_p, voices_p = ensure_kokoro_model(models_dir=root, on_progress=on_progress)
        result["tts_model_path"] = str(model_p)
        result["tts_voices_path"] = str(voices_p)
        print(f"--> TTS model ready: {model_p}", flush=True)

    if on_progress:
        on_progress("done", "Offline STT & TTS models ready.")
    return result


def voice_models_status(models_dir: Path | str | None = None) -> dict[str, Any]:
    stt_dir = find_stt_model_dir(DEFAULT_STT_SPEC, models_dir=models_dir)
    kokoro = find_kokoro_paths(models_dir=models_dir)
    return {
        "models_dir": str(resolve_models_dir(models_dir)),
        "stt_ready": stt_dir is not None,
        "stt_path": str(stt_dir) if stt_dir else "",
        "tts_ready": kokoro is not None,
        "tts_model_path": str(kokoro[0]) if kokoro else "",
        "tts_voices_path": str(kokoro[1]) if kokoro else "",
    }
