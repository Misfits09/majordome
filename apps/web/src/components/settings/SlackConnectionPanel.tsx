"use client";

import React, { useCallback, useEffect, useState } from "react";
import { useConfirm } from "../ui/ConfirmDialog";
import { slackConnectOutcome, startSlackConnect } from "../../lib/slack";

interface SlackConnection {
  available: boolean;
  connected: boolean;
  slack_user_id?: string | null;
  team_id?: string | null;
  scopes: string[];
  missing_scopes: string[];
}

/**
 * The person's own Slack account: connecting links their Slack user (their direct messages run
 * as them) and lets the sessions only they see read and search Slack as them.
 */
export function SlackConnectionPanel() {
  const [confirm, confirmDialog] = useConfirm();
  const [connection, setConnection] = useState<SlackConnection | null>(null);
  const [message, setMessage] = useState<{ ok: boolean; text: string } | null>(null);
  const [busy, setBusy] = useState(false);

  const load = useCallback(async () => {
    const res = await fetch("/v1/slack/connection");
    if (res.ok) setConnection((await res.json()) as SlackConnection);
  }, []);

  useEffect(() => {
    setMessage(slackConnectOutcome(new URLSearchParams(window.location.search)));
    void load();
  }, [load]);

  const connect = async () => {
    setBusy(true);
    const refused = await startSlackConnect("/settings/slack");
    if (refused) {
      setBusy(false);
      setMessage({ ok: false, text: refused });
    }
  };

  const disconnect = async () => {
    const ok = await confirm({
      title: "Disconnect Slack?",
      message: "Your Slack token is revoked. Your direct messages with the bot no longer run as you until you connect again.",
      confirmLabel: "Disconnect",
      tone: "danger",
    });
    if (!ok) return;
    setBusy(true);
    const res = await fetch("/v1/slack/connection", { method: "DELETE" });
    setBusy(false);
    setMessage(res.ok ? { ok: true, text: "Slack account disconnected." } : { ok: false, text: `Disconnecting failed (HTTP ${res.status})` });
    await load();
  };

  return (
    <div className="space-y-3" data-testid="slack-connection-panel">
      {confirmDialog}
      {connection === null && <p className="text-xs text-muted-foreground">Checking…</p>}
      {connection && !connection.available && !connection.connected && (
        <p className="text-xs text-muted-foreground">
          Connecting accounts is not set up yet: an administrator adds the Slack app&apos;s OAuth client to a bot below.
        </p>
      )}
      {connection?.connected && (
        <p className="text-xs text-foreground" data-testid="slack-connected-as">
          Connected as Slack user <strong>{connection.slack_user_id}</strong>
          {connection.team_id ? ` in workspace ${connection.team_id}` : ""}.
          {connection.missing_scopes.length > 0 && (
            <span className="text-amber-500"> Connect again to grant: {connection.missing_scopes.join(", ")}.</span>
          )}
        </p>
      )}
      {connection && (connection.available || connection.connected) && (
        <div className="flex gap-2">
          {(!connection.connected || connection.missing_scopes.length > 0) && connection.available && (
            <button
              type="button"
              data-testid="slack-connect"
              disabled={busy}
              onClick={() => void connect()}
              className="px-4 py-2 rounded-lg bg-brand text-white text-xs font-semibold disabled:opacity-50"
            >
              {connection.connected ? "Connect again" : "Connect Slack"}
            </button>
          )}
          {connection.connected && (
            <button
              type="button"
              data-testid="slack-disconnect"
              disabled={busy}
              onClick={() => void disconnect()}
              className="px-4 py-2 rounded-lg border border-surface-border text-xs font-semibold text-foreground disabled:opacity-50"
            >
              Disconnect
            </button>
          )}
        </div>
      )}
      {message && (
        <p role="status" className={`text-xs ${message.ok ? "text-emerald-600 dark:text-emerald-400" : "text-rose-600 dark:text-rose-400"}`}>
          {message.text}
        </p>
      )}
    </div>
  );
}
