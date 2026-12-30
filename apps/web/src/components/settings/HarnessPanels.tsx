"use client";

import React, { useCallback, useEffect, useState } from "react";
import { AlertCircle, Copy, Laptop, ShieldCheck, Trash2 } from "lucide-react";
import { Field, Input } from "../ui/Field";
import {
  acceptSubscriptionTerms,
  connectSubscription,
  createRunner,
  disconnectSubscription,
  fetchHarnessOverview,
  listRunners,
  listSubscriptions,
  removeRunner,
  HARNESS_TITLES,
  type HarnessOverview,
  type Runner,
  type RunnerCreated,
  type Subscription,
} from "../../lib/harness";
import type { HarnessKind } from "../../types/mission";
import { PlanWindows } from "../PlanUsage";
import { copyText } from "../../lib/clipboard";

const card = "space-y-3 rounded-xl border border-border bg-surface p-4";

function ErrorLine({ message }: { message: string | null }) {
  if (!message) return null;
  return (
    <p role="alert" className="flex items-center gap-2 text-xs text-rose-500">
      <AlertCircle className="h-4 w-4" aria-hidden="true" /> {message}
    </p>
  );
}

/** A command to run on the member's machine, with a button that copies it. */
function CommandLine({ line }: { line: string }) {
  return (
    <div className="flex items-center gap-2">
      <code className="min-w-0 flex-1 overflow-x-auto whitespace-nowrap rounded bg-surface px-2 py-1 font-mono">{line}</code>
      <button type="button" aria-label="Copy the command" onClick={() => void copyText(line)} className="rounded border border-border p-1">
        <Copy className="h-3.5 w-3.5" aria-hidden="true" />
      </button>
    </div>
  );
}

/** The member's own Claude subscription: connected with the notice accepted, shown by its
 * fingerprint and what the plan has left. */
export const SubscriptionsPanel: React.FC = () => {
  const [overview, setOverview] = useState<HarnessOverview | null>(null);
  const [items, setItems] = useState<Subscription[]>([]);
  const [token, setToken] = useState("");
  const [accepted, setAccepted] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const reload = useCallback(async () => {
    setOverview(await fetchHarnessOverview());
    setItems(await listSubscriptions().catch(() => []));
  }, []);
  useEffect(() => {
    void reload();
  }, [reload]);

  const run = async (action: () => Promise<unknown>) => {
    setBusy(true);
    setError(null);
    try {
      await action();
      await reload();
    } catch (err) {
      setError(err instanceof Error ? err.message : "The request failed.");
    } finally {
      setBusy(false);
    }
  };

  if (overview && !overview.subscriptions_allowed) {
    return (
      <section className={card} data-testid="subscriptions-panel">
        <h2 className="text-sm font-semibold text-foreground">Claude subscription</h2>
        <p className="text-xs text-muted-foreground">Your organization does not allow members&apos; subscriptions for agents.</p>
      </section>
    );
  }

  return (
    <section className={card} data-testid="subscriptions-panel">
      <div>
        <h2 className="text-sm font-semibold text-foreground">Claude subscription</h2>
        <p className="text-xs text-muted-foreground">
          Agents whose runtime is Claude Code can run your requests on your own Pro, Max, Team or Enterprise plan.
          Only your own requests use it. Codex uses your own <code>codex login</code> on a runner.
        </p>
      </div>
      {items.map((item) => {
        return (
          <div key={item.id} data-testid="subscription-row" className="space-y-1 rounded-lg border border-border/70 p-3 text-xs">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <span className="font-medium text-foreground">
                {item.label} <span className="font-mono text-muted-foreground">{item.fingerprint}</span>
              </span>
              <button
                type="button"
                disabled={busy}
                onClick={() => void run(() => disconnectSubscription(item.id))}
                className="inline-flex items-center gap-1 rounded-lg border border-border px-2 py-1 text-xs text-foreground hover:bg-surface-elevated"
              >
                <Trash2 className="h-3.5 w-3.5" aria-hidden="true" /> Disconnect
              </button>
            </div>
            {Object.keys(item.quota?.windows ?? {}).length > 0 ? (
              <PlanWindows quota={item.quota} testId="subscription-quota" />
            ) : (
              <p className="text-muted-foreground">Plan usage shows after your first turn on it.</p>
            )}
            {item.refused && (
              <p role="alert" data-testid="subscription-refused" className="rounded-md bg-red-500/5 p-2 text-red-700 dark:text-red-400">
                Refused by the provider on {new Date(item.refused.at * 1000).toLocaleString()} ({item.refused.error}). Turns and
                missions it pays for fail until you connect a new token below.
              </p>
            )}
            {!item.terms_accepted && overview && (
              <div className="space-y-1 rounded-md bg-amber-500/5 p-2">
                <p className="text-foreground">The notice changed; accept it before your subscription is used again.</p>
                <p className="text-muted-foreground">{overview.terms_text}</p>
                <button type="button" disabled={busy} onClick={() => void run(() => acceptSubscriptionTerms(item.id))} className="rounded-lg bg-brand px-2 py-1 text-xs font-semibold text-white">
                  I accept
                </button>
              </div>
            )}
          </div>
        );
      })}
      <div className="space-y-2">
        <p className="text-xs text-foreground">
          Run <code>claude setup-token</code> on your computer and paste the token it prints.
        </p>
        <Field label="Token from claude setup-token">
          {(control) => (
            <Input {...control} type="password" autoComplete="off" data-testid="subscription-token" value={token} onChange={(e) => setToken(e.target.value)} className="max-w-md" />
          )}
        </Field>
        {overview && (
          <label className="flex items-start gap-2 rounded-lg border border-amber-500/40 bg-amber-500/5 p-2 text-xs text-foreground">
            <input type="checkbox" data-testid="subscription-accept" checked={accepted} onChange={(e) => setAccepted(e.target.checked)} />
            <span>{overview.terms_text}</span>
          </label>
        )}
        <ErrorLine message={error} />
        <button
          type="button"
          data-testid="subscription-connect"
          disabled={busy || !accepted || token.trim().length < 20}
          onClick={() =>
            void run(async () => {
              await connectSubscription(token.trim(), "Claude subscription", accepted);
              setToken("");
              setAccepted(false);
            })
          }
          className="inline-flex items-center gap-1 rounded-lg bg-brand px-3 py-1.5 text-xs font-semibold text-white disabled:opacity-50"
        >
          <ShieldCheck className="h-3.5 w-3.5" aria-hidden="true" /> {items.length ? "Replace the token" : "Connect"}
        </button>
      </div>
    </section>
  );
};

/** The member's runners: their own machine or VM running harness turns with their own sign-in. */
export const RunnersPanel: React.FC = () => {
  const [runners, setRunners] = useState<Runner[]>([]);
  const [name, setName] = useState("My laptop");
  const [created, setCreated] = useState<RunnerCreated | null>(null);
  const [error, setError] = useState<string | null>(null);

  const reload = useCallback(async () => setRunners(await listRunners().catch(() => [])), []);
  useEffect(() => {
    void reload();
    const timer = setInterval(() => void reload(), 15_000);
    return () => clearInterval(timer);
  }, [reload]);

  const add = async () => {
    setError(null);
    try {
      setCreated(await createRunner(name));
      await reload();
    } catch (err) {
      setError(err instanceof Error ? err.message : "The runner was not created.");
    }
  };

  return (
    <section className={card} data-testid="runners-panel">
      <div>
        <h2 className="text-sm font-semibold text-foreground">Runners</h2>
        <p className="text-xs text-muted-foreground">
          A runner runs your Claude Code and Codex turns on your own machine or VM, in a local container by default,
          with your own sign-in. It connects out to this deployment; nothing reaches into your machine.
        </p>
      </div>
      <ul className="space-y-1">
        {runners.map((runner) => (
          <li key={runner.id} data-testid="runner-row" className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-border/70 p-2 text-xs">
            <span className="flex items-center gap-2 text-foreground">
              <Laptop className="h-3.5 w-3.5" aria-hidden="true" />
              {runner.name}
              <span className={runner.online ? "text-emerald-600" : "text-muted-foreground"}>{runner.online ? "online" : "offline"}</span>
              {runner.version && <span className="text-muted-foreground">v{runner.version}</span>}
              {runner.isolation === "native" && <span className="text-amber-600">no container</span>}
            </span>
            {runner.update_command && (
              <div data-testid="runner-outdated" className="basis-full space-y-1">
                <p className="text-foreground">
                  <strong>Update this runner:</strong> it lacks security fixes that keep a session&apos;s files inside its
                  folder. Stop it, run this on its machine, then start it again:
                </p>
                <CommandLine line={runner.update_command} />
              </div>
            )}
            {Object.entries(runner.quota ?? {}).map(([kind, quota]) => (
              <div key={kind} className="basis-full">
                <span className="text-foreground">{HARNESS_TITLES[kind as HarnessKind] ?? kind}</span>
                <PlanWindows quota={quota ?? null} testId="runner-quota" />
              </div>
            ))}
            <button
              type="button"
              aria-label={`Remove ${runner.name}`}
              onClick={() => void removeRunner(runner.id).then(reload)}
              className="inline-flex items-center gap-1 rounded-lg border border-border px-2 py-1 text-xs text-foreground hover:bg-surface-elevated"
            >
              <Trash2 className="h-3.5 w-3.5" aria-hidden="true" /> Remove
            </button>
          </li>
        ))}
      </ul>
      <div className="flex flex-wrap items-end gap-2">
        <Field label="Runner name">
          {(control) => <Input {...control} data-testid="runner-name" value={name} onChange={(e) => setName(e.target.value)} className="max-w-xs" />}
        </Field>
        <button type="button" data-testid="runner-add" onClick={() => void add()} className="rounded-lg bg-brand px-3 py-1.5 text-xs font-semibold text-white">
          Add a runner
        </button>
      </div>
      <ErrorLine message={error} />
      {created && (
        <div data-testid="runner-created" className="space-y-2 rounded-lg border border-border/70 bg-surface-elevated p-3 text-xs">
          <p className="text-foreground">On your machine (the token is shown only now):</p>
          {[created.install_command, "majordome-runner login claude", created.connect_command].map((line) => (
            <CommandLine key={line} line={line} />
          ))}
        </div>
      )}
    </section>
  );
};
