/** Convert microphone RMS into a readable meter response, including quiet inputs. */
export function micMeterLevel(value: unknown): number {
  if (typeof value !== "number" || !Number.isFinite(value) || value <= 0.002) return 0;
  const db = 20 * Math.log10(value);
  return Math.min(1, Math.max(0, (db + 54) / 38));
}
