"use client";

import React from "react";

/** Past this many line pairs a comparison would freeze the page. */
const MAX_CELLS = 4_000_000;

export interface DiffLine {
  kind: "same" | "added" | "removed";
  text: string;
}

/** The lines of `before` and `after` as one sequence (longest common subsequence). */
export function diffLines(before: string, after: string): DiffLine[] {
  const a = before.split("\n");
  const b = after.split("\n");
  if (a.length * b.length > MAX_CELLS) {
    return [...a.map((text) => ({ kind: "removed" as const, text })), ...b.map((text) => ({ kind: "added" as const, text }))];
  }
  const common = Array.from({ length: a.length + 1 }, () => new Array<number>(b.length + 1).fill(0));
  for (let i = a.length - 1; i >= 0; i -= 1) {
    for (let j = b.length - 1; j >= 0; j -= 1) {
      common[i][j] = a[i] === b[j] ? common[i + 1][j + 1] + 1 : Math.max(common[i + 1][j], common[i][j + 1]);
    }
  }
  const lines: DiffLine[] = [];
  let i = 0;
  let j = 0;
  while (i < a.length || j < b.length) {
    if (i < a.length && j < b.length && a[i] === b[j]) {
      lines.push({ kind: "same", text: a[i] });
      i += 1;
      j += 1;
    } else if (i < a.length && (j === b.length || common[i + 1][j] >= common[i][j + 1])) {
      lines.push({ kind: "removed", text: a[i] });
      i += 1;
    } else {
      lines.push({ kind: "added", text: b[j] });
      j += 1;
    }
  }
  return lines;
}

const STYLE: Record<DiffLine["kind"], { mark: string; className: string; label: string }> = {
  same: { mark: " ", className: "text-foreground", label: "" },
  added: { mark: "+", className: "bg-emerald-500/15 text-emerald-800 dark:text-emerald-300", label: "Added: " },
  removed: { mark: "-", className: "bg-rose-500/15 text-rose-800 dark:text-rose-300", label: "Removed: " },
};

/** What saving `after` over `before` changes, line by line. */
export const LineDiff: React.FC<{ before: string; after: string; label: string }> = ({ before, after, label }) => (
  <div
    role="region"
    aria-label={label}
    tabIndex={0}
    data-testid="line-diff"
    className="max-h-80 overflow-auto rounded-lg border border-border p-2 font-mono text-xs"
  >
    {diffLines(before, after).map((line, index) => (
      <div key={index} data-kind={line.kind} className={`whitespace-pre-wrap ${STYLE[line.kind].className}`}>
        <span aria-hidden="true">{STYLE[line.kind].mark} </span>
        <span className="sr-only">{STYLE[line.kind].label}</span>
        {line.text}
      </div>
    ))}
  </div>
);
