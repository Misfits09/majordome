"use client";

import React, { useCallback, useEffect, useState } from "react";
import Link from "next/link";
import { Badge, type BadgeTone } from "../ui/Badge";
import { Button } from "../ui/Button";
import { Select } from "../ui/Field";
import { useSettingsFix } from "../TurnErrorCard";
import { deliveryLabel, RUN_FILTERS, runIsOpen, RUNS_PER_PAGE, sourceLabel, type Mission, type MissionRun } from "../../lib/missions";
import { RunDialog, type RunRequest } from "./RunDialog";
import { LoadError } from "../ui/LoadError";
import { getJson, useLoad } from "../../lib/useLoad";
import { formatMoment } from "../../lib/time";

export const formatTime = (epoch: number | null) => (epoch ? formatMoment(epoch * 1000) : "—");

const STATUS_TONE: Record<string, BadgeTone> = {
  scheduled: "neutral",
  queued: "neutral",
  skipped: "neutral",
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
  const fix = useSettingsFix(kind);
  const tone = postponed ? "text-amber-800 dark:text-amber-300" : "text-red-700 dark:text-red-400";
  return (
    <p className={`w-full ${tone}`} data-testid="mission-run-error">
      <span className="line-clamp-2" title={error}>{error}</span>
      {fix && "ask" in fix && <span className="ml-1">{fix.ask}</span>}
      {fix && "href" in fix && (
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
      .then((res) => (res.ok ? res.json() : Promise.reject(new Error())))
      .then((run: { result?: unknown }) => !cancelled && setText(run.result ? JSON.stringify(run.result, null, 2) : "No result."))
      .catch(() => !cancelled && setText("The result could not be read."));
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

const isWaiting = (run: MissionRun) => run.status === "scheduled" || run.status === "queued";

/** When a run started, or what it waits for. */
function runTime(run: MissionRun): string {
  if (run.status === "queued") return "starts when the run before it ends";
  return run.status === "scheduled" ? `starts ${formatTime(run.started_at)}` : formatTime(run.started_at);
}

/** The latest runs of a mission: how each went, how each delivery went, and its session. */
export const RunsList: React.FC<{ mission: Mission; refresh: number }> = ({ mission, refresh }) => {
  const path = `/v1/missions/${encodeURIComponent(mission.id)}/runs`;
  const [shown, setShown] = useState("");
  const [repeating, setRepeating] = useState<MissionRun | null>(null);
  const [problem, setProblem] = useState<string | null>(null);
  const [filter, setFilter] = useState("");
  const [pages, setPages] = useState(1);
  // Every page shown is read again: a run on an older one may still be working.
  const read = useCallback(async () => {
    const found: MissionRun[] = [];
    let full = true;
    for (let n = 0; n < pages && full; n++) {
      const query = new URLSearchParams(n > 0 ? { before: found[found.length - 1].id } : {});
      RUN_FILTERS.find((f) => f.value === filter)?.statuses.forEach((status) => query.append("status", status));
      const page = await getJson<MissionRun[]>(query.size > 0 ? `${path}?${query}` : path);
      found.push(...page);
      full = page.filter((r) => !isWaiting(r)).length >= RUNS_PER_PAGE;
    }
    return { found, full };
  }, [path, filter, pages]);
  // The answer to an earlier filter that arrives late is not this list's: the hook drops it.
  const { data, error, reload: load } = useLoad(read);
  const runs = data?.found ?? null;
  const more = data?.full ?? false;
  useEffect(() => {
    if (refresh) void load();
  }, [load, refresh]);
  // A run that waits or works changes on its own: look again while one does.
  useEffect(() => {
    if (!runs?.some((r) => runIsOpen(r))) return;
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
  const failure = <LoadError what="the runs" error={error} onRetry={() => void load()} />;
  if (runs === null) return error ? failure : <p className="text-xs text-neutral-600 dark:text-neutral-400">Loading runs…</p>;
  if (runs.length === 0 && !filter && !error) return <p className="text-xs text-neutral-600 dark:text-neutral-400">No run yet.</p>;
  return (
    <>
      {failure}
      {repeating && <RunDialog mission={mission} again onStart={(request) => post(repeating, "rerun", request)} onClose={() => setRepeating(null)} />}
      {problem && <p role="alert" className="text-xs text-rose-600 dark:text-rose-400">{problem}</p>}
      <Select aria-label="Which runs to show" data-testid="mission-runs-filter" className="w-44" value={filter} onChange={(e) => { setFilter(e.target.value); setPages(1); }}>
        {RUN_FILTERS.map((f) => (
          <option key={f.value} value={f.value}>{f.label}</option>
        ))}
      </Select>
      {runs.length === 0 && <p className="text-xs text-neutral-600 dark:text-neutral-400">No such run.</p>}
      <ul className="divide-y divide-border/60 rounded-lg border border-border" data-testid="mission-runs" aria-label="Runs">
        {runs.map((run) => (
          <li key={run.id} className="flex flex-wrap items-center gap-2 px-3 py-2 text-xs" data-testid="mission-run">
            <Badge tone={STATUS_TONE[run.status] ?? "neutral"}>{run.status.replace("_", " ")}</Badge>
            <span className="text-neutral-700 dark:text-neutral-300">
              {runTime(run)}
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
      {more && (
        <Button size="sm" variant="ghost" data-testid="mission-runs-older" onClick={() => setPages(pages + 1)}>
          Show older runs
        </Button>
      )}
    </>
  );
};
