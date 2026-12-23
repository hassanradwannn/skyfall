import React, { useEffect, useRef, useState } from "react";
import { listen } from "@tauri-apps/api/event";
import { invoke } from "@tauri-apps/api/core";
import { CloudCursor } from "./CloudCursor";
import { createFlight, sampleFlight, type CursorPace, type FlightPath, type Point } from "../shared/motion";
import type {
  BrainEnvelope,
  ConfirmPrompt,
  CursorState,
  ForegroundPrompt,
  ForegroundScope,
  GuideInk,
  SomPoint,
} from "../shared/protocol";

interface ClickRipple {
  id: number;
  x: number;
  y: number;
}

interface TrailDot {
  id: number;
  x: number;
  y: number;
  alpha: number;
}

export const OverlayApp: React.FC = () => {
  const [cursorState, setCursorState] = useState<CursorState>("idle");
  const [statusLabel, setStatusLabel] = useState<string>("");
  const [pos, setPos] = useState<Point>({ x: Math.round(window.innerWidth * 0.5), y: Math.round(window.innerHeight * 0.35) });
  const [angleDeg, setAngleDeg] = useState(0);
  const [clicking, setClicking] = useState(false);
  const [micLevel, setMicLevel] = useState(0);

  // Floating dark typed response bubble (exact look from user screenshots)
  const [bubbleTargetText, setBubbleTargetText] = useState("");
  const [bubbleVisibleLen, setBubbleVisibleLen] = useState(0);
  const [bubbleStreaming, setBubbleStreaming] = useState(false);
  const [transcriptText, setTranscriptText] = useState("");

  // Interactive inline pills (anchored right beside the cursor!)
  const [fgPrompt, setFgPrompt] = useState<ForegroundPrompt | null>(null);
  const [confirmPrompt, setConfirmPrompt] = useState<ConfirmPrompt | null>(null);

  // Guide ink & Set-of-Mark numbers
  const [inks, setInks] = useState<GuideInk[]>([]);
  const [somPoints, setSomPoints] = useState<SomPoint[]>([]);
  const [ripples, setRipples] = useState<ClickRipple[]>([]);
  const [trail, setTrail] = useState<TrailDot[]>([]);

  const posRef = useRef<Point>(pos);
  const flightRef = useRef<FlightPath | null>(null);
  const trailSeq = useRef(0);
  const bubbleFadeTimer = useRef<number | null>(null);

  // 60-120fps smooth Bézier cursor flight loop
  useEffect(() => {
    let rafId = 0;
    const tick = (now: number) => {
      const flight = flightRef.current;
      if (flight) {
        const sample = sampleFlight(flight, now);
        posRef.current = sample.point;
        setPos(sample.point);
        setAngleDeg(sample.angleDeg);
        trailSeq.current += 1;
        if (trailSeq.current % 2 === 0) {
          const dot: TrailDot = {
            id: trailSeq.current,
            x: sample.point.x,
            y: sample.point.y,
            alpha: 0.65,
          };
          setTrail((prev) => [...prev.slice(-10), dot]);
        }
        if (sample.done) {
          flightRef.current = null;
          setAngleDeg(0);
          setTimeout(() => setTrail([]), 280);
        }
      }
      rafId = requestAnimationFrame(tick);
    };
    rafId = requestAnimationFrame(tick);
    return () => cancelAnimationFrame(rafId);
  }, []);

  // Type-on character reveal for crisp live response bubble (20ms/char)
  useEffect(() => {
    if (!bubbleTargetText) {
      setBubbleVisibleLen(0);
      return;
    }
    if (bubbleVisibleLen >= bubbleTargetText.length) {
      return;
    }
    const id = window.setInterval(() => {
      setBubbleVisibleLen((n) => {
        const next = Math.min(bubbleTargetText.length, n + 2);
        return next;
      });
    }, 18);
    return () => window.clearInterval(id);
  }, [bubbleTargetText, bubbleVisibleLen]);

  // Show the fullscreen overlay ONLY when Skyfall is active (cursor moving, bubble shown, ink, or prompt)
  // so it NEVER covers or steals clicks from Settings, Onboarding, or other windows when idle!
  const interactiveRef = useRef<HTMLDivElement | null>(null);
  useEffect(() => {
    const hasVisual = Boolean(
      cursorState !== "idle" ||
        bubbleTargetText ||
        transcriptText ||
        fgPrompt ||
        confirmPrompt ||
        inks.length > 0 ||
        somPoints.length > 0,
    );
    invoke("set_overlay_visible", { visible: hasVisual }).catch(() => {});
    // Only capture mouse clicks on overlay when an explicit approval pill is awaiting click
    const needsClick = Boolean(fgPrompt || confirmPrompt);
    invoke("set_overlay_interactive", { interactive: needsClick }).catch(() => {});
  }, [cursorState, bubbleTargetText, transcriptText, fgPrompt, confirmPrompt, inks.length, somPoints.length]);

  // Subscribe to brain events forwarded by Rust Tauri host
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
            }, 3500);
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
          }, 520);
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
        case "foreground.request": {
          setFgPrompt({
            id: String(d.id || ""),
            reason: String(d.reason || "This window needs foreground access to click or type."),
            x: typeof d.x === "number" ? d.x : undefined,
            y: typeof d.y === "number" ? d.y : undefined,
            timeoutS: Number(d.timeout_s || 24),
          });
          break;
        }
        case "confirm.request": {
          setConfirmPrompt({
            id: String(d.id || ""),
            summary: String(d.summary || "Allow this action?"),
            timeoutS: Number(d.timeout_s || 24),
            requirePhysical: Boolean(d.require_physical),
          });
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

  const handleStop = () => {
    setFgPrompt(null);
    setConfirmPrompt(null);
    invoke("send_brain_event", {
      eventType: "input.cancel",
      data: { reason: "stop_button" },
    }).catch(() => {});
  };

  const replyForeground = (scope: ForegroundScope) => {
    if (!fgPrompt) return;
    const id = fgPrompt.id;
    setFgPrompt(null);
    invoke("send_brain_event", {
      eventType: "foreground.reply",
      data: { id, scope },
    }).catch(() => {});
  };

  const replyConfirm = (approved: boolean) => {
    if (!confirmPrompt) return;
    const id = confirmPrompt.id;
    setConfirmPrompt(null);
    invoke("send_brain_event", {
      eventType: "confirm.reply",
      data: { id, approved },
    }).catch(() => {});
  };

  // Clamp speech bubble cleanly inside screen viewport so it never clips
  const bubbleLeft = Math.max(16, Math.min(window.innerWidth - 380, pos.x - 165));
  const bubbleTop = pos.y + 72 > window.innerHeight - 150 ? Math.max(16, pos.y - 135) : pos.y + 68;
  const shownBubbleText = bubbleTargetText.slice(0, bubbleVisibleLen);
  const showDot = bubbleStreaming || bubbleVisibleLen < bubbleTargetText.length;

  return (
    <div className="sf-overlay-stage">
      {/* Guide Mode SVG Ink Layer */}
      <svg className="sf-ink-layer" width="100%" height="100%">
        <defs>
          <marker id="sfArrowHead" markerWidth="10" markerHeight="10" refX="7" refY="3.5" orient="auto">
            <polygon points="0 0, 8 3.5, 0 7" fill="#5aaeff" />
          </marker>
        </defs>
        {inks.map((ink) => {
          if (ink.shape === "circle" && ink.x !== undefined && ink.y !== undefined) {
            return (
              <circle
                key={ink.id}
                className="sf-ink-circle"
                cx={ink.x}
                cy={ink.y}
                r={ink.r || 36}
              />
            );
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

      {/* Set-of-Mark element number badges (`show numbers`) */}
      {somPoints.map((pt) => (
        <div
          key={pt.index}
          className="sf-som-badge"
          style={{ left: pt.x, top: pt.y }}
          title={pt.label}
        >
          {pt.index}
        </div>
      ))}

      {/* Flight trail dots */}
      {trail.map((dot, i) => (
        <div
          key={dot.id}
          className="sf-trail-dot"
          style={{
            left: dot.x,
            top: dot.y,
            opacity: ((i + 1) / trail.length) * 0.45,
            transform: `translate(-50%, -50%) scale(${0.4 + (i / trail.length) * 0.7})`,
          }}
        />
      ))}

      {/* Click ripple bursts */}
      {ripples.map((r) => (
        <div key={r.id} className="sf-click-ripple" style={{ left: r.x, top: r.y }} />
      ))}

      {/* Companion Cloud Cursor + Status Pill directly underneath */}
      <div
        className="sf-cursor-anchor"
        style={{
          transform: `translate3d(${pos.x}px, ${pos.y}px, 0)`,
        }}
      >
        <CloudCursor
          state={cursorState}
          angleDeg={angleDeg}
          clicking={clicking}
          micLevel={micLevel}
        />

        {/* Frosted dark Status Pill ("Working [■]") right below cursor */}
        {cursorState !== "idle" && statusLabel && (
          <div className="sf-status-pill" ref={interactiveRef}>
            <span className="sf-status-text">{statusLabel}</span>
            <button
              className="sf-stop-btn"
              onClick={handleStop}
              title="Stop Skyfall (Esc × 2)"
              aria-label="Stop Skyfall"
            >
              <span className="sf-stop-square" />
            </button>
          </div>
        )}
      </div>

      {/* Live user voice transcript pill */}
      {transcriptText && (
        <div
          className="sf-transcript-bubble"
          style={{ left: bubbleLeft, top: Math.max(12, bubbleTop - 48) }}
        >
          “{transcriptText}”
        </div>
      )}

      {/* Floating Jet-Black Typed Response Speech Bubble with live white streaming dot ● */}
      {bubbleTargetText && (
        <div
          className="sf-response-bubble"
          style={{ left: bubbleLeft, top: bubbleTop }}
          role="status"
          aria-live="polite"
        >
          <span>{shownBubbleText}</span>
          {showDot && <span className="sf-stream-dot" aria-hidden="true" />}
        </div>
      )}

      {/* Inline Ask-Before-Foreground Escalation Pill */}
      {fgPrompt && (
        <div
          className="sf-action-pill"
          style={{
            left: Math.max(16, Math.min(window.innerWidth - 360, (fgPrompt.x ?? pos.x) - 160)),
            top: Math.max(16, Math.min(window.innerHeight - 160, (fgPrompt.y ?? pos.y) + 76)),
          }}
        >
          <div className="sf-action-pill-title">Allow foreground control?</div>
          <div className="sf-action-pill-sub">{fgPrompt.reason}</div>
          <div className="sf-action-pill-btns">
            <button className="sf-btn-quiet" onClick={() => replyForeground("deny")}>
              Keep Background
            </button>
            <button className="sf-btn-secondary" onClick={() => replyForeground("once")}>
              Allow Once
            </button>
            <button className="sf-btn-primary" onClick={() => replyForeground("task")}>
              Allow for Task
            </button>
          </div>
        </div>
      )}

      {/* Inline Destructive Confirmation Pill */}
      {confirmPrompt && (
        <div
          className="sf-action-pill"
          style={{
            left: Math.max(16, Math.min(window.innerWidth - 340, pos.x - 150)),
            top: Math.max(16, Math.min(window.innerHeight - 140, pos.y + 76)),
          }}
        >
          <div className="sf-action-pill-title">{confirmPrompt.summary}</div>
          <div className="sf-action-pill-sub">
            {confirmPrompt.requirePhysical
              ? "Requires click or key to approve."
              : "Click Allow or press Esc to cancel."}
          </div>
          <div className="sf-action-pill-btns">
            <button className="sf-btn-quiet" onClick={() => replyConfirm(false)}>
              Cancel
            </button>
            <button className="sf-btn-primary" onClick={() => replyConfirm(true)}>
              Allow Now
            </button>
          </div>
        </div>
      )}
    </div>
  );
};
