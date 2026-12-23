import React, { useState } from "react";
import { invoke } from "@tauri-apps/api/core";
import {
  DEFAULT_SHORTCUTS,
  PROVIDER_PRESETS,
  STT_OPTIONS,
  TTS_OPTIONS,
  type CursorPace,
  type DiagnosticsState,
  type ExecutionMode,
  type ShortcutMap,
  type SkyfallSettings,
  type UpdaterState,
} from "../shared/protocol";

interface SettingsPaneProps {
  settings: SkyfallSettings;
  diagnostics: DiagnosticsState | null;
  updater: UpdaterState | null;
  initialTab?: TabId;
  connected: boolean;
  onSavePatch: (patch: Record<string, unknown>) => Promise<void>;
  onCheckUpdates: () => Promise<void>;
  onApplyUpdate: () => Promise<void>;
  onRestartApp: () => Promise<void>;
  onOpenOnboarding: () => void;
  onTestDemo: (prompt: string) => Promise<void>;
  onClose: () => void;
}

export type TabId = "providers" | "shortcuts" | "cursor" | "voice" | "system";

function formatKeyEvent(e: React.KeyboardEvent): string | null {
  const ignore = new Set(["Control", "Shift", "Alt", "Meta"]);
  if (ignore.has(e.key)) return null;
  const mods: string[] = [];
  if (e.ctrlKey) mods.push("Control");
  if (e.altKey) mods.push("Alt");
  if (e.shiftKey) mods.push("Shift");
  if (e.metaKey) mods.push("Super");
  if (mods.length === 0 && e.key !== "Escape") return null;

  let key = e.key;
  if (key === " ") key = "Space";
  else if (key.length === 1) key = key.toUpperCase();
  return [...mods, key].join("+");
}

export const SettingsPane: React.FC<SettingsPaneProps> = ({
  settings,
  diagnostics,
  updater,
  initialTab = "providers",
  connected,
  onSavePatch,
  onCheckUpdates,
  onApplyUpdate,
  onRestartApp,
  onOpenOnboarding,
  onTestDemo,
  onClose,
}) => {
  const [tab, setTab] = useState<TabId>(initialTab);
  React.useEffect(() => {
    setTab(initialTab);
  }, [initialTab]);
  const [customSpec, setCustomSpec] = useState("");
  const [keyVendor, setKeyVendor] = useState("gemini");
  const [keyValue, setKeyValue] = useState("");
  const [savedToast, setSavedToast] = useState("");
  const [recordingKey, setRecordingKey] = useState<keyof ShortcutMap | null>(null);
  const [shortcutError, setShortcutError] = useState("");

  const flash = (msg: string) => {
    setSavedToast(msg);
    window.setTimeout(() => setSavedToast(""), 2400);
  };

  const applyShortcuts = async (next: ShortcutMap) => {
    setShortcutError("");
    try {
      await invoke("update_shortcuts", { shortcuts: next });
      await onSavePatch({ shortcuts: next });
      flash("Shortcuts updated live");
    } catch (err) {
      setShortcutError(String(err));
    }
  };

  const handleKeyRecord = async (e: React.KeyboardEvent, field: keyof ShortcutMap) => {
    e.preventDefault();
    e.stopPropagation();
    const combo = formatKeyEvent(e);
    if (!combo) return;
    setRecordingKey(null);
    const next: ShortcutMap = { ...settings.shortcuts, [field]: combo };
    await applyShortcuts(next);
  };

  return (
    <div className="sf-modal-shell">
      <div className="sf-modal-header">
        <div className="sf-brand-row" data-tauri-drag-region style={{ flex: 1 }}>
          <div className="sf-mini-cloud" />
          <span className="sf-brand-name" data-tauri-drag-region>Skyfall Settings</span>
          {savedToast && <span className="sf-toast">{savedToast}</span>}
        </div>
        <button type="button" className="sf-close-btn" onClick={onClose} aria-label="Close settings">
          ✕
        </button>
      </div>

      <div className="sf-settings-layout">
        <nav className="sf-settings-nav">
          {(
            [
              ["providers", "Providers & Keys"],
              ["shortcuts", "Shortcuts"],
              ["cursor", "Cursor & Modes"],
              ["voice", "Voice & Audio"],
              ["system", "Updates & System"],
            ] as [TabId, string][]
          ).map(([id, label]) => (
            <button
              key={id}
              type="button"
              className={`sf-nav-btn ${tab === id ? "active" : ""}`}
              onClick={() => setTab(id)}
            >
              {label}
            </button>
          ))}
        </nav>

        <div className="sf-settings-content">
          {tab === "providers" && (
            <div className="sf-tab-pane">
              <h3>Active AI Provider</h3>
              <p className="sf-sub">
                Choose Antigravity (`agy acp`), ChatGPT (`codex`), any cloud API, or a local Ollama server.
              </p>

              <div className="sf-field">
                <label>Preset Model (`vendor:model`)</label>
                <select
                  className="sf-select"
                  value={settings.provider}
                  onChange={async (e) => {
                    await onSavePatch({ provider: e.target.value });
                    flash(`Switched to ${e.target.value}`);
                  }}
                >
                  {PROVIDER_PRESETS.map((p) => (
                    <option key={p.id} value={p.id}>
                      {p.label}
                    </option>
                  ))}
                </select>
              </div>

              <div className="sf-field">
                <label>Custom `vendor:model` Spec</label>
                <div className="sf-inline-row">
                  <input
                    className="sf-input"
                    placeholder="e.g. antigravity:neon, openrouter:google/gemini-4, ollama:qwen3-vl:4b"
                    value={customSpec}
                    onChange={(e) => setCustomSpec(e.target.value)}
                  />
                  <button
                    type="button"
                    className="sf-foot-primary"
                    onClick={async () => {
                      if (!customSpec.trim()) return;
                      await onSavePatch({ provider: customSpec.trim() });
                      flash(`Provider set to ${customSpec.trim()}`);
                      setCustomSpec("");
                    }}
                  >
                    Apply
                  </button>
                </div>
              </div>

              <div className="sf-divider" />

              <h3>API Keys (Optional)</h3>
              <p className="sf-sub">
                Not needed for Antigravity CLI, ChatGPT Codex, or local Ollama. Saved locally on this device.
              </p>
              <div className="sf-field">
                <select
                  className="sf-select"
                  value={keyVendor}
                  onChange={(e) => setKeyVendor(e.target.value)}
                >
                  <option value="gemini">Google Gemini (GEMINI_API_KEY)</option>
                  <option value="openai">OpenAI (OPENAI_API_KEY)</option>
                  <option value="anthropic">Anthropic (ANTHROPIC_API_KEY)</option>
                  <option value="openrouter">OpenRouter (OPENROUTER_API_KEY)</option>
                  <option value="deepseek">DeepSeek (DEEPSEEK_API_KEY)</option>
                  <option value="vercel">Vercel AI Gateway</option>
                  <option value="cartesia">Cartesia TTS (CARTESIA_API_KEY)</option>
                </select>
                <div className="sf-inline-row">
                  <input
                    type="password"
                    className="sf-input"
                    placeholder={`Enter ${keyVendor} API key…`}
                    value={keyValue}
                    onChange={(e) => setKeyValue(e.target.value)}
                  />
                  <button
                    type="button"
                    className="sf-foot-primary"
                    onClick={async () => {
                      if (!keyValue.trim()) return;
                      await onSavePatch({ api_keys: { [keyVendor]: keyValue.trim() } });
                      setKeyValue("");
                      flash(`Saved ${keyVendor} key`);
                    }}
                  >
                    Save Key
                  </button>
                </div>
              </div>
            </div>
          )}

          {tab === "shortcuts" && (
            <div className="sf-tab-pane">
              <h3>Global Keyboard Shortcuts</h3>
              <p className="sf-sub">Click any shortcut and press a new key combination to rebind it live.</p>

              {(
                [
                  ["toggle_bar", "Open / Focus Skyfall Bar", "Shows or hides the floating command bar anywhere"],
                  ["emergency_stop", "Emergency Stop", "Immediately cancels actions, mouse glides, and speech"],
                  ["toggle_guide", "Guide Mode", "Draws circles & arrows without clicking"],
                  ["toggle_mode", "Switch Background ↔ Drive", "Toggles synthetic cursor vs visible physical mouse"],
                ] as [keyof ShortcutMap, string, string][]
              ).map(([field, title, desc]) => (
                <div key={field} className="sf-shortcut-row">
                  <div>
                    <div className="sf-toggle-title">{title}</div>
                    <div className="sf-toggle-desc">{desc}</div>
                  </div>
                  <button
                    type="button"
                    className={`sf-keycap-btn ${recordingKey === field ? "recording" : ""}`}
                    onClick={() => setRecordingKey(field)}
                    onKeyDown={(e) => recordingKey === field && handleKeyRecord(e, field)}
                  >
                    {recordingKey === field ? "Press keys…" : settings.shortcuts[field]}
                  </button>
                </div>
              ))}

              {shortcutError && <div className="sf-err-banner">{shortcutError}</div>}

              <div className="sf-inline-row" style={{ marginTop: 12 }}>
                <button
                  type="button"
                  className="sf-foot-quiet"
                  onClick={() => applyShortcuts(DEFAULT_SHORTCUTS)}
                >
                  Reset Defaults
                </button>
              </div>
            </div>
          )}

          {tab === "cursor" && (
            <div className="sf-tab-pane">
              <h3>Cursor, Bubbles & Foreground Policy</h3>

              <div className="sf-field">
                <label>Default Execution Mode</label>
                <div className="sf-seg-row">
                  {(["background", "drive", "guide", "dry-run"] as ExecutionMode[]).map((m) => (
                    <button
                      key={m}
                      type="button"
                      className={`sf-seg-btn ${settings.mode === m ? "active" : ""}`}
                      onClick={async () => {
                        await onSavePatch({ mode: m });
                        flash(`Mode: ${m}`);
                      }}
                    >
                      {m}
                    </button>
                  ))}
                </div>
              </div>

              <div className="sf-field">
                <label>Cloud Cursor Glide Speed</label>
                <div className="sf-seg-row">
                  {(["deliberate", "balanced", "fastest"] as CursorPace[]).map((p) => (
                    <button
                      key={p}
                      type="button"
                      className={`sf-seg-btn ${settings.cursor_pace === p ? "active" : ""}`}
                      onClick={async () => {
                        await onSavePatch({ cursor_pace: p });
                        flash(`Pace: ${p}`);
                      }}
                    >
                      {p}
                    </button>
                  ))}
                </div>
              </div>

              <label className="sf-toggle-row">
                <div>
                  <div className="sf-toggle-title">Ask before switching to Foreground</div>
                  <div className="sf-toggle-desc">
                    Shows an inline Allow Once / Allow for Task pill when a window blocks background clicks.
                  </div>
                </div>
                <input
                  type="checkbox"
                  checked={settings.ask_before_foreground}
                  onChange={(e) => onSavePatch({ ask_before_foreground: e.target.checked })}
                />
              </label>

              <label className="sf-toggle-row">
                <div>
                  <div className="sf-toggle-title">Always show live typed response bubbles</div>
                  <div className="sf-toggle-desc">Displays streaming responses right next to the Cloud Cursor.</div>
                </div>
                <input
                  type="checkbox"
                  checked={settings.always_show_bubbles}
                  onChange={(e) => onSavePatch({ always_show_bubbles: e.target.checked })}
                />
              </label>

              <div className="sf-inline-row" style={{ marginTop: 10 }}>
                <button
                  type="button"
                  className="demo-btn"
                  onClick={() => onTestDemo("How are you doing?")}
                >
                  Preview Cloud Cursor + Bubble
                </button>
                <button
                  type="button"
                  className="demo-btn"
                  onClick={() => onTestDemo("show me where to click in guide mode")}
                >
                  Preview Guide Ink
                </button>
              </div>
            </div>
          )}

          {tab === "voice" && (
            <div className="sf-tab-pane">
              <h3>Voice Recognition & Spoken Replies</h3>

              <div className="sf-field">
                <label>Speech-to-Text Engine (STT)</label>
                <select
                  className="sf-select"
                  value={settings.stt}
                  onChange={async (e) => {
                    await onSavePatch({ stt: e.target.value });
                    flash("STT updated");
                  }}
                >
                  {STT_OPTIONS.map((o) => (
                    <option key={o.id} value={o.id}>
                      {o.label}
                    </option>
                  ))}
                </select>
              </div>

              <div className="sf-field">
                <label>Spoken Replies Engine (TTS)</label>
                <select
                  className="sf-select"
                  value={settings.tts}
                  onChange={async (e) => {
                    await onSavePatch({ tts: e.target.value, speak_replies: e.target.value !== "none" });
                    flash("TTS updated");
                  }}
                >
                  {TTS_OPTIONS.map((o) => (
                    <option key={o.id} value={o.id}>
                      {o.label}
                    </option>
                  ))}
                </select>
              </div>

              <div className="sf-field">
                <label>Speech Language (ISO 639-1, leave blank for Automatic)</label>
                <input
                  className="sf-input"
                  placeholder="auto (or en, ar, es, fr, de, ja, zh…)"
                  value={settings.stt_language}
                  onChange={(e) => onSavePatch({ stt_language: e.target.value })}
                />
              </div>
            </div>
          )}

          {tab === "system" && (
            <div className="sf-tab-pane">
              <h3>Updates</h3>
              <label className="sf-toggle-row">
                <div>
                  <div className="sf-toggle-title">Check for updates automatically</div>
                  <div className="sf-toggle-desc">
                    Checks GitHub on launch and every 12 hours. Never restarts while you are working.
                  </div>
                </div>
                <input
                  type="checkbox"
                  checked={settings.auto_check_updates ?? true}
                  onChange={(e) => onSavePatch({ auto_check_updates: e.target.checked })}
                />
              </label>

              <div className="sf-update-card">
                <div className="sf-update-top">
                  <div>
                    <div className="sf-toggle-title">
                      Skyfall v{updater?.current_version || "0.1.0"}
                      {updater?.current_commit ? ` (${updater.current_commit})` : ""}
                    </div>
                    <div className="sf-toggle-desc">
                      {updater?.progress_text ||
                        updater?.summary ||
                        "Click Check for Updates to check GitHub for newer builds."}
                    </div>
                  </div>
                  <span className={`sf-update-pill sf-upd-${updater?.state || "idle"}`}>
                    {updater?.state === "available"
                      ? "Update available"
                      : updater?.state === "ready_to_restart"
                        ? "Ready to restart"
                        : updater?.state === "updating"
                          ? "Updating…"
                          : updater?.state === "checking"
                            ? "Checking…"
                            : updater?.state === "error"
                              ? "Error"
                              : "Up to date"}
                  </span>
                </div>

                <div className="sf-inline-row" style={{ marginTop: 10 }}>
                  <button
                    type="button"
                    className="sf-foot-quiet"
                    disabled={updater?.state === "checking" || updater?.state === "updating"}
                    onClick={onCheckUpdates}
                  >
                    {updater?.state === "checking" ? "Checking…" : "Check for Updates"}
                  </button>

                  {updater?.state === "available" && (
                    <button type="button" className="sf-foot-primary" onClick={onApplyUpdate}>
                      Install Update Now
                    </button>
                  )}

                  {updater?.state === "ready_to_restart" && (
                    <button type="button" className="sf-foot-primary" onClick={onRestartApp}>
                      Restart Skyfall
                    </button>
                  )}
                </div>
              </div>

              <div className="sf-divider" />

              <h3>System Diagnostics</h3>
              <div className="sf-diag-list">
                <div className="sf-diag-row">
                  <span>Brain WebSocket</span>
                  <strong className={connected ? "ok" : "warn"}>{connected ? "Connected" : "Reconnecting…"}</strong>
                </div>
                <div className="sf-diag-row">
                  <span>cua-driver Background Engine</span>
                  <strong className={diagnostics?.driver_connected ? "ok" : "warn"}>
                    {diagnostics?.driver_connected ? "Active" : "Simulated (install cua-driver)"}
                  </strong>
                </div>
                <div className="sf-diag-row">
                  <span>Antigravity CLI (`agy`)</span>
                  <strong className={diagnostics?.agy_cli_path ? "ok" : "warn"}>
                    {diagnostics?.agy_cli_path || "Not found on PATH"}
                  </strong>
                </div>
                <div className="sf-diag-row">
                  <span>Platform</span>
                  <strong>{diagnostics?.platform || "detecting…"}</strong>
                </div>
              </div>

              <div className="sf-inline-row" style={{ marginTop: 16 }}>
                <button type="button" className="sf-foot-primary" onClick={onOpenOnboarding}>
                  Run Setup Onboarding Again
                </button>
              </div>
            </div>
          )}
        </div>
      </div>
    </div>
  );
};
