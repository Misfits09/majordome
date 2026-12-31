"use client";

import React, { useCallback, useState } from "react";
import { KeyRound, Plus, Trash2 } from "lucide-react";
import { sendJson } from "../../lib/external-sources";
import { useTeams } from "../../lib/teams";
import { useDelete } from "../../lib/useDelete";
import { getJson, useLoad } from "../../lib/useLoad";
import { CopyBlock } from "../missions/SecretDialog";
import { Button } from "../ui/Button";
import { Field, Input, Select } from "../ui/Field";
import { LoadError } from "../ui/LoadError";
import { Modal } from "../ui/Modal";

export const IDENTITY_PROVIDER = "/v1/admin/identity-provider";

interface GroupMapping {
  id: string;
  group: string;
  role: string | null;
  team_id: string | null;
  team_name: string | null;
  team_role: string | null;
}

interface ScimToken {
  id: string;
  name: string;
  created_at: number;
  last_used_at: number | null;
}

export interface IdentityProvider {
  acts_as_owner: boolean;
  openid_connect: boolean;
  groups_claim: string;
  mappings: GroupMapping[];
  groups_seen: string[];
  scim_url: string;
  scim_tokens: ScimToken[];
  provisioned: { active: number; deactivated: number; waiting: number };
}

const ROLES = { admin: "Admin", member: "Member", viewer: "Viewer", owner: "Owner" } as const;
const CARD = "rounded-xl border border-surface-border bg-surface-card";
const QUIET = "text-neutral-600 dark:text-neutral-400";

function gives({ role, team_name, team_role }: GroupMapping): string {
  if (role) return `${ROLES[role as keyof typeof ROLES] ?? role} of the organization`;
  return `${team_role === "admin" ? "Admin" : "Member"} of the team ${team_name}`;
}

const textOf = (err: unknown): string => (err instanceof Error ? err.message : "The request failed.");
const day = (seconds: number): string => new Date(seconds * 1000).toLocaleDateString();

/** What the groups of the identity provider give, and the tokens it provisions people with. */
export function IdentityProviderPanel() {
  const { data, error, reload } = useLoad(useCallback(() => getJson<IdentityProvider>(IDENTITY_PROVIDER), []));
  return (
    <div className="space-y-10">
      <LoadError what="the identity provider" error={error} onRetry={() => void reload()} />
      {data && (
        <>
          <GroupMappings provider={data} onChange={reload} />
          <Provisioning provider={data} onChange={reload} />
        </>
      )}
    </div>
  );
}

function GroupMappings({ provider, onChange }: { provider: IdentityProvider; onChange: () => Promise<void> }) {
  const { teams } = useTeams();
  const deletion = useDelete();
  const [group, setGroup] = useState("");
  // A role, or `team:<id>`.
  const [target, setTarget] = useState("member");
  const [teamRole, setTeamRole] = useState("member");
  const [status, setStatus] = useState<{ text: string; failed: boolean } | null>(null);
  const teamId = target.startsWith("team:") ? target.slice(5) : null;

  const save = async (event: React.FormEvent) => {
    event.preventDefault();
    try {
      const saved = await sendJson<{ changed: number }>(
        `${IDENTITY_PROVIDER}/group-mappings`,
        "PUT",
        teamId ? { group, team_id: teamId, team_role: teamRole } : { group, role: target },
      );
      const people = saved.changed === 1 ? "1 person" : `${saved.changed} people`;
      setStatus({ text: `Saved. It changed the role or teams of ${people}.`, failed: false });
      setGroup("");
      await onChange();
    } catch (err) {
      setStatus({ text: textOf(err), failed: true });
    }
  };

  const remove = async (mapping: GroupMapping) => {
    setStatus(null);
    const done = await deletion.remove({
      title: `Stop giving this to ${mapping.group}?`,
      message: `People who follow their groups lose "${gives(mapping)}" at once, unless another group gives it.`,
      confirmLabel: "Remove",
      url: `${IDENTITY_PROVIDER}/group-mappings/${mapping.id}`,
    });
    if (done) await onChange();
  };

  return (
    <section className="space-y-3" data-testid="group-mappings">
      <h2 className="font-display text-base font-semibold text-foreground">What groups give</h2>
      <p className={`text-xs ${QUIET}`}>
        Groups are read from the <code>{provider.groups_claim}</code> claim at each sign-in, and from those pushed below. They apply to people who join
        from now on. Members who were here before keep their role and teams until you let their groups decide, on the Members tab.
      </p>
      {!provider.openid_connect && <p className={`text-xs ${QUIET}`}>Sign-in through OpenID Connect is not set up: only pushed groups count.</p>}
      <form onSubmit={(event) => void save(event)} className={`grid gap-3 p-4 sm:grid-cols-[1fr_1fr_9rem_auto] sm:items-end ${CARD}`}>
        <Field label="Group">
          {(control) => (
            <>
              <Input {...control} required maxLength={255} list="groups-seen" autoComplete="off" value={group} onChange={(e) => setGroup(e.target.value)} />
              <datalist id="groups-seen">
                {provider.groups_seen.map((name) => (
                  <option key={name} value={name} />
                ))}
              </datalist>
            </>
          )}
        </Field>
        <Field label="Gives">
          {(control) => (
            <Select {...control} value={target} onChange={(e) => setTarget(e.target.value)}>
              <optgroup label="Role in the organization">
                {Object.entries(ROLES)
                  .filter(([role]) => role !== "owner" || provider.acts_as_owner)
                  .map(([role, label]) => (
                    <option key={role} value={role}>
                      {label}
                    </option>
                  ))}
              </optgroup>
              {teams.length > 0 && (
                <optgroup label="Team">
                  {teams.map((team) => (
                    <option key={team.id} value={`team:${team.id}`}>
                      {team.name}
                    </option>
                  ))}
                </optgroup>
              )}
            </Select>
          )}
        </Field>
        <Field label="Role in the team">
          {(control) => (
            <Select {...control} disabled={!teamId} value={teamRole} onChange={(e) => setTeamRole(e.target.value)}>
              <option value="member">Member</option>
              <option value="admin">Team admin</option>
            </Select>
          )}
        </Field>
        <Button type="submit" variant="primary">
          <Plus className="h-3.5 w-3.5" aria-hidden="true" /> Save
        </Button>
      </form>
      {status && (
        <p role={status.failed ? "alert" : "status"} className={`text-xs ${status.failed ? "text-rose-600 dark:text-rose-400" : QUIET}`}>
          {status.text}
        </p>
      )}
      {deletion.ui}
      {provider.mappings.length === 0 ? (
        <p className={`text-xs ${QUIET}`}>No group gives anything yet.</p>
      ) : (
        <ul className={`divide-y divide-surface-border text-xs ${CARD}`}>
          {provider.mappings.map((mapping) => (
            <li key={mapping.id} className="flex items-center justify-between gap-2 px-4 py-2">
              <div className="min-w-0">
                <p className="break-all text-foreground">{mapping.group}</p>
                <p className={QUIET}>{gives(mapping)}</p>
              </div>
              <Button size="sm" variant="ghost" aria-label={`Remove: ${mapping.group}, ${gives(mapping)}`} onClick={() => void remove(mapping)}>
                <Trash2 className="h-3.5 w-3.5" aria-hidden="true" />
              </Button>
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}

function Provisioning({ provider, onChange }: { provider: IdentityProvider; onChange: () => Promise<void> }) {
  const deletion = useDelete();
  const [name, setName] = useState("");
  const [made, setMade] = useState<{ name: string; token: string } | null>(null);
  const [error, setError] = useState<string | null>(null);
  const close = useCallback(() => setMade(null), []);
  const { active, deactivated, waiting } = provider.provisioned;

  const create = async (event: React.FormEvent) => {
    event.preventDefault();
    setError(null);
    try {
      setMade(await sendJson<{ name: string; token: string }>(`${IDENTITY_PROVIDER}/scim-tokens`, "POST", { name }));
      setName("");
      await onChange();
    } catch (err) {
      setError(textOf(err));
    }
  };

  const revoke = async (token: ScimToken) => {
    const done = await deletion.remove({
      title: `Revoke the token ${token.name}?`,
      message: "The identity provider is refused at once. The people it provisioned stay as they are.",
      confirmLabel: "Revoke",
      url: `${IDENTITY_PROVIDER}/scim-tokens/${token.id}`,
    });
    if (done) await onChange();
  };

  return (
    <section className="space-y-3" data-testid="scim-provisioning">
      {made && (
        <Modal title={`SCIM token ${made.name}`} onClose={close} className="sm:max-w-lg" testId="scim-token">
          <div className="space-y-2 p-5">
            <p className="text-xs text-foreground">It is shown only now. Paste it in your identity provider.</p>
            <CopyBlock label="Token" text={made.token} testId="scim-token-value" />
          </div>
        </Modal>
      )}
      <h2 className="font-display text-base font-semibold text-foreground">Provisioning (SCIM)</h2>
      <p className={`text-xs ${QUIET}`}>
        Your identity provider adds and deactivates people here, and pushes its groups. Someone it deactivates loses their sign-ins, tokens, keys and
        runners within 15 seconds.
      </p>
      <CopyBlock label="Base URL" text={provider.scim_url} testId="scim-url" />
      {active + deactivated > 0 && (
        <p className="text-xs text-foreground" data-testid="scim-counts">
          {active} active ({waiting} never signed in), {deactivated} deactivated
        </p>
      )}
      {provider.acts_as_owner ? (
        <form onSubmit={(event) => void create(event)} className={`grid gap-3 p-4 sm:grid-cols-[1fr_auto] sm:items-end ${CARD}`}>
          <Field label="New token for">
            {(control) => <Input {...control} required maxLength={100} placeholder="Okta" value={name} onChange={(e) => setName(e.target.value)} />}
          </Field>
          <Button type="submit" variant="primary">
            <KeyRound className="h-3.5 w-3.5" aria-hidden="true" /> Create token
          </Button>
        </form>
      ) : (
        <p className={`text-xs ${QUIET}`}>Only an owner can create a token, since it can remove anyone.</p>
      )}
      {error && (
        <p role="alert" className="text-xs text-rose-600 dark:text-rose-400">
          {error}
        </p>
      )}
      {deletion.ui}
      {provider.scim_tokens.length > 0 && (
        <ul className={`divide-y divide-surface-border text-xs ${CARD}`}>
          {provider.scim_tokens.map((token) => (
            <li key={token.id} className="flex items-center justify-between gap-2 px-4 py-2">
              <div className="min-w-0">
                <p className="break-all text-foreground">{token.name}</p>
                <p className={QUIET}>
                  Created {day(token.created_at)} · {token.last_used_at ? `last used ${day(token.last_used_at)}` : "never used"}
                </p>
              </div>
              <Button size="sm" variant="danger" aria-label={`Revoke the token ${token.name}`} onClick={() => void revoke(token)}>
                Revoke
              </Button>
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}
