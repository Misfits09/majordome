"use client";

import React, { useState } from "react";
import {
  AlertCircle,
  Bot,
  ChevronRight,
  FilePen,
  FileSearch,
  Globe,
  GitBranch,
  Loader2,
  Search,
  Sparkles,
  Terminal,
  Wrench,
} from "lucide-react";
import type { FlightLogEntry } from "../types/mission";
import { formatElapsed } from "../lib/elapsed";
import { useMissionStore } from "../lib/store";
import {
  type ActivityKind,
  describeToolCall,
  diffCounts,
  isFailed,
  isPending,
  summarizeGroup,
} from "../lib/activity";
import { ToolExecutionCard } from "./ToolExecutionCard";
import { LiveToolOutput } from "./LiveToolOutput";
import { SubagentExecutionCard } from "./SubagentExecutionCard";
import { MarkdownRenderer } from "./MarkdownRenderer";
import { Badge } from "./ui/Badge";
import { cn } from "./ui/cn";
import { showMoment } from "../lib/time";

interface ActionGroupProps {
  id: string;
  entries: FlightLogEntry[];
  isActive?: boolean;
}

type StepFilter = "all" | "edits" | "errors" | "subagents";

const KIND_ICON: Record<ActivityKind, React.ComponentType<{ className?: string }>> = {
  run: Terminal,
  read: FileSearch,
  edit: FilePen,
  search: Search,
  git: GitBranch,
  web: Globe,
  other: Wrench,
};

interface StepRowProps {
  icon: React.ReactNode;
  label: React.ReactNode;
  meta?: React.ReactNode;
  tone?: "default" | "failed";
  title?: string;
  /** The step is still being written: it stands out and shows its text until the person chooses otherwise. */
  live?: boolean;
  children: React.ReactNode;
}

/** One line per step; the detail stays closed until asked for. */
const StepRow: React.FC<StepRowProps> = ({ icon, label, meta, tone = "default", title, live = false, children }) => {
  // Null until the person toggles the row: a live one is open, and closes by itself once finished.
  const [chosen, setChosen] = useState<boolean | null>(null);
  const open = chosen ?? live;
  return (
    <li data-live={live ? "true" : undefined}>
      <button
        type="button"
        data-testid="activity-step"
        aria-expanded={open}
        title={title}
        onClick={() => setChosen(!open)}
        className={cn(
          "group flex w-full cursor-pointer items-center gap-2.5 rounded-lg px-2 py-1.5 text-left text-sm transition-colors hover:bg-surface-elevated/70 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-brand/60",
          live && "border-l-2 border-brand bg-brand/5",
        )}
      >
        <span
          className={cn(
            "shrink-0",
            live ? "text-brand motion-safe:animate-pulse" : tone === "failed" ? "text-diff-del" : "text-neutral-500 dark:text-neutral-400",
          )}
        >
          {icon}
        </span>
        <span className="min-w-0 flex-1 truncate text-neutral-700 dark:text-neutral-300" title={title}>{label}</span>
        {meta && <span className="flex shrink-0 items-center gap-2 text-xs text-neutral-500 dark:text-neutral-400">{meta}</span>}
        <ChevronRight
          aria-hidden="true"
          className={cn("h-3.5 w-3.5 shrink-0 text-neutral-400 transition-transform", open && "rotate-90")}
        />
      </button>
      {open && (
        <div className={cn("ml-[1.65rem] border-l py-2 pl-4", live ? "border-brand/60" : "border-surface-border")}>{children}</div>
      )}
    </li>
  );
};

const DiffChips: React.FC<{ additions: number; deletions: number }> = ({ additions, deletions }) => (
  <span className="font-mono text-[12px]">
    <span className="text-diff-add">+{additions}</span> <span className="text-diff-del">−{deletions}</span>
  </span>
);

const firstLine = (text: string): string => {
  const line = text.replace(/[#*_`>]/g, "").split("\n").find((l) => l.trim()) ?? "";
  if (line.length <= 160) return line;
  return `${line.slice(0, 157).trimEnd()}…`;
};

/** A step's kind, with the start of its text on a smaller line below so the two never read as one sentence. */
const TitledPreview: React.FC<{ title: string; text: string }> = ({ title, text }) => (
  <span className="flex min-w-0 flex-col leading-tight">
    <span className="truncate text-neutral-600 dark:text-neutral-400">{title}</span>
    <span data-testid="step-preview" className="truncate text-xs text-neutral-500 dark:text-neutral-400">
      {firstLine(text)}
    </span>
  </span>
);

export const ActionGroup: React.FC<ActionGroupProps> = ({ entries, isActive = false }) => {
  // Null until the person toggles the group.
  const [chosenOpen, setChosenOpen] = useState<boolean | null>(null);
  // Set by the first thought written while the group runs, cleared when it stops. Following the
  // thought itself would close the group at every tool call and reopen it at the next thought.
  const [followingTurn, setFollowingTurn] = useState(false);
  const fileDiffs = useMissionStore((state) => state.fileDiffs);
  const selectChange = useMissionStore((state) => state.selectChange);
  const setIsRightPanelOpen = useMissionStore((state) => state.setIsRightPanelOpen);

  const summary = summarizeGroup(entries);
  // Only the last step of the running group can still be receiving its thought.
  const lastEntry = entries[entries.length - 1];
  const liveThoughtId = isActive && lastEntry?.reasoning && lastEntry.isReasoningActive ? lastEntry.id : null;
  if (liveThoughtId !== null && !followingTurn) setFollowingTurn(true);
  if (!isActive && followingTurn) setFollowingTurn(false);
  const isOpen = chosenOpen ?? (isActive && (followingTurn || liveThoughtId !== null));
  // What the command running now has printed shows under the group even while it is collapsed.
  const runningCall = [...entries].reverse().find((entry) => entry.toolCall && isPending(entry.toolCall))?.toolCall;

  const openInInspector = (path: string | undefined) => {
    if (!path || !fileDiffs.some((diff) => diff.path === path)) return;
    selectChange(path);
    setIsRightPanelOpen(true);
  };

  const [filter, setFilter] = useState<StepFilter>("all");

  const displayedEntries = entries.filter((entry) => {
    if (filter === "all") return true;
    if (filter === "edits") {
      return Boolean(
        (entry.toolCall && describeToolCall(entry.toolCall).kind === "edit") ||
          entry.toolCall?.name.includes("edit") ||
          entry.toolCall?.name.includes("write") ||
          entry.toolCall?.name.includes("patch")
      );
    }
    if (filter === "errors") {
      return Boolean(
        (entry.toolCall && isFailed(entry.toolCall)) ||
          entry.subagent?.status === "error" ||
          (entry.role === "SYSTEM" && entry.content.includes("Error"))
      );
    }
    if (filter === "subagents") {
      return Boolean(entry.subagent || entry.toolCall?.name === "delegate_subagent");
    }
    return true;
  });

  return (
    <div className="my-1 font-sans text-sm">
      <button
        type="button"
        data-testid="action-group-toggle"
        onClick={() => setChosenOpen(!isOpen)}
        aria-expanded={isOpen}
        className="group inline-flex max-w-full cursor-pointer items-center gap-2 rounded-lg px-2 py-1 text-left transition-colors hover:bg-surface-elevated/70 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-brand/60"
      >
        {isActive ? (
          <Loader2 aria-hidden="true" className="h-3.5 w-3.5 shrink-0 animate-spin text-brand" />
        ) : (
          <ChevronRight
            aria-hidden="true"
            className={cn("h-3.5 w-3.5 shrink-0 text-neutral-400 transition-transform", isOpen && "rotate-90")}
          />
        )}
        <span
          className="truncate text-neutral-600 dark:text-neutral-400 group-hover:text-foreground"
          title={isActive ? (summary.current ?? "Working…") : summary.text}
        >
          {isActive ? <span className="text-foreground">{summary.current ?? "Working…"}</span> : summary.text}
        </span>
        {isActive && summary.text !== "Thought it through" && (
          <span className="hidden truncate text-neutral-500 sm:inline" title={summary.text}>· {summary.text}</span>
        )}
        {summary.failed > 0 && <Badge tone="danger">{summary.failed} failed</Badge>}
      </button>

      {isActive && <LiveToolOutput callId={runningCall?.id} />}

      {isOpen && (
        <div className="mt-1 ml-1 space-y-1">
          {entries.length >= 8 && (
            <div className="flex items-center gap-1 px-1 py-0.5 text-[12px]" data-testid="action-group-filter-bar">
              {(["all", "edits", "errors", "subagents"] as const).map((mode) => (
                <button
                  key={mode}
                  type="button"
                  onClick={() => setFilter(mode)}
                  className={cn(
                    "rounded-md px-2 py-0.5 font-medium transition-colors cursor-pointer capitalize",
                    filter === mode
                      ? "bg-brand/15 text-brand"
                      : "text-neutral-500 hover:text-foreground hover:bg-surface-elevated"
                  )}
                >
                  {mode}
                </button>
              ))}
            </div>
          )}
          <ul className="space-y-0.5">
            {displayedEntries.map((entry) => (
              <React.Fragment key={entry.id}>
              {entry.reasoning && (
                <StepRow
                  icon={<Sparkles className="h-3.5 w-3.5" />}
                  title={entry.reasoning.trim()}
                  live={entry.id === liveThoughtId}
                  label={<TitledPreview title={entry.id === liveThoughtId ? "Thinking…" : "Thought"} text={entry.reasoning} />}
                  meta={
                    entry.timestamp ? (
                      <span suppressHydrationWarning className="font-mono text-[11px] text-neutral-600 dark:text-neutral-400">
                        {showMoment(entry.timestamp)}
                      </span>
                    ) : undefined
                  }
                >
                  <div className="max-h-[50vh] overflow-y-auto overscroll-contain pr-2 text-sm leading-relaxed text-neutral-600 dark:text-neutral-400 scrollbar-thin">
                    <MarkdownRenderer content={entry.reasoning} />
                  </div>
                </StepRow>
              )}

              {entry.content &&
                entry.content.trim().length > 0 &&
                !entry.toolCall &&
                !entry.subagent &&
                !entry.content.startsWith("Executing tool:") &&
                !entry.content.startsWith("Invoking tool:") &&
                !entry.content.startsWith("Delegating to subagent") && (
                <StepRow
                  icon={<Sparkles className="h-3.5 w-3.5 text-brand" />}
                  title={entry.content.trim()}
                  label={<TitledPreview title="Step intent" text={entry.content} />}
                  meta={
                    entry.timestamp ? (
                      <span suppressHydrationWarning className="font-mono text-[11px] text-neutral-600 dark:text-neutral-400">
                        {showMoment(entry.timestamp)}
                      </span>
                    ) : undefined
                  }
                >
                  <div className="max-h-[50vh] overflow-y-auto overscroll-contain pr-2 text-sm leading-relaxed text-neutral-600 dark:text-neutral-400 scrollbar-thin">
                    <MarkdownRenderer content={entry.content} />
                  </div>
                </StepRow>
              )}

              {entry.toolCall && (
                <ToolRow
                  call={entry.toolCall}
                  recordedDiff={fileDiffs.find((diff) => diff.path === describeToolCall(entry.toolCall!).path)}
                  onOpenInInspector={() => openInInspector(describeToolCall(entry.toolCall!).path)}
                  timestamp={entry.timestamp}
                />
              )}

              {entry.subagent && (
                <StepRow
                  icon={
                    entry.subagent.status === "running" ? (
                      <Loader2 className="h-3.5 w-3.5 animate-spin text-brand" />
                    ) : entry.subagent.status === "error" ? (
                      <AlertCircle className="h-3.5 w-3.5" />
                    ) : (
                      <Bot className="h-3.5 w-3.5" />
                    )
                  }
                  tone={entry.subagent.status === "error" ? "failed" : "default"}
                  title={`Delegated to ${entry.subagent.role.replace(/_/g, " ")}: ${entry.subagent.task}`}
                  label={
                    <>
                      <span>Delegated to </span>
                      <span className="font-medium text-foreground">{entry.subagent.role.replace(/_/g, " ")}</span>
                      <span className="ml-2 text-neutral-500" title={entry.subagent.task}>{entry.subagent.task}</span>
                    </>
                  }
                  meta={
                    <>
                      {entry.subagent.duration_ms ? <span>{formatElapsed(entry.subagent.duration_ms)}</span> : null}
                      {entry.timestamp ? (
                        <span suppressHydrationWarning className="font-mono text-[11px] text-neutral-600 dark:text-neutral-400">
                          {showMoment(entry.timestamp)}
                        </span>
                      ) : null}
                    </>
                  }
                >
                  <SubagentExecutionCard subagent={entry.subagent} />
                </StepRow>
              )}
            </React.Fragment>
          ))}
          </ul>
        </div>
      )}
    </div>
  );
};

const ToolRow: React.FC<{
  call: NonNullable<FlightLogEntry["toolCall"]>;
  recordedDiff?: React.ComponentProps<typeof ToolExecutionCard>["recordedDiff"];
  onOpenInInspector: () => void;
  timestamp?: string;
}> = ({ call, recordedDiff, onOpenInInspector, timestamp }) => {
  const step = describeToolCall(call);
  const Icon = KIND_ICON[step.kind];
  const failed = isFailed(call);
  const counts = step.kind === "edit" ? diffCounts(call, recordedDiff) : null;
  const toolTitle = step.target
    ? `${isPending(call) ? step.doing : step.done}: ${step.target}${step.where ? ` (in ${step.where})` : ""}`
    : isPending(call)
      ? step.doing
      : step.done;

  return (
    <StepRow
      tone={failed ? "failed" : "default"}
      icon={isPending(call) ? <Loader2 className="h-3.5 w-3.5 animate-spin text-brand" /> : failed ? <AlertCircle className="h-3.5 w-3.5" /> : <Icon className="h-3.5 w-3.5" />}
      title={toolTitle}
      label={
        <>
          <span>{isPending(call) ? step.doing : step.done}</span>
          {step.target && (
            <code className="ml-2 rounded bg-surface-elevated px-1.5 py-0.5 font-mono text-[12px] text-neutral-700 dark:text-neutral-300" title={step.target}>
              {step.target}
            </code>
          )}
          {step.where && (
            <span data-testid="step-where" className="ml-2 text-xs text-neutral-500 dark:text-neutral-400">
              in {step.where}
            </span>
          )}
        </>
      }
      meta={
        <>
          {counts && <DiffChips additions={counts.additions} deletions={counts.deletions} />}
          {failed && <span className="text-diff-del">failed</span>}
          {!isPending(call) && typeof call.duration_ms === "number" && call.duration_ms >= 1000 && (
            <span data-testid="step-duration" className="font-mono text-[11px] text-neutral-500">
              {formatElapsed(call.duration_ms)}
            </span>
          )}
          {timestamp && (
            <span suppressHydrationWarning className="font-mono text-[11px] text-neutral-600 dark:text-neutral-400">
              {showMoment(timestamp)}
            </span>
          )}
        </>
      }
    >
      <ToolExecutionCard toolCall={call} recordedDiff={recordedDiff} onOpenInInspector={onOpenInInspector} />
    </StepRow>
  );
};
