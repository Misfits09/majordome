import type { GoalUpdatedPayload } from "../types/mission";
import type { GoalSummary } from "./store/types";

/** The budgets of a long task, from `goal_updated` or the connect snapshot. */
export function goalFrom(payload: Partial<GoalUpdatedPayload> | null | undefined): GoalSummary | null {
  if (!payload) return null;
  return {
    status: payload.status ?? "active",
    continuationCount: payload.continuation_count ?? 0,
    maxContinuations: payload.max_continuations ?? 0,
    consumedTokens: payload.consumed_tokens ?? 0,
    maxTokens: payload.max_total_tokens ?? null,
    consumedCostUsd: payload.consumed_cost_usd ?? 0,
    startedAt: payload.started_at ?? null,
    maxSeconds: payload.max_wall_time_seconds ?? null,
    warning: payload.warning ?? null,
  };
}
