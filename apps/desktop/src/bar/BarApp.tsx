import React, { useEffect, useRef, useState } from "react";
import { invoke } from "@tauri-apps/api/core";
import { listen } from "@tauri-apps/api/event";
import { OnboardingFlow } from "./OnboardingFlow";
import { SettingsPane, type TabId } from "./SettingsPane";
import {
  DEFAULT_SHORTCUTS,
  type BrainEnvelope,
  type ClockTelemetry,
  type DiagnosticsState,
  type ExecutionMode,
  type SkyfallSettings,
  type UpdaterState,
} from "../shared/protocol";

type ViewMode = "bar" | "settings" | "onboarding";

const INITIAL_SETTINGS: SkyfallSettings = {
  onboarded: false,
  provider: "antigravity:hydrogen",
  mode: "background",
  cursor_pace: "balanced",
  speak_replies: false,
  stt: "parakeet:v3",
  stt_language: "",
  tts: "none",
  ask_before_foreground: true,
  always_show_bubbles: true,
  auto_check_updates: true,
  shortcuts: DEFAULT_SHORTCUTS,
};

export const BarApp: React.FC = () => {
  const [view, setView] = useState<ViewMode>(() => {
    return window.localStorage.getItem("skyfall_onboarded") === "1" ? "bar" : "onboarding";
  });
  const [settingsTab, setSettingsTab] = useState<TabId>("providers");
  const [settings, setSettings] = useState<SkyfallSettings>(INITIAL_SETTINGS);
  const [diagnostics, setDiagnostics] = useState<DiagnosticsState | null>(null);
  const [updater, setUpdater] = useState<UpdaterState | null>(null);
  const [input, setInput] = useState("");
  const [connected, setConnected] = useState(false);
  const [listening, setListening] = useState(false);
  const [lastClock, setLastClock] = useState<ClockTelemetry | null>(null);
  const [statusMsg, setStatusMsg] = useState("Background Mode · Ready");

  const inputRef = useRef<HTMLInputElement | null>(null);
  const recognitionRef = useRef<any>(null);

  // Dynamically resize the main window to match Bar vs Settings vs Onboarding
  useEffect(() => {
    if (view === "bar") {
      invoke("resize_main_window", { width: 540, height: 106 }).catch(() => {});
    } else if (view === "onboarding") {
      invoke("resize_main_window", { width: 650, height: 560 }).catch(() => {});
    } else {
      invoke("resize_main_window", { width: 700, height: 540 }).catch(() => {});
    }
  }, [view]);

  useEffect(() => {
    const unlistenBrain = listen<BrainEnvelope>("skyfall://brain-event", (ev) => {
      const msg = ev.payload;
      const d = msg.data || {};
      if (msg.type === "session.created") {
        setConnected(true);
        setStatusMsg(`${String(d.mode || "background").toUpperCase()} · ${String(d.provider || "")}`);
      } else if (msg.type === "settings.state") {
        const incoming = d as unknown as Partial<SkyfallSettings>;
        setSettings((prev) => ({
          ...prev,
          ...incoming,
          shortcuts: { ...DEFAULT_SHORTCUTS, ...(incoming.shortcuts || {}) },
        }));
        if (incoming.onboarded) {
          window.localStorage.setItem("skyfall_onboarded", "1");
          setView((cur) => (cur === "onboarding" ? "bar" : cur));
        }
        if (incoming.shortcuts) {
          invoke("update_shortcuts", {
            shortcuts: { ...DEFAULT_SHORTCUTS, ...incoming.shortcuts },
          }).catch(() => {});
        }
      } else if (msg.type === "diagnostics.state") {
        setDiagnostics(d as unknown as DiagnosticsState);
      } else if (msg.type === "updater.state") {
        setUpdater(d as unknown as UpdaterState);
      } else if (msg.type === "task.status") {
        setSettings((prev) => ({
          ...prev,
          mode: (d.mode as ExecutionMode) || prev.mode,
          provider: (d.provider as string) || prev.provider,
        }));
      } else if (msg.type === "telemetry.clock") {
        setLastClock(d as unknown as ClockTelemetry);
      } else if (msg.type === "cursor.state") {
        const lbl = String(d.label || "");
        if (lbl) setStatusMsg(lbl);
      }
    });

    const unlistenConn = listen<boolean>("skyfall://brain-connected", (ev) => {
      setConnected(Boolean(ev.payload));
    });

    const unlistenFocus = listen("skyfall://focus-bar", () => {
      setView("bar");
      window.setTimeout(() => {
        inputRef.current?.focus();
        inputRef.current?.select();
      }, 40);
    });

    const unlistenSettings = listen("skyfall://open-settings", () => {
      setSettingsTab("providers");
      setView("settings");
    });
    const unlistenOnboard = listen("skyfall://open-onboarding", () => setView("onboarding"));
    const unlistenUpdates = listen("skyfall://check-updates", () => {
      setSettingsTab("system");
      setView("settings");
      invoke("send_brain_event", { eventType: "updater.check", data: {} }).catch(() => {});
    });

    return () => {
      unlistenBrain.then((f) => f());
      unlistenConn.then((f) => f());
      unlistenFocus.then((f) => f());
      unlistenSettings.then((f) => f());
      unlistenOnboard.then((f) => f());
      unlistenUpdates.then((f) => f());
    };
  }, []);

  const savePatch = async (patch: Record<string, unknown>) => {
    setSettings((prev) => ({ ...prev, ...(patch as Partial<SkyfallSettings>) }));
    if (patch.onboarded === true) {
      window.localStorage.setItem("skyfall_onboarded", "1");
    }
    await invoke("send_brain_event", {
      eventType: "settings.update",
      data: patch,
    }).catch(() => {});
  };

  const sendCommand = async (textOverride?: string) => {
    const text = (textOverride ?? input).trim();
    if (!text) return;
    if (!textOverride) setInput("");
    await invoke("send_brain_event", {
      eventType: "input.text",
      data: { text },
    }).catch(() => {});
  };

  const runDemoPrompt = async (prompt: string) => {
    await invoke("send_brain_event", { eventType: "provider.set", data: { provider: "fake:demo" } }).catch(() => {});
    await sendCommand(prompt);
  };

  const stopAll = async () => {
    stopVoice();
    await invoke("send_brain_event", {
      eventType: "input.cancel",
      data: { reason: "bar_stop" },
    }).catch(() => {});
  };

  const startVoice = () => {
    if (listening) return;
    setListening(true);
    invoke("send_brain_event", { eventType: "input.voice.partial", data: { text: "" } }).catch(() => {});
    const SpeechRec = (window as any).SpeechRecognition || (window as any).webkitSpeechRecognition;
    if (SpeechRec) {
      try {
        const rec = new SpeechRec();
        rec.continuous = false;
        rec.interimResults = true;
        rec.onresult = (e: any) => {
          let interim = "";
          let finalTxt = "";
          for (let i = e.resultIndex; i < e.results.length; i++) {
            const t = e.results[i][0].transcript;
            if (e.results[i].isFinal) finalTxt += t;
            else interim += t;
          }
          if (interim) {
            invoke("send_brain_event", { eventType: "input.voice.partial", data: { text: interim } }).catch(() => {});
          }
          if (finalTxt) {
            setListening(false);
            invoke("send_brain_event", {
              eventType: "input.voice.final",
              data: { text: finalTxt.trim() },
            }).catch(() => {});
          }
        };
        rec.onerror = () => setListening(false);
        rec.onend = () => setListening(false);
        recognitionRef.current = rec;
        rec.start();
      } catch {
        setListening(false);
      }
    }
  };

  const stopVoice = () => {
    setListening(false);
    try {
      recognitionRef.current?.stop();
    } catch {
      // ignore
    }
  };

  if (view === "onboarding") {
    return (
      <OnboardingFlow
        settings={settings}
        onSavePatch={savePatch}
        onTestDemo={runDemoPrompt}
        onFinish={() => setView("bar")}
      />
    );
  }

  if (view === "settings") {
    return (
      <SettingsPane
        settings={settings}
        diagnostics={diagnostics}
        updater={updater}
        initialTab={settingsTab}
        connected={connected}
        onSavePatch={savePatch}
        onCheckUpdates={async () => {
          await invoke("send_brain_event", { eventType: "updater.check", data: {} }).catch(() => {});
        }}
        onApplyUpdate={async () => {
          await invoke("send_brain_event", { eventType: "updater.apply", data: {} }).catch(() => {});
        }}
        onRestartApp={async () => {
          await invoke("restart_skyfall").catch(() => {});
        }}
        onOpenOnboarding={() => setView("onboarding")}
        onTestDemo={runDemoPrompt}
        onClose={() => setView("bar")}
      />
    );
  }

  return (
    <div className="bar-shell">
      <div className="bar-main">
        <div
          className={`bar-dot ${connected ? "online" : "offline"}`}
          data-tauri-drag-region
          title={connected ? `Connected · ${settings.provider} (drag here to move)` : "Connecting to Skyfall Brain…"}
          style={{ cursor: "grab" }}
        />

        <form
          className="bar-form"
          onSubmit={(e) => {
            e.preventDefault();
            sendCommand();
          }}
        >
          <input
            ref={inputRef}
            className="bar-input"
            value={input}
            onChange={(e) => setInput(e.target.value)}
            placeholder={`Ask Skyfall… (${settings.shortcuts.toggle_bar})`}
            autoFocus
          />
        </form>

        <button
          type="button"
          className={`bar-icon-btn ${listening ? "mic-active" : ""}`}
          onClick={() => (listening ? stopVoice() : startVoice())}
          title="Speak to Skyfall"
          aria-label="Toggle microphone"
        >
          <svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" strokeWidth="2">
            <rect x="9" y="2" width="6" height="12" rx="3" />
            <path d="M5 10a7 7 0 0 0 14 0" />
            <line x1="12" y1="17" x2="12" y2="21" />
          </svg>
        </button>

        <button
          type="button"
          className="bar-icon-btn"
          onClick={stopAll}
          title={`Emergency Stop (${settings.shortcuts.emergency_stop})`}
          aria-label="Stop"
        >
          <span className="bar-stop-sq" />
        </button>

        <button
          type="button"
          className="bar-icon-btn"
          onClick={() => setView("settings")}
          title="Settings, Providers & Shortcuts"
          aria-label="Settings"
        >
          <svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" strokeWidth="2">
            <circle cx="12" cy="12" r="3" />
            <path d="M12 2v3M12 19v3M4.93 4.93l2.12 2.12M16.95 16.95l2.12 2.12M2 12h3M19 12h3M4.93 19.07l2.12-2.12M16.95 7.05l2.12-2.12" />
          </svg>
        </button>
      </div>

      <div className="bar-footer">
        <span className="bar-status" data-tauri-drag-region>{statusMsg}</span>
        <div className="bar-pills">
          {(updater?.state === "available" || updater?.state === "ready_to_restart") && (
            <button
              type="button"
              className="bar-badge bar-badge-update"
              onClick={() => {
                setSettingsTab("system");
                setView("settings");
              }}
            >
              {updater.state === "ready_to_restart" ? "Restart to update" : "Update"}
            </button>
          )}
          <span className="bar-badge">{settings.mode}</span>
          <span className="bar-badge bar-badge-provider">{settings.provider}</span>
          {lastClock && (
            <span className="bar-badge bar-badge-speed">
              T{lastClock.tier} · {Math.round(lastClock.total_ms)}ms
            </span>
          )}
        </div>
      </div>
    </div>
  );
};
