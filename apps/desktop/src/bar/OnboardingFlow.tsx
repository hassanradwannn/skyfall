import React, { useState } from "react";
import type { CursorPace, ExecutionMode, SkyfallSettings } from "../shared/protocol";

interface OnboardingFlowProps {
  settings: SkyfallSettings;
  onSavePatch: (patch: Record<string, unknown>) => Promise<void>;
  onTestDemo: (prompt: string) => Promise<void>;
  onFinish: () => void;
}

const PROVIDER_CARDS = [
  {
    id: "antigravity:hydrogen",
    badge: "Recommended",
    title: "Google Antigravity",
    desc: "Uses your signed-in Antigravity CLI (`agy acp`) with zero API keys. Fast Gemini 4 Hydrogen default.",
    needsKey: false,
    vendor: "antigravity",
  },
  {
    id: "chatgpt:default",
    badge: "No API key",
    title: "ChatGPT Plan (Codex)",
    desc: "Connects to your local signed-in Codex CLI (`codex login`).",
    needsKey: false,
    vendor: "chatgpt",
  },
  {
    id: "gemini:gemini-3.1-flash-lite",
    badge: "API key",
    title: "Cloud API Key",
    desc: "Paste a Gemini, OpenAI, Anthropic, OpenRouter, or DeepSeek key.",
    needsKey: true,
    vendor: "gemini",
  },
  {
    id: "ollama:qwen3-vl:2b",
    badge: "100% Private",
    title: "Local on this computer",
    desc: "Runs offline via Ollama (`qwen3-vl:2b`) with local ONNX speech.",
    needsKey: false,
    vendor: "ollama",
  },
  {
    id: "fake:demo",
    badge: "Instant tryout",
    title: "Offline Demo",
    desc: "Try the Cloud Cursor, typed speech bubbles, and Guide ink with no setup.",
    needsKey: false,
    vendor: "fake",
  },
] as const;

export const OnboardingFlow: React.FC<OnboardingFlowProps> = ({
  settings,
  onSavePatch,
  onTestDemo,
  onFinish,
}) => {
  const [step, setStep] = useState(0);
  const [selectedProvider, setSelectedProvider] = useState(settings.provider || "antigravity:hydrogen");
  const [apiVendor, setApiVendor] = useState("gemini");
  const [apiKeyInput, setApiKeyInput] = useState("");
  const [mode, setMode] = useState<ExecutionMode>(settings.mode || "background");
  const [pace, setPace] = useState<CursorPace>(settings.cursor_pace || "balanced");
  const [speakReplies, setSpeakReplies] = useState(settings.speak_replies);
  const [testedBubble, setTestedBubble] = useState(false);

  const selectedCard = PROVIDER_CARDS.find((c) => c.id === selectedProvider) || PROVIDER_CARDS[0];

  const completeOnboarding = async () => {
    const patch: Record<string, unknown> = {
      onboarded: true,
      provider: selectedProvider,
      mode,
      cursor_pace: pace,
      speak_replies: speakReplies,
    };
    if (selectedCard.needsKey && apiKeyInput.trim()) {
      patch.api_keys = { [apiVendor]: apiKeyInput.trim() };
    }
    await onSavePatch(patch);
    onFinish();
  };

  return (
    <div className="sf-modal-shell">
      <div className="sf-modal-header" data-tauri-drag-region>
        <div className="sf-brand-row">
          <div className="sf-mini-cloud" />
          <span className="sf-brand-name">Skyfall Setup</span>
        </div>
        <div className="sf-step-dots">
          {[0, 1, 2, 3].map((i) => (
            <span key={i} className={`sf-step-dot ${i === step ? "active" : i < step ? "done" : ""}`} />
          ))}
        </div>
      </div>

      <div className="sf-modal-body">
        {step === 0 && (
          <div className="sf-onboard-hero">
            <div className="sf-hero-visual">
              <div className="sf-hero-cloud-preview">
                <div className="sf-hero-orb" />
                <div className="sf-hero-pill">Working ■</div>
              </div>
              <div className="sf-hero-bubble">
                I’m ready! Watch my cursor move and read my live replies right on screen.
                <span className="sf-inline-dot" />
              </div>
            </div>
            <h1>Your computer, with a live AI cursor</h1>
            <p className="sf-lead">
              Skyfall launches in <strong>Background Mode</strong> so your real mouse stays free. Whenever a window
              needs foreground control, Skyfall asks you right beside the cursor first.
            </p>
            <div className="sf-feature-chips">
              <span>Background by default</span>
              <span>Live typed bubbles</span>
              <span>Windows · Linux · macOS</span>
              <span>Any AI provider</span>
            </div>
          </div>
        )}

        {step === 1 && (
          <div className="sf-step-pane">
            <h2>Choose your AI provider</h2>
            <p className="sf-sub">You can switch models or add more providers anytime in Settings.</p>
            <div className="sf-card-list">
              {PROVIDER_CARDS.map((card) => (
                <button
                  key={card.id}
                  type="button"
                  className={`sf-choice-card ${selectedProvider === card.id ? "selected" : ""}`}
                  onClick={() => setSelectedProvider(card.id)}
                >
                  <div className="sf-choice-top">
                    <span className="sf-choice-title">{card.title}</span>
                    <span className="sf-choice-badge">{card.badge}</span>
                  </div>
                  <div className="sf-choice-desc">{card.desc}</div>
                </button>
              ))}
            </div>

            {selectedCard.needsKey && (
              <div className="sf-key-box">
                <select
                  className="sf-select"
                  value={apiVendor}
                  onChange={(e) => {
                    const v = e.target.value;
                    setApiVendor(v);
                    const modelMap: Record<string, string> = {
                      gemini: "gemini:gemini-3.1-flash-lite",
                      openai: "openai:gpt-6.1-terra",
                      anthropic: "anthropic:claude-haiku-5-5",
                      openrouter: "openrouter:anthropic/claude-haiku-5.5",
                      deepseek: "deepseek:deepseek-flash",
                    };
                    setSelectedProvider(modelMap[v] || "gemini:gemini-3.1-flash-lite");
                  }}
                >
                  <option value="gemini">Google Gemini (GEMINI_API_KEY)</option>
                  <option value="openai">OpenAI (OPENAI_API_KEY)</option>
                  <option value="anthropic">Anthropic (ANTHROPIC_API_KEY)</option>
                  <option value="openrouter">OpenRouter (OPENROUTER_API_KEY)</option>
                  <option value="deepseek">DeepSeek (DEEPSEEK_API_KEY)</option>
                </select>
                <input
                  type="password"
                  className="sf-input"
                  placeholder="Paste API key (stored locally in ~/.config/skyfall/settings.json)"
                  value={apiKeyInput}
                  onChange={(e) => setApiKeyInput(e.target.value)}
                />
              </div>
            )}
          </div>
        )}

        {step === 2 && (
          <div className="sf-step-pane">
            <h2>Cursor, bubbles & voice</h2>
            <p className="sf-sub">Tune how Skyfall moves and communicates on screen.</p>

            <div className="sf-field">
              <label>Default Control Mode</label>
              <div className="sf-seg-row">
                {(["background", "drive", "guide"] as ExecutionMode[]).map((m) => (
                  <button
                    key={m}
                    type="button"
                    className={`sf-seg-btn ${mode === m ? "active" : ""}`}
                    onClick={() => setMode(m)}
                  >
                    {m === "background" ? "Background (Recommended)" : m === "drive" ? "Visible Drive" : "Guide Only"}
                  </button>
                ))}
              </div>
            </div>

            <div className="sf-field">
              <label>Cursor Glide Speed</label>
              <div className="sf-seg-row">
                {(["deliberate", "balanced", "fastest"] as CursorPace[]).map((p) => (
                  <button
                    key={p}
                    type="button"
                    className={`sf-seg-btn ${pace === p ? "active" : ""}`}
                    onClick={() => setPace(p)}
                  >
                    {p[0].toUpperCase() + p.slice(1)}
                  </button>
                ))}
              </div>
            </div>

            <label className="sf-toggle-row">
              <div>
                <div className="sf-toggle-title">Speak replies out loud</div>
                <div className="sf-toggle-desc">Typed speech bubbles are always visible next to the cursor.</div>
              </div>
              <input
                type="checkbox"
                checked={speakReplies}
                onChange={(e) => setSpeakReplies(e.target.checked)}
              />
            </label>
          </div>
        )}

        {step === 3 && (
          <div className="sf-step-pane">
            <h2>Try it on your real desktop</h2>
            <p className="sf-sub">
              Press <kbd>{settings.shortcuts.toggle_bar}</kbd> anytime to open Skyfall, and{" "}
              <kbd>{settings.shortcuts.emergency_stop}</kbd> to stop immediately.
            </p>

            <div className="sf-practice-grid">
              <button
                type="button"
                className="sf-practice-card"
                onClick={async () => {
                  setTestedBubble(true);
                  await onTestDemo("How are you doing?");
                }}
              >
                <strong>Test Cloud Cursor + Speech Bubble</strong>
                <span>Watch the glowing blue cursor glide and stream a live typed bubble.</span>
              </button>
              <button
                type="button"
                className="sf-practice-card"
                onClick={async () => {
                  setTestedBubble(true);
                  await onTestDemo("show me where to click in guide mode");
                }}
              >
                <strong>Test Guide Mode Ink</strong>
                <span>Draws a glowing highlight circle and arrow without clicking anything.</span>
              </button>
            </div>
            {testedBubble && (
              <div className="sf-ok-banner">Nice! Look at your desktop to see the Cloud Cursor and speech bubble.</div>
            )}
          </div>
        )}
      </div>

      <div className="sf-modal-footer">
        {step > 0 ? (
          <button type="button" className="sf-foot-quiet" onClick={() => setStep(step - 1)}>
            Back
          </button>
        ) : (
          <button type="button" className="sf-foot-quiet" onClick={completeOnboarding}>
            Skip setup
          </button>
        )}

        {step < 3 ? (
          <button type="button" className="sf-foot-primary" onClick={() => setStep(step + 1)}>
            Continue
          </button>
        ) : (
          <button type="button" className="sf-foot-primary" onClick={completeOnboarding}>
            Start using Skyfall
          </button>
        )}
      </div>
    </div>
  );
};
