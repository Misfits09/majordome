"use client";

import React, { useCallback, useState } from "react";
import { Check, GitPullRequestDraft, X } from "lucide-react";
import { Badge, type BadgeTone } from "../../../components/ui/Badge";
import { Button } from "../../../components/ui/Button";
import { EmptyState } from "../../../components/ui/EmptyState";
import { Field, Select, Textarea } from "../../../components/ui/Field";
import { LineDiff } from "../../../components/ui/LineDiff";
import { SettingsPage } from "../../../components/settings/SettingsPage";
import { getJson, useLoad } from "../../../lib/useLoad";
import { LoadError } from "../../../components/ui/LoadError";

type Status = "pending" | "approved" | "rejected" | "all";

interface Proposal {
  id: string;
  agent_id: string;
  target_kind: "instructions" | "skill";
  target_name: string;
  summary: string;
  rationale: string;
  status: Exclude<Status, "all">;
  requested_by: string;
  created_at: number;
  decided_by: string | null;
  decision_note: string;
  change_request_url: string;
  base_content: string;
  proposed_content: string;
  session_id: string | null;
  edits: { old_text: string; new_text: string }[];
  /** While pending: the text the target holds now, and its name for an edited approval. */
  current_content: string;
  current_version: string;
}

const TONE: Record<Proposal["status"], BadgeTone> = {
  pending: "warning",
  approved: "success",
  rejected: "neutral",
};

function when(epoch: number): string {
  return new Date(epoch * 1000).toLocaleString();
}

/** What an unedited approval saves: the edits applied to the current text, as the API does it. */
function applied(proposal: Proposal): string {
  if (proposal.current_content === proposal.base_content) return proposal.proposed_content;
  let text = proposal.current_content;
  for (const edit of proposal.edits) text = text.replace(edit.old_text, () => edit.new_text);
  return text;
}

/** Changes agents proposed to their instructions and skills, for the people who may edit them. */
export default function ProposalsPage() {
  const [status, setStatus] = useState<Status>("pending");
  const [open, setOpen] = useState<Proposal | null>(null);
  const [draft, setDraft] = useState("");
  const [note, setNote] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const listProposals = useCallback(
    async () => ({ of: status, ...(await getJson<{ proposals: Proposal[] }>(`/v1/proposals?status=${status}`)) }),
    [status],
  );
  const { data, error: loadError, reload: load } = useLoad(listProposals);
  // The rows of the status shown, never those of the one just left.
  const rows = data?.of === status ? data.proposals : null;

  const read = async (id: string): Promise<Proposal | null> => {
    const res = await fetch(`/v1/proposals/${id}`);
    return res.ok ? ((await res.json()) as Proposal) : null;
  };

  const select = async (id: string) => {
    setError(null);
    const found = await read(id);
    if (!found) return;
    setOpen(found);
    setDraft(found.proposed_content);
    setNote("");
  };

  const decide = async (action: "approve" | "reject") => {
    if (!open) return;
    setBusy(true);
    setError(null);
    const edited = draft !== open.proposed_content;
    // An edited text replaces the target whole: it names the version it was written against.
    const replacement = edited ? { content: draft, base_version: open.current_version } : {};
    const body = action === "approve" ? { note, ...replacement } : { note };
    const url =
      action === "approve" ? `/v1/proposals/${open.id}/approve` : `/v1/proposals/${open.id}/reject`;
    const res = await fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    setBusy(false);
    if (!res.ok) {
      const detail = ((await res.json().catch(() => ({}))) as { detail?: string }).detail;
      setError(detail ?? "The decision was not saved.");
      // Show the text as it is now; the reviewer's own edit stays in the box to be reconciled.
      const latest = res.status === 409 ? await read(open.id) : null;
      if (latest) setOpen(latest);
      return;
    }
    setOpen(null);
    await load();
  };

  return (
    <SettingsPage
      section="Build"
      title="Proposals"
      icon={<GitPullRequestDraft className="h-5 w-5" aria-hidden="true" />}
      description="Changes agents propose to their own instructions and skills. Nothing changes until you approve it; you see the proposals of the agents and skills you may edit."
      actions={
        <Field label="Status" className="w-40">
          {(control) => (
            <Select
              {...control}
              data-testid="proposals-status"
              value={status}
              onChange={(e) => setStatus(e.target.value as Status)}
            >
              <option value="pending">Pending</option>
              <option value="approved">Approved</option>
              <option value="rejected">Rejected</option>
              <option value="all">All</option>
            </Select>
          )}
        </Field>
      }
    >
      <LoadError what="the proposals" error={loadError} onRetry={() => void load()} />
      {rows === null ? (
        !loadError && (
          <p role="status" className="text-xs text-neutral-600 dark:text-neutral-400">
            Loading proposals…
          </p>
        )
      ) : rows.length === 0 ? (
        <EmptyState
          icon={<GitPullRequestDraft className="h-5 w-5" aria-hidden="true" />}
          title="No proposals"
          description="Turn on “Propose changes” in an agent's Sandbox section to let it suggest edits here."
        />
      ) : (
        <ul className="space-y-2" data-testid="proposals-list">
          {rows.map((p) => (
            <li key={p.id}>
              <button
                type="button"
                onClick={() => void select(p.id)}
                className="w-full rounded-lg border border-border bg-surface-card p-3.5 text-left hover:border-brand/30"
              >
                <div className="flex flex-wrap items-center gap-2">
                  <Badge tone={TONE[p.status]}>{p.status}</Badge>
                  <span className="text-sm font-medium text-foreground">{p.summary}</span>
                </div>
                <p className="mt-1 text-xs text-neutral-600 dark:text-neutral-400">
                  {p.target_kind === "skill" ? `Skill “${p.target_name}”` : `Instructions of ${p.target_name}`} ·{" "}
                  {when(p.created_at)}
                  {p.requested_by ? ` · while answering ${p.requested_by}` : ""}
                </p>
              </button>
            </li>
          ))}
        </ul>
      )}

      {open && (
        <section
          aria-label="Proposal"
          data-testid="proposal-detail"
          className="space-y-4 rounded-lg border border-border bg-surface-card p-4"
        >
          <div className="space-y-1">
            <h2 className="text-base font-semibold text-foreground">{open.summary}</h2>
            <p className="whitespace-pre-wrap text-sm text-neutral-700 dark:text-neutral-300">{open.rationale}</p>
          </div>
          {open.session_id && (
            <a href={`/chat/${open.session_id}`} className="text-sm text-brand underline">
              The session it was proposed in
            </a>
          )}
          <div className="grid gap-4 md:grid-cols-2">
            <Field label={open.status === "pending" ? "Current text" : "Text it was proposed on"}>
              {(control) => (
                <Textarea
                  {...control}
                  data-testid="proposal-current"
                  readOnly
                  rows={14}
                  value={open.status === "pending" ? open.current_content : open.base_content}
                  className="font-mono text-xs"
                />
              )}
            </Field>
            <Field
              label={open.status === "pending" ? "Proposed text (you may edit it before approving)" : "Saved text"}
            >
              {(control) => (
                <Textarea
                  {...control}
                  data-testid="proposal-text"
                  readOnly={open.status !== "pending"}
                  rows={14}
                  value={draft}
                  onChange={(e) => setDraft(e.target.value)}
                  className="font-mono text-xs"
                />
              )}
            </Field>
          </div>
          {open.status === "pending" && draft !== open.proposed_content && (
            <p className="text-[12px] text-amber-700 dark:text-amber-400">
              You edited the text: approving saves it whole, as compared below with the current one.
            </p>
          )}
          <LineDiff
            label="Differences"
            before={open.status === "pending" ? open.current_content : open.base_content}
            after={open.status === "pending" && draft === open.proposed_content ? applied(open) : draft}
          />
          {open.status === "pending" ? (
            <>
              <Field label="Note for the agent" hint="The agent reads it with list_my_proposals.">
                {(control) => (
                  <Textarea
                    {...control}
                    data-testid="proposal-note"
                    rows={2}
                    value={note}
                    onChange={(e) => setNote(e.target.value)}
                  />
                )}
              </Field>
              {error && (
                <p role="alert" className="text-sm text-red-700 dark:text-red-400">
                  {error}
                </p>
              )}
              <div className="flex gap-2">
                <Button
                  variant="primary"
                  disabled={busy}
                  data-testid="proposal-approve"
                  onClick={() => void decide("approve")}
                >
                  <Check className="h-4 w-4" aria-hidden="true" /> Approve
                </Button>
                <Button disabled={busy} data-testid="proposal-reject" onClick={() => void decide("reject")}>
                  <X className="h-4 w-4" aria-hidden="true" /> Reject
                </Button>
              </div>
            </>
          ) : (
            <>
              {open.decision_note && (
                <p className="text-sm text-neutral-700 dark:text-neutral-300">Note: {open.decision_note}</p>
              )}
              {open.change_request_url && (
                <p className="text-sm text-neutral-700 dark:text-neutral-300" data-testid="proposal-pull-request">
                  This skill follows its repository: approving opened{" "}
                  <a href={open.change_request_url} target="_blank" rel="noreferrer" className="text-brand underline">
                    a pull request
                  </a>
                  ; the skill changes once it is merged.
                </p>
              )}
            </>
          )}
        </section>
      )}
    </SettingsPage>
  );
}
