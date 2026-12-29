---
name: skyfall-computer-use
description: Control or visually inspect the user's live desktop (Windows, Linux, macOS) through an already-running Skyfall instance via MCP — either delegating multi-step visual tasks to Skyfall's own AI backend (skyfall_do) or directly observing and driving the screen yourself (skyfall_observe + skyfall_act + skyfall_guide).
---

# Skyfall Computer Use (MCP)

Use this skill when the user wants you to inspect, point at, or operate applications on their desktop using their running **Skyfall** stack (`cua-driver` + animated Cloud Cursor + Guide Mode + multi-monitor capture + `Esc × 2` user safety stop).

Skyfall stays strictly loopback-only (`127.0.0.1`). Normal voice/typed Skyfall commands and the user's configured backend (e.g. `agy` CLI) continue working independently, and the user can press **`Esc × 2`** at any time to immediately stop any agent action.

---

## 1. Choosing Between Delegation vs. Direct Control

**Always honor the user's explicit instruction first:**

1. **User asks to delegate to Skyfall** (e.g., *"tell Skyfall to…"*, *"delegate this to Skyfall"*, *"have Skyfall handle…"*):
   - Call **`skyfall_do(goal=...)`**.
   - Skyfall's own configured AI backend (`agy` CLI / Codex / etc.) runs the full multi-step visual loop and reports back the final outcome (`replies`, `actions`, `steps`).
   - Use **`skyfall_steer(instruction=...)`** to redirect an active delegated run mid-task, **`skyfall_status()`** to check progress, and **`skyfall_stop()`** to cancel.
2. **User asks YOU to do it directly** (e.g., *"do it yourself"*, *"click X yourself"*, *"look at my screen and verify…"*, *"inspect the UI directly"*):
   - Call **`skyfall_observe()`** to receive the live screenshot + windows + monitors + cursor `(x, y)` + fresh `#N` accessibility elements.
   - Call **`skyfall_act(actions=[...], observe_after=true)`** to execute batched clicks, typing, scrolling, zooming, or app opens directly through Skyfall's `cua-driver` + Cloud Cursor — with **zero** second LLM call inside Skyfall.
3. **User asks to point / show / explain without clicking** (e.g., *"show me where that button is"*, *"highlight the export menu"*):
   - Call **`skyfall_observe()`**, then **`skyfall_guide(annotations=[...])`** (`point`, `circle`, `arrow`, `highlight`, `clear`) and optionally **`skyfall_say(text=...)`**. Never click in Guide requests.
4. **When the user does not specify how to execute:**
   - **Prefer `skyfall_do`** for open-ended, multi-step UI workflows (playing a game, navigating unfamiliar apps, filling multi-dialog wizards) or whenever you are running without vision input (text-only / messaging agent).
   - **Prefer `skyfall_observe` + `skyfall_act`** when you have vision and can ground an exact batch in the current screen.

---

## 2. Coordinate System, Multi-Monitor & Batching Rules (Direct CUA)

- **Cyan `0..1000` grid:** By default `skyfall_observe(include_grid=true)` overlays a labeled cyan `0..1000` coordinate grid along all four edges of the active monitor (`(0, 0)` = top-left, `(1000, 1000)` = bottom-right). Read coordinates straight off the grid — Skyfall maps them cleanly to exact OS pixels across DPI/Retina displays.
- **High-res escalation:** Pass `high_res: true` to `skyfall_observe` (2560 px) if icons or dense IDE/spreadsheet text are tiny.
- **Glide and click in one action.** Use `click X Y left`, `click X Y middle`, or `click X Y left shift` / `ctrl` / `cmd` for a known target. Skyfall glides at the configured pace and clicks on arrival (holding any specified modifier). Use `move X Y` for cursor motion on its own.
- **Simplest direct path & multi-target batching.** Prefer direct buttons (`×`, tabs, controls) and native keyboard shortcuts (`ctrl+l`, `ctrl+w`, `ctrl+k`, `ctrl+f`, `ctrl+a`, `f2`, `Return`, `Escape`, etc.) over context menus or spawning a shell. When opening multiple visible links, batch `click X Y middle` (or `click X Y left ctrl`/`cmd`) directly on the source view instead of closing it and retyping paths. When acting on multiple visible files/rows, batch `click X1 Y1 left` → `click X2 Y2 left shift` (or `ctrl`/`cmd` clicks) → `press Return` / `click_label "Open"` in one call.
- **Multi-monitor switching.** `monitors` and the window list tell you where a window lives. Get a current screenshot for the target display with `skyfall_observe(monitor=N)`. Treat every pixel coordinate as belonging to that screenshot. An `open` can move the active display to the launched window. Use `observe_after: true` when a transition needs a new visual decision.
- **Batch the full grounded sequence.** Include each consecutive action whose target is visible in the same screenshot. Coordinates work for visible controls without accessibility entries. A field click, text entry, and Return belong in one batch. Preserve the action order and let Skyfall animate the cursor at the configured pace.
- **Keep the current window.** Act directly when the target app and control are visible. Reopen an app only when you need to launch, restore, or bring forward its window. When searching a list, finish any grounded selections, scroll the pane by roughly one visible page with overlap, then observe the new rows.
  ```json
  {
    "observation_id": "<id returned by skyfall_observe>",
    "actions": [
      "click 420 92 left",
      "type \"project roadmap\"",
      "press Return"
    ],
    "observe_after": true
  }
  ```
  Pass the `observation_id` returned with the screenshot. Skyfall inserts a short focus-settle pause between clicks and typing. Use the final observation to verify the result or plan from the next surface.
- **Continue by exact label across a predictable transition.** For a known destination, `click_label "Open"` asks Skyfall to find a unique current control in the active window. A row and its confirmation can share a batch, with label resolution after the row click if the confirmation becomes enabled. For an unseen or ambiguous next target, finish the grounded prefix with `observe_after: true` and continue from the fresh screenshot.
- **Wait for a delayed screen change locally.** End the batch with `wait_change [MS]` and use `observe_after: true` to plan from the new screen. For an immediate menu or dialog, observe after the opening action or continue using a reliable exact label.
- **Use current accessibility IDs.** Use `press #N` or `type #N "text"` from the current snapshot. After an action changes the interface, use a grounded pixel target, an exact label, or a fresh observation for the next action.
- **Format drafts before sending.** Pass text payloads as JSON strings. Use `\n` for a line break and `\n\n` between paragraphs. Skyfall inserts those breaks with Shift+Enter. Observe the completed draft before a separate, user-requested submission.
- **Recover from the first failed action.** `skyfall_act` stops the dependent sequence and returns each attempted result. Inspect `results` and the returned observation, verify what happened, and retry the remaining steps only. If a submit or upload may already have succeeded, verify the resulting state before submitting again. `skyfall_status` and `skyfall_stop` remain available while a task is running.

### Supported `skyfall_act` DSL Lines
- `click X Y [left|right|middle] [shift|ctrl|alt|cmd]` · `click_label "exact label"` · `double X Y` · `move X Y` · `drag X1 Y1 X2 Y2`
- `scroll X Y DX DY` (negative `DY` scrolls down, e.g. `scroll 500 500 0 -480`; positive `DY` scrolls up)
- `zoom in [STEPS] [X Y]` · `zoom out [STEPS] [X Y]` · `zoom reset [X Y]`
- `type "text"` · `press KEY[+KEY]` (e.g. `press Return`, `press ctrl+l`, `press cmd+t`)
- `press #N` · `type #N "text"` · `open "App or URL"` · `monitor N` · `wait MS` · `wait_change [MS]`

### Supported `skyfall_guide` Demonstrations (Strictly Read-Only, `0..1000` Grid)

All `skyfall_guide` calls are **100% read-only** (real mouse/keyboard stay untouched) and return a paint receipt (`render_id`, `rendered`, `monitor`). Choose the demonstration matching the user's need:

- **Point at a single control:**
  ```json
  { "monitor": 1, "point": { "x": 860, "y": 42, "w": 95, "h": 28, "label": "Click Export PNG" } }
  ```
- **Demonstrate a box selection (nearest-corner animated marquee):**
  ```json
  { "monitor": 1, "box": { "x": 210, "y": 180, "w": 420, "h": 310, "start_corner": "auto", "label": "Drag to select these items" } }
  ```
- **Demonstrate dragging an item (curved arc + translucent silhouette ghost):**
  ```json
  {
    "monitor": 1,
    "drag": {
      "from": { "x": 80, "y": 210, "w": 140, "h": 36 },
      "to": { "x": 790, "y": 240, "w": 160, "h": 140 },
      "label": "Drag hero-banner.png into Release Folder"
    }
  }
  ```
- **Ordered multi-target sequence (numbered `1..N` badges + Cloud Cursor visits in order):**
  ```json
  {
    "monitor": 1,
    "sequence": {
      "targets": [
        { "x": 80, "y": 255, "w": 140, "h": 34, "label": "Select logo" },
        { "x": 800, "y": 730, "w": 145, "h": 30, "label": "Enable 2x" },
        { "x": 800, "y": 820, "w": 145, "h": 34, "label": "Publish" }
      ],
      "caption": "1. Select logo -> 2. Enable 2x -> 3. Publish"
    }
  }
  ```
- **Unordered / legacy DSL marks & clear:**
  `annotations: ["circle 500 320 45", "arrow 300 200 480 310", "highlight 200 180 140 40"]` or `annotations: ["clear"]`.
- **Walkthroughs & user-drawn mouse circles:** For multi-step procedures where later controls appear after a menu/dialog opens, guide **one visible step at a time**, wait for the user's progress signal, then call `skyfall_observe` again before showing Step 2. Check `recent_circle` in `skyfall_observe` / `skyfall_status` (12s TTL, active-window scoped) to resolve spatial references like *"this"* or *"these"*.

---

## 3. User Safety & Etiquette (Mandatory)

- **Respect `cancelled_by_user` immediately:** If any tool returns `status: "cancelled_by_user"` or `status: "denied_by_user"`, the user pressed `Esc × 2`, clicked Stop, or took over Skyfall. **Stop immediately**, report what happened, and wait for the user — never retry or fight them.
- **Respect `busy_with_user`:** If Skyfall is actively running a command the user started by voice or bar, do not override it; wait or ask the user.
- **Stay silent by default:** Leave `speak: false` on `skyfall_say` unless the user explicitly asked for spoken audio output.
- **Background vs. Drive mode:** Do not force `mode: "drive"` if the user prefers Background mode unless a surface requires foreground interaction or the user asked to drive visibly.

---

## 4. Connecting Any Agent to Skyfall MCP

Make sure the **Skyfall desktop app** is running on the same machine.

### Option A — Local HTTP MCP (Recommended for Desktop Installer Users)
1. In Skyfall, open **Settings → Agents / MCP** and toggle **Enable Local MCP Server** ON (strictly `127.0.0.1` loopback-only).
2. Click **Copy MCP Config** (or configure manually):

```json
{
  "mcpServers": {
    "skyfall": {
      "url": "http://127.0.0.1:8767/mcp",
      "headers": {
        "Authorization": "Bearer <YOUR_LOCAL_SKYFALL_MCP_TOKEN>"
      }
    }
  }
}
```

### Option B — Local Stdio MCP (Zero Extra Ports, Works Even with HTTP Toggle Off)
```json
{
  "mcpServers": {
    "skyfall": {
      "command": "skyfall-brain",
      "args": ["mcp"]
    }
  }
}
```
*(If using a bundled installer instead of `skyfall-brain` on `PATH`, copy the full executable path shown in **Settings → Agents / MCP**.)*
