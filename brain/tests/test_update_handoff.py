import hashlib
import os
from pathlib import Path

import httpx
import pytest

from skyfall_brain import update_handoff, updater
from skyfall_brain.commands import parse_line
from skyfall_brain.safety import assess
from skyfall_brain.types import ExecutionMode


@pytest.mark.parametrize("line", [
    "press Super+Alt+S",
    "press Return+Windows+Control",
    "press Command+F5",
    'open "narrator.exe"',
    'open "Orca"',
])
def test_skyfall_does_not_toggle_the_screen_reader(line):
    cmd = parse_line(line)
    assert cmd is not None
    assert assess(cmd, mode=ExecutionMode.DRIVE).decision == "deny"


def test_an_ordinary_shortcut_still_works():
    cmd = parse_line("press ctrl+t")
    assert cmd is not None
    assert assess(cmd, mode=ExecutionMode.DRIVE).decision == "allow"


def test_activate_source_replaces_the_binary_and_launches_it(tmp_path, monkeypatch):
    monkeypatch.setenv("SKYFALL_UPDATE_DIR", str(tmp_path))
    old = tmp_path / "skyfall"
    old.write_bytes(b"old")
    candidate = tmp_path / "build"
    candidate.write_bytes(b"new")
    plan = update_handoff.PendingUpdate("source", str(candidate), str(old), "1.0")
    update_handoff.write_pending(plan)
    launched = []
    monkeypatch.setattr(update_handoff.subprocess, "Popen", lambda args, **kwargs: launched.append(args))
    assert update_handoff.read_pending(str(old)) == plan
    update_handoff.activate(plan)
    assert old.read_bytes() == b"new"
    assert launched == [[str(old)]]
    assert update_handoff.read_pending(str(old)) is None


def test_failed_launch_restores_the_installed_binary(tmp_path, monkeypatch):
    monkeypatch.setenv("SKYFALL_UPDATE_DIR", str(tmp_path))
    old = tmp_path / "skyfall"
    old.write_bytes(b"old")
    candidate = tmp_path / "build"
    candidate.write_bytes(b"new")
    plan = update_handoff.PendingUpdate("source", str(candidate), str(old), "1.0")
    update_handoff.write_pending(plan)

    def failed(*args, **kwargs):
        raise OSError("Could not launch")

    monkeypatch.setattr(update_handoff.subprocess, "Popen", failed)
    with pytest.raises(OSError, match="Could not launch"):
        update_handoff.activate(plan)
    assert old.read_bytes() == b"old"
    assert update_handoff.read_pending(str(old)) == plan


def test_installer_selection_honors_install_type_and_architecture():
    assets = [{"name": name} for name in (
        "Skyfall_1.2.3_aarch64.AppImage", "Skyfall_1.2.3_amd64.AppImage",
        "Skyfall_1.2.3_amd64.deb", "Skyfall_1.2.3_universal.dmg",
    )]
    kind, asset = updater._release_asset(assets, "linux", "x86_64", True)
    assert (kind, asset["name"]) == ("appimage", "Skyfall_1.2.3_amd64.AppImage")
    assert updater._release_asset(assets, "linux", "x86_64", False)[0] == "deb"
    assert updater._release_asset(assets, "darwin", "arm64", False)[0] == "dmg"


def test_packaged_desktop_does_not_rebuild_its_external_brain_checkout(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    packaged = tmp_path / "installed" / "skyfall"
    monkeypatch.setattr(updater, "locate_repo_root", lambda: repo)
    monkeypatch.delenv("SKYFALL_REPO_DIR", raising=False)
    monkeypatch.delenv("APPIMAGE", raising=False)
    monkeypatch.setenv("SKYFALL_UPDATE_BIN", str(packaged))
    assert updater.SkyfallUpdater().status.install_kind == "release"
    monkeypatch.setenv("SKYFALL_UPDATE_BIN", str(repo / "apps/desktop/src-tauri/target/release/skyfall"))
    assert updater.SkyfallUpdater().status.install_kind == "source"


@pytest.mark.parametrize("valid", [True, False])
async def test_release_checks_bytes_before_an_installer_becomes_ready(tmp_path, monkeypatch, valid):
    monkeypatch.setenv("SKYFALL_UPDATE_DIR", str(tmp_path))
    binary = tmp_path / "skyfall-desktop.exe"
    binary.write_bytes(b"old")
    monkeypatch.setenv("SKYFALL_UPDATE_BIN", str(binary))
    monkeypatch.delenv("APPIMAGE", raising=False)
    monkeypatch.setattr(updater, "locate_repo_root", lambda: None)
    monkeypatch.setattr(updater.platform, "system", lambda: "Windows")
    monkeypatch.setattr(updater.platform, "machine", lambda: "AMD64")
    filename = "Skyfall_99.0.0_x64-setup.exe"
    artifact = b"verified installer bytes"
    digest = hashlib.sha256(artifact if valid else b"wrong").hexdigest()
    latest = {
        "tag_name": "v99.0.0", "assets": [{
            "name": filename, "digest": f"sha256:{digest}",
            "browser_download_url": "https://example.test/installer",
        }],
    }

    def respond(request):
        if request.url.host == "example.test":
            return httpx.Response(200, content=artifact)
        return httpx.Response(200, json=latest)

    real_client = httpx.AsyncClient
    monkeypatch.setattr(updater.httpx, "AsyncClient", lambda **kw: real_client(
        transport=httpx.MockTransport(respond), **kw,
    ))
    status = await updater.SkyfallUpdater().apply()
    assert binary.read_bytes() == b"old"
    if valid:
        assert status.state == "ready_to_install"
        assert Path(tmp_path / filename).read_bytes() == artifact
        assert update_handoff.read_pending(str(binary)).kind == "nsis"
    else:
        assert status.state == "error"
        assert "checksum did not match" in status.error
        assert not os.path.exists(tmp_path / filename)
        assert update_handoff.read_pending(str(binary)) is None
