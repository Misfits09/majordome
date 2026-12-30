"use client";

import React, { useCallback, useState } from "react";
import { RotateCcw, Save } from "lucide-react";
import { getJson, UNREACHABLE, useLoad } from "../lib/useLoad";
import { LoadError } from "./ui/LoadError";
import { formatMoment } from "../lib/time";

interface Checkpoint {
  name: string;
  sha: string;
  created_at: number;
}

/** Git checkpoints of the files, the agent's or yours, each with a way back to it. */
export const CheckpointsPanel: React.FC<{ sessionId: string }> = ({ sessionId }) => {
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState<string | null>(null);
  const [confirming, setConfirming] = useState<string | null>(null);

  const load = useCallback(
    () => getJson<{ available?: boolean; checkpoints?: Checkpoint[] }>(`/v1/sessions/${sessionId}/checkpoints`),
    [sessionId],
  );
  const { data, error, reload } = useLoad(load);
  // null until the server has said: nothing is offered that may be taken away under the focus.
  const available = data ? Boolean(data.available) : null;
  const checkpoints = data?.checkpoints ?? [];

  const call = async (url: string, body: unknown, success: (answer: { saved_as?: string }) => string) => {
    setBusy(true);
    setMessage(null);
    try {
      const res = await fetch(url, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      if (!res.ok) {
        const err = await res.json().catch(() => ({}));
        setMessage(err.detail || `Failed (HTTP ${res.status}).`);
      } else {
        setMessage(success(await res.json().catch(() => ({}))));
        await reload();
      }
    } catch {
      setMessage(UNREACHABLE);
    } finally {
      setBusy(false);
      setConfirming(null);
    }
  };

  return (
    <section data-testid="checkpoints-panel" aria-label="Checkpoints" className="space-y-2">
      <div className="flex items-center justify-between">
        <h3 className="text-[12px] font-mono uppercase tracking-wider text-neutral-400">
          Checkpoints
        </h3>
        <button
          type="button"
          data-testid="checkpoint-create"
          disabled={busy || !available}
          onClick={() => void call(`/v1/sessions/${sessionId}/checkpoints`, {}, () => "Checkpoint created.")}
          className="inline-flex items-center gap-1 px-2 py-1 rounded-md border border-surface-border text-[12px] text-neutral-300 hover:bg-surface-elevated disabled:opacity-40 cursor-pointer"
        >
          <Save className="w-3 h-3" /> Save now
        </button>
      </div>
      {available === false && (
        <p className="text-[12px] text-neutral-500">
          Available once the sandbox is running a git workspace.
        </p>
      )}
      <LoadError what="the checkpoints" error={error} onRetry={() => void reload()} />
      {data && available && checkpoints.length === 0 && (
        <p className="text-[12px] text-neutral-500">
          None yet. One is saved automatically before the agent first changes anything in a turn.
        </p>
      )}
      <ul className="space-y-1">
        {checkpoints.map((c) => (
          <li
            key={c.name}
            data-testid="checkpoint-item"
            className="flex items-center justify-between gap-2 text-[12px] font-mono text-neutral-300"
          >
            <span className="truncate" title={`${c.name} @ ${c.sha}`}>
              {c.name.replace("majordome-checkpoint-", "#")} ·{" "}
              {formatMoment(c.created_at * 1000)}
            </span>
            {confirming === c.name ? (
              <span className="flex gap-1">
                <button
                  type="button"
                  data-testid="checkpoint-confirm"
                  disabled={busy}
                  onClick={() =>
                    void call(
                      `/v1/sessions/${sessionId}/checkpoints/rewind`,
                      { reference: c.name, mode: "files" },
                      ({ saved_as }) =>
                        `Files restored.${saved_as ? ` What they were is saved in ${saved_as}.` : ""}`,
                    )
                  }
                  className="px-2 py-0.5 rounded bg-amber-500/20 border border-amber-500/40 text-amber-800 dark:text-amber-200 cursor-pointer"
                >
                  Restore files
                </button>
                <button
                  type="button"
                  onClick={() => setConfirming(null)}
                  className="px-2 py-0.5 rounded border border-surface-border cursor-pointer"
                >
                  Cancel
                </button>
              </span>
            ) : (
              <button
                type="button"
                data-testid="checkpoint-rewind"
                aria-label={`Restore the files of ${c.name}`}
                disabled={busy}
                onClick={() => setConfirming(c.name)}
                className="inline-flex items-center gap-1 px-2 py-0.5 rounded border border-surface-border hover:bg-surface-elevated cursor-pointer"
              >
                <RotateCcw className="w-3 h-3" /> Restore
              </button>
            )}
          </li>
        ))}
      </ul>
      {message && (
        <p role="status" className="text-[12px] text-sky-800 dark:text-sky-300">
          {message}
        </p>
      )}
    </section>
  );
};
