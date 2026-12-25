"use client";

import React from "react";
import { Eye, Hammer } from "lucide-react";
import { Field, Select } from "../../ui/Field";
import { CHECKBOX_CLASS } from "../../ui/checkbox";
import { SUPERVISION_OPTIONS } from "../../../lib/supervision";
import { MODEL_TIERS, gatesMerge, reviewsWholeChange, type MissionBody } from "../../../lib/missions";
import { useCallerServers } from "../callerServers";
import { Tile, TileGroup } from "./Tile";

export interface Named {
  id: string;
  name: string;
  scope?: string;
  team_id?: string | null;
}

/** The MCP servers each run gets its caller's credentials for. */
const CallerServers: React.FC<{ draft: MissionBody; patch: (changes: Partial<MissionBody>) => void }> = ({ draft, patch }) => {
  const servers = useCallerServers();
  const chosen = draft.caller_servers;
  // A server deleted, or no longer the caller's to sign in to, stays listed so it can be removed.
  const gone = chosen.filter((c) => !servers.some((s) => s.id === c.server_id)).map((c) => ({ id: c.server_id, name: c.server_id, caller_values: [] }));
  if (servers.length + gone.length === 0) return null;
  return (
    <fieldset className="space-y-2" data-testid="mission-caller-servers">
      <legend className="text-xs font-medium text-neutral-600 dark:text-neutral-300">MCP servers used with the caller&apos;s credentials</legend>
      {[...servers, ...gone].map((server) => {
        const entry = chosen.find((c) => c.server_id === server.id);
        return (
          <div key={server.id} className="flex flex-wrap items-center gap-x-4 gap-y-1 text-sm text-foreground">
            <label className="flex items-center gap-2">
              <input
                type="checkbox"
                data-testid={`mission-caller-server-${server.id}`}
                checked={!!entry}
                onChange={(e) =>
                  patch({
                    caller_servers: e.target.checked
                      ? [...chosen, { server_id: server.id, required: true }]
                      : chosen.filter((c) => c.server_id !== server.id),
                  })
                }
                className={CHECKBOX_CLASS}
              />
              {server.name}
              <span className="text-xs text-neutral-600 dark:text-neutral-400">{server.caller_values?.join(", ")}</span>
            </label>
            {entry && (
              <label className="flex items-center gap-1.5 text-xs">
                <input
                  type="checkbox"
                  data-testid={`mission-caller-server-required-${server.id}`}
                  checked={entry.required}
                  onChange={(e) =>
                    patch({ caller_servers: chosen.map((c) => (c.server_id === server.id ? { ...c, required: e.target.checked } : c)) })
                  }
                  className={CHECKBOX_CLASS}
                />
                Refuse a run without them
              </label>
            )}
          </div>
        );
      })}
    </fieldset>
  );
};

/** Who runs the mission and how: the agent, work or review, and (Advanced) its limits. */
export const AgentStep: React.FC<{
  draft: MissionBody;
  agents: Named[];
  sandboxes: Named[];
  advanced: boolean;
  patch: (changes: Partial<MissionBody>) => void;
}> = ({ draft, agents, sandboxes, advanced, patch }) => (
  <div className="space-y-4">
    <Field label="Agent">
      {(control) => (
        <Select {...control} data-testid="mission-agent" className="max-w-md" value={draft.agent_id} onChange={(e) => patch({ agent_id: e.target.value })}>
          <option value="">{draft.mode === "review" ? "The reviewer" : "The default agent"}</option>
          {agents.map((agent) => (
            <option key={agent.id} value={agent.id}>
              {agent.name}
            </option>
          ))}
        </Select>
      )}
    </Field>
    <TileGroup label="What the agent does">
      <Tile
        icon={Hammer}
        label="Do the work"
        hint="Changes code and opens a pull request when it needs one."
        selected={draft.mode === "work"}
        testId="mission-mode-work"
        onClick={() => patch({ mode: "work", full_review: false })}
      />
      <Tile
        icon={Eye}
        label="Review the pull request"
        hint="Posts one review on the pull request; changes no code."
        selected={draft.mode === "review"}
        testId="mission-mode-review"
        onClick={() => patch({ mode: "review" })}
      />
    </TileGroup>
    <label className="flex items-center gap-2 text-sm text-foreground">
      <input
        type="checkbox"
        checked={draft.auto_fix}
        onChange={(e) => patch({ auto_fix: e.target.checked })}
        className={CHECKBOX_CLASS}
      />
      Follow up its pull request (failed checks, review comments)
    </label>
    {draft.mode === "review" && (
      <label className="flex items-center gap-2 text-sm text-foreground">
        <input
          type="checkbox"
          data-testid="mission-full-review"
          checked={reviewsWholeChange(draft)}
          disabled={gatesMerge(draft)}
          onChange={(e) => patch({ full_review: e.target.checked })}
          className={CHECKBOX_CLASS}
        />
        Review the whole pull request at every push (not only the new commits){gatesMerge(draft) && ": always, for a required check"}
      </label>
    )}
    <CallerServers draft={draft} patch={patch} />
    {advanced && (
      <div className="grid gap-4 sm:grid-cols-3" data-testid="mission-agent-advanced">
        <Field label="Supervision">
          {(control) => (
            <Select {...control} value={draft.permission_mode} onChange={(e) => patch({ permission_mode: e.target.value })}>
              <option value="">Organization default</option>
              {SUPERVISION_OPTIONS.map((o) => (
                <option key={o.value} value={o.value}>
                  {o.label}
                </option>
              ))}
            </Select>
          )}
        </Field>
        <Field label="Model">
          {(control) => (
            <Select {...control} value={draft.model_tier} onChange={(e) => patch({ model_tier: e.target.value })}>
              {MODEL_TIERS.map((tier) => (
                <option key={tier.value} value={tier.value}>
                  {tier.label}
                </option>
              ))}
            </Select>
          )}
        </Field>
        <Field label="Sandbox type">
          {(control) => (
            <Select {...control} value={draft.sandbox_type} onChange={(e) => patch({ sandbox_type: e.target.value })}>
              <option value="">The agent&apos;s, else the default</option>
              {sandboxes.map((box) => (
                <option key={box.id} value={box.id}>
                  {box.name}
                </option>
              ))}
            </Select>
          )}
        </Field>
        <Field label="Sandbox network">
          {(control) => (
            <Select {...control} data-testid="mission-network" value={draft.network_access} onChange={(e) => patch({ network_access: e.target.value === "trusted" ? "trusted" : "" })}>
              <option value="">The organization&apos;s choice</option>
              <option value="trusted">Package registries and forges only</option>
            </Select>
          )}
        </Field>
      </div>
    )}
  </div>
);
