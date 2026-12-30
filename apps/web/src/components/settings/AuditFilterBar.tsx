"use client";

import React from "react";
import { Field, Input, Select } from "../ui/Field";
import { Button } from "../ui/Button";
import { AuditFilters, NO_AUDIT_FILTERS } from "../../lib/audit-filters";
import { isComposing } from "../../lib/composing";

interface Props {
  filters: AuditFilters;
  eventTypes: string[];
  actors: { id: string; label: string }[];
  onChange: (filters: AuditFilters) => void;
}

/** Narrows the audit log on the server, across its whole history. */
export const AuditFilterBar: React.FC<Props> = ({ filters, eventTypes, actors, onChange }) => {
  const set = (name: keyof AuditFilters) => (value: string) => {
    if (value !== filters[name]) onChange({ ...filters, [name]: value });
  };
  // A filter from the address is offered before the API has said which values exist.
  const types = filters.type && !eventTypes.includes(filters.type) ? [filters.type, ...eventTypes] : eventTypes;
  return (
    <div className="grid grid-cols-1 items-end gap-3 sm:grid-cols-2 lg:grid-cols-3">
      <Field label="Event type">
        {(props) => (
          <Select {...props} value={filters.type} onChange={(e) => set("type")(e.target.value)} data-testid="audit-type-filter">
            <option value="">All events</option>
            {types.map((type) => (
              <option key={type} value={type}>
                {type}
              </option>
            ))}
          </Select>
        )}
      </Field>
      <Field label="Actor">
        {(props) => (
          <Select {...props} value={filters.actor} onChange={(e) => set("actor")(e.target.value)} data-testid="audit-actor-filter">
            <option value="">Anyone</option>
            {actors.map((actor) => (
              <option key={actor.id} value={actor.id}>
                {actor.label}
              </option>
            ))}
          </Select>
        )}
      </Field>
      <Field label="Session id">
        {(props) => (
          // Applied on Enter or on leaving the box, not on every key.
          <Input
            {...props}
            key={filters.session}
            defaultValue={filters.session}
            onBlur={(e) => set("session")(e.target.value.trim())}
            onKeyDown={(e) => e.key === "Enter" && !isComposing(e) && set("session")(e.currentTarget.value.trim())}
            data-testid="audit-session-filter"
          />
        )}
      </Field>
      <Field label="From">
        {(props) => (
          <Input {...props} type="date" value={filters.from} onChange={(e) => set("from")(e.target.value)} data-testid="audit-from-filter" />
        )}
      </Field>
      <Field label="To">
        {(props) => (
          <Input {...props} type="date" value={filters.to} onChange={(e) => set("to")(e.target.value)} data-testid="audit-to-filter" />
        )}
      </Field>
      <div>
        <Button variant="secondary" size="sm" onClick={() => onChange(NO_AUDIT_FILTERS)} data-testid="audit-clear-filters">
          Clear filters
        </Button>
      </div>
    </div>
  );
};
