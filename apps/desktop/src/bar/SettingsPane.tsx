import React, { useEffect, useState } from "react";
import { invoke } from "@tauri-apps/api/core";
import { Keyboard, Layers, Mic, MousePointer, RefreshCw, X } from "lucide-react";
import { SkyfallLogo } from "../shared/SkyfallLogo";
import { CustomSelect } from "../shared/CustomSelect";
import { startWindowDrag } from "../shared/windowDrag";
import {
  DEFAULT_SHORTCUTS,
  EFFORT_OPTIONS,
  PROVIDER_FAMILIES,
  STT_OPTIONS,
  TTS_OPTIONS,
  splitProviderSpec,
  type CursorPace,
  type DiagnosticsState,
  type EffortLevel,
  type ExecutionMode,
  type LiveModelCatalog,
  type ShortcutMap,
  type SkyfallSettings,
  type UpdaterState,
} from "../shared/protocol";

export type TabId = "providers" | "shortcuts" | "cursor" | "voice" | "system";

interface SettingsPaneProps {
  settings: SkyfallSettings;
  diagnostics: DiagnosticsState | null;
  updater: UpdaterState | null;
  modelCatalogs: Record<string, LiveModelCatalog>;
  initialTab?: TabId;
  connected: boolean;
  onFetchModels: (vendor: string) => void;
  onSavePatch: (patch: Record<string, unknown>) => Promise<void>;
  onCheckUpdates: () => Promise<void>;
  onApplyUpdate: () => Promise<void>;
  onRestartApp: () => Promise<void>;
  onOpenOnboarding: () => void;
  onTestDemo: (prompt: string) => Promise<void>;
  onClose: () => void;
}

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
  modelCatalogs,
  initialTab = "providers",
  connected,
  onFetchModels,
  onSavePatch,
  onCheckUpdates,
  onApplyUpdate,
  onRestartApp,
  onOpenOnboarding,
  onTestDemo,
  onClose,
}) => {
  const [tab, setTab] = useState<TabId>(initialTab);
  useEffect(() => setTab(initialTab), [initialTab]);

  const parsed = splitProviderSpec(settings.provider || "antigravity:hydrogen");
  const activeFamily =
    PROVIDER_FAMILIES.find((f) => f.vendor === parsed.vendor) || PROVIDER_FAMILIES[0];
  const liveCatalog = modelCatalogs[activeFamily.vendor];
  const modelOptions = liveCatalog?.models?.length ? liveCatalog.models : activeFamily.models;

  useEffect(() => {
    if (tab === "providers") {
      onFetchModels(activeFamily.vendor);
    }
  }, [tab, activeFamily.vendor]);

  const [customModel, setCustomModel] = useState("");
  const savedAcpCommand = JSON.stringify(settings.acp_command || []);
  const [acpCommand, setAcpCommand] = useState(savedAcpCommand);
  const [acpError, setAcpError] = useState("");
  useEffect(() => setAcpCommand(savedAcpCommand), [savedAcpCommand]);
  const [keyValue, setKeyValue] = useState("");
  const [savedToast, setSavedToast] = useState("");
  const [recordingKey, setRecordingKey] = useState<keyof ShortcutMap | null>(null);
  const [shortcutError, setShortcutError] = useState("");

  const flash = (msg: string) => {
    setSavedToast(msg);
    window.setTimeout(() => setSavedToast(""), 2200);
  };

  const selectVendor = async (vendor: string) => {
    const fam = PROVIDER_FAMILIES.find((f) => f.vendor === vendor);
    const defaultModel = fam?.models[0]?.id || "default";
    await onSavePatch({ provider: `${vendor}:${defaultModel}` });
    flash(`Provider: ${fam?.name || vendor}`);
  };

  const selectModel = async (modelId: string) => {
    await onSavePatch({ provider: `${activeFamily.vendor}:${modelId}` });
    flash(`Model: ${modelId}`);
  };

  const selectEffort = async (effort: EffortLevel) => {
    await onSavePatch({ effort });
    flash(`Effort: ${effort}`);
  };

  const applyShortcuts = async (next: ShortcutMap) => {
    setShortcutError("");
    try {
      await invoke("update_shortcuts", { shortcuts: next });
      await onSavePatch({ shortcuts: next });
      flash("Shortcut saved");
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
    await applyShortcuts({ ...settings.shortcuts, [field]: combo });
  };

  return (
    <div className="sf-window sf-settings-window">
      <aside className="sf-sidebar">
        <div className="sf-sidebar-top sf-draggable" data-tauri-drag-region onMouseDown={startWindowDrag}>
          <SkyfallLogo size={20} />
          <span className="sf-brand-title" data-tauri-drag-region>Skyfall</span>
        </div>

        <nav className="sf-nav">
          {(
            [
              ["providers", "Providers", Layers],
              ["shortcuts", "Shortcuts", Keyboard],
              ["cursor", "Cursor & Mode", MousePointer],
              ["voice", "Voice", Mic],
              ["system", "Updates", RefreshCw],
            ] as [TabId, string, React.FC<{ size?: number }>][]
          ).map(([id, label, Icon]) => (
            <button
              key={id}
              type="button"
              className={`sf-nav-item ${tab === id ? "active" : ""}`}
              onClick={() => setTab(id)}
            >
              <Icon size={15} />
              <span>{label}</span>
            </button>
          ))}
        </nav>

        <div className="sf-sidebar-foot">
          <span className={`sf-conn-dot ${connected ? "online" : ""}`} />
          <span>{connected ? "Brain connected" : "Connecting…"}</span>
        </div>
      </aside>

      <section className="sf-content">
        <div className="sf-content-top sf-draggable" onMouseDown={startWindowDrag}>
          <div className="sf-drag-strip" data-tauri-drag-region>
            {savedToast && <span className="sf-toast">{savedToast}</span>}
          </div>
          <button type="button" className="sf-icon-close" onClick={onClose} aria-label="Close settings">
            <X size={15} />
          </button>
        </div>

        <div className="sf-content-scroll">
          {tab === "providers" && (
            <div className="sf-pane">
              <h2>AI Provider</h2>
              <p className="sf-muted">Choose how Skyfall plans, selects models, and tunes reasoning effort.</p>

              <div className="sf-list">
                {PROVIDER_FAMILIES.map((fam) => {
                  const isSelected = activeFamily.vendor === fam.vendor;
                  const status = diagnostics?.providers?.[fam.vendor];
                  return (
                    <button
                      key={fam.vendor}
                      type="button"
                      className={`sf-row-btn ${isSelected ? "selected" : ""}`}
                      onClick={() => selectVendor(fam.vendor)}
                    >
                      <div>
                        <div className="sf-row-title">{fam.name}</div>
                        <div className="sf-row-sub">{fam.subtitle}</div>
                      </div>
                      <div className="sf-row-right">
                        {status && (
                          <span className={`sf-prov-badge ${status.ready ? "ready" : ""}`} title={status.path || status.detail}>
                            <span className={`sf-prov-dot ${status.ready ? "ready" : ""}`} />
                            {status.detail}
                          </span>
                        )}
                        {isSelected && (
                          <span className="sf-active-tag">
                            <span className="sf-zenith-dot" />
                            Active
                          </span>
                        )}
                      </div>
                    </button>
                  );
                })}
              </div>

              <div className="sf-divider" />

              {activeFamily.vendor === "acp" && (
                <div className="sf-field">
                  <label htmlFor="acp-command">Local agent command</label>
                  <textarea
                    id="acp-command"
                    className="sf-input"
                    rows={2}
                    placeholder={'["my-agent", "acp"]'}
                    value={acpCommand}
                    onChange={(event) => { setAcpCommand(event.target.value); setAcpError(""); }}
                  />
                  <div className="sf-hint">Enter a JSON array with the executable first, followed by its arguments.</div>
                  {acpError && <div className="sf-hint" role="alert">{acpError}</div>}
                  <button type="button" className="sf-btn-secondary" onClick={async () => {
                    let args: unknown;
                    try { args = JSON.parse(acpCommand); } catch { args = null; }
                    if (!Array.isArray(args) || typeof args[0] !== "string" || !args[0].trim() ||
                        !args.every((arg) => typeof arg === "string" && !arg.includes("\0"))) {
                      setAcpError('Enter a command like ["my-agent", "acp"].');
                      return;
                    }
                    await onSavePatch({ acp_command: args });
                    setAcpError("");
                    flash("ACP command saved");
                  }}>
                    Save command
                  </button>
                </div>
              )}

              {/* Model & Reasoning Effort Controls for the selected provider */}
              <div className="sf-field">
                <div className="sf-label-row">
                  <label>Model ({activeFamily.name})</label>
                  <button
                    type="button"
                    className="sf-refresh-link"
                    onClick={() => onFetchModels(activeFamily.vendor)}
                    title="Fetch live available models from provider"
                  >
                    <RefreshCw size={11} />
                    <span>{liveCatalog?.source === "live" ? "Live · Refresh" : "Refresh"}</span>
                  </button>
                </div>
                <CustomSelect
                  value={parsed.model}
                  options={modelOptions}
                  loading={!liveCatalog}
                  onChange={selectModel}
                />
                {liveCatalog?.note && <div className="sf-hint">{liveCatalog.note}</div>}
                {activeFamily.vendor === "antigravity" && diagnostics && !diagnostics.agy_cli_path && (
                  <div className="sf-install-callout">
                    <strong>Antigravity CLI (agy) not found on this machine.</strong>
                    <span>Install it in terminal:</span>
                    <code>
                      {diagnostics.platform === "windows"
                        ? "irm https://antigravity.google/cli/install.ps1 | iex"
                        : "curl -fsSL https://antigravity.google/cli/install.sh | bash"}
                    </code>
                  </div>
                )}
                {activeFamily.vendor === "chatgpt" && diagnostics && !diagnostics.providers?.chatgpt?.ready && (
                  <div className="sf-install-callout">
                    <strong>Codex CLI not found on this machine.</strong>
                    <span>Install and sign in:</span>
                    <code>npm i -g @openai/codex && codex login</code>
                  </div>
                )}
                <div className="sf-inline-row" style={{ marginTop: 6 }}>
                  <input
                    className="sf-input"
                    placeholder={`Or enter any ${activeFamily.vendor} model ID…`}
                    value={customModel}
                    onChange={(e) => setCustomModel(e.target.value)}
                  />
                  <button
                    type="button"
                    className="sf-btn-secondary"
                    onClick={async () => {
                      if (!customModel.trim()) return;
                      await selectModel(customModel.trim());
                      setCustomModel("");
                    }}
                  >
                    Use
                  </button>
                </div>
              </div>

              {activeFamily.supportsEffort && (
                <div className="sf-field">
                  <label>Reasoning effort</label>
                  <div className="sf-seg">
                    {EFFORT_OPTIONS.map((opt) => (
                      <button
                        key={opt.id}
                        type="button"
                        className={`sf-seg-item ${(settings.effort || "low") === opt.id ? "active" : ""}`}
                        onClick={() => selectEffort(opt.id)}
                        title={opt.hint}
                      >
                        <span>{opt.label}</span>
                      </button>
                    ))}
                  </div>
                  <div className="sf-hint">
                    {EFFORT_OPTIONS.find((o) => o.id === (settings.effort || "low"))?.hint} — Low gives the
                    fastest desktop clicks; High/Max helps with complex multi-step tasks.
                  </div>
                </div>
              )}

              {activeFamily.needsKey && (
                <div className="sf-field">
                  <label>
                    API key ({activeFamily.keyEnv}){" "}
                    {settings.api_keys_set?.[activeFamily.vendor] ? "· Saved" : ""}
                  </label>
                  <div className="sf-inline-row">
                    <input
                      type="password"
                      className="sf-input"
                      placeholder={`Paste ${activeFamily.keyEnv}…`}
                      value={keyValue}
                      onChange={(e) => setKeyValue(e.target.value)}
                    />
                    <button
                      type="button"
                      className="sf-btn-primary"
                      onClick={async () => {
                        if (!keyValue.trim()) return;
                        await onSavePatch({ api_keys: { [activeFamily.vendor]: keyValue.trim() } });
                        setKeyValue("");
                        flash("API key saved");
                        window.setTimeout(() => onFetchModels(activeFamily.vendor), 150);
                      }}
                    >
                      Save
                    </button>
                  </div>
                </div>
              )}
            </div>
          )}

          {tab === "shortcuts" && (
            <div className="sf-pane">
              <h2>Keyboard Shortcuts</h2>
              <p className="sf-muted">Click any keycap and press a new combination to update live.</p>

              <div className="sf-shortcut-item">
                <div>
                  <div className="sf-row-title">Cancel & return to idle</div>
                  <div className="sf-row-sub">Double-tap Escape anywhere to stop running tasks immediately</div>
                </div>
                <span className="sf-keycap static">Esc × 2</span>
              </div>

              {(
                [
                  ["toggle_bar", "Toggle Skyfall bar", "Open or hide the floating command bar"],
                  ["toggle_listen", "Engage listening mode", "Start or stop hands-free voice listening anywhere"],
                  ["emergency_stop", "Global emergency stop", "Hard stop shortcut from any window"],
                  ["toggle_guide", "Guide mode", "Highlight & explain without clicking"],
                  ["toggle_mode", "Background / Drive toggle", "Switch synthetic vs physical cursor"],
                ] as [keyof ShortcutMap, string, string][]
              ).map(([field, title, desc]) => (
                <div key={field} className="sf-shortcut-item">
                  <div>
                    <div className="sf-row-title">{title}</div>
                    <div className="sf-row-sub">{desc}</div>
                  </div>
                  <button
                    type="button"
                    className={`sf-keycap ${recordingKey === field ? "recording" : ""}`}
                    onClick={() => setRecordingKey(field)}
                    onKeyDown={(e) => recordingKey === field && handleKeyRecord(e, field)}
                  >
                    {recordingKey === field ? "Press keys…" : settings.shortcuts[field]}
                  </button>
                </div>
              ))}

              {shortcutError && <div className="sf-err">{shortcutError}</div>}

              <div style={{ marginTop: 14 }}>
                <button
                  type="button"
                  className="sf-btn-secondary"
                  onClick={() => applyShortcuts(DEFAULT_SHORTCUTS)}
                >
                  Reset defaults
                </button>
              </div>
            </div>
          )}

          {tab === "cursor" && (
            <div className="sf-pane">
              <h2>Cursor & Mode</h2>
              <p className="sf-muted">
                Stalkless precision pointer with a subtle blue glow when working. Foreground prompts are
                spoken and shown inside the black bubble for hands-free voice approval.
              </p>

              <div className="sf-field">
                <label>Execution mode</label>
                <div className="sf-seg">
                  {(["background", "drive", "guide", "dry-run"] as ExecutionMode[]).map((m) => (
                    <button
                      key={m}
                      type="button"
                      className={`sf-seg-item ${settings.mode === m ? "active" : ""}`}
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
                <label>Cursor glide speed</label>
                <div className="sf-seg">
                  {(["deliberate", "balanced", "fastest"] as CursorPace[]).map((p) => (
                    <button
                      key={p}
                      type="button"
                      className={`sf-seg-item ${settings.cursor_pace === p ? "active" : ""}`}
                      onClick={async () => {
                        await onSavePatch({ cursor_pace: p });
                        flash(`Speed: ${p}`);
                      }}
                    >
                      {p[0].toUpperCase() + p.slice(1)}
                    </button>
                  ))}
                </div>
              </div>

              <label className="sf-toggle-card">
                <div>
                  <div className="sf-row-title">Ask by voice before foreground</div>
                  <div className="sf-row-sub">
                    When a target blocks background clicks, Skyfall asks inside its bubble so you can say
                    “Allow”.
                  </div>
                </div>
                <input
                  type="checkbox"
                  checked={settings.ask_before_foreground}
                  onChange={(e) => onSavePatch({ ask_before_foreground: e.target.checked })}
                />
              </label>

              <div className="sf-inline-row" style={{ marginTop: 12 }}>
                <button
                  type="button"
                  className="sf-btn-secondary"
                  onClick={() => onTestDemo("How are you doing?")}
                >
                  Preview cursor & bubble
                </button>
                <button
                  type="button"
                  className="sf-btn-secondary"
                  onClick={() => onTestDemo("show me where to click in guide mode")}
                >
                  Preview Guide ink
                </button>
              </div>
            </div>
          )}

          {tab === "voice" && (
            <div className="sf-pane">
              <h2>Voice & Audio</h2>
              <p className="sf-muted">Configure local speech recognition and optional spoken replies.</p>

              <div className="sf-field">
                <label>Speech-to-text (STT)</label>
                <CustomSelect
                  value={settings.stt}
                  searchable={false}
                  options={STT_OPTIONS.map((o) => ({ id: o.id, label: o.label }))}
                  onChange={async (val) => {
                    await onSavePatch({ stt: val });
                    flash("STT updated");
                  }}
                />
              </div>

              <div className="sf-field">
                <label>Spoken replies (TTS)</label>
                <CustomSelect
                  value={settings.tts}
                  searchable={false}
                  options={TTS_OPTIONS.map((o) => ({ id: o.id, label: o.label }))}
                  onChange={async (val) => {
                    await onSavePatch({ tts: val, speak_replies: val !== "none" });
                    flash("TTS updated");
                  }}
                />
              </div>

              <div className="sf-field">
                <label>Language (ISO 639-1, blank for auto)</label>
                <input
                  className="sf-input"
                  placeholder="auto (en, ar, es, fr, de, ja…)"
                  value={settings.stt_language}
                  onChange={(e) => onSavePatch({ stt_language: e.target.value })}
                />
              </div>
            </div>
          )}

          {tab === "system" && (
            <div className="sf-pane">
              <h2>Updates & System</h2>

              <label className="sf-toggle-card">
                <div>
                  <div className="sf-row-title">Check for updates automatically</div>
                  <div className="sf-row-sub">Checks GitHub on startup and every 12 hours without interrupting.</div>
                </div>
                <input
                  type="checkbox"
                  checked={settings.auto_check_updates ?? true}
                  onChange={(e) => onSavePatch({ auto_check_updates: e.target.checked })}
                />
              </label>

              <div className="sf-update-box">
                <div className="sf-update-row">
                  <div>
                    <div className="sf-row-title">
                      Skyfall v{updater?.current_version || "0.2.6"}
                      {updater?.current_commit ? ` (${updater.current_commit})` : ""}
                    </div>
                    <div className="sf-row-sub">
                      {updater?.progress_text || updater?.summary || "Ready to check for updates."}
                    </div>
                  </div>
                  <button
                    type="button"
                    className="sf-btn-secondary"
                    disabled={updater?.state === "checking" || updater?.state === "updating"}
                    onClick={onCheckUpdates}
                  >
                    {updater?.state === "checking" ? "Checking…" : "Check now"}
                  </button>
                </div>

                {updater?.state === "available" && (
                  <div style={{ marginTop: 10 }}>
                    <button type="button" className="sf-btn-primary" onClick={onApplyUpdate}>
                      Install update
                    </button>
                  </div>
                )}

                {updater?.state === "ready_to_restart" && (
                  <div style={{ marginTop: 10 }}>
                    <button type="button" className="sf-btn-primary" onClick={onRestartApp}>
                      Restart Skyfall
                    </button>
                  </div>
                )}
                {updater?.state === "ready_to_install" && (
                  <div style={{ marginTop: 10 }}>
                    <button type="button" className="sf-btn-primary" onClick={onRestartApp}>
                      Open installer
                    </button>
                  </div>
                )}
              </div>

              <div className="sf-divider" />

              <div className="sf-diag">
                <div className="sf-diag-line">
                  <span>cua-driver engine</span>
                  <strong>{diagnostics?.driver_connected ? "Active" : "Simulated"}</strong>
                </div>
                <div className="sf-diag-line">
                  <span>Antigravity CLI</span>
                  <strong>{diagnostics?.agy_cli_path ? "Detected" : "Not on PATH"}</strong>
                </div>
                <div className="sf-diag-line">
                  <span>Platform</span>
                  <strong>{diagnostics?.platform || "detecting…"}</strong>
                </div>
              </div>

              <div style={{ marginTop: 14 }}>
                <button type="button" className="sf-btn-secondary" onClick={onOpenOnboarding}>
                  Run onboarding again
                </button>
              </div>
            </div>
          )}
        </div>
      </section>
    </div>
  );
};
