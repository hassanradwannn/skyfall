import React, { useEffect, useState } from "react";
import { invoke } from "@tauri-apps/api/core";
import { Copy, Keyboard, Layers, Mic, MousePointer, Plug, RefreshCw, X } from "lucide-react";
import SKYFALL_SKILL_MD from "../../../../skills/skyfall-computer-use/SKILL.md?raw";
import { SkyfallLogo } from "../shared/SkyfallLogo";
import { CustomSelect } from "../shared/CustomSelect";
import { startWindowDrag } from "../shared/windowDrag";
import {
  AUTO_INSTALL_VENDORS,
  DEFAULT_SHORTCUTS,
  EFFORT_OPTIONS,
  PROVIDER_FAMILIES,
  STT_OPTIONS,
  TTS_OPTIONS,
  sortProvidersByReadiness,
  splitProviderSpec,
  type BubbleDuration,
  type CursorPace,
  type DiagnosticsState,
  type EffortLevel,
  type ExecutionMode,
  type LiveModelCatalog,
  type ProviderCliProgress,
  type ShortcutMap,
  type SkyfallSettings,
  type UpdaterState,
} from "../shared/protocol";

export type TabId = "providers" | "shortcuts" | "cursor" | "voice" | "agents" | "system";

interface SettingsPaneProps {
  settings: SkyfallSettings;
  diagnostics: DiagnosticsState | null;
  updater: UpdaterState | null;
  cliProgress?: ProviderCliProgress | null;
  modelCatalogs: Record<string, LiveModelCatalog>;
  initialTab?: TabId;
  connected: boolean;
  onFetchModels: (vendor: string) => void;
  onInstallCli: (vendor: string) => Promise<void>;
  onLoginCli: (vendor: string) => Promise<void>;
  onSavePatch: (patch: Record<string, unknown>) => Promise<void>;
  onCheckUpdates: () => Promise<void>;
  onApplyUpdate: () => Promise<void>;
  onRestartApp: () => Promise<void>;
  onOpenOnboarding: () => void;
  voiceModelProgress?: { active: boolean; message: string };
  onRefreshDiagnostics?: () => Promise<void>;
  onInstallVoiceModels?: () => Promise<void>;
  onTestDemo: (prompt: string) => Promise<void>;
  onClose: () => void;
}

const MODIFIER_CODES = new Set([
  "ControlLeft",
  "ControlRight",
  "ShiftLeft",
  "ShiftRight",
  "AltLeft",
  "AltRight",
  "MetaLeft",
  "MetaRight",
]);

const CODE_TO_SHORTCUT_KEY: Record<string, string> = {
  Space: "Space",
  Backquote: "Backquote",
  Minus: "Minus",
  Equal: "Equal",
  BracketLeft: "BracketLeft",
  BracketRight: "BracketRight",
  Backslash: "Backslash",
  Semicolon: "Semicolon",
  Quote: "Quote",
  Comma: "Comma",
  Period: "Period",
  Slash: "Slash",
  Enter: "Enter",
  Tab: "Tab",
  Backspace: "Backspace",
  Escape: "Escape",
  Delete: "Delete",
  Insert: "Insert",
  Home: "Home",
  End: "End",
  PageUp: "PageUp",
  PageDown: "PageDown",
  ArrowUp: "ArrowUp",
  ArrowDown: "ArrowDown",
  ArrowLeft: "ArrowLeft",
  ArrowRight: "ArrowRight",
};

function formatKeyEvent(e: KeyboardEvent): { combo?: string; hint?: string } {
  if (MODIFIER_CODES.has(e.code) || ["Control", "Shift", "Alt", "Meta"].includes(e.key)) {
    return {};
  }

  let key = "";
  if (/^Key[A-Z]$/.test(e.code)) {
    key = e.code.slice(3);
  } else if (/^Digit[0-9]$/.test(e.code)) {
    key = e.code.slice(5);
  } else if (/^F([1-9]|1[0-9]|2[0-4])$/.test(e.code)) {
    key = e.code;
  } else if (CODE_TO_SHORTCUT_KEY[e.code]) {
    key = CODE_TO_SHORTCUT_KEY[e.code];
  } else if (e.key.length === 1 && /[a-zA-Z0-9]/.test(e.key)) {
    key = e.key.toUpperCase();
  } else {
    return { hint: `Unsupported key (${e.code || e.key}). Try a letter, number, Space, or F-key.` };
  }

  const mods: string[] = [];
  if (e.ctrlKey) mods.push("Control");
  if (e.altKey) mods.push("Alt");
  if (e.shiftKey) mods.push("Shift");
  if (e.metaKey) mods.push("Super");

  const isFunctionKey = /^F([1-9]|1[0-9]|2[0-4])$/.test(key);
  if (mods.length === 0 && !isFunctionKey) {
    return { hint: "Include a modifier (Ctrl, Alt, Shift, or Super), or press Esc to cancel." };
  }

  return { combo: [...mods, key].join("+") };
}

export const SettingsPane: React.FC<SettingsPaneProps> = ({
  settings,
  diagnostics,
  updater,
  cliProgress,
  modelCatalogs,
  initialTab = "providers",
  connected,
  onFetchModels,
  onInstallCli,
  onLoginCli,
  onSavePatch,
  onCheckUpdates,
  onApplyUpdate,
  onRestartApp,
  onOpenOnboarding,
  voiceModelProgress,
  onRefreshDiagnostics,
  onInstallVoiceModels,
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
  const resolvedSelectedModel = (() => {
    const raw = parsed.model;
    if (!raw) return modelOptions[0]?.id || "";
    if (modelOptions.some((m) => m.id === raw)) return raw;
    const stripped = raw.replace(/-(?:xhigh|high|medium|med|low|max|minimal)$/i, "");
    const byStripped = modelOptions.find((m) => m.id.toLowerCase() === stripped.toLowerCase());
    if (byStripped) return byStripped.id;
    const byFamily = modelOptions.find(
      (m) => m.id.toLowerCase().includes(stripped.toLowerCase()) || m.label.toLowerCase().includes(stripped.toLowerCase()),
    );
    return byFamily ? byFamily.id : raw;
  })();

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
  const [autostartEnabled, setAutostartEnabled] = useState<boolean>(Boolean(settings.start_on_login));
  const [autostartError, setAutostartError] = useState("");
  const [mcpConfigMode, setMcpConfigMode] = useState<"http" | "stdio">("http");
  const [showMcpToken, setShowMcpToken] = useState(false);

  const copyText = async (text: string, label: string) => {
    try {
      await navigator.clipboard.writeText(text);
      flash(`Copied ${label}`);
    } catch {
      flash(`Could not copy ${label}`);
    }
  };

  useEffect(() => {
    invoke<boolean>("get_autostart")
      .then((val) => setAutostartEnabled(Boolean(val)))
      .catch(() => {});
  }, [tab]);

  const flash = (msg: string) => {
    setSavedToast(msg);
    window.setTimeout(() => setSavedToast(""), 2200);
  };

  const sortedFamilies = sortProvidersByReadiness(PROVIDER_FAMILIES, diagnostics);
  const activeStatus = diagnostics?.providers?.[activeFamily.vendor];
  const activeNeedsCli =
    AUTO_INSTALL_VENDORS.has(activeFamily.vendor) && diagnostics !== null && !activeStatus?.ready;
  const activeCliProg = cliProgress && cliProgress.vendor === activeFamily.vendor ? cliProgress : null;
  const activeAgySignedIn =
    activeFamily.vendor === "antigravity" &&
    Boolean(activeStatus?.ready) &&
    liveCatalog?.source === "live";
  const activeAgyNeedsSignIn =
    activeFamily.vendor === "antigravity" &&
    Boolean(activeStatus?.ready) &&
    liveCatalog !== undefined &&
    liveCatalog.source !== "live";
  const showActiveCliCallout =
    activeNeedsCli ||
    activeAgyNeedsSignIn ||
    Boolean(activeCliProg && (activeCliProg.active || !activeAgySignedIn));

  const selectVendor = async (vendor: string) => {
    const fam = PROVIDER_FAMILIES.find((f) => f.vendor === vendor);
    const defaultModel = fam?.models[0]?.id || "default";
    await onSavePatch({ provider: `${vendor}:${defaultModel}` });
    if (AUTO_INSTALL_VENDORS.has(vendor) && diagnostics && !diagnostics.providers?.[vendor]?.ready) {
      flash(`Installing ${fam?.name || vendor} CLI…`);
    } else {
      flash(`Provider: ${fam?.name || vendor}`);
    }
  };

  const selectModel = async (modelId: string) => {
    await onSavePatch({ provider: `${activeFamily.vendor}:${modelId}` });
    flash(`Model: ${modelId}`);
  };

  const selectEffort = async (effort: EffortLevel) => {
    await onSavePatch({ effort });
    flash(`Effort: ${effort}`);
  };

  const applyShortcuts = async (next: ShortcutMap, changedField?: keyof ShortcutMap) => {
    setShortcutError("");
    try {
      const res = await invoke<{ ok: boolean; errors: Record<string, string> }>("update_shortcuts", {
        shortcuts: next,
      });
      if (changedField && res?.errors?.[changedField]) {
        // Restore previous valid shortcuts if the newly chosen combo itself couldn't bind
        await invoke("update_shortcuts", { shortcuts: settings.shortcuts }).catch(() => {});
        setShortcutError(res.errors[changedField]);
        return;
      }
      await onSavePatch({ shortcuts: next });
      if (res && !res.ok) {
        const msgs = Object.values(res.errors);
        setShortcutError(`Saved, but another shortcut couldn't bind: ${msgs.join("; ")}`);
      } else {
        flash("Shortcut saved");
      }
    } catch (err) {
      await invoke("update_shortcuts", { shortcuts: settings.shortcuts }).catch(() => {});
      setShortcutError(String(err));
    }
  };

  // Capture keybinds at the window level while pausing OS global shortcuts so existing bindings don't intercept
  useEffect(() => {
    if (!recordingKey) return;
    let active = true;
    invoke("pause_shortcuts").catch(() => {});

    const onKeyDown = (e: KeyboardEvent) => {
      if (!active) return;
      e.preventDefault();
      e.stopPropagation();
      e.stopImmediatePropagation();

      if (e.code === "Escape" && !e.ctrlKey && !e.altKey && !e.shiftKey && !e.metaKey) {
        active = false;
        setRecordingKey(null);
        setShortcutError("");
        invoke("update_shortcuts", { shortcuts: settings.shortcuts }).catch(() => {});
        return;
      }

      const parsedKey = formatKeyEvent(e);
      if (parsedKey.hint) {
        setShortcutError(parsedKey.hint);
        return;
      }
      if (!parsedKey.combo) return;

      const duplicate = (Object.entries(settings.shortcuts) as [keyof ShortcutMap, string][]).find(
        ([k, v]) => k !== recordingKey && v.toLowerCase() === parsedKey.combo!.toLowerCase(),
      );
      if (duplicate) {
        setShortcutError(`'${parsedKey.combo}' is already assigned to another action.`);
        return;
      }

      const targetField = recordingKey;
      active = false;
      setRecordingKey(null);
      void applyShortcuts({ ...settings.shortcuts, [targetField]: parsedKey.combo }, targetField);
    };

    window.addEventListener("keydown", onKeyDown, true);
    return () => {
      window.removeEventListener("keydown", onKeyDown, true);
      if (active) {
        invoke("update_shortcuts", { shortcuts: settings.shortcuts }).catch(() => {});
      }
    };
  }, [recordingKey, settings.shortcuts]);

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
              ["agents", "Agents / MCP", Plug],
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

              <div className="sf-field">
                <label>Provider</label>
                <CustomSelect
                  value={activeFamily.vendor}
                  placeholder="Select a provider…"
                  searchPlaceholder="Filter providers…"
                  options={sortedFamilies.map((fam) => {
                    const status = diagnostics?.providers?.[fam.vendor];
                    const fCat = modelCatalogs[fam.vendor];
                    const agyKnownLive = fam.vendor === "antigravity" && fCat?.source === "live";
                    const agyKnownSignedOut =
                      fam.vendor === "antigravity" &&
                      Boolean(status?.ready) &&
                      fCat !== undefined &&
                      fCat.source !== "live";
                    const badgeReady = agyKnownSignedOut ? false : status?.ready;
                    const detail = agyKnownLive
                      ? "Signed in (agy CLI)"
                      : agyKnownSignedOut
                        ? "Sign in required (agy CLI)"
                        : status?.detail;
                    const isRec = Boolean(badgeReady) && fam.vendor !== "fake";
                    return {
                      id: fam.vendor,
                      label: fam.name,
                      subtitle: fam.subtitle,
                      badge: status && detail ? (isRec ? `Recommended · ${detail}` : detail) : undefined,
                      badgeReady,
                    };
                  })}
                  onChange={selectVendor}
                />
                <div className="sf-hint">{activeFamily.subtitle}</div>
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
                  value={resolvedSelectedModel}
                  options={modelOptions}
                  loading={!liveCatalog}
                  searchPlaceholder="Filter models…"
                  onChange={selectModel}
                />
                {liveCatalog?.note && <div className="sf-hint">{liveCatalog.note}</div>}
                {showActiveCliCallout && (
                  <div className="sf-install-callout">
                    <strong>
                      {activeCliProg?.active
                        ? `Installing ${activeFamily.name} CLI…`
                        : activeAgyNeedsSignIn
                          ? `Sign in to ${activeFamily.name}`
                          : activeStatus?.ready
                            ? `${activeFamily.name} CLI ready`
                            : `${activeFamily.name} CLI not found on this machine.`}
                    </strong>
                    <span>
                      {activeCliProg?.message ||
                        (activeAgyNeedsSignIn
                          ? "Click Sign in to run `agy` in a terminal and connect your account."
                          : `Skyfall can automatically install ${activeFamily.name} and add it to PATH.`)}
                    </span>
                    <div className="sf-inline-row" style={{ marginTop: 8 }}>
                      {!activeStatus?.ready && (
                        <button
                          type="button"
                          className="sf-btn-primary"
                          disabled={Boolean(activeCliProg?.active)}
                          onClick={() => onInstallCli(activeFamily.vendor)}
                        >
                          {activeCliProg?.active ? "Installing…" : "Install CLI & add to PATH"}
                        </button>
                      )}
                      {(activeFamily.vendor === "antigravity" || activeFamily.vendor === "chatgpt") &&
                        activeStatus?.ready &&
                        !activeAgySignedIn && (
                          <>
                            <button
                              type="button"
                              className="sf-btn-secondary"
                              onClick={() => onLoginCli(activeFamily.vendor)}
                            >
                              Sign in
                            </button>
                            {activeFamily.vendor === "antigravity" && (
                              <button
                                type="button"
                                className="sf-btn-secondary"
                                onClick={() => onFetchModels(activeFamily.vendor)}
                              >
                                Refresh
                              </button>
                            )}
                          </>
                        )}
                    </div>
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
                    onClick={() => {
                      setShortcutError("");
                      setRecordingKey((cur) => (cur === field ? null : field));
                    }}
                  >
                    {recordingKey === field ? "Press keys… (Esc to cancel)" : settings.shortcuts[field]}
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

              <div className="sf-field">
                <label>Reply bubble duration</label>
                <div className="sf-seg">
                  {(
                    [
                      ["brief", "Brief"],
                      ["balanced", "Balanced"],
                      ["extended", "Extended"],
                    ] as [BubbleDuration, string][]
                  ).map(([id, label]) => (
                    <button
                      key={id}
                      type="button"
                      className={`sf-seg-item ${(settings.bubble_duration || "balanced") === id ? "active" : ""}`}
                      onClick={async () => {
                        await onSavePatch({ bubble_duration: id });
                        flash(`Bubble duration: ${label}`);
                      }}
                    >
                      {label}
                    </button>
                  ))}
                </div>
                <div className="sf-hint">
                  Brief (~2–9 s) · Balanced (~3–15 s) · Extended (~5–24 s). Scales with answer length; press Esc × 2 anytime to dismiss.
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
              <p className="sf-muted">Configure your microphone, local speech recognition, and optional spoken replies.</p>

              <div className="sf-field">
                <div className="sf-field-head">
                  <label>Input microphone</label>
                  {onRefreshDiagnostics && (
                    <button
                      type="button"
                      className="sf-link-btn"
                      onClick={async () => {
                        await onRefreshDiagnostics();
                        flash("Microphones refreshed");
                      }}
                    >
                      <RefreshCw size={11} />
                      <span>Refresh</span>
                    </button>
                  )}
                </div>
                <CustomSelect
                  value={settings.mic_device || "auto"}
                  searchable={(diagnostics?.mic_devices?.length ?? 0) > 5}
                  placeholder="Select microphone…"
                  options={(
                    diagnostics?.mic_devices && diagnostics.mic_devices.length > 0
                      ? diagnostics.mic_devices
                      : [{ id: "auto", label: "Auto (Recommended)", detail: "Automatically uses your best live microphone" }]
                  ).map((d) => ({
                    id: d.id,
                    label: d.label,
                    meta: d.detail,
                  }))}
                  onChange={async (val) => {
                    await onSavePatch({ mic_device: val });
                    flash("Microphone updated");
                  }}
                />
                <div className="sf-hint">
                  Auto follows your OS default microphone (e.g. your headset) and only fails over if it is unavailable. Choose a specific device to pin it.
                </div>
              </div>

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

              <label className="sf-toggle-card">
                <div>
                  <div className="sf-row-title">Auto-listen for mid-task steers</div>
                  <div className="sf-row-sub">
                    Keep the mic open while Skyfall works so you can interrupt anytime. When off, press{" "}
                    <strong>{settings.shortcuts.toggle_listen}</strong> while working to steer by voice.
                  </div>
                </div>
                <input
                  type="checkbox"
                  checked={Boolean(settings.listen_for_steers)}
                  onChange={async (e) => {
                    const next = e.target.checked;
                    await onSavePatch({ listen_for_steers: next });
                    flash(next ? "Auto-steer listening on" : "Auto-steer listening off");
                  }}
                />
              </label>

              <div className="sf-divider" />

              <div className="sf-update-box">
                <div className="sf-update-row">
                  <div>
                    <div className="sf-row-title">Offline Voice Models</div>
                    <div className="sf-row-sub">
                      {voiceModelProgress?.message ||
                        (diagnostics?.voice_models?.stt_ready && diagnostics?.voice_models?.tts_ready
                          ? "Parakeet v3 INT8 (STT) and Kokoro-82M INT8 (TTS) are installed locally."
                          : "Install bundled offline STT and TTS models for instant local voice.")}
                    </div>
                  </div>
                  {onInstallVoiceModels && (
                    <button
                      type="button"
                      className="sf-btn-secondary"
                      disabled={voiceModelProgress?.active}
                      onClick={() => onInstallVoiceModels()}
                    >
                      {voiceModelProgress?.active
                        ? "Installing…"
                        : diagnostics?.voice_models?.stt_ready && diagnostics?.voice_models?.tts_ready
                          ? "Verify"
                          : "Install models"}
                    </button>
                  )}
                </div>
                <div className="sf-diag" style={{ marginTop: 10 }}>
                  <div className="sf-diag-line">
                    <span>STT (Parakeet v3 INT8)</span>
                    <span className={`sf-prov-badge ${diagnostics?.voice_models?.stt_ready ? "ready" : ""}`}>
                      <span className={`sf-prov-dot ${diagnostics?.voice_models?.stt_ready ? "ready" : ""}`} />
                      {diagnostics?.voice_models?.stt_ready ? "Ready" : "Not installed"}
                    </span>
                  </div>
                  <div className="sf-diag-line">
                    <span>TTS (Kokoro-82M INT8)</span>
                    <span className={`sf-prov-badge ${diagnostics?.voice_models?.tts_ready ? "ready" : ""}`}>
                      <span className={`sf-prov-dot ${diagnostics?.voice_models?.tts_ready ? "ready" : ""}`} />
                      {diagnostics?.voice_models?.tts_ready ? "Ready" : "Not installed"}
                    </span>
                  </div>
                  <div className="sf-diag-line">
                    <span>Microphone backend</span>
                    <strong>{diagnostics?.mic_backend || "Browser Web Speech"}</strong>
                  </div>
                </div>
              </div>
            </div>
          )}

          {tab === "agents" && (() => {
            const mcpEnabled = Boolean(settings.mcp_http_enabled);
            const mcpPort = settings.mcp_http_port && settings.mcp_http_port !== 8766 ? settings.mcp_http_port : 8767;
            const mcpUrl = diagnostics?.mcp_http_url || `http://127.0.0.1:${mcpPort}/mcp`;
            const mcpToken = settings.mcp_token || "";
            const brainPath = diagnostics?.skyfall_brain_path || "skyfall-brain";
            const httpSnippet = JSON.stringify(
              {
                mcpServers: {
                  skyfall: {
                    url: mcpUrl,
                    headers: {
                      Authorization: `Bearer ${mcpToken || "<ENABLE_LOCAL_MCP_TO_GENERATE_TOKEN>"}`,
                    },
                  },
                },
              },
              null,
              2,
            );
            const stdioSnippet = JSON.stringify(
              {
                mcpServers: {
                  skyfall: {
                    command: brainPath,
                    args: ["mcp"],
                  },
                },
              },
              null,
              2,
            );
            const activeSnippet = mcpConfigMode === "http" ? httpSnippet : stdioSnippet;

            return (
              <div className="sf-pane">
                <h2>External Agents &amp; MCP</h2>
                <p className="sf-sub">
                  Optional loopback-only (<code>127.0.0.1</code>) Computer-Use bridge so external agents (Antigravity,
                  Claude Code, Codex, Cursor, Hermes) can delegate tasks to Skyfall or drive the screen directly.
                  Does not affect normal voice or typed commands.
                </p>

                <label className="sf-toggle-card">
                  <div>
                    <div className="sf-row-title">Enable Local MCP Server (HTTP)</div>
                    <div className="sf-row-sub">
                      Binds strictly to <code>127.0.0.1:{mcpPort}/mcp</code> with Bearer auth (never exposed to the
                      network). Off by default; <code>skyfall-brain mcp</code> stdio works on demand either way.
                    </div>
                  </div>
                  <input
                    type="checkbox"
                    checked={mcpEnabled}
                    onChange={async (e) => {
                      const next = e.target.checked;
                      await onSavePatch({ mcp_http_enabled: next });
                      flash(next ? "Local MCP server enabled" : "Local MCP server stopped");
                    }}
                  />
                </label>

                {diagnostics?.mcp_http_error && <div className="sf-err">{diagnostics.mcp_http_error}</div>}

                <div className="sf-update-box" style={{ marginTop: 12 }}>
                  <div className="sf-diag">
                    <div className="sf-diag-line">
                      <span>Local HTTP endpoint</span>
                      <span className={`sf-prov-badge ${diagnostics?.mcp_http_running ? "ready" : ""}`}>
                        <span className={`sf-prov-dot ${diagnostics?.mcp_http_running ? "ready" : ""}`} />
                        {diagnostics?.mcp_http_running ? `Listening (${mcpUrl})` : "Off"}
                      </span>
                    </div>
                    <div className="sf-diag-line">
                      <span>Stdio command</span>
                      <strong style={{ fontSize: 11, opacity: 0.85 }}>{brainPath} mcp</strong>
                    </div>
                  </div>

                  {mcpToken && (
                    <div className="sf-field" style={{ marginTop: 12, marginBottom: 0 }}>
                      <label className="sf-label">Local Bearer Token</label>
                      <div className="sf-inline-row">
                        <input
                          className="sf-input"
                          readOnly
                          type={showMcpToken ? "text" : "password"}
                          value={mcpToken}
                        />
                        <button
                          type="button"
                          className="sf-btn-secondary"
                          onClick={() => setShowMcpToken((v) => !v)}
                        >
                          {showMcpToken ? "Hide" : "Show"}
                        </button>
                        <button
                          type="button"
                          className="sf-btn-secondary"
                          onClick={() => copyText(mcpToken, "Bearer token")}
                        >
                          <Copy size={13} />
                        </button>
                        <button
                          type="button"
                          className="sf-btn-secondary"
                          onClick={async () => {
                            await onSavePatch({ regenerate_mcp_token: true });
                            flash("Regenerated MCP token");
                          }}
                        >
                          Rotate
                        </button>
                      </div>
                    </div>
                  )}
                </div>

                <div className="sf-field" style={{ marginTop: 14 }}>
                  <div className="sf-label-row">
                    <label className="sf-label">MCP Client Configuration</label>
                    <div className="sf-inline-row" style={{ gap: 6 }}>
                      <button
                        type="button"
                        className={mcpConfigMode === "http" ? "sf-btn-primary" : "sf-btn-secondary"}
                        style={{ padding: "4px 10px", fontSize: 11 }}
                        onClick={() => setMcpConfigMode("http")}
                      >
                        Local HTTP
                      </button>
                      <button
                        type="button"
                        className={mcpConfigMode === "stdio" ? "sf-btn-primary" : "sf-btn-secondary"}
                        style={{ padding: "4px 10px", fontSize: 11 }}
                        onClick={() => setMcpConfigMode("stdio")}
                      >
                        Stdio
                      </button>
                    </div>
                  </div>
                  <pre
                    style={{
                      margin: "6px 0 8px",
                      padding: "10px 12px",
                      borderRadius: 8,
                      background: "rgba(0,0,0,0.35)",
                      border: "1px solid rgba(255,255,255,0.08)",
                      fontSize: 11,
                      lineHeight: 1.45,
                      overflowX: "auto",
                      color: "#d6e0f0",
                    }}
                  >
                    {activeSnippet}
                  </pre>
                  <div className="sf-inline-row">
                    <button
                      type="button"
                      className="sf-btn-secondary"
                      onClick={() => copyText(activeSnippet, "MCP config")}
                    >
                      Copy MCP Config
                    </button>
                    <button
                      type="button"
                      className="sf-btn-secondary"
                      onClick={() => copyText(SKYFALL_SKILL_MD, "Agent Skill (SKILL.md)")}
                    >
                      Copy Agent Skill (SKILL.md)
                    </button>
                  </div>
                </div>
              </div>
            );
          })()}

          {tab === "system" && (
            <div className="sf-pane">
              <h2>Updates & System</h2>

              <label className="sf-toggle-card">
                <div>
                  <div className="sf-row-title">Start Skyfall on login</div>
                  <div className="sf-row-sub">
                    Automatically launches Skyfall in the background when you sign in (Windows, Linux, macOS).
                  </div>
                </div>
                <input
                  type="checkbox"
                  checked={autostartEnabled}
                  onChange={async (e) => {
                    const want = e.target.checked;
                    setAutostartError("");
                    setAutostartEnabled(want);
                    try {
                      const actual = await invoke<boolean>("set_autostart", { enabled: want });
                      setAutostartEnabled(Boolean(actual));
                      await onSavePatch({ start_on_login: Boolean(actual) });
                      flash(actual ? "Starts on login" : "Login startup disabled");
                    } catch (err) {
                      setAutostartEnabled(!want);
                      setAutostartError(String(err));
                    }
                  }}
                />
              </label>
              {autostartError && <div className="sf-err">{autostartError}</div>}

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
