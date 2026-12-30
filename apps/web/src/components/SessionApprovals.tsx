"use client";

import React, { useCallback, useEffect, useRef, useState } from "react";
import { Trash2 } from "lucide-react";
import { useMissionStore } from "../lib/store";
import { useCockpitRequest } from "../lib/cockpit-events";
import { useDismiss } from "../lib/useDismiss";
import { useClampIntoViewport } from "../lib/useClampIntoViewport";
import { IconButton } from "./ui/IconButton";

interface SessionRule {
  id: string;
  tool: string;
  command: string;
}

/** What this session no longer asks about ("Allow for this session"), each revocable. */
export const SessionApprovals: React.FC = () => {
  const sessionId = useMissionStore((s) => (s.session && !s.session.is_draft ? s.session.session_id : null));
  const [loaded, setLoaded] = useState<{ sessionId: string; rules: SessionRule[] } | null>(null);
  const [open, setOpen] = useState(false);
  const [error, setError] = useState("");
  const root = useRef<HTMLDivElement>(null);
  const popover = useRef<HTMLDivElement>(null);

  useDismiss(root, open, () => setOpen(false));
  useClampIntoViewport(popover, open);

  const load = useCallback(async () => {
    if (!sessionId || sessionId === "draft") return;
    const res = await fetch(`/v1/sessions/${sessionId}/approval-rules`).catch(() => null);
    if (!res?.ok) return;
    const body = (await res.json()) as { rules: SessionRule[] };
    // A late answer about the session left behind must not replace the open one's.
    if (useMissionStore.getState().session?.session_id !== sessionId) return;
    setLoaded({ sessionId, rules: body.rules });
  }, [sessionId]);

  useEffect(() => {
    void load();
  }, [load]);
  useCockpitRequest("approval-rules-changed", load);

  // Another session's answer never shows under this one.
  const rules = loaded?.sessionId === sessionId ? loaded.rules : [];
  if (rules.length === 0) return null;

  const revoke = async (id: string) => {
    setError("");
    const res = await fetch(`/v1/sessions/${sessionId}/approval-rules/${id}`, { method: "DELETE" }).catch(() => null);
    // Gone already is as good as revoked.
    if (!res?.ok && res?.status !== 404) setError("Could not revoke it. Only people who may write here can.");
    await load();
  };

  return (
    <div ref={root} className="relative inline-flex">
      <button
        type="button"
        data-testid="session-approvals"
        aria-expanded={open}
        onClick={() => {
          setOpen((value) => !value);
          void load();
        }}
        className="cursor-pointer whitespace-nowrap px-2 py-1 text-xs text-foreground hover:bg-elevated sm:px-2.5 sm:py-1.5"
        title="Calls this session no longer asks about"
      >
        {rules.length} allowed
      </button>
      {open && (
        <div
          ref={popover}
          role="dialog"
          aria-label="Allowed for this session"
          className="absolute bottom-full left-0 z-50 mb-2 w-[min(22rem,calc(100vw-1rem))] rounded-xl border border-border bg-surface-elevated p-3 text-xs text-foreground shadow-xl"
        >
          <p className="font-semibold">Allowed for this session</p>
          <p className="pb-2 pt-1 text-neutral-600 dark:text-neutral-400">
            Each applies to the turns of the person who allowed it.
          </p>
          <ul className="max-h-[min(16rem,40vh)] divide-y divide-border overflow-y-auto" tabIndex={0} aria-label="Allowed calls">
            {rules.map((rule) => (
              <li key={rule.id} className="flex items-center gap-2 py-1.5">
                <span className="min-w-0 flex-1 break-all font-mono">{rule.command || `every ${rule.tool} call`}</span>
                <IconButton label={`Revoke ${rule.command || rule.tool}`} onClick={() => void revoke(rule.id)}>
                  <Trash2 className="h-3.5 w-3.5" aria-hidden="true" />
                </IconButton>
              </li>
            ))}
          </ul>
          {error && (
            <p role="alert" className="pt-2 text-rose-600 dark:text-rose-400">
              {error}
            </p>
          )}
        </div>
      )}
    </div>
  );
};
