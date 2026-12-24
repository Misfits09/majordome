"use client";

import React, { useCallback, useEffect, useState } from "react";
import Link from "next/link";
import { Badge, type BadgeTone } from "../ui/Badge";
import { Button } from "../ui/Button";
import { SETTINGS_FOR } from "../TurnErrorCard";
import { deliveryLabel, runIsOpen, sourceLabel, type Mission, type MissionRun } from "../../lib/missions";
import { RunDialog, type RunRequest } from "./RunDialog";

export const formatTime = (epoch: number | null) => (epoch ? new Date(epoch * 1000).toLocaleString() : "—");

const STATUS_TONE: Record<string, BadgeTone> = {
  scheduled: "neutral",
  running: "neutral",
  completed: "success",
  delivered: "success",
  failed: "danger",
  postponed: "warning",
  delivery_failed: "warning",
  cancelled: "neutral",
  paused: "warning",
};

/** Why a run failed, with the setting that fixes it when there is one. */
const RunError: React.FC<{ error: string; kind: string | null; postponed: boolean }> = ({ error, kind, postponed }) => {
  const fix = kind ? SETTINGS_FOR[kind] : undefined;
  const tone = postponed ? "text-amber-800 dark:text-amber-300" : "text-red-700 dark:text-red-400";
  return (
    <p className={`w-full ${tone}`} data-testid="mission-run-error">
      <span className="line-clamp-2" title={error}>{error}</span>
      {fix && (
        <Link href={fix.href} className="ml-1 text-brand underline-offset-2 hover:underline">
          {fix.label}
        </Link>
      )}
    </p>
  );
};

/** What a run handed back to its caller, read when it is asked for. */
const RunResultView: React.FC<{ path: string }> = ({ path }) => {
  const [text, setText] = useState("Loading…");
  useEffect(() => {
    let cancelled = false;
    void fetch(path)
      .then((res) => (res.ok ? res.json() : null))
      .then((run: { result?: unknown } | null) => !cancelled && setText(run?.result ? JSON.stringify(run.result, null, 2) : "No result."));
    return () => {
      cancelled = true;
    };
  }, [path]);
  return (
    <pre data-testid="mission-run-result" className="max-h-48 w-full overflow-auto whitespace-pre-wrap rounded-lg border border-surface-border bg-surface-subnav p-2 font-mono text-[12px] text-foreground">
      {text}
    </pre>
  );
};

/** What can be done with a run: stop it, start it again, read what its caller got. */
const RunActions: React.FC<{
  mission: Mission;
  run: MissionRun;
  shown: boolean;
  onShow: () => void;
  onAct: (run: MissionRun, action: "cancel" | "rerun") => void;
}> = ({ mission, run, shown, onShow, onAct }) => {
  const answered = run.deliveries.some((d) => d.kind === "caller" && d.status === "delivered");
  return (
    <>
      {answered && (
        <Button size="sm" variant="ghost" data-testid="mission-run-show-result" aria-expanded={shown} onClick={onShow}>
          Result
        </Button>
      )}
      {mission.can_manage && runIsOpen(run) && (
        <Button size="sm" variant="ghost" data-testid="mission-run-cancel" onClick={() => onAct(run, "cancel")}>
          Cancel
        </Button>
      )}
      {mission.can_manage && !runIsOpen(run) && run.source !== "live" && (
        <Button size="sm" variant="ghost" data-testid="mission-run-again" onClick={() => onAct(run, "rerun")}>
          Run again
        </Button>
      )}
    </>
  );
};

/** The latest runs of a mission: how each went, how each delivery went, and its session. */
export const RunsList: React.FC<{ mission: Mission; refresh: number }> = ({ mission, refresh }) => {
  const path = `/v1/missions/${encodeURIComponent(mission.id)}/runs`;
  const [runs, setRuns] = useState<MissionRun[] | null>(null);
  const [shown, setShown] = useState("");
  const [repeating, setRepeating] = useState<MissionRun | null>(null);
  const [problem, setProblem] = useState<string | null>(null);
  const load = useCallback(async () => {
    const res = await fetch(path);
    setRuns(res.ok ? ((await res.json()) as MissionRun[]) : []);
  }, [path]);
  useEffect(() => {
    void load();
  }, [load, refresh]);
  // A run still going changes on its own: look again while one does.
  useEffect(() => {
    if (!runs?.some((r) => ["running", "paused"].includes(r.status))) return;
    const timer = setTimeout(() => void load(), 3000);
    return () => clearTimeout(timer);
  }, [runs, load]);
  const post = async (run: MissionRun, action: "cancel" | "rerun", body?: RunRequest): Promise<string | null> => {
    const res = await fetch(`${path}/${encodeURIComponent(run.id)}/${action}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: body ? JSON.stringify(body) : undefined,
    });
    const answer = (await res.json().catch(() => ({}))) as { detail?: unknown };
    await load();
    return res.ok ? null : typeof answer.detail === "string" ? answer.detail : "That did not work.";
  };
  const act = async (run: MissionRun, action: "cancel" | "rerun") => {
    if (action === "rerun" && mission.caller_servers.length > 0) return setRepeating(run);
    setProblem(await post(run, action));
  };
  if (runs === null) return <p className="text-xs text-neutral-600 dark:text-neutral-400">Loading runs…</p>;
  if (runs.length === 0) return <p className="text-xs text-neutral-600 dark:text-neutral-400">No run yet.</p>;
  return (
    <>
      {repeating && <RunDialog mission={mission} again onStart={(request) => post(repeating, "rerun", request)} onClose={() => setRepeating(null)} />}
      {problem && <p role="alert" className="text-xs text-rose-600 dark:text-rose-400">{problem}</p>}
      <ul className="divide-y divide-border/60 rounded-lg border border-border" data-testid="mission-runs" aria-label="Runs">
        {runs.map((run) => (
          <li key={run.id} className="flex flex-wrap items-center gap-2 px-3 py-2 text-xs" data-testid="mission-run">
            <Badge tone={STATUS_TONE[run.status] ?? "neutral"}>{run.status.replace("_", " ")}</Badge>
            <span className="text-neutral-700 dark:text-neutral-300">
              {run.status === "scheduled" ? `starts ${formatTime(run.started_at)}` : formatTime(run.started_at)}
            </span>
            <span className="text-neutral-600 dark:text-neutral-400">{sourceLabel(run.source)}</span>
            {run.deliveries.map((d) =>
              d.url ? (
                <a key={d.kind} href={d.url} target="_blank" rel="noreferrer" data-testid="mission-run-pull-request" className="text-brand underline-offset-2 hover:underline">
                  {deliveryLabel(d.kind)}: {d.status}
                </a>
              ) : (
                <Badge key={d.kind} tone={d.status === "delivered" ? "success" : d.status === "failed" ? "danger" : "neutral"} title={d.error || undefined}>
                  {deliveryLabel(d.kind)}: {d.status}
                </Badge>
              ),
            )}
            <span className="ml-auto inline-flex items-center gap-1">
              <RunActions mission={mission} run={run} shown={shown === run.id} onShow={() => setShown(shown === run.id ? "" : run.id)} onAct={(r, a) => void act(r, a)} />
              {run.session_id && (
                <Link href={`/chat/${run.session_id}`} className="text-brand underline-offset-2 hover:underline">
                  Open the session
                </Link>
              )}
            </span>
            {shown === run.id && <RunResultView path={`${path}/${encodeURIComponent(run.id)}`} />}
            {run.error && <RunError error={run.error} kind={run.error_kind ?? null} postponed={run.status === "postponed"} />}
          </li>
        ))}
      </ul>
    </>
  );
};
