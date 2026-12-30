"use client";

import React, { useEffect, useState } from "react";
import { X } from "lucide-react";
import { COPY_FAILED_EVENT } from "../lib/clipboard";

/** Says that nothing was copied, with the text selected so that it can be copied by hand. */
export const CopyFailedNotice: React.FC = () => {
  const [text, setText] = useState<string | null>(null);

  useEffect(() => {
    const show = (event: Event) => setText((event as CustomEvent<string>).detail);
    window.addEventListener(COPY_FAILED_EVENT, show);
    return () => window.removeEventListener(COPY_FAILED_EVENT, show);
  }, []);

  if (text === null) return null;
  return (
    <div
      role="alert"
      data-testid="copy-failed"
      className="fixed inset-x-3 bottom-3 z-[90] mx-auto max-w-md space-y-2 rounded-xl border border-surface-border bg-surface-elevated p-3 text-xs text-foreground shadow-2xl"
    >
      <div className="flex items-start gap-2">
        <p className="min-w-0 flex-1">Your browser did not let the page copy. Select the text below and copy it yourself.</p>
        <button type="button" aria-label="Dismiss" onClick={() => setText(null)} className="shrink-0 rounded p-1 hover:bg-surface-card">
          <X className="h-3.5 w-3.5" aria-hidden="true" />
        </button>
      </div>
      <textarea
        readOnly
        aria-label="Text to copy"
        value={text}
        rows={2}
        onFocus={(event) => event.currentTarget.select()}
        className="w-full resize-none rounded-md border border-surface-border bg-surface-base p-2 font-mono text-[12px]"
      />
    </div>
  );
};
