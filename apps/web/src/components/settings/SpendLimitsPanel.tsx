"use client";

import React, { useCallback, useState } from "react";
import { AlertCircle, Plus, Trash2 } from "lucide-react";
import { Field, Input, Select } from "../ui/Field";
import { hasCapability, useAccess } from "../../lib/access";
import { useTeams } from "../../lib/teams";
import { CHECKBOX_CLASS } from "../ui/checkbox";
import { useDelete } from "../../lib/useDelete";
import { LoadError } from "../ui/LoadError";
import { getJson, useLoad } from "../../lib/useLoad";

export interface SpendLimit {
  id: string;
  subject_kind: string;
  subject_id: string | null;
  member_id: string | null;
  period: string;
  amount_usd: number;
  mode: string;
  warn_at_percent: number;
  is_ceiling: boolean;
  label: string;
  spent_usd: number | null;
  resets_at: number | null;
  /** The team that set the limit; null: the organization. */
  team_id?: string | null;
}

interface Named {
  id: string;
  name: string;
  scope?: string;
  team_id?: string | null;
}

const SUBJECTS: { value: string; label: string }[] = [
  { value: "org", label: "The organization" },
  { value: "team", label: "A team" },
  { value: "member", label: "Each member" },
  { value: "agent", label: "An agent" },
  { value: "agent_member", label: "An agent, for each member" },
  { value: "slack_workspace", label: "A Slack workspace" },
];
const PERIODS: { value: string; label: string }[] = [
  { value: "day", label: "Per day" },
  { value: "week", label: "Per week" },
  { value: "month", label: "Per month" },
  { value: "rolling_24h", label: "Rolling 24 hours" },
  { value: "rolling_7d", label: "Rolling 7 days" },
  { value: "session", label: "Per session" },
  { value: "turn", label: "Per turn" },
];

const NOTHING: { limits: SpendLimit[]; agents: Named[] } = { limits: [], agents: [] };

function used(limit: SpendLimit): string {
  if (limit.spent_usd === null) return "per subject";
  const percent = limit.amount_usd > 0 ? Math.round((limit.spent_usd / limit.amount_usd) * 100) : 0;
  return `$${limit.spent_usd.toFixed(2)} (${percent}%)`;
}

// What a team may limit: itself, or one of its agents.
const TEAM_SUBJECTS: { value: string; label: string }[] = [
  { value: "team", label: "The team" },
  { value: "agent", label: "One of its agents" },
  { value: "agent_member", label: "One of its agents, for each member" },
];

/**
 * Spend limits: subject, period, amount, mode and what is used. The organization's (no
 * ``team``), or those that count a team (``team``): the organization's are read-only there, the
 * team's own are changed by the team's administrators.
 */
export const SpendLimitsPanel: React.FC<{ team?: { id: string; name: string } }> = ({ team }) => {
  const access = useAccess();
  const deletion = useDelete();
  const { teams } = useTeams();
  const managesTeam = !!team && access.canWrite && teams.some((t) => t.id === team.id && t.can_manage);
  const canManage = team ? managesTeam : hasCapability(access, "manage_spend_limits");
  const base = team ? `/v1/teams/${encodeURIComponent(team.id)}/spend-limits` : "/v1/admin/spend-limits";
  const subjects = team ? TEAM_SUBJECTS : SUBJECTS;
  const [subject, setSubject] = useState(team ? "team" : "org");
  const [subjectId, setSubjectId] = useState("");
  const [period, setPeriod] = useState("month");
  const [amount, setAmount] = useState("100");
  const [mode, setMode] = useState("block");
  const [ceiling, setCeiling] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const read = useCallback(async () => {
    const limits = await getJson<SpendLimit[]>(base);
    const all = await getJson<Named[]>("/v1/agents");
    const agents = all.filter((a) => !team || (a.scope === "team" && a.team_id === team.id)).map((a) => ({ id: a.id, name: a.name }));
    return { limits, agents };
  }, [base, team]);
  const { data, error: loadError, reload: load } = useLoad(read);
  const { limits, agents } = data ?? NOTHING;

  const agentName = (id: string | null) => agents.find((a) => a.id === id)?.name ?? id ?? "";
  const teamName = (id: string | null) => teams.find((t) => t.id === id)?.name ?? id ?? "";
  const subjectName = (limit: SpendLimit) =>
    limit.subject_kind === "team" ? teamName(limit.subject_id) : limit.subject_kind.startsWith("agent") ? agentName(limit.subject_id) : limit.subject_id;
  // In a team's view, the organization's limits on the team are shown but not changed.
  const editable = (limit: SpendLimit) => canManage && (!team || limit.team_id === team.id);

  const create = async (event: React.FormEvent) => {
    event.preventDefault();
    setError(null);
    const needsSubject = ["team", "agent", "agent_member", "slack_workspace"].includes(subject);
    const res = await fetch(base, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        subject_kind: subject,
        subject_id: team && subject === "team" ? team.id : needsSubject ? subjectId : null,
        period,
        amount_usd: Number(amount),
        mode,
        is_ceiling: !team && ceiling && (subject === "member" || subject === "agent_member"),
      }),
    });
    if (!res.ok) {
      const body = await res.json().catch(() => ({}));
      const detail = Array.isArray(body.detail) ? body.detail.map((d: { msg: string }) => d.msg).join("; ") : body.detail;
      setError(typeof detail === "string" ? detail : "The limit was not saved.");
      return;
    }
    await load();
  };

  const remove = async (limit: SpendLimit) => {
    const done = await deletion.remove({
      title: `Delete the limit “${limit.label}”?`,
      message: "That spend is no longer capped by it.",
      url: `${base}/${limit.id}`,
    });
    if (done) await load();
  };

  const toggleMode = async (limit: SpendLimit) => {
    await fetch(`${base}/${limit.id}`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ mode: limit.mode === "block" ? "warn" : "block" }),
    });
    await load();
  };

  return (
    <section className="space-y-4" data-testid={team ? `spend-limits-panel-team-${team.id}` : "spend-limits-panel"}>
      <div>
        <h2 className="font-display text-base font-semibold text-foreground">{team ? `Team spend limits · ${team.name}` : "Spend limits"}</h2>
        <p className="mt-1 text-xs text-neutral-600 dark:text-neutral-400">
          {team
            ? "The limits that count this team: what its agents spend. The organization's apply too and are changed by its administrators."
            : "A block limit refuses the model call that would cross it, before anything is bought; a warn limit tells the member. Calls on a member's own key count against no limit."}
        </p>
      </div>
      {error && (
        <p role="alert" className="flex items-center gap-2 text-xs text-rose-500">
          <AlertCircle className="h-4 w-4" aria-hidden="true" /> {error}
        </p>
      )}
      {deletion.ui}
      <LoadError what="the spend limits" error={loadError} onRetry={() => void load()} />
      <div className="overflow-x-auto rounded-xl border border-surface-border bg-surface-card">
        <table className="w-full text-xs">
          <thead className="text-[11px] text-muted-foreground">
            <tr>
              <th className="px-4 py-2 text-left">Subject</th>
              <th className="px-4 py-2 text-left">Period</th>
              <th className="px-4 py-2 text-right">Amount</th>
              <th className="px-4 py-2 text-left">Mode</th>
              <th className="px-4 py-2 text-right">Used</th>
              <th className="px-4 py-2" aria-label="Actions" />
            </tr>
          </thead>
          <tbody>
            {limits.length === 0 && (
              <tr>
                <td colSpan={6} className="px-4 py-4 text-center text-neutral-500">
                  {data !== null ? "No limits: spend is not capped." : loadError ? "Not known." : "Loading limits…"}
                </td>
              </tr>
            )}
            {limits.map((limit) => (
              <tr key={limit.id} className="border-t border-surface-border/60" data-testid={`spend-limit-${limit.id}`}>
                <td className="px-4 py-2 text-foreground">
                  {SUBJECTS.find((s) => s.value === limit.subject_kind)?.label ?? limit.subject_kind}
                  {limit.subject_id && <span className="text-neutral-500"> · {subjectName(limit)}</span>}
                  {limit.is_ceiling && <span className="ml-1 text-[11px] text-neutral-500">(ceiling)</span>}
                  {team && !limit.team_id && (
                    <span data-testid="spend-limit-org-note" className="ml-1 text-[11px] text-neutral-600 dark:text-neutral-400">
                      Set by the organization
                    </span>
                  )}
                  {!team && limit.team_id && (
                    <span className="ml-1 text-[11px] text-neutral-600 dark:text-neutral-400">Set by the team {teamName(limit.team_id)}</span>
                  )}
                </td>
                <td className="px-4 py-2">{PERIODS.find((p) => p.value === limit.period)?.label ?? limit.period}</td>
                <td className="px-4 py-2 text-right font-mono">${limit.amount_usd.toFixed(2)}</td>
                <td className="px-4 py-2">
                  <button
                    type="button"
                    disabled={!editable(limit)}
                    onClick={() => void toggleMode(limit)}
                    className="rounded border border-surface-border px-1.5 py-0.5 text-[11px] capitalize disabled:opacity-60"
                  >
                    {limit.mode}
                  </button>
                </td>
                <td className="px-4 py-2 text-right text-neutral-500">{used(limit)}</td>
                <td className="px-4 py-2 text-right">
                  {editable(limit) && (
                    <button
                      type="button"
                      onClick={() => void remove(limit)}
                      aria-label={`Delete the limit ${limit.label}`}
                      className="p-1 text-neutral-500 hover:text-rose-500"
                    >
                      <Trash2 className="h-3.5 w-3.5" aria-hidden="true" />
                    </button>
                  )}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {canManage && (
        <form
          onSubmit={create}
          className="grid gap-3 rounded-xl border border-surface-border bg-surface-card p-4 sm:grid-cols-3"
          data-testid="spend-limit-form"
        >
          <Field label="Subject">
            {(control) => (
              <Select
                {...control}
                value={subject}
                data-testid="spend-limit-subject"
                onChange={(e) => {
                  setSubject(e.target.value);
                  setSubjectId("");
                }}
              >
                {subjects.map((s) => (
                  <option key={s.value} value={s.value}>
                    {s.label}
                  </option>
                ))}
              </Select>
            )}
          </Field>
          {(subject === "agent" || subject === "agent_member") && (
            <Field label="Agent">
              {(control) => (
                <Select {...control} value={subjectId} data-testid="spend-limit-agent" onChange={(e) => setSubjectId(e.target.value)}>
                  <option value="">Choose an agent</option>
                  {agents.map((a) => (
                    <option key={a.id} value={a.id}>
                      {a.name}
                    </option>
                  ))}
                </Select>
              )}
            </Field>
          )}
          {subject === "team" && !team && (
            <Field label="Team">
              {(control) => (
                <Select {...control} value={subjectId} data-testid="spend-limit-team" onChange={(e) => setSubjectId(e.target.value)}>
                  <option value="">Choose a team</option>
                  {teams.map((t) => (
                    <option key={t.id} value={t.id}>
                      {t.name}
                    </option>
                  ))}
                </Select>
              )}
            </Field>
          )}
          {subject === "slack_workspace" && (
            <Field label="Slack team id">
              {(control) => <Input {...control} value={subjectId} onChange={(e) => setSubjectId(e.target.value)} />}
            </Field>
          )}
          <Field label="Period">
            {(control) => (
              <Select {...control} value={period} data-testid="spend-limit-period" onChange={(e) => setPeriod(e.target.value)}>
                {PERIODS.map((p) => (
                  <option key={p.value} value={p.value}>
                    {p.label}
                  </option>
                ))}
              </Select>
            )}
          </Field>
          <Field label="Amount (USD)">
            {(control) => (
              <Input
                {...control}
                type="number"
                min={0.01}
                step="0.01"
                value={amount}
                data-testid="spend-limit-amount"
                onChange={(e) => setAmount(e.target.value)}
              />
            )}
          </Field>
          <Field label="Mode">
            {(control) => (
              <Select {...control} value={mode} onChange={(e) => setMode(e.target.value)}>
                <option value="block">Block</option>
                <option value="warn">Warn</option>
              </Select>
            )}
          </Field>
          {!team && (subject === "member" || subject === "agent_member") && (
            <label className="flex items-center gap-2 text-xs text-foreground">
              <input type="checkbox" checked={ceiling} onChange={(e) => setCeiling(e.target.checked)} className={CHECKBOX_CLASS} />
              A ceiling: a limit for one member may only be lower
            </label>
          )}
          <div className="sm:col-span-3">
            <button
              type="submit"
              data-testid="spend-limit-save"
              className="inline-flex items-center gap-1.5 rounded-lg bg-brand px-4 py-2 text-xs font-semibold text-white hover:bg-brand-hover"
            >
              <Plus className="h-3.5 w-3.5" aria-hidden="true" /> Add limit
            </button>
          </div>
        </form>
      )}
    </section>
  );
};
