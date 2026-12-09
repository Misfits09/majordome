"use client";

import React, { useMemo, useState } from "react";
import { Lock, Plus, Search, X } from "lucide-react";
import { Button } from "../../ui/Button";
import { useAccess } from "../../../lib/access";
import { useTeams } from "../../../lib/teams";
import { useOwnerFilter } from "../../../lib/useOwnerFilter";
import { canManageOwner, listGroups, matchesOwner, type Owned } from "../../../lib/ownership";
import { OwnerScopeNotice } from "./OwnerScopeNotice";

/** What a list row shows of one object. */
export interface ResourceRow {
  title: string;
  /** One line under the title (a description, an endpoint). */
  subtitle?: string;
  /** Small facts beside the title: a status, a count, where it comes from. */
  badges?: React.ReactNode;
  icon?: React.ReactNode;
  /** False lists it at the end of its group, smaller. Absent: the kind has no off state. */
  enabled?: boolean;
}

interface ResourceBrowserProps<T extends Owned> {
  /** "skill" / "skills": the words the list, its search and its notices use. */
  noun: { one: string; many: string };
  items: T[];
  idOf: (item: T) => string;
  rowOf: (item: T) => ResourceRow;
  /** The text the search matches, beyond the title and subtitle (tool names, a repository). */
  searchTextOf?: (item: T) => string;
  selectedId: string | null;
  onSelect: (item: T) => void;
  /** Row and group test ids: `${testIdPrefix}-item-${id}`, `${testIdPrefix}-group-${owner}`. */
  testIdPrefix: string;
  /** The "New …" button; the owner is chosen in the editor it opens. */
  create?: { label: string; onClick: () => void; disabled?: boolean };
  /** Above the search: tabs between kinds (agents and subagent roles). */
  toolbar?: React.ReactNode;
  /** False: one flat list, not split by owner (subagent roles belong to the organization). */
  grouped?: boolean;
  /** The editor or details of the selected object, or what to do when none is. */
  detail: React.ReactNode;
  /** The list has not arrived ("loading") or could not be read ("failed", with `onRetry`): no row is offered meanwhile. */
  status?: "loading" | "failed";
  onRetry?: () => void;
}

/**
 * The one way an owned kind (agents, skills, MCP servers, knowledge bases) is listed and edited:
 * a searchable list split by owner on the left (yours, each team's, the organization's; what is
 * switched off last and smaller), the selected object's editor on the right. The navigation's
 * "Showing" filter narrows the list, and the list says so.
 */
export function ResourceBrowser<T extends Owned>({
  noun,
  items,
  idOf,
  rowOf,
  searchTextOf,
  selectedId,
  onSelect,
  testIdPrefix,
  create,
  toolbar,
  grouped = true,
  detail,
  status,
  onRetry,
}: ResourceBrowserProps<T>) {
  const access = useAccess();
  const { teams } = useTeams();
  const [owner] = useOwnerFilter();
  const [query, setQuery] = useState("");

  const needle = query.trim().toLowerCase();
  const matches = useMemo(
    () => (item: T) => {
      if (!needle) return true;
      const row = rowOf(item);
      return [row.title, row.subtitle ?? "", searchTextOf?.(item) ?? ""].join(" ").toLowerCase().includes(needle);
    },
    [needle, rowOf, searchTextOf],
  );
  // Placeholders shown before the list arrives must not be opened: an edit would start from them.
  const listed = status ? [] : items;
  const owned = grouped ? listed.filter((item) => matchesOwner(item, owner)) : listed;
  const shown = owned.filter(matches);
  const hiddenByOwner = grouped ? listed.filter(matches).length - shown.length : 0;
  const groups = grouped
    ? listGroups(shown, teams, (item) => rowOf(item).title, (item) => rowOf(item).enabled !== false)
    : [
        {
          key: "org" as const,
          label: "",
          on: shown.filter((item) => rowOf(item).enabled !== false),
          off: shown.filter((item) => rowOf(item).enabled === false),
        },
      ];

  const renderRow = (item: T, compact: boolean) => {
    const id = idOf(item);
    const row = rowOf(item);
    const selected = selectedId === id;
    return (
      <li key={id}>
        <button
          type="button"
          data-testid={`${testIdPrefix}-item-${id}`}
          data-enabled={row.enabled === false ? "false" : "true"}
          aria-current={selected ? "true" : undefined}
          onClick={() => onSelect(item)}
          className={`w-full rounded-lg border text-left transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-brand/60 ${
            selected ? "border-brand bg-brand/5" : "border-border/70 hover:bg-surface-elevated"
          } ${compact ? "px-2.5 py-1.5" : "p-2.5"}`}
        >
          <span className="flex items-center justify-between gap-2">
            <span className="flex min-w-0 items-center gap-1.5">
              {!compact && row.icon}
              <span className={`truncate ${compact ? "text-[11px] text-neutral-500" : "text-xs font-semibold text-foreground"}`}>
                {row.title}
              </span>
            </span>
            {!compact && row.badges && <span className="flex shrink-0 items-center gap-1">{row.badges}</span>}
          </span>
          {!compact && row.subtitle && (
            <span className="mt-0.5 block truncate text-[11px] text-neutral-500">{row.subtitle}</span>
          )}
        </button>
      </li>
    );
  };

  return (
    <div className="grid grid-cols-1 gap-6 lg:grid-cols-[19rem_minmax(0,1fr)]">
      <div className="space-y-3" data-testid={`${testIdPrefix}-list`}>
        {toolbar}
        {create && (
          <Button variant="dashed" size="sm" fullWidth onClick={create.onClick} disabled={create.disabled} data-testid={`${testIdPrefix}-new`}>
            <Plus className="h-3.5 w-3.5" aria-hidden="true" /> {create.label}
          </Button>
        )}
        {grouped && <OwnerScopeNotice noun={noun.many} hidden={hiddenByOwner} />}
        <label className="relative block">
          <span className="sr-only">Search {noun.many}</span>
          <Search className="pointer-events-none absolute left-2 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-neutral-500" aria-hidden="true" />
          <input
            type="search"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            placeholder={`Search ${noun.many}`}
            data-testid={`${testIdPrefix}-search`}
            className="w-full rounded-lg border border-surface-border bg-surface py-1.5 pl-7 pr-7 text-xs text-foreground placeholder:text-neutral-500 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-brand/60"
          />
          {query && (
            <button
              type="button"
              aria-label="Clear the search"
              onClick={() => setQuery("")}
              className="absolute right-1.5 top-1/2 -translate-y-1/2 rounded p-0.5 text-neutral-500 hover:text-foreground"
            >
              <X className="h-3.5 w-3.5" aria-hidden="true" />
            </button>
          )}
        </label>

        {status === "loading" && (
          <p className="text-xs text-neutral-500" role="status" data-testid={`${testIdPrefix}-loading`}>
            Loading {noun.many}…
          </p>
        )}
        {status === "failed" && (
          <p className="text-xs text-rose-600 dark:text-rose-400" role="alert" data-testid={`${testIdPrefix}-load-failed`}>
            The {noun.many} could not be loaded.{" "}
            {onRetry && (
              <button type="button" onClick={onRetry} className="font-semibold underline">
                Retry
              </button>
            )}
          </p>
        )}
        {!status && shown.length === 0 && (
          <p className="text-xs text-neutral-500" data-testid={`${testIdPrefix}-empty`}>
            {needle
              ? `No ${noun.one} matches “${query.trim()}”${hiddenByOwner ? " here" : ""}.`
              : owned.length === 0 && items.length > 0
                ? `None here.`
                : `No ${noun.one} yet.`}
          </p>
        )}

        <ul className="space-y-4" aria-label={noun.many}>
          {groups
            .filter((group) => group.on.length + group.off.length > 0)
            .map((group) => {
              const readOnly = grouped && !canManageOwner(access, teams, group.key);
              const labelId = `${testIdPrefix}-group-label-${group.key}`;
              return (
                <li key={group.key} data-testid={`${testIdPrefix}-group-${group.key}`}>
                  {grouped && (
                    <p id={labelId} className="mb-1.5 flex items-center gap-1.5 px-0.5 text-[12px] font-semibold text-neutral-600 dark:text-neutral-300">
                      {group.label}
                      <span className="font-normal text-neutral-500">{group.on.length + group.off.length}</span>
                      {readOnly && (
                        <span className="ml-auto inline-flex items-center gap-1 text-[10px] font-normal text-neutral-500" title="You can use these; their owner changes them">
                          <Lock className="h-2.5 w-2.5" aria-hidden="true" />
                          read-only
                        </span>
                      )}
                    </p>
                  )}
                  <ul className="space-y-1.5" aria-labelledby={grouped ? labelId : undefined}>
                    {group.on.map((item) => renderRow(item, false))}
                  </ul>
                  {group.off.length > 0 && (
                    <>
                      <p className="mb-1 mt-2.5 px-0.5 text-[10px] uppercase tracking-wide text-neutral-500">Off · {group.off.length}</p>
                      <ul className="space-y-1" aria-label={`${group.label || noun.many} switched off`}>
                        {group.off.map((item) => renderRow(item, true))}
                      </ul>
                    </>
                  )}
                </li>
              );
            })}
        </ul>
      </div>
      {/* Sticky beside a long list: the editor of a row picked far down stays in view. */}
      <div
        className="min-w-0 self-start rounded-xl border border-surface-border bg-surface-card p-4 lg:sticky lg:top-4 lg:max-h-[calc(100vh-2rem)] lg:overflow-y-auto"
        data-testid={`${testIdPrefix}-detail`}
      >
        {detail}
      </div>
    </div>
  );
}
