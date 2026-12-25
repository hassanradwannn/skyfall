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
        if executable and plan.executable == executable and Path(plan.payload).is_file():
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
                subprocess.Popen(args, env=env, close_fds=True)
            except OSError:
                os.replace(backup, executable)
                raise
    elif plan.kind == "nsis":
        args = [str(payload)]
    elif plan.kind == "msi":
        args = ["msiexec.exe", "/i", str(payload)]
    elif plan.kind == "dmg":
        args = ["/usr/bin/open", str(payload)]
    elif plan.kind == "deb":
        args = ["xdg-open", str(payload)]
    else:
        raise ValueError("Unknown Skyfall update type.")
    if plan.kind not in {"source", "appimage"}:
        subprocess.Popen(args, env=env, close_fds=True)
    if plan.kind not in {"dmg", "deb"}:
        (update_dir() / "pending.json").unlink(missing_ok=True)


def run_handoff(parent_pid: int, executable: str) -> None:
    directory = update_dir()
    plan = None
    closed = False
    try:
        plan = read_pending(executable)
        if not plan:
            raise RuntimeError("The staged update could not be found.")
        if plan.kind not in {"dmg", "deb"}:
            wait_for_exit(parent_pid)
            closed = True
        activate(plan)
    except (OSError, RuntimeError, ValueError) as exc:
        (directory / "handoff-error.txt").write_text(str(exc), encoding="utf-8")
        if plan and closed:
            try:
                subprocess.Popen([plan.executable], close_fds=True)
            except OSError:
                pass


def main() -> None:
    run_handoff(int(sys.argv[1]), sys.argv[2])


if __name__ == "__main__":
    main()
