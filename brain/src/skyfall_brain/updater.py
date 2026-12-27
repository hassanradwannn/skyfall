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
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import zipfile
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable

import httpx

from . import __version__
from .update_handoff import PendingUpdate, read_pending, update_dir, write_pending

GITHUB_REPO = os.environ.get("SKYFALL_UPDATE_REPO", "hassanradwannn/skyfall")
RELEASES_API = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
RELEASES_LIST_API = f"https://api.github.com/repos/{GITHUB_REPO}/releases?per_page=10"

ProgressCallback = Callable[[dict[str, Any]], Awaitable[None]]


def _command_env() -> dict[str, str]:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    if os.name != "nt":
        home = Path.home()
        extra_paths = [
            str(home / ".local" / "bin"),
            str(home / ".cargo" / "bin"),
            "/opt/homebrew/bin",
            "/usr/local/bin",
            env.get("PATH", ""),
        ]
        env["PATH"] = os.pathsep.join(p for p in extra_paths if p)
    if sys.platform.startswith("linux"):
        # Never allow `cua-driver update --apply` / `serve` restarts to flip ScreenReaderEnabled (Orca).
        env["CUA_DRIVER_RS_A11Y_ADVERTISE_MODE"] = "is_enabled_only"
    return env


def _parse_semver(tag: str) -> tuple[int, ...]:
    cleaned = tag.strip().lstrip("vV").split("-", 1)[0]
    parts = []
    for p in cleaned.split("."):
        try:
            parts.append(int(p))
        except ValueError:
            parts.append(0)
    return tuple(parts) or (0, 0, 0)


def _release_asset(
    assets: list[dict[str, Any]],
    system: str,
    machine: str,
    appimage: bool,
    *,
    prefer_capsule: bool = True,
) -> tuple[str, dict[str, Any]]:
    if prefer_capsule:
        formats = {
            "windows": (("capsule_win", "windows-x64-capsule.zip"), ("capsule_win", "-capsule.zip"), ("nsis", ".exe"), ("msi", ".msi")),
            "darwin": (("capsule_macos", "macos-universal-capsule.tar.gz"), ("dmg", ".dmg")),
            "linux": (("appimage", ".appimage"),) if appimage else (("capsule_linux", "linux-x64-capsule.tar.gz"), ("deb", ".deb")),
        }
    else:
        formats = {
            "windows": (("nsis", ".exe"), ("msi", ".msi")),
            "darwin": (("dmg", ".dmg"),),
            "linux": (("appimage", ".appimage"),) if appimage else (("deb", ".deb"),),
        }
    machine = machine.lower()
    supported = {
        "amd64": {"x64", "amd64", "x86_64"}, "x86_64": {"x64", "amd64", "x86_64"},
        "arm64": {"arm64", "aarch64"}, "aarch64": {"arm64", "aarch64"},
    }.get(machine, {machine})
    architectures = {"x64", "amd64", "x86_64", "arm64", "aarch64", "i686", "x86"}
    other_os_tokens = {
        "windows": {"linux", "macos", "darwin"},
        "darwin": {"linux", "windows"},
        "linux": {"macos", "darwin", "windows"},
    }.get(system, set())
    for kind, suffix in formats.get(system, ()):
        eligible = []
        for asset in assets:
            name = str(asset.get("name", "")).lower()
            if not name.endswith(suffix) or not re.fullmatch(r"[a-z0-9_.+-]+", name):
                continue
            words = set(re.findall(r"x86_64|[a-z0-9]+", name))
            if words & other_os_tokens:
                continue
            named_arch = words & architectures
            if "universal" in words or not named_arch or supported & named_arch:
                eligible.append(asset)
        if eligible:
            return kind, next((a for a in eligible if "universal" in str(a["name"]).lower()), eligible[0])
    raise RuntimeError(f"No compatible Skyfall installer was published for {system} {machine}.")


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
    state: str = "idle"  # idle | checking | up_to_date | available | updating | ready_to_restart | ready_to_install | error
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


def _has_compatible_asset(release: dict[str, Any]) -> bool:
    assets = release.get("assets") or []
    if not isinstance(assets, list) or not assets:
        return False
    try:
        _release_asset(assets, platform.system().lower(), platform.machine(), bool(os.environ.get("APPIMAGE")))
        return True
    except RuntimeError:
        return False


async def _fetch_compatible_release(client: httpx.AsyncClient) -> dict[str, Any]:
    headers = {"Accept": "application/vnd.github+json", "User-Agent": f"Skyfall/{__version__}"}
    response = await client.get(RELEASES_API, headers=headers)
    response.raise_for_status()
    latest = response.json()
    if isinstance(latest, dict) and _has_compatible_asset(latest):
        return latest
    # Always pick the highest semver non-draft release that already has a compatible
    # installer for this OS & arch so updates jump straight to the latest version.
    try:
        list_resp = await client.get(RELEASES_LIST_API, headers=headers)
        list_resp.raise_for_status()
        items = list_resp.json()
        if isinstance(items, list):
            eligible = [
                rel
                for rel in items
                if isinstance(rel, dict)
                and not rel.get("draft")
                and not rel.get("prerelease")
                and _has_compatible_asset(rel)
            ]
            if eligible:
                eligible.sort(
                    key=lambda r: _parse_semver(str(r.get("tag_name") or "")),
                    reverse=True,
                )
                return eligible[0]
    except Exception:
        pass
    return latest if isinstance(latest, dict) else {}


def _run_git(repo: Path, args: list[str], timeout: float = 15.0) -> tuple[int, str, str]:
    try:
        extra: dict[str, Any] = {"creationflags": 0x08000000} if os.name == "nt" else {}
        r = subprocess.run(
            ["git", *args],
            cwd=str(repo),
            capture_output=True,
            text=True,
            timeout=timeout,
            env=_command_env(),
            **extra,
        )
        return r.returncode, (r.stdout or "").strip(), (r.stderr or "").strip()
    except Exception as exc:
        return 1, "", str(exc)


def _git_output(repo: Path, *args: str, timeout: float = 15.0) -> str:
    rc, output, error = _run_git(repo, list(args), timeout)
    if rc:
        raise RuntimeError(error or f"Could not run git {args[0]}.")
    return output


def _source_revision(repo: Path) -> tuple[str, str, int, str]:
    _git_output(repo, "fetch", "--quiet", "--no-tags", "origin", "main", timeout=20.0)
    head = _git_output(repo, "rev-parse", "HEAD")
    remote = _git_output(repo, "rev-parse", "origin/main")
    installed = head

    # A released binary can be installed over an older source checkout.
    # Count commits from its release tag if both revisions are on this branch.
    release_tag = f"v{__version__}"
    release_ref = f"refs/tags/{release_tag}^{{commit}}"
    rc, tag, _ = _run_git(repo, ["rev-parse", "--verify", "--quiet", release_ref])
    if rc and head != remote:
        fetched, _, _ = _run_git(repo, ["fetch", "--quiet", "--no-tags", "origin", "tag", release_tag], 15.0)
        if fetched == 0:
            rc, tag, _ = _run_git(repo, ["rev-parse", "--verify", "--quiet", release_ref])
    if (
        rc == 0
        and _run_git(repo, ["merge-base", "--is-ancestor", head, tag])[0] == 0
        and _run_git(repo, ["merge-base", "--is-ancestor", tag, remote])[0] == 0
    ):
        installed = tag

    behind = int(_git_output(repo, "rev-list", "--count", f"{installed}..{remote}"))
    summary = _git_output(repo, "log", "-1", "--pretty=%s", remote) if behind else ""
    return installed, remote, behind, summary


class SkyfallUpdater:
    """Manages automatic background checks, manual checks, and internal updates."""

    def __init__(self) -> None:
        self.repo_root = None if os.environ.get("APPIMAGE") or getattr(sys, "frozen", False) else locate_repo_root()
        desktop = os.environ.get("SKYFALL_UPDATE_BIN")
        if self.repo_root and desktop and not os.environ.get("SKYFALL_REPO_DIR"):
            target_dir = (self.repo_root / "apps" / "desktop" / "src-tauri" / "target").resolve()
            if not Path(desktop).resolve().is_relative_to(target_dir):
                # A packaged desktop can use a separately installed source Brain.
                self.repo_root = None
        self.status = UpdateStatus(
            install_kind="source" if self.repo_root else "release",
            current_version=__version__ if self.repo_root else os.environ.get("SKYFALL_DESKTOP_VERSION", __version__),
        )
        self.status.latest_version = self.status.current_version
        self._lock = asyncio.Lock()

    def _staging(self) -> Path:
        assert self.repo_root
        return self.repo_root / "apps" / "desktop" / "src-tauri" / "target" / "skyfall-update"

    def _executable(self) -> str:
        if running := (os.environ.get("APPIMAGE") or os.environ.get("SKYFALL_UPDATE_BIN")):
            return running
        if self.repo_root:
            filename = "skyfall-desktop.exe" if os.name == "nt" else "skyfall-desktop"
            return str(self._staging().parent / "release" / filename)
        return ""

    def _show_pending(self, plan: PendingUpdate) -> None:
        self.status.latest_version = plan.version
        self.status.commits_behind = 0
        if plan.kind in {"source", "appimage", "capsule_win", "capsule_macos", "capsule_linux"}:
            self.status.state = "ready_to_restart"
            self.status.summary = "Update ready to activate."
            self.status.progress_text = "Restarting Skyfall to finish the update…"
        else:
            self.status.state = "ready_to_install"
            self.status.summary = "Installer ready."
            self.status.progress_text = "Open the verified installer to finish the update."

    async def check(self, *, on_progress: ProgressCallback | None = None) -> UpdateStatus:
        async with self._lock:
            return await self._check_locked(on_progress)

    async def _check_locked(self, on_progress: ProgressCallback | None) -> UpdateStatus:
        plan = read_pending(self._executable())
        if plan and plan.kind != "source" and _parse_semver(plan.version) <= _parse_semver(self.status.current_version):
            (update_dir() / "pending.json").unlink(missing_ok=True)
            plan = None
        if plan:
            self._show_pending(plan)
            error_path = update_dir() / "handoff-error.txt"
            if error_path.is_file():
                self.status.progress_text = error_path.read_text(encoding="utf-8").strip()
        if self.status.state in {"ready_to_restart", "ready_to_install"}:
            if on_progress:
                await on_progress(self.status.to_dict())
            return self.status

        self.status.state = "checking"
        self.status.error = ""
        self.status.progress_text = "Checking GitHub for updates…"
        if on_progress:
            await on_progress(self.status.to_dict())

        try:
            if self.repo_root:
                if not shutil.which("git", path=_command_env()["PATH"]):
                    raise RuntimeError("Git is needed to check this source installation.")
                installed, remote, behind, summary = await asyncio.to_thread(_source_revision, self.repo_root)
                self.status.current_commit = installed[:7]
                self.status.latest_commit = remote[:7]
                self.status.commits_behind = behind
                self.status.latest_version = __version__
                needs_rebuild = (self._staging() / "needs-rebuild").is_file()
                if behind or needs_rebuild:
                    self.status.state = "available"
                    self.status.latest_version = f"{__version__}+{remote[:7]}"
                    if needs_rebuild:
                        self.status.summary = "The previous build did not finish. Retry the update."
                    else:
                        self.status.summary = f"Update available: {summary[:100]}"
                else:
                    self.status.state = "up_to_date"
                    self.status.summary = f"Skyfall {__version__} is up to date."
            else:
                async with httpx.AsyncClient(timeout=10.0) as client:
                    release = await _fetch_compatible_release(client)
                tag = str(release.get("tag_name") or "").lstrip("vV")
                if not tag:
                    raise RuntimeError("GitHub did not return a release version.")
                self.status.release_url = str(release.get("html_url") or self.status.release_url)
                if _parse_semver(tag) > _parse_semver(self.status.current_version) and _has_compatible_asset(release):
                    self.status.state = "available"
                    self.status.latest_version = tag
                    self.status.summary = str(release.get("name") or f"Version {tag} is available.")
                else:
                    self.status.state = "up_to_date"
                    self.status.latest_version = self.status.current_version
                    self.status.summary = f"Skyfall {self.status.current_version} is up to date."
            self.status.progress_text = ""
        except Exception as exc:
            self.status.state = "error"
            self.status.error = str(exc)
            self.status.progress_text = f"Could not check for updates: {exc}"
        self.status.checked_at = time.time()
        if on_progress:
            await on_progress(self.status.to_dict())
        return self.status

    async def apply(self, *, on_progress: ProgressCallback | None = None) -> UpdateStatus:
        async with self._lock:
            await self._check_locked(on_progress)
            if self.status.state != "available":
                return self.status
            self.status.state = "updating"
            self.status.error = ""

            async def step(msg: str) -> None:
                self.status.progress_text = msg
                if on_progress:
                    await on_progress(self.status.to_dict())

            try:
                if self.repo_root:
                    plan = await self._apply_source_update(self.repo_root, step)
                else:
                    plan = await self._apply_release_update(step)
                if plan.kind not in {"capsule_win", "capsule_linux", "capsule_macos", "appimage"}:
                    await self._ensure_or_update_cua_driver(step)
                write_pending(plan)
                (update_dir() / "handoff-error.txt").unlink(missing_ok=True)
                if self.repo_root:
                    (self._staging() / "needs-rebuild").unlink(missing_ok=True)
                self._show_pending(plan)
            except Exception as exc:
                self.status.state = "error"
                self.status.error = str(exc)
                self.status.summary = "Update failed."
                self.status.progress_text = f"Update failed: {exc}"

            if on_progress:
                await on_progress(self.status.to_dict())
            return self.status

    async def _ensure_or_update_cua_driver(self, step: Callable[[str], Awaitable[None]]) -> None:
        """Install cua-driver if missing, or update it via `cua-driver update --apply` if outdated."""
        if os.environ.get("PYTEST_CURRENT_TEST"):
            return
        try:
            from .driver.cua_bridge import find_cua_driver

            exe = find_cua_driver()
            if not exe:
                await step("Installing native cua-driver for desktop clicks…")
                if os.name == "nt":
                    await self._run_step_cmd(
                        [
                            "powershell.exe",
                            "-NoProfile",
                            "-ExecutionPolicy",
                            "Bypass",
                            "-Command",
                            "irm https://cua.ai/driver/install.ps1 | iex",
                        ],
                        Path.home(),
                        timeout=120.0,
                    )
                else:
                    await self._run_step_cmd(
                        [
                            "bash",
                            "-lc",
                            "export CUA_DRIVER_RS_A11Y_ADVERTISE_MODE=is_enabled_only; "
                            "curl -fsSL https://cua.ai/driver/install.sh | bash",
                        ],
                        Path.home(),
                        timeout=120.0,
                    )
                return

            # Check if a newer cua-driver release exists before touching it
            kwargs: dict[str, Any] = {
                "capture_output": True,
                "text": True,
                "timeout": 12.0,
                "check": False,
                "env": _command_env(),
            }
            if os.name == "nt":
                kwargs["creationflags"] = 0x08000000
            res = await asyncio.to_thread(subprocess.run, [exe, "check-update", "--json"], **kwargs)
            if res.returncode == 0 and res.stdout:
                import json

                info = json.loads(res.stdout)
                if isinstance(info, dict) and info.get("update_available"):
                    latest = info.get("latest_version") or "latest"
                    await step(f"Updating cua-driver to v{latest}…")
                    await self._run_step_cmd([exe, "update", "--apply"], Path.home(), timeout=120.0)
        except Exception:
            # Never fail a Skyfall app update if optional cua-driver check is offline
            pass

    async def _run_step_cmd(self, argv: list[str], cwd: Path, timeout: float = 300.0) -> None:
        extra: dict[str, Any] = {"creationflags": 0x08000000} if os.name == "nt" else {}
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=str(cwd),
            env=_command_env(),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            **extra,
        )
        try:
            async with asyncio.timeout(timeout):
                output, error = await proc.communicate()
        except TimeoutError as exc:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
            raise RuntimeError(f"Command timed out: {' '.join(argv)}") from exc
        if proc.returncode != 0:
            diagnostics = (error or output).decode("utf-8", "replace").strip()
            tail = " | ".join(diagnostics.splitlines()[-3:])
            raise RuntimeError(f"{' '.join(argv[:2])} failed: {tail or f'exit code {proc.returncode}'}")

    async def _apply_source_update(self, repo: Path, step: Callable[[str], Awaitable[None]]) -> PendingUpdate:
        search_path = _command_env()["PATH"]
        npm = shutil.which("npm", path=search_path)
        cargo = shutil.which("cargo", path=search_path)
        if not npm or not cargo:
            missing = ", ".join(name for name, command in (("npm", npm), ("cargo", cargo)) if not command)
            raise RuntimeError(f"Skyfall needs {missing} to rebuild this source installation.")
        uv = shutil.which("uv", path=search_path)
        python_install = [uv, "pip", "install", "--python", sys.executable] if uv else [
            sys.executable, "-m", "pip", "install",
        ]
        desktop_dir = repo / "apps" / "desktop"
        tauri_dir = desktop_dir / "src-tauri"
        staging = self._staging()
        staging.mkdir(parents=True, exist_ok=True)
        marker = staging / "needs-rebuild"
        pending_rebuild = marker.exists()
        marker.touch()
        try:
            await step("Updating the source checkout…")
            await self._run_step_cmd(["git", "merge", "--ff-only", "origin/main"], repo, timeout=45.0)
        except Exception:
            if not pending_rebuild:
                marker.unlink(missing_ok=True)
            raise
        await step("Updating Skyfall Python Brain & voice runtimes…")
        try:
            await self._run_step_cmd([*python_install, "-e", ".[dev,local-stt,local-tts,screen-ocr]"], repo / "brain", timeout=240.0)
        except Exception:
            await self._run_step_cmd([*python_install, "-e", "."], repo / "brain", timeout=180.0)
        await step("Verifying offline STT & TTS models…")
        try:
            await self._run_step_cmd([sys.executable, "-m", "skyfall_brain", "download-models"], repo / "brain", timeout=600.0)
        except Exception:
            pass
        await step("Building Skyfall Desktop UI…")
        await self._run_step_cmd([npm, "ci", "--no-audit", "--no-fund"], desktop_dir, timeout=180.0)
        await self._run_step_cmd([npm, "run", "build"], desktop_dir, timeout=120.0)
        await step("Compiling updated Skyfall Desktop binary…")
        await self._run_step_cmd(
            [cargo, "build", "--release", "--features", "custom-protocol", "--target-dir", str(staging)],
            tauri_dir,
            timeout=360.0,
        )
        new_sha = await asyncio.to_thread(_git_output, repo, "rev-parse", "--short", "HEAD")
        self.status.latest_commit = new_sha
        executable = self._executable()
        candidate = staging / "release" / Path(executable).name
        if not candidate.is_file() or not Path(executable).is_file():
            raise RuntimeError("Could not find both the installed and rebuilt Skyfall executables.")
        return PendingUpdate("source", str(candidate), executable, self.status.latest_version)

    async def _apply_release_update(self, step: Callable[[str], Awaitable[None]]) -> PendingUpdate:
        executable = self._executable()
        if not executable or not Path(executable).is_file():
            raise RuntimeError("Start Skyfall from its installed application before updating it.")
        await step("Fetching latest release metadata…")
        async with httpx.AsyncClient(timeout=30.0, follow_redirects=True) as client:
            rel = await _fetch_compatible_release(client)
            assets = rel.get("assets") or []
            version = str(rel.get("tag_name") or "").lstrip("vV")
            if _parse_semver(version) <= _parse_semver(self.status.current_version):
                raise RuntimeError("GitHub no longer lists a newer release.")
            prefer_capsule = True
            if platform.system().lower() == "linux" and not os.environ.get("APPIMAGE"):
                prefer_capsule = os.access(Path(executable).parent, os.W_OK)
            kind, asset = _release_asset(
                assets,
                platform.system().lower(),
                platform.machine(),
                bool(os.environ.get("APPIMAGE")),
                prefer_capsule=prefer_capsule,
            )
            filename = str(asset["name"])
            expected = str(asset.get("digest") or "").removeprefix("sha256:").lower()
            if not re.fullmatch(r"[0-9a-f]{64}", expected):
                checksums = next((a for a in assets if a.get("name") == "SHA256SUMS"), None)
                if checksums:
                    response = await client.get(str(checksums["browser_download_url"]))
                    response.raise_for_status()
                    for line in response.text.splitlines():
                        digest, _, name = line.partition(" ")
                        if name.strip().removeprefix("*") == filename:
                            expected = digest.lower()
                            break
            if not re.fullmatch(r"[0-9a-f]{64}", expected):
                raise RuntimeError("The release has no SHA-256 checksum for this installer.")

            directory = update_dir()
            directory.mkdir(parents=True, exist_ok=True)
            dest = directory / filename
            await step(f"Downloading {filename}…")
            digest = hashlib.sha256()
            temp = None
            try:
                async with client.stream("GET", str(asset["browser_download_url"]), timeout=None) as download:
                    download.raise_for_status()
                    total_bytes = int(download.headers.get("content-length") or asset.get("size") or 0)
                    done_bytes = 0
                    last_pct = -1
                    with tempfile.NamedTemporaryFile(dir=directory, delete=False) as handle:
                        temp = Path(handle.name)
                        async for chunk in download.aiter_bytes(chunk_size=1024 * 256):
                            handle.write(chunk)
                            digest.update(chunk)
                            done_bytes += len(chunk)
                            if total_bytes > 0:
                                pct = int(done_bytes * 100 / total_bytes)
                                if pct != last_pct and (pct == 100 or pct % 4 == 0):
                                    last_pct = pct
                                    await step(
                                        f"Downloading {filename}… {done_bytes / 1_048_576:.0f} / "
                                        f"{total_bytes / 1_048_576:.0f} MB ({pct}%)"
                                    )
                if digest.hexdigest() != expected:
                    raise RuntimeError("The installer checksum did not match the release.")
                os.replace(temp, dest)
            finally:
                if temp is not None:
                    temp.unlink(missing_ok=True)
            if kind in {"capsule_win", "capsule_macos", "capsule_linux"}:
                await step(f"Unpacking update capsule v{version} (preserving models & settings)…")
                staged_dir = await asyncio.to_thread(_extract_capsule, dest, directory / f"staged-{version}")
                dest.unlink(missing_ok=True)
                return PendingUpdate(kind, str(staged_dir), executable, version)
            return PendingUpdate(kind, str(dest), executable, version)


def _extract_capsule(archive_path: Path, staged_dir: Path) -> Path:
    """Safely extract a verified capsule archive into `staged_dir` (blocking path traversal)."""
    if staged_dir.exists():
        shutil.rmtree(staged_dir)
    staged_dir.mkdir(parents=True, exist_ok=True)
    root_resolved = staged_dir.resolve()
    name = archive_path.name.lower()
    if name.endswith(".zip"):
        with zipfile.ZipFile(archive_path, "r") as zf:
            for member in zf.infolist():
                target = (staged_dir / member.filename).resolve()
                if not target.is_relative_to(root_resolved):
                    raise RuntimeError("Capsule archive contained an invalid path.")
            zf.extractall(staged_dir)
    elif name.endswith(".tar.gz") or name.endswith(".tgz"):
        with tarfile.open(archive_path, "r:gz") as tf:
            for member in tf.getmembers():
                target = (staged_dir / member.name).resolve()
                if not target.is_relative_to(root_resolved):
                    raise RuntimeError("Capsule archive contained an invalid path.")
            tf.extractall(staged_dir)
    else:
        raise RuntimeError(f"Unsupported capsule archive format: {archive_path.name}")
    return staged_dir
