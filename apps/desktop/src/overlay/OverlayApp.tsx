import React, { useEffect, useLayoutEffect, useRef, useState } from "react";
import { listen } from "@tauri-apps/api/event";
import { invoke } from "@tauri-apps/api/core";
import { getCurrentWindow } from "@tauri-apps/api/window";
import { CloudCursor } from "./CloudCursor";
import { BubbleContent } from "./BubbleContent";
import { bubbleHoldMs, guideDefaultHoldMs, isRichExplanation } from "../shared/bubbleFormat";
import { micMeterLevel } from "../shared/micLevel";
import { transcriptHoldMs } from "../shared/transcript";
import { createFlight, sampleFlight, type CursorPace, type FlightPath, type Point } from "../shared/motion";
import type { BrainEnvelope, BubbleDuration, CursorState, GuideDemo, GuideInk, GuideRect, SomPoint } from "../shared/protocol";

interface ClickRipple {
  id: number;
  x: number;
  y: number;
}

interface GuideFrameState {
  renderId: string;
  shape: GuideDemo["shape"];
  /** Animated marquee rectangle in OS physical pixels (for `box`) */
  marquee?: { x: number; y: number; w: number; h: number; anchorX: number; anchorY: number; endX?: number; endY?: number; done: boolean };
  /** Animated drag ghost + curved path in OS physical pixels (for `drag`) */
  drag?: {
    from: GuideRect;
    to: GuideRect;
    srcX: number;
    srcY: number;
    midX: number;
    midY: number;
    dstX: number;
    dstY: number;
    ghostX: number;
    ghostY: number;
    ghostOpacity: number;
    released: boolean;
  };
  /** Ordered sequence active step index (for `sequence`) */
  seqActiveIdx?: number;
  seqDone?: boolean;
  /** Arrival ripple for `point` */
  pointArrived?: boolean;
  pointTip?: Point;
  /** Short edge-clamped Guide label chip anchor (physical pixels) */
  chipText?: string;
  chipAnchor?: GuideRect;
}

function smoothstep(t: number): number {
  const c = Math.max(0, Math.min(1, t));
  return c * c * (3 - 2 * c);
}

function paceMultiplier(pace: CursorPace): number {
  return pace === "deliberate" ? 1.4 : pace === "fastest" ? 0.58 : 1.0;
}

function pickBoxCorners(
  start: Point,
  rect: GuideRect,
  explicit: GuideDemo["start_corner"],
): [Point, Point] {
  const pad = 4;
  const l = rect.x - pad;
  const t = rect.y - pad;
  const r = rect.x + rect.w + pad;
  const b = rect.y + rect.h + pad;
  if (explicit === "tl") return [{ x: l, y: t }, { x: r, y: b }];
  if (explicit === "tr") return [{ x: r, y: t }, { x: l, y: b }];
  if (explicit === "bl") return [{ x: l, y: b }, { x: r, y: t }];
  if (explicit === "br") return [{ x: r, y: b }, { x: l, y: t }];
  const corners: Point[] = [
    { x: l, y: t },
    { x: r, y: t },
    { x: l, y: b },
    { x: r, y: b },
  ];
  const anchor = corners.reduce((best, c) =>
    Math.hypot(c.x - start.x, c.y - start.y) < Math.hypot(best.x - start.x, best.y - start.y) ? c : best,
  );
  const opposite: Point = {
    x: anchor.x === l ? r : l,
    y: anchor.y === t ? b : t,
  };
  return [anchor, opposite];
}

function prefersReducedMotion(): boolean {
  try {
    return Boolean(window.matchMedia?.("(prefers-reduced-motion: reduce)")?.matches);
  } catch {
    return false;
  }
}

export const OverlayApp: React.FC = () => {
  const [cursorState, setCursorState] = useState<CursorState>("idle");
  const [statusLabel, setStatusLabel] = useState<string>("");
  const [pos, setPos] = useState<Point>({ x: 240, y: 210 });
  const [angleDeg, setAngleDeg] = useState(0);
  const [clicking, setClicking] = useState(false);
  const [parked, setParked] = useState(false);
  const [micLevel, setMicLevel] = useState(0);
  const [voiceActive, setVoiceActive] = useState(false);

  // Floating jet-black Montserrat speech bubble (handles replies AND hands-free voice asks!)
  const [bubbleTargetText, setBubbleTargetText] = useState("");
  const [bubbleVisibleLen, setBubbleVisibleLen] = useState(0);
  const [bubbleStreaming, setBubbleStreaming] = useState(false);
  const [bubbleIsGuide, setBubbleIsGuide] = useState(false);
  const [bubbleDuration, setBubbleDuration] = useState<BubbleDuration>("balanced");
  const [bubbleSize, setBubbleSize] = useState<{ w: number; h: number }>({ w: 360, h: 110 });
  const [transcriptText, setTranscriptText] = useState("");

  // Guide ink, rich Guide demonstrations, & Set-of-Mark numbers
  const [inks, setInks] = useState<GuideInk[]>([]);
  const [guideDemo, setGuideDemo] = useState<GuideDemo | null>(null);
  const [guideFrame, setGuideFrame] = useState<GuideFrameState | null>(null);
  const [somPoints, setSomPoints] = useState<SomPoint[]>([]);
  const [ripples, setRipples] = useState<ClickRipple[]>([]);
  const [offset, setOffset] = useState<[number, number] | null>(null);
  const [arrived, setArrived] = useState<string | null>(null);

  const posRef = useRef<Point>(pos);
  const flightRef = useRef<{ path: FlightPath; moveId: string | null } | null>(null);
  const rafIdRef = useRef<number>(0);
  const guideRafRef = useRef<number>(0);
  const guideEpochRef = useRef<number>(0);
  const guideClearTimerRef = useRef<number | null>(null);
  const guideDemoRef = useRef<GuideDemo | null>(null);
  const bubbleTargetRef = useRef<string>("");
  const bubbleDurationRef = useRef<BubbleDuration>("balanced");
  const suppressUntilRef = useRef<number>(0);
  const streamStallTimerRef = useRef<number | null>(null);
  const cursorStateRef = useRef<CursorState>(cursorState);
  const bubbleRef = useRef<HTMLDivElement | null>(null);
  const bubbleFadeTimer = useRef<number | null>(null);
  const transcriptFadeTimer = useRef<number | null>(null);
  const offsetRef = useRef<[number, number] | null>(offset);

  useEffect(() => {
    cursorStateRef.current = cursorState;
  }, [cursorState]);

  useEffect(() => {
    guideDemoRef.current = guideDemo;
  }, [guideDemo]);

  useEffect(() => {
    bubbleTargetRef.current = bubbleTargetText;
  }, [bubbleTargetText]);

  useEffect(() => {
    bubbleDurationRef.current = bubbleDuration;
  }, [bubbleDuration]);

  useEffect(() => {
    offsetRef.current = offset;
  }, [offset]);

  const cancelBubbleFade = () => {
    if (bubbleFadeTimer.current !== null) {
      window.clearTimeout(bubbleFadeTimer.current);
      bubbleFadeTimer.current = null;
    }
  };

  const cancelStreamStallTimer = () => {
    if (streamStallTimerRef.current !== null) {
      window.clearTimeout(streamStallTimerRef.current);
      streamStallTimerRef.current = null;
    }
  };

  const extendGuideAutoClear = (afterMs: number) => {
    if (!guideDemoRef.current) return;
    const epoch = guideEpochRef.current;
    if (guideClearTimerRef.current !== null) {
      window.clearTimeout(guideClearTimerRef.current);
    }
    guideClearTimerRef.current = window.setTimeout(() => {
      if (guideEpochRef.current !== epoch) return;
      stopGuideDemoLoop(true);
    }, Math.max(1500, afterMs));
  };

  const stopFlightLoop = () => {
    if (rafIdRef.current) {
      cancelAnimationFrame(rafIdRef.current);
      rafIdRef.current = 0;
    }
  };

  const stopGuideDemoLoop = (resetCursorIfGuide = false) => {
    guideEpochRef.current += 1;
    if (guideRafRef.current) {
      cancelAnimationFrame(guideRafRef.current);
      guideRafRef.current = 0;
    }
    if (guideClearTimerRef.current !== null) {
      window.clearTimeout(guideClearTimerRef.current);
      guideClearTimerRef.current = null;
    }
    setGuideDemo(null);
    setGuideFrame(null);
    setClicking(false);
    if (resetCursorIfGuide) {
      setParked(false);
      setAngleDeg(0);
      setCursorState("idle");
      setStatusLabel("");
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

  const startGuideDemo = (demo: GuideDemo) => {
    stopFlightLoop();
    flightRef.current = null;
    stopGuideDemoLoop(false);
    if (demo.clear_first !== false) {
      setInks([]);
      setSomPoints([]);
    }
    const epoch = guideEpochRef.current;
    const reduced = prefersReducedMotion();
    const pMult = paceMultiplier(demo.pace || "balanced");
    const t0 = performance.now();
    const startPt: Point = { x: demo.start_x, y: demo.start_y };

    setGuideDemo(demo);
    setParked(true);
    setCursorState("working");
    setStatusLabel(
      demo.shape === "box"
        ? "Select"
        : demo.shape === "drag"
          ? "Drag"
          : demo.shape === "sequence"
            ? "Guide"
            : "Guide",
    );

    const scheduleAutoClear = (afterMs: number) => {
      if (guideClearTimerRef.current !== null) {
        window.clearTimeout(guideClearTimerRef.current);
      }
      guideClearTimerRef.current = window.setTimeout(() => {
        if (guideEpochRef.current !== epoch) return;
        stopGuideDemoLoop(true);
      }, Math.max(1500, afterMs));
    };

    // Unconditional wall-clock safety auto-clear: even if Linux WebKit2GTK pauses
    // requestAnimationFrame on an unfocused override-redirect window, the Guide demo
    // ALWAYS clears cleanly and never stays stuck on screen!
    const activeBubbleHold = bubbleTargetRef.current
      ? bubbleHoldMs(bubbleTargetRef.current, { guide: true, duration: bubbleDurationRef.current })
      : 0;
    const baseDemoHold =
      demo.duration_ms && demo.duration_ms !== 8500
        ? demo.duration_ms
        : guideDefaultHoldMs(bubbleDurationRef.current);
    const holdMs = Math.max(baseDemoHold, activeBubbleHold);
    scheduleAutoClear(holdMs + 3000);

    if (demo.shape === "point" && demo.target) {
      const target = demo.target;
      const tip: Point = { x: target.x + target.w * 0.55, y: target.y + target.h * 0.65 };
      const flight = createFlight(startPt, tip, demo.pace || "balanced", t0);
      const tick = () => {
        if (guideEpochRef.current !== epoch) return;
        const now = performance.now();
        const s = reduced ? { point: tip, angleDeg: 0, done: true } : sampleFlight(flight, now);
        posRef.current = s.point;
        setPos(s.point);
        setAngleDeg(s.angleDeg);
        setGuideFrame({
          renderId: demo.render_id,
          shape: "point",
          pointArrived: s.done,
          pointTip: tip,
          chipText: demo.label || "",
          chipAnchor: target,
        });
        if (!s.done) {
          guideRafRef.current = requestAnimationFrame(tick);
        } else {
          guideRafRef.current = 0;
          scheduleAutoClear(holdMs);
        }
      };
      guideRafRef.current = requestAnimationFrame(tick);
      return;
    }

    if (demo.shape === "box" && demo.rect) {
      const rect = demo.rect;
      const [cornerA, cornerB] = pickBoxCorners(startPt, rect, demo.start_corner || "auto");
      const approach = createFlight(startPt, cornerA, demo.pace || "balanced", t0);
      const dragDur = 760 * pMult;
      const tick = () => {
        if (guideEpochRef.current !== epoch) return;
        const now = performance.now();
        if (reduced) {
          const x = Math.min(cornerA.x, cornerB.x);
          const y = Math.min(cornerA.y, cornerB.y);
          const w = Math.abs(cornerB.x - cornerA.x);
          const h = Math.abs(cornerB.y - cornerA.y);
          posRef.current = cornerB;
          setPos(cornerB);
          setAngleDeg(0);
          setClicking(false);
          setGuideFrame({
            renderId: demo.render_id,
            shape: "box",
            marquee: { x, y, w, h, anchorX: cornerA.x, anchorY: cornerA.y, endX: cornerB.x, endY: cornerB.y, done: true },
            chipText: demo.label || "",
            chipAnchor: { x, y, w, h },
          });
          scheduleAutoClear(holdMs);
          return;
        }
        const a = sampleFlight(approach, now);
        if (!a.done) {
          posRef.current = a.point;
          setPos(a.point);
          setAngleDeg(a.angleDeg);
          setClicking(false);
          setGuideFrame({
            renderId: demo.render_id,
            shape: "box",
            marquee: { x: cornerA.x, y: cornerA.y, w: 0, h: 0, anchorX: cornerA.x, anchorY: cornerA.y, done: false },
            chipText: demo.label || "",
            chipAnchor: rect,
          });
          guideRafRef.current = requestAnimationFrame(tick);
          return;
        }
        const dragStart = approach.startTime + approach.durationMs + 85;
        const p = smoothstep((now - dragStart) / dragDur);
        const cx = cornerA.x + (cornerB.x - cornerA.x) * p;
        const cy = cornerA.y + (cornerB.y - cornerA.y) * p;
        const bx = Math.min(cornerA.x, cx);
        const by = Math.min(cornerA.y, cy);
        const bw = Math.max(2, Math.abs(cx - cornerA.x));
        const bh = Math.max(2, Math.abs(cy - cornerA.y));
        posRef.current = { x: cx, y: cy };
        setPos(posRef.current);
        setAngleDeg(0);
        setClicking(p < 1);
        setStatusLabel(p < 1 ? "Select" : "Guide");
        setGuideFrame({
          renderId: demo.render_id,
          shape: "box",
          marquee: {
            x: bx,
            y: by,
            w: bw,
            h: bh,
            anchorX: cornerA.x,
            anchorY: cornerA.y,
            endX: p >= 1 ? cornerB.x : undefined,
            endY: p >= 1 ? cornerB.y : undefined,
            done: p >= 1,
          },
          chipText: demo.label || "",
          chipAnchor: rect,
        });
        if (p < 1) {
          guideRafRef.current = requestAnimationFrame(tick);
        } else {
          guideRafRef.current = 0;
          setClicking(false);
          scheduleAutoClear(holdMs);
        }
      };
      guideRafRef.current = requestAnimationFrame(tick);
      return;
    }

    if (demo.shape === "drag" && demo.from && demo.to) {
      const from = demo.from;
      const to = demo.to;
      const srcC: Point = { x: from.x + from.w * 0.5, y: from.y + from.h * 0.5 };
      const dstC: Point = { x: to.x + to.w * 0.5, y: to.y + to.h * 0.5 };
      const dist = Math.hypot(dstC.x - srcC.x, dstC.y - srcC.y);
      const lift = Math.min(90, Math.max(36, dist * 0.16));
      const mid: Point = { x: (srcC.x + dstC.x) * 0.5, y: Math.min(srcC.y, dstC.y) - lift };
      const approach = createFlight(startPt, srcC, demo.pace || "balanced", t0);
      const carryDur = Math.min(1300, Math.max(580, (620 + dist * 0.42) * pMult));
      const unionRect: GuideRect = {
        x: Math.min(from.x, to.x),
        y: Math.min(from.y, to.y),
        w: Math.max(from.x + from.w, to.x + to.w) - Math.min(from.x, to.x),
        h: Math.max(from.y + from.h, to.y + to.h) - Math.min(from.y, to.y),
      };

      const quad = (t: number): Point => {
        const u = 1 - t;
        return {
          x: u * u * srcC.x + 2 * u * t * mid.x + t * t * dstC.x,
          y: u * u * srcC.y + 2 * u * t * mid.y + t * t * dstC.y,
        };
      };

      const tick = () => {
        if (guideEpochRef.current !== epoch) return;
        const now = performance.now();
        if (reduced) {
          posRef.current = dstC;
          setPos(dstC);
          setAngleDeg(0);
          setClicking(false);
          setStatusLabel("Drop");
          setGuideFrame({
            renderId: demo.render_id,
            shape: "drag",
            drag: {
              from,
              to,
              srcX: srcC.x,
              srcY: srcC.y,
              midX: mid.x,
              midY: mid.y,
              dstX: dstC.x,
              dstY: dstC.y,
              ghostX: dstC.x,
              ghostY: dstC.y,
              ghostOpacity: 0.18,
              released: true,
            },
            chipText: demo.label || "",
            chipAnchor: unionRect,
          });
          scheduleAutoClear(holdMs);
          return;
        }
        const a = sampleFlight(approach, now);
        if (!a.done) {
          posRef.current = a.point;
          setPos(a.point);
          setAngleDeg(a.angleDeg);
          setClicking(false);
          setStatusLabel("Guide");
          setGuideFrame({
            renderId: demo.render_id,
            shape: "drag",
            drag: {
              from,
              to,
              srcX: srcC.x,
              srcY: srcC.y,
              midX: mid.x,
              midY: mid.y,
              dstX: dstC.x,
              dstY: dstC.y,
              ghostX: srcC.x,
              ghostY: srcC.y,
              ghostOpacity: 0,
              released: false,
            },
            chipText: demo.label || "",
            chipAnchor: unionRect,
          });
          guideRafRef.current = requestAnimationFrame(tick);
          return;
        }
        const carryStart = approach.startTime + approach.durationMs + 120;
        const rawP = Math.max(0, Math.min(1, (now - carryStart) / carryDur));
        const p = smoothstep(rawP);
        const pt = quad(p);
        const carrying = rawP > 0 && rawP < 1;
        posRef.current = pt;
        setPos(pt);
        setAngleDeg(carrying ? (dstC.x >= srcC.x ? 6 : -6) : 0);
        setClicking(carrying);
        setStatusLabel(carrying ? "Drag" : rawP >= 1 ? "Release" : "Pick up");
        setGuideFrame({
          renderId: demo.render_id,
          shape: "drag",
          drag: {
            from,
            to,
            srcX: srcC.x,
            srcY: srcC.y,
            midX: mid.x,
            midY: mid.y,
            dstX: dstC.x,
            dstY: dstC.y,
            ghostX: pt.x,
            ghostY: pt.y,
            ghostOpacity: rawP >= 1 ? 0.14 : 0.34,
            released: rawP >= 1,
          },
          chipText: demo.label || "",
          chipAnchor: unionRect,
        });
        if (rawP < 1) {
          guideRafRef.current = requestAnimationFrame(tick);
        } else {
          guideRafRef.current = 0;
          setClicking(false);
          scheduleAutoClear(holdMs);
        }
      };
      guideRafRef.current = requestAnimationFrame(tick);
      return;
    }

    if (demo.shape === "sequence" && demo.targets && demo.targets.length > 0) {
      const targets = demo.targets;
      const pts: Point[] = targets.map((t) => ({ x: t.x + t.w * 0.55, y: t.y + t.h * 0.6 }));
      const segPause = 340 * pMult;
      const flights: FlightPath[] = [];
      let segStart = t0;
      let prevPt = startPt;
      for (const dest of pts) {
        const f = createFlight(prevPt, dest, demo.pace || "balanced", segStart);
        flights.push(f);
        segStart = f.startTime + f.durationMs + segPause;
        prevPt = dest;
      }

      const tick = () => {
        if (guideEpochRef.current !== epoch) return;
        const now = performance.now();
        if (reduced) {
          const last = pts[pts.length - 1];
          posRef.current = last;
          setPos(last);
          setAngleDeg(0);
          setStatusLabel(`1–${targets.length}`);
          setGuideFrame({
            renderId: demo.render_id,
            shape: "sequence",
            seqActiveIdx: targets.length - 1,
            seqDone: true,
            chipText: demo.caption || targets[targets.length - 1].label || "",
            chipAnchor: targets[targets.length - 1],
          });
          scheduleAutoClear(holdMs);
          return;
        }
        let activeIdx = flights.length - 1;
        for (let i = 0; i < flights.length; i++) {
          if (i === flights.length - 1 || now < flights[i + 1].startTime) {
            activeIdx = i;
            break;
          }
        }
        const s = sampleFlight(flights[activeIdx], now);
        const doneAll = activeIdx === flights.length - 1 && s.done;
        posRef.current = s.point;
        setPos(s.point);
        setAngleDeg(s.angleDeg);
        setStatusLabel(`Step ${activeIdx + 1}/${targets.length}`);
        setGuideFrame({
          renderId: demo.render_id,
          shape: "sequence",
          seqActiveIdx: activeIdx,
          seqDone: doneAll,
          chipText: demo.caption || targets[activeIdx].label || "",
          chipAnchor: targets[activeIdx],
        });
        if (!doneAll) {
          guideRafRef.current = requestAnimationFrame(tick);
        } else {
          guideRafRef.current = 0;
          scheduleAutoClear(holdMs);
        }
      };
      guideRafRef.current = requestAnimationFrame(tick);
    }
  };

  useEffect(() => {
    if (cursorState !== "done" && cursorState !== "error") return;
    if (guideDemo) return;
    const timer = window.setTimeout(() => {
      setCursorState("idle");
      setStatusLabel("");
    }, cursorState === "done" ? 3200 : 6500);
    return () => window.clearTimeout(timer);
  }, [cursorState, guideDemo]);

  useEffect(
    () => () => {
      stopFlightLoop();
      stopGuideDemoLoop(false);
    },
    [],
  );

  // Send DOM paint receipt (`guide.rendered`) back to Brain once a GuideDemo commits to DOM!
  useLayoutEffect(() => {
    if (!guideDemo) return;
    const epoch = guideEpochRef.current;
    const renderId = guideDemo.render_id;
    const mon = guideDemo.monitor;
    const frame = requestAnimationFrame(() => {
      if (guideEpochRef.current !== epoch) return;
      invoke("send_brain_event", {
        eventType: "guide.rendered",
        data: {
          render_id: renderId,
          rendered: true,
          monitor: mon,
          offset: offsetRef.current ?? [0, 0],
          pixel_ratio: window.devicePixelRatio || 1,
        },
      }).catch(() => {});
    });
    return () => cancelAnimationFrame(frame);
  }, [guideDemo?.render_id]);

  useLayoutEffect(() => {
    if (!arrived || !offset) return;
    const frame = requestAnimationFrame(() => {
      invoke("send_brain_event", {
        eventType: "cursor.arrived",
        data: { move_id: arrived },
      }).catch(() => {});
      setArrived(null);
    });
    return () => cancelAnimationFrame(frame);
  }, [arrived, offset]);

  // Non-thrashing reveal: plain short replies type-on smoothly; rich/math explanations snap
  // cleanly on completion (avoiding 55 Hz re-parsing and raw `$...` mid-token flickers).
  useEffect(() => {
    if (!bubbleTargetText) {
      setBubbleVisibleLen(0);
      return;
    }
    if (!bubbleStreaming && isRichExplanation(bubbleTargetText)) {
      setBubbleVisibleLen(bubbleTargetText.length);
      return;
    }
    const targetLen = bubbleTargetText.length;
    const step = isRichExplanation(bubbleTargetText) ? 10 : 4;
    const id = window.setInterval(() => {
      setBubbleVisibleLen((n) => {
        if (n >= targetLen) {
          window.clearInterval(id);
          return targetLen;
        }
        return Math.min(targetLen, n + step);
      });
    }, 18);
    return () => window.clearInterval(id);
  }, [bubbleTargetText, bubbleStreaming]);

  // Streaming-stall watchdog: if no new token arrives for 8s while `bubbleStreaming` is true,
  // auto-finalize so the white streaming dot clears and the normal fade timer dismisses the bubble.
  useEffect(() => {
    cancelStreamStallTimer();
    if (!bubbleStreaming || !bubbleTargetText) return;
    streamStallTimerRef.current = window.setTimeout(() => {
      streamStallTimerRef.current = null;
      setBubbleStreaming(false);
    }, 8000);
    return cancelStreamStallTimer;
  }, [bubbleStreaming, bubbleTargetText]);

  // Start the reading hold timer ONLY after streaming AND reveal have finished!
  useEffect(() => {
    cancelBubbleFade();
    if (!bubbleTargetText || bubbleStreaming || bubbleVisibleLen < bubbleTargetText.length) {
      return;
    }
    const holdMs = bubbleHoldMs(bubbleTargetText, {
      guide: bubbleIsGuide || guideDemoRef.current !== null,
      duration: bubbleDuration,
    });
    if (guideDemoRef.current !== null) {
      extendGuideAutoClear(holdMs);
    }
    bubbleFadeTimer.current = window.setTimeout(() => {
      bubbleFadeTimer.current = null;
      setBubbleTargetText("");
      setBubbleVisibleLen(0);
      setBubbleIsGuide(false);
    }, holdMs);
    return cancelBubbleFade;
  }, [bubbleTargetText, bubbleStreaming, bubbleVisibleLen, bubbleIsGuide, bubbleDuration]);

  // Measure real rendered bubble size once on content change (never per cursor frame!)
  useLayoutEffect(() => {
    const el = bubbleRef.current;
    if (!el || !bubbleTargetText) return;
    const w = el.offsetWidth;
    const h = el.offsetHeight;
    if (w > 0 && h > 0) {
      setBubbleSize((prev) => (prev.w === w && prev.h === h ? prev : { w, h }));
    }
  }, [bubbleTargetText, bubbleVisibleLen, bubbleStreaming]);

  // Overlay is ALWAYS 100% click-through (hands-free!) and hidden when idle
  useEffect(() => {
    const hasVisual = Boolean(
      cursorState !== "idle" ||
        parked ||
        guideDemo !== null ||
        bubbleTargetText ||
        transcriptText ||
        inks.length > 0 ||
        somPoints.length > 0,
    );
    invoke("set_overlay_visible", { visible: hasVisual }).catch(() => {});
    invoke("set_overlay_interactive", { interactive: false }).catch(() => {});
  }, [cursorState, parked, guideDemo, bubbleTargetText, transcriptText, inks.length, somPoints.length]);

  useEffect(() => {
    let disposed = false;
    let geometryRequest = 0;
    const cancelTranscriptFade = () => {
      if (transcriptFadeTimer.current !== null) {
        window.clearTimeout(transcriptFadeTimer.current);
        transcriptFadeTimer.current = null;
      }
    };
    const refreshOffset = () => {
      const request = ++geometryRequest;
      invoke<[number, number]>("cursor_overlay_offset")
        .then((value) => {
          if (!disposed && request === geometryRequest) setOffset(value);
        })
        .catch(() => {});
    };
    const attachCursor = () =>
      invoke("send_brain_event", {
        eventType: "cursor.attach",
        data: {},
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
      // Drop stale in-flight WS frames that were queued before Esc x 2 / emergency stop took effect
      if (performance.now() < suppressUntilRef.current) {
        if (
          msg.type === "bubble.stream" ||
          msg.type === "cursor.move" ||
          msg.type === "cursor.click_fx" ||
          msg.type === "guide.draw" ||
          msg.type === "guide.demo" ||
          msg.type === "som.numbers" ||
          (msg.type === "cursor.state" && String(d.state || "idle") !== "idle")
        ) {
          return;
        }
      }
      switch (msg.type) {
        case "session.created":
          void attachCursor();
          break;
        case "settings.state": {
          const dur = String(d.bubble_duration || "").toLowerCase();
          if (dur === "brief" || dur === "balanced" || dur === "extended") {
            bubbleDurationRef.current = dur;
            setBubbleDuration(dur);
          }
          break;
        }
        case "cursor.state": {
          const st = (d.state as CursorState) || "idle";
          // Ensure a finished or idle turn can never leave a bubble stuck in `streaming: true` forever
          if (st === "done" || st === "error" || st === "idle") {
            setBubbleStreaming(false);
          }
          if (st === "idle") {
            flightRef.current = null;
            stopFlightLoop();
            setArrived(null);
            setAngleDeg(0);
            // Keep an active Guide demonstration alive even if voice follow-up ends silently;
            // explicit `guide.clear`, `skyfall://force-idle` (Esc x 2), or its own timer clears it.
            if (!guideDemoRef.current) {
              setParked(false);
              setCursorState("idle");
              setStatusLabel("");
            }
            break;
          }
          setCursorState(st);
          setStatusLabel(String(d.label || ""));
          break;
        }
        case "cursor.anchor": {
          if (typeof d.x !== "number" || typeof d.y !== "number") break;
          flightRef.current = null;
          stopFlightLoop();
          posRef.current = { x: d.x, y: d.y };
          setPos(posRef.current);
          setArrived(null);
          setAngleDeg(0);
          setParked(false);
          refreshOffset();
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
            if (typeof d.from_x === "number" && typeof d.from_y === "number") {
              posRef.current = { x: d.from_x, y: d.from_y };
              setPos(posRef.current);
            }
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
          if (streaming && !text) break;
          cancelBubbleFade();
          setBubbleIsGuide(Boolean(d.guide) || guideDemoRef.current !== null);
          const prev = bubbleTargetRef.current;
          if (prev && text && !text.startsWith(prev)) {
            setBubbleVisibleLen(0);
          }
          bubbleTargetRef.current = text;
          setBubbleTargetText(text);
          setBubbleStreaming(streaming);
          break;
        }
        case "bubble.transcript": {
          const text = String(d.text || "");
          cancelTranscriptFade();
          setTranscriptText(text);
          if (text) {
            transcriptFadeTimer.current = window.setTimeout(() => {
              transcriptFadeTimer.current = null;
              setTranscriptText("");
            }, transcriptHoldMs(text));
          }
          break;
        }
        case "bubble.clear": {
          cancelBubbleFade();
          cancelStreamStallTimer();
          bubbleTargetRef.current = "";
          setBubbleTargetText("");
          setBubbleVisibleLen(0);
          setBubbleStreaming(false);
          setBubbleIsGuide(false);
          if (d.transcript) {
            cancelTranscriptFade();
            setTranscriptText("");
          }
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
          }, guideDefaultHoldMs(bubbleDurationRef.current));
          break;
        }
        case "guide.demo": {
          refreshOffset();
          window.setTimeout(refreshOffset, 50);
          startGuideDemo(d as unknown as GuideDemo);
          break;
        }
        case "guide.clear": {
          stopGuideDemoLoop(true);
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
          setVoiceActive(Boolean(d.active));
          if (!d.active) setMicLevel(0);
          if (!Boolean(d.active) && cursorStateRef.current === "listening") {
            setCursorState("idle");
            setStatusLabel("");
            setMicLevel(0);
          }
          break;
        }
        case "voice.level": {
          setMicLevel(micMeterLevel(d.level));
          break;
        }
      }
    });
    unlistenBrain.then(() => {
      if (!disposed) void attachCursor();
    });

    const unlistenBrainConnected = listen<boolean>("skyfall://brain-connected", (ev) => {
      if (!disposed && ev.payload) {
        void attachCursor();
      }
    });

    const unlistenVoiceIntent = listen<boolean>("skyfall://voice-intent", (ev) => {
      const wantListen = Boolean(ev.payload);
      if (wantListen) {
        suppressUntilRef.current = 0;
      }
      setVoiceActive(wantListen);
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

    // Immediate hard reset on double-Esc or bar hide (clears stuck cursor/demos/bubbles in <16ms!)
    const unlistenForceIdle = listen("skyfall://force-idle", () => {
      suppressUntilRef.current = performance.now() + 650;
      cancelTranscriptFade();
      cancelBubbleFade();
      cancelStreamStallTimer();
      flightRef.current = null;
      stopFlightLoop();
      stopGuideDemoLoop(false);
      setArrived(null);
      setAngleDeg(0);
      setParked(false);
      setCursorState("idle");
      setStatusLabel("");
      setMicLevel(0);
      setVoiceActive(false);
      bubbleTargetRef.current = "";
      setBubbleTargetText("");
      setBubbleVisibleLen(0);
      setBubbleStreaming(false);
      setBubbleIsGuide(false);
      setTranscriptText("");
      setInks([]);
      setSomPoints([]);
    });

    const unlistenBounds = listen<[number, number]>("skyfall://overlay-bounds", (ev) => {
      if (disposed || !Array.isArray(ev.payload) || ev.payload.length < 2) return;
      const [ox, oy] = ev.payload;
      if (typeof ox === "number" && typeof oy === "number" && ox > -16000 && oy > -16000) {
        setOffset([-ox, -oy]);
      }
    });

    return () => {
      disposed = true;
      cancelTranscriptFade();
      cancelBubbleFade();
      cancelStreamStallTimer();
      stopFlightLoop();
      stopGuideDemoLoop(false);
      unlistenBrain.then((fn) => fn());
      unlistenBrainConnected.then((fn) => fn());
      for (const unlisten of unlistenGeometry) {
        unlisten.then((fn) => fn());
      }
      unlistenVoiceIntent.then((fn) => fn());
      unlistenForceIdle.then((fn) => fn());
      unlistenBounds.then((fn) => fn());
    };
  }, []);

  const vw = window.innerWidth > 100 ? window.innerWidth : window.screen.width || 1280;
  const vh = window.innerHeight > 100 ? window.innerHeight : window.screen.height || 800;
  const pixelRatio = window.devicePixelRatio || 1;
  const localX = (x: number) => (x + (offset?.[0] ?? 0)) / pixelRatio;
  const localY = (y: number) => (y + (offset?.[1] ?? 0)) / pixelRatio;
  const localLen = (len: number) => len / pixelRatio;

  const cursorX = localX(pos.x);
  const cursorY = localY(pos.y);
  const pillAbove = cursorY > vh - 72;
  const pillLeft = cursorX > vw - 88;
  const isExplanation = isRichExplanation(bubbleTargetText);
  const estBubbleW = Math.min(vw - 32, Math.max(bubbleSize.w, isExplanation ? 420 : 320));
  const estBubbleH = Math.min(vh - 32, Math.max(bubbleSize.h, 64));
  const bubbleLeft = Math.max(16, Math.min(vw - estBubbleW - 16, cursorX - estBubbleW * 0.42));
  const belowTop = cursorY + 62;
  const aboveTop = cursorY - estBubbleH - 22;
  const bubbleTop =
    belowTop + estBubbleH <= vh - 16
      ? belowTop
      : aboveTop >= 16
        ? aboveTop
        : Math.max(16, vh - estBubbleH - 16);
  const transcriptBottom = Math.max(12, Math.min(vh - 150, vh - bubbleTop + 8));
  const shownBubbleText =
    !bubbleStreaming && isExplanation ? bubbleTargetText : bubbleTargetText.slice(0, bubbleVisibleLen);
  const showDot = bubbleStreaming || shownBubbleText.length < bubbleTargetText.length;

  // Smart edge-clamped placement for Guide Mode label chip (never clips off viewport, never covers target!)
  let guideChipPos: { left: number; top: number } | null = null;
  if (guideFrame?.chipText && guideFrame.chipAnchor) {
    const ax = localX(guideFrame.chipAnchor.x);
    const ay = localY(guideFrame.chipAnchor.y);
    const aw = localLen(guideFrame.chipAnchor.w);
    const ah = localLen(guideFrame.chipAnchor.h);
    const chipMaxW = 280;
    const chipEstH = 66;
    const idealLeft = ax + aw * 0.5 - chipMaxW * 0.5;
    const clampedLeft = Math.max(16, Math.min(vw - chipMaxW - 16, idealLeft));
    const belowY = ay + ah + 16;
    const top = belowY + chipEstH <= vh - 14 ? belowY : Math.max(16, ay - chipEstH - 12);
    guideChipPos = { left: clampedLeft, top };
  }

  return (
    <div className="sf-overlay-stage">
      {/* Guide Mode SVG Ink & Animated Demonstration Layer */}
      <svg className="sf-ink-layer" width="100%" height="100%">
        <defs>
          <marker id="sfArrowHead" markerWidth="10" markerHeight="10" refX="7" refY="3.5" orient="auto">
            <polygon points="0 0, 8 3.5, 0 7" fill="#2D7FF9" />
          </marker>
        </defs>

        {/* Legacy / unordered marks */}
        {inks.map((ink) => {
          if (ink.shape === "circle" && ink.x !== undefined && ink.y !== undefined) {
            return <circle key={ink.id} className="sf-ink-circle" cx={localX(ink.x)} cy={localY(ink.y)} r={localLen(ink.r || 36)} />;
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
                width={localLen(ink.w || 120)}
                height={localLen(ink.h || 40)}
                rx={10}
              />
            );
          }
          return null;
        })}

        {/* Structured 60fps Guide Demonstrations */}
        {guideDemo?.shape === "point" && guideDemo.target && (
          <g>
            <rect
              className="sf-guide-pulse"
              x={localX(guideDemo.target.x) - 4}
              y={localY(guideDemo.target.y) - 4}
              width={localLen(guideDemo.target.w) + 8}
              height={localLen(guideDemo.target.h) + 8}
              rx={8}
              fill="rgba(45, 127, 249, 0.13)"
              stroke="#2D7FF9"
              strokeWidth={2.2}
            />
            {guideFrame?.pointArrived && guideFrame.pointTip && (
              <circle
                className="sf-guide-ripple"
                cx={localX(guideFrame.pointTip.x)}
                cy={localY(guideFrame.pointTip.y)}
                r={8}
              />
            )}
          </g>
        )}

        {guideDemo?.shape === "box" && guideFrame?.marquee && (
          <g>
            {guideFrame.marquee.w > 1 && guideFrame.marquee.h > 1 && (
              <rect
                className={guideFrame.marquee.done ? "" : "sf-guide-march"}
                x={localX(guideFrame.marquee.x)}
                y={localY(guideFrame.marquee.y)}
                width={localLen(guideFrame.marquee.w)}
                height={localLen(guideFrame.marquee.h)}
                rx={7}
                fill="rgba(45, 127, 249, 0.15)"
                stroke="#2D7FF9"
                strokeWidth={2.2}
                strokeDasharray="7 6"
              />
            )}
            <circle
              cx={localX(guideFrame.marquee.anchorX)}
              cy={localY(guideFrame.marquee.anchorY)}
              r={4.5}
              fill="#A8D4FF"
              stroke="#2D7FF9"
              strokeWidth={1.5}
            />
            {guideFrame.marquee.endX !== undefined && guideFrame.marquee.endY !== undefined && (
              <circle
                cx={localX(guideFrame.marquee.endX)}
                cy={localY(guideFrame.marquee.endY)}
                r={4.5}
                fill="#2D7FF9"
                stroke="#FFFFFF"
                strokeWidth={1.5}
              />
            )}
          </g>
        )}

        {guideDemo?.shape === "drag" && guideFrame?.drag && (
          <g>
            {/* Source frame */}
            <rect
              x={localX(guideFrame.drag.from.x) - 4}
              y={localY(guideFrame.drag.from.y) - 4}
              width={localLen(guideFrame.drag.from.w) + 8}
              height={localLen(guideFrame.drag.from.h) + 8}
              rx={7}
              fill="rgba(45, 127, 249, 0.10)"
              stroke="#2D7FF9"
              strokeWidth={2}
            />
            {/* Destination frame (remains visible throughout) */}
            <rect
              className="sf-guide-pulse"
              x={localX(guideFrame.drag.to.x) - 4}
              y={localY(guideFrame.drag.to.y) - 4}
              width={localLen(guideFrame.drag.to.w) + 8}
              height={localLen(guideFrame.drag.to.h) + 8}
              rx={9}
              fill="rgba(45, 127, 249, 0.13)"
              stroke="#A8D4FF"
              strokeWidth={2.2}
              strokeDasharray="6 4"
            />
            {/* Curved direction path */}
            <path
              d={`M ${localX(guideFrame.drag.srcX)} ${localY(guideFrame.drag.srcY)} Q ${localX(guideFrame.drag.midX)} ${localY(guideFrame.drag.midY)} ${localX(guideFrame.drag.dstX)} ${localY(guideFrame.drag.dstY)}`}
              fill="none"
              stroke="rgba(45, 127, 249, 0.8)"
              strokeWidth={2.4}
              strokeDasharray="6 6"
              markerEnd="url(#sfArrowHead)"
            />
            {/* Restrained translucent silhouette ghost */}
            {guideFrame.drag.ghostOpacity > 0 && (
              <g opacity={guideFrame.drag.ghostOpacity}>
                <rect
                  x={localX(guideFrame.drag.ghostX) - localLen(guideFrame.drag.from.w) * 0.46}
                  y={localY(guideFrame.drag.ghostY) - localLen(guideFrame.drag.from.h) * 0.46}
                  width={Math.max(24, localLen(guideFrame.drag.from.w) * 0.92)}
                  height={Math.max(18, localLen(guideFrame.drag.from.h) * 0.92)}
                  rx={6}
                  fill="rgba(45, 127, 249, 0.24)"
                  stroke="#A8D4FF"
                  strokeWidth={1.8}
                />
              </g>
            )}
            {guideFrame.drag.released && (
              <circle
                className="sf-guide-ripple"
                cx={localX(guideFrame.drag.dstX)}
                cy={localY(guideFrame.drag.dstY)}
                r={8}
              />
            )}
          </g>
        )}

        {guideDemo?.shape === "sequence" && guideDemo.targets && (
          <g>
            {guideDemo.targets.map((t, idx) => {
              const isAct = guideFrame?.seqActiveIdx === idx;
              return (
                <rect
                  key={t.number}
                  x={localX(t.x) - 4}
                  y={localY(t.y) - 4}
                  width={localLen(t.w) + 8}
                  height={localLen(t.h) + 8}
                  rx={7}
                  fill={isAct ? "rgba(45, 127, 249, 0.18)" : "rgba(45, 127, 249, 0.08)"}
                  stroke={isAct ? "#A8D4FF" : "#2D7FF9"}
                  strokeWidth={isAct ? 2.4 : 1.7}
                />
              );
            })}
          </g>
        )}
      </svg>

      {/* Ordered Sequence Numbered Badges (stay visible when motion ends) */}
      {guideDemo?.shape === "sequence" &&
        guideDemo.targets?.map((t, idx) => {
          const isAct = guideFrame?.seqActiveIdx === idx && !guideFrame?.seqDone;
          return (
            <div
              key={t.number}
              className={`sf-guide-badge ${isAct ? "active" : ""}`}
              style={{
                left: Math.max(14, localX(t.x) - 2),
                top: Math.max(14, localY(t.y) - 2),
              }}
            >
              {t.number}
            </div>
          );
        })}

      {/* Edge-clamped Guide Mode Label Chip */}
      {guideChipPos && guideFrame?.chipText && (
        <div
          className="sf-guide-chip"
          style={{ left: guideChipPos.left, top: guideChipPos.top }}
          role="status"
        >
          {guideFrame.chipText}
        </div>
      )}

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

      {/* Stalkless Cursor + Edge-Aware Compact Frosted Status Pill (NEVER rendered when idle!) */}
      {(cursorState !== "idle" || parked || guideDemo !== null) && (
        <div
          className="sf-cursor-anchor"
          style={{ transform: `translate3d(${cursorX}px, ${cursorY}px, 0)` }}
        >
          <CloudCursor state={cursorState} angleDeg={angleDeg} clicking={clicking} micLevel={micLevel}
            listening={voiceActive || cursorState === "listening"} />

          {(cursorState === "done" || cursorState === "error" || guideDemo !== null) && statusLabel && (
            <div className={`sf-status-pill ${pillAbove ? "pill-above" : ""} ${pillLeft ? "pill-left" : ""}`}>
              {cursorState === "listening" || guideDemo !== null ? (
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
        <div className="sf-transcript-bubble" style={{ left: bubbleLeft, bottom: transcriptBottom,
          maxHeight: Math.min(210, Math.max(24, vh - transcriptBottom - 16)) }}>
          “{transcriptText}”
        </div>
      )}

      {/* Jet-Black Montserrat Floating Speech Bubble (replies + formatted explanations + math!) */}
      {bubbleTargetText && (
        <div
          ref={bubbleRef}
          className={`sf-response-bubble ${isExplanation ? "is-explanation" : ""}`}
          style={{ left: bubbleLeft, top: bubbleTop }}
          role="status"
        >
          <BubbleContent text={shownBubbleText} streaming={bubbleStreaming} showDot={showDot} />
        </div>
      )}
    </div>
  );
};
