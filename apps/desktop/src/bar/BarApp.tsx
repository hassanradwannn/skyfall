import React, { useEffect, useRef, useState } from "react";
import { micMeterLevel } from "../shared/micLevel";
import { transcriptHoldMs } from "../shared/transcript";
import { invoke } from "@tauri-apps/api/core";
import { listen } from "@tauri-apps/api/event";
import { Loader2, Mic, Settings, Square } from "lucide-react";
import { SkyfallLogo } from "../shared/SkyfallLogo";
import { startWindowDrag } from "../shared/windowDrag";
import { OnboardingFlow } from "./OnboardingFlow";
import { SettingsPane, type TabId } from "./SettingsPane";
import {
  DEFAULT_SHORTCUTS,
  PROVIDER_FAMILIES,
  splitProviderSpec,
  type BrainEnvelope,
  type ClockTelemetry,
  type CursorState,
  type DiagnosticsState,
  type ExecutionMode,
  type LiveModelCatalog,
  type ProviderCliProgress,
  type SkyfallSettings,
  type UpdaterState,
} from "../shared/protocol";

type ViewMode = "bar" | "settings" | "onboarding";
type Activity = { state: CursorState; label: string };

const IDLE_ACTIVITY: Activity = { state: "idle", label: "" };
const BUSY_STATES = new Set<CursorState>(["working", "thinking", "waiting", "paused"]);

const INITIAL_SETTINGS: SkyfallSettings = {
  onboarded: false,
  provider: "antigravity:hydrogen",
  effort: "low",
  mode: "drive",
  cursor_pace: "balanced",
  bubble_duration: "balanced",
  speak_replies: false,
  listen_for_steers: false,
  mcp_http_enabled: false,
  mcp_http_port: 8767,
  mcp_token: "",
  stt: "parakeet:v3",
  stt_language: "",
  mic_device: "auto",
  tts: "none",
  ask_before_foreground: false,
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
  const [modelCatalogs, setModelCatalogs] = useState<Record<string, LiveModelCatalog>>({});
  const [input, setInput] = useState("");
  const [connected, setConnected] = useState(false);
  const [listening, setListening] = useState(false);
  const [lesson, setLesson] = useState<{ guided: boolean; steps: number; unresolved: number } | null>(null);
  const [voiceStatus, setVoiceStatus] = useState("");
  const [heardText, setHeardText] = useState("");
  const [micLevel, setMicLevel] = useState(0);
  const [activity, setActivity] = useState<Activity>(IDLE_ACTIVITY);
  const [lastClock, setLastClock] = useState<ClockTelemetry | null>(null);
  const [voiceModelProgress, setVoiceModelProgress] = useState<{ active: boolean; message: string }>({
    active: false,
    message: "",
  });
  const [cliProgress, setCliProgress] = useState<ProviderCliProgress | null>(null);

  const inputRef = useRef<HTMLInputElement | null>(null);
  const recognitionRef = useRef<any>(null);
  const listeningRef = useRef(false);
  const activityRef = useRef<Activity>(IDLE_ACTIVITY);
  const connectedRef = useRef(false);
  const diagnosticsRef = useRef<DiagnosticsState | null>(null);
  const pendingPatchesRef = useRef<Record<string, unknown>[]>([]);
  const appliedShortcutsRef = useRef<string>(JSON.stringify(DEFAULT_SHORTCUTS));
  const settingsLoadedRef = useRef<boolean>(false);
  const prevUpdaterStateRef = useRef<string>("idle");
  const heardClearTimer = useRef<number | null>(null);
  const lastEscRef = useRef<number>(0);

  useEffect(() => {
    listeningRef.current = listening;
  }, [listening]);

  const applyActivity = (data: Record<string, unknown>) => {
    const next = {
      state: (data.state as CursorState) || "idle",
      label: String(data.label || ""),
    } satisfies Activity;
    activityRef.current = next;
    setActivity(next);
  };

  useEffect(() => {
    connectedRef.current = connected;
  }, [connected]);

  useEffect(() => {
    diagnosticsRef.current = diagnostics;
  }, [diagnostics]);

  // Dock sleek compact Floating Command Bar at top-center; center Onboarding & Settings Studio!
  useEffect(() => {
    if (view === "bar") {
      invoke("resize_main_window", { width: 420, height: 42, dockTop: true }).catch(() => {});
    } else if (view === "onboarding") {
      invoke("resize_main_window", { width: 640, height: 560, dockTop: false }).catch(() => {});
    } else {
      invoke("resize_main_window", { width: 720, height: 560, dockTop: false }).catch(() => {});
    }
  }, [view]);

  // Double-tap Escape cancels anything running, returns to Idle, and hides the bar (like Skydive)
  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key !== "Escape") return;
      const now = Date.now();
      if (now - lastEscRef.current <= 700) {
        lastEscRef.current = 0;
        stopAll("double_escape");
        invoke("hide_main_window").catch(() => {});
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
        settingsLoadedRef.current = true;
        const incoming = d as unknown as Partial<SkyfallSettings>;
        const mergedShortcuts = { ...DEFAULT_SHORTCUTS, ...(incoming.shortcuts || {}) };
        setSettings((prev) => ({
          ...prev,
          ...incoming,
          shortcuts: mergedShortcuts,
        }));
        if (incoming.onboarded) {
          window.localStorage.setItem("skyfall_onboarded", "1");
          setView((cur) => (cur === "onboarding" ? "bar" : cur));
        }
        const serializedSc = JSON.stringify(mergedShortcuts);
        if (incoming.shortcuts && serializedSc !== appliedShortcutsRef.current) {
          appliedShortcutsRef.current = serializedSc;
          invoke("update_shortcuts", {
            shortcuts: mergedShortcuts,
          }).catch(() => {});
        }
      } else if (msg.type === "diagnostics.state") {
        setDiagnostics(d as unknown as DiagnosticsState);
      } else if (msg.type === "updater.state") {
        const nextUpd = d as unknown as UpdaterState;
        const prevSt = prevUpdaterStateRef.current;
        prevUpdaterStateRef.current = nextUpd.state;
        setUpdater(nextUpd);
        // Auto-restart / handoff into the newly installed version right after an approved update finishes
        if (
          prevSt === "updating" &&
          (nextUpd.state === "ready_to_restart" || nextUpd.state === "ready_to_install")
        ) {
          window.setTimeout(() => {
            invoke("restart_skyfall").catch((error: unknown) => {
              setUpdater((current) => current && { ...current, progress_text: String(error) });
            });
          }, 900);
        }
      } else if (msg.type === "models.state") {
        const cat = d as unknown as LiveModelCatalog;
        if (cat.vendor) {
          setModelCatalogs((prev) => ({ ...prev, [cat.vendor]: cat }));
          if (cat.source === "live") {
            setCliProgress((prev) => (prev && prev.vendor === cat.vendor && !prev.active ? null : prev));
          }
        }
      } else if (msg.type === "task.status") {
        if (d.activity && typeof d.activity === "object") {
          applyActivity(d.activity as Record<string, unknown>);
        }
        if (d.mode || d.provider) {
          setSettings((prev) => ({
            ...prev,
            mode: (d.mode as ExecutionMode) || prev.mode,
            provider: (d.provider as string) || prev.provider,
          }));
        }
      } else if (msg.type === "telemetry.clock") {
        setLastClock(d as unknown as ClockTelemetry);
      } else if (msg.type === "learning.state") {
        setLesson(d.active ? { guided: Boolean(d.guided), steps: Number(d.steps) || 0,
                                unresolved: Number(d.unresolved) || 0 } : null);
      } else if (msg.type === "cursor.state") {
        applyActivity(d);
      } else if (msg.type === "voice.listening") {
        const active = Boolean(d.active);
        setListening(active || Boolean(d.processing));
        setVoiceStatus(String(d.status || ""));
        if (!active) {
          setMicLevel(0);
        }
      } else if (msg.type === "voice.level") {
        setMicLevel(micMeterLevel(d.level));
      } else if (msg.type === "bubble.transcript") {
        const txt = String(d.text || "");
        setHeardText(txt);
        if (heardClearTimer.current) {
          window.clearTimeout(heardClearTimer.current);
          heardClearTimer.current = null;
        }
        if (txt) {
          heardClearTimer.current = window.setTimeout(() => {
            heardClearTimer.current = null;
            setHeardText("");
          }, transcriptHoldMs(txt));
        }
      } else if (msg.type === "bubble.clear") {
        if (d.transcript) setHeardText("");
      } else if (msg.type === "voice.listen_request") {
        // Hands-free voice approval: auto-open mic so the user just says "Allow" or "Cancel"!
        startVoice(String(d.reason || "confirm"));
      } else if (msg.type === "voice.models.progress") {
        setVoiceModelProgress({
          active: Boolean(d.active),
          message: String(d.message || ""),
        });
      } else if (msg.type === "provider.cli.progress") {
        const prog = d as unknown as ProviderCliProgress;
        if (prog.stage === "signed_in") {
          setCliProgress(null);
        } else {
          setCliProgress(prog);
        }
      }
    });

    const unlistenConn = listen<boolean>("skyfall://brain-connected", (ev) => {
      const ok = Boolean(ev.payload);
      setConnected(ok);
      if (ok) {
        const queued = pendingPatchesRef.current.splice(0);
        for (const patch of queued) {
          invoke("send_brain_event", { eventType: "settings.update", data: patch }).catch(() => {});
        }
        invoke("send_brain_event", { eventType: "session.sync", data: {} }).catch(() => {});
      } else {
        applyActivity(IDLE_ACTIVITY);
      }
    });

    // Pull initial settings/diagnostics/updater snapshot even if Brain connected before React mounted
    const syncTimer = window.setTimeout(() => {
      if (!settingsLoadedRef.current) {
        invoke("send_brain_event", { eventType: "session.sync", data: {} }).catch(() => {});
      }
    }, 180);
    const syncRetry = window.setTimeout(() => {
      if (!settingsLoadedRef.current) {
        invoke("send_brain_event", { eventType: "session.sync", data: {} }).catch(() => {});
      }
    }, 1200);

    const unlistenFocus = listen("skyfall://focus-bar", () => {
      setView("bar");
      window.setTimeout(() => {
        inputRef.current?.focus();
        inputRef.current?.select();
      }, 40);
    });

    const unlistenShowBar = listen("skyfall://show-bar", () => {
      setView("bar");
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

    const unlistenToggleListen = listen("skyfall://toggle-listen", () => {
      setView("bar");
      if (listeningRef.current) {
        stopVoice();
      } else {
        startVoice();
      }
    });

    // Direct Rust hotkey already dispatched input.voice.start/stop to Brain — sync UI instantaneously!
    const unlistenVoiceIntent = listen<boolean>("skyfall://voice-intent", (ev) => {
      const wantListen = Boolean(ev.payload);
      if (wantListen) {
        const busy = BUSY_STATES.has(activityRef.current.state);
        setView("bar");
        setListening(true);
        setVoiceStatus(busy ? "Listening to steer…" : "Listening…");
      } else {
        setListening(false);
        setVoiceStatus("");
        setMicLevel(0);
      }
    });

    const unlistenForceIdle = listen("skyfall://force-idle", () => {
      setListening(false);
      setVoiceStatus("");
      setHeardText("");
      setMicLevel(0);
      applyActivity(IDLE_ACTIVITY);
    });

    return () => {
      window.clearTimeout(syncTimer);
      window.clearTimeout(syncRetry);
      unlistenBrain.then((f) => f());
      unlistenConn.then((f) => f());
      unlistenFocus.then((f) => f());
      unlistenShowBar.then((f) => f());
      unlistenSettings.then((f) => f());
      unlistenOnboard.then((f) => f());
      unlistenUpdates.then((f) => f());
      unlistenToggleListen.then((f) => f());
      unlistenVoiceIntent.then((f) => f());
      unlistenForceIdle.then((f) => f());
    };
  }, []);

  const savePatch = async (patch: Record<string, unknown>) => {
    setSettings((prev) => ({ ...prev, ...(patch as Partial<SkyfallSettings>) }));
    if (patch.onboarded === true) {
      window.localStorage.setItem("skyfall_onboarded", "1");
    }
    try {
      await invoke("send_brain_event", {
        eventType: "settings.update",
        data: patch,
      });
    } catch {
      // Queue until Brain WebSocket connects so early onboarding choices are never lost
      pendingPatchesRef.current.push(patch);
    }
  };

  const sendCommand = async (textOverride?: string) => {
    const text = (textOverride ?? input).trim();
    if (!text) return;
    // If idle and listening, close idle mic before sending typed command;
    // while working, keep concurrent voice-steering mic open so user can steer by voice OR typing!
    const currentlyWorking = BUSY_STATES.has(activityRef.current.state);
    if (listeningRef.current && !currentlyWorking) stopVoice(true);
    setHeardText("");
    if (!textOverride) setInput("");
    await invoke("send_brain_event", {
      eventType: "input.text",
      data: { text },
    }).catch(() => {});
  };

  const runDemoPrompt = async (prompt: string) => {
    await invoke("send_brain_event", { eventType: "demo.run", data: { text: prompt } }).catch(() => {});
  };

  const stopAll = async (reason = "bar_stop") => {
    stopVoice(true);
    setHeardText("");
    setVoiceStatus("");
    applyActivity(IDLE_ACTIVITY);
    await invoke("send_brain_event", {
      eventType: "input.cancel",
      data: { reason },
    }).catch(() => {});
  };

  const startVoice = (reason?: string) => {
    if (listeningRef.current && !reason) return;
    if (!connectedRef.current) {
      setVoiceStatus("Connecting to Brain…");
      window.setTimeout(() => setVoiceStatus((cur) => (cur === "Connecting to Brain…" ? "" : cur)), 2500);
      return;
    }
    const busy = BUSY_STATES.has(activityRef.current.state);
    setListening(true);
    setVoiceStatus(reason ? "Say Allow or Cancel…" : busy ? "Listening to steer…" : "Listening…");
    // Always prefer native Brain MicRecorder + bundled offline Parakeet v3 STT (works on
    // Windows WebView2 where webkitSpeechRecognition immediately errors with `network`,
    // Linux WebKit2GTK, and macOS, AND supports continuous follow-up listening!).
    const diag = diagnosticsRef.current;
    const hasNativeMic = diag === null || Boolean(diag.mic_backend);
    if (hasNativeMic) {
      invoke("send_brain_event", {
        eventType: "input.voice.start",
        data: reason ? { reason } : {},
      }).catch(() => {
        setListening(false);
        setVoiceStatus("");
      });
      return;
    }
    const SpeechRec = (window as any).SpeechRecognition || (window as any).webkitSpeechRecognition;
    if (SpeechRec) {
      try {
        const rec = new SpeechRec();
        let ended = false;
        rec.continuous = false;
        rec.interimResults = true;
        rec.onstart = () => {
          invoke("send_brain_event", {
            eventType: "input.voice.start", data: { external: true, reason },
          }).catch(() => {});
        };
        rec.onresult = (e: any) => {
          if (ended || recognitionRef.current !== rec) return;
          let interim = "";
          let finalTxt = "";
          for (let i = e.resultIndex; i < e.results.length; i++) {
            const t = e.results[i][0].transcript;
            if (e.results[i].isFinal) finalTxt += t;
            else interim += t;
          }
          if (interim) {
            setHeardText(interim);
            invoke("send_brain_event", { eventType: "input.voice.partial", data: { text: interim } }).catch(() => {});
          }
          const cleaned = finalTxt.trim();
          if (cleaned && !ended) {
            ended = true;
            setListening(false);
            setVoiceStatus("");
            setHeardText(cleaned);
            invoke("send_brain_event", {
              eventType: "input.voice.final",
              data: { text: cleaned },
            }).catch(() => {});
          }
        };
        rec.onerror = () => {
          if (ended || recognitionRef.current !== rec) return;
          ended = true;
          // Fall back to Brain native mic capture if Web Speech API fails
          invoke("send_brain_event", { eventType: "input.voice.start", data: {} }).catch(() => {
            setListening(false);
            setVoiceStatus("");
          });
        };
        rec.onend = () => {
          if (ended || recognitionRef.current !== rec) return;
          ended = true;
          invoke("send_brain_event", { eventType: "input.voice.stop", data: {} }).catch(() => {});
          setListening(false);
          setVoiceStatus("");
        };
        recognitionRef.current = rec;
        rec.start();
        return;
      } catch {
        // Fall through to native Brain MicRecorder
      }
    }
    invoke("send_brain_event", { eventType: "input.voice.start", data: {} }).catch(() => {
      setListening(false);
      setVoiceStatus("");
    });
  };

  const stopVoice = (discard = false) => {
    setListening(false);
    setVoiceStatus("");
    const recognition = recognitionRef.current;
    if (recognition) {
      try {
        if (!discard) {
          recognition.stop();
          return;
        }
        recognitionRef.current = null;
        recognition.abort();
      } catch {
        recognitionRef.current = null;
      }
    }
    invoke("send_brain_event", { eventType: "input.voice.stop", data: { discard } }).catch(() => {});
  };

  const fetchModels = (vendor: string) => {
    invoke("send_brain_event", { eventType: "models.list", data: { vendor } }).catch(() => {});
  };

  const installProviderCli = async (vendor: string) => {
    setCliProgress({ vendor, active: true, stage: "starting", message: `Setting up ${vendor} CLI and PATH…` });
    await invoke("send_brain_event", { eventType: "provider.install_cli", data: { vendor } }).catch(() => {});
  };

  const loginProviderCli = async (vendor: string) => {
    await invoke("send_brain_event", { eventType: "provider.login_cli", data: { vendor } }).catch(() => {});
  };

  if (view === "onboarding") {
    return (
      <OnboardingFlow
        settings={settings}
        diagnostics={diagnostics}
        connected={connected}
        cliProgress={cliProgress}
        modelCatalogs={modelCatalogs}
        onFetchModels={fetchModels}
        onInstallCli={installProviderCli}
        onLoginCli={loginProviderCli}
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
        cliProgress={cliProgress}
        modelCatalogs={modelCatalogs}
        initialTab={settingsTab}
        connected={connected}
        onFetchModels={fetchModels}
        onInstallCli={installProviderCli}
        onLoginCli={loginProviderCli}
        onSavePatch={savePatch}
        onCheckUpdates={async () => {
          await invoke("send_brain_event", { eventType: "updater.check", data: {} }).catch(() => {});
        }}
        onApplyUpdate={async () => {
          await invoke("send_brain_event", { eventType: "updater.apply", data: {} }).catch(() => {});
        }}
        onRestartApp={async () => {
          await invoke("restart_skyfall").catch((error: unknown) => {
            setUpdater((current) => current && { ...current, progress_text: String(error) });
          });
        }}
        onOpenOnboarding={() => setView("onboarding")}
        voiceModelProgress={voiceModelProgress}
        onRefreshDiagnostics={async () => {
          await invoke("send_brain_event", { eventType: "diagnostics.get", data: {} }).catch(() => {});
        }}
        onInstallVoiceModels={async () => {
          setVoiceModelProgress({ active: true, message: "Starting voice model download…" });
          await invoke("send_brain_event", { eventType: "voice.models.install", data: {} }).catch(() => {});
        }}
        onTestDemo={runDemoPrompt}
        onClose={() => setView("bar")}
      />
    );
  }

  const { vendor } = splitProviderSpec(settings.provider);
  const activeFam = PROVIDER_FAMILIES.find((f) => f.vendor === vendor);
  const providerLabel = vendor === "antigravity" ? "Antigravity" : vendor;
  const providerIssue = (() => {
    if (!diagnostics) return "";
    const disc = diagnostics.providers?.[vendor];
    if (disc) {
      return disc.ready ? "" : disc.detail;
    }
    if (vendor === "antigravity" && !diagnostics.agy_cli_path) return "CLI missing";
    if (
      activeFam?.needsKey &&
      !diagnostics.keys_present?.[vendor] &&
      !settings.api_keys_set?.[vendor]
    ) {
      return "No API key";
    }
    return "";
  })();
  const isWorking = BUSY_STATES.has(activity.state);

  return (
    <div
      className={`sf-bar sf-draggable ${isWorking ? "is-working" : ""} ${listening ? "is-listening" : ""}`}
      onMouseDown={startWindowDrag}
    >
      {isWorking && <div className="sf-bar-progress" aria-hidden="true" />}

      <div className="sf-bar-drag" data-tauri-drag-region title="Drag to move Skyfall">
        <SkyfallLogo size={17} />
      </div>

      {listening && (
        <span className="sf-voice-bars" aria-hidden="true">
          <span style={{ transform: `scaleY(${0.35 + micLevel * 0.9})` }} />
          <span style={{ transform: `scaleY(${0.55 + micLevel * 1.1})` }} />
          <span style={{ transform: `scaleY(${0.35 + micLevel * 0.8})` }} />
        </span>
      )}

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
          title={heardText || undefined}
          value={input}
          onChange={(e) => {
            setInput(e.target.value);
            if (heardText) setHeardText("");
          }}
          placeholder={
            heardText
              ? `“${heardText}”`
              : isWorking && listening
                ? "Speak or type to steer…"
                : isWorking
                  ? "Click mic or type to steer…"
                  : listening
                    ? voiceStatus || "Listening…"
                    : lesson ? "Save this as…" : "Ask Skyfall…"
          }
          autoFocus
        />
      </form>

      {isWorking ? (
        <span className="sf-bar-pill sf-bar-pill-working" role="status" data-tauri-drag-region>
          <Loader2 size={11} className="sf-spin" />
          <span>{(activity.state === "paused" && voiceStatus) || activity.label ||
            (activity.state === "thinking" ? "Thinking" : "Working")}</span>
        </span>
      ) : listening ? (
        <span className="sf-bar-pill sf-bar-pill-listening" data-tauri-drag-region>
          <span className="sf-pulse-dot" />
          <span>{voiceStatus.startsWith("Transcribing") ? voiceStatus :
            voiceStatus.toLowerCase().includes("follow") ? "Follow-up" : "Listening"}</span>
        </span>
      ) : lesson ? (
        <span className="sf-bar-pill sf-bar-pill-listening" role="status"
              title={lesson.guided ? "Say ‘mark this step as click’ and the control name" :
                     lesson.unresolved ? `${lesson.unresolved} click(s) need a named control` : "Demonstrate your workflow"}>
          <span className="sf-pulse-dot" />
          <span>{lesson.guided ? "Guided lesson" : "Learning"} · {lesson.steps}</span>
        </span>
      ) : updater?.state === "available" || updater?.state === "ready_to_restart" || updater?.state === "ready_to_install" ? (
        <button
          type="button"
          className="sf-bar-pill sf-bar-pill-update"
          onClick={() => {
            setSettingsTab("system");
            setView("settings");
          }}
        >
          {updater.state === "ready_to_restart" ? "Restart" : updater.state === "ready_to_install" ? "Install" : "Update"}
        </button>
      ) : providerIssue ? (
        <button
          type="button"
          className="sf-bar-pill sf-bar-pill-warn"
          onClick={() => {
            setSettingsTab("providers");
            setView("settings");
          }}
          title={`${providerLabel}: ${providerIssue} — click to configure`}
        >
          <span className="sf-warn-dot" />
          <span>{providerIssue}</span>
        </button>
      ) : (
        <span
          className="sf-bar-pill sf-bar-pill-compact"
          data-tauri-drag-region
          title={`${settings.mode} · ${providerLabel}${lastClock ? ` · ${Math.round(lastClock.total_ms)}ms` : ""}`}
        >
          <span className={`sf-conn-dot ${connected ? "online" : ""}`} />
          <span>{settings.mode === "background" ? "Bg" : settings.mode}</span>
        </span>
      )}

      <button
        type="button"
        className={`sf-bar-icon ${listening ? "listening" : ""}`}
        onClick={() => (listening ? stopVoice() : startVoice())}
        title={
          isWorking
            ? `Speak to steer (${settings.shortcuts.toggle_listen})`
            : `Speak to Skyfall (${settings.shortcuts.toggle_listen})`
        }
        aria-label="Toggle microphone"
      >
        <Mic size={14} />
      </button>

      {(isWorking || listening || lesson) && (
        <button
          type="button"
          className="sf-bar-icon stop-active"
          onClick={() => stopAll("bar_stop")}
          title="Cancel & hide (Esc × 2)"
          aria-label="Stop"
        >
          <Square size={11} />
        </button>
      )}

      <div className="sf-bar-hover-actions">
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
          <Settings size={14} />
        </button>
      </div>
    </div>
  );
};
