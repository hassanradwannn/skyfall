import shutil
import subprocess

import pytest

from skyfall_brain import updater
from skyfall_brain.update_handoff import read_pending


@pytest.fixture
def source_install(tmp_path, monkeypatch):
    if shutil.which("git") is None:
        pytest.skip("Git is required for the source updater")

    def git(cwd, *args):
        return subprocess.check_output(["git", *args], cwd=cwd, text=True, stderr=subprocess.PIPE).strip()

    origin = tmp_path / "origin.git"
    publisher = tmp_path / "publisher"
    repo = tmp_path / "installed"
    git(tmp_path, "init", "--bare", "-b", "main", str(origin))
    git(tmp_path, "clone", str(origin), str(publisher))
    git(publisher, "config", "user.name", "Skyfall Test")
    git(publisher, "config", "user.email", "test@example.invalid")

    def publish(message, content, *, tag=None):
        (publisher / "skyfall.txt").write_text(content, encoding="utf-8")
        git(publisher, "add", "skyfall.txt")
        git(publisher, "commit", "-m", message)
        if tag:
            git(publisher, "tag", tag)
        git(publisher, "push", "--tags", "origin", "main")
        return git(publisher, "rev-parse", "HEAD")

    old = publish("Old checkout", "old\n")
    git(tmp_path, "clone", str(origin), str(repo))
    release = publish("Installed release", "released\n", tag=f"v{updater.__version__}")
    (repo / "skyfall.txt").write_text("local changes\n", encoding="utf-8")
    monkeypatch.setattr(updater, "locate_repo_root", lambda: repo)
    return repo, old, release, publish


async def test_running_release_is_not_offered_again_over_an_older_checkout(source_install, monkeypatch):
    repo, old, release, _ = source_install
    manager = updater.SkyfallUpdater()

    async def unexpected(*args):
        pytest.fail("Updater should not change an already current installation")

    monkeypatch.setattr(manager, "_apply_source_update", unexpected)
    status = await manager.apply()
    assert status.state == "up_to_date"
    assert status.current_commit == release[:7]
    assert status.commits_behind == 0
    assert updater._git_output(repo, "rev-parse", "HEAD") == old
    assert (repo / "skyfall.txt").read_text(encoding="utf-8") == "local changes\n"


async def test_new_commits_after_the_running_release_are_offered(source_install):
    _, _, release, publish = source_install
    latest = publish("A new update", "new\n")
    status = await updater.SkyfallUpdater().check()
    assert status.state == "available"
    assert status.current_commit == release[:7]
    assert status.latest_commit == latest[:7]
    assert status.commits_behind == 1


async def test_check_keeps_the_restart_action_after_a_successful_build(monkeypatch):
    monkeypatch.setattr(updater, "locate_repo_root", lambda: None)
    manager = updater.SkyfallUpdater()
    manager.status.state = "ready_to_restart"
    assert (await manager.check()).state == "ready_to_restart"


async def test_failed_source_check_does_not_report_up_to_date(source_install, monkeypatch):
    def unavailable(repo):
        raise RuntimeError("Could not reach GitHub.")

    monkeypatch.setattr(updater, "_source_revision", unavailable)
    status = await updater.SkyfallUpdater().check()
    assert status.state == "error"
    assert "Could not reach GitHub" in status.progress_text


async def test_source_update_stages_build_without_replacing_running_executable(source_install, tmp_path, monkeypatch):
    repo, _, _, publish = source_install
    latest = publish("Update the desktop", "latest\n")
    (repo / "skyfall.txt").write_text("old\n", encoding="utf-8")
    monkeypatch.setenv("SKYFALL_UPDATE_DIR", str(tmp_path / "update-state"))
    monkeypatch.delenv("SKYFALL_UPDATE_BIN", raising=False)
    monkeypatch.delenv("APPIMAGE", raising=False)
    manager = updater.SkyfallUpdater()
    executable = manager._staging().parent / "release" / (
        "skyfall-desktop.exe" if updater.os.name == "nt" else "skyfall-desktop"
    )
    executable.parent.mkdir(parents=True)
    executable.write_bytes(b"old desktop")
    run_command = manager._run_step_cmd
    real_which = updater.shutil.which
    monkeypatch.setattr(updater.shutil, "which", lambda name, **kwargs: (
        name if name in {"cargo", "npm", "uv"} else real_which(name, **kwargs)
    ))

    async def build(argv, cwd, timeout):
        if argv[0] == "git":
            await run_command(argv, cwd, timeout)
        elif argv[0] == "cargo":
            candidate = manager._staging() / "release" / executable.name
            candidate.parent.mkdir(parents=True)
            candidate.write_bytes(b"new desktop")

    monkeypatch.setattr(manager, "_run_step_cmd", build)
    assert (await manager.apply()).state == "ready_to_restart"
    assert updater._git_output(repo, "rev-parse", "HEAD") == latest
    assert (repo / "skyfall.txt").read_text(encoding="utf-8") == "latest\n"
    assert executable.read_bytes() == b"old desktop"
    plan = read_pending(str(executable))
    assert plan is not None and plan.kind == "source"
    assert (await updater.SkyfallUpdater().check()).state == "ready_to_restart"


async def test_source_updater_preserves_conflicting_local_changes(source_install, monkeypatch):
    repo, old, _, publish = source_install
    publish("Update the desktop", "latest\n")
    real_which = updater.shutil.which
    monkeypatch.setattr(updater.shutil, "which", lambda name, **kwargs: (
        name if name in {"cargo", "npm", "uv"} else real_which(name, **kwargs)
    ))
    manager = updater.SkyfallUpdater()
    assert (await manager.apply()).state == "error"
    assert updater._git_output(repo, "rev-parse", "HEAD") == old
    assert (repo / "skyfall.txt").read_text(encoding="utf-8") == "local changes\n"
