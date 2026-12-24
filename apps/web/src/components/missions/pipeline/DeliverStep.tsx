"use client";

import React from "react";
import { BadgeCheck, Eye, GitPullRequest, MessageSquare, MonitorPlay, Reply, Slack, Webhook, type LucideIcon } from "lucide-react";
import { Field, Input, Select, Textarea } from "../../ui/Field";
import { DEFAULT_CHECK_NAME, DELIVERY_OPTIONS, SHAPED_DELIVERIES, blankDelivery, parseOutputSchema, type DeliveryKind, type MissionDelivery } from "../../../lib/missions";
import { Tile, TileGroup } from "./Tile";
import type { Named } from "./AgentStep";
import { CHECKBOX_CLASS } from "../../ui/checkbox";

const DELIVERY_ICONS: Record<string, LucideIcon> = {
  pull_request: GitPullRequest,
  chat: Slack,
  webhook: Webhook,
  caller: Reply,
  github_review: Eye,
  github_comment: MessageSquare,
  github_check: BadgeCheck,
};

const OPTIONAL_HINTS: Record<string, string> = {
  pull_request: "No pull request when there is nothing to change.",
  chat: "No message when there is nothing to report.",
  webhook: "No call when there is nothing to report.",
  caller: "No result when there is nothing to report.",
  github_review: "No review when there is nothing to say.",
  github_comment: "No comment when there is nothing to say.",
};

const DeliveryFields: React.FC<{
  delivery: MissionDelivery;
  schemaText: string;
  bots: Named[];
  advanced: boolean;
  onChange: (delivery: MissionDelivery) => void;
  onSchemaText: (text: string) => void;
}> = ({ delivery, schemaText, bots, advanced, onChange, onSchemaText }) => {
  const label = DELIVERY_OPTIONS.find((d) => d.kind === delivery.kind)?.label ?? delivery.kind;
  const schema = SHAPED_DELIVERIES.has(delivery.kind) ? parseOutputSchema(schemaText) : null;
  return (
    <li className="space-y-3 rounded-lg border border-surface-border p-3" data-testid={`mission-delivery-${delivery.kind}`}>
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span className="text-xs font-semibold text-foreground">{label}</span>
        {delivery.kind !== "github_check" && (
          <label className="flex items-center gap-2 text-xs text-foreground" title={OPTIONAL_HINTS[delivery.kind]}>
            <input
              type="checkbox"
              data-testid={`mission-delivery-optional-${delivery.kind}`}
              checked={delivery.optional}
              onChange={(e) => onChange({ ...delivery, optional: e.target.checked })}
              className={CHECKBOX_CLASS}
            />
            Optional
          </label>
        )}
      </div>
      {delivery.optional && <p className="text-xs text-neutral-600 dark:text-neutral-400">{OPTIONAL_HINTS[delivery.kind]}</p>}
      {delivery.kind === "pull_request" && (
        <p className="text-xs text-neutral-600 dark:text-neutral-400">
          The agent opens it with the mission&apos;s GitHub access (writes are switched on in Task); the run fails if it opens none
          {delivery.optional ? ", unless it had nothing to change" : ""}.
        </p>
      )}
      {delivery.kind === "chat" && (
        <div className="grid gap-3 sm:grid-cols-2">
          {bots.length > 0 && (
            <Field label="Slack bot">
              {(control) => (
                <Select {...control} value={delivery.bot_id} onChange={(e) => onChange({ ...delivery, bot_id: e.target.value })}>
                  <option value="">The organization&apos;s bot</option>
                  {bots.map((bot) => (
                    <option key={bot.id} value={bot.id}>
                      {bot.name}
                    </option>
                  ))}
                </Select>
              )}
            </Field>
          )}
          <Field label="Channel id" hint="C…, G… or D…">
            {(control) => (
              <Input {...control} data-testid="mission-chat-channel" value={delivery.channel} onChange={(e) => onChange({ ...delivery, channel: e.target.value.trim() })} />
            )}
          </Field>
        </div>
      )}
      {SHAPED_DELIVERIES.has(delivery.kind) && (
        <div className="space-y-3">
          {delivery.kind === "caller" ? (
            <p className="text-xs text-neutral-600 dark:text-neutral-400">
              A live caller gets it on its connection; a webhook&apos;s caller reads it from the run, whose id the call answered.
            </p>
          ) : (
          <Field label="URL" hint="An https URL; each call is signed with a secret shown once">
            {(control) => (
              <Input {...control} data-testid="mission-webhook-url" placeholder="https://" value={delivery.url} onChange={(e) => onChange({ ...delivery, url: e.target.value })} />
            )}
          </Field>
          )}
          {advanced ? (
            <Field
              label="Result schema (JSON Schema, optional)"
              hint="The object the agent must deliver; empty: a summary."
              error={schema && "error" in schema ? schema.error : null}
            >
              {(control) => (
                <Textarea
                  {...control}
                  data-testid={`mission-${delivery.kind}-schema`}
                  rows={5}
                  className="font-mono text-xs"
                  placeholder='{"type": "object", "properties": {"severity": {"enum": ["low", "high"]}}, "required": ["severity"]}'
                  value={schemaText}
                  onChange={(e) => onSchemaText(e.target.value)}
                />
              )}
            </Field>
          ) : (
            <p className="text-xs text-neutral-600 dark:text-neutral-400">
              {schemaText.trim() ? "Sends the object described by the schema set in Advanced." : "Sends a summary; a result schema can be set in Advanced."}
            </p>
          )}
        </div>
      )}
      {delivery.kind === "github_check" && (
        <div className="space-y-2">
          <Field label="Check name" hint="The name a ruleset requires; keep it once a ruleset names it">
            {(control) => (
              <Input
                {...control}
                data-testid="mission-check-name"
                placeholder={DEFAULT_CHECK_NAME}
                value={delivery.check_name}
                onChange={(e) => onChange({ ...delivery, check_name: e.target.value })}
              />
            )}
          </Field>
          <p className="text-xs text-neutral-600 dark:text-neutral-400">
            Reported on the pull request&apos;s head commit with the organization&apos;s GitHub App: running while the run works, then the agent&apos;s
            verdict. A run that fails or gives no verdict, or a failed pre-check, reports a failure.
          </p>
        </div>
      )}
      {(delivery.kind === "github_review" || delivery.kind === "github_comment") && (
        <p className="text-xs text-neutral-600 dark:text-neutral-400">Posted on the pull request or issue the event is about, with the mission&apos;s own access.</p>
      )}
    </li>
  );
};

/** Where the result goes: always its session, and any of a pull request, Slack, a webhook or the forge. */
export const DeliverStep: React.FC<{
  deliveries: MissionDelivery[];
  schemas: Record<number, string>;
  bots: Named[];
  advanced: boolean;
  review: boolean;
  sessionOnly: boolean;
  onChange: (deliveries: MissionDelivery[]) => void;
  onSchemas: (schemas: Record<number, string>) => void;
  onSessionOnly: (sessionOnly: boolean) => void;
}> = ({ deliveries, schemas, bots, advanced, review, sessionOnly, onChange, onSchemas, onSessionOnly }) => {
  const toggle = (kind: Exclude<DeliveryKind, "session">) => {
    const index = deliveries.findIndex((d) => d.kind === kind);
    if (index < 0) {
      onSessionOnly(false);
      return onChange([...deliveries, blankDelivery(kind)]);
    }
    onChange(deliveries.filter((_, i) => i !== index));
    // Schema texts are keyed by position: those after the removed delivery move up one.
    onSchemas(
      Object.fromEntries(
        Object.entries(schemas)
          .filter(([i]) => Number(i) !== index)
          .map(([i, text]) => [Number(i) > index ? Number(i) - 1 : Number(i), text]),
      ),
    );
  };
  return (
    <div className="space-y-4">
      <TileGroup label="Where the result goes" role="group">
        <Tile
          icon={MonitorPlay}
          label="Its session only"
          hint="Every run is a session you can open; choose this when that is enough."
          selected={deliveries.length === 0 && sessionOnly}
          role="checkbox"
          disabled={deliveries.length > 0}
          testId="mission-delivery-toggle-session"
          onClick={() => onSessionOnly(!sessionOnly)}
        />
        {DELIVERY_OPTIONS.filter((option) => !(review && option.kind === "pull_request")).map((option) => (
          <Tile
            key={option.kind}
            icon={DELIVERY_ICONS[option.kind] ?? Webhook}
            label={option.label}
            role="checkbox"
            selected={deliveries.some((d) => d.kind === option.kind)}
            testId={`mission-delivery-toggle-${option.kind}`}
            onClick={() => toggle(option.kind)}
          />
        ))}
      </TileGroup>
      <ul className="space-y-3">
        {deliveries.map((delivery, index) => (
          <DeliveryFields
            key={delivery.kind}
            delivery={delivery}
            schemaText={schemas[index] ?? ""}
            bots={bots}
            advanced={advanced}
            onChange={(next) => onChange(deliveries.map((d, i) => (i === index ? next : d)))}
            onSchemaText={(text) => onSchemas({ ...schemas, [index]: text })}
          />
        ))}
      </ul>
    </div>
  );
};
