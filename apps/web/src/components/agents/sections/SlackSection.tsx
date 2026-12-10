"use client";

import React from "react";
import { X } from "lucide-react";
import { Field, Select } from "../../ui/Field";
import type { SectionProps } from "./types";

/** The Slack channels an agent may read outside a Slack thread, and the bot that carries its
 * Slack calls there. A channel is granted where it lives (`/majordome grant <agent id>` in it);
 * this section lists the grants, removes one, and states the bot's scope. */
export const SlackSection: React.FC<SectionProps> = ({ draft, patch, canEdit, registries }) => {
  const bots = registries.slackBots;
  // The API lists them oldest first, so the first enabled bot is the organization's global one.
  const global = bots[0];
  const known = !draft.slack_bot_id || bots.some((bot) => bot.id === draft.slack_bot_id);
  const remove = (channel: string) =>
    patch({ slack_channels: draft.slack_channels.filter((item) => item !== channel) });
  const command = global?.command ?? "/majordome";
  return (
    <div className="space-y-4" data-testid="agent-slack">
      <div className="space-y-2">
        <p className="text-xs font-semibold text-foreground">Channels this agent may read</p>
        {draft.slack_channels.length === 0 ? (
          <p className="text-xs text-neutral-500" data-testid="agent-slack-no-channels">
            None yet. In Slack, run <code className="font-mono">{command} grant {draft.id}</code>{" "}
            in a channel: the agent then reads that channel from the cockpit, a mission or a
            trigger.
          </p>
        ) : (
          <ul className="space-y-1" data-testid="agent-slack-channels">
            {draft.slack_channels.map((channel) => (
              <li
                key={channel}
                className="flex items-center justify-between rounded-lg border border-border bg-surface-subnav px-2 py-1 text-xs"
              >
                <span className="font-mono">{channel}</span>
                <button
                  type="button"
                  data-testid={`agent-slack-remove-${channel}`}
                  aria-label={`Remove ${channel}`}
                  title="Remove this channel"
                  disabled={!canEdit}
                  onClick={() => remove(channel)}
                  className="text-neutral-500 transition-colors hover:text-rose-500 disabled:opacity-50"
                >
                  <X className="h-3.5 w-3.5" />
                </button>
              </li>
            ))}
          </ul>
        )}
        <p className="text-xs text-neutral-500" data-testid="agent-slack-scope">
          A grant opens the Slack read tools alone: the agent reads those channels and cannot
          post, send a direct message or react, unless a Slack message started the turn.
        </p>
      </div>
      <Field
        label="Slack bot"
        hint={`Used only when the session did not start from a Slack message: a Slack thread always answers on the bot that started it. Empty, or a bot that is not running, uses the organization's global bot${
          global ? ` (${global.name})` : ""
        }.`}
      >
        {(control) => (
          <Select
            {...control}
            data-testid="agent-slack-bot"
            disabled={!canEdit}
            value={draft.slack_bot_id}
            onChange={(e) => patch({ slack_bot_id: e.target.value })}
            className="max-w-sm"
          >
            <option value="">Organization default{global ? ` (${global.name})` : ""}</option>
            {bots.map((bot) => (
              <option key={bot.id} value={bot.id}>
                {bot.name} · {bot.command}
              </option>
            ))}
            {!known && (
              <option value={draft.slack_bot_id}>Removed bot (uses the global one)</option>
            )}
          </Select>
        )}
      </Field>
      {!known && (
        <p
          className="text-xs text-rose-600 dark:text-rose-400"
          data-testid="agent-slack-bot-unavailable"
        >
          This agent names a bot that no longer exists
          {global ? `: ${global.name} carries its Slack calls` : ""}.
        </p>
      )}
    </div>
  );
};
