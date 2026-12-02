"use client";

import React from "react";
import { useShallow } from "zustand/react/shallow";
import { HARNESS_TITLES, planUsageFor, planWindowLines, seenAgo, usePlanUsage, type HarnessQuota } from "../lib/harness";
import { useMissionStore } from "../lib/store";
import type { HarnessKind } from "../types/mission";

export interface SessionPlan {
  /** The harness running the session ("" when it runs the platform's own loop). */
  kind: string;
  /** The plan's windows: live while a turn reports them, else as last stored; null when never seen. */
  quota: HarnessQuota | null;
}

/** The person's plan behind the open session's harness, live or as last reported. */
export function useSessionPlan(): SessionPlan {
  const { live, agentHarness, isExecuting } = useMissionStore(
    useShallow((state) => ({
      live: state.harnessStatus,
      agentHarness: state.inferenceMode === "agent" ? state.activeAgent?.harness ?? null : null,
      isExecuting: state.isExecuting,
    })),
  );
  const kind = live?.kind || agentHarness?.kind || "";
  // Reloaded when a turn ends: it may have reported newer figures.
  const stored = usePlanUsage(Boolean(kind), isExecuting);
  const liveQuota = live?.quota && Object.keys(live.quota.windows ?? {}).length > 0 ? live.quota : null;
  return { kind, quota: liveQuota ?? planUsageFor(stored, kind, agentHarness?.host)?.quota ?? null };
}

/** A plan's windows and when its CLI last reported them: the figures are only that recent. */
export const PlanWindows: React.FC<{ quota: HarnessQuota | null; testId: string }> = ({ quota, testId }) => {
  const lines = planWindowLines(quota);
  if (lines.length === 0) return null;
  return (
    <div data-testid={testId} className="space-y-0.5 text-[11px] text-neutral-600 dark:text-neutral-300">
      <ul className="flex flex-wrap gap-x-3">
        {lines.map((line) => (
          <li key={line}>{line}</li>
        ))}
      </ul>
      <p data-testid={`${testId}-seen`} className="text-neutral-500">
        Reported {seenAgo(quota?.as_of) || "at an unknown time"}; what you use elsewhere counts from your next turn here.
      </p>
    </div>
  );
};

/** The usage panel's view of the plan behind the session's harness. */
export const PlanUsageSection: React.FC = () => {
  const { kind, quota } = useSessionPlan();
  if (!kind) return null;
  const title = HARNESS_TITLES[kind as HarnessKind] ?? kind;
  return (
    <div data-testid="session-usage-plan">
      <h3 className="mb-1 text-[11px] font-semibold text-neutral-600 dark:text-neutral-300">Plan usage · {title}</h3>
      {planWindowLines(quota).length === 0 ? (
        <p className="text-[11px] text-neutral-500">Not reported yet: {title} reports it during a turn on your plan.</p>
      ) : (
        <PlanWindows quota={quota} testId="session-usage-plan-windows" />
      )}
    </div>
  );
};
