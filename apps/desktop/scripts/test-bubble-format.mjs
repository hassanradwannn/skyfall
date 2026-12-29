import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import ts from "typescript";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const formatPath = path.resolve(__dirname, "../src/shared/bubbleFormat.ts");
const src = fs.readFileSync(formatPath, "utf8");
const js = ts.transpileModule(src, {
  compilerOptions: {
    module: ts.ModuleKind.ESNext,
    target: ts.ScriptTarget.ES2022,
  },
}).outputText;

const mod = await import("data:text/javascript;base64," + Buffer.from(js).toString("base64"));

const samples = [
  "The rule for the variance of the weighted mean:\n$$\\sigma_{\\bar{X}_w}^2 = \\frac{\\sum w_i^2 \\sigma_i^2}{(\\sum w_i)^2}$$\n- When $w_i = 1/\\sigma_i^2$, it simplifies to $\\frac{1}{\\sum w_i}$.",
  "Formula:\n$$\n\\bar{X} = \\frac{1}{n}\\sum_{i=1}^n X_i\n$$\nDone.",
  "Bracket display:\n\\[\nV_{X_i} = X_i - \\bar{X}\n\\]\nNext line.",
  "$$x^2$$ followed by prose and $a + b$ and \\$50 to \\$100.",
  "$$\n$$$\n$$$$\n\\[\n\\[\\]\n\\frac{\\frac{a}{b}}{\\sqrt{c_{d^e}}}\n- \n1. \n",
  "Inline trailing $ and $$ and \\( and \\[ and \\ and _ and ^ and \\bar{",
];

let count = 0;
for (const sample of samples) {
  for (let len = 1; len <= sample.length; len += 1) {
    const prefix = sample.slice(0, len);
    const blocks = mod.parseBubbleBlocks(prefix);
    assert.ok(Array.isArray(blocks));
    mod.hasMathSyntax(prefix);
    mod.isRichExplanation(prefix);
    mod.bubbleHoldMs(prefix, { guide: true, duration: "balanced" });
    for (const b of blocks) {
      if (b.kind === "display-math") {
        assert.ok(Array.isArray(mod.parseMathFallback(b.value)));
      }
      if (b.kind === "paragraph") {
        for (const line of b.lines) {
          for (const tok of line) {
            if (tok.kind === "math") {
              assert.ok(Array.isArray(mod.parseMathFallback(tok.value)));
            }
          }
        }
      }
    }
    count += 1;
  }
}

// Verify unclosed display math mid-stream never hangs and parses partial expression cleanly
const unclosed = mod.parseBubbleBlocks("The rule for the variance:\n$$\\sigma^2");
assert.equal(unclosed.length, 2);
assert.equal(unclosed[1].kind, "display-math");
assert.equal(unclosed[1].value, "\\sigma^2");

// Verify same-line `$$x^2$$ trailing prose` stays a paragraph with inline display math
const inlineDisplay = mod.parseBubbleBlocks("$$x^2$$ is positive");
assert.equal(inlineDisplay.length, 1);
assert.equal(inlineDisplay[0].kind, "paragraph");

console.log(`bubbleFormat tests passed (${count} streaming prefixes verified)`);
