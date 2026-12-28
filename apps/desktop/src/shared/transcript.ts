export function transcriptHoldMs(text: string): number {
  return Math.max(4200, Math.min(12000, text.length * 55));
}
