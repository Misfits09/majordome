import type { StateCreator } from "zustand";
import type { ApprovalRememberScope, ApprovalRequestInfo, DecisionQuestion } from "../../types/mission";
import type { GatesSlice, MissionStore } from "./types";

/** What another conversation, or a turn that ended, starts from. */
export const NO_GATES = { approvals: [], decisions: [], answeredGates: [] };

/** An `approval_required` payload as its card shows it. */
export function approvalFrom(payload: Record<string, unknown>): ApprovalRequestInfo {
  const text = (key: string) => (typeof payload[key] === "string" ? (payload[key] as string) : undefined);
  const remember = Array.isArray(payload.remember_options) ? payload.remember_options : [];
  return {
    action_id: text("action_id") ?? "",
    action_type: text("action_type") || "action",
    description: text("command_or_path") || text("description") || "",
    risk_level: text("risk_level") || "medium",
    tool: text("tool"),
    arguments: payload.arguments as Record<string, unknown> | undefined,
    diff: text("diff"),
    repository: text("repository"),
    remember_options: remember.filter((o): o is ApprovalRememberScope => o === "session" || o === "repository"),
    approver_user_id: text("approver_user_id"),
    subagent_role: text("subagent_role"),
  };
}

/** A `decision_required` payload as its card shows it. */
export function decisionFrom(payload: Record<string, unknown>): DecisionQuestion {
  const text = (key: string) => (typeof payload[key] === "string" ? (payload[key] as string) : undefined);
  return {
    question_id: text("question_id") ?? "",
    question_text: text("question_text") ?? "",
    options: Array.isArray(payload.options) ? (payload.options as string[]) : [],
    is_multi_select: payload.is_multi_select === true,
    default_recommended_option: text("default_recommended_option"),
    answerer_user_id: text("answerer_user_id"),
    subagent_role: text("subagent_role"),
  };
}

export const createGatesSlice: StateCreator<MissionStore, [], [], GatesSlice> = (set) => ({
  ...NO_GATES,
  readOnlyReason: null,
  setReadOnlyReason: (readOnlyReason) => set({ readOnlyReason }),
  setGates: (approvals, decisions) => set({ approvals, decisions, answeredGates: [] }),
  openApproval: (approval) =>
    set((state) => ({
      approvals: [...state.approvals.filter((a) => a.action_id !== approval.action_id), approval],
    })),
  openDecision: (decision) =>
    set((state) => ({
      decisions: [...state.decisions.filter((d) => d.question_id !== decision.question_id), decision],
    })),
  setGateAnswered: (id, answered) =>
    set((state) => {
      const others = state.answeredGates.filter((g) => g !== id);
      return { answeredGates: answered ? [...others, id] : others };
    }),
  closeGate: (id) =>
    set((state) => ({
      approvals: state.approvals.filter((a) => a.action_id !== id),
      decisions: state.decisions.filter((d) => d.question_id !== id),
      answeredGates: state.answeredGates.filter((g) => g !== id),
    })),
  closeAllGates: () => set(NO_GATES),
});
