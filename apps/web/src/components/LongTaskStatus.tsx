"use client";

import React, { useEffect, useState } from "react";
import { Repeat } from "lucide-react";
import { formatCount, formatDuration, formatUsd } from "../lib/session-usage";
import { useMissionStore } from "../lib/store";
import { useCanWriteSession } from "../lib/useCanWriteSession";
import { Button } from "./ui/Button";

const CLOCK_MS = 30_000;

/** Seconds since `startedAt`, refreshed while it is shown. */
function useElapsed(startedAt: number | null): number | null {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const timer = window.setInterval(() => setNow(Date.now()), CLOCK_MS);
    return () => window.clearInterval(timer);
  }, []);
  return startedAt === null ? null : Math.max(0, now / 1000 - startedAt);
}

function StopContinuing({ sessionId }: { sessionId: string }) {
  const [state, setState] = useState<"idle" | "busy" | "failed">("idle");
  const stop = async () => {
    setState("busy");
    const res = await fetch(`/v1/sessions/${sessionId}/goals/cancel`, { method: "POST" }).catch(() => null);
    setState(res?.ok ? "idle" : "failed");
    // The event says the same; a tab whose connection is down does not wait for it.
    const store = useMissionStore.getState();
    if (res?.ok && store.session?.session_id === sessionId) store.setGoal(null);
  };
  return (
    <Button
      size="sm"
      data-testid="goal-stop"
      disabled={state === "busy"}
      title="The running turn finishes; no further one starts until you send a message"
      onClick={() => void stop()}
    >
      {state === "failed" ? "Could not stop: retry" : "Stop continuing"}
    </Button>
  );
}

/** A task that is continuing by itself: how much of its budgets it has used, and how to stop it. */
export const LongTaskStatus: React.FC = () => {
  const goal = useMissionStore((state) => state.goal);
  const sessionId = useMissionStore((state) => state.session?.session_id);
  const canWrite = useCanWriteSession();
  const elapsed = useElapsed(goal?.startedAt ?? null);
  if (!sessionId || goal?.status !== "active") return null;

  const used = [
    `continuation ${goal.continuationCount}${goal.maxContinuations ? ` of ${goal.maxContinuations}` : ""}`,
    `${formatCount(goal.consumedTokens)}${goal.maxTokens ? ` of ${formatCount(goal.maxTokens)}` : ""} tokens`,
    elapsed === null ? null : `${formatDuration(elapsed)}${goal.maxSeconds ? ` of ${formatDuration(goal.maxSeconds)}` : ""}`,
    goal.consumedCostUsd > 0 ? formatUsd(goal.consumedCostUsd) : null,
  ].filter(Boolean);

  return (
    <div
      data-testid="goal-chip"
      role="group"
      aria-label="Long task"
      className="mx-auto mb-2 flex w-full max-w-3xl flex-wrap items-center gap-x-3 gap-y-1.5 rounded-xl border border-border bg-surface/95 px-3 py-2 text-xs text-foreground shadow-sm"
    >
      <Repeat className="h-4 w-4 shrink-0 text-primary" aria-hidden="true" />
      <span className="font-semibold">Long task</span>
      <span data-testid="goal-usage" className="min-w-0 flex-1 text-neutral-600 dark:text-neutral-300">
        {used.join(" · ")}
      </span>
      {canWrite && <StopContinuing sessionId={sessionId} />}
      {goal.warning && (
        <p data-testid="goal-warning" role="status" className="w-full text-amber-800 dark:text-amber-300">
          {goal.warning}
        </p>
      )}
    </div>
  );
};
