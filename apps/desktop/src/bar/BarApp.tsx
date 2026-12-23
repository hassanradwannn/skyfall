import React, { useEffect, useRef, useState } from "react";
import { invoke } from "@tauri-apps/api/core";
import { listen } from "@tauri-apps/api/event";
import { Mic, Settings, Square } from "lucide-react";
import { SkyfallLogo } from "../shared/SkyfallLogo";
import { OnboardingFlow } from "./OnboardingFlow";
import { SettingsPane, type TabId } from "./SettingsPane";
import {
  DEFAULT_SHORTCUTS,
  splitProviderSpec,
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
  effort: "low",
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

  const inputRef = useRef<HTMLInputElement | null>(null);
  const recognitionRef = useRef<any>(null);
  const lastEscRef = useRef<number>(0);

  // Dynamically size window to match compact Command Bar vs Onboarding vs Settings Studio
  useEffect(() => {
    if (view === "bar") {
      invoke("resize_main_window", { width: 580, height: 64 }).catch(() => {});
    } else if (view === "onboarding") {
      invoke("resize_main_window", { width: 640, height: 540 }).catch(() => {});
    } else {
      invoke("resize_main_window", { width: 720, height: 540 }).catch(() => {});
    }
  }, [view]);

  // Double-tap Escape returns Skyfall straight to Idle and cancels anything running
  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key !== "Escape") return;
      const now = Date.now();
      if (now - lastEscRef.current <= 700) {
        lastEscRef.current = 0;
        stopAll("double_escape");
      } else {
        lastEscRef.current = now;
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, []);

  useEffect(() => {
    const unlistenBrain = listen<BrainEnvelope>("skyfall://brain-event", (ev) => {
      const msg = ev.payload;
      const d = msg.data || {};
      if (msg.type === "session.created") {
        setConnected(true);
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
      } else if (msg.type === "voice.listen_request") {
        // Hands-free voice approval: auto-open mic so the user just says "Allow" or "Cancel"!
        startVoice();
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

  const stopAll = async (reason = "bar_stop") => {
    stopVoice();
    await invoke("send_brain_event", {
      eventType: "input.cancel",
      data: { reason },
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

  const { vendor } = splitProviderSpec(settings.provider);
  const providerLabel = vendor === "antigravity" ? "Antigravity" : vendor;

  return (
    <div className="sf-bar">
      <div className="sf-bar-drag" data-tauri-drag-region title="Drag to move Skyfall">
        <SkyfallLogo size={20} />
      </div>

      <form
        className="sf-bar-form"
        onSubmit={(e) => {
          e.preventDefault();
          sendCommand();
        }}
      >
        <input
          ref={inputRef}
          className="sf-bar-input"
          value={input}
          onChange={(e) => setInput(e.target.value)}
          placeholder="Ask Skyfall anything…"
          autoFocus
        />
      </form>

      {(updater?.state === "available" || updater?.state === "ready_to_restart") ? (
        <button
          type="button"
          className="sf-bar-pill sf-bar-pill-update"
          onClick={() => {
            setSettingsTab("system");
            setView("settings");
          }}
        >
          {updater.state === "ready_to_restart" ? "Restart" : "Update"}
        </button>
      ) : (
        <span className="sf-bar-pill" data-tauri-drag-region>
          <span className={`sf-conn-dot ${connected ? "online" : ""}`} />
          {settings.mode} · {providerLabel}
          {lastClock ? ` · ${Math.round(lastClock.total_ms)}ms` : ""}
        </span>
      )}

      <span className="sf-bar-sep" />

      <button
        type="button"
        className={`sf-bar-icon ${listening ? "listening" : ""}`}
        onClick={() => (listening ? stopVoice() : startVoice())}
        title="Speak to Skyfall"
        aria-label="Toggle microphone"
      >
        <Mic size={16} />
      </button>

      <button
        type="button"
        className="sf-bar-icon"
        onClick={() => stopAll("bar_stop")}
        title="Cancel & return to idle (Esc × 2)"
        aria-label="Stop"
      >
        <Square size={13} />
      </button>

      <button
        type="button"
        className="sf-bar-icon"
        onClick={() => {
          setSettingsTab("providers");
          setView("settings");
        }}
        title="Settings"
        aria-label="Settings"
      >
        <Settings size={16} />
      </button>
    </div>
  );
};
