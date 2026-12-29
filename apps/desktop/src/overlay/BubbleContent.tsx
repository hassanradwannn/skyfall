import React, { useEffect, useMemo, useState } from "react";
import {
  hasMathSyntax,
  parseBubbleBlocks,
  parseMathFallback,
  type BubbleBlock,
  type InlineToken,
  type MathFallbackNode,
} from "../shared/bubbleFormat";

type KatexModule = typeof import("katex");

let katexLoaded: KatexModule | null = null;
let katexLoader: Promise<KatexModule | null> | null = null;

function ensureKatex(): Promise<KatexModule | null> {
  if (katexLoaded) return Promise.resolve(katexLoaded);
  if (!katexLoader) {
    katexLoader = Promise.all([import("katex"), import("katex/dist/katex.min.css")])
      .then(([mod]) => {
        katexLoaded = mod;
        return mod;
      })
      .catch(() => null);
  }
  return katexLoader;
}

const renderFallbackNodes = (nodes: MathFallbackNode[], keyPrefix: string): React.ReactNode =>
  nodes.map((node, idx) => {
    const k = `${keyPrefix}-${idx}`;
    if (node.kind === "text") return <React.Fragment key={k}>{node.value}</React.Fragment>;
    if (node.kind === "sub") return <sub key={k}>{renderFallbackNodes(node.children, k)}</sub>;
    return <sup key={k}>{renderFallbackNodes(node.children, k)}</sup>;
  });

const MathExpr: React.FC<{
  expr: string;
  display: boolean;
  katex: KatexModule | null;
}> = React.memo(({ expr, display, katex }) => {
  const html = useMemo(() => {
    if (!katex) return null;
    try {
      return katex.renderToString(expr, {
        displayMode: display,
        throwOnError: false,
        strict: false,
        trust: false,
      });
    } catch {
      return null;
    }
  }, [expr, display, katex]);

  if (html !== null) {
    return (
      <span
        className={display ? "sf-math-display" : "sf-math-inline"}
        dangerouslySetInnerHTML={{ __html: html }}
      />
    );
  }

  const fallbackNodes = parseMathFallback(expr);
  return (
    <span className={display ? "sf-math-display sf-math-fallback" : "sf-math-inline sf-math-fallback"}>
      {renderFallbackNodes(fallbackNodes, "mf")}
    </span>
  );
});

const InlineList: React.FC<{
  tokens: InlineToken[];
  katex: KatexModule | null;
}> = ({ tokens, katex }) => (
  <>
    {tokens.map((tok, idx) => {
      switch (tok.kind) {
        case "text":
          return <React.Fragment key={idx}>{tok.value}</React.Fragment>;
        case "bold":
          return (
            <strong key={idx} className="sf-bubble-bold">
              {tok.value}
            </strong>
          );
        case "italic":
          return (
            <em key={idx} className="sf-bubble-italic">
              {tok.value}
            </em>
          );
        case "code":
          return (
            <code key={idx} className="sf-bubble-code">
              {tok.value}
            </code>
          );
        case "math":
          return <MathExpr key={idx} expr={tok.value} display={tok.display} katex={katex} />;
      }
    })}
  </>
);

interface BubbleContentProps {
  text: string;
  streaming: boolean;
  showDot: boolean;
}

export const BubbleContent: React.FC<BubbleContentProps> = React.memo(({ text, streaming, showDot }) => {
  const needsMath = useMemo(() => hasMathSyntax(text), [text]);
  const [katex, setKatex] = useState<KatexModule | null>(() => (needsMath ? katexLoaded : null));

  useEffect(() => {
    if (!needsMath || katex) return;
    let active = true;
    void ensureKatex().then((mod) => {
      if (active && mod) setKatex(mod);
    });
    return () => {
      active = false;
    };
  }, [needsMath, katex]);

  // While actively streaming, use the zero-cost fallback renderer to avoid KaTeX reparsing partial tokens
  const activeKatex = streaming ? null : katex;
  const blocks: BubbleBlock[] = useMemo(() => parseBubbleBlocks(text), [text]);

  if (blocks.length === 0) {
    return showDot ? <span className="sf-stream-dot" aria-hidden="true" /> : null;
  }

  return (
    <div className="sf-bubble-body">
      {blocks.map((block, bIdx) => {
        const isLastBlock = bIdx === blocks.length - 1;
        if (block.kind === "display-math") {
          return (
            <div key={bIdx} className="sf-bubble-math-block">
              <MathExpr expr={block.value} display={true} katex={activeKatex} />
              {isLastBlock && showDot && <span className="sf-stream-dot" aria-hidden="true" />}
            </div>
          );
        }
        if (block.kind === "bullet-list") {
          return (
            <ul key={bIdx} className="sf-bubble-list">
              {block.items.map((item, iIdx) => (
                <li key={iIdx}>
                  <InlineList tokens={item} katex={activeKatex} />
                  {isLastBlock && iIdx === block.items.length - 1 && showDot && (
                    <span className="sf-stream-dot" aria-hidden="true" />
                  )}
                </li>
              ))}
            </ul>
          );
        }
        if (block.kind === "ordered-list") {
          return (
            <ol key={bIdx} className="sf-bubble-olist">
              {block.items.map((item, iIdx) => (
                <li key={iIdx} value={Number(item.num) || iIdx + 1}>
                  <InlineList tokens={item.tokens} katex={activeKatex} />
                  {isLastBlock && iIdx === block.items.length - 1 && showDot && (
                    <span className="sf-stream-dot" aria-hidden="true" />
                  )}
                </li>
              ))}
            </ol>
          );
        }
        return (
          <p key={bIdx} className="sf-bubble-p">
            {block.lines.map((lineTokens, lIdx) => (
              <React.Fragment key={lIdx}>
                {lIdx > 0 && <br />}
                <InlineList tokens={lineTokens} katex={activeKatex} />
              </React.Fragment>
            ))}
            {isLastBlock && showDot && <span className="sf-stream-dot" aria-hidden="true" />}
          </p>
        );
      })}
    </div>
  );
});
