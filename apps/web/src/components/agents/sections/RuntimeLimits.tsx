"use client";

import React from "react";
import { AlertTriangle } from "lucide-react";
import type { HarnessKindInfo } from "../../../lib/harness";

/** What the chosen runtime does differently, and which of this agent's tools it will not have. */
export const RuntimeLimits: React.FC<{ kind: HarnessKindInfo; chosen: string[] }> = ({ kind, chosen }) => (
  <section data-testid="runtime-limits" className="space-y-1.5 rounded-lg border border-border/70 p-2 text-[11px] text-foreground">
    {chosen.length > 0 && (
      <p role="status" data-testid="runtime-missing-tools" className="flex gap-2">
        <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0 text-amber-600" aria-hidden="true" />
        <span>
          {kind.title} does not have these tools of this agent: <code>{chosen.join(", ")}</code>.
        </span>
      </p>
    )}
    <details>
      <summary className="cursor-pointer font-medium">What works differently with {kind.title}</summary>
      <ul className="mt-1.5 list-disc space-y-1 pl-4 text-muted-foreground">
        {kind.limits.map((limit) => (
          <li key={limit}>{limit}</li>
        ))}
      </ul>
    </details>
  </section>
);
