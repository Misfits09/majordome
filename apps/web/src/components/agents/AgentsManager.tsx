"use client";

import { askToLeave } from "../../lib/useUnsavedGuard";
import React, { useCallback, useEffect, useState } from "react";
import { HarnessTag } from "../HarnessIcon";
import { tabKeyHandler } from "../../lib/tab-keys";
import { Bot, Users } from "lucide-react";
import { useShallow } from "zustand/react/shallow";
import { useMissionStore } from "../../lib/store";
import { hasCapability, useAccess } from "../../lib/access";
import { useTeams } from "../../lib/teams";
import { useOwnerFilter } from "../../lib/useOwnerFilter";
import { useDelete } from "../../lib/useDelete";
import { Badge } from "../ui/Badge";
import { ResourceBrowser } from "../settings/resources/ResourceBrowser";
import {
  canManageOwner,
  creatableOwners,
  defaultOwner,
  ownerFields,
  ownerKey,
} from "../../lib/ownership";
import type { AgentPersonaConfig, SubagentConfig } from "../../types/mission";
import { useMoveConfirmation } from "../settings/Owner";
import { AgentEditor } from "./AgentEditor";
import { blankDraft, fromAgent, fromSubagent, toAgent, toSubagent, type AgentDraft, type AgentKind } from "./draft";
import { useAgentRegistries } from "./useAgentRegistries";

async function detailOf(res: Response, fallback: string): Promise<string> {
  const body = await res.json().catch(() => ({}));
  return typeof body.detail === "string" ? body.detail : fallback;
}

/** Every agent the person may use, grouped by owner (theirs, each team's, the organization's)
 * and narrowed by the settings' owner filter; administrators also edit the subagent roles. */
export const AgentsManager: React.FC = () => {
  const access = useAccess();
  const { teams } = useTeams();
  const [owner] = useOwnerFilter();
  const [confirmMove, moveDialog] = useMoveConfirmation();
  const deletion = useDelete();
  const registries = useAgentRegistries(access.isAdmin);
  const showRoles = access.isAdmin && (owner === "all" || owner === "org");
  const { agents, agentsLoaded, setAgents, fetchAgents, draft, open } = useMissionStore(
    useShallow((s) => ({
      agents: s.availableAgents,
      agentsLoaded: s.agentsLoaded,
      setAgents: s.setAvailableAgents,
      fetchAgents: s.fetchAgents,
      draft: s.agentDraft,
      open: s.openAgentDraft,
    })),
  );
  const [kind, setKind] = useState<AgentKind>("agent");
  const [roles, setRoles] = useState<SubagentConfig[]>([]);
  const [loadFailed, setLoadFailed] = useState(false);
  const loadAgents = useCallback(async () => {
    setLoadFailed(false);
    setLoadFailed(!(await fetchAgents()));
  }, [fetchAgents]);

  const loadRoles = useCallback(async () => {
    const res = await fetch("/v1/subagents");
    if (res.ok) setRoles(await res.json());
  }, []);

  useEffect(() => {
    void loadAgents();
    return () => open(null);
  }, [loadAgents, open]);

  useEffect(() => {
    if (showRoles) void loadRoles();
    else setKind("agent");
  }, [loadRoles, showRoles]);

  const creatable = creatableOwners(access, teams, hasCapability(access, "create_personal_agents"));
  const startOwner = defaultOwner(owner, creatable);
  const listed: AgentDraft[] = kind === "subagent" ? roles.map(fromSubagent) : agents.map(fromAgent);

  const canEdit = (d: AgentDraft) =>
    access.canWrite && (d.kind === "subagent" ? access.isAdmin : d.built_in ? access.isAdmin : canManageOwner(access, teams, ownerKey(d)));

  const save = async (d: AgentDraft): Promise<string | null> => {
    if (d.kind === "subagent") {
      const res = await fetch(`/v1/subagents/${encodeURIComponent(d.id)}`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(toSubagent(d)),
      });
      if (!res.ok) return detailOf(res, "The role was not saved.");
      const stored = fromSubagent(await res.json());
      open(stored);
      await loadRoles();
      return null;
    }
    const copy = d.built_in && !access.isAdmin;
    const before = agents.find((a) => a.id === d.id);
    if (!copy && before && !before.built_in && !(await confirmMove(d.name, ownerKey(before), ownerKey(d), { kind: "agent", id: d.id }))) return null;
    const body: AgentPersonaConfig = copy
      ? { ...toAgent(d), id: `persona-${Date.now().toString(36)}`, name: `${d.name} (copy)`, built_in: false, scope: "user", team_id: null }
      : toAgent(d);
    const res = await fetch("/v1/agents", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    if (!res.ok) return detailOf(res, "The agent was not saved.");
    const stored: AgentPersonaConfig = await res.json();
    setAgents([...agents.filter((a) => a.id !== stored.id), stored]);
    open(fromAgent(stored));
    return null;
  };

  const duplicate = (d: AgentDraft) => {
    const target = d.kind === "agent" && startOwner ? ownerFields(startOwner) : { scope: d.scope, team_id: d.team_id };
    const copy = blankDraft(d.kind, target.scope, target.team_id);
    open({ ...d, id: copy.id, name: `${d.name} (copy)`, built_in: false, customized: false, scope: copy.scope, team_id: copy.team_id, user_id: null });
  };

  const reset = async (d: AgentDraft) => {
    const url = d.kind === "subagent" ? `/v1/subagents/${d.id}` : `/v1/agents/${d.id}`;
    const done = await deletion.remove({
      title: `Reset ${d.name} to how it ships?`,
      message: "Your changes to it are discarded.",
      confirmLabel: "Reset",
      url,
    });
    if (!done) return;
    if (d.kind === "subagent") await loadRoles();
    else await fetchAgents();
    open(null);
  };

  /** Runs `leave` once the person agrees to lose what the editor holds unsaved. */
  const unlessUnsaved = (leave: () => void) => void askToLeave().then((agreed) => agreed && leave());

  const create = () => {
    if (kind === "subagent") {
      open(blankDraft(kind, "org"));
      return;
    }
    if (!startOwner) return;
    const target = ownerFields(startOwner);
    open(blankDraft(kind, target.scope, target.team_id));
  };

  const showKind = (next: "agent" | "subagent") =>
    unlessUnsaved(() => {
      setKind(next);
      open(null);
    });

  const tabs = showRoles ? (
    <div role="tablist" aria-label="What to list" className="flex gap-1">
      {(["agent", "subagent"] as const).map((k) => (
        <button
          key={k}
          type="button"
          role="tab"
          id={`agents-tab-${k}`}
          aria-selected={kind === k}
          tabIndex={kind === k ? 0 : -1}
          data-testid={`agents-tab-${k}`}
          onClick={() => showKind(k)}
          onKeyDown={tabKeyHandler<"agent" | "subagent">(["agent", "subagent"], kind, showKind, (next) => `agents-tab-${next}`)}
          className={`flex items-center gap-1 rounded-lg px-2.5 py-1 text-xs ${kind === k ? "bg-surface-elevated font-semibold text-foreground" : "text-neutral-500"}`}
        >
          {k === "agent" ? <Bot className="h-3.5 w-3.5" aria-hidden="true" /> : <Users className="h-3.5 w-3.5" aria-hidden="true" />}
          {k === "agent" ? "Agents" : "Subagent roles"}
        </button>
      ))}
    </div>
  ) : undefined;

  return (
    <>
      <ResourceBrowser<AgentDraft>
        noun={kind === "subagent" ? { one: "role", many: "subagent roles" } : { one: "agent", many: "agents" }}
        items={listed}
        idOf={(item) => item.id}
        rowOf={(item) => ({
          title: item.name,
          subtitle: item.description || item.role_title,
          enabled: item.enabled,
          badges: (
            <>
              {"harness" in item && item.harness && <HarnessTag spec={item.harness} className="text-[10px] text-neutral-500" />}
              {item.built_in && <Badge tone="neutral" shape="tag">Built-in</Badge>}
            </>
          ),
        })}
        searchTextOf={(item) => item.role_title ?? ""}
        selectedId={draft?.id ?? null}
        onSelect={(item) => item.id !== draft?.id && unlessUnsaved(() => open(item))}
        testIdPrefix="agent"
        status={kind === "subagent" || agentsLoaded ? undefined : loadFailed ? "failed" : "loading"}
        onRetry={() => void loadAgents()}
        grouped={kind === "agent"}
        toolbar={tabs}
        create={{
          label: kind === "subagent" ? "New role" : "New agent",
          onClick: () => unlessUnsaved(create),
          disabled: kind === "subagent" ? !access.isAdmin : !startOwner,
        }}
        detail={
          <AgentEditor
            canEdit={draft ? canEdit(draft) : false}
            isAdmin={access.isAdmin}
            stored={!!draft && listed.some((item) => item.id === draft.id)}
            registries={registries}
            onSave={save}
            onDuplicate={duplicate}
            onReset={reset}
          />
        }
      />
      {moveDialog}
      {deletion.ui}
    </>
  );
};
