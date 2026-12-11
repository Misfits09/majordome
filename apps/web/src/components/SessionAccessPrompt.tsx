"use client";

import React, { useEffect, useState } from "react";
import { slackConnectOutcome, startSlackConnect } from "../lib/slack";

interface SessionSlackOwner {
  connect_required: boolean;
  slack_user_id?: string | null;
}

/**
 * Shown in place of a session the person may not open. When it is a Slack direct message of
 * someone who never connected an account, the person can connect their Slack account: if they
 * are that Slack user, the conversation becomes theirs; it is never made public.
 */
export function SessionAccessPrompt({ sessionId }: { sessionId: string }) {
  const [owner, setOwner] = useState<SessionSlackOwner | null>(null);
  const [starting, setStarting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    const outcome = slackConnectOutcome(new URLSearchParams(window.location.search));
    if (outcome && !outcome.ok) setError(outcome.text);
    void fetch(`/v1/slack/session-owner?session_id=${encodeURIComponent(sessionId)}`)
      .then((res) => (res.ok ? res.json() : { connect_required: false }))
      .then((body: SessionSlackOwner) => setOwner(body))
      .catch(() => setOwner({ connect_required: false }));
  }, [sessionId]);

  const connect = async () => {
    setStarting(true);
    setError(null);
    const refused = await startSlackConnect(`/chat/${sessionId}`);
    if (refused) {
      setStarting(false);
      setError(refused);
    }
  };

  return (
    <main className="flex h-full w-full items-center justify-center bg-surface-base p-6" data-testid="session-access-prompt">
      <div className="w-full max-w-md space-y-4 rounded-xl border border-surface-border bg-surface-card p-6">
        <h1 className="font-display text-lg font-semibold text-foreground">You cannot open this conversation</h1>
        {owner === null && <p className="text-sm text-neutral-600 dark:text-neutral-400">Checking…</p>}
        {owner && !owner.connect_required && (
          <p className="text-sm text-neutral-600 dark:text-neutral-400">
            It belongs to someone else and has not been shared with you. Ask its owner to share it.
          </p>
        )}
        {owner?.connect_required && (
          <>
            <p className="text-sm text-neutral-600 dark:text-neutral-400">
              It was started in Slack by user <strong className="text-foreground">{owner.slack_user_id}</strong>, whose Slack
              account is not connected to Majordome. If that is you, connect your Slack account to open it.
            </p>
            <button
              type="button"
              data-testid="connect-slack"
              disabled={starting}
              onClick={() => void connect()}
              className="rounded-lg bg-brand px-4 py-2 text-sm font-semibold text-white hover:bg-brand-hover disabled:opacity-50"
            >
              {starting ? "Opening Slack…" : "Connect Slack"}
            </button>
          </>
        )}
        {error && (
          <p role="alert" data-testid="connect-slack-error" className="text-sm text-rose-500">
            {error}
          </p>
        )}
      </div>
    </main>
  );
}
