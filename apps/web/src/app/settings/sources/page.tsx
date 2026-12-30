"use client";

import React, { useState } from "react";
import { AlertCircle, ExternalLink, GitBranch, Plus, RefreshCw, Trash2 } from "lucide-react";
import { Badge, type BadgeTone } from "../../../components/ui/Badge";
import { Button } from "../../../components/ui/Button";
import { useDelete } from "../../../lib/useDelete";
import { EmptyState } from "../../../components/ui/EmptyState";
import { Field, Input, Select } from "../../../components/ui/Field";
import { SettingsPage } from "../../../components/settings/SettingsPage";
import { OwnerBadge, OwnerSelect } from "../../../components/settings/Owner";
import { useOwnedSections } from "../../../lib/useOwnedSections";
import { OwnerScopeNotice } from "../../../components/settings/resources/OwnerScopeNotice";
import { sendJson, shortCommit, type ExternalSource } from "../../../lib/external-sources";
import { ownerFields, type OwnerKey } from "../../../lib/ownership";
import { LoadError } from "../../../components/ui/LoadError";
import { getJson, useLoad } from "../../../lib/useLoad";

const COMMIT = /^[0-9a-fA-F]{40}$/;
const STATUS_TONE: Record<ExternalSource["status"], BadgeTone> = { ok: "success", error: "danger", pending: "neutral" };
const STATUS_LABEL: Record<ExternalSource["status"], string> = { ok: "In sync", error: "Read failed", pending: "Not read yet" };

function when(epoch: number | null): string {
  return epoch ? new Date(epoch * 1000).toLocaleString() : "never";
}

interface ConnectFormProps {
  creatable: OwnerKey[];
  startOwner: OwnerKey;
  onConnected: (source: ExternalSource) => void;
  onCancel: () => void;
}

/** Connect a repository: which one, which branch, for which owner, read with what. */
const ConnectForm: React.FC<ConnectFormProps> = ({ creatable, startOwner, onConnected, onCancel }) => {
  const [repository, setRepository] = useState("");
  const [follow, setFollow] = useState<"branch" | "commit">("branch");
  const [ref, setRef] = useState("main");
  const [name, setName] = useState("");
  const [owner, setOwner] = useState<OwnerKey>(startOwner);
  const [auth, setAuth] = useState<"app" | "member">("app");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const pinned = follow === "commit";
  const usableRef = !pinned || COMMIT.test(ref.trim());

  const submit = async () => {
    setBusy(true);
    setError(null);
    try {
      const source = await sendJson<ExternalSource>("/v1/external-sources", "POST", {
        repository: repository.trim(),
        ref: ref.trim() || "main",
        name: name.trim(),
        auth: owner === "me" ? auth : "app",
        ...ownerFields(owner),
      });
      onConnected(source);
    } catch (err) {
      setError(err instanceof Error ? err.message : "The source was not connected.");
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="space-y-4 rounded-lg border border-brand/40 bg-surface p-5" data-testid="source-connect-form">
      <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
        <Field label="Repository *" hint="owner/name or its GitHub URL">
          {(control) => (
            <Input {...control} data-testid="source-repository" placeholder="acme/agent-skills" value={repository} onChange={(e) => setRepository(e.target.value)} />
          )}
        </Field>
        <Field label="Keep the skills">
          {(control) => (
            <Select
              {...control}
              data-testid="source-follow"
              value={follow}
              onChange={(e) => {
                setFollow(e.target.value as "branch" | "commit");
                setRef(e.target.value === "branch" ? "main" : "");
              }}
            >
              <option value="branch">Up to date with a branch</option>
              <option value="commit">Pinned to a commit</option>
            </Select>
          )}
        </Field>
        <Field
          label={pinned ? "Commit SHA *" : "Branch"}
          hint={pinned ? "The full 40-character SHA; the skills change only when you move the pin" : "The branch the skills follow"}
        >
          {(control) => <Input {...control} data-testid="source-ref" value={ref} onChange={(e) => setRef(e.target.value)} />}
        </Field>
        <Field label="Name" hint="Shown on the skills it feeds; the repository when empty">
          {(control) => <Input {...control} data-testid="source-name" value={name} onChange={(e) => setName(e.target.value)} />}
        </Field>
        <OwnerSelect testId="source-owner" value={owner} options={creatable} onChange={setOwner} label="Owner (who can import from it)" />
      </div>
      {!pinned && (
        <p className="flex items-start gap-1.5 text-[12px] text-amber-700 dark:text-amber-400" data-testid="source-branch-warning">
          <AlertCircle className="mt-0.5 h-3.5 w-3.5 shrink-0" aria-hidden="true" />
          Anyone who can push to this branch changes these skills, scripts included, for everyone who uses them, with no review
          here. Pin a commit to decide when they change.
        </p>
      )}
      {owner === "me" && (
        <Field
          label="Read it with"
          hint="With your own account, its skills only go to your personal skills, and your linked GitHub account must be able to read the repository."
        >
          {(control) => (
            <Select {...control} data-testid="source-auth" value={auth} onChange={(e) => setAuth(e.target.value as "app" | "member")} className="max-w-xs">
              <option value="app">The organization&apos;s GitHub App</option>
              <option value="member">My linked GitHub account</option>
            </Select>
          )}
        </Field>
      )}
      {error && <p className="text-xs text-rose-600 dark:text-rose-400" role="alert">{error}</p>}
      <div className="flex justify-end gap-2 border-t border-border/60 pt-3">
        <Button size="sm" variant="ghost" onClick={onCancel}>Cancel</Button>
        <Button size="sm" variant="primary" data-testid="source-connect-submit" disabled={busy || !repository.trim() || !usableRef} onClick={() => void submit()}>
          Connect and read
        </Button>
      </div>
    </div>
  );
};

/** Moving the pin of a source is how its skills change. */
const MovePin: React.FC<{ busy: boolean; onMove: (commit: string) => void }> = ({ busy, onMove }) => {
  const [commit, setCommit] = useState("");
  return (
    <div className="flex flex-wrap items-end gap-2">
      <Field label="Move the pin to" className="w-full max-w-md">
        {(control) => (
          <Input {...control} data-testid="source-pin" placeholder="Full commit SHA" value={commit} onChange={(e) => setCommit(e.target.value)} />
        )}
      </Field>
      <Button size="sm" variant="secondary" data-testid="source-pin-move" disabled={busy || !COMMIT.test(commit.trim())} onClick={() => onMove(commit.trim())}>
        Move pin
      </Button>
    </div>
  );
};

const SourceCard: React.FC<{
  source: ExternalSource;
  onSync: () => void;
  onDelete: () => void;
  onMovePin: (commit: string) => void;
  busy: boolean;
}> = ({ source, onSync, onDelete, onMovePin, busy }) => (
  <li className="space-y-2 rounded-lg border border-border bg-surface-card p-4" data-testid="source-card" data-source-id={source.id}>
    <div className="flex flex-wrap items-start justify-between gap-3">
      <div className="min-w-0 space-y-1">
        <div className="flex flex-wrap items-center gap-2">
          <GitBranch className="h-4 w-4 text-brand" aria-hidden="true" />
          <span className="text-sm font-semibold text-foreground">{source.name}</span>
          <OwnerBadge owned={source} />
          <Badge tone={STATUS_TONE[source.status]} data-testid="source-status">{STATUS_LABEL[source.status]}</Badge>
          {source.auth === "member" && <Badge>Your GitHub account</Badge>}
        </div>
        <a href={source.url} target="_blank" rel="noreferrer" className="inline-flex items-center gap-1 text-xs text-brand hover:underline">
          {source.repository} · {source.pinned ? `pinned at ${shortCommit(source.ref)}` : source.ref}
          <ExternalLink className="h-3 w-3" aria-hidden="true" />
        </a>
        <p className="text-xs text-muted-foreground">
          {source.skill_count} skills{source.has_manifest ? ` in ${source.plugin_count} plugins` : ""} · {source.imported_count} imported ·
          read {when(source.last_synced_at)}
          {source.last_commit ? ` at ${shortCommit(source.last_commit)}` : ""}
        </p>
      </div>
      {source.can_manage && (
        <div className="flex items-center gap-2">
          <Button size="sm" variant="secondary" data-testid="source-sync" disabled={busy} onClick={onSync}>
            <RefreshCw className="h-3.5 w-3.5" aria-hidden="true" />
            Synchronise
          </Button>
          <Button size="sm" variant="danger" aria-label={`Disconnect ${source.name}`} onClick={onDelete}>
            <Trash2 className="h-3.5 w-3.5" aria-hidden="true" />
          </Button>
        </div>
      )}
    </div>
    {source.last_error && (
      <p className="flex items-start gap-1.5 text-xs text-rose-600 dark:text-rose-400" data-testid="source-error">
        <AlertCircle className="mt-0.5 h-3.5 w-3.5 shrink-0" aria-hidden="true" />
        {source.last_error}
      </p>
    )}
    {(source.attention ?? []).map((line) => (
      <p key={line} className="text-[12px] text-amber-700 dark:text-amber-400" data-testid="source-attention">{line}</p>
    ))}
    {source.pinned && source.can_manage && <MovePin busy={busy} onMove={onMovePin} />}
    {source.notes.map((note) => (
      <p key={note} className="text-[12px] text-amber-700 dark:text-amber-400">{note}</p>
    ))}
  </li>
);

const readSources = () => getJson<ExternalSource[]>("/v1/external-sources");
const NONE: ExternalSource[] = [];

/** Repositories skills are imported from and kept in sync with. */
export default function SourcesPage() {
  const deletion = useDelete();
  const { data, error: loadError, reload: load } = useLoad(readSources);
  const sources = data ?? NONE;
  const [connecting, setConnecting] = useState(false);
  const [busy, setBusy] = useState<string | null>(null);
  const [banner, setBanner] = useState<string | null>(null);
  const sections = useOwnedSections(sources);


  const sync = async (source: ExternalSource) => {
    setBusy(source.id);
    try {
      const result = await sendJson<{ updated: number; missing: number; error: string }>(`/v1/external-sources/${source.id}/sync`, "POST");
      setBanner(result.error ? `Read failed: ${result.error}` : `Synchronised ${source.name}: ${result.updated} updated, ${result.missing} no longer in the repository.`);
      await load();
    } catch (err) {
      setBanner(err instanceof Error ? err.message : "The source was not synchronised.");
    } finally {
      setBusy(null);
    }
  };

  const movePin = async (source: ExternalSource, commit: string) => {
    setBusy(source.id);
    try {
      const moved = await sendJson<ExternalSource>(`/v1/external-sources/${source.id}`, "PUT", { ref: commit });
      setBanner(moved.status === "ok" ? `${source.name} is now pinned at ${shortCommit(commit)}.` : `Read failed: ${moved.last_error}`);
      await load();
    } catch (err) {
      setBanner(err instanceof Error ? err.message : "The pin was not moved.");
    } finally {
      setBusy(null);
    }
  };

  const remove = async (source: ExternalSource) => {
    const done = await deletion.remove({
      title: `Disconnect “${source.name}”?`,
      message: "Its skills stay, no longer synchronised: they can then be edited here.",
      confirmLabel: "Disconnect",
      url: `/v1/external-sources/${source.id}`,
    });
    if (done) await load();
  };

  const visible = [...(sections.mine ?? []), ...sections.teamSections.flatMap((t) => t.items), ...(sections.org ?? [])];

  return (
    <SettingsPage
      section="Build"
      title="Sources"
      icon={<GitBranch className="h-5 w-5" aria-hidden="true" />}
      description="Repositories skills are imported from. The repository stays their source of truth: they follow it on every push, and a change to one becomes a pull request."
      actions={
        sections.creatable.length > 0 && (
          <Button size="sm" variant="secondary" data-testid="source-connect" onClick={() => setConnecting(true)}>
            <Plus className="h-3.5 w-3.5" aria-hidden="true" />
            Connect a repository
          </Button>
        )
      }
    >
      {deletion.ui}
      <OwnerScopeNotice noun="sources" />
      {banner && (
        <p className="rounded-lg border border-border bg-surface-elevated p-3 text-xs text-foreground" role="status" data-testid="source-banner">
          {banner}
        </p>
      )}
      {connecting && sections.startOwner && (
        <ConnectForm
          creatable={sections.creatable}
          startOwner={sections.startOwner}
          onCancel={() => setConnecting(false)}
          onConnected={(source) => {
            setConnecting(false);
            setBanner(source.status === "ok" ? `Connected ${source.name}: ${source.skill_count} skills found.` : `Connected ${source.name}, but it could not be read.`);
            void load();
          }}
        />
      )}
      <LoadError what="the sources" error={loadError} onRetry={() => void load()} />
      {data === null ? (
        !loadError && (
          <p role="status" className="text-xs text-neutral-600 dark:text-neutral-400">
            Loading sources…
          </p>
        )
      ) : visible.length === 0 ? (
        <EmptyState
          icon={<GitBranch className="h-6 w-6" aria-hidden="true" />}
          title="No repository connected"
          description="Connect a repository of skills (folders with a SKILL.md, grouped by plugin when it has a marketplace.json); then import them from the Skills page."
        />
      ) : (
        <ul className="space-y-3">
          {visible.map((source) => (
            <SourceCard key={source.id} source={source} busy={busy === source.id} onSync={() => void sync(source)} onDelete={() => void remove(source)} onMovePin={(commit) => void movePin(source, commit)} />
          ))}
        </ul>
      )}
    </SettingsPage>
  );
}
