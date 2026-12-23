import type React from "react";
import { getCurrentWindow } from "@tauri-apps/api/window";

/**
 * Reliable cross-platform window drag initiator for frameless Tauri v2 windows.
 * On Linux GTK3/WebKit2GTK, `data-tauri-drag-region` alone often fails when
 * mousedown lands on child text/SVG nodes; calling `startDragging()` directly
 * on primary-button press outside interactive controls works everywhere.
 */
export function startWindowDrag(e: React.MouseEvent): void {
  if (e.button !== 0) return;
  const target = e.target as HTMLElement | null;
  if (target?.closest("button, input, select, textarea, a, [data-no-drag='true']")) {
    return;
  }
  getCurrentWindow().startDragging().catch(() => {});
}
