"use client";

import { askToLeave } from "../../lib/useUnsavedGuard";
import React, { useEffect, useRef, useState } from "react";
import { Plus, Workflow } from "lucide-react";
import { TemplatesSection } from "../../components/TemplatesSection";
import { Button } from "../../components/ui/Button";
import { Card } from "../../components/ui/Card";
import { useConfirm } from "../../components/ui/ConfirmDialog";
import { EmptyState } from "../../components/ui/EmptyState";
import { PageBody, PageHeader } from "../../components/ui/PageHeader";
import { MissionCard } from "../../components/missions/MissionCard";
import { MissionForm } from "../../components/missions/MissionForm";
import type { RunRequest } from "../../components/missions/RunDialog";
import { SecretDialog, type ShownSecrets } from "../../components/missions/SecretDialog";
import { OwnerScopeNotice } from "../../components/settings/resources/OwnerScopeNotice";
import { OwnerFilterControl } from "../../components/settings/OwnerFilterControl";
import { useAccess } from "../../lib/access";
import { detailOf } from "../../lib/responseDetail";
import { useTeams } from "../../lib/teams";
import { useOwnerFilter, useOwnerFilterSync } from "../../lib/useOwnerFilter";
import { creatableOwners, defaultOwner, listGroups, matchesOwner, ownerFields, ownerKey } from "../../lib/ownership";
import { blankMission, callerSecrets, completeMission, type Mission, type MissionBody, type MissionPreset, type SavedMission, type SlackBinding } from "../../lib/missions";
import { LoadError } from "../../components/ui/LoadError";
import { getJson, useLoad } from "../../lib/useLoad";

const listMissions = () => getJson<Mission[]>("/v1/missions");

/** `opened` tells one form from the next, which starts from its own values. */
type Editing = { kind: "new"; opened: number; initial: MissionBody; copyOf?: string } | { kind: "edit"; opened: number; mission: Mission } | null;

/**
 * Missions: agent runs the platform starts on its own (a schedule, a forge or tracker event,
 * its own webhook, or Run now), with where each result goes. Grouped by owner, like settings.
 */
export default function MissionsPage() {
  useOwnerFilterSync();
  const access = useAccess();
  const { teams } = useTeams();
  const [owner] = useOwnerFilter();
  const [confirm, confirmDialog] = useConfirm();
  const { data, error: loadError, reload: load, setData: setMissions } = useLoad(listMissions);
  const missions = data ?? [];
  const [presets, setPresets] = useState<MissionPreset[]>([]);
  const [editing, setEditing] = useState<Editing>(null);
  const [secrets, setSecrets] = useState<ShownSecrets | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [runsVersion, setRunsVersion] = useState(0);

  // `main` is what scrolls, so the form is brought to the person and its first field focused.
  const form = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!editing) return;
    form.current?.scrollIntoView({ block: "start" });
    form.current?.querySelector<HTMLInputElement>('[data-testid="mission-name"]')?.focus({ preventScroll: true });
  }, [editing]);

  useEffect(() => {
    fetch("/v1/missions/presets")
      .then((res) => (res.ok ? res.json() : []))
      .then((list: MissionPreset[]) => setPresets(Array.isArray(list) ? list : []))
      .catch(() => setPresets([]));
  }, []);

  const creatable = creatableOwners(access, teams, true);
  const startOwner = defaultOwner(owner, creatable);
  const groups = listGroups(
    missions.filter((m) => matchesOwner(m, owner)),
    teams,
    (m) => m.name,
    (m) => m.enabled !== false,
  );

  const openNew = () => {
    if (!startOwner) return;
    setEditing({ kind: "new", opened: Date.now(), initial: { ...blankMission(), ...ownerFields(startOwner) } });
  };

  /** A copy to change and save: its owner may differ, and its secrets are its own. */
  const duplicate = (mission: Mission) => {
    const own = creatable.some((o) => o === ownerKey(mission));
    if (!own && !startOwner) return;
    const owned = own || !startOwner ? {} : ownerFields(startOwner);
    setEditing({ kind: "new", opened: Date.now(), copyOf: mission.id, initial: { ...completeMission(mission), ...owned, name: `${mission.name} (copy)`.slice(0, 120) } });
  };

  const showSecrets = (saved: SavedMission) => {
    if (!saved.inbound_secret && !saved.inbound_url_secret && !saved.webhook_secret) return;
    setSecrets({
      mission: saved,
      caller: { inbound: saved.inbound_secret ?? undefined, inbound_url: saved.inbound_url_secret ?? undefined },
      webhook: saved.webhook_secret ?? undefined,
    });
  };

  const onSaved = async (saved: SavedMission) => {
    setEditing(null);
    showSecrets(saved);
    await load();
  };

  /** The response when the API did it; else null, and `why` has been shown. */
  const request = async (url: string, method: string, body?: unknown, why: (reason: string) => void = setError): Promise<Response | null> => {
    setError(null);
    const res = await fetch(url, {
      method,
      headers: { "Content-Type": "application/json" },
      body: body === undefined ? undefined : JSON.stringify(body),
    }).catch(() => null);
    if (!res?.ok) {
      why(res ? await detailOf(res, "That did not work.") : "The server could not be reached.");
      return null;
    }
    return res;
  };

  const toggle = async (mission: Mission) => {
    // Shown at once; the reload below puts back what the API stored if it refused.
    setMissions((list) => list.map((m) => (m.id === mission.id ? { ...m, enabled: !m.enabled } : m)));
    await request(`/v1/missions/${mission.id}`, "PATCH", { enabled: !mission.enabled });
    await load();
  };

  const run = async (mission: Mission, asked?: RunRequest): Promise<string | null> => {
    const res = await fetch(`/v1/missions/${mission.id}/run`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(asked ?? {}),
    });
    const outcome = (await res.json().catch(() => ({}))) as { status?: string; reason?: string; detail?: unknown };
    const problem = res.ok ? null : typeof outcome.detail === "string" ? outcome.detail : "The run did not start.";
    // Asked for in a dialog, the dialog says it.
    setError(asked ? null : problem);
    if (res.ok) setNotice(outcome.reason ? `${mission.name}: ${outcome.reason}` : `${mission.name}: run ${outcome.status}.`);
    setRunsVersion((v) => v + 1);
    await load();
    return problem;
  };

  const remove = async (mission: Mission) => {
    const ok = await confirm({ title: `Delete the mission "${mission.name}"?`, message: "Its runs stay as sessions.", confirmLabel: "Delete", tone: "danger" });
    if (!ok) return;
    await request(`/v1/missions/${mission.id}`, "DELETE");
    await load();
  };

  const unbind = async (mission: Mission, binding: SlackBinding) => {
    const ok = await confirm({
      title: `Unbind #${binding.name || binding.channel} from "${mission.name}"?`,
      message: "Its runs no longer read that channel.",
      confirmLabel: "Unbind",
    });
    if (!ok) return;
    await request(`/v1/missions/${mission.id}/slack-bindings/${encodeURIComponent(binding.channel)}`, "DELETE");
    await load();
  };

  const rotate = async (mission: Mission) => {
    const ok = await confirm({
      title: `Make new secrets for "${mission.name}"?`,
      message: "The current ones stop working at once; callers need the new ones.",
      confirmLabel: "Rotate",
    });
    if (!ok) return;
    const shown: ShownSecrets = { mission, caller: {} };
    let made = 0;
    for (const which of [...callerSecrets(mission), ...(mission.has_webhook_secret ? (["webhook"] as const) : [])]) {
      // A secret already made has replaced the old one: it is shown whatever happens to the next.
      const res = await request(`/v1/missions/${mission.id}/secrets/${which}`, "POST", undefined, (reason) => {
        setError(reason);
        shown.problem = `Not every secret was renewed: ${reason}`;
      });
      const secret = res && ((await res.json().catch(() => null)) as { secret?: string } | null)?.secret;
      if (!secret) break;
      made += 1;
      if (which === "webhook") shown.webhook = secret;
      else shown.caller[which] = secret;
    }
    if (made) setSecrets(shown);
  };

  return (
    <PageBody>
      {confirmDialog}
      {secrets && <SecretDialog secrets={secrets} onClose={() => setSecrets(null)} />}
      <PageHeader
        title="Missions"
        icon={<Workflow className="h-5 w-5" aria-hidden="true" />}
        description="Agent runs that start on their own: on a schedule, on a GitHub, GitLab, Bitbucket, Jira or Linear event, through a webhook of their own, or when you press Run now. Each run is a session; the platform also posts its result where you say."
        actions={
          <Button data-testid="mission-new" variant="primary" disabled={!startOwner} onClick={() => void askToLeave().then((agreed) => agreed && openNew())}>
            <Plus className="h-4 w-4" aria-hidden="true" />
            New mission
          </Button>
        }
      />

      <div className="mb-4 max-w-xs">
        <OwnerFilterControl />
      </div>
      <div className="mb-4 max-w-xl">
        <OwnerScopeNotice noun="missions" />
      </div>

      {editing && (
        <div ref={form}>
        <Card className="mb-6 p-5">
          <MissionForm
            key={editing.opened}
            initial={editing.kind === "edit" ? completeMission(editing.mission) : editing.initial}
            editingId={editing.kind === "edit" ? editing.mission.id : undefined}
            presets={presets}
            copied={editing.kind === "new" && !!editing.copyOf}
            onSaved={(saved) => void onSaved(saved)}
            onCancel={() => setEditing(null)}
          />
        </Card>
        </div>
      )}

      {error && (
        <p role="alert" className="mb-4 text-sm text-rose-600 dark:text-rose-400">
          {error}
        </p>
      )}
      <div className="mb-4">
        <LoadError what="the missions" error={loadError} onRetry={() => void load()} />
      </div>
      {data === null && !loadError && (
        <p role="status" className="text-xs text-neutral-600 dark:text-neutral-400">
          Loading missions…
        </p>
      )}

      {notice && (
        <p role="status" data-testid="mission-notice" className="mb-4 text-sm text-neutral-700 dark:text-neutral-300">
          {notice}
        </p>
      )}

      {data !== null && groups.length === 0 && !editing && (
        <EmptyState
          title="No mission yet"
          description="Start from a preset (a pull request review, a CI fixer, a weekly audit) or a blank mission."
          action={
            startOwner ? (
              <Button variant="primary" onClick={() => void askToLeave().then((agreed) => agreed && openNew())}>
                New mission
              </Button>
            ) : undefined
          }
        />
      )}

      <div className="space-y-6">
        {groups.map((group) => (
          <section key={group.key} aria-labelledby={`missions-${group.key}`} data-testid={`mission-group-${group.key}`} className="space-y-2">
            <h2 id={`missions-${group.key}`} className="text-xs font-semibold text-neutral-600 dark:text-neutral-300">
              {group.label}
            </h2>
            <ul className="space-y-2">
              {group.on.map((mission) => (
                <li key={mission.id}>
                  <MissionCard
                    mission={mission}
                    runsVersion={runsVersion}
                    onToggle={(m) => void toggle(m)}
                    onRun={run}
                    onDuplicate={(m) => void askToLeave().then((agreed) => agreed && duplicate(m))}
                    onEdit={(m) => void askToLeave().then((agreed) => agreed && setEditing({ kind: "edit", opened: Date.now(), mission: m }))}
                    onDelete={(m) => void remove(m)}
                    onUnbind={(m, b) => void unbind(m, b)}
                    onRotate={(m) => void rotate(m)}
                  />
                </li>
              ))}
            </ul>
            {group.off.length > 0 && (
              <>
                <p className="pt-1 text-[10px] uppercase tracking-wide text-neutral-500">Off · {group.off.length}</p>
                <ul className="space-y-1.5 opacity-80" aria-label={`${group.label} missions switched off`}>
                  {group.off.map((mission) => (
                <li key={mission.id}>
                      <MissionCard
                        mission={mission}
                        runsVersion={runsVersion}
                        onToggle={(m) => void toggle(m)}
                        onRun={run}
                    onDuplicate={(m) => void askToLeave().then((agreed) => agreed && duplicate(m))}
                        onEdit={(m) => void askToLeave().then((agreed) => agreed && setEditing({ kind: "edit", opened: Date.now(), mission: m }))}
                        onDelete={(m) => void remove(m)}
                    onUnbind={(m, b) => void unbind(m, b)}
                        onRotate={(m) => void rotate(m)}
                      />
                    </li>
                  ))}
                </ul>
              </>
            )}
          </section>
        ))}
      </div>

      <TemplatesSection />
    </PageBody>
  );
}
