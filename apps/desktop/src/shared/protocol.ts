export type ExecutionMode = "background" | "drive" | "guide" | "dry-run";

export type CursorState =
  | "idle"
  | "listening"
  | "thinking"
  | "working"
  | "waiting"
  | "paused"
  | "done"
  | "error";

export type ForegroundScope = "deny" | "once" | "task" | "session";

export type CursorPace = "deliberate" | "balanced" | "fastest";

export interface ShortcutMap {
  toggle_bar: string;
  emergency_stop: string;
  toggle_guide: string;
  toggle_mode: string;
}

export interface SkyfallSettings {
  onboarded: boolean;
  provider: string;
  mode: ExecutionMode;
  cursor_pace: CursorPace;
  speak_replies: boolean;
  stt: string;
  stt_language: string;
  tts: string;
  ask_before_foreground: boolean;
  always_show_bubbles: boolean;
  auto_check_updates: boolean;
  shortcuts: ShortcutMap;
  api_keys_set?: Record<string, boolean>;
}

export interface UpdaterState {
  state: "idle" | "checking" | "up_to_date" | "available" | "updating" | "ready_to_restart" | "error";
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

export interface DiagnosticsState {
  platform: string;
  provider: string;
  mode: string;
  driver_connected: boolean;
  cua_driver_path: string;
  agy_cli_path: string;
  keys_present: Record<string, boolean>;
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

export interface SomPoint {
  index: number;
  x: number;
  y: number;
  label: string;
}

export interface ForegroundPrompt {
  id: string;
  reason: string;
  x?: number;
  y?: number;
  timeoutS: number;
}

export interface ConfirmPrompt {
  id: string;
  summary: string;
  timeoutS: number;
  requirePhysical: boolean;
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
  emergency_stop: "Control+Shift+Escape",
  toggle_guide: "Control+Shift+G",
  toggle_mode: "Control+Shift+M",
};

export const PROVIDER_PRESETS = [
  { id: "antigravity:hydrogen", label: "Antigravity · Gemini 4 Hydrogen (Fastest)", group: "Antigravity" },
  { id: "antigravity:neon", label: "Antigravity · Gemini 4 Neon (Flagship)", group: "Antigravity" },
  { id: "antigravity:carbon", label: "Antigravity · Gemini 4 Carbon", group: "Antigravity" },
  { id: "antigravity:orchestrator", label: "Antigravity · Orchestrator", group: "Antigravity" },
  { id: "antigravity-sdk:default", label: "Antigravity Python SDK (localharness)", group: "Antigravity" },
  { id: "chatgpt:default", label: "ChatGPT Plan (Codex CLI, no API key)", group: "Subscriptions" },
  { id: "gemini:gemini-3.1-flash-lite", label: "Gemini 3.1 Flash Lite (API Key)", group: "Cloud APIs" },
  { id: "gemini-live:gemini-4-live", label: "Gemini 4 Live (Full-Duplex Audio + Video)", group: "Cloud APIs" },
  { id: "openai:gpt-6.1-terra", label: "OpenAI · GPT-6.1 Terra", group: "Cloud APIs" },
  { id: "anthropic:claude-haiku-5-5", label: "Anthropic · Claude Haiku 5.5", group: "Cloud APIs" },
  { id: "openrouter:anthropic/claude-haiku-5.5", label: "OpenRouter · Claude Haiku 5.5", group: "Cloud APIs" },
  { id: "deepseek:deepseek-flash", label: "DeepSeek · Flash", group: "Cloud APIs" },
  { id: "ollama:qwen3-vl:2b", label: "Ollama Local · Qwen3-VL 2B (Offline)", group: "Local & Demo" },
  { id: "fake:demo", label: "Offline Demo (No key / instant test)", group: "Local & Demo" },
] as const;

export const STT_OPTIONS = [
  { id: "parakeet:v3", label: "Parakeet TDT v3 (Local ONNX · 25 langs · Fastest)" },
  { id: "canary:180m-flash", label: "Canary 180M Flash (Local ONNX · EN/DE/ES/FR)" },
  { id: "whisper:small", label: "Whisper Small (Local ONNX · 99 langs)" },
  { id: "whisper-local", label: "Local whisper.cpp Server (127.0.0.1:8178)" },
  { id: "openai:gpt-4o-mini-transcribe", label: "OpenAI Cloud Transcribe" },
] as const;

export const TTS_OPTIONS = [
  { id: "none", label: "Off (Show typed response bubbles only)" },
  { id: "kokoro", label: "Kokoro-82M Local ONNX (<100 ms, Offline)" },
  { id: "cartesia", label: "Cartesia Sonic (~40 ms TTFA, API Key)" },
] as const;
