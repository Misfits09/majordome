import { useEffect, useMemo, useState } from "react";

// A longer block is shown plain: colouring it again at each streamed fragment would stall the page.
const MAX_HIGHLIGHTED_CHARS = 30_000;

type Highlighter = typeof import("./highlighter");
let loaded: Highlighter | null = null;

/** `code` with its colours as HTML once the highlighter is there, else null (shown plain). */
export function useHighlighted(code: string, language: string): string | null {
  const wanted = Boolean(language) && code.length <= MAX_HIGHLIGHTED_CHARS;
  const [highlighter, setHighlighter] = useState<Highlighter | null>(loaded);

  useEffect(() => {
    if (!wanted || highlighter) return;
    let shown = true;
    void import("./highlighter")
      .then((module) => {
        loaded = module;
        if (shown) setHighlighter(module);
      })
      // The code is read without its colours.
      .catch(() => undefined);
    return () => {
      shown = false;
    };
  }, [wanted, highlighter]);

  return useMemo(
    () => (wanted && highlighter ? highlighter.highlightToHtml(code, language.toLowerCase()) : null),
    [wanted, highlighter, code, language]
  );
}
