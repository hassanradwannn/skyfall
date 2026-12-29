import type { BubbleDuration } from "./protocol";

export type MathFallbackNode =
  | { kind: "text"; value: string }
  | { kind: "sub"; children: MathFallbackNode[] }
  | { kind: "sup"; children: MathFallbackNode[] };

export type InlineToken =
  | { kind: "text"; value: string }
  | { kind: "bold"; value: string }
  | { kind: "italic"; value: string }
  | { kind: "code"; value: string }
  | { kind: "math"; value: string; display: boolean };

export type BubbleBlock =
  | { kind: "paragraph"; lines: InlineToken[][] }
  | { kind: "display-math"; value: string }
  | { kind: "bullet-list"; items: InlineToken[][] }
  | { kind: "ordered-list"; items: { num: string; tokens: InlineToken[] }[] };

const MATH_DETECT_RE = /\$\$[\s\S]+?\$\$|\\\[[\s\S]+?\\\]|\\\([\s\S]+?\\\)|\$(?!\s)(?:[^$\\]|\\.)+?(?<!\s)\$/;

const CURRENCY_SPAN_RE = /^\d[\d,.]*(?:\s*(?:to|and|or|-|–|—|\/)\s*\$?\d[\d,.]*)?$/i;

function isLikelyInlineMath(inner: string): boolean {
  const trimmed = inner.trim();
  if (!trimmed) return false;
  if (CURRENCY_SPAN_RE.test(trimmed)) return false;
  // Avoid matching prose between two prices like "$10 and $20"
  if (/^\d[\d,.]*\s+[a-zA-Z]/.test(trimmed) && !/[\\_^=<>+\-*/]/.test(trimmed)) {
    return false;
  }
  return true;
}

export function hasMathSyntax(text: string): boolean {
  if (!text) return false;
  if (text.includes("\\(") || text.includes("\\[") || text.includes("$$")) {
    return MATH_DETECT_RE.test(text);
  }
  if (!text.includes("$")) return false;
  const re = /\$(?!\s)((?:[^$\\]|\\.)+?)(?<!\s)\$/g;
  let m: RegExpExecArray | null;
  while ((m = re.exec(text)) !== null) {
    if (isLikelyInlineMath(m[1])) return true;
  }
  return false;
}

export function isRichExplanation(text: string): boolean {
  if (!text) return false;
  if (text.length >= 90) return true;
  if (text.includes("\n")) return true;
  if (text.includes("**") || text.includes("`")) return true;
  return hasMathSyntax(text);
}

function durationMultiplier(duration?: BubbleDuration): number {
  if (duration === "brief") return 0.62;
  if (duration === "extended") return 1.6;
  return 1.0;
}

export function guideDefaultHoldMs(duration?: BubbleDuration): number {
  if (duration === "brief") return 5500;
  if (duration === "extended") return 13000;
  return 8500;
}

/**
 * Balanced reading duration AFTER text finishes appearing:
 * - Brief:    ~2.0–4.5s short, ~3.5–9.5s explanations
 * - Balanced: ~3.2–7.0s short, ~5.5–15.0s explanations (default)
 * - Extended: ~5.0–11.0s short, ~8.8–24.0s explanations
 */
export function bubbleHoldMs(
  text: string,
  opts?: { guide?: boolean; duration?: BubbleDuration },
): number {
  const trimmed = text.trim();
  if (!trimmed) return 0;
  const words = trimmed.split(/\s+/).filter(Boolean).length;
  const lineCount = trimmed.split("\n").length;
  const mathCount = (trimmed.match(/\$\$[\s\S]+?\$\$|\\\[[\s\S]+?\\\]|\\\([\s\S]+?\\\)|\$(?!\s)[^$]+?(?<!\s)\$/g) || []).length;
  const isExplanation = words >= 15 || lineCount >= 2 || mathCount > 0;

  const mult = durationMultiplier(opts?.duration);
  const base = isExplanation ? 3200 : 2400;
  const guideBonus = opts?.guide ? 1000 : 0;
  const raw = (base + guideBonus + words * 175 + mathCount * 500 + Math.max(0, lineCount - 1) * 350) * mult;
  const floor = Math.round((isExplanation ? 5500 : 3200) * mult);
  const ceiling = Math.round((isExplanation ? 15000 : 7000) * mult);
  return Math.max(floor, Math.min(ceiling, Math.round(raw)));
}

export function parseInlineTokens(line: string): InlineToken[] {
  const tokens: InlineToken[] = [];
  let buf = "";
  const flush = () => {
    if (buf) {
      tokens.push({ kind: "text", value: buf });
      buf = "";
    }
  };

  let i = 0;
  const n = line.length;
  while (i < n) {
    // Escaped literal dollar `\$`
    if (line[i] === "\\" && line[i + 1] === "$") {
      buf += "$";
      i += 2;
      continue;
    }

    // Inline math `\( ... \)`
    if (line[i] === "\\" && line[i + 1] === "(") {
      const end = line.indexOf("\\)", i + 2);
      if (end !== -1) {
        const inner = line.slice(i + 2, end).trim();
        if (inner) {
          flush();
          tokens.push({ kind: "math", value: inner, display: false });
          i = end + 2;
          continue;
        }
      }
    }

    // Display math `\[ ... \]` or `$$ ... $$` inline
    if (line[i] === "\\" && line[i + 1] === "[") {
      const end = line.indexOf("\\]", i + 2);
      if (end !== -1) {
        const inner = line.slice(i + 2, end).trim();
        if (inner) {
          flush();
          tokens.push({ kind: "math", value: inner, display: true });
          i = end + 2;
          continue;
        }
      }
    }

    if (line[i] === "$" && line[i + 1] === "$") {
      const end = line.indexOf("$$", i + 2);
      if (end !== -1) {
        const inner = line.slice(i + 2, end).trim();
        if (inner) {
          flush();
          tokens.push({ kind: "math", value: inner, display: true });
          i = end + 2;
          continue;
        }
      }
    }

    // Inline math `$ ... $`
    if (line[i] === "$" && i + 1 < n && line[i + 1] !== " " && line[i + 1] !== "$") {
      let end = -1;
      for (let j = i + 1; j < n; j++) {
        if (line[j] === "\\" && j + 1 < n) {
          j += 1;
          continue;
        }
        if (line[j] === "$") {
          if (line[j - 1] !== " ") {
            end = j;
          }
          break;
        }
      }
      if (end !== -1) {
        const inner = line.slice(i + 1, end);
        if (isLikelyInlineMath(inner)) {
          flush();
          tokens.push({ kind: "math", value: inner.trim(), display: false });
          i = end + 1;
          continue;
        }
      }
    }

    // Inline code `` `...` ``
    if (line[i] === "`") {
      const end = line.indexOf("`", i + 1);
      if (end !== -1 && end > i + 1) {
        flush();
        tokens.push({ kind: "code", value: line.slice(i + 1, end) });
        i = end + 1;
        continue;
      }
    }

    // Bold `**...**`
    if (line[i] === "*" && line[i + 1] === "*" && i + 2 < n && line[i + 2] !== " ") {
      const end = line.indexOf("**", i + 2);
      if (end !== -1 && end > i + 2 && line[end - 1] !== " ") {
        flush();
        tokens.push({ kind: "bold", value: line.slice(i + 2, end) });
        i = end + 2;
        continue;
      }
    }

    // Italic `*...*` (skip multiplication like `2 * 3`)
    if (
      line[i] === "*" &&
      line[i + 1] !== "*" &&
      i + 1 < n &&
      line[i + 1] !== " " &&
      (i === 0 || !/[A-Za-z0-9]/.test(line[i - 1]))
    ) {
      const end = line.indexOf("*", i + 1);
      if (end !== -1 && end > i + 1 && line[end - 1] !== " ") {
        flush();
        tokens.push({ kind: "italic", value: line.slice(i + 1, end) });
        i = end + 1;
        continue;
      }
    }

    buf += line[i];
    i += 1;
  }

  flush();
  return tokens;
}

export function parseBubbleBlocks(rawText: string): BubbleBlock[] {
  const normalized = rawText.replace(/\r\n/g, "\n").replace(/\r/g, "\n").trim();
  if (!normalized) return [];

  const blocks: BubbleBlock[] = [];
  const rawLines = normalized.split("\n");
  let idx = 0;

  while (idx < rawLines.length) {
    const loopStart = idx;
    const line = rawLines[idx].trim();
    if (!line) {
      idx += 1;
      continue;
    }

    // Standalone display math block: `$$...$$` or `\[...\]` (single-line, multi-line, or mid-stream unclosed)
    if (line.startsWith("$$")) {
      const sameLineClose = line.indexOf("$$", 2);
      if (sameLineClose !== -1) {
        if (sameLineClose + 2 === line.length) {
          const val = line.slice(2, -2).trim();
          if (val) blocks.push({ kind: "display-math", value: val });
        } else {
          blocks.push({ kind: "paragraph", lines: [parseInlineTokens(line)] });
        }
        idx += 1;
        continue;
      }
      const mathLines = [line.slice(2)];
      let j = idx + 1;
      while (j < rawLines.length) {
        const cur = rawLines[j].trim();
        if (cur.endsWith("$$")) {
          mathLines.push(cur.slice(0, -2));
          j += 1;
          break;
        }
        mathLines.push(cur);
        j += 1;
      }
      const val = mathLines.join("\n").trim();
      if (val) {
        blocks.push({ kind: "display-math", value: val });
      }
      idx = j;
      continue;
    }

    if (line.startsWith("\\[")) {
      const sameLineClose = line.indexOf("\\]", 2);
      if (sameLineClose !== -1) {
        if (sameLineClose + 2 === line.length) {
          const val = line.slice(2, -2).trim();
          if (val) blocks.push({ kind: "display-math", value: val });
        } else {
          blocks.push({ kind: "paragraph", lines: [parseInlineTokens(line)] });
        }
        idx += 1;
        continue;
      }
      const mathLines = [line.slice(2)];
      let j = idx + 1;
      while (j < rawLines.length) {
        const cur = rawLines[j].trim();
        if (cur.endsWith("\\]")) {
          mathLines.push(cur.slice(0, -2));
          j += 1;
          break;
        }
        mathLines.push(cur);
        j += 1;
      }
      const val = mathLines.join("\n").trim();
      if (val) {
        blocks.push({ kind: "display-math", value: val });
      }
      idx = j;
      continue;
    }

    // Bullet list
    if (/^(?:[-*•])\s+/.test(line)) {
      const items: InlineToken[][] = [];
      while (idx < rawLines.length) {
        const cur = rawLines[idx].trim();
        const m = /^(?:[-*•])\s+(.*)$/.exec(cur);
        if (!m) break;
        items.push(parseInlineTokens(m[1]));
        idx += 1;
      }
      if (items.length > 0) {
        blocks.push({ kind: "bullet-list", items });
        continue;
      }
    }

    // Ordered list
    if (/^\d+[.)]\s+/.test(line)) {
      const items: { num: string; tokens: InlineToken[] }[] = [];
      while (idx < rawLines.length) {
        const cur = rawLines[idx].trim();
        const m = /^(\d+)[.)]\s+(.*)$/.exec(cur);
        if (!m) break;
        items.push({ num: m[1], tokens: parseInlineTokens(m[2]) });
        idx += 1;
      }
      if (items.length > 0) {
        blocks.push({ kind: "ordered-list", items });
        continue;
      }
    }

    // Regular paragraph (group consecutive non-empty plain lines; always consumes at least 1 line)
    const paraLines: InlineToken[][] = [];
    while (idx < rawLines.length) {
      const cur = rawLines[idx].trim();
      if (!cur) break;
      if (
        paraLines.length > 0 &&
        (cur.startsWith("$$") ||
          cur.startsWith("\\[") ||
          /^(?:[-*•])\s+/.test(cur) ||
          /^\d+[.)]\s+/.test(cur))
      ) {
        break;
      }
      paraLines.push(parseInlineTokens(cur));
      idx += 1;
    }
    if (paraLines.length > 0) {
      blocks.push({ kind: "paragraph", lines: paraLines });
    }
    if (idx <= loopStart) {
      idx = loopStart + 1;
    }
  }

  return blocks;
}

const LATEX_SYMBOLS: Record<string, string> = {
  alpha: "α",
  beta: "β",
  gamma: "γ",
  delta: "δ",
  epsilon: "ε",
  varepsilon: "ε",
  zeta: "ζ",
  eta: "η",
  theta: "θ",
  iota: "ι",
  kappa: "κ",
  lambda: "λ",
  mu: "μ",
  nu: "ν",
  xi: "ξ",
  pi: "π",
  rho: "ρ",
  sigma: "σ",
  tau: "τ",
  upsilon: "υ",
  phi: "φ",
  varphi: "φ",
  chi: "χ",
  psi: "ψ",
  omega: "ω",
  Gamma: "Γ",
  Delta: "Δ",
  Theta: "Θ",
  Lambda: "Λ",
  Xi: "Ξ",
  Pi: "Π",
  Sigma: "Σ",
  Phi: "Φ",
  Psi: "Ψ",
  Omega: "Ω",
  sum: "∑",
  prod: "∏",
  int: "∫",
  partial: "∂",
  nabla: "∇",
  infty: "∞",
  times: "×",
  cdot: "·",
  div: "÷",
  pm: "±",
  mp: "∓",
  neq: "≠",
  ne: "≠",
  leq: "≤",
  le: "≤",
  geq: "≥",
  ge: "≥",
  approx: "≈",
  equiv: "≡",
  sim: "∼",
  propto: "∝",
  to: "→",
  rightarrow: "→",
  leftarrow: "←",
  Rightarrow: "⇒",
  Leftarrow: "⇐",
  leftrightarrow: "↔",
  in: "∈",
  notin: "∉",
  subset: "⊂",
  subseteq: "⊆",
  cup: "∪",
  cap: "∩",
  forall: "∀",
  exists: "∃",
  neg: "¬",
  ldots: "…",
  cdots: "⋯",
  quad: " ",
  qquad: "  ",
  ",": " ",
  ";": " ",
  "!": "",
};

function readBraced(src: string, pos: number): { content: string; next: number } {
  while (pos < src.length && src[pos] === " ") pos += 1;
  if (pos >= src.length) return { content: "", next: pos };
  if (src[pos] !== "{") {
    if (src[pos] === "\\") {
      let j = pos + 1;
      while (j < src.length && /[a-zA-Z]/.test(src[j])) j += 1;
      return { content: src.slice(pos, Math.max(j, pos + 2)), next: Math.max(j, pos + 2) };
    }
    return { content: src[pos], next: pos + 1 };
  }
  let depth = 0;
  let j = pos;
  while (j < src.length) {
    if (src[j] === "{") depth += 1;
    else if (src[j] === "}") {
      depth -= 1;
      if (depth === 0) {
        return { content: src.slice(pos + 1, j), next: j + 1 };
      }
    }
    j += 1;
  }
  return { content: src.slice(pos + 1), next: src.length };
}

function addCombiningMark(text: string, mark: string): string {
  const trimmed = text.trim();
  if (!trimmed) return "";
  return [...trimmed].map((ch) => (ch === " " ? ch : ch + mark)).join("");
}

/**
 * Zero-dependency LaTeX -> structured Unicode + sub/sup fallback.
 * Used immediately on frame 1 (zero raw `$V_{X_i}$` flash) while lazy KaTeX loads or streams.
 */
export function parseMathFallback(src: string, depth = 0): MathFallbackNode[] {
  if (!src) return [];
  if (depth > 8) return [{ kind: "text", value: src }];
  const nodes: MathFallbackNode[] = [];
  let textBuf = "";
  const flushText = () => {
    if (textBuf) {
      nodes.push({ kind: "text", value: textBuf });
      textBuf = "";
    }
  };

  let i = 0;
  while (i < src.length) {
    const startI = i;
    const ch = src[i];

    if (ch === "_" || ch === "^") {
      const { content, next } = readBraced(src, i + 1);
      if (content) {
        flushText();
        nodes.push({
          kind: ch === "_" ? "sub" : "sup",
          children: parseMathFallback(content, depth + 1),
        });
      }
      i = Math.max(next, startI + 1);
      continue;
    }

    if (ch === "\\") {
      let j = i + 1;
      if (j < src.length && !/[a-zA-Z]/.test(src[j])) {
        const sym = src[j];
        textBuf += LATEX_SYMBOLS[sym] ?? sym;
        i = j + 1;
        continue;
      }
      while (j < src.length && /[a-zA-Z]/.test(src[j])) j += 1;
      const cmd = src.slice(i + 1, j);
      if (cmd === "bar" || cmd === "overline") {
        const { content, next } = readBraced(src, j);
        textBuf += addCombiningMark(content, "\u0304");
        i = Math.max(next, j);
        continue;
      }
      if (cmd === "hat" || cmd === "widehat") {
        const { content, next } = readBraced(src, j);
        textBuf += addCombiningMark(content, "\u0302");
        i = Math.max(next, j);
        continue;
      }
      if (cmd === "tilde" || cmd === "widetilde") {
        const { content, next } = readBraced(src, j);
        textBuf += addCombiningMark(content, "\u0303");
        i = Math.max(next, j);
        continue;
      }
      if (cmd === "vec") {
        const { content, next } = readBraced(src, j);
        textBuf += addCombiningMark(content, "\u20d7");
        i = Math.max(next, j);
        continue;
      }
      if (cmd === "frac" || cmd === "dfrac" || cmd === "tfrac") {
        const num = readBraced(src, j);
        const den = readBraced(src, num.next);
        flushText();
        const wrapN = num.content.length > 2;
        const wrapD = den.content.length > 2;
        if (wrapN) nodes.push({ kind: "text", value: "(" });
        nodes.push(...parseMathFallback(num.content, depth + 1));
        nodes.push({ kind: "text", value: wrapN ? ") / " : " / " });
        if (wrapD) nodes.push({ kind: "text", value: "(" });
        nodes.push(...parseMathFallback(den.content, depth + 1));
        if (wrapD) nodes.push({ kind: "text", value: ")" });
        i = Math.max(den.next, j);
        continue;
      }
      if (cmd === "sqrt") {
        const { content, next } = readBraced(src, j);
        flushText();
        nodes.push({ kind: "text", value: "√(" });
        nodes.push(...parseMathFallback(content, depth + 1));
        nodes.push({ kind: "text", value: ")" });
        i = Math.max(next, j);
        continue;
      }
      if (cmd === "text" || cmd === "mathrm" || cmd === "mathbf" || cmd === "mathit" || cmd === "operatorname") {
        const { content, next } = readBraced(src, j);
        textBuf += content;
        i = Math.max(next, j);
        continue;
      }
      if (cmd === "left" || cmd === "right") {
        i = Math.max(j, startI + 1);
        continue;
      }
      if (cmd in LATEX_SYMBOLS) {
        textBuf += LATEX_SYMBOLS[cmd];
        i = Math.max(j, startI + 1);
        continue;
      }
      textBuf += cmd;
      i = Math.max(j, startI + 1);
      continue;
    }

    if (ch === "{" || ch === "}") {
      i += 1;
      continue;
    }

    if (ch === "-") {
      textBuf += "−";
      i += 1;
      continue;
    }

    textBuf += ch;
    i += 1;
  }

  flushText();
  return nodes;
}
