import React, { useEffect, useState } from "react";
import { RefreshCw } from "lucide-react";
import { SkyfallLogo } from "../shared/SkyfallLogo";
import { CustomSelect } from "../shared/CustomSelect";
import { startWindowDrag } from "../shared/windowDrag";
import { CloudCursor } from "../overlay/CloudCursor";
import {
  AUTO_INSTALL_VENDORS,
  EFFORT_OPTIONS,
  PROVIDER_FAMILIES,
  sortProvidersByReadiness,
  splitProviderSpec,
  type CursorPace,
  type DiagnosticsState,
  type EffortLevel,
  type ExecutionMode,
  type LiveModelCatalog,
  type ProviderCliProgress,
  type SkyfallSettings,
} from "../shared/protocol";

interface OnboardingFlowProps {
  settings: SkyfallSettings;
  diagnostics: DiagnosticsState | null;
  connected: boolean;
  cliProgress?: ProviderCliProgress | null;
  modelCatalogs: Record<string, LiveModelCatalog>;
  onFetchModels: (vendor: string) => void;
  onInstallCli: (vendor: string) => Promise<void>;
  onLoginCli: (vendor: string) => Promise<void>;
  onSavePatch: (patch: Record<string, unknown>) => Promise<void>;
  onTestDemo: (prompt: string) => Promise<void>;
  onFinish: () => void;
}

export const OnboardingFlow: React.FC<OnboardingFlowProps> = ({
  settings,
  diagnostics,
  connected,
  cliProgress,
  modelCatalogs,
  onFetchModels,
  onInstallCli,
  onLoginCli,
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
  const [mode, setMode] = useState<ExecutionMode>(settings.mode || "drive");
  const [pace, setPace] = useState<CursorPace>(settings.cursor_pace || "balanced");
  const [speakReplies, setSpeakReplies] = useState(settings.speak_replies);
  const [tested, setTested] = useState(false);
  const [userPickedVendor, setUserPickedVendor] = useState(false);

  // Auto-select the first ready provider on clean installs (e.g. Antigravity -> ChatGPT -> Ollama)
  useEffect(() => {
    if (userPickedVendor || !diagnostics?.providers) return;
    if (diagnostics.providers[vendor]?.ready) return;
    const preferredOrder = ["antigravity", "chatgpt", "ollama", "lmstudio", "gemini", "openai", "anthropic", "openrouter"];
    const firstReady = preferredOrder.find((v) => diagnostics.providers?.[v]?.ready);
    if (firstReady) {
      setVendor(firstReady);
      const fam = PROVIDER_FAMILIES.find((f) => f.vendor === firstReady);
      if (fam?.models.length) setModel(fam.models[0].id);
    }
  }, [diagnostics, userPickedVendor]);

  const family = PROVIDER_FAMILIES.find((f) => f.vendor === vendor) || PROVIDER_FAMILIES[0];
  const liveCatalog = modelCatalogs[vendor];
  const modelOptions = liveCatalog?.models?.length ? liveCatalog.models : family.models;

  useEffect(() => {
    if (step === 1) {
      onFetchModels(vendor);
    }
  }, [step, vendor]);

  useEffect(() => {
    if (liveCatalog?.models?.length && !liveCatalog.models.some((m) => m.id === model)) {
      setModel(liveCatalog.models[0].id);
    }
  }, [liveCatalog]);

  const sortedFamilies = sortProvidersByReadiness(PROVIDER_FAMILIES, diagnostics);
  const detectedReady = sortedFamilies.filter(
    (f) => f.vendor !== "fake" && diagnostics?.providers?.[f.vendor]?.ready,
  );
  const vendorStatus = diagnostics?.providers?.[vendor];
  const vendorNeedsCliInstall =
    AUTO_INSTALL_VENDORS.has(vendor) && diagnostics !== null && !vendorStatus?.ready;
  const activeCliProg = cliProgress && cliProgress.vendor === vendor ? cliProgress : null;
  const agySignedIn =
    vendor === "antigravity" && Boolean(vendorStatus?.ready) && liveCatalog?.source === "live";
  const agyNeedsSignIn =
    vendor === "antigravity" &&
    Boolean(vendorStatus?.ready) &&
    liveCatalog !== undefined &&
    liveCatalog.source !== "live";
  const showCliCallout =
    vendorNeedsCliInstall ||
    agyNeedsSignIn ||
    Boolean(activeCliProg && (activeCliProg.active || !agySignedIn));

  const selectVendor = (v: string) => {
    setUserPickedVendor(true);
    setVendor(v);
    const fam = PROVIDER_FAMILIES.find((f) => f.vendor === v);
    if (fam && fam.models.length > 0) {
      setModel(fam.models[0].id);
    }
    // Automatically install the chosen provider's CLI into PATH if missing
    if (AUTO_INSTALL_VENDORS.has(v) && diagnostics && !diagnostics.providers?.[v]?.ready) {
      void onInstallCli(v);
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
      <header className="sf-header sf-draggable" onMouseDown={startWindowDrag}>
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

            <div className="sf-field">
              <label>
                Provider
                {detectedReady.length > 0 && (
                  <span style={{ marginLeft: 8, color: "#4ade80", fontWeight: 500 }}>
                    · Detected: {detectedReady.map((f) => f.name).slice(0, 2).join(", ")}
                  </span>
                )}
              </label>
              <CustomSelect
                value={vendor}
                placeholder="Select a provider…"
                searchPlaceholder="Filter providers…"
                options={sortedFamilies.map((f) => {
                  const status = diagnostics?.providers?.[f.vendor];
                  const fCat = modelCatalogs[f.vendor];
                  const agyKnownLive = f.vendor === "antigravity" && fCat?.source === "live";
                  const agyKnownSignedOut =
                    f.vendor === "antigravity" &&
                    Boolean(status?.ready) &&
                    fCat !== undefined &&
                    fCat.source !== "live";
                  const badgeReady = agyKnownSignedOut ? false : status?.ready;
                  const detail = agyKnownLive
                    ? "Signed in (agy CLI)"
                    : agyKnownSignedOut
                      ? "Sign in required (agy CLI)"
                      : status?.detail;
                  const isRec = Boolean(badgeReady) && f.vendor !== "fake";
                  return {
                    id: f.vendor,
                    label: f.name,
                    subtitle: f.subtitle,
                    badge: status && detail ? (isRec ? `Recommended · ${detail}` : detail) : undefined,
                    badgeReady,
                  };
                })}
                onChange={selectVendor}
              />
              <div className="sf-hint">{family.subtitle}</div>
            </div>

            <div className="sf-grid-2" style={{ marginTop: 12 }}>
              <div className="sf-field">
                <div className="sf-label-row">
                  <label>Model</label>
                  <button
                    type="button"
                    className="sf-refresh-link"
                    onClick={() => onFetchModels(vendor)}
                    title="Fetch live available models from provider"
                  >
                    <RefreshCw size={11} />
                    <span>{liveCatalog?.source === "live" ? "Live" : "Refresh"}</span>
                  </button>
                </div>
                <CustomSelect
                  value={model}
                  options={modelOptions}
                  loading={!liveCatalog && step === 1}
                  searchPlaceholder="Filter models…"
                  onChange={setModel}
                />
                {liveCatalog?.note && <div className="sf-hint">{liveCatalog.note}</div>}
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

            {showCliCallout && (
              <div className="sf-install-callout" style={{ marginTop: 10 }}>
                <strong>
                  {activeCliProg?.active
                    ? `Installing ${family.name} CLI…`
                    : agyNeedsSignIn
                      ? `Sign in to ${family.name}`
                      : vendorStatus?.ready
                        ? `${family.name} CLI ready`
                        : `${family.name} CLI not installed yet`}
                </strong>
                <span>
                  {activeCliProg?.message ||
                    (agyNeedsSignIn
                      ? "Click Sign in to run `agy` in a terminal and connect your account."
                      : `Skyfall can automatically install the ${family.name} CLI and add it to PATH.`)}
                </span>
                <div className="sf-inline-row" style={{ marginTop: 8 }}>
                  {!vendorStatus?.ready && (
                    <button
                      type="button"
                      className="sf-btn-primary"
                      disabled={Boolean(activeCliProg?.active)}
                      onClick={() => onInstallCli(vendor)}
                    >
                      {activeCliProg?.active ? "Installing…" : "Install CLI & add to PATH"}
                    </button>
                  )}
                  {(vendor === "antigravity" || vendor === "chatgpt") &&
                    vendorStatus?.ready &&
                    !agySignedIn && (
                      <>
                        <button
                          type="button"
                          className="sf-btn-secondary"
                          onClick={() => onLoginCli(vendor)}
                        >
                          Sign in
                        </button>
                        {vendor === "antigravity" && (
                          <button
                            type="button"
                            className="sf-btn-secondary"
                            onClick={() => onFetchModels(vendor)}
                          >
                            Refresh
                          </button>
                        )}
                      </>
                    )}
                </div>
              </div>
            )}

            {family.needsKey && (
              <div className="sf-field" style={{ marginTop: 8 }}>
                <label>API key ({family.keyEnv})</label>
                <input
                  type="password"
                  className="sf-input"
                  placeholder="Stored locally on this machine"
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
              Press <kbd>{settings.shortcuts.toggle_bar}</kbd> to open the bar,{" "}
              <kbd>{settings.shortcuts.toggle_listen}</kbd> to start listening, and double-tap{" "}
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

        <div className="sf-sidebar-foot" style={{ border: "none", padding: 0 }}>
          <span className={`sf-conn-dot ${connected ? "online" : ""}`} />
          <span>{connected ? "Engine ready" : "Starting engine…"}</span>
        </div>

        {step < 3 ? (
          <button
            type="button"
            className="sf-btn-primary"
            onClick={() => {
              if (step === 1 && vendorNeedsCliInstall && !activeCliProg?.active) {
                void onInstallCli(vendor);
              }
              setStep(step + 1);
            }}
          >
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
