import asyncio
import sqlite3
from types import SimpleNamespace

import pytest

from skyfall_brain import loop as runtime, workflow_runtime
from skyfall_brain.commands import Command
from skyfall_brain.driver.cua_bridge import CuaDriverBridge
from skyfall_brain.learning import LessonView, WorkflowLesson, control_at
from skyfall_brain.memory import LocalMemory, SavedMemory, lesson_start
from skyfall_brain.types import ActionResult, ElementInfo, FocusedWindow, FocusHandoff, WindowIdentity

from test_batching import LEFT, RIGHT, setup


@pytest.mark.asyncio
async def test_local_aliases_survive_restart_deduplicate_and_read_only_matches(tmp_path, monkeypatch):
    path = tmp_path / "memory.sqlite3"
    memory = LocalMemory(path)
    await memory.ready()
    assert not path.exists()
    await memory.save("uni folder", "path", {"path": str(tmp_path)})
    await memory.save("university files", "path", {"path": str(tmp_path)})
    await memory.save("Project chat", "chat", {"app": "Teams", "title": "Project",
                                              "url": "https://teams.microsoft.com/l/chat/fixture/conversations"})
    await memory.save("Chess", "url", {"app": "Brave", "url": "https://chess.com"})
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT COUNT(*) FROM destinations").fetchone() == (3,)
    reopened = LocalMemory(path)
    await reopened.ready()
    loaded = []
    original = reopened._get_many

    def tracked(keys):
        loaded.append(keys)
        return original(keys)

    monkeypatch.setattr(reopened, "_get_many", tracked)
    assert await reopened.invocation("watch a video") == (None, "")
    assert await reopened.references("save this video") == []
    assert loaded == []
    path_record, _ = await reopened.invocation("open my uni folder")
    assert path_record.value == {"path": str(tmp_path)}
    assert loaded == [["uni folder"]]
    records = await reopened.references("attach the latest PDF from my uni folder to project chat")
    assert {entry.name for entry in records} == {"uni folder", "Project chat"}
    assert loaded[-1] == ["uni folder", "project chat"]
    with pytest.raises(ValueError, match="already exists"):
        await reopened.save("chess", "url", {"url": "https://example.com"})
    await reopened.save("chess", "url", {"url": "https://example.com"}, replace=True)
    assert (await reopened.undo("chess")).value["app"] == "Brave"


@pytest.mark.asyncio
async def test_optional_recents_are_bounded_expiring_and_separate_from_aliases(tmp_path):
    memory = LocalMemory(tmp_path / "memory.sqlite3")
    record = await memory.save("main chat", "chat", {"app": "Teams", "title": "Main"})
    await memory.record_recent(record)
    assert await memory.recall("chat", (0, 30)) == []
    await memory.recent_policy(True)
    for n in range(29):
        await memory.record_recent(SavedMemory(str(n), "chat", {"app": "Teams", "title": str(n)}))
    await memory.record_recent(SavedMemory("28", "chat", {"app": "Teams", "title": "28"}))
    with sqlite3.connect(memory.path) as db:
        assert db.execute("SELECT COUNT(*) FROM recents").fetchone() == (25,)
        db.execute("UPDATE recents SET used=0")
    assert await memory.recall("chat", (0, 30)) == []
    await memory.recent_policy(None)
    assert (await memory.get("main chat")).value["title"] == "Main"


@pytest.mark.parametrize("phrase", ["watch a video", "watch and learn from this video", "open YouTube and watch and learn",
                                     "watch and learn how to change a tire", "save this as receipt upload"])
def test_ordinary_phrases_cannot_arm_teaching(phrase):
    assert lesson_start(phrase) is None


@pytest.mark.asyncio
async def test_teaching_admission_never_runs_on_steers_or_ordinary_watch_and_save(monkeypatch, tmp_path):
    sky, _, provider = setup(monkeypatch, ["done\n", "done\n"])
    sky.workflows.memory = LocalMemory(tmp_path / "memory.sqlite3")
    await sky.handle_utterance("watch this video")
    await sky.handle_utterance("save this as receipt upload")
    assert provider.displays == ["1", "1"]
    assert not sky.workflows.memory.path.exists()
    assert sky.workflows.lesson is None

    exporting = asyncio.Event()
    release = asyncio.Event()
    received = []

    async def ordinary(text, *, first_local_command=False, **_):
        received.append((text, first_local_command))
        exporting.set()
        await release.wait()

    async def steer(text):
        received.append((text, "steer"))

    monkeypatch.setattr(sky, "_run_utterance", ordinary)
    monkeypatch.setattr(sky, "steer", steer)
    task = sky.start_utterance_background("export the PDF")
    await exporting.wait()
    assert sky.start_utterance_background("save this as receipt upload") is task
    assert sky.start_utterance_background("watch and learn this workflow") is task
    await asyncio.sleep(0)
    release.set()
    await task
    assert received == [("export the PDF", True), ("save this as receipt upload", "steer"),
                        ("watch and learn this workflow", "steer")]


@pytest.mark.asyncio
async def test_explicit_lesson_saves_and_escape_discards_without_inference(monkeypatch, tmp_path):
    sky, _, provider = setup(monkeypatch, [])
    sky.workflows.memory = LocalMemory(tmp_path / "memory.sqlite3")
    closed = []

    async def lesson_start_fixture(lesson):
        lesson.driver.connected = True
        lesson.steps = [{"action": "click", "app": "Fixture", "window": "Report", "role": "button", "label": "Export"}]

    async def lesson_close_fixture(lesson):
        closed.append(lesson.goal)

    monkeypatch.setattr(workflow_runtime.WorkflowLesson, "start", lesson_start_fixture)
    monkeypatch.setattr(workflow_runtime.WorkflowLesson, "close", lesson_close_fixture)
    await sky.handle_utterance("watch and learn how I export reports")
    assert sky.workflows.lesson is not None
    await sky.handle_utterance("save this as report export")
    saved = await sky.workflows.memory.get("report export")
    assert saved.value["steps"][0]["label"] == "Export"
    assert sky.workflows.lesson is None
    await sky.handle_utterance("watch and learn this workflow")
    await sky.cancel("rust_double_escape")
    assert sky.workflows.lesson is None
    assert provider.displays == []
    assert sky.workflows.memory.names() == ["report export"]
    await asyncio.sleep(0)
    assert len(closed) == 2


@pytest.mark.asyncio
async def test_explicit_website_shortcut_bypasses_model_but_glides(monkeypatch, tmp_path):
    sky, driver, provider = setup(monkeypatch, [], displays=[LEFT, RIGHT])
    monkeypatch.setattr(workflow_runtime, "list_monitors", lambda: [LEFT, RIGHT])
    sky.workflows.memory = LocalMemory(tmp_path / "memory.sqlite3")
    sky.cursor_attached = True
    sent = []
    original = driver.execute

    async def trace(cmd, *, delivery_mode):
        sent.append(cmd)
        return await original(cmd, delivery_mode=delivery_mode)

    monkeypatch.setattr(driver, "execute", trace)
    await sky.handle_utterance("When I say chess, open Brave and go to chess.com")
    await sky.handle_utterance("chess")
    assert sky.last_run_summary["model_turns"] == 0 and provider.displays == []
    assert sent[-1] == Command("open", {"target": "Brave", "glide": True, "url_in_app": "https://chess.com"})
    assert driver.timeline == ["open", "glide"]
    assert sky._active_monitor == 2


@pytest.mark.asyncio
async def test_website_shortcut_without_app_uses_system_browser(monkeypatch, tmp_path):
    sky, driver, provider = setup(monkeypatch, [], displays=[LEFT, RIGHT])
    sky.workflows.memory = LocalMemory(tmp_path / "memory.sqlite3")
    sent = []
    original = driver.execute

    async def trace(cmd, *, delivery_mode):
        sent.append(cmd)
        return await original(cmd, delivery_mode=delivery_mode)

    monkeypatch.setattr(driver, "execute", trace)
    await sky.handle_utterance("When I say chess, open chess.com")
    await sky.handle_utterance("chess")
    assert sky.last_run_summary["model_turns"] == 0 and provider.displays == []
    assert sent[-1] == Command("open", {"target": "https://chess.com", "glide": True})


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", ["win32", "linux", "darwin"])
async def test_chosen_browser_keeps_its_url_on_every_backend(monkeypatch, platform):
    from skyfall_brain.driver import cua_bridge

    driver = CuaDriverBridge(dry_fallback=True)
    driver.connected = True
    driver._tool_props["launch_app"] = {"additional_arguments", "path"}
    executable = r"C:\Program Files\Browser\brave.exe"
    monkeypatch.setattr(cua_bridge.windows_apps, "browser_executable", lambda name: executable if name == "Brave" else None)
    monkeypatch.setattr(cua_bridge.shutil, "which", lambda name: "/usr/bin/brave" if name == "brave" else None)

    async def spawn(*argv, **kwargs):
        assert platform == "linux" and argv == ("/usr/bin/brave", "https://chess.com")

        async def wait():
            return 0

        return SimpleNamespace(pid=813, wait=wait)

    async def call(tool, args):
        assert tool == "launch_app"
        if platform == "win32":
            assert args.get("path") == executable and "name" not in args
        else:
            assert platform == "darwin" and args["name"] == "Brave"
        assert args["urls" if platform == "darwin" else "additional_arguments"] == ["https://chess.com"]
        if platform != "darwin":
            assert "urls" not in args
        return {"structuredContent": {"route": "native"}}

    monkeypatch.setattr(cua_bridge, "sys", SimpleNamespace(platform=platform))
    monkeypatch.setattr(driver, "call_tool", call)
    monkeypatch.setattr(cua_bridge.asyncio, "create_subprocess_exec", spawn)
    result = await driver.execute(Command("open", {"target": "Brave", "url_in_app": "https://chess.com"}),
                                  delivery_mode="foreground")
    assert result.ok


def test_lesson_binds_clicks_to_semantic_roles_and_refuses_ambiguous_names():
    view = LessonView(WindowIdentity(1, 1), "Fixture", "Project", [
        ElementInfo(1, "", "AXButton", "Open", 170, 90, 80, 25),
        ElementInfo(2, "", "panel", "Project", 160, 95, 220, 250),
    ], {WindowIdentity(1, 1)}, (0, 0, 400, 300), 0.0)
    assert control_at(view, 170, 90).label == "Open"
    view.elements.append(ElementInfo(3, "", "AXButton", "Open", 190, 210, 40, 20))
    assert control_at(view, 170, 90) is None


@pytest.mark.asyncio
async def test_teaching_an_edit_saves_an_input_parameter_without_the_value(monkeypatch):
    from dataclasses import replace

    sky, driver, _ = setup(monkeypatch, [])
    identity = WindowIdentity(3, 8)
    lesson = WorkflowLesson(driver, "Pick a report", lambda: True, sky.emit)
    field = ElementInfo(1, "live", "entry", "File name", 200, 120, 160, 24, edit_fingerprint=131)
    lesson.view = LessonView(identity, "Fixture", "Open", [field], {identity}, (0, 0, 550, 360), runtime.time.monotonic())
    lesson._clicked(200, 120, runtime.time.monotonic())
    after = replace(lesson.view, elements=[replace(field, edit_fingerprint=343)])
    lesson._check_edit(after)
    assert lesson.steps == [{"action": "input", "label": "File name", "role": "entry", "app": "Fixture",
                             "window": "Open", "input": "file name", "automation_id": ""}]


@pytest.mark.asyncio
async def test_a_successful_repair_stays_pending_until_an_explicit_save(monkeypatch, tmp_path):
    sky, _, provider = setup(monkeypatch, [])
    sky.workflows.memory = LocalMemory(tmp_path / "memory.sqlite3")
    recorded = {"goal": "Close the fixture dialog", "steps": [{
        "action": "click", "app": "Fixture", "window": "Dialog", "label": "Confirm", "role": "button",
        "expect": "dialog_closed",
    }]}
    await sky.workflows.memory.save("confirm fixture", "workflow", recorded)

    async def current():
        return {"window_id": 1, "pid": 1, "title": "Dialog", "app_name": "Fixture"}

    async def resolve(cmd, *_args, **_kwargs):
        if cmd.args["label"] == "Confirm":
            return runtime._DispatchOutcome(ok=False, detail="The label could not be located uniquely.")
        handoff = FocusHandoff("closed", FocusedWindow(WindowIdentity(1, 1), center=LEFT.center))
        return runtime._DispatchOutcome(acted=True, handoff=handoff)

    async def repair(*_):
        return "Accept", 1

    monkeypatch.setattr(sky.workflows, "_current_window", current)
    monkeypatch.setattr(sky, "_click_label", resolve)
    monkeypatch.setattr(sky.workflows, "_repair_control", repair)
    await sky.handle_utterance("run confirm fixture")
    assert sky.last_run_summary["status"] == "done" and sky.last_run_summary["model_turns"] == 1
    assert (await sky.workflows.memory.get("confirm fixture")).value == recorded
    await sky.handle_utterance("save repair for confirm fixture")
    saved = await sky.workflows.memory.get("confirm fixture")
    assert saved.revision == 2 and saved.value["steps"][0]["label"] == "Accept"
    assert provider.displays == []


@pytest.mark.asyncio
async def test_replay_resolves_current_control_positions_and_verifies_dialog_handoff(monkeypatch, tmp_path):
    sky, driver, provider = setup(monkeypatch, [], displays=[LEFT, RIGHT])
    monkeypatch.setattr(workflow_runtime, "list_monitors", lambda: [LEFT, RIGHT])
    sky.workflows.memory = LocalMemory(tmp_path / "memory.sqlite3")
    sky.cursor_attached = True
    moves = []
    original_move = sky._move_cursor

    async def move(x, y, **kwargs):
        moves.append((x, y))
        return await original_move(x, y, **kwargs)

    async def refresh():
        if driver.window_open:
            driver.active_pid = driver.active_window_id = 2
            return [{"app_name": "Fixture", "title": "Picker", "pid": 2, "window_id": 2,
                     "owner_pid": 1, "owner_window_id": 1, "x": 1000, "y": 0, "width": 1000, "height": 700}]
        driver.active_pid = driver.active_window_id = 1
        return [{"app_name": "Fixture", "title": "Report", "pid": 1, "window_id": 1,
                 "x": 0, "y": 0, "width": 1000, "height": 700}]

    async def elements():
        target = (ElementInfo(1, "c", "button", "Confirm", 1625, 388, 44, 30) if driver.window_open else
                  ElementInfo(1, "o", "button", "Open", 310, 245, 44, 30))
        driver.elements = {1: target}
        return [target]

    async def execute(cmd, *, delivery_mode):
        assert cmd.op == "press_el"
        driver.window_open = not driver.window_open
        driver.active_pid = driver.active_window_id = 2 if driver.window_open else 1
        return ActionResult(ok=True, focus_handoff=FocusHandoff(
            "opened" if driver.window_open else "closed",
            FocusedWindow(WindowIdentity(driver.active_window_id, driver.active_pid),
                          center=RIGHT.center if driver.window_open else LEFT.center),
        ))

    monkeypatch.setattr(sky, "_move_cursor", move)
    monkeypatch.setattr(driver, "refresh_windows", refresh)
    monkeypatch.setattr(driver, "refresh_elements", elements)
    monkeypatch.setattr(driver, "execute", execute)
    await sky.workflows.memory.save("report confirmation", "workflow", {"goal": "Confirm the report", "steps": [
        {"action": "click", "app": "Fixture", "window": "Report", "label": "Open", "role": "button", "expect": "owned_dialog"},
        {"action": "click", "app": "Fixture", "window": "Picker", "label": "Confirm", "role": "button", "expect": "dialog_closed"},
    ]})
    await sky.handle_utterance("run report confirmation")
    assert sky.last_run_summary["status"] == "done"
    assert sky.last_run_summary["model_turns"] == 0 and provider.displays == []
    assert moves == [(310, 245), (1625, 388)] and sky._active_monitor == 1


@pytest.mark.asyncio
async def test_idle_recovers_main_display_without_moving_the_physical_cursor(monkeypatch):
    sky, _, _ = setup(monkeypatch, ["say \"Hello.\"\ndone\n"], displays=[RIGHT, LEFT])
    monkeypatch.setattr(runtime, "IDLE_CURSOR_SECONDS", 0.025)
    events = []

    async def collect(event, data):
        events.append((event, data))

    sky.emit = collect
    sky._active_monitor = 2
    sky._last_cursor_x, sky._last_cursor_y = RIGHT.center
    sky._cursor_on_screen = True
    sky.schedule_idle_cursor()
    sky.update_voice_listening(True)
    await asyncio.sleep(0.045)
    assert events == [] and sky._active_monitor == 2
    sky.update_voice_listening(False)
    await asyncio.sleep(0.055)
    assert events == [("cursor.anchor", {"x": 500, "y": 350, "monitor": 1})]
    assert sky._active_monitor == 1 and (sky._last_cursor_x, sky._last_cursor_y) == LEFT.center
    await sky.handle_utterance("How are you?")
    assert any(name == "bubble.stream" and data.get("text") == "Hello." for name, data in events)
    assert not any(name == "cursor.move" for name, _ in events)
    sky._cancel_idle_cursor_timer()
