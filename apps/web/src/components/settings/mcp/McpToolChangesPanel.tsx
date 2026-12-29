"use client";

import React, { useState } from "react";
import { Button } from "../../ui/Button";
import type { McpToolChanges } from "../../../types/mission";

interface McpToolChangesPanelProps {
  serverId: string;
  changes: McpToolChanges;
  /** Whether the person may accept: whoever manages the server. */
  canManage: boolean;
  /** Changed tools are withheld from the agent (an organization or team server). */
  shared: boolean;
  onAccepted: () => void;
}

/** What a server's tools say now that differs from what was accepted, for a manager to review. */
export const McpToolChangesPanel: React.FC<McpToolChangesPanelProps> = ({
  serverId,
  changes,
  canManage,
  shared,
  onAccepted,
}) => {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const accept = async () => {
    setBusy(true);
    setError(null);
    try {
      // What is sent back is what was shown: a tool that changed again stays to be reviewed.
      const changed = Object.fromEntries(changes.changed.map((t) => [t.name, t.fingerprint]));
      const res = await fetch(`/v1/mcp/servers/${serverId}/tools/accept`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ changed }),
      });
      if (!res.ok) {
        const body = await res.json().catch(() => ({}));
        setError(typeof body.detail === "string" ? body.detail : `HTTP ${res.status}`);
        return;
      }
      onAccepted();
    } finally {
      setBusy(false);
    }
  };

  return (
    <section
      data-testid="mcp-tool-changes"
      aria-label="Changed tools"
      className="space-y-2 rounded-lg border border-amber-500/40 bg-amber-500/10 p-3 text-xs text-foreground"
    >
      <p className="font-semibold">This server&apos;s tools changed since they were accepted.</p>
      {changes.changed.length > 0 && (
        <>
          <p>
            {shared
              ? "The tools below may be withheld from the agent until someone who manages this server accepts them."
              : "Check that the tools below still say what you expect."}
          </p>
          <ul className="max-h-64 space-y-2 overflow-y-auto">
            {changes.changed.map((tool) => (
              <li key={tool.name} className="rounded border border-border/60 bg-surface-card p-2">
                <span className="font-semibold">{tool.name}</span>
                <p className="whitespace-pre-wrap break-words">{tool.description || "No description"}</p>
                <pre className="mt-1 whitespace-pre-wrap break-all font-mono text-[11px] text-muted-foreground">
                  {tool.parameters}
                </pre>
              </li>
            ))}
          </ul>
        </>
      )}
      {changes.added.length > 0 && <p className="break-words">New tools: {changes.added.join(", ")}</p>}
      {changes.removed.length > 0 && <p className="break-words">Removed tools: {changes.removed.join(", ")}</p>}
      {error && <p role="alert">{error}</p>}
      {canManage && (
        <Button size="sm" onClick={() => void accept()} disabled={busy}>
          Accept these tools
        </Button>
      )}
    </section>
  );
};
