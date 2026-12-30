"use client";

import React, { useCallback, useState } from "react";
import { Save } from "lucide-react";
import { detailOf } from "../lib/responseDetail";
import { formatBytes } from "../lib/session-usage";
import { useMissionStore } from "../lib/store";
import { useCanWriteSession } from "../lib/useCanWriteSession";
import { getJson, UNREACHABLE, useLoad } from "../lib/useLoad";
import { Button } from "./ui/Button";
import { useConfirm } from "./ui/ConfirmDialog";
import { LoadError } from "./ui/LoadError";

interface Snapshot {
  id: string;
  label: string;
  created_at: number;
  size_bytes: number | null;
}

/** Copies of the whole workspace (every repository, uncommitted work too), kept by the platform. */
export const SnapshotsPanel: React.FC<{ sessionId: string }> = ({ sessionId }) => {
  const base = `/v1/sessions/${sessionId}/snapshots`;
  const canWrite = useCanWriteSession();
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState<string | null>(null);
  const [confirm, confirmDialog] = useConfirm();
  const load = useCallback(() => getJson<{ snapshots: Snapshot[] }>(base), [base]);
  const { data, error, reload } = useLoad(load);
  const snapshots = [...(data?.snapshots ?? [])].reverse();

  const call = async (url: string, init: RequestInit, done: string) => {
    setBusy(true);
    setMessage(null);
    try {
      const res = await fetch(url, init);
      if (res.ok) {
        setMessage(done);
        // The files shown are read again.
        useMissionStore.getState().bumpChanges();
      } else {
        setMessage(await detailOf(res, `Failed (HTTP ${res.status}).`));
      }
      await reload();
    } catch {
      setMessage(UNREACHABLE);
    } finally {
      setBusy(false);
    }
  };

  const save = () =>
    call(base, { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" }, "Snapshot saved.");

  const restore = async (snapshot: Snapshot) => {
    const agreed = await confirm({
      title: "Restore this snapshot?",
      message:
        "The whole workspace is replaced by the snapshot: what changed since it was saved is lost. Save a snapshot first to keep it. The conversation stays as it is.",
      confirmLabel: "Restore workspace",
      tone: "danger",
    });
    if (agreed) await call(`${base}/${snapshot.id}/restore`, { method: "POST" }, "Workspace restored. Your next message restarts the sandbox on it.");
  };

  const remove = async (snapshot: Snapshot) => {
    const agreed = await confirm({
      title: "Delete this snapshot?",
      message: "It cannot be restored afterwards.",
      confirmLabel: "Delete",
      tone: "danger",
    });
    if (agreed) await call(`${base}/${snapshot.id}`, { method: "DELETE" }, "Snapshot deleted.");
  };

  return (
    <section data-testid="snapshots-panel" aria-label="Workspace snapshots" className="space-y-2">
      {confirmDialog}
      <div className="flex items-center justify-between gap-2">
        <h3 className="text-[12px] font-mono uppercase tracking-wider text-neutral-600 dark:text-neutral-400">
          Workspace snapshots
        </h3>
        {canWrite && (
          <Button size="sm" data-testid="snapshot-create" disabled={busy} onClick={() => void save()}>
            <Save className="h-3 w-3" aria-hidden="true" /> Save snapshot
          </Button>
        )}
      </div>
      <LoadError what="the snapshots" error={error} onRetry={() => void reload()} />
      {data && snapshots.length === 0 && (
        <p className="text-[12px] text-neutral-600 dark:text-neutral-400">
          None yet. A snapshot copies the whole workspace, and saving one needs a running sandbox.
        </p>
      )}
      <ul className="space-y-1.5">
        {snapshots.map((snapshot) => (
          <li key={snapshot.id} data-testid="snapshot-item" className="flex flex-wrap items-center gap-x-2 gap-y-1 text-[12px] text-foreground">
            <span className="min-w-0 flex-1 [overflow-wrap:anywhere]">
              {snapshot.label}
              <span className="block text-neutral-600 dark:text-neutral-400">
                {new Date(snapshot.created_at * 1000).toLocaleString()}
                {snapshot.size_bytes ? ` · ${formatBytes(snapshot.size_bytes)}` : ""}
              </span>
            </span>
            {canWrite && (
              <>
                <Button size="sm" data-testid="snapshot-restore" disabled={busy} onClick={() => void restore(snapshot)}>
                  Restore
                </Button>
                <Button size="sm" variant="danger" data-testid="snapshot-delete" disabled={busy} onClick={() => void remove(snapshot)}>
                  Delete
                </Button>
              </>
            )}
          </li>
        ))}
      </ul>
      {message && (
        <p role="status" data-testid="snapshot-message" className="text-[12px] text-sky-800 dark:text-sky-300">
          {message}
        </p>
      )}
    </section>
  );
};
