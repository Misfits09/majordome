"use client";

import React from "react";
import Link from "next/link";
import { ExternalLink, Workflow } from "lucide-react";
import { threadBindingOf } from "../lib/channels";
import { useMissionStore } from "../lib/store";
import { ChannelIcon } from "./ChannelIcon";
import { HarnessIcon } from "./HarnessIcon";
import { harnessExplanation, sessionHarnesses } from "../lib/harness";
import { useShallow } from "zustand/react/shallow";

/** A one-line note above the conversation: a mark, what it means, and where to go about it. */
const NoteStrip: React.FC<{ testId: string; icon: React.ReactNode; text: string; action?: React.ReactNode; data?: Record<string, string> }> = ({ testId, icon, text, action, data }) => (
  <div
    role="note"
    data-testid={testId}
    {...data}
    className="flex items-center justify-between gap-3 border-b border-surface-border bg-surface-card px-4 py-1.5 text-xs text-neutral-600 dark:text-neutral-300 sm:px-6"
  >
    <span className="flex min-w-0 items-center gap-2">
      {icon}
      <span className="truncate">{text}</span>
    </span>
    {action}
  </div>
);

const actionLink = "inline-flex shrink-0 items-center gap-1 font-medium text-brand hover:underline";

/** A strip above the conversation of a session that lives elsewhere too (a chat thread, a GitHub
 * issue) or that an event there started (a merge request, a ticket): where, and a link to it. */
export const ThreadBanner: React.FC = () => {
  const session = useMissionStore((state) => state.session);
  const binding = threadBindingOf(session);
  if (!binding) return null;
  const where = binding.platform === "github"
    ? "a GitHub issue or pull request"
    : binding.direct
      ? `a ${binding.label} direct message`
      : binding.private
        ? `a private ${binding.label} request`
        : `a ${binding.label} thread`;
  return (
    <NoteStrip
      testId="thread-banner"
      data={{ "data-platform": binding.platform }}
      icon={<ChannelIcon platform={binding.platform} />}
      text={
        binding.startedBy
          ? `${binding.label} started this session: ${binding.startedBy}.`
          : `This session is bound to ${where}: answers are posted there too.`
      }
      action={
        binding.url && (
          <a href={binding.url} target="_blank" rel="noopener noreferrer" data-testid="open-thread" className={actionLink}>
            Open in {binding.label} <ExternalLink className="h-3 w-3" aria-hidden="true" />
          </a>
        )
      }
    />
  );
};

/** A strip above the conversation of a session a mission started: where the mission lives. */
export const MissionBanner: React.FC = () => {
  const session = useMissionStore((state) => state.session);
  const metadata = session?.metadata;
  const missionId = metadata && typeof metadata.mission_id === "string" ? metadata.mission_id : "";
  if (!missionId) return null;
  return (
    <NoteStrip
      testId="mission-banner"
      icon={<Workflow className="h-3.5 w-3.5 shrink-0 text-brand" aria-hidden="true" />}
      text="A mission started this session; where its result goes is set on the mission."
      action={
        <Link href="/missions" className={actionLink}>
          Open Missions
        </Link>
      }
    />
  );
};

/** A strip above the conversation of a session an external harness runs: which program, where,
 * who pays, and where the person's plan and runners are set up. */
export const HarnessBanner: React.FC = () => {
  const { session, agentHarness } = useMissionStore(
    useShallow((state) => ({
      session: state.session,
      agentHarness: state.inferenceMode === "agent" ? state.activeAgent?.harness ?? null : null,
    })),
  );
  const kind = sessionHarnesses(session?.metadata, agentHarness)[0];
  if (!kind) return null;
  const current = agentHarness?.kind === kind ? agentHarness : null;
  return (
    <NoteStrip
      testId="harness-banner"
      data={{ "data-harness": kind }}
      icon={<HarnessIcon kind={kind} />}
      text={harnessExplanation(kind, current?.host, current?.auth)}
      action={
        <Link href="/settings/user/harness" className={actionLink}>
          Plan &amp; runners
        </Link>
      }
    />
  );
};
