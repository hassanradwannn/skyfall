"""Assemble the self-contained Skyfall runtime bundle for end-user installers.

Populates `apps/desktop/src-tauri/resources/` with everything a user needs on a
clean Windows, Linux, or macOS machine (no Python, uv, or git required):
  1. `resources/brain/`  - Standalone frozen `skyfall-brain` executable + runtime
  2. `resources/models/` - Offline STT (Parakeet v3 INT8) & TTS (Kokoro-82M INT8)
  3. `resources/bin/`    - Native `cua-driver` binary (copied if present/installed)

Usage:
  python scripts/bundle_runtime.py [--skip-models] [--skip-brain] [--skip-cua]
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BRAIN_DIR = ROOT / "brain"
RESOURCES_DIR = ROOT / "apps" / "desktop" / "src-tauri" / "resources"


def _copy_tree(src: Path, dst: Path) -> None:
    if dst.exists():
        shutil.rmtree(dst)
    shutil.copytree(src, dst)


def bundle_models(models_dir: Path) -> None:
    print(f"==> [Bundle 1/3] Downloading offline STT & TTS models into {models_dir}", flush=True)
    models_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [sys.executable, "-m", "skyfall_brain", "download-models", "--dest", str(models_dir)],
        check=True,
    )


def bundle_brain(brain_out: Path) -> Path:
    print(f"==> [Bundle 2/3] Building standalone skyfall-brain into {brain_out}", flush=True)
    entry = BRAIN_DIR / "src" / "skyfall_brain" / "_entry.py"
    with tempfile.TemporaryDirectory(prefix="skyfall-pyi-") as tmp:
        tmp_path = Path(tmp)
        dist_dir = tmp_path / "dist"
        work_dir = tmp_path / "build"
        spec_dir = tmp_path / "spec"

        cmd = [
            sys.executable,
            "-m",
            "PyInstaller",
            "--noconfirm",
            "--clean",
            "--onedir",
            "--name",
            "skyfall-brain",
            "--distpath",
            str(dist_dir),
            "--workpath",
            str(work_dir),
            "--specpath",
            str(spec_dir),
            "--paths",
            str(BRAIN_DIR / "src"),
            "--collect-all",
            "skyfall_brain",
            "--collect-all",
            "onnx_asr",
            "--collect-all",
            "onnxruntime",
            "--collect-all",
            "kokoro_onnx",
            "--collect-all",
            "espeakng_loader",
            "--collect-all",
            "phonemizer",
            "--collect-all",
            "rapidocr_onnxruntime",
            "--collect-all",
            "sounddevice",
            "--collect-all",
            "_sounddevice_data",
            "--collect-all",
            "segments",
            "--collect-all",
            "language_tags",
            "--collect-all",
            "csvw",
            "--hidden-import",
            "websockets",
            "--hidden-import",
            "httpx",
            "--hidden-import",
            "mss",
            "--hidden-import",
            "PIL",
            str(entry),
        ]
        subprocess.run(cmd, check=True)
        built = dist_dir / "skyfall-brain"
        if not built.is_dir():
            raise RuntimeError(f"PyInstaller output missing at {built}")
        _copy_tree(built, brain_out)

    exe_name = "skyfall-brain.exe" if os.name == "nt" else "skyfall-brain"
    exe = brain_out / exe_name
    if not exe.is_file():
        raise RuntimeError(f"Frozen skyfall-brain binary missing at {exe}")
    print(f"--> Standalone brain built: {exe}", flush=True)
    return exe


def _find_installed_cua_driver() -> Path | None:
    home = Path.home()
    candidates: list[Path] = []
    if env_bin := os.environ.get("SKYFALL_CUA_DRIVER_BIN", "").strip():
        candidates.append(Path(env_bin))
    if os.name == "nt":
        local_app = Path(os.environ.get("LOCALAPPDATA", home / "AppData" / "Local"))
        candidates.extend([
            local_app / "Programs" / "Cua" / "cua-driver" / "bin" / "cua-driver.exe",
            home / ".cua-driver" / "packages" / "current" / "cua-driver.exe",
            local_app / "cua-driver" / "cua-driver.exe",
            home / ".local" / "bin" / "cua-driver.exe",
        ])
    else:
        candidates.extend([
            Path("/Applications/CuaDriver.app/Contents/MacOS/cua-driver"),
            home / "Applications" / "CuaDriver.app" / "Contents" / "MacOS" / "cua-driver",
            home / ".local" / "bin" / "cua-driver",
            home / ".cua-driver" / "packages" / "current" / "cua-driver",
            Path("/opt/homebrew/bin/cua-driver"),
            Path("/usr/local/bin/cua-driver"),
        ])
    for c in candidates:
        if c.is_file():
            return c.resolve()
    which = shutil.which("cua-driver")
    return Path(which).resolve() if which else None


def bundle_cua_driver(bin_out: Path) -> Path | None:
    print(f"==> [Bundle 3/3] Packaging cua-driver into {bin_out}", flush=True)
    bin_out.mkdir(parents=True, exist_ok=True)
    found = _find_installed_cua_driver()
    if found is None:
        print("--> Warning: cua-driver not found on this machine; skipping bin/ copy.", flush=True)
        return None
    dest_name = "cua-driver.exe" if os.name == "nt" else "cua-driver"
    dest = bin_out / dest_name
    shutil.copy2(found, dest)
    if os.name != "nt":
        dest.chmod(0o755)
        wl = found.parent / "wayland-helper"
        if wl.is_dir():
            _copy_tree(wl, bin_out / "wayland-helper")
    print(f"--> Bundled cua-driver: {dest} ({dest.stat().st_size / 1_048_576:.1f} MB)", flush=True)
    return dest


def verify_bundle(brain_exe: Path | None, models_dir: Path, cua_bin: Path | None, check_models: bool) -> None:
    if brain_exe is None or not brain_exe.is_file():
        return
    print("==> Verifying frozen skyfall-brain bundle...", flush=True)
    env = os.environ.copy()
    env["SKYFALL_MODELS_DIR"] = str(models_dir)
    if sys.platform.startswith("linux"):
        env["CUA_DRIVER_RS_A11Y_ADVERTISE_MODE"] = "is_enabled_only"
    if cua_bin and cua_bin.is_file():
        env["SKYFALL_CUA_DRIVER_BIN"] = str(cua_bin)
    proc = subprocess.run(
        [str(brain_exe), "doctor"],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
        check=True,
    )
    report = json.loads(proc.stdout)
    print(json.dumps(report, indent=2), flush=True)
    vm = report.get("voice_models") or {}
    if check_models and not (vm.get("stt_ready") and vm.get("tts_ready")):
        raise RuntimeError(f"Bundled voice models failed verification: {vm}")
    if cua_bin and not Path(str(report.get("cua_driver") or "")).is_file():
        raise RuntimeError(f"Bundled cua-driver failed verification: {report.get('cua_driver')}")
    print("--> Bundle verification PASSED!", flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="Bundle Skyfall runtime for self-contained installers")
    parser.add_argument("--skip-models", action="store_true")
    parser.add_argument("--skip-brain", action="store_true")
    parser.add_argument("--skip-cua", action="store_true")
    args = parser.parse_args()

    models_dir = RESOURCES_DIR / "models"
    brain_out = RESOURCES_DIR / "brain"
    bin_out = RESOURCES_DIR / "bin"

    if not args.skip_models:
        bundle_models(models_dir)
    brain_exe = None if args.skip_brain else bundle_brain(brain_out)
    cua_bin = None if args.skip_cua else bundle_cua_driver(bin_out)
    verify_bundle(brain_exe, models_dir, cua_bin, check_models=not args.skip_models)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
