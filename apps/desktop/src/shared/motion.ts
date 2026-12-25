/**
 * Smooth Fitts's-Law / cubic Bézier cursor flight physics inspired by
 * Freefall's `Flight.swift` and Cua Driver's `signature_arc` motion profile.
 */

export interface Point {
  x: number;
  y: number;
}

export interface FlightPath {
  from: Point;
  ctrl1: Point;
  ctrl2: Point;
  to: Point;
  startTime: number;
  durationMs: number;
}

export type CursorPace = "deliberate" | "balanced" | "fastest";

export function createFlight(
  from: Point,
  to: Point,
  pace: CursorPace = "balanced",
  now: number = performance.now(),
): FlightPath {
  const dx = to.x - from.x;
  const dy = to.y - from.y;
  const dist = Math.hypot(dx, dy);

  // Snappy Fitts's-Law duration scaling — clearly visible smooth Bézier arc without multi-second lag
  const base = pace === "deliberate" ? 520 : pace === "fastest" ? 100 : 220;
  const maxD = pace === "deliberate" ? 920 : pace === "fastest" ? 220 : 460;
  const durationMs = dist < 0.5
    ? 0
    : Math.min(maxD, base + dist * (pace === "fastest" ? 0.08 : pace === "balanced" ? 0.16 : 0.30));

  // Subtle signature arc perpendicular to travel vector
  const nx = dist > 1 ? -dy / dist : 0;
  const ny = dist > 1 ? dx / dist : 0;
  const arc = Math.min(48, dist * 0.14) * (dx >= 0 ? 1 : -1);

  return {
    from,
    ctrl1: { x: from.x + dx * 0.28 + nx * arc, y: from.y + dy * 0.28 + ny * arc },
    ctrl2: { x: from.x + dx * 0.78 + nx * arc * 0.4, y: from.y + dy * 0.78 + ny * arc * 0.4 },
    to,
    startTime: now,
    durationMs,
  };
}

export function sampleFlight(
  flight: FlightPath,
  now: number,
): { point: Point; angleDeg: number; done: boolean } {
  const rawT = flight.durationMs <= 0 ? 1 : Math.min(1, Math.max(0, (now - flight.startTime) / flight.durationMs));
  const t = rawT * rawT * (3 - 2 * rawT);
  const u = 1 - t;

  const x =
    u * u * u * flight.from.x +
    3 * u * u * t * flight.ctrl1.x +
    3 * u * t * t * flight.ctrl2.x +
    t * t * t * flight.to.x;
  const y =
    u * u * u * flight.from.y +
    3 * u * u * t * flight.ctrl1.y +
    3 * u * t * t * flight.ctrl2.y +
    t * t * t * flight.to.y;

  // Derivative for subtle heading tilt, settling to 0 deg upon arrival
  const vx =
    3 * u * u * (flight.ctrl1.x - flight.from.x) +
    6 * u * t * (flight.ctrl2.x - flight.ctrl1.x) +
    3 * t * t * (flight.to.x - flight.ctrl2.x);
  const vy =
    3 * u * u * (flight.ctrl1.y - flight.from.y) +
    6 * u * t * (flight.ctrl2.y - flight.ctrl1.y) +
    3 * t * t * (flight.to.y - flight.ctrl2.y);

  const settle = rawT > 0.78 ? 1 - (rawT - 0.78) / 0.22 : 1;
  const rawAngle = Math.hypot(vx, vy) > 1 ? Math.max(-18, Math.min(18, (vx / 600) * 18)) : 0;

  return {
    point: { x, y },
    angleDeg: rawAngle * Math.max(0, settle),
    done: rawT >= 1,
  };
}
