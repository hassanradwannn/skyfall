import React, { useEffect, useLayoutEffect, useRef, useState } from "react";
import { listen } from "@tauri-apps/api/event";
import { invoke } from "@tauri-apps/api/core";
import { getCurrentWindow } from "@tauri-apps/api/window";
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
  const [parked, setParked] = useState(false);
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
  const [offset, setOffset] = useState<[number, number] | null>(null);
  const [arrived, setArrived] = useState<string | null>(null);

  const posRef = useRef<Point>(pos);
  const flightRef = useRef<{ path: FlightPath; moveId: string | null } | null>(null);
  const rafIdRef = useRef<number>(0);
  const cursorStateRef = useRef<CursorState>(cursorState);
  const bubbleFadeTimer = useRef<number | null>(null);

  useEffect(() => {
    cursorStateRef.current = cursorState;
  }, [cursorState]);

  const stopFlightLoop = () => {
    if (rafIdRef.current) {
      cancelAnimationFrame(rafIdRef.current);
      rafIdRef.current = 0;
    }
  };

  const startFlightLoop = () => {
    if (rafIdRef.current) return;
    const tick = () => {
      const flight = flightRef.current;
      if (!flight) {
        rafIdRef.current = 0;
        return;
      }
      const sample = sampleFlight(flight.path, performance.now());
      posRef.current = sample.point;
      setPos(sample.point);
      setAngleDeg(sample.angleDeg);
      if (sample.done) {
        flightRef.current = null;
        rafIdRef.current = 0;
        setAngleDeg(0);
        setArrived(flight.moveId);
        return;
      }
      rafIdRef.current = requestAnimationFrame(tick);
    };
    rafIdRef.current = requestAnimationFrame(tick);
  };

  useEffect(() => {
    if (cursorState !== "done" && cursorState !== "error") return;
    const timer = window.setTimeout(() => {
      setCursorState("idle");
      setStatusLabel("");
    }, cursorState === "done" ? 3200 : 6500);
    return () => window.clearTimeout(timer);
  }, [cursorState]);

  useEffect(() => stopFlightLoop, []);

  useLayoutEffect(() => {
    if (!arrived || !offset) return;
    // The position is committed to the DOM; notify Brain on the next paint frame.
    const frame = requestAnimationFrame(() => {
      invoke("send_brain_event", {
        eventType: "cursor.arrived",
        data: { move_id: arrived },
      }).catch(() => {});
      setArrived(null);
    });
    return () => {
      cancelAnimationFrame(frame);
    };
  }, [arrived, offset]);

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
        parked ||
        bubbleTargetText ||
        transcriptText ||
        inks.length > 0 ||
        somPoints.length > 0,
    );
    invoke("set_overlay_visible", { visible: hasVisual }).catch(() => {});
    invoke("set_overlay_interactive", { interactive: false }).catch(() => {});
  }, [cursorState, parked, bubbleTargetText, transcriptText, inks.length, somPoints.length]);

  useEffect(() => {
    let disposed = false;
    let geometryRequest = 0;
    const refreshOffset = () => {
      const request = ++geometryRequest;
      invoke<[number, number]>("cursor_overlay_offset").then((value) => {
        if (!disposed && request === geometryRequest) setOffset(value);
      }).catch(() => {});
    };
    const attachCursor = () => invoke("send_brain_event", {
      eventType: "cursor.attach", data: {},
    }).catch(() => {});
    const overlayWindow = getCurrentWindow();
    const unlistenGeometry = [
      overlayWindow.onMoved(refreshOffset),
      overlayWindow.onResized(refreshOffset),
      overlayWindow.onScaleChanged(refreshOffset),
    ];
    refreshOffset();

    const unlistenBrain = listen<BrainEnvelope>("skyfall://brain-event", (event) => {
      if (disposed) return;
      const msg = event.payload;
      const d = msg.data || {};
      switch (msg.type) {
        case "session.created":
          void attachCursor();
          break;
        case "cursor.state": {
          const st = (d.state as CursorState) || "idle";
          if (st === "idle") {
            flightRef.current = null;
            stopFlightLoop();
            setArrived(null);
            setAngleDeg(0);
            setParked(false);
          }
          setCursorState(st);
          setStatusLabel(String(d.label || ""));
          break;
        }
        case "monitor.active": {
          refreshOffset();
          window.setTimeout(refreshOffset, 60);
          if (typeof d.center_x === "number" && typeof d.center_y === "number") {
            posRef.current = { x: d.center_x, y: d.center_y };
            setPos(posRef.current);
          }
          break;
        }
        case "cursor.move": {
          const x = Number(d.x ?? posRef.current.x);
          const y = Number(d.y ?? posRef.current.y);
          const pace = (d.pace as CursorPace) || "balanced";
          refreshOffset();
          window.setTimeout(refreshOffset, 50);
          setArrived(null);
          setParked(false);
          const moveId = typeof d.move_id === "string" ? d.move_id : null;
          const current = flightRef.current;
          if (current?.path.to.x === x && current.path.to.y === y) {
            current.moveId = moveId ?? current.moveId;
          } else {
            flightRef.current = {
              path: createFlight(posRef.current, { x, y }, pace, performance.now()),
              moveId,
            };
          }
          startFlightLoop();
          break;
        }
        case "cursor.click_fx": {
          const x = Number(d.x ?? posRef.current.x);
          const y = Number(d.y ?? posRef.current.y);
          flightRef.current = null;
          stopFlightLoop();
          posRef.current = { x, y };
          setPos(posRef.current);
          setAngleDeg(0);
          setClicking(true);
          setParked(true);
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
        case "voice.listening": {
          if (!Boolean(d.active) && cursorStateRef.current === "listening") {
            setCursorState("idle");
            setStatusLabel("");
            setMicLevel(0);
          }
          break;
        }
        case "voice.level": {
          setMicLevel(Math.max(0, Math.min(1, Number(d.level || 0))));
          break;
        }
      }
    });
    unlistenBrain.then(() => { if (!disposed) void attachCursor(); });

    const unlistenMicPromise = listen<number>("skyfall://mic-level", (ev) => {
      setMicLevel(Math.max(0, Math.min(1, ev.payload || 0)));
    });

    // Instant <20ms listening cursor wake straight from the Rust global hotkey
    const unlistenVoiceIntent = listen<boolean>("skyfall://voice-intent", (ev) => {
      const wantListen = Boolean(ev.payload);
      if (wantListen) {
        if (cursorStateRef.current === "idle" || cursorStateRef.current === "done" || cursorStateRef.current === "error") {
          setCursorState("listening");
          setStatusLabel("Listening");
        }
      } else if (cursorStateRef.current === "listening") {
        setCursorState("idle");
        setStatusLabel("");
        setMicLevel(0);
        setParked(false);
      }
    });

    // Immediate hard reset on double-Esc or bar hide (clears stuck cursor/bubbles in <16ms!)
    const unlistenForceIdle = listen("skyfall://force-idle", () => {
      flightRef.current = null;
      stopFlightLoop();
      setArrived(null);
      setAngleDeg(0);
      setParked(false);
      setCursorState("idle");
      setStatusLabel("");
      setMicLevel(0);
      setBubbleTargetText("");
      setBubbleVisibleLen(0);
      setTranscriptText("");
      setInks([]);
      setSomPoints([]);
    });

    return () => {
      disposed = true;
      stopFlightLoop();
      unlistenBrain.then((fn) => fn());
      for (const unlisten of unlistenGeometry) {
        unlisten.then((fn) => fn());
      }
      unlistenMicPromise.then((fn) => fn());
      unlistenVoiceIntent.then((fn) => fn());
      unlistenForceIdle.then((fn) => fn());
    };
  }, []);

  // Clamp speech bubble cleanly inside screen viewport (safe fallback if innerWidth is still hydrating)
  const vw = window.innerWidth > 100 ? window.innerWidth : window.screen.width || 1280;
  const vh = window.innerHeight > 100 ? window.innerHeight : window.screen.height || 800;
  // CUA desktop targets use primary-monitor pixels. The WebView is local to
  // its own origin and CSS pixels can have a different scale.
  const pixelRatio = window.devicePixelRatio || 1;
  const localX = (x: number) => (x + (offset?.[0] ?? 0)) / pixelRatio;
  const localY = (y: number) => (y + (offset?.[1] ?? 0)) / pixelRatio;
  const cursorX = localX(pos.x);
  const cursorY = localY(pos.y);
  const bubbleLeft = Math.max(16, Math.min(vw - 380, cursorX - 160));
  const bubbleTop = cursorY + 72 > vh - 140 ? Math.max(16, cursorY - 125) : cursorY + 66;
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
            return <circle key={ink.id} className="sf-ink-circle" cx={localX(ink.x)} cy={localY(ink.y)} r={(ink.r || 36) / pixelRatio} />;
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
                x1={localX(ink.x1)}
                y1={localY(ink.y1)}
                x2={localX(ink.x2)}
                y2={localY(ink.y2)}
                markerEnd="url(#sfArrowHead)"
              />
            );
          }
          if (ink.shape === "highlight" && ink.x !== undefined && ink.y !== undefined) {
            return (
              <rect
                key={ink.id}
                className="sf-ink-highlight"
                x={localX(ink.x)}
                y={localY(ink.y)}
                width={(ink.w || 120) / pixelRatio}
                height={(ink.h || 40) / pixelRatio}
                rx={10}
              />
            );
          }
          return null;
        })}
      </svg>

      {/* Set-of-Mark element number badges */}
      {somPoints.map((pt) => (
        <div key={pt.index} className="sf-som-badge" style={{ left: localX(pt.x), top: localY(pt.y) }}>
          {pt.index}
        </div>
      ))}

      {/* Click ripple bursts */}
      {ripples.map((r) => (
        <div key={r.id} className="sf-click-ripple" style={{ left: localX(r.x), top: localY(r.y) }} />
      ))}

      {/* Stalkless Cursor + Compact Frosted Status Pill (NEVER rendered when idle!) */}
      {(cursorState !== "idle" || parked) && (
        <div
          className="sf-cursor-anchor"
          style={{ transform: `translate3d(${cursorX}px, ${cursorY}px, 0)` }}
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
      )}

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
