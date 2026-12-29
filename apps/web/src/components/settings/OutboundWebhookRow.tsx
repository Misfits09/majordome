"use client";

import React, { useState } from "react";
import { Trash2 } from "lucide-react";
import { Badge } from "../ui/Badge";
import { Button } from "../ui/Button";
import { IconButton } from "../ui/IconButton";
import { timeAgo } from "../../lib/relative-time";

export interface Webhook {
  id: string;
  url: string;
  events: string[];
  description: string;
  enabled: boolean;
  secret_fingerprint: string;
}

interface Delivery {
  id: string;
  event: string;
  status: string;
  attempts: number;
  last_error: string;
  created_at: number;
}

const TONES: Record<string, "success" | "danger" | "neutral"> = { delivered: "success", failed: "danger" };

const detailOf = (body: unknown): string => {
  const detail = (body as { detail?: unknown } | null)?.detail;
  return typeof detail === "string" ? detail : "The webhook did not answer as expected.";
};

interface Props {
  hook: Webhook;
  onChanged: () => Promise<void>;
  onEdit: () => void;
  onDelete: () => void;
  onRotate: () => void;
}

/** One webhook: what it receives, what became of its reports, and how to repair it. */
export const OutboundWebhookRow: React.FC<Props> = ({ hook, onChanged, onEdit, onDelete, onRotate }) => {
  const [deliveries, setDeliveries] = useState<Delivery[] | null>(null);
  const [note, setNote] = useState<{ text: string; failed: boolean } | null>(null);
  const base = `/v1/admin/webhooks/${hook.id}`;

  const refresh = async () => {
    const res = await fetch(`${base}/deliveries`);
    if (res.ok) setDeliveries((await res.json()).deliveries ?? []);
  };

  const send = async (path: string) => {
    setNote(null);
    const res = await fetch(`${base}${path}`, { method: "POST" });
    const body = await res.json().catch(() => null);
    if (!res.ok) {
      setNote({ text: detailOf(body), failed: true });
      return;
    }
    const sent = body as Delivery;
    const failed = sent.status !== "delivered";
    setNote({ text: failed ? `Not delivered: ${sent.last_error}` : "Delivered.", failed });
    if (deliveries) await refresh();
  };

  const switchIt = async () => {
    setNote(null);
    const res = await fetch(base, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ enabled: !hook.enabled }),
    });
    if (!res.ok) setNote({ text: detailOf(await res.json().catch(() => null)), failed: true });
    await onChanged();
  };

  return (
    <li className="space-y-2 p-3 text-xs" data-testid="webhook-item">
      <div className="flex items-center justify-between gap-3">
        <div className="min-w-0">
          <div className="truncate font-medium text-foreground">{hook.url}</div>
          <div className="text-muted-foreground">
            {hook.events.join(", ")} · secret {hook.secret_fingerprint}
          </div>
        </div>
        {!hook.enabled && <Badge shape="pill">Off</Badge>}
        <IconButton label={`Delete the webhook to ${hook.url}`} onClick={onDelete}>
          <Trash2 className="h-4 w-4" aria-hidden="true" />
        </IconButton>
      </div>
      <div className="flex flex-wrap gap-2">
        <Button size="sm" data-testid="webhook-test" disabled={!hook.enabled} onClick={() => send("/test")}>
          Send test
        </Button>
        <Button
          size="sm"
          data-testid="webhook-deliveries"
          aria-expanded={deliveries !== null}
          onClick={() => (deliveries ? setDeliveries(null) : refresh())}
        >
          Deliveries
        </Button>
        <Button size="sm" data-testid="webhook-edit" onClick={onEdit}>
          Edit
        </Button>
        <Button size="sm" data-testid="webhook-rotate" onClick={onRotate}>
          New secret
        </Button>
        <Button size="sm" data-testid="webhook-switch" onClick={switchIt}>
          {hook.enabled ? "Switch off" : "Switch on"}
        </Button>
      </div>
      {note && (
        <p role="status" className={note.failed ? "text-rose-600 dark:text-rose-400" : "text-emerald-700 dark:text-emerald-400"}>
          {note.text}
        </p>
      )}
      {deliveries && (
        <ul className="space-y-1" aria-label={`Deliveries to ${hook.url}`}>
          {deliveries.length === 0 && <li className="text-muted-foreground">Nothing sent in the last week.</li>}
          {deliveries.map((d) => (
            <li key={d.id} className="flex flex-wrap items-center gap-2" data-testid="webhook-delivery">
              <Badge shape="pill" tone={TONES[d.status] ?? "neutral"}>
                {d.status}
              </Badge>
              <code>{d.event}</code>
              <span className="text-muted-foreground">
                {timeAgo(d.created_at * 1000)} · {d.attempts} {d.attempts === 1 ? "attempt" : "attempts"}
                {d.last_error && ` · ${d.last_error}`}
              </span>
              {d.status !== "pending" && (
                <Button size="sm" variant="ghost" disabled={!hook.enabled} onClick={() => send(`/deliveries/${d.id}/resend`)}>
                  Resend
                </Button>
              )}
            </li>
          ))}
        </ul>
      )}
    </li>
  );
};
