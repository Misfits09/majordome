"use client";

import React, { useCallback, useEffect, useState } from "react";
import { AlertTriangle, CheckCircle2, ExternalLink, Info } from "lucide-react";
import { HARNESS_TITLES, listRunners, listSubscriptions, type HarnessOverview, type Runner, type Subscription } from "../../../lib/harness";
import type { HarnessSpec } from "../../../types/mission";

type State = "ok" | "todo" | "info";

interface Check {
  id: string;
  state: State;
  text: React.ReactNode;
}

const SETUP_PAGE = "/settings/user/harness";

// A new tab keeps the agent being edited; the checks reload when this tab is focused again.
function PageLink({ href, children }: { href: string; children: React.ReactNode }) {
  return (
    <a href={href} target="_blank" rel="noreferrer" className="inline-flex items-center gap-0.5 font-medium text-primary underline underline-offset-2">
      {children}
      <ExternalLink className="h-3 w-3" aria-hidden="true" />
    </a>
  );
}

function runnerChecks(spec: HarnessSpec, runners: Runner[]): Check[] {
  const online = runners.find((r) => r.online);
  const orSandbox = spec.host === "runner_then_sandbox" ? " Until then, turns run in the sandbox." : "";
  if (runners.length === 0) {
    return [{
      id: "runner",
      state: "todo",
      text: <>Add a runner in <PageLink href={SETUP_PAGE}>Subscriptions &amp; runners</PageLink> and run the commands it shows on your machine.{orSandbox}</>,
    }];
  }
  if (!online) {
    return [{
      id: "runner",
      state: "todo",
      text: <>Your runner {runners.map((r) => r.name).join(", ")} is offline: run <code>majordome-runner connect</code> on your machine.{orSandbox}</>,
    }];
  }
  const checks: Check[] = [{ id: "runner", state: "ok", text: <>Your runner {online.name} is online.</> }];
  if (spec.kind === "claude_code" && spec.auth !== "api_key" && online.capabilities.claude_signed_in === false) {
    checks.push({ id: "runner-login", state: "todo", text: <>Sign Claude in on your runner: <code>majordome-runner login claude</code> with the token from <code>claude setup-token</code>.</> });
  }
  if (spec.kind === "codex" && spec.auth !== "api_key" && online.capabilities.codex_signed_in === false) {
    checks.push({ id: "runner-login", state: "todo", text: <>Sign Codex in on your runner: <code>codex login</code>.</> });
  }
  return checks;
}

function sandboxSubscriptionCheck(spec: HarnessSpec, overview: HarnessOverview, subscriptions: Subscription[]): Check {
  if (!overview.subscriptions_allowed) {
    return {
      id: "subscription",
      state: "todo",
      text: <>This organization does not allow members&apos; subscriptions: an administrator can allow them in Models &amp; keys, under External harnesses. Or pay with an API key.</>,
    };
  }
  if (!overview.subscriptions_in_sandboxes) {
    return {
      id: "subscription",
      state: "todo",
      text: <>This deployment runs subscriptions only on runners: choose <em>The requester&apos;s runner</em> in Where it runs, or pay with an API key.</>,
    };
  }
  const subscription = subscriptions.find((s) => s.provider === "anthropic");
  if (!subscription) {
    return {
      id: "subscription",
      state: "todo",
      text: <>Connect your Claude subscription: run <code>claude setup-token</code> on your computer and paste the token in <PageLink href={SETUP_PAGE}>Subscriptions &amp; runners</PageLink>.</>,
    };
  }
  if (!subscription.terms_accepted) {
    return { id: "subscription", state: "todo", text: <>Accept the updated notice on your subscription in <PageLink href={SETUP_PAGE}>Subscriptions &amp; runners</PageLink>.</> };
  }
  return { id: "subscription", state: "ok", text: <>Your Claude subscription is connected ({subscription.fingerprint}).</> };
}

function checksFor(spec: HarnessSpec, overview: HarnessOverview, subscriptions: Subscription[], runners: Runner[]): Check[] {
  const checks: Check[] = [];
  if (spec.host !== "sandbox") checks.push(...runnerChecks(spec, runners));
  if (spec.host !== "runner" && spec.auth !== "api_key" && spec.kind === "claude_code") {
    checks.push(sandboxSubscriptionCheck(spec, overview, subscriptions));
  }
  if (spec.auth !== "subscription") {
    const provider = spec.kind === "codex" ? "OpenAI" : "Anthropic";
    const orgKeys = overview.org_keys ? " or the organization's" : "";
    checks.push({
      id: "api-key",
      state: "info",
      text: <>{spec.auth === "api_key" ? "Pays" : "At the plan's limit, pays"} with your own {provider} key (<PageLink href="/settings/user/keys">My keys</PageLink>){orgKeys}.</>,
    });
  }
  return checks;
}

const ICONS: Record<State, React.ReactNode> = {
  ok: <CheckCircle2 className="mt-0.5 h-3.5 w-3.5 shrink-0 text-emerald-600" aria-hidden="true" />,
  todo: <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0 text-amber-600" aria-hidden="true" />,
  info: <Info className="mt-0.5 h-3.5 w-3.5 shrink-0 text-muted-foreground" aria-hidden="true" />,
};

/** What the signed-in member still has to set up before this harness agent can run for them. */
export const RuntimeReadiness: React.FC<{ spec: HarnessSpec; overview: HarnessOverview }> = ({ spec, overview }) => {
  const [subscriptions, setSubscriptions] = useState<Subscription[]>([]);
  const [runners, setRunners] = useState<Runner[]>([]);
  const reload = useCallback(() => {
    void listSubscriptions().then(setSubscriptions, () => setSubscriptions([]));
    void listRunners().then(setRunners, () => setRunners([]));
  }, []);
  useEffect(() => {
    reload();
    window.addEventListener("focus", reload);
    return () => window.removeEventListener("focus", reload);
  }, [reload]);

  const checks = checksFor(spec, overview, subscriptions, runners);
  if (checks.length === 0) return null;
  const ready = checks.every((c) => c.state !== "todo");
  return (
    <section data-testid="runtime-readiness" data-ready={ready} className="space-y-1.5 rounded-lg border border-border/70 p-2 text-[11px] text-foreground">
      <h3 className="font-medium">{ready ? `Ready to run ${HARNESS_TITLES[spec.kind]} for you` : `Before ${HARNESS_TITLES[spec.kind]} can run for you`}</h3>
      <ul className="space-y-1">
        {checks.map((check) => (
          <li key={check.id} data-testid={`readiness-${check.id}`} data-state={check.state} className="flex gap-2">
            {ICONS[check.state]}
            <span>{check.text}</span>
          </li>
        ))}
      </ul>
      {spec.auth !== "api_key" || spec.host !== "sandbox" ? (
        <p className="text-muted-foreground">Everyone who talks to this agent needs the same setup on their own account.</p>
      ) : null}
    </section>
  );
};
