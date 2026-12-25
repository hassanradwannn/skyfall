"""Build lightweight in-place update capsules (excluding voice models!).

Base installers ship the full offline experience (~700 MB including STT & TTS
models). Update capsules ship ONLY the updated Desktop binary, frozen Brain,
and native cua-driver (~100-150 MB), allowing instant in-place updates with:
  - ZERO uninstall / reinstall prompts on Windows
  - ZERO re-downloading of offline STT / TTS models
  - ZERO lost user settings
"""

from __future__ import annotations

import argparse
import json
import os
import tarfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TAURI_DIR = ROOT / "apps" / "desktop" / "src-tauri"
RESOURCES_DIR = TAURI_DIR / "resources"


def _read_version() -> str:
    conf = json.loads((TAURI_DIR / "tauri.conf.json").read_text(encoding="utf-8"))
    return str(conf["version"])


def _add_dir_to_zip(zf: zipfile.ZipFile, src_dir: Path, prefix: str) -> None:
    if not src_dir.is_dir():
        return
    for item in sorted(src_dir.rglob("*")):
        if item.name == ".gitkeep" or item.is_dir():
            continue
        rel = item.relative_to(src_dir).as_posix()
        zf.write(item, f"{prefix}/{rel}")


def build_windows_capsule(out_dir: Path, version: str) -> Path:
    desktop_exe = TAURI_DIR / "target" / "release" / "skyfall-desktop.exe"
    brain_dir = RESOURCES_DIR / "brain"
    if not desktop_exe.is_file():
        raise FileNotFoundError(f"Missing Windows desktop binary: {desktop_exe}")
    if not (brain_dir / "skyfall-brain.exe").is_file():
        raise FileNotFoundError(f"Missing frozen Windows brain in {brain_dir}")

    out_dir.mkdir(parents=True, exist_ok=True)
    capsule_path = out_dir / f"Skyfall_{version}_windows-x64-capsule.zip"
    manifest = {
        "version": version,
        "platform": "windows",
        "arch": "x64",
        "preserve": ["models", "bin"],
    }
    with zipfile.ZipFile(capsule_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        zf.writestr("capsule.json", json.dumps(manifest, indent=2))
        zf.write(desktop_exe, "skyfall-desktop.exe")
        _add_dir_to_zip(zf, brain_dir, "brain")
    print(f"--> Built Windows capsule: {capsule_path} ({capsule_path.stat().st_size / 1_048_576:.1f} MB)", flush=True)
    return capsule_path


def build_macos_capsule(out_dir: Path, version: str) -> Path:
    app_bundle = TAURI_DIR / "target" / "universal-apple-darwin" / "release" / "bundle" / "macos" / "Skyfall.app"
    if not app_bundle.is_dir():
        app_bundle = TAURI_DIR / "target" / "release" / "bundle" / "macos" / "Skyfall.app"
    if not app_bundle.is_dir():
        raise FileNotFoundError(f"Missing macOS Skyfall.app bundle at {app_bundle}")

    out_dir.mkdir(parents=True, exist_ok=True)
    capsule_path = out_dir / f"Skyfall_{version}_macos-universal-capsule.tar.gz"
    manifest = {
        "version": version,
        "platform": "darwin",
        "arch": "universal",
        "preserve": ["Contents/Resources/models"],
    }

    def _exclude_preserved(info: tarfile.TarInfo) -> tarfile.TarInfo | None:
        norm = info.name.replace("\\", "/")
        for keep in ("/Contents/Resources/models", "/Contents/Resources/bin"):
            if f"{keep}/" in norm or norm.endswith(keep):
                return None
        return info

    with tarfile.open(capsule_path, "w:gz") as tf:
        manifest_bytes = json.dumps(manifest, indent=2).encode("utf-8")
        mi = tarfile.TarInfo("capsule.json")
        mi.size = len(manifest_bytes)
        import io
        tf.addfile(mi, io.BytesIO(manifest_bytes))
        tf.add(app_bundle, arcname="Skyfall.app", filter=_exclude_preserved)
    print(f"--> Built macOS capsule: {capsule_path} ({capsule_path.stat().st_size / 1_048_576:.1f} MB)", flush=True)
    return capsule_path


def build_linux_capsule(out_dir: Path, version: str) -> Path:
    desktop_bin = TAURI_DIR / "target" / "release" / "skyfall-desktop"
    brain_dir = RESOURCES_DIR / "brain"
    if not desktop_bin.is_file():
        raise FileNotFoundError(f"Missing Linux desktop binary: {desktop_bin}")
    if not (brain_dir / "skyfall-brain").is_file():
        raise FileNotFoundError(f"Missing frozen Linux brain in {brain_dir}")

    out_dir.mkdir(parents=True, exist_ok=True)
    capsule_path = out_dir / f"Skyfall_{version}_linux-x64-capsule.tar.gz"
    manifest = {
        "version": version,
        "platform": "linux",
        "arch": "x64",
        "preserve": ["models", "bin"],
    }

    def _skip_gitkeep(info: tarfile.TarInfo) -> tarfile.TarInfo | None:
        if os.path.basename(info.name) == ".gitkeep":
            return None
        return info

    with tarfile.open(capsule_path, "w:gz") as tf:
        manifest_bytes = json.dumps(manifest, indent=2).encode("utf-8")
        mi = tarfile.TarInfo("capsule.json")
        mi.size = len(manifest_bytes)
        import io
        tf.addfile(mi, io.BytesIO(manifest_bytes))
        tf.add(desktop_bin, arcname="skyfall-desktop")
        tf.add(brain_dir, arcname="brain", filter=_skip_gitkeep)
    print(f"--> Built Linux capsule: {capsule_path} ({capsule_path.stat().st_size / 1_048_576:.1f} MB)", flush=True)
    return capsule_path


def main() -> int:
    parser = argparse.ArgumentParser(description="Build lightweight Skyfall update capsule (no models)")
    parser.add_argument("--platform", choices=("windows", "macos", "linux"), required=True)
    parser.add_argument("--out-dir", default=str(TAURI_DIR / "target" / "release" / "bundle" / "capsule"))
    args = parser.parse_args()

    version = _read_version()
    out_dir = Path(args.out_dir)
    if args.platform == "windows":
        build_windows_capsule(out_dir, version)
    elif args.platform == "macos":
        build_macos_capsule(out_dir, version)
    else:
        build_linux_capsule(out_dir, version)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
