"use client";

import React, { useCallback, useState } from "react";
import { Download } from "lucide-react";
import { formatMoment } from "../../lib/time";
import { getJson, useLoad } from "../../lib/useLoad";
import { Field, Select } from "../ui/Field";
import { LoadError } from "../ui/LoadError";
import { Figures, GroupTabs } from "./GroupTabs";

interface Totals {
  opened: number;
  merged: number;
  closed: number;
  still_open: number;
  merge_rate: number | null;
  cost_usd: number;
  cost_per_merged_usd: number | null;
  median_hours_to_merge: number | null;
}

interface Group extends Totals {
  key: string;
  name: string;
}

interface Results {
  since: number;
  recorded_since: number;
  total: Totals;
  by_mission: Group[];
  by_agent: Group[];
  by_team: Group[];
}

const VIEWS = [
  { key: "by_mission", label: "By mission" },
  { key: "by_agent", label: "By agent" },
  { key: "by_team", label: "By team" },
] as const;

const PERIODS = [
  { days: 30, label: "Last 30 days" },
  { days: 90, label: "Last 90 days" },
  { days: 365, label: "Last 12 months" },
];

/** What cannot be told yet is a dash, never a zero. */
const rate = (value: number | null) => (value === null ? "—" : `${Math.round(value * 100)}%`);
const dollars = (value: number | null) => (value === null ? "—" : `$${value.toFixed(2)}`);
const duration = (hours: number | null) =>
  hours === null ? "—" : hours < 48 ? `${hours.toFixed(1)} h` : `${(hours / 24).toFixed(1)} days`;

/** The pull requests the agent opened: how many were merged and what a merged one cost. */
export const ResultsPanel: React.FC = () => {
  const [days, setDays] = useState(90);
  const [view, setView] = useState<(typeof VIEWS)[number]["key"]>("by_mission");
  const read = useCallback(() => getJson<Results>(`/v1/admin/results?days=${days}`), [days]);
  const { data: results, error, reload } = useLoad(read);
  const total = results?.total;
  const rows = results?.[view] ?? [];

  return (
    <section className="space-y-3" data-testid="results-panel" aria-labelledby="results-title">
      <div className="flex flex-wrap items-end justify-between gap-3">
        <div className="max-w-xl space-y-1">
          <h2 id="results-title" className="font-display text-base font-semibold text-foreground">
            Pull request results
          </h2>
          <p className="text-xs text-muted-foreground">
            The pull requests the agent opened. The cost is what the conversations that opened them cost; your forge&apos;s webhooks say
            which were merged or closed.
          </p>
        </div>
        <div className="flex items-end gap-2">
          <Field label="Period" className="w-40">
            {(control) => (
              <Select {...control} value={String(days)} onChange={(event) => setDays(Number(event.target.value))}>
                {PERIODS.map((period) => (
                  <option key={period.days} value={period.days}>
                    {period.label}
                  </option>
                ))}
              </Select>
            )}
          </Field>
          <a
            href={`/v1/admin/results/pull-requests.csv?days=${days}`}
            download="pull-requests.csv"
            className="inline-flex items-center gap-1.5 rounded-lg border border-surface-border bg-surface-card px-3 py-2 text-sm text-foreground hover:border-brand/50"
          >
            <Download className="h-3.5 w-3.5" aria-hidden="true" /> CSV
          </a>
        </div>
      </div>
      <LoadError what="the results" error={error} onRetry={() => void reload()} />
      {results && results.since === results.recorded_since && (
        <p className="text-xs text-muted-foreground" data-testid="results-since">
          Recorded since {formatMoment(results.recorded_since * 1000)}. What came before is unknown.
        </p>
      )}
      <Figures
        values={[
          ["Merged of those that ended", total ? `${rate(total.merge_rate)} (${total.merged} of ${total.merged + total.closed})` : "…"],
          ["Cost of a merged pull request", total ? dollars(total.cost_per_merged_usd) : "…"],
          ["Usual time to merge", total ? duration(total.median_hours_to_merge) : "…"],
        ]}
      />
      <GroupTabs id="results" label="Group results" views={VIEWS} current={view} onSelect={setView} />
      <div
        id="results-tabpanel"
        role="tabpanel"
        aria-labelledby={`results-tab-${view}`}
        tabIndex={0}
        className="overflow-x-auto rounded-xl border border-surface-border bg-surface-card"
      >
        <table className="w-full text-xs">
          <thead className="text-[11px] text-muted-foreground">
            <tr>
              <th className="px-4 py-2 text-left">{VIEWS.find((v) => v.key === view)?.label.replace("By ", "")}</th>
              {["Opened", "Merged", "Closed", "Still open", "Merge rate", "Cost", "Per merged"].map((name) => (
                <th key={name} className="whitespace-nowrap px-4 py-2 text-right">
                  {name}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {results && rows.length === 0 && (
              <tr>
                <td colSpan={8} className="px-4 py-4 text-center text-muted-foreground">
                  No pull request opened in this period.
                </td>
              </tr>
            )}
            {rows.map((row) => (
              <tr key={row.key} className="border-t border-surface-border/60">
                <td className="px-4 py-2 text-foreground">{row.name}</td>
                {[row.opened, row.merged, row.closed, row.still_open, rate(row.merge_rate), dollars(row.cost_usd), dollars(row.cost_per_merged_usd)].map(
                  (value, index) => (
                    <td key={index} className="whitespace-nowrap px-4 py-2 text-right font-mono">
                      {value}
                    </td>
                  ),
                )}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </section>
  );
};
