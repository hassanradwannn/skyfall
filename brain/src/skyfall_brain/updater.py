"""Cross-platform automatic update checker & internal updater for Skyfall
(Windows, Linux, and macOS).

Supports BOTH:
1. Git/source installations (checks `origin/main` commits + GitHub Releases,
   pulls cleanly, updates Python brain, rebuilds frontend & Rust binary).
2. Packaged GitHub Release installations (checks `releases/latest`, verifies
   SHA-256 against `SHA256SUMS`, and stages platform updates).
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import platform
import shutil
import subprocess
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable

import httpx

from . import __version__

GITHUB_REPO = os.environ.get("SKYFALL_UPDATE_REPO", "hassanradwannn/skyfall")
RELEASES_API = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"

ProgressCallback = Callable[[dict[str, Any]], Awaitable[None]]


def _parse_semver(tag: str) -> tuple[int, ...]:
    cleaned = tag.strip().lstrip("vV").split("-", 1)[0]
    parts = []
    for p in cleaned.split("."):
        try:
            parts.append(int(p))
        except ValueError:
            parts.append(0)
    return tuple(parts) or (0, 0, 0)


def locate_repo_root() -> Path | None:
    """Find the Skyfall git repository root if running from a source install."""
    if env_dir := os.environ.get("SKYFALL_REPO_DIR"):
        p = Path(env_dir)
        if (p / ".git").exists():
            return p
    here = Path(__file__).resolve()
    for parent in [here.parent, *here.parents]:
        if (parent / ".git").exists() and (parent / "brain").is_dir():
            return parent
    return None


@dataclass
class UpdateStatus:
    state: str = "idle"  # idle | checking | up_to_date | available | updating | ready_to_restart | error
    current_version: str = __version__
    latest_version: str = __version__
    current_commit: str = ""
    latest_commit: str = ""
    commits_behind: int = 0
    install_kind: str = "source"  # source | release
    summary: str = ""
    progress_text: str = ""
    release_url: str = f"https://github.com/{GITHUB_REPO}/releases"
    checked_at: float = 0.0
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _run_git(repo: Path, args: list[str], timeout: float = 15.0) -> tuple[int, str, str]:
    try:
        r = subprocess.run(
            ["git", *args],
            cwd=str(repo),
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return r.returncode, (r.stdout or "").strip(), (r.stderr or "").strip()
    except Exception as exc:
        return 1, "", str(exc)


class SkyfallUpdater:
    """Manages automatic background checks, manual checks, and internal updates."""

    def __init__(self) -> None:
        self.repo_root = locate_repo_root()
        self.status = UpdateStatus(
            install_kind="source" if self.repo_root else "release",
        )
        self._lock = asyncio.Lock()

    async def check(self, *, on_progress: ProgressCallback | None = None) -> UpdateStatus:
        async with self._lock:
            self.status.state = "checking"
            self.status.error = ""
            self.status.progress_text = "Checking GitHub for updates…"
            if on_progress:
                await on_progress(self.status.to_dict())

            # 1. Check git commits when installed from source
            git_behind = 0
            cur_sha = ""
            remote_sha = ""
            commit_summary = ""
            if self.repo_root and shutil.which("git"):
                rc_h, cur_sha, _ = await asyncio.to_thread(_run_git, self.repo_root, ["rev-parse", "--short", "HEAD"])
                rc_f, _, _ = await asyncio.to_thread(
                    _run_git, self.repo_root, ["fetch", "--quiet", "origin", "main"], 20.0
                )
                if rc_f == 0:
                    rc_c, count_s, _ = await asyncio.to_thread(
                        _run_git, self.repo_root, ["rev-list", "--count", "HEAD..origin/main"]
                    )
                    if rc_c == 0 and count_s.isdigit():
                        git_behind = int(count_s)
                    _, remote_sha, _ = await asyncio.to_thread(
                        _run_git, self.repo_root, ["rev-parse", "--short", "origin/main"]
                    )
                    if git_behind > 0:
                        _, commit_summary, _ = await asyncio.to_thread(
                            _run_git, self.repo_root, ["log", "-1", "--pretty=%s", "origin/main"]
                        )
                elif rc_h != 0:
                    cur_sha = ""

            # 2. Check latest GitHub Release tag (works on every platform/install type)
            release_tag = ""
            release_url = f"https://github.com/{GITHUB_REPO}/releases"
            release_name = ""
            try:
                async with httpx.AsyncClient(timeout=10.0) as client:
                    resp = await client.get(
                        RELEASES_API,
                        headers={"Accept": "application/vnd.github+json", "User-Agent": f"Skyfall/{__version__}"},
                    )
                    if resp.status_code == 200:
                        data = resp.json()
                        release_tag = str(data.get("tag_name") or "").lstrip("vV")
                        release_url = str(data.get("html_url") or release_url)
                        release_name = str(data.get("name") or "")
            except Exception:
                # Non-fatal when offline or no release published yet
                pass

            self.status.current_commit = cur_sha
            self.status.latest_commit = remote_sha or cur_sha
            self.status.commits_behind = git_behind
            self.status.checked_at = time.time()
            self.status.release_url = release_url
            self.status.progress_text = ""

            release_newer = bool(release_tag and _parse_semver(release_tag) > _parse_semver(__version__))
            if release_newer:
                self.status.state = "available"
                self.status.latest_version = release_tag
                self.status.summary = release_name or f"Version {release_tag} is available."
            elif git_behind > 0:
                self.status.state = "available"
                self.status.latest_version = f"{__version__}+{remote_sha}"
                plural = "commit" if git_behind == 1 else "commits"
                self.status.summary = f"{git_behind} new {plural} available: {commit_summary[:80]}"
            else:
                self.status.state = "up_to_date"
                self.status.latest_version = release_tag or __version__
                self.status.summary = f"Skyfall {__version__} is up to date."

            if on_progress:
                await on_progress(self.status.to_dict())
            return self.status

    async def apply(self, *, on_progress: ProgressCallback | None = None) -> UpdateStatus:
        async with self._lock:
            self.status.state = "updating"
            self.status.error = ""

            async def step(msg: str) -> None:
                self.status.progress_text = msg
                if on_progress:
                    await on_progress(self.status.to_dict())

            try:
                if self.repo_root and shutil.which("git"):
                    await self._apply_source_update(self.repo_root, step)
                else:
                    await self._apply_release_update(step)

                self.status.state = "ready_to_restart"
                self.status.commits_behind = 0
                self.status.progress_text = "Update installed. Click Restart Skyfall to switch to the new version."
                self.status.summary = "Update installed and ready."
            except Exception as exc:
                self.status.state = "error"
                self.status.error = str(exc)
                self.status.progress_text = f"Update failed: {exc}"

            if on_progress:
                await on_progress(self.status.to_dict())
            return self.status

    async def _run_step_cmd(self, argv: list[str], cwd: Path, timeout: float = 300.0) -> None:
        env = os.environ.copy()
        home = str(Path.home())
        if os.name != "nt":
            env["PATH"] = f"{home}/.local/bin:{home}/.cargo/bin:{env.get('PATH', '')}"
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=str(cwd),
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            async with asyncio.timeout(timeout):
                _out, err = await proc.communicate()
        except TimeoutError as exc:
            proc.kill()
            raise RuntimeError(f"Command timed out: {' '.join(argv)}") from exc
        if proc.returncode != 0:
            tail = (err or b"").decode("utf-8", "replace").strip().splitlines()[-3:]
            raise RuntimeError(f"{' '.join(argv[:2])} failed: {' | '.join(tail)}")

    async def _apply_source_update(self, repo: Path, step: Callable[[str], Awaitable[None]]) -> None:
        await step("Pulling latest changes from GitHub…")
        await self._run_step_cmd(["git", "fetch", "origin", "main"], repo, timeout=45.0)
        await self._run_step_cmd(["git", "pull", "--ff-only", "origin", "main"], repo, timeout=45.0)

        brain_dir = repo / "brain"
        if brain_dir.is_dir():
            await step("Updating Skyfall Python Brain…")
            if uv := shutil.which("uv"):
                await self._run_step_cmd([uv, "pip", "install", "-e", "."], brain_dir, timeout=120.0)

        desktop_dir = repo / "apps" / "desktop"
        if desktop_dir.is_dir() and (npm := shutil.which("npm")):
            await step("Building Skyfall Desktop UI…")
            await self._run_step_cmd([npm, "install", "--no-audit", "--no-fund"], desktop_dir, timeout=180.0)
            await self._run_step_cmd([npm, "run", "build"], desktop_dir, timeout=120.0)

        tauri_dir = desktop_dir / "src-tauri"
        if tauri_dir.is_dir() and (cargo := shutil.which("cargo")):
            await step("Compiling updated Skyfall Desktop binary…")
            await self._run_step_cmd(
                [cargo, "build", "--release", "--features", "custom-protocol"],
                tauri_dir,
                timeout=360.0,
            )

        _, new_sha, _ = await asyncio.to_thread(_run_git, repo, ["rev-parse", "--short", "HEAD"])
        self.status.current_commit = new_sha
        self.status.latest_commit = new_sha

    async def _apply_release_update(self, step: Callable[[str], Awaitable[None]]) -> None:
        await step("Fetching latest release metadata…")
        async with httpx.AsyncClient(timeout=30.0, follow_redirects=True) as client:
            resp = await client.get(
                RELEASES_API,
                headers={"Accept": "application/vnd.github+json", "User-Agent": f"Skyfall/{__version__}"},
            )
            if resp.status_code != 200:
                raise RuntimeError("No packaged GitHub Release found yet.")
            rel = resp.json()
            assets = rel.get("assets") or []

            sys_name = platform.system().lower()
            want_ext = ".AppImage" if sys_name == "linux" else ".dmg" if sys_name == "darwin" else ".exe"
            target = next((a for a in assets if str(a.get("name", "")).endswith(want_ext)), None)
            if not target:
                raise RuntimeError(f"No {want_ext} release asset found for {sys_name}.")

            dl_dir = Path.home() / ".cache" / "skyfall" / "updates"
            dl_dir.mkdir(parents=True, exist_ok=True)
            dest = dl_dir / str(target["name"])

            await step(f"Downloading {target['name']}…")
            r_bin = await client.get(str(target["browser_download_url"]))
            r_bin.raise_for_status()
            data = r_bin.content

            # Verify SHA256SUMS if published alongside release
            sums_asset = next((a for a in assets if str(a.get("name", "")) == "SHA256SUMS"), None)
            if sums_asset:
                await step("Verifying SHA-256 checksum…")
                r_sum = await client.get(str(sums_asset["browser_download_url"]))
                r_sum.raise_for_status()
                digest = hashlib.sha256(data).hexdigest().lower()
                if digest not in r_sum.text.lower():
                    raise RuntimeError("SHA-256 checksum mismatch; aborting update.")

            dest.write_bytes(data)
            if sys_name == "linux" and os.environ.get("APPIMAGE"):
                dest.chmod(0o755)
                os.replace(dest, os.environ["APPIMAGE"])
            self.status.latest_version = str(rel.get("tag_name") or __version__).lstrip("vV")
