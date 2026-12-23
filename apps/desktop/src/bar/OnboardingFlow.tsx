import React, { useState } from "react";
import { SkyfallLogo } from "../shared/SkyfallLogo";
import { CloudCursor } from "../overlay/CloudCursor";
import {
  EFFORT_OPTIONS,
  PROVIDER_FAMILIES,
  splitProviderSpec,
  type CursorPace,
  type EffortLevel,
  type ExecutionMode,
  type SkyfallSettings,
} from "../shared/protocol";

interface OnboardingFlowProps {
  settings: SkyfallSettings;
  onSavePatch: (patch: Record<string, unknown>) => Promise<void>;
  onTestDemo: (prompt: string) => Promise<void>;
  onFinish: () => void;
}

const ONBOARD_VENDORS = ["antigravity", "chatgpt", "gemini", "openai", "ollama", "fake"];

export const OnboardingFlow: React.FC<OnboardingFlowProps> = ({
  settings,
  onSavePatch,
  onTestDemo,
  onFinish,
}) => {
  const initial = splitProviderSpec(settings.provider || "antigravity:hydrogen");
  const [step, setStep] = useState(0);
  const [vendor, setVendor] = useState(initial.vendor);
  const [model, setModel] = useState(initial.model || "hydrogen");
  const [effort, setEffort] = useState<EffortLevel>(settings.effort || "low");
  const [apiKeyInput, setApiKeyInput] = useState("");
  const [mode, setMode] = useState<ExecutionMode>(settings.mode || "background");
  const [pace, setPace] = useState<CursorPace>(settings.cursor_pace || "balanced");
  const [speakReplies, setSpeakReplies] = useState(settings.speak_replies);
  const [tested, setTested] = useState(false);

  const family = PROVIDER_FAMILIES.find((f) => f.vendor === vendor) || PROVIDER_FAMILIES[0];

  const selectVendor = (v: string) => {
    setVendor(v);
    const fam = PROVIDER_FAMILIES.find((f) => f.vendor === v);
    if (fam && fam.models.length > 0) {
      setModel(fam.models[0].id);
    }
  };

  const completeOnboarding = async () => {
    const spec = `${vendor}:${model || family.models[0]?.id || "default"}`;
    const patch: Record<string, unknown> = {
      onboarded: true,
      provider: spec,
      effort,
      mode,
      cursor_pace: pace,
      speak_replies: speakReplies,
    };
    if (family.needsKey && apiKeyInput.trim()) {
      patch.api_keys = { [vendor]: apiKeyInput.trim() };
    }
    await onSavePatch(patch);
    onFinish();
  };

  return (
    <div className="sf-window">
      <header className="sf-header">
        <div className="sf-brand" data-tauri-drag-region>
          <SkyfallLogo size={20} />
          <span className="sf-brand-title" data-tauri-drag-region>Skyfall</span>
        </div>
        <div className="sf-progress" aria-label={`Step ${step + 1} of 4`}>
          {[0, 1, 2, 3].map((i) => (
            <span
              key={i}
              className={`sf-progress-seg ${i === step ? "active" : i < step ? "done" : ""}`}
            />
          ))}
        </div>
      </header>

      <main className="sf-body">
        {step === 0 && (
          <div className="sf-hero-step">
            <div className="sf-stage">
              <div className="sf-stage-scene">
                <div className="sf-stage-cursor-col">
                  <div className="sf-stage-cursor-wrap">
                    <CloudCursor state="working" angleDeg={0} clicking={false} micLevel={0} />
                  </div>
                  <div className="sf-stage-pill">
                    <span className="sf-stage-stop" />
                    <span>Working</span>
                  </div>
                </div>
                <div className="sf-stage-bubble">
                  Ready when you are. Speak or type anywhere.
                  <span className="sf-stage-dot" />
                </div>
              </div>
            </div>

            <div className="sf-hero-copy">
              <h1>Meet Skyfall</h1>
              <p>
                Runs quietly in the background while your mouse stays free. Ask and approve
                everything hands-free by voice.
              </p>
            </div>
          </div>
        )}

        {step === 1 && (
          <div className="sf-pane">
            <h2>Choose your AI provider</h2>
            <p className="sf-muted">Pick a provider, model, and reasoning effort. You can change this anytime.</p>

            <div className="sf-list">
              {PROVIDER_FAMILIES.filter((f) => ONBOARD_VENDORS.includes(f.vendor)).map((f) => (
                <button
                  key={f.vendor}
                  type="button"
                  className={`sf-row-btn ${vendor === f.vendor ? "selected" : ""}`}
                  onClick={() => selectVendor(f.vendor)}
                >
                  <div>
                    <div className="sf-row-title">{f.name}</div>
                    <div className="sf-row-sub">{f.subtitle}</div>
                  </div>
                  {vendor === f.vendor && (
                    <span className="sf-active-tag">
                      <span className="sf-zenith-dot" />
                      Selected
                    </span>
                  )}
                </button>
              ))}
            </div>

            <div className="sf-grid-2" style={{ marginTop: 12 }}>
              <div className="sf-field">
                <label>Model</label>
                <select className="sf-select" value={model} onChange={(e) => setModel(e.target.value)}>
                  {family.models.map((m) => (
                    <option key={m.id} value={m.id}>
                      {m.label}
                    </option>
                  ))}
                </select>
              </div>

              {family.supportsEffort && (
                <div className="sf-field">
                  <label>Reasoning effort</label>
                  <div className="sf-seg">
                    {EFFORT_OPTIONS.map((opt) => (
                      <button
                        key={opt.id}
                        type="button"
                        className={`sf-seg-item ${effort === opt.id ? "active" : ""}`}
                        onClick={() => setEffort(opt.id)}
                        title={opt.hint}
                      >
                        {opt.label}
                      </button>
                    ))}
                  </div>
                </div>
              )}
            </div>

            {family.needsKey && (
              <div className="sf-field" style={{ marginTop: 8 }}>
                <label>API key ({family.keyEnv})</label>
                <input
                  type="password"
                  className="sf-input"
                  placeholder="Stored locally in ~/.config/skyfall/settings.json"
                  value={apiKeyInput}
                  onChange={(e) => setApiKeyInput(e.target.value)}
                />
              </div>
            )}
          </div>
        )}

        {step === 2 && (
          <div className="sf-pane">
            <h2>Cursor & voice preferences</h2>
            <p className="sf-muted">
              Background mode keeps your physical mouse free and asks by voice before using foreground.
            </p>

            <div className="sf-field">
              <label>Default control mode</label>
              <div className="sf-seg">
                {(
                  [
                    ["background", "Background"],
                    ["drive", "Visible Drive"],
                    ["guide", "Guide Only"],
                  ] as [ExecutionMode, string][]
                ).map(([id, label]) => (
                  <button
                    key={id}
                    type="button"
                    className={`sf-seg-item ${mode === id ? "active" : ""}`}
                    onClick={() => setMode(id)}
                  >
                    {label}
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
                    className={`sf-seg-item ${pace === p ? "active" : ""}`}
                    onClick={() => setPace(p)}
                  >
                    {p[0].toUpperCase() + p.slice(1)}
                  </button>
                ))}
              </div>
            </div>

            <label className="sf-toggle-card">
              <div>
                <div className="sf-row-title">Speak replies out loud</div>
                <div className="sf-row-sub">Floating black speech bubbles always remain visible.</div>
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
          <div className="sf-pane">
            <h2>Try Skyfall hands-free</h2>
            <p className="sf-muted">
              Press <kbd>{settings.shortcuts.toggle_bar}</kbd> to open the bar anywhere, and double-tap{" "}
              <kbd>Esc</kbd> anytime to cancel everything and return to idle.
            </p>

            <div className="sf-grid-2">
              <button
                type="button"
                className="sf-action-card"
                onClick={async () => {
                  setTested(true);
                  await onTestDemo("How are you doing?");
                }}
              >
                <div className="sf-row-title">Test cursor & speech bubble</div>
                <div className="sf-row-sub">Watch the stalkless cursor glide and stream a reply.</div>
              </button>

              <button
                type="button"
                className="sf-action-card"
                onClick={async () => {
                  setTested(true);
                  await onTestDemo("show me where to click in guide mode");
                }}
              >
                <div className="sf-row-title">Test Guide mode ink</div>
                <div className="sf-row-sub">Highlights targets on screen without clicking.</div>
              </button>
            </div>

            {tested && (
              <div className="sf-notice">
                Look at your desktop — press Esc twice at any time to clear and return to idle.
              </div>
            )}
          </div>
        )}
      </main>

      <footer className="sf-footer">
        {step > 0 ? (
          <button type="button" className="sf-btn-ghost" onClick={() => setStep(step - 1)}>
            Back
          </button>
        ) : (
          <button type="button" className="sf-btn-ghost" onClick={completeOnboarding}>
            Skip
          </button>
        )}

        {step < 3 ? (
          <button type="button" className="sf-btn-primary" onClick={() => setStep(step + 1)}>
            Continue
          </button>
        ) : (
          <button type="button" className="sf-btn-primary" onClick={completeOnboarding}>
            Get started
          </button>
        )}
      </footer>
    </div>
  );
};
