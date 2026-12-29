export type ExecutionMode = "background" | "drive" | "guide" | "dry-run";

export type EffortLevel = "low" | "medium" | "high" | "max";

export type CursorState =
  | "idle"
  | "listening"
  | "thinking"
  | "working"
  | "waiting"
  | "paused"
  | "done"
  | "error";

export type CursorPace = "deliberate" | "balanced" | "fastest";

export type BubbleDuration = "brief" | "balanced" | "extended";

export interface ShortcutMap {
  toggle_bar: string;
  toggle_listen: string;
  emergency_stop: string;
  toggle_guide: string;
  toggle_mode: string;
}

export interface SkyfallSettings {
  onboarded: boolean;
  provider: string;
  acp_command?: string[];
  effort: EffortLevel;
  mode: ExecutionMode;
  cursor_pace: CursorPace;
  bubble_duration?: BubbleDuration;
  speak_replies: boolean;
  listen_for_steers?: boolean;
  mcp_http_enabled?: boolean;
  mcp_http_port?: number;
  mcp_token?: string;
  stt: string;
  stt_language: string;
  mic_device?: string;
  tts: string;
  ask_before_foreground: boolean;
  always_show_bubbles: boolean;
  auto_check_updates: boolean;
  start_on_login?: boolean;
  shortcuts: ShortcutMap;
  api_keys_set?: Record<string, boolean>;
}

export interface UpdaterState {
  state: "idle" | "checking" | "up_to_date" | "available" | "updating" | "ready_to_restart" | "ready_to_install" | "error";
  current_version: string;
  latest_version: string;
  current_commit: string;
  latest_commit: string;
  commits_behind: number;
  install_kind: "source" | "release";
  summary: string;
  progress_text: string;
  release_url: string;
  checked_at: number;
  error: string;
}

export interface ProviderDiscoveryStatus {
  vendor: string;
  ready: boolean;
  detail: string;
  path?: string;
}

export interface VoiceModelsStatus {
  models_dir: string;
  stt_ready: boolean;
  stt_path: string;
  tts_ready: boolean;
  tts_model_path: string;
  tts_voices_path: string;
}

export interface AudioInputDevice {
  id: string;
  label: string;
  detail?: string;
}

export interface DiagnosticsState {
  platform: string;
  provider: string;
  effort?: EffortLevel;
  mode: string;
  driver_connected: boolean;
  cua_permissions_pending?: boolean;
  cua_driver_path: string;
  agy_cli_path: string;
  codex_cli_path?: string;
  skyfall_brain_path?: string;
  mcp_http_running?: boolean;
  mcp_http_url?: string;
  mcp_http_error?: string;
  mic_backend?: string;
  mic_devices?: AudioInputDevice[];
  voice_models?: VoiceModelsStatus;
  providers?: Record<string, ProviderDiscoveryStatus>;
  keys_present: Record<string, boolean>;
}

export interface LiveModelCatalog {
  vendor: string;
  models: { id: string; label: string; meta?: string }[];
  source: "live" | "fallback";
  note: string;
}

export interface BrainEnvelope {
  type: string;
  id?: string;
  session?: string;
  ts: number;
  data: Record<string, unknown>;
}

export interface GuideInk {
  id: string;
  shape: "circle" | "arrow" | "highlight";
  x?: number;
  y?: number;
  r?: number;
  x1?: number;
  y1?: number;
  x2?: number;
  y2?: number;
  w?: number;
  h?: number;
  createdAt: number;
}

export interface GuideRect {
  x: number;
  y: number;
  w: number;
  h: number;
}

export interface GuideSeqTarget extends GuideRect {
  number: number;
  label?: string;
}

export interface GuideDemo {
  render_id: string;
  shape: "point" | "box" | "drag" | "sequence";
  clear_first?: boolean;
  pace: CursorPace;
  duration_ms: number;
  monitor: number;
  start_x: number;
  start_y: number;
  target?: GuideRect;
  rect?: GuideRect;
  start_corner?: "auto" | "tl" | "tr" | "bl" | "br";
  from?: GuideRect;
  to?: GuideRect;
  targets?: GuideSeqTarget[];
  label?: string;
  caption?: string;
}

export interface SomPoint {
  index: number;
  x: number;
  y: number;
  label: string;
}

export interface ClockTelemetry {
  task_id: string;
  command: string;
  provider: string;
  tier: number;
  observe_ms: number;
  transport_ms: number;
  inference_ms: number;
  total_ms: number;
}

export const DEFAULT_SHORTCUTS: ShortcutMap = {
  toggle_bar: "Control+Space",
  toggle_listen: "Control+Shift+L",
  emergency_stop: "Control+Shift+X",
  toggle_guide: "Control+Shift+G",
  toggle_mode: "Control+Shift+M",
};

export interface ProviderFamily {
  vendor: string;
  name: string;
  subtitle: string;
  needsKey: boolean;
  keyEnv?: string;
  supportsEffort: boolean;
  models: { id: string; label: string }[];
}

export const PROVIDER_FAMILIES: ProviderFamily[] = [
  {
    vendor: "antigravity",
    name: "Google Antigravity",
    subtitle: "Signed in via agy CLI, no API key required",
    needsKey: false,
    supportsEffort: true,
    models: [
      { id: "hydrogen", label: "Gemini 4 Hydrogen (Fastest)" },
      { id: "helium", label: "Gemini 4 Helium (Efficient & Fast)" },
      { id: "neon", label: "Gemini 4 Neon (Flagship reasoning)" },
      { id: "carbon", label: "Gemini 4 Carbon (Frontier)" },
      { id: "orchestrator", label: "Orchestrator (Planner + Executor)" },
    ],
  },
  {
    vendor: "antigravity-sdk",
    name: "Antigravity Python SDK",
    subtitle: "Localharness runtime via Gemini API, Vertex, or LiteRT",
    needsKey: true,
    keyEnv: "GEMINI_API_KEY",
    supportsEffort: true,
    models: [{ id: "default", label: "Default SDK Model" }],
  },
  {
    vendor: "chatgpt",
    name: "ChatGPT Plan",
    subtitle: "Uses your local signed-in Codex CLI",
    needsKey: false,
    supportsEffort: true,
    models: [
      { id: "default", label: "Plan Default" },
      { id: "gpt-6.1-terra", label: "GPT-6.1 Terra" },
      { id: "gpt-6.3-astra", label: "GPT-6.3 Astra" },
    ],
  },
  {
    vendor: "gemini",
    name: "Google Gemini API",
    subtitle: "Direct streaming with GEMINI_API_KEY",
    needsKey: true,
    keyEnv: "GEMINI_API_KEY",
    supportsEffort: true,
    models: [
      { id: "gemini-3.1-flash-lite", label: "Gemini 3.1 Flash Lite" },
      { id: "gemini-4-neon", label: "Gemini 4 Neon" },
      { id: "gemini-4-live", label: "Gemini 4 Live" },
    ],
  },
  {
    vendor: "openai",
    name: "OpenAI API",
    subtitle: "Direct streaming with OPENAI_API_KEY",
    needsKey: true,
    keyEnv: "OPENAI_API_KEY",
    supportsEffort: true,
    models: [
      { id: "gpt-6.1-terra", label: "GPT-6.1 Terra" },
      { id: "gpt-6.3-astra", label: "GPT-6.3 Astra" },
      { id: "gpt-4o-mini", label: "GPT-4o Mini" },
    ],
  },
  {
    vendor: "anthropic",
    name: "Anthropic Claude",
    subtitle: "Direct Messages API with ANTHROPIC_API_KEY",
    needsKey: true,
    keyEnv: "ANTHROPIC_API_KEY",
    supportsEffort: true,
    models: [
      { id: "claude-haiku-5-5", label: "Claude Haiku 5.5 (Fast)" },
      { id: "claude-sonnet-4-6", label: "Claude Sonnet 4.6" },
    ],
  },
  {
    vendor: "openrouter",
    name: "OpenRouter",
    subtitle: "Any hosted vision model with one key",
    needsKey: true,
    keyEnv: "OPENROUTER_API_KEY",
    supportsEffort: true,
    models: [
      { id: "anthropic/claude-haiku-5.5", label: "Claude Haiku 5.5" },
      { id: "google/gemini-3.1-flash-lite", label: "Gemini 3.1 Flash Lite" },
      { id: "openai/gpt-6.1-terra", label: "GPT-6.1 Terra" },
    ],
  },
  {
    vendor: "deepseek",
    name: "DeepSeek",
    subtitle: "Low-cost fast vision with DEEPSEEK_API_KEY",
    needsKey: true,
    keyEnv: "DEEPSEEK_API_KEY",
    supportsEffort: false,
    models: [{ id: "deepseek-flash", label: "DeepSeek Flash" }],
  },
  {
    vendor: "ollama",
    name: "Local Offline (Ollama)",
    subtitle: "Runs completely on your machine",
    needsKey: false,
    supportsEffort: false,
    models: [
      { id: "qwen3-vl:2b", label: "Qwen3-VL 2B (Fastest local)" },
      { id: "qwen3-vl:4b", label: "Qwen3-VL 4B" },
      { id: "qwen3-vl:8b", label: "Qwen3-VL 8B" },
    ],
  },
  {
    vendor: "openai-realtime",
    name: "OpenAI Realtime",
    subtitle: "Screen-aware planning over the Realtime API",
    needsKey: true,
    keyEnv: "OPENAI_API_KEY",
    supportsEffort: false,
    models: [{ id: "gpt-realtime-2.1", label: "GPT Realtime 2.1" }],
  },
  {
    vendor: "gemini-live",
    name: "Gemini Live",
    subtitle: "Screen-aware planning over the Live API",
    needsKey: true,
    keyEnv: "GEMINI_API_KEY",
    supportsEffort: false,
    models: [{ id: "gemini-3.1-flash-live-preview", label: "Gemini 3.1 Flash Live" }],
  },
  {
    vendor: "acp",
    name: "Custom ACP",
    subtitle: "Connect a local ACP agent over stdio",
    needsKey: false,
    supportsEffort: false,
    models: [{ id: "default", label: "Agent default" }],
  },
  {
    vendor: "fake",
    name: "Offline Demo",
    subtitle: "Instant tryout with no account or key",
    needsKey: false,
    supportsEffort: false,
    models: [{ id: "demo", label: "Scripted Demo" }],
  },
];

export const EFFORT_OPTIONS: { id: EffortLevel; label: string; hint: string }[] = [
  { id: "low", label: "Low", hint: "Fastest response" },
  { id: "medium", label: "Medium", hint: "Balanced" },
  { id: "high", label: "High", hint: "Deep reasoning" },
  { id: "max", label: "Max", hint: "Complex tasks" },
];

export interface ProviderCliProgress {
  vendor: string;
  active: boolean;
  stage: string;
  message: string;
  path?: string;
  login_command?: string;
}

export const AUTO_INSTALL_VENDORS = new Set(["antigravity", "chatgpt", "ollama"]);

export function sortProvidersByReadiness(
  families: ProviderFamily[],
  diagnostics: DiagnosticsState | null,
): ProviderFamily[] {
  if (!diagnostics?.providers) return families;
  const provs = diagnostics.providers;
  return [...families].sort((a, b) => {
    const aReady = Boolean(provs[a.vendor]?.ready) && a.vendor !== "fake";
    const bReady = Boolean(provs[b.vendor]?.ready) && b.vendor !== "fake";
    if (aReady !== bReady) return aReady ? -1 : 1;
    return 0;
  });
}

export function splitProviderSpec(spec: string): { vendor: string; model: string } {
  const idx = spec.indexOf(":");
  if (idx < 0) return { vendor: spec.trim().toLowerCase() || "antigravity", model: "" };
  return {
    vendor: spec.slice(0, idx).trim().toLowerCase(),
    model: spec.slice(idx + 1).trim(),
  };
}

export const STT_OPTIONS = [
  { id: "parakeet:v3", label: "Parakeet TDT v3 (Local ONNX · Fastest)" },
  { id: "canary:180m-flash", label: "Canary 180M Flash (Local ONNX)" },
  { id: "whisper:small", label: "Whisper Small (Local ONNX · 99 languages)" },
  { id: "whisper-local", label: "Local whisper.cpp Server (127.0.0.1:8178)" },
  { id: "openai:gpt-4o-mini-transcribe", label: "OpenAI Cloud Transcribe" },
] as const;

export const TTS_OPTIONS = [
  { id: "none", label: "Off (Typed speech bubbles only)" },
  { id: "kokoro", label: "Kokoro-82M Local ONNX (<100 ms, Offline)" },
  { id: "cartesia", label: "Cartesia Sonic (~40 ms TTFA)" },
] as const;
