"use client";

import React, { useCallback, useEffect, useState } from "react";
import { LoadError } from "../ui/LoadError";
import { getJson, useLoad } from "../../lib/useLoad";
import { Figures, GroupTabs } from "./GroupTabs";

interface Group {
  key: string;
  cost_usd: number;
  calls: number;
  prompt_tokens: number;
  completion_tokens: number;
}

interface ModelUsage {
  prompt_tokens: number;
  completion_tokens: number;
  cost_usd: number;
}

interface Usage {
  total_cost_usd: number;
  total_tokens: number;
  calls: number;
  own_key_cost_usd: number;
  models: Record<string, ModelUsage>;
  by_agent?: Group[];
  by_credential?: Group[];
  by_member?: Group[];
}

const VIEWS = [
  { key: "by_agent", label: "By agent" },
  { key: "by_credential", label: "By credential" },
  { key: "by_member", label: "By member" },
  { key: "models", label: "By model" },
] as const;

type View = (typeof VIEWS)[number]["key"];

/** This month's spend, in total and grouped by agent, credential, member or model. */
export const UsageBreakdown: React.FC<{ scope: "org" | "user" }> = ({ scope }) => {
  const readUsage = useCallback(() => getJson<Usage>(scope === "org" ? "/v1/settings/org/usage" : "/v1/settings/user/usage"), [scope]);
  const { data: usage, error, reload } = useLoad(readUsage);
  const [view, setView] = useState<View>(scope === "org" ? "by_agent" : "models");
  const [names, setNames] = useState<Record<string, string>>({});

  useEffect(() => {
    fetch("/v1/agents")
      .then((res) => (res.ok ? res.json() : []))
      .then((agents: { id: string; name: string }[]) =>
        setNames(Object.fromEntries(agents.map((a) => [a.id, a.name]))),
      )
      .catch(() => undefined);
  }, []);

  const rows: Group[] =
    view === "models"
      ? Object.entries(usage?.models ?? {}).map(([key, m]) => ({
          key,
          cost_usd: m.cost_usd,
          calls: 0,
          prompt_tokens: m.prompt_tokens,
          completion_tokens: m.completion_tokens,
        }))
      : (usage?.[view] ?? []);
  // The API leaves out the groupings the person may not see (by member, by credential).
  const views = VIEWS.filter((v) => v.key === "models" || (scope === "org" && usage?.[v.key] !== undefined));

  return (
    <section className="space-y-3" data-testid={`usage-breakdown-${scope}`}>
      <h2 className="font-display text-base font-semibold text-foreground">
        {scope === "org" ? "This month's spend" : "Your usage this month"}
      </h2>
      <LoadError what="the usage" error={error} onRetry={() => void reload()} />
      <Figures
        values={[
          ["Spent", usage ? `$${(usage.total_cost_usd ?? 0).toFixed(2)}` : "…"],
          ["Tokens", usage ? (usage.total_tokens ?? 0).toLocaleString() : "…"],
          ["On members' own keys", usage ? `$${(usage.own_key_cost_usd ?? 0).toFixed(2)}` : "…"],
        ]}
      />
      {views.length > 1 && <GroupTabs id="usage" label="Group spend" views={views} current={view} onSelect={setView} />}
      <div
        id="usage-tabpanel"
        role={views.length > 1 ? "tabpanel" : undefined}
        aria-labelledby={views.length > 1 ? `usage-tab-${view}` : undefined}
        className="overflow-x-auto rounded-xl border border-surface-border bg-surface-card"
      >
        <table className="w-full text-xs">
          <thead className="text-[11px] text-muted-foreground">
            <tr>
              <th className="px-4 py-2 text-left">{VIEWS.find((v) => v.key === view)?.label.replace("By ", "")}</th>
              <th className="px-4 py-2 text-right">Tokens</th>
              <th className="px-4 py-2 text-right">Cost</th>
            </tr>
          </thead>
          <tbody>
            {usage && rows.length === 0 && (
              <tr>
                <td colSpan={3} className="px-4 py-4 text-center text-neutral-500">
                  Nothing spent yet this month.
                </td>
              </tr>
            )}
            {rows.map((row) => (
              <tr key={row.key} className="border-t border-surface-border/60">
                <td className="px-4 py-2 text-foreground">
                  {row.key === "unattributed" ? "Unattributed (before attribution)" : view === "by_agent" ? (names[row.key] ?? row.key) : row.key}
                </td>
                <td className="px-4 py-2 text-right font-mono">{(row.prompt_tokens + row.completion_tokens).toLocaleString()}</td>
                <td className="px-4 py-2 text-right font-mono">${row.cost_usd.toFixed(4)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </section>
  );
};
