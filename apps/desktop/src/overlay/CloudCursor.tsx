import React from "react";
import type { CursorState } from "../shared/protocol";

interface CloudCursorProps {
  state: CursorState;
  angleDeg: number;
  clicking: boolean;
  micLevel: number;
  listening?: boolean;
}

/**
 * Skyfall Stalkless Precision Cursor (v2):
 * - Same sleek STALKLESS black rounded-tip arrowhead with crisp 1.7px white rim
 *   in BOTH idle and active states.
 * - When active (working / listening / thinking): tight, compact, subtle sky-blue
 *   rim glow closely hugging the cursor silhouette (no oversized nebula or sparkles).
 */
export const CloudCursor: React.FC<CloudCursorProps> = ({
  state,
  angleDeg,
  clicking,
  micLevel,
  listening,
}) => {
  const isActive = state !== "idle";

  const glowStyle = !isActive
    ? "drop-shadow(0 2px 5px rgba(0, 0, 0, 0.55))"
    : state === "error"
      ? "drop-shadow(0 0 6px rgba(239, 68, 68, 0.85)) drop-shadow(0 0 12px rgba(239, 68, 68, 0.4))"
      : state === "waiting" || state === "paused"
        ? "drop-shadow(0 0 6px rgba(229, 154, 26, 0.85)) drop-shadow(0 0 12px rgba(229, 154, 26, 0.35))"
        : "drop-shadow(0 0 6px rgba(45, 127, 249, 0.88)) drop-shadow(0 0 13px rgba(130, 195, 255, 0.48))";

  return (
    <div
      className={`sf-cursor-root sf-state-${state} ${clicking ? "sf-clicking" : ""}`}
      style={{ transform: `rotate(${angleDeg.toFixed(2)}deg)` }}
    >
      {/* Subtle compact voice pulse ring ONLY when actively listening */}
      {(listening ?? state === "listening") && (
        <div
          className="sf-listen-ring"
          style={{
            transform: `translate(-50%, -50%) scale(${0.90 + micLevel * 0.5})`,
            opacity: 0.42 + micLevel * 0.58,
          }}
        />
      )}

      {/* Sleek stalkless precision pointer dart (exact hotspot at top-left tip) */}
      <svg
        className="sf-pointer-svg"
        viewBox="0 0 32 32"
        width="26"
        height="26"
        aria-hidden="true"
        style={{ filter: glowStyle }}
      >
        <path
          d="M5.6 4.2 C4.6 3.8, 3.7 4.7, 4.1 5.7 L11.4 25.6 C11.9 26.9, 13.7 26.9, 14.3 25.6 L17.4 18.6 L25.1 15.6 C26.4 15.1, 26.4 13.3, 25.1 12.7 Z"
          fill="#090B0E"
          stroke="#FFFFFF"
          strokeWidth="1.75"
          strokeLinejoin="round"
        />
      </svg>
    </div>
  );
};
