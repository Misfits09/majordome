import React from "react";
import { HARNESS_TITLES, harnessExplanation } from "../lib/harness";
import type { HarnessKind, HarnessSpec } from "../types/mission";

// Simplified marks, like the chat platforms' (ChannelIcon): enough to recognise the program.
const CLAUDE_RAYS = Array.from({ length: 12 }, (_, index) => index * 30);

/** The mark of the external harness (Claude Code, Codex) that runs a session. */
export const HarnessIcon: React.FC<{ kind: HarnessKind | string; className?: string }> = ({ kind, className = "h-3.5 w-3.5" }) => {
  if (kind === "claude_code") {
    return (
      <svg viewBox="0 0 24 24" className={className} aria-hidden="true" data-harness="claude_code">
        <g fill="#D97757">
          {CLAUDE_RAYS.map((angle) => (
            <rect key={angle} x="11" y="1.5" width="2" height="9" rx="1" transform={`rotate(${angle} 12 12)`} />
          ))}
        </g>
      </svg>
    );
  }
  return (
    <svg viewBox="0 0 24 24" className={className} aria-hidden="true" data-harness={kind}>
      <path fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinejoin="round" d="M12 2.5 20.5 7.25v9.5L12 21.5l-8.5-4.75v-9.5z" />
      <path fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" d="m8.5 10 2.5 2-2.5 2M12.5 14.5h3" />
    </svg>
  );
};

/**
 * An agent's harness, wherever agents are listed or picked: its mark and name (and model), with
 * what that means on hover. Nothing for an agent that runs the platform's own loop.
 */
export const HarnessTag: React.FC<{
  spec: Pick<HarnessSpec, "kind"> & Partial<HarnessSpec>;
  label?: "none" | "name" | "model";
  testId?: string;
  className?: string;
}> = ({ spec, label = "name", testId = "agent-harness", className = "" }) => {
  const title = HARNESS_TITLES[spec.kind] ?? spec.kind;
  return (
    <span
      data-testid={testId}
      data-harness={spec.kind}
      title={harnessExplanation(spec.kind, spec.host, spec.auth)}
      className={`inline-flex shrink-0 items-center gap-1 ${className}`}
    >
      <HarnessIcon kind={spec.kind} className={label === "none" ? "h-3.5 w-3.5" : "h-3 w-3"} />
      {label !== "none" && (
        <span>
          {title}
          {label === "model" && spec.model ? ` · ${spec.model}` : ""}
        </span>
      )}
    </span>
  );
};
