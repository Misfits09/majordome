"use client";

import React, { useEffect, useState } from "react";
import { Bot } from "lucide-react";
import { useAccess } from "../lib/access";
import { useMissionStore } from "../lib/store";
import { subagentNames } from "../lib/system-notices";
import type { RunningSubagent } from "../types/mission";

/** The background subagents of `listed` the server still runs; null until it has answered. */
function useStillRunning(sessionId: string | undefined, listed: RunningSubagent[]) {
  const ended = useMissionStore((s) =>
    s.flightLog
      .filter((e) => e.subagent && e.subagent.status !== "running")
      .map((e) => e.subagent?.subagentId)
      .join(" "),
  );
  const [running, setRunning] = useState<string[] | null>(null);

  useEffect(() => {
    if (!sessionId) return;
    let stale = false;
    fetch(`/v1/sessions/${sessionId}/background-subagents`)
      .then((res) => (res.ok ? (res.json() as Promise<{ subagent_id: string }[]>) : null))
      .then((runs) => {
        if (!stale && runs) setRunning(runs.map((run) => run.subagent_id));
      })
      .catch(() => undefined);
    return () => {
      stale = true;
    };
  }, [sessionId, ended]);

  const done = new Set(ended.split(" "));
  return listed.filter((s) => !done.has(s.subagentId) && (running?.includes(s.subagentId) ?? true));
}

/** Said after a Stop: which subagents go on in the background, with "Cancel all". */
export const BackgroundSubagentsNotice: React.FC<{ subagents: RunningSubagent[] }> = ({ subagents }) => {
  const sessionId = useMissionStore((s) => s.session?.session_id);
  const canWrite = useAccess().canWrite;
  const running = useStillRunning(sessionId, subagents);
  const [state, setState] = useState<"idle" | "busy" | "failed" | "cancelled">("idle");

  const cancelAll = async () => {
    setState("busy");
    const res = await fetch(`/v1/sessions/${sessionId}/background-subagents`, { method: "DELETE" }).catch(() => null);
    setState(res?.ok ? "cancelled" : "failed");
  };

  let text = `Still running in the background: ${subagentNames(running)}.`;
  if (state === "cancelled") text = "Cancelled the background subagents.";
  else if (!running.length) text = "The background subagents have ended.";

  return (
    <div data-testid="system-notice" data-kind="background_subagents" className="my-2 flex justify-center">
      <div className="inline-flex max-w-full flex-wrap items-center gap-2 rounded-xl border border-surface-border bg-surface-card/40 px-3 py-1.5 font-mono text-[12px] text-neutral-700 dark:text-neutral-400">
        <Bot className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
        <span role="status" className="min-w-0 [overflow-wrap:anywhere]">{text}</span>
        {state !== "cancelled" && running.length > 0 && canWrite && sessionId && (
          <button
            type="button"
            disabled={state === "busy"}
            onClick={() => void cancelAll()}
            className="rounded-lg border border-border px-2 py-0.5 text-foreground hover:bg-elevated disabled:opacity-50"
          >
            {state === "failed" ? "Could not cancel: retry" : "Cancel all"}
          </button>
        )}
      </div>
    </div>
  );
};
