"use client";

import React from "react";
import { Filter } from "lucide-react";
import { useTeams } from "../../../lib/teams";
import { useOwnerFilter } from "../../../lib/useOwnerFilter";
import { ownerLabel, type OwnerFilter } from "../../../lib/ownership";
import type { Team } from "../../../lib/teams";

/** "your", "the organization's", "team Data's": whose objects a filtered list shows. */
export function ownerPossessive(filter: Exclude<OwnerFilter, "all">, teams: Team[]): string {
  if (filter === "me") return "your";
  if (filter === "org") return "the organization's";
  return `team ${ownerLabel(filter, teams)}'s`;
}

/**
 * Says that the navigation's "Showing" filter hides part of a list, and undoes it in one click.
 * The filter is remembered per organization, so without this a person who narrowed it last week
 * looks for an object that is only hidden.
 */
export const OwnerScopeNotice: React.FC<{ noun: string; hidden?: number }> = ({ noun, hidden }) => {
  const { teams } = useTeams();
  const [filter, setFilter] = useOwnerFilter();
  if (filter === "all") return null;
  return (
    <p
      role="status"
      data-testid="owner-scope-notice"
      className="flex flex-wrap items-center gap-x-1.5 gap-y-1 rounded-lg border border-brand/30 bg-brand/5 px-2.5 py-2 text-xs text-foreground"
    >
      <Filter className="h-3.5 w-3.5 shrink-0 text-brand" aria-hidden="true" />
      <span>
        Showing only {ownerPossessive(filter, teams)} {noun}
        {hidden ? ` (${hidden} more hidden)` : ""}.
      </span>
      <button
        type="button"
        data-testid="owner-scope-show-all"
        onClick={() => setFilter("all")}
        className="font-semibold text-brand underline-offset-2 hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-brand/60"
      >
        Show everything
      </button>
    </p>
  );
};
