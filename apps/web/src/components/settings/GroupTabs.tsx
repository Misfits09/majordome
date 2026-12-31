import React from "react";
import { tabKeyHandler } from "../../lib/tab-keys";

export interface GroupView<K extends string> {
  key: K;
  label: string;
}

/** How a table of figures is grouped; `id` names the tabs and their panel (`<id>-tabpanel`). */
export function GroupTabs<K extends string>({
  id,
  label,
  views,
  current,
  onSelect,
}: {
  id: string;
  label: string;
  views: readonly GroupView<K>[];
  current: K;
  onSelect: (view: K) => void;
}) {
  return (
    <div role="tablist" aria-label={label} className="flex gap-1">
      {views.map((v) => (
        <button
          key={v.key}
          type="button"
          role="tab"
          id={`${id}-tab-${v.key}`}
          aria-selected={current === v.key}
          aria-controls={`${id}-tabpanel`}
          tabIndex={current === v.key ? 0 : -1}
          onClick={() => onSelect(v.key)}
          onKeyDown={tabKeyHandler(views.map((x) => x.key), current, onSelect, (key) => `${id}-tab-${key}`)}
          className={`rounded-lg px-2.5 py-1 text-xs ${current === v.key ? "bg-surface-elevated font-semibold text-foreground" : "text-neutral-500 hover:text-foreground"}`}
        >
          {v.label}
        </button>
      ))}
    </div>
  );
}

/** The figures above such a table. */
export const Figures: React.FC<{ values: readonly (readonly [label: string, value: string])[] }> = ({ values }) => (
  <div className="grid gap-3 sm:grid-cols-3">
    {values.map(([label, value]) => (
      <div key={label} className="rounded-xl border border-surface-border bg-surface-card p-4">
        <p className="text-[12px] text-neutral-500">{label}</p>
        <p className="font-display text-lg font-semibold text-foreground">{value}</p>
      </div>
    ))}
  </div>
);
