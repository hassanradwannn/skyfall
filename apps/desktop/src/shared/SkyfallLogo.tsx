import React from "react";

interface SkyfallLogoProps {
  size?: number;
  monochrome?: boolean;
}

/**
 * Official Skyfall Split-Wing Stalkless Cursor Mark.
 * Frosted zenith-blue glass wings by default, or pure white monochrome.
 */
export const SkyfallLogo: React.FC<SkyfallLogoProps> = ({ size = 22, monochrome = false }) => {
  const uid = React.useId().replace(/:/g, "");
  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 32 32"
      fill="none"
      aria-hidden="true"
      style={{ flexShrink: 0, display: "block" }}
    >
      {!monochrome && (
        <defs>
          <linearGradient id={`sfWingTop-${uid}`} x1="4" y1="4" x2="28" y2="18" gradientUnits="userSpaceOnUse">
            <stop offset="0%" stopColor="#CBE5FF" />
            <stop offset="55%" stopColor="#5AA4FF" />
            <stop offset="100%" stopColor="#2563EB" />
          </linearGradient>
          <linearGradient id={`sfWingBot-${uid}`} x1="4" y1="6" x2="18" y2="28" gradientUnits="userSpaceOnUse">
            <stop offset="0%" stopColor="#A8D4FF" />
            <stop offset="60%" stopColor="#2D7FF9" />
            <stop offset="100%" stopColor="#1D4ED8" />
          </linearGradient>
        </defs>
      )}
      {/* Upper split wing */}
      <path
        d="M5.6 4.4 L27.6 14.4 C28.4 14.8 28.3 15.9 27.4 16.2 L18.2 19.2 L5.6 4.4 Z"
        fill={monochrome ? "#FFFFFF" : `url(#sfWingTop-${uid})`}
        stroke={monochrome ? "none" : "rgba(224, 242, 254, 0.55)"}
        strokeWidth={monochrome ? "0" : "0.6"}
        strokeLinejoin="round"
      />
      {/* Lower split wing */}
      <path
        d="M4.4 6.2 L16.4 20.4 L13.4 27.6 C13.0 28.4 11.9 28.4 11.6 27.5 L4.4 6.2 Z"
        fill={monochrome ? "#FFFFFF" : `url(#sfWingBot-${uid})`}
        stroke={monochrome ? "none" : "rgba(224, 242, 254, 0.45)"}
        strokeWidth={monochrome ? "0" : "0.6"}
        strokeLinejoin="round"
      />
    </svg>
  );
};
