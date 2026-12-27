import { useEffect, useState } from "react";
import type { HarnessAuth, HarnessHost, HarnessKind } from "../types/mission";
import { timeAgo } from "./relative-time";
import { detailOf } from "./responseDetail";

/** A model a harness CLI can run (`/v1/harness`). */
export interface HarnessModel {
  id: string;
  aliases: string[];
  title: string;
  small: boolean;
}

export interface HarnessKindInfo {
  kind: HarnessKind;
  title: string;
  provider: string;
  enabled: boolean;
  problem: string | null;
  models: HarnessModel[];
  /** What an agent gives up when it runs through this CLI. */
  limits: string[];
}

export interface HarnessOverview {
  kinds: HarnessKindInfo[];
  hosts: string[];
  subscriptions_allowed: boolean;
  subscriptions_in_sandboxes: boolean;
  org_keys: boolean;
  terms_version: string;
  terms_text: string;
  /** Platform tools no harness offers and its CLI has no equivalent of. */
  missing_tools: string[];
}

export interface QuotaWindow {
  utilization?: number;
  resets_at?: number;
  status?: string;
}

export interface HarnessQuota {
  plan?: string;
  windows?: Record<string, QuotaWindow>;
  overage?: string;
  expires_at?: string;
  as_of?: number;
}

export interface Subscription {
  id: string;
  provider: string;
  label: string;
  fingerprint: string;
  created_at: number;
  terms_accepted: boolean;
  quota: HarnessQuota | null;
  /** Set once the provider refused the token on a turn: runs it pays for fail until replaced. */
  refused?: { error: string; at: number } | null;
}

export interface Runner {
  id: string;
  name: string;
  version: string;
  isolation: string;
  online: boolean;
  capabilities: Record<string, unknown>;
  last_seen_at: number;
  created_at: number;
  /** Set for a runner that lacks a security fix: what its owner runs on its machine. */
  update_command: string | null;
  /** The latest plan usage its CLI reported, per harness kind. */
  quota: Partial<Record<HarnessKind, HarnessQuota>>;
}

/** A member's plan usage as a CLI last reported it (`/v1/harness/quota`). */
export interface PlanUsage {
  kind: HarnessKind;
  title: string;
  source: "subscription" | "runner";
  name: string;
  quota: HarnessQuota;
}

export interface RunnerCreated {
  runner: Runner;
  token: string;
  install_command: string;
  connect_command: string;
}

async function send<T>(url: string, method: string, body?: unknown): Promise<T> {
  const res = await fetch(url, {
    method,
    headers: body === undefined ? undefined : { "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (!res.ok) throw new Error(await detailOf(res, "The request failed."));
  return (res.status === 204 ? undefined : await res.json()) as T;
}

export async function fetchHarnessOverview(): Promise<HarnessOverview | null> {
  const res = await fetch("/v1/harness");
  return res.ok ? ((await res.json()) as HarnessOverview) : null;
}

export const listSubscriptions = () => send<Subscription[]>("/v1/harness/subscriptions", "GET");
export const connectSubscription = (token: string, label: string, acceptTerms: boolean) =>
  send<Subscription>("/v1/harness/subscriptions", "POST", { provider: "anthropic", token, label, accept_terms: acceptTerms });
export const acceptSubscriptionTerms = (id: string) => send<Subscription>(`/v1/harness/subscriptions/${id}/accept-terms`, "POST");
export const disconnectSubscription = (id: string) => send<void>(`/v1/harness/subscriptions/${id}`, "DELETE");

export const listPlanUsage = () => send<PlanUsage[]>("/v1/harness/quota", "GET");

/** The member's stored plan usage, newest first, while `enabled`; reloaded when `refreshKey` changes. */
export function usePlanUsage(enabled = true, refreshKey: unknown = null): PlanUsage[] {
  const [usage, setUsage] = useState<PlanUsage[]>([]);
  useEffect(() => {
    if (!enabled) return;
    let current = true;
    listPlanUsage().then(
      (found) => current && setUsage(found),
      () => current && setUsage([]),
    );
    return () => {
      current = false;
    };
  }, [enabled, refreshKey]);
  return enabled ? usage : [];
}

/** The stored usage that fits a harness run: the runner's when it runs there, else the subscription's. */
export function planUsageFor(usage: PlanUsage[], kind: string, host?: string): PlanUsage | undefined {
  const mine = usage.filter((u) => u.kind === kind);
  const preferred = host === "runner" ? "runner" : "subscription";
  return mine.find((u) => u.source === preferred) ?? mine[0];
}

/** "as of 14:32 · 12 min ago": when the CLI last reported the plan's usage; "" when never. */
export function seenAgo(asOf: number | undefined, now: number = Date.now()): string {
  if (!asOf) return "";
  const older = now - asOf * 1000 > 86_400_000;
  const at = new Date(asOf * 1000).toLocaleString([], { weekday: older ? "short" : undefined, hour: "2-digit", minute: "2-digit" });
  return `as of ${at} · ${timeAgo(asOf * 1000, now)}`;
}

/** Each reported window of a plan, as "5 hours: 24% · resets Tue 14:00". */
export function planWindowLines(quota: HarnessQuota | null | undefined): string[] {
  return Object.entries(quota?.windows ?? {}).map(([name, window]) => `${WINDOW_LABELS[name] ?? name}: ${windowSummary(window) || "unknown"}`);
}

export const listRunners = () => send<Runner[]>("/v1/harness/runners", "GET");
export const createRunner = (name: string) => send<RunnerCreated>("/v1/harness/runners", "POST", { name });
export const removeRunner = (id: string) => send<void>(`/v1/harness/runners/${id}`, "DELETE");

export const HARNESS_TITLES: Record<HarnessKind, string> = { claude_code: "Claude Code", codex: "Codex" };

/** "36% · resets 14:00" for a quota window, or "" when unknown. */
export function windowSummary(window: QuotaWindow | undefined): string {
  if (!window || window.utilization === undefined) return "";
  const reset = window.resets_at ? ` · resets ${new Date(window.resets_at * 1000).toLocaleString([], { weekday: "short", hour: "2-digit", minute: "2-digit" })}` : "";
  return `${Math.round(window.utilization)}%${reset}`;
}

export const WINDOW_LABELS: Record<string, string> = {
  five_hour: "5 hours",
  seven_day: "7 days",
  primary: "Short window",
  secondary: "Weekly",
};

/** Where a harness runs: the editor's option (`label`) and the hover sentences' words (`phrase`). */
export const HARNESS_HOSTS: Record<HarnessHost, { label: string; phrase: string }> = {
  sandbox: { label: "The session's sandbox", phrase: "in the session's sandbox" },
  runner: { label: "The requester's runner (their machine)", phrase: "on the requester's own runner" },
  runner_then_sandbox: { label: "Their runner when it is online, else the sandbox", phrase: "on the requester's runner, or the sandbox when it is offline" },
};

/** Who pays for a harness turn, in the same two forms. */
export const HARNESS_AUTHS: Record<HarnessAuth, { label: string; phrase: string }> = {
  subscription: { label: "The requester's own subscription", phrase: "paid by the requester's own plan" },
  api_key: { label: "An API key", phrase: "paid with an API key" },
  subscription_then_api_key: { label: "Their subscription, then their own API key at its limit", phrase: "paid by the requester's own plan, then their API key at its limit" },
};

/** One sentence on what runs a harness session, where and who pays: the marks' hover text. */
export function harnessExplanation(kind: string, host?: string, auth?: string): string {
  const title = HARNESS_TITLES[kind as HarnessKind] ?? kind;
  const where = host ? HARNESS_HOSTS[host as HarnessHost]?.phrase ?? "" : "";
  const pays = auth ? HARNESS_AUTHS[auth as HarnessAuth]?.phrase ?? "" : "";
  const details = [where, pays].filter(Boolean).join(", ");
  return `${title} runs this session: the official ${title} program answers with its own tools${details ? `, ${details}` : ""}.`;
}

/**
 * The harnesses a session ran through (its metadata keeps a thread per harness and host), or
 * the one its agent runs now: newest knowledge first, each kind once.
 */
export function sessionHarnesses(metadata: unknown, agentHarness?: { kind: string } | null): string[] {
  const threads = metadata && typeof metadata === "object" ? (metadata as Record<string, unknown>).harness_threads : null;
  const used = threads && typeof threads === "object" ? Object.keys(threads).map((key) => key.split(":")[0]) : [];
  const kinds = [...(agentHarness?.kind ? [agentHarness.kind] : []), ...used];
  return kinds.filter((kind, index) => kind in HARNESS_TITLES && kinds.indexOf(kind) === index);
}
