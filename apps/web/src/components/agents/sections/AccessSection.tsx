"use client";

import React, { useCallback, useState } from "react";
import { Field, Select } from "../../ui/Field";
import { CHECKBOX_CLASS } from "../../ui/checkbox";
import { useFormLoad } from "../../../lib/useFormLoad";
import { useTeams } from "../../../lib/teams";
import type { SectionProps } from "./types";

interface Grant {
  principal_kind: "everyone" | "member" | "role" | "team" | "guests";
  principal_id: string;
}

type Mode = "everyone" | "only" | "team";

/** Who may use a shared agent, saved on its own, at once. An organization agent: everyone (the
 * default), or only some people, roles and teams. A team's agent: its team (the default), and
 * also everyone, or also some people, roles and teams. Either: whether guests (Slack users who
 * have not paired, guest tokens) may. */
export const AccessSection: React.FC<SectionProps> = ({ draft, isAdmin, canEdit }) => {
  const teamAgent = draft.scope === "team";
  const { teams } = useTeams();
  const [teamIds, setTeamIds] = useState<string[]>([]);
  const [grants, setGrants] = useState<Grant[]>([]);
  const [mode, setMode] = useState<Mode>("everyone");
  const [guests, setGuests] = useState(false);
  const [people, setPeople] = useState("");
  const [roles, setRoles] = useState<string[]>([]);
  const [status, setStatus] = useState<string | null>(null);

  const fetchGrants = useCallback(async () => {
    const res = await fetch(`/v1/agents/${encodeURIComponent(draft.id)}/access`);
    return res.ok ? ((await res.json()) as { grants: Grant[] }) : null;
  }, [draft.id]);

  const { loaded, reload, guard } = useFormLoad(fetchGrants, (body) => {
    const list = body.grants ?? [];
    setGrants(list);
    const named = list.filter((g) => g.principal_kind === "member" || g.principal_kind === "role" || g.principal_kind === "team");
    const everyone = list.some((g) => g.principal_kind === "everyone");
    if (teamAgent) setMode(everyone ? "everyone" : named.length > 0 ? "only" : "team");
    else setMode(list.length === 0 || everyone || named.length === 0 ? "everyone" : "only");
    setGuests(list.some((g) => g.principal_kind === "guests"));
    setPeople(list.filter((g) => g.principal_kind === "member").map((g) => g.principal_id).join("\n"));
    setRoles(list.filter((g) => g.principal_kind === "role").map((g) => g.principal_id));
    setTeamIds(list.filter((g) => g.principal_kind === "team").map((g) => g.principal_id));
  });

  const save = async () => {
    const next: Grant[] = [];
    // An organization agent without grants is every member's; a team's stays its team's.
    if (mode === "everyone" && (guests || teamAgent)) next.push({ principal_kind: "everyone", principal_id: "" });
    if (mode === "only") {
      people
        .split(/[\n,]/)
        .map((p) => p.trim())
        .filter(Boolean)
        .forEach((id) => next.push({ principal_kind: "member", principal_id: id }));
      roles.forEach((role) => next.push({ principal_kind: "role", principal_id: role }));
      teamIds.forEach((team) => next.push({ principal_kind: "team", principal_id: team }));
    }
    if (guests) next.push({ principal_kind: "guests", principal_id: "" });
    const res = await fetch(`/v1/agents/${encodeURIComponent(draft.id)}/access`, {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ grants: next }),
    });
    const body = await res.json().catch(() => ({}));
    setStatus(res.ok ? "Access saved." : typeof body.detail === "string" ? body.detail : "Access was not saved.");
    if (res.ok) await reload();
  };

  if (teamAgent ? !canEdit : !isAdmin)
    return (
      <p className="text-xs text-neutral-500">
        {teamAgent ? "The team's administrators decide who besides the team may use this agent." : "Administrators decide who may use this agent."}
      </p>
    );

  return (
    <fieldset disabled={!loaded} {...guard} className="space-y-4" data-testid="agent-access">
      <fieldset className="space-y-2">
        <legend className="text-xs font-semibold text-foreground">Who may use it</legend>
        {teamAgent && (
          <label className="flex items-center gap-2 text-xs">
            <input type="radio" name="access-mode" data-testid="agent-access-team" checked={mode === "team"} onChange={() => setMode("team")} />
            The team&apos;s members (default)
          </label>
        )}
        <label className="flex items-center gap-2 text-xs">
          <input type="radio" name="access-mode" checked={mode === "everyone"} onChange={() => setMode("everyone")} />
          {teamAgent ? "Every member of the organization" : "Every member (default)"}
        </label>
        <label className="flex items-center gap-2 text-xs">
          <input type="radio" name="access-mode" data-testid="agent-access-only" checked={mode === "only"} onChange={() => setMode("only")} />
          {teamAgent ? "The team and these people, roles and teams" : "Only these people, roles and teams (administrators always may)"}
        </label>
      </fieldset>
      {mode === "only" && (
        <div className="grid gap-3 sm:grid-cols-2">
          <Field label="People (member ids, one per line)">
            {(control) => (
              <textarea
                {...control}
                rows={3}
                value={people}
                data-testid="agent-access-people"
                onChange={(e) => setPeople(e.target.value)}
                className="w-full rounded-lg border border-border bg-surface-subnav px-3 py-2 text-xs"
              />
            )}
          </Field>
          <Field label="Roles">
            {(control) => (
              <Select
                {...control}
                multiple
                value={roles}
                onChange={(e) => setRoles(Array.from(e.target.selectedOptions).map((o) => o.value))}
              >
                <option value="member">member</option>
                <option value="viewer">viewer</option>
              </Select>
            )}
          </Field>
          {teams.length > 0 && (
            <Field label="Teams">
              {(control) => (
                <Select
                  {...control}
                  multiple
                  data-testid="agent-access-teams"
                  value={teamIds}
                  onChange={(e) => setTeamIds(Array.from(e.target.selectedOptions).map((o) => o.value))}
                >
                  {teams.map((team) => (
                    <option key={team.id} value={team.id}>
                      {team.name}
                    </option>
                  ))}
                </Select>
              )}
            </Field>
          )}
        </div>
      )}
      <label className="flex items-center gap-2 text-xs text-foreground">
        <input
          type="checkbox"
          data-testid="agent-access-guests"
          checked={guests}
          onChange={(e) => setGuests(e.target.checked)}
          className={CHECKBOX_CLASS}
        />
        Guests too (Slack users who have not paired, guest API tokens)
      </label>
      <div className="flex items-center gap-3">
        <button
          type="button"
          onClick={() => void save()}
          data-testid="agent-access-save"
          className="rounded-lg bg-brand px-3 py-2 text-xs font-semibold text-white hover:bg-brand-hover"
        >
          Save access
        </button>
        {status && (
          <span role="status" className="text-xs text-neutral-500">
            {status}
          </span>
        )}
        <span className="text-[12px] text-neutral-500">{grants.length === 0 ? (teamAgent ? "No grants: the team only." : "No grants: every member.") : `${grants.length} grant(s).`}</span>
      </div>
    </fieldset>
  );
};
