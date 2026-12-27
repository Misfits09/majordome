"use client";

import React, { useEffect, useState } from "react";
import { Info } from "lucide-react";
import { Field, Select } from "../../ui/Field";
import { fetchHarnessOverview, HARNESS_AUTHS, HARNESS_HOSTS, type HarnessOverview } from "../../../lib/harness";
import type { HarnessAuth, HarnessHost, HarnessKind, HarnessSpec } from "../../../types/mission";
import type { SectionProps } from "./types";
import { RuntimeLimits } from "./RuntimeLimits";
import { RuntimeReadiness } from "./RuntimeReadiness";


/** Claude Code on the member's subscription, on a runner where this deployment keeps
 * subscriptions out of sandboxes; Codex on an API key (its subscriptions run on runners only). */
function defaultSpec(kind: HarnessKind, overview: HarnessOverview | null): HarnessSpec {
  const auth: HarnessAuth = kind === "codex" ? "api_key" : "subscription";
  const runnersOnly = auth === "subscription" && overview !== null && !overview.subscriptions_in_sandboxes && overview.hosts.includes("runner");
  return { kind, auth, host: runnersOnly ? "runner" : "sandbox", model: "", fallback: "refuse" };
}

/** Whether the agent runs the platform's own loop or an external harness CLI, and how it pays. */
export const RuntimeSection: React.FC<SectionProps> = ({ draft, patch, canEdit }) => {
  const [overview, setOverview] = useState<HarnessOverview | null>(null);
  useEffect(() => {
    void fetchHarnessOverview().then(setOverview);
  }, []);
  const spec = draft.harness;
  const kinds = overview?.kinds ?? [];
  const current = kinds.find((k) => k.kind === spec?.kind);
  const update = (changes: Partial<HarnessSpec>) => spec && patch({ harness: { ...spec, ...changes } });
  const allowedHosts = new Set(overview?.hosts ?? ["sandbox", "runner"]);
  const hosts = (Object.keys(HARNESS_HOSTS) as HarnessHost[]).filter((host) =>
    host === "runner_then_sandbox" ? allowedHosts.has("runner") && allowedHosts.has("sandbox") : allowedHosts.has(host),
  );
  // OpenAI does not permit ChatGPT sign-in through a hosted service: Codex subscriptions run on runners only.
  const auths = (Object.keys(HARNESS_AUTHS) as HarnessAuth[]).filter(
    (auth) => !(spec?.kind === "codex" && auth !== "api_key" && spec.host === "sandbox"),
  );

  return (
    <div className="space-y-4" data-testid="agent-runtime">
      <fieldset className="space-y-2">
        <legend className="text-xs font-medium text-neutral-600 dark:text-neutral-300">Runtime</legend>
        <label className="flex items-start gap-2 text-xs text-foreground">
          <input
            type="radio"
            name="agent-runtime"
            data-testid="runtime-native"
            disabled={!canEdit}
            checked={!spec}
            onChange={() => patch({ harness: null })}
          />
          <span>
            <strong>Majordome</strong>: the platform&apos;s own agent loop, on the models and keys of the Model section.
          </span>
        </label>
        {kinds.map((kind) => (
          <label key={kind.kind} className="flex items-start gap-2 text-xs text-foreground">
            <input
              type="radio"
              name="agent-runtime"
              data-testid={`runtime-${kind.kind}`}
              disabled={!canEdit || (!kind.enabled && spec?.kind !== kind.kind)}
              checked={spec?.kind === kind.kind}
              onChange={() => patch({ harness: defaultSpec(kind.kind, overview), sandbox_enabled: true })}
            />
            <span>
              <strong>{kind.title}</strong>: the official {kind.title} program runs each turn, with this
              agent&apos;s prompt, skills, memories and MCP servers.
              {!kind.enabled && kind.problem && <span className="block text-[11px] text-amber-600 dark:text-amber-400">{kind.problem}</span>}
            </span>
          </label>
        ))}
      </fieldset>

      {spec && (
        <>
          {overview && <RuntimeReadiness spec={spec} overview={overview} />}
          {current && (
            <RuntimeLimits kind={current} chosen={(overview?.missing_tools ?? []).filter((tool) => draft.whitelisted_tools.includes(tool))} />
          )}
          <Field label="Model" hint="An alias follows the vendor's latest of that family; the turn pins it to an id the organization allows.">
            {(control) => (
              <Select {...control} data-testid="runtime-model" disabled={!canEdit} value={spec.model} onChange={(e) => update({ model: e.target.value })} className="max-w-sm">
                <option value="">The CLI&apos;s default</option>
                {current?.models.map((model) => (
                  <option key={model.id} value={model.aliases[0] ?? model.id}>
                    {model.title}
                  </option>
                ))}
              </Select>
            )}
          </Field>
          <Field label="Where it runs" hint="A runner is the requester's own machine or VM, added under Settings > Subscriptions & runners.">
            {(control) => (
              <Select {...control} data-testid="runtime-host" disabled={!canEdit} value={spec.host} onChange={(e) => update({ host: e.target.value as HarnessHost })} className="max-w-sm">
                {hosts.map((host) => (
                  <option key={host} value={host}>
                    {HARNESS_HOSTS[host].label}
                  </option>
                ))}
              </Select>
            )}
          </Field>
          <Field label="Who pays" hint="A subscription is always the requester's own: never another member's, never shared.">
            {(control) => (
              <Select {...control} data-testid="runtime-auth" disabled={!canEdit} value={spec.auth} onChange={(e) => update({ auth: e.target.value as HarnessAuth })} className="max-w-sm">
                {auths.map((auth) => (
                  <option key={auth} value={auth}>
                    {HARNESS_AUTHS[auth].label}
                  </option>
                ))}
              </Select>
            )}
          </Field>
          {spec.auth !== "api_key" && (
            <p data-testid="runtime-subscription-notice" className="flex gap-2 rounded-lg border border-amber-500/40 bg-amber-500/5 p-2 text-[11px] text-foreground">
              <Info className="mt-0.5 h-3.5 w-3.5 shrink-0 text-amber-600" aria-hidden="true" />
              <span>
                Each person who talks to this agent pays with their own plan, and is responsible for using it as
                their plan&apos;s terms allow (personal or work use). Subscriptions only run in sessions nobody else
                uses{overview && !overview.subscriptions_in_sandboxes ? ", and on this deployment only on runners" : ""}.
              </span>
            </p>
          )}
          <Field label="When it cannot run" hint="No subscription connected, a runner offline, a limit reached.">
            {(control) => (
              <Select {...control} data-testid="runtime-fallback" disabled={!canEdit} value={spec.fallback} onChange={(e) => update({ fallback: e.target.value as HarnessSpec["fallback"] })} className="max-w-sm">
                <option value="refuse">Refuse the turn and say why</option>
                <option value="native">Run the platform&apos;s own loop instead</option>
              </Select>
            )}
          </Field>
        </>
      )}
    </div>
  );
};
