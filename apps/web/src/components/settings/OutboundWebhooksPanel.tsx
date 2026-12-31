"use client";

import React, { useState } from "react";
import { AlertCircle, Copy, Plus } from "lucide-react";
import { Button } from "../ui/Button";
import { Field, Input } from "../ui/Field";
import { CHECKBOX_CLASS } from "../ui/checkbox";
import { useConfirm } from "../ui/ConfirmDialog";
import { OutboundWebhookRow, type Webhook } from "./OutboundWebhookRow";
import { useDelete } from "../../lib/useDelete";
import { LoadError } from "../ui/LoadError";
import { getJson, useLoad } from "../../lib/useLoad";
import { copyText } from "../../lib/clipboard";

const EVENTS: { value: string; label: string }[] = [
  { value: "turn.completed", label: "A turn completed" },
  { value: "turn.failed", label: "A turn failed" },
  { value: "turn.cancelled", label: "A person stopped a turn" },
  { value: "turn.needs_input", label: "A turn waits for a person" },
  { value: "pr.opened", label: "A pull request was opened" },
  { value: "budget.blocked", label: "A spend limit blocked a turn" },
];

const listWebhooks = async () => (await getJson<{ webhooks?: Webhook[] }>("/v1/admin/webhooks")).webhooks ?? [];
const NONE: Webhook[] = [];

/** URLs that receive signed reports of how the organization's work went. */
export const OutboundWebhooksPanel: React.FC = () => {
  const [url, setUrl] = useState("");
  const [events, setEvents] = useState<string[]>(["turn.completed", "turn.failed"]);
  const [secret, setSecret] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [editing, setEditing] = useState<string | null>(null);
  const [confirm, confirmDialog] = useConfirm();
  const deletion = useDelete();

  const { data, error: loadError, reload: load } = useLoad(listWebhooks);
  const webhooks = data ?? NONE;

  const clearForm = () => {
    setEditing(null);
    setUrl("");
    setError(null);
  };

  const save = async (event: React.FormEvent) => {
    event.preventDefault();
    setError(null);
    const res = await fetch(editing ? `/v1/admin/webhooks/${editing}` : "/v1/admin/webhooks", {
      method: editing ? "PATCH" : "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ url, events }),
    });
    const body = await res.json().catch(() => ({}));
    if (!res.ok) {
      setError(typeof body.detail === "string" ? body.detail : "The webhook was not saved.");
      return;
    }
    if (!editing) setSecret(String(body.secret ?? ""));
    clearForm();
    await load();
  };

  const edit = (hook: Webhook) => {
    setEditing(hook.id);
    setUrl(hook.url);
    setEvents(hook.events);
    setError(null);
  };

  const remove = async (hook: Webhook) => {
    const done = await deletion.remove({
      title: "Delete this webhook?",
      message: `${hook.url} gets no more reports.`,
      url: `/v1/admin/webhooks/${hook.id}`,
    });
    if (!done) return;
    if (editing === hook.id) clearForm();
    await load();
  };

  const rotate = async (hook: Webhook) => {
    const agreed = await confirm({
      title: "Replace the signing secret?",
      message: `${hook.url} refuses what is signed with the new secret until you give it that secret.`,
      confirmLabel: "New secret",
      tone: "danger",
    });
    if (!agreed) return;
    const res = await fetch(`/v1/admin/webhooks/${hook.id}/secret`, { method: "POST" });
    if (res.ok) setSecret(String((await res.json()).secret ?? ""));
    await load();
  };

  const toggleEvent = (value: string) =>
    setEvents((current) => (current.includes(value) ? current.filter((e) => e !== value) : [...current, value]));

  return (
    <section className="space-y-4 rounded-lg border border-border bg-surface-card p-4" aria-labelledby="webhooks-title" data-testid="webhooks-panel">
      <div>
        <h2 id="webhooks-title" className="text-sm font-semibold text-foreground">
          Outbound webhooks
        </h2>
        <p className="text-xs text-muted-foreground">
          Each report is a JSON POST signed with the webhook&apos;s secret: <code>X-Majordome-Signature: sha256=HMAC(secret, timestamp + &quot;.&quot; + body)</code>{" "}
          with <code>X-Majordome-Timestamp</code>. Failed deliveries are retried for about three hours.
        </p>
      </div>
      {secret && (
        <div role="status" className="space-y-1 rounded-lg border border-emerald-500/40 bg-emerald-500/10 p-3 text-xs" data-testid="webhook-secret">
          <div className="font-medium text-foreground">Signing secret (shown once)</div>
          <div className="flex items-center gap-2">
            <code className="break-all">{secret}</code>
            <button type="button" aria-label="Copy the secret" onClick={() => void copyText(secret)}>
              <Copy className="h-3.5 w-3.5" aria-hidden="true" />
            </button>
          </div>
        </div>
      )}
      {webhooks.length > 0 && (
        <ul className="divide-y divide-border rounded-lg border border-border">
          {webhooks.map((hook) => (
            <OutboundWebhookRow key={hook.id} hook={hook} onChanged={load} onEdit={() => edit(hook)} onDelete={() => remove(hook)} onRotate={() => rotate(hook)} />
          ))}
        </ul>
      )}
      <form onSubmit={save} className="space-y-3">
        <Field label="URL" hint="https only; it must be reachable from the internet.">
          {(control) => <Input {...control} required type="url" value={url} onChange={(e) => setUrl(e.target.value)} placeholder="https://hooks.example.com/majordome" data-testid="webhook-url" />}
        </Field>
        <fieldset className="space-y-1">
          <legend className="text-xs font-medium text-neutral-600 dark:text-neutral-300">Events</legend>
          {EVENTS.map((option) => (
            <label key={option.value} className="flex items-center gap-2 text-xs text-foreground">
              <input type="checkbox" checked={events.includes(option.value)} onChange={() => toggleEvent(option.value)} className={CHECKBOX_CLASS} />
              {option.label} <code className="text-muted-foreground">{option.value}</code>
            </label>
          ))}
        </fieldset>
        {error && (
          <p role="alert" className="flex items-center gap-2 text-xs text-rose-600 dark:text-rose-400">
            <AlertCircle className="h-4 w-4" aria-hidden="true" /> {error}
          </p>
        )}
        <div className="flex gap-2">
          <Button type="submit" variant="primary" size="sm" disabled={!events.length} data-testid="webhook-add">
            {!editing && <Plus className="h-3.5 w-3.5" aria-hidden="true" />} {editing ? "Save changes" : "Add webhook"}
          </Button>
          {editing && (
            <Button size="sm" onClick={clearForm}>
              Cancel
            </Button>
          )}
        </div>
      </form>
      {confirmDialog}
      {deletion.ui}
      <LoadError what="the webhooks" error={loadError} onRetry={() => void load()} />
    </section>
  );
};
