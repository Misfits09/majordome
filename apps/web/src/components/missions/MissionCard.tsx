"use client";

import React, { useState } from "react";
import Link from "next/link";
import { CopyPlus, History, KeyRound, Pencil, Play, Trash2 } from "lucide-react";
import { Badge } from "../ui/Badge";
import { Button } from "../ui/Button";
import { Card } from "../ui/Card";
import { CHECKBOX_CLASS } from "../ui/checkbox";
import { OwnerBadge } from "../settings/Owner";
import { Disclosure } from "../ui/Disclosure";
import { callExample, callerSecrets, deliveryLabel, scheduleLabel, triggerLabel, type Mission, type SlackBinding } from "../../lib/missions";
import { CopyBlock } from "./SecretDialog";
import { RunDialog, type RunRequest } from "./RunDialog";
import { RunsList, formatTime } from "./RunsList";

function triggerSummary(mission: Mission): string {
  if (mission.triggers.length === 0) return "Run by hand";
  return mission.triggers
    .map((t) => triggerLabel(t, (s) => scheduleLabel(s.schedule)))
    .join(" · ");
}

/** The channels a mission reads, and how to bind one: binding is done from the channel itself. */
const SlackBindingLine: React.FC<{ mission: Mission; onUnbind: (mission: Mission, binding: SlackBinding) => void }> = ({ mission, onUnbind }) => {
  const bindings = mission.slack_bindings;
  const hint = mission.can_manage && (
    <p className="text-xs text-neutral-600 dark:text-neutral-400" data-testid="mission-slack-hint">
      Slack: run the bot&apos;s command with <code>bind {mission.id}</code> in a channel for runs to read it.
    </p>
  );
  if (bindings.length === 0) return hint || null;
  const confined = bindings.some((b) => b.private);
  return (
    <div className="space-y-1 text-xs text-neutral-700 dark:text-neutral-300" data-testid="mission-slack-bindings">
      <p>
        <span className="font-medium">Slack:</span> reads {bindings.length === 1 ? "this channel" : "these channels"}
        {confined ? "; with a private one among them, its runs post only to them" : ""}.
      </p>
      <ul className="flex flex-wrap gap-2">
        {bindings.map((binding) => (
          <li key={binding.channel} className="inline-flex items-center gap-1 rounded-md border border-border px-2 py-0.5" data-testid="mission-slack-binding">
            #{binding.name || binding.channel}
            {binding.private && <span className="text-neutral-600 dark:text-neutral-400">(private)</span>}
            {mission.can_manage && (
              <Button
                size="sm"
                variant="ghost"
                data-testid="mission-slack-unbind"
                aria-label={`Unbind #${binding.name || binding.channel}`}
                onClick={() => onUnbind(mission, binding)}
              >
                Unbind
              </Button>
            )}
          </li>
        ))}
      </ul>
      {hint}
    </div>
  );
};

/** The addresses a mission is called at, with a call to copy (its secret is never shown again). */
const Callable: React.FC<{ mission: Mission }> = ({ mission }) => (
  <>
    {([
      ["webhook", "Webhook", "How to call the webhook", mission.inbound_path],
      ["live", "Live", "How to open a live run", mission.live_path],
    ] as const).map(
      ([source, label, how, path]) =>
        path && (
          <div key={source} className="space-y-1">
            <p className="truncate font-mono text-[12px] text-neutral-600 dark:text-neutral-400" data-testid={source === "live" ? "mission-live-path" : "mission-inbound-path"}>
              {label}: POST {path}
            </p>
            <Disclosure summary={how} testId={`mission-call-${source}`}>
              <CopyBlock label="Example" text={callExample(mission, source, window.location.origin)} testId={`mission-call-example-${source}`} />
            </Disclosure>
          </div>
        ),
    )}
  </>
);

interface MissionCardProps {
  mission: Mission;
  onToggle: (mission: Mission) => void;
  /** Starts a run; answers why it did not start, or null. */
  onRun: (mission: Mission, request?: RunRequest) => Promise<string | null>;
  onDuplicate: (mission: Mission) => void;
  onEdit: (mission: Mission) => void;
  onDelete: (mission: Mission) => void;
  onRotate: (mission: Mission) => void;
  onUnbind: (mission: Mission, binding: SlackBinding) => void;
  /** Bumped after a run starts, so an open run list reads again. */
  runsVersion: number;
}

/** One mission: when it runs and where its result goes, on/off, Run now and its runs. */
export const MissionCard: React.FC<MissionCardProps> = ({ mission, onToggle, onRun, onDuplicate, onEdit, onDelete, onRotate, onUnbind, runsVersion }) => {
  const [showRuns, setShowRuns] = useState(false);
  const [running, setRunning] = useState(false);
  const [asking, setAsking] = useState(false);
  const deliveries = [
    "The session",
    ...mission.deliveries.filter((d) => d.kind !== "session").map((d) => `${deliveryLabel(d.kind)}${d.optional ? " (optional)" : ""}`),
  ];
  const run = async (request?: RunRequest) => {
    setRunning(true);
    try {
      const problem = await onRun(mission, request);
      setShowRuns(true);
      return problem;
    } finally {
      setRunning(false);
    }
  };
  return (
    <Card className="space-y-3 p-4" data-testid="mission-item">
      {asking && <RunDialog mission={mission} onStart={run} onClose={() => setAsking(false)} />}
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0 flex-1 basis-80 space-y-1">
          <div className="flex flex-wrap items-center gap-2">
            <h3 className="truncate text-sm font-semibold text-foreground">{mission.name}</h3>
            <OwnerBadge owned={mission} />
            {mission.mode === "review" && <Badge>review</Badge>}
            {mission.built_in && <Badge title="Made by the platform. Switch it off if you do not want it.">built in</Badge>}
            {!mission.enabled && <Badge tone="warning">paused</Badge>}
          </div>
          <p className="text-xs text-neutral-700 dark:text-neutral-300">
            <span className="font-medium">When:</span> {triggerSummary(mission)} · <span className="font-medium">Deliver to:</span>{" "}
            {deliveries.join(", ")}
          </p>
          {(mission.git_repos.length > 0 || mission.github_write) && (
            <p className="text-xs text-neutral-600 dark:text-neutral-400" data-testid="mission-access">
              {mission.git_repos.length > 0 && <>In {mission.git_repos.join(", ")} · </>}
              {mission.github_write ? "may change GitHub" : "reads GitHub only"}
            </p>
          )}
          <p className="text-xs text-neutral-600 dark:text-neutral-400">
            Next run {formatTime(mission.next_run_at)} · Last run {formatTime(mission.last_run_at)}
            {mission.last_status ? ` (${mission.last_status})` : ""}
            {mission.last_session_id && (
              <>
                {" · "}
                <Link href={`/chat/${mission.last_session_id}`} className="text-brand underline-offset-2 hover:underline">
                  open last run
                </Link>
              </>
            )}
          </p>
          <SlackBindingLine mission={mission} onUnbind={onUnbind} />
          <Callable mission={mission} />
        </div>
        <div className="flex flex-wrap items-center gap-1 sm:shrink-0">
          {mission.can_manage && (
            <label className="mr-1 inline-flex items-center gap-1.5 text-xs text-foreground">
              <input
                type="checkbox"
                data-testid="mission-toggle"
                checked={mission.enabled}
                onChange={() => onToggle(mission)}
                className={CHECKBOX_CLASS}
              />
              On
            </label>
          )}
          {mission.can_manage && (
            <Button size="sm" variant="secondary" data-testid="mission-run" disabled={running} onClick={() => (mission.caller_servers.length > 0 ? setAsking(true) : void run())}>
              <Play className="h-3.5 w-3.5" aria-hidden="true" /> Run now
            </Button>
          )}
          <Button size="sm" variant="ghost" data-testid="mission-runs-toggle" aria-expanded={showRuns} onClick={() => setShowRuns((open) => !open)}>
            <History className="h-3.5 w-3.5" aria-hidden="true" /> Runs
          </Button>
          {mission.can_manage && (callerSecrets(mission).length > 0 || mission.has_webhook_secret) && (
            <Button size="sm" variant="ghost" aria-label={`Rotate the secrets of ${mission.name}`} title="Rotate secrets" onClick={() => onRotate(mission)}>
              <KeyRound className="h-3.5 w-3.5" aria-hidden="true" />
            </Button>
          )}
          {mission.can_manage && (
            <Button size="sm" variant="ghost" data-testid="mission-edit" aria-label={`Edit ${mission.name}`} onClick={() => onEdit(mission)}>
              <Pencil className="h-3.5 w-3.5" aria-hidden="true" />
            </Button>
          )}
          <Button size="sm" variant="ghost" data-testid="mission-duplicate" title="Duplicate" aria-label={`Duplicate ${mission.name}`} onClick={() => onDuplicate(mission)}>
            <CopyPlus className="h-3.5 w-3.5" aria-hidden="true" />
          </Button>
          {mission.can_manage && !mission.built_in && (
            <Button size="sm" variant="ghost" aria-label={`Delete ${mission.name}`} onClick={() => onDelete(mission)}>
              <Trash2 className="h-3.5 w-3.5" aria-hidden="true" />
            </Button>
          )}
        </div>
      </div>
      {showRuns && <RunsList mission={mission} refresh={runsVersion} />}
    </Card>
  );
};
