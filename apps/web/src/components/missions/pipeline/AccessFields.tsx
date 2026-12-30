"use client";

import React, { useEffect, useState } from "react";
import { X } from "lucide-react";
import { Field, Input, Select } from "../../ui/Field";
import { CHECKBOX_CLASS } from "../../ui/checkbox";
import { useAccess } from "../../../lib/access";
import { useTeams } from "../../../lib/teams";
import type { AccessMode, LiveOptions, MissionTrigger, TriggerAccess } from "../../../lib/missions";

const MODES: { value: AccessMode; label: string; hint: string }[] = [
  { value: "signature", label: "Anyone who signs the call", hint: "Each call is signed with the mission's secret, shown once it is saved." },
  { value: "url_secret", label: "Anyone with the secret address", hint: "For senders that only take a URL. Whoever logs the address learns its secret." },
  { value: "member", label: "Members, with their API token", hint: "Each call carries a member's personal API token." },
];

interface Person {
  id: string;
  name?: string | null;
  email?: string | null;
}

/** The organization's members, when the signed-in one may list them. */
export function usePeople(enabled: boolean): Person[] {
  const [people, setPeople] = useState<Person[]>([]);
  useEffect(() => {
    if (!enabled) return;
    let cancelled = false;
    fetch("/v1/admin/users")
      .then((res) => (res.ok ? res.json() : { users: [] }))
      .then((body: { users?: Person[] }) => !cancelled && setPeople(body.users ?? []))
      .catch(() => undefined);
    return () => {
      cancelled = true;
    };
  }, [enabled]);
  return people;
}

export const nameOf = (people: Person[], id: string) => {
  const person = people.find((p) => p.id === id);
  return person?.name || person?.email || id;
};

/** The teams and members who may call; nobody named means every member who may write. */
const Callers: React.FC<{ access: TriggerAccess; onChange: (access: TriggerAccess) => void }> = ({ access, onChange }) => {
  const { teams } = useTeams();
  const people = usePeople(useAccess().isAdmin);
  const open = access.teams.length + access.users.length === 0;
  const others = people.filter((p) => !access.users.includes(p.id));
  return (
    <div className="space-y-3" data-testid="mission-access-callers">
      {teams.length > 0 && (
        <fieldset className="space-y-1">
          <legend className="text-xs font-medium text-neutral-600 dark:text-neutral-300">Teams that may call</legend>
          <div className="flex flex-wrap gap-x-4 gap-y-1">
            {teams.map((team) => (
              <label key={team.id} className="flex items-center gap-1.5 text-xs text-foreground">
                <input
                  type="checkbox"
                  data-testid={`mission-access-team-${team.id}`}
                  checked={access.teams.includes(team.id)}
                  onChange={(e) =>
                    onChange({ ...access, teams: e.target.checked ? [...access.teams, team.id] : access.teams.filter((id) => id !== team.id) })
                  }
                  className={CHECKBOX_CLASS}
                />
                {team.name}
              </label>
            ))}
          </div>
        </fieldset>
      )}
      {others.length > 0 && (
        <Field label="Members who may call" className="max-w-md">
          {(control) => (
            <Select
              {...control}
              data-testid="mission-access-user"
              value=""
              onChange={(e) => e.target.value && onChange({ ...access, users: [...access.users, e.target.value] })}
            >
              <option value="">Add a member…</option>
              {others.map((p) => (
                <option key={p.id} value={p.id}>
                  {nameOf(people, p.id)}
                </option>
              ))}
            </Select>
          )}
        </Field>
      )}
      {access.users.length > 0 && (
        <ul className="flex flex-wrap gap-1.5" aria-label="Members who may call">
          {access.users.map((id) => (
            <li key={id} className="inline-flex items-center gap-1 rounded-md border border-border px-2 py-0.5 text-xs text-foreground">
              {nameOf(people, id)}
              <button
                type="button"
                aria-label={`Remove ${nameOf(people, id)}`}
                onClick={() => onChange({ ...access, users: access.users.filter((u) => u !== id) })}
              >
                <X className="h-3 w-3" aria-hidden="true" />
              </button>
            </li>
          ))}
        </ul>
      )}
      <p className="text-xs text-neutral-600 dark:text-neutral-400" data-testid="mission-access-who">
        {open ? "Any member who may write can call it." : "Only these can call it. The list is read at each call."}
      </p>
    </div>
  );
};

/** The address ranges calls must come from, next to the address this browser is seen at. */
const IpRanges: React.FC<{ access: TriggerAccess; onChange: (access: TriggerAccess) => void }> = ({ access, onChange }) => {
  const [text, setText] = useState(access.ip_ranges.join(", "));
  const [seen, setSeen] = useState("");
  useEffect(() => {
    let cancelled = false;
    fetch("/v1/missions/caller-address")
      .then((res) => (res.ok ? res.json() : { address: "" }))
      .then((body: { address?: string }) => !cancelled && setSeen(body.address ?? ""))
      .catch(() => undefined);
    return () => {
      cancelled = true;
    };
  }, []);
  const hint = `Addresses or ranges, such as 203.0.113.0/24; empty: anywhere.${
    seen ? ` You are seen at ${seen}. If that is your proxy's address, the operator must list it in MAJORDOME_TRUSTED_PROXIES.` : ""
  }`;
  return (
    <Field label="Only from these IP addresses" hint={hint}>
      {(control) => (
        <Input
          {...control}
          data-testid="mission-access-ips"
          className="font-mono"
          value={text}
          onChange={(e) => {
            setText(e.target.value);
            onChange({ ...access, ip_ranges: e.target.value.split(/[\s,]+/).filter(Boolean) });
          }}
        />
      )}
    </Field>
  );
};

/** Who may call a webhook or live trigger. */
export const AccessFields: React.FC<{ trigger: MissionTrigger; advanced: boolean; onChange: (t: MissionTrigger) => void }> = ({
  trigger,
  advanced,
  onChange,
}) => {
  const { access } = trigger;
  const set = (next: TriggerAccess) => onChange({ ...trigger, access: next });
  return (
    <div className="space-y-3">
      <Field label="Who may call it" hint={MODES.find((m) => m.value === access.mode)?.hint} className="max-w-xl">
        {(control) => (
          <Select
            {...control}
            data-testid="mission-access-mode"
            value={access.mode}
            onChange={(e) => set({ ...access, mode: e.target.value as AccessMode, users: [], teams: [] })}
          >
            {MODES.map((mode) => (
              <option key={mode.value} value={mode.value}>
                {mode.label}
              </option>
            ))}
          </Select>
        )}
      </Field>
      {access.mode === "member" && <Callers access={access} onChange={set} />}
      {advanced ? (
        <IpRanges access={access} onChange={set} />
      ) : (
        access.ip_ranges.length > 0 && (
          <p className="text-xs text-neutral-600 dark:text-neutral-400">Only from {access.ip_ranges.join(", ")} (set in Advanced).</p>
        )
      )}
    </div>
  );
};

const LIVE_NUMBERS: { key: Exclude<keyof LiveOptions, "events">; label: string; hint: string; min: number; max: number }[] = [
  { key: "ping_seconds", label: "Ping every (seconds)", hint: "5 to 300", min: 5, max: 300 },
  { key: "allowed_misses", label: "Missed pings allowed", hint: "Then the caller is taken for gone; 1 to 10", min: 1, max: 10 },
  { key: "grace_seconds", label: "Keep working without it (seconds)", hint: "Then the run pauses; 0 to 600", min: 0, max: 600 },
  { key: "resume_minutes", label: "Can be resumed for (minutes)", hint: "0: the run ends instead of pausing; up to 1440", min: 0, max: 1440 },
];

/** How the caller of a live run stays connected, and what it is told. */
export const LiveFields: React.FC<{ trigger: MissionTrigger; advanced: boolean; onChange: (t: MissionTrigger) => void }> = ({
  trigger,
  advanced,
  onChange,
}) => {
  const { live } = trigger;
  const set = (changes: Partial<LiveOptions>) => onChange({ ...trigger, live: { ...live, ...changes } });
  return (
    <div className="space-y-3">
      <p className="text-xs text-neutral-600 dark:text-neutral-400">
        The program opens a WebSocket, gives the agent tools of its own and gets the result.{" "}
        {live.resume_minutes > 0
          ? `If it disconnects for more than ${live.grace_seconds} seconds, the run pauses; it can come back within ${live.resume_minutes} minutes.`
          : `If it disconnects for more than ${live.grace_seconds} seconds, the run ends.`}
      </p>
      {advanced && (
        <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-3" data-testid="mission-live-options">
          {LIVE_NUMBERS.map(({ key, label, hint, min, max }) => (
            <Field key={key} label={label} hint={hint}>
              {(control) => (
                <Input
                  {...control}
                  type="number"
                  min={min}
                  max={max}
                  data-testid={`mission-live-${key}`}
                  value={live[key]}
                  onChange={(e) => set({ [key]: Math.round(Number(e.target.value) || 0) })}
                />
              )}
            </Field>
          ))}
          <Field label="What it is told" hint="While the agent works">
            {(control) => (
              <Select {...control} data-testid="mission-live-events" value={live.events} onChange={(e) => set({ events: e.target.value as LiveOptions["events"] })}>
                <option value="status">What the agent does</option>
                <option value="messages">Also what the agent writes</option>
              </Select>
            )}
          </Field>
        </div>
      )}
    </div>
  );
};
