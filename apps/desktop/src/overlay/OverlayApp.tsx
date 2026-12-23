import React, { useEffect, useRef, useState } from "react";
import { listen } from "@tauri-apps/api/event";
import { invoke } from "@tauri-apps/api/core";
import { CloudCursor } from "./CloudCursor";
import { createFlight, sampleFlight, type CursorPace, type FlightPath, type Point } from "../shared/motion";
import type { BrainEnvelope, CursorState, GuideInk, SomPoint } from "../shared/protocol";

interface ClickRipple {
  id: number;
  x: number;
  y: number;
}

export const OverlayApp: React.FC = () => {
  const [cursorState, setCursorState] = useState<CursorState>("idle");
  const [statusLabel, setStatusLabel] = useState<string>("");
  const [pos, setPos] = useState<Point>({
    x: 240,
    y: 210,
  });
  const [angleDeg, setAngleDeg] = useState(0);
  const [clicking, setClicking] = useState(false);
  const [micLevel, setMicLevel] = useState(0);

  // Floating jet-black Montserrat speech bubble (handles replies AND hands-free voice asks!)
  const [bubbleTargetText, setBubbleTargetText] = useState("");
  const [bubbleVisibleLen, setBubbleVisibleLen] = useState(0);
  const [bubbleStreaming, setBubbleStreaming] = useState(false);
  const [transcriptText, setTranscriptText] = useState("");

  // Guide ink & Set-of-Mark numbers
  const [inks, setInks] = useState<GuideInk[]>([]);
  const [somPoints, setSomPoints] = useState<SomPoint[]>([]);
  const [ripples, setRipples] = useState<ClickRipple[]>([]);

  const posRef = useRef<Point>(pos);
  const flightRef = useRef<FlightPath | null>(null);
  const bubbleFadeTimer = useRef<number | null>(null);

  // 60-120fps smooth Bézier cursor flight loop (use performance.now() directly so WebKit2GTK rAF epoch mismatches never freeze flight!)
  useEffect(() => {
    let rafId = 0;
    const tick = () => {
      const flight = flightRef.current;
      if (flight) {
        const sample = sampleFlight(flight, performance.now());
        posRef.current = sample.point;
        setPos(sample.point);
        setAngleDeg(sample.angleDeg);
        if (sample.done) {
          flightRef.current = null;
          setAngleDeg(0);
        }
      }
      rafId = requestAnimationFrame(tick);
    };
    rafId = requestAnimationFrame(tick);
    return () => cancelAnimationFrame(rafId);
  }, []);

  // Type-on character reveal for crisp live Montserrat response bubble
  useEffect(() => {
    if (!bubbleTargetText) {
      setBubbleVisibleLen(0);
      return;
    }
    if (bubbleVisibleLen >= bubbleTargetText.length) {
      return;
    }
    const id = window.setInterval(() => {
      setBubbleVisibleLen((n) => Math.min(bubbleTargetText.length, n + 2));
    }, 18);
    return () => window.clearInterval(id);
  }, [bubbleTargetText, bubbleVisibleLen]);

  // Overlay is ALWAYS 100% click-through (hands-free!) and hidden when idle
  useEffect(() => {
    const hasVisual = Boolean(
      cursorState !== "idle" ||
        bubbleTargetText ||
        transcriptText ||
        inks.length > 0 ||
        somPoints.length > 0,
    );
    invoke("set_overlay_visible", { visible: hasVisual }).catch(() => {});
    invoke("set_overlay_interactive", { interactive: false }).catch(() => {});
  }, [cursorState, bubbleTargetText, transcriptText, inks.length, somPoints.length]);

  useEffect(() => {
    let unlisten: (() => void) | undefined;
    listen<BrainEnvelope>("skyfall://brain-event", (event) => {
      const msg = event.payload;
      const d = msg.data || {};
      switch (msg.type) {
        case "cursor.state": {
          const st = (d.state as CursorState) || "idle";
          setCursorState(st);
          setStatusLabel(String(d.label || ""));
          if (st === "done") {
            window.setTimeout(() => {
              setCursorState((cur) => (cur === "done" ? "idle" : cur));
              setStatusLabel("");
            }, 3200);
          } else if (st === "error") {
            window.setTimeout(() => {
              setCursorState((cur) => (cur === "error" ? "idle" : cur));
              setStatusLabel("");
            }, 6500);
          }
          break;
        }
        case "cursor.move": {
          const x = Number(d.x ?? posRef.current.x);
          const y = Number(d.y ?? posRef.current.y);
          const pace = (d.pace as CursorPace) || "balanced";
          flightRef.current = createFlight(posRef.current, { x, y }, pace, performance.now());
          break;
        }
        case "cursor.click_fx": {
          const x = Number(d.x ?? posRef.current.x);
          const y = Number(d.y ?? posRef.current.y);
          setClicking(true);
          window.setTimeout(() => setClicking(false), 180);
          const rid = Date.now() + Math.random();
          setRipples((prev) => [...prev, { id: rid, x, y }]);
          window.setTimeout(() => {
            setRipples((prev) => prev.filter((r) => r.id !== rid));
          }, 480);
          break;
        }
        case "bubble.stream": {
          const text = String(d.text || "");
          const streaming = Boolean(d.streaming);
          setBubbleTargetText(text);
          setBubbleStreaming(streaming);
          if (bubbleFadeTimer.current) {
            window.clearTimeout(bubbleFadeTimer.current);
            bubbleFadeTimer.current = null;
          }
          if (!streaming && text) {
            const words = text.split(/\s+/).length;
            const holdMs = Math.max(4500, Math.min(12000, 3500 + words * 180));
            bubbleFadeTimer.current = window.setTimeout(() => {
              setBubbleTargetText("");
              setBubbleVisibleLen(0);
            }, holdMs);
          }
          break;
        }
        case "bubble.transcript": {
          const text = String(d.text || "");
          setTranscriptText(text);
          if (d.final) {
            window.setTimeout(() => setTranscriptText(""), 2400);
          }
          break;
        }
        case "bubble.clear": {
          setBubbleTargetText("");
          setBubbleVisibleLen(0);
          setTranscriptText("");
          break;
        }
        case "guide.draw": {
          const ink: GuideInk = {
            id: `${Date.now()}-${Math.random()}`,
            shape: (d.shape as GuideInk["shape"]) || "circle",
            x: typeof d.x === "number" ? d.x : undefined,
            y: typeof d.y === "number" ? d.y : undefined,
            r: typeof d.r === "number" ? d.r : undefined,
            x1: typeof d.x1 === "number" ? d.x1 : undefined,
            y1: typeof d.y1 === "number" ? d.y1 : undefined,
            x2: typeof d.x2 === "number" ? d.x2 : undefined,
            y2: typeof d.y2 === "number" ? d.y2 : undefined,
            w: typeof d.w === "number" ? d.w : undefined,
            h: typeof d.h === "number" ? d.h : undefined,
            createdAt: Date.now(),
          };
          setInks((prev) => [...prev, ink]);
          window.setTimeout(() => {
            setInks((prev) => prev.filter((item) => item.id !== ink.id));
          }, 6500);
          break;
        }
        case "guide.clear": {
          setInks([]);
          setSomPoints([]);
          break;
        }
        case "som.numbers": {
          const pts = Array.isArray(d.points) ? (d.points as SomPoint[]) : [];
          setSomPoints(pts);
          break;
        }
        case "voice.level": {
          setMicLevel(Math.max(0, Math.min(1, Number(d.level || 0))));
          break;
        }
      }
    }).then((fn) => {
      unlisten = fn;
    });

    const unlistenMicPromise = listen<number>("skyfall://mic-level", (ev) => {
      setMicLevel(Math.max(0, Math.min(1, ev.payload || 0)));
    });

    return () => {
      if (unlisten) unlisten();
      unlistenMicPromise.then((fn) => fn());
    };
  }, []);

  // Clamp speech bubble cleanly inside screen viewport (safe fallback if innerWidth is still hydrating)
  const vw = window.innerWidth > 100 ? window.innerWidth : window.screen.width || 1280;
  const vh = window.innerHeight > 100 ? window.innerHeight : window.screen.height || 800;
  const bubbleLeft = Math.max(16, Math.min(vw - 380, pos.x - 160));
  const bubbleTop = pos.y + 72 > vh - 140 ? Math.max(16, pos.y - 125) : pos.y + 66;
  const shownBubbleText = bubbleTargetText.slice(0, bubbleVisibleLen);
  const showDot = bubbleStreaming || bubbleVisibleLen < bubbleTargetText.length;

  return (
    <div className="sf-overlay-stage">
      {/* Guide Mode SVG Ink Layer */}
      <svg className="sf-ink-layer" width="100%" height="100%">
        <defs>
          <marker id="sfArrowHead" markerWidth="10" markerHeight="10" refX="7" refY="3.5" orient="auto">
            <polygon points="0 0, 8 3.5, 0 7" fill="#2D7FF9" />
          </marker>
        </defs>
        {inks.map((ink) => {
          if (ink.shape === "circle" && ink.x !== undefined && ink.y !== undefined) {
            return <circle key={ink.id} className="sf-ink-circle" cx={ink.x} cy={ink.y} r={ink.r || 36} />;
          }
          if (
            ink.shape === "arrow" &&
            ink.x1 !== undefined &&
            ink.y1 !== undefined &&
            ink.x2 !== undefined &&
            ink.y2 !== undefined
          ) {
            return (
              <line
                key={ink.id}
                className="sf-ink-arrow"
                x1={ink.x1}
                y1={ink.y1}
                x2={ink.x2}
                y2={ink.y2}
                markerEnd="url(#sfArrowHead)"
              />
            );
          }
          if (ink.shape === "highlight" && ink.x !== undefined && ink.y !== undefined) {
            return (
              <rect
                key={ink.id}
                className="sf-ink-highlight"
                x={ink.x}
                y={ink.y}
                width={ink.w || 120}
                height={ink.h || 40}
                rx={10}
              />
            );
          }
          return null;
        })}
      </svg>

      {/* Set-of-Mark element number badges */}
      {somPoints.map((pt) => (
        <div key={pt.index} className="sf-som-badge" style={{ left: pt.x, top: pt.y }}>
          {pt.index}
        </div>
      ))}

      {/* Click ripple bursts */}
      {ripples.map((r) => (
        <div key={r.id} className="sf-click-ripple" style={{ left: r.x, top: r.y }} />
      ))}

      {/* Stalkless Cursor + Compact Frosted Status Pill */}
      <div
        className="sf-cursor-anchor"
        style={{ transform: `translate3d(${pos.x}px, ${pos.y}px, 0)` }}
      >
        <CloudCursor state={cursorState} angleDeg={angleDeg} clicking={clicking} micLevel={micLevel} />

        {cursorState !== "idle" && statusLabel && (
          <div className="sf-status-pill">
            {cursorState === "listening" ? (
              <span className="sf-listen-dot" />
            ) : (
              <span className="sf-stop-indicator">
                <span className="sf-stop-square" />
              </span>
            )}
            <span className="sf-status-text">{statusLabel}</span>
          </div>
        )}
      </div>

      {/* Live user voice transcript pill */}
      {transcriptText && (
        <div className="sf-transcript-bubble" style={{ left: bubbleLeft, top: Math.max(12, bubbleTop - 44) }}>
          “{transcriptText}”
        </div>
      )}

      {/* Jet-Black Montserrat Floating Speech Bubble (replies + hands-free voice asks!) */}
      {bubbleTargetText && (
        <div className="sf-response-bubble" style={{ left: bubbleLeft, top: bubbleTop }} role="status">
          <span>{shownBubbleText}</span>
          {showDot && <span className="sf-stream-dot" aria-hidden="true" />}
        </div>
      )}
    </div>
  );
};
