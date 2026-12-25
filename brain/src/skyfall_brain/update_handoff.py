"""Activate an approved update after the desktop releases its executable."""

from __future__ import annotations

import ctypes
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass
from pathlib import Path


def update_dir() -> Path:
    configured = os.environ.get("SKYFALL_UPDATE_DIR")
    return Path(configured) if configured else Path.home() / ".cache" / "skyfall" / "updates"


@dataclass
class PendingUpdate:
    kind: str
    payload: str
    executable: str
    version: str
    python: str = sys.executable
    frozen: bool = bool(getattr(sys, "frozen", False))


def write_pending(plan: PendingUpdate) -> None:
    directory = update_dir()
    directory.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=directory, delete=False, mode="w", encoding="utf-8") as handle:
        temp = Path(handle.name)
        json.dump(asdict(plan), handle)
    try:
        os.replace(temp, directory / "pending.json")
    finally:
        temp.unlink(missing_ok=True)


def read_pending(executable: str) -> PendingUpdate | None:
    try:
        plan = PendingUpdate(**json.loads((update_dir() / "pending.json").read_text(encoding="utf-8")))
        if executable and plan.executable == executable and Path(plan.payload).exists():
            return plan
    except (OSError, ValueError, TypeError):
        pass
    return None


def wait_for_exit(pid: int) -> None:
    if os.name == "nt":
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
        kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
        handle = kernel.OpenProcess(0x00100000, False, pid)
        if not handle:
            if ctypes.get_last_error() == 87:  # ERROR_INVALID_PARAMETER: process already exited
                return
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            if kernel.WaitForSingleObject(handle, 30_000) == 0:
                return
        finally:
            kernel.CloseHandle(handle)
    else:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            time.sleep(0.1)
    raise RuntimeError("Skyfall did not finish closing. Retry the update.")


def replace_executable(payload: Path, target: Path) -> None:
    # Copy onto the installed executable's filesystem before the atomic swap.
    with tempfile.NamedTemporaryFile(dir=target.parent, prefix=".skyfall-update-", delete=False) as f:
        temp = Path(f.name)
    try:
        shutil.copyfile(payload, temp)
        temp.chmod(target.stat().st_mode)
        os.replace(temp, target)
    finally:
        temp.unlink(missing_ok=True)


def _relaunch_kwargs() -> dict[str, object]:
    kwargs: dict[str, object] = {"close_fds": True}
    if os.name != "nt":
        kwargs["start_new_session"] = True
    return kwargs


def _install_macos_dmg_and_relaunch(payload: Path, executable: Path, env: dict[str, str]) -> bool:
    """Mount DMG, replace the running Skyfall.app bundle if writable, and relaunch it."""
    app_bundle = next((p for p in executable.parents if p.suffix == ".app"), None)
    if app_bundle is None or not os.access(app_bundle.parent, os.W_OK):
        return False
    mount_dir = Path(tempfile.mkdtemp(prefix="skyfall-dmg-"))
    mounted = False
    try:
        res = subprocess.run(
            ["/usr/bin/hdiutil", "attach", "-nobrowse", "-quiet", "-mountpoint", str(mount_dir), str(payload)],
            capture_output=True,
            check=False,
        )
        if res.returncode != 0:
            return False
        mounted = True
        src_app = next(mount_dir.glob("*.app"), None)
        if src_app is None:
            return False
        staged_app = app_bundle.parent / f".{app_bundle.name}.new"
        if staged_app.exists():
            shutil.rmtree(staged_app)
        ditto = subprocess.run(["/usr/bin/ditto", str(src_app), str(staged_app)], check=False)
        if ditto.returncode != 0:
            shutil.rmtree(staged_app, ignore_errors=True)
            return False
        backup_app = app_bundle.parent / f".{app_bundle.name}.bak"
        if backup_app.exists():
            shutil.rmtree(backup_app, ignore_errors=True)
        os.replace(app_bundle, backup_app)
        try:
            os.replace(staged_app, app_bundle)
            shutil.rmtree(backup_app, ignore_errors=True)
        except OSError:
            os.replace(backup_app, app_bundle)
            raise
        subprocess.Popen(["/usr/bin/open", "-a", str(app_bundle)], env=env, **_relaunch_kwargs())
        return True
    finally:
        if mounted:
            subprocess.run(["/usr/bin/hdiutil", "detach", "-quiet", str(mount_dir)], check=False)
        shutil.rmtree(mount_dir, ignore_errors=True)


def _apply_macos_capsule(staged_dir: Path, executable: Path, env: dict[str, str]) -> None:
    """Replace Skyfall.app in-place from extracted capsule while preserving models & cua-driver."""
    src_app = staged_dir / "Skyfall.app"
    app_bundle = next((p for p in executable.parents if p.suffix == ".app"), None)
    if not src_app.is_dir() or app_bundle is None:
        raise RuntimeError("Invalid macOS update capsule or target bundle.")
    for keep in ("models", "bin"):
        existing_sub = app_bundle / "Contents" / "Resources" / keep
        staged_sub = src_app / "Contents" / "Resources" / keep
        if existing_sub.is_dir() and not staged_sub.exists():
            staged_sub.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(existing_sub, staged_sub)
    backup_app = app_bundle.parent / f".{app_bundle.name}.bak"
    if backup_app.exists():
        shutil.rmtree(backup_app, ignore_errors=True)
    os.replace(app_bundle, backup_app)
    try:
        shutil.move(str(src_app), str(app_bundle))
        shutil.rmtree(backup_app, ignore_errors=True)
    except OSError:
        if not app_bundle.exists() and backup_app.exists():
            os.replace(backup_app, app_bundle)
        raise
    shutil.rmtree(staged_dir, ignore_errors=True)
    subprocess.Popen(["/usr/bin/open", "-a", str(app_bundle)], env=env, **_relaunch_kwargs())


def _apply_linux_capsule(staged_dir: Path, executable: Path, env: dict[str, str]) -> None:
    """Replace skyfall-desktop, brain/, and bin/ in-place on Linux while preserving models/."""
    new_bin = staged_dir / executable.name
    if not new_bin.is_file():
        new_bin = staged_dir / "skyfall-desktop"
    if not new_bin.is_file():
        raise RuntimeError("Linux update capsule is missing skyfall-desktop.")
    install_dir = executable.parent
    replace_executable(new_bin, executable)
    for sub in ("brain", "bin"):
        src_sub = staged_dir / sub
        if src_sub.is_dir():
            dst_sub = install_dir / sub
            bak_sub = install_dir / f".{sub}.bak"
            if bak_sub.exists():
                shutil.rmtree(bak_sub, ignore_errors=True)
            if dst_sub.exists():
                os.replace(dst_sub, bak_sub)
            try:
                shutil.move(str(src_sub), str(dst_sub))
                shutil.rmtree(bak_sub, ignore_errors=True)
            except OSError:
                if not dst_sub.exists() and bak_sub.exists():
                    os.replace(bak_sub, dst_sub)
                raise
    shutil.rmtree(staged_dir, ignore_errors=True)
    subprocess.Popen([str(executable)], env=env, **_relaunch_kwargs())


def activate(plan: PendingUpdate) -> None:
    payload = Path(plan.payload)
    executable = Path(plan.executable)
    args = [str(executable)]
    env = os.environ.copy()
    if plan.kind == "appimage":
        for name in ("APPIMAGE", "APPDIR", "OWD", "ARGV0"):
            env.pop(name, None)
        env["SKYFALL_UPDATE_BIN"] = str(executable)

    if plan.kind in {"source", "appimage"}:
        with tempfile.TemporaryDirectory(dir=executable.parent, prefix=".skyfall-rollback-") as directory:
            backup = Path(directory) / executable.name
            shutil.copy2(executable, backup)
            replace_executable(payload, executable)
            try:
                subprocess.Popen(args, env=env, **_relaunch_kwargs())
            except OSError:
                os.replace(backup, executable)
                raise
    elif plan.kind == "capsule_macos":
        _apply_macos_capsule(payload, executable, env)
    elif plan.kind == "capsule_linux":
        _apply_linux_capsule(payload, executable, env)
    elif plan.kind == "nsis":
        subprocess.Popen([str(payload), "/S"], env=env, **_relaunch_kwargs())
    elif plan.kind == "msi":
        subprocess.Popen(["msiexec.exe", "/i", str(payload), "/passive", "/norestart"], env=env, **_relaunch_kwargs())
    elif plan.kind == "dmg":
        if not _install_macos_dmg_and_relaunch(payload, executable, env):
            subprocess.Popen(["/usr/bin/open", str(payload)], env=env, **_relaunch_kwargs())
    elif plan.kind == "deb":
        if shutil.which("pkexec") and shutil.which("apt-get"):
            res = subprocess.run(["pkexec", "apt-get", "install", "-y", str(payload)], check=False)
            if res.returncode == 0:
                subprocess.Popen([str(executable)], env=env, **_relaunch_kwargs())
            else:
                subprocess.Popen(["xdg-open", str(payload)], env=env, **_relaunch_kwargs())
        else:
            subprocess.Popen(["xdg-open", str(payload)], env=env, **_relaunch_kwargs())
    else:
        raise ValueError("Unknown Skyfall update type.")
    (update_dir() / "pending.json").unlink(missing_ok=True)


def run_handoff(parent_pid: int, executable: str) -> None:
    directory = update_dir()
    plan = None
    closed = False
    try:
        plan = read_pending(executable)
        if not plan:
            raise RuntimeError("The staged update could not be found.")
        wait_for_exit(parent_pid)
        closed = True
        activate(plan)
    except (OSError, RuntimeError, ValueError) as exc:
        (directory / "handoff-error.txt").write_text(str(exc), encoding="utf-8")
        if plan and closed:
            try:
                subprocess.Popen([plan.executable], **_relaunch_kwargs())
            except OSError:
                pass


def main() -> None:
    run_handoff(int(sys.argv[1]), sys.argv[2])


if __name__ == "__main__":
    main()
