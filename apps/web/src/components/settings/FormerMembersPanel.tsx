"use client";

import { LoadError } from "../ui/LoadError";
import React, { useCallback, useEffect, useState } from "react";
import { sendJson } from "../../lib/external-sources";
import { Button } from "../ui/Button";
import { Field, Select } from "../ui/Field";
import { Modal } from "../ui/Modal";

interface FormerMember {
  id: string;
  email: string;
  name: string;
  role: string;
  removed_at: number;
  owns: Record<string, number>;
}

interface LeftObject {
  kind: string;
  id: string;
  name: string;
  instructions: string;
}

export interface Recipient {
  id: string;
  email: string;
  role: string;
}

const KINDS: Record<string, [one: string, many: string]> = {
  sessions: ["session", "sessions"],
  agents: ["agent", "agents"],
  skills: ["skill", "skills"],
  mcp_servers: ["MCP server", "MCP servers"],
  knowledge_bases: ["knowledge base", "knowledge bases"],
  missions: ["mission", "missions"],
  templates: ["template", "templates"],
  external_sources: ["skill source", "skill sources"],
};

function summary(owns: Record<string, number>): string {
  const parts = Object.entries(owns)
    .filter(([, count]) => count > 0)
    .map(([kind, count]) => `${count} ${(KINDS[kind] ?? [kind, kind])[count === 1 ? 0 : 1]}`);
  return parts.join(", ") || "Nothing left";
}

const textOf = (err: unknown): string => (err instanceof Error ? err.message : "The request failed.");

/** People who were removed, and what they left: an administrator reads it and gives it to a member. */
export function FormerMembersPanel({ recipients, version }: { recipients: Recipient[]; version: number }) {
  const [people, setPeople] = useState<FormerMember[]>([]);
  const [open, setOpen] = useState<FormerMember | null>(null);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(async () => {
    try {
      setPeople((await sendJson<{ former_members: FormerMember[] }>("/v1/admin/former-members", "GET")).former_members);
      setError(null);
    } catch (err) {
      setError(textOf(err));
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load, version]);

  if (!error && people.length === 0) return null;
  return (
    <section className="space-y-3" data-testid="former-members">
      <h2 className="font-display text-base font-semibold text-foreground">Former members</h2>
      <LoadError what="the former members" error={error} onRetry={() => void load()} />
      <ul hidden={people.length === 0} className="divide-y divide-surface-border rounded-xl border border-surface-border bg-surface-card text-xs">
        {people.map((person) => (
          <li key={person.id} className="flex flex-wrap items-center justify-between gap-2 px-4 py-2">
            <div className="min-w-0">
              <p className="break-all text-foreground">{person.email}</p>
              <p className="text-neutral-600 dark:text-neutral-400">
                Removed {new Date(person.removed_at * 1000).toLocaleDateString()} · {summary(person.owns)}
              </p>
            </div>
            <Button size="sm" aria-label={`What ${person.email} left`} onClick={() => setOpen(person)}>
              View
            </Button>
          </li>
        ))}
      </ul>
      {open && (
        <LeftObjects
          person={open}
          recipients={recipients}
          onClose={() => setOpen(null)}
          onMoved={() => {
            setOpen(null);
            void load();
          }}
        />
      )}
    </section>
  );
}

function LeftObjects(props: { person: FormerMember; recipients: Recipient[]; onClose: () => void; onMoved: () => void }) {
  const { person, onClose, onMoved } = props;
  const recipients = props.recipients.filter((r) => r.role !== "viewer");
  const [objects, setObjects] = useState<LeftObject[] | null>(null);
  const [recipient, setRecipient] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const path = `/v1/admin/former-members/${encodeURIComponent(person.id)}`;

  useEffect(() => {
    sendJson<{ objects: LeftObject[] }>(path, "GET")
      .then((body) => setObjects(body.objects))
      .catch((err) => setError(textOf(err)));
  }, [path]);

  const transfer = async (event: React.FormEvent) => {
    event.preventDefault();
    setBusy(true);
    setError(null);
    try {
      await sendJson(`${path}/transfer`, "POST", { to_user_id: recipient });
      onMoved();
    } catch (err) {
      setError(textOf(err));
      setBusy(false);
    }
  };

  return (
    <Modal title={`What ${person.email} left`} onClose={onClose} testId="left-objects">
      <div className="space-y-4 text-xs">
        {objects?.length === 0 && <p className="text-neutral-600 dark:text-neutral-400">Nothing is left.</p>}
        <ul className="max-h-72 space-y-2 overflow-y-auto" tabIndex={0} aria-label="Sessions and objects">
          {objects?.map((object) => (
            <li key={`${object.kind}:${object.id}`}>
              <span className="text-neutral-600 dark:text-neutral-400">{(KINDS[object.kind] ?? [object.kind])[0]}: </span>
              {object.kind === "sessions" ? (
                <a href={`/chat/${object.id}`} className="text-foreground underline">
                  {object.name}
                </a>
              ) : (
                <span className="text-foreground">{object.name}</span>
              )}
              {object.instructions && (
                <details>
                  <summary className="cursor-pointer text-neutral-600 dark:text-neutral-400">Instructions</summary>
                  <p className="whitespace-pre-wrap break-words text-foreground">{object.instructions}</p>
                </details>
              )}
            </li>
          ))}
        </ul>
        {objects && objects.length > 0 && (
          <form onSubmit={transfer} className="flex flex-wrap items-end gap-2">
            <Field
              label="Give all of it to"
              hint="Missions stay paused until the new owner switches them on."
              className="min-w-0 flex-1 basis-52"
            >
              {(control) => (
                <Select {...control} required value={recipient} onChange={(e) => setRecipient(e.target.value)}>
                  <option value="">Choose a member</option>
                  {recipients.map((r) => (
                    <option key={r.id} value={r.id}>
                      {r.email}
                    </option>
                  ))}
                </Select>
              )}
            </Field>
            <Button type="submit" variant="primary" disabled={busy || !recipient}>
              {busy ? "Transferring…" : "Transfer"}
            </Button>
          </form>
        )}
        {error && (
          <p role="alert" className="text-rose-600 dark:text-rose-400">
            {error}
          </p>
        )}
      </div>
    </Modal>
  );
}
