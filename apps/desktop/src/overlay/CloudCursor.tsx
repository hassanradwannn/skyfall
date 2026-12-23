import React from "react";
import type { CursorState } from "../shared/protocol";

interface CloudCursorProps {
  state: CursorState;
  angleDeg: number;
  clicking: boolean;
  micLevel: number;
}

/**
 * Skyfall Cloud-Orb Companion Cursor:
 * - Active states (working, thinking, listening, waiting, done, error):
 *   Glowing multi-lobed blue cloud bloom around a sleek dark rounded directional
 *   pointer arrow (shifts to amber when waiting/paused, rose on error).
 * - Idle state:
 *   Clean minimal black rounded-tip pointer with crisp white outline.
 */
export const CloudCursor: React.FC<CloudCursorProps> = ({
  state,
  angleDeg,
  clicking,
  micLevel,
}) => {
  const showCloud = state !== "idle";

  const palette =
    state === "waiting" || state === "paused"
      ? { c1: "#fde68a", c2: "#f59e0b", c3: "#b45309", glow: "rgba(245, 158, 11, 0.55)" }
      : state === "error"
        ? { c1: "#fecaca", c2: "#ef4444", c3: "#991b1b", glow: "rgba(239, 68, 68, 0.55)" }
        : state === "done"
          ? { c1: "#bae6fd", c2: "#38bdf8", c3: "#0284c7", glow: "rgba(56, 189, 248, 0.55)" }
          : { c1: "#d8f0ff", c2: "#5aaeff", c3: "#2563eb", glow: "rgba(74, 158, 255, 0.62)" };

  return (
    <div
      className={`sf-cursor-root sf-state-${state} ${clicking ? "sf-clicking" : ""}`}
      style={{
        transform: `rotate(${angleDeg.toFixed(2)}deg)`,
      }}
    >
      {/* Audio-reactive concentric rings when listening */}
      {state === "listening" && (
        <>
          <div
            className="sf-listen-ring"
            style={{ transform: `translate(-50%, -50%) scale(${1 + micLevel * 0.75})` }}
          />
          <div
            className="sf-listen-ring sf-listen-ring-outer"
            style={{ transform: `translate(-50%, -50%) scale(${1.35 + micLevel * 1.1})` }}
          />
        </>
      )}

      {/* Glowing multi-lobed cloud-orb aura when active */}
      {showCloud && (
        <div
          className="sf-cloud-aura"
          style={{
            filter: `drop-shadow(0 0 12px ${palette.glow}) drop-shadow(0 4px 10px rgba(0,0,0,0.35))`,
          }}
        >
          <svg viewBox="0 0 88 88" width="66" height="66" aria-hidden="true">
            <defs>
              <radialGradient id="sfCloudGrad" cx="42%" cy="34%" r="65%">
                <stop offset="0%" stopColor={palette.c1} stopOpacity="0.96" />
                <stop offset="52%" stopColor={palette.c2} stopOpacity="0.92" />
                <stop offset="100%" stopColor={palette.c3} stopOpacity="0.88" />
              </radialGradient>
              <linearGradient id="sfShimmer" x1="0%" y1="0%" x2="100%" y2="100%">
                <stop offset="0%" stopColor="#ffffff" stopOpacity="0" />
                <stop offset="50%" stopColor="#ffffff" stopOpacity="0.55" />
                <stop offset="100%" stopColor="#ffffff" stopOpacity="0" />
              </linearGradient>
              <clipPath id="sfCloudClip">
                <path d="M44 10 C53 10, 59 15, 62 21 C69 21, 76 27, 76 36 C76 41, 74 46, 70 49 C73 54, 72 62, 66 67 C61 72, 54 73, 49 70 C46 75, 40 78, 33 76 C26 75, 21 69, 21 62 C14 60, 10 53, 12 45 C13 40, 16 36, 20 34 C19 26, 25 18, 33 17 C36 12, 40 10, 44 10 Z" />
              </clipPath>
            </defs>

            {/* Soft outer feathered cloud halo */}
            <path
              d="M44 10 C53 10, 59 15, 62 21 C69 21, 76 27, 76 36 C76 41, 74 46, 70 49 C73 54, 72 62, 66 67 C61 72, 54 73, 49 70 C46 75, 40 78, 33 76 C26 75, 21 69, 21 62 C14 60, 10 53, 12 45 C13 40, 16 36, 20 34 C19 26, 25 18, 33 17 C36 12, 40 10, 44 10 Z"
              fill="url(#sfCloudGrad)"
              stroke="rgba(255,255,255,0.65)"
              strokeWidth="1.5"
            />

            {/* Soft top specular highlight */}
            <ellipse
              cx="38"
              cy="28"
              rx="14"
              ry="8"
              fill="rgba(255,255,255,0.34)"
              transform="rotate(-22 38 28)"
            />

            {/* Sweeping shimmer band while thinking */}
            {state === "thinking" && (
              <rect
                className="sf-shimmer-rect"
                x="-40"
                y="0"
                width="36"
                height="90"
                fill="url(#sfShimmer)"
                clipPath="url(#sfCloudClip)"
              />
            )}
          </svg>
        </div>
      )}

      {/* Sleek rounded directional pointer arrow (exact hotspot at top-left tip) */}
      <svg
        className={`sf-pointer-svg ${showCloud ? "sf-pointer-in-cloud" : "sf-pointer-minimal"}`}
        viewBox="0 0 32 32"
        width={showCloud ? 24 : 26}
        height={showCloud ? 24 : 26}
        aria-hidden="true"
      >
        <path
          d="M6.2 4.6 C5.1 4.1, 4.1 5.1, 4.6 6.2 L12.4 25.4 C13.0 26.8, 15.0 26.7, 15.5 25.3 L18.2 18.2 L25.3 15.5 C26.7 15.0, 26.8 13.0, 25.4 12.4 Z"
          fill={showCloud ? "#0b1a2f" : "#0b0d12"}
          stroke={showCloud ? "rgba(186, 230, 255, 0.35)" : "#ffffff"}
          strokeWidth={showCloud ? "1.0" : "1.8"}
          strokeLinejoin="round"
        />
      </svg>
    </div>
  );
};
