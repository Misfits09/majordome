"use client";

import React, { useCallback, useEffect, useRef, useState } from "react";
import { ScrollText, AlertCircle, RefreshCw, Download } from "lucide-react";
import { Disclosure } from "../../../../components/ui/Disclosure";
import { nameOf, usePeople } from "../../../../components/missions/pipeline/AccessFields";
import { AuditFilterBar } from "../../../../components/settings/AuditFilterBar";
import { useAccess } from "../../../../lib/access";
import { SettingsPage } from "../../../../components/settings/SettingsPage";
import {
  AuditFilters,
  auditApiQuery,
  auditFiltersFromSearch,
  auditFiltersToSearch,
} from "../../../../lib/audit-filters";

interface AuditEvent {
  id: string;
  event_type: string;
  actor_user_id: string | null;
  session_id: string | null;
  tool_name: string | null;
  risk_level: string | null;
  approved_by: string | null;
  result_summary: string | null;
  created_at: number;
  redacted: boolean;
  redaction_count: number;
  metadata?: Record<string, unknown>;
}

interface AuditPage {
  events: AuditEvent[];
  next_cursor: string | null;
  retention: { audit_days: number | null };
  event_types?: string[];
}

/** The session an event belongs to and what it is about. */
function EventDetails({ event }: { event: AuditEvent }) {
  const entries: [string, unknown][] = Object.entries({
    ...(event.session_id ? { session_id: event.session_id } : {}),
    ...event.metadata,
  });
  if (entries.length === 0) return null;
  return (
    <Disclosure summary="Details" testId="audit-details">
      <dl className="space-y-1 font-mono break-all whitespace-normal">
        {entries.map(([name, value]) => (
          <div key={name}>
            <dt className="inline text-muted-foreground">{name}: </dt>
            <dd className="inline">{typeof value === "string" ? value : JSON.stringify(value)}</dd>
          </div>
        ))}
      </dl>
    </Disclosure>
  );
}

export default function AuditLogPage() {
  const { isAdmin } = useAccess();

  const [events, setEvents] = useState<AuditEvent[]>([]);
  const [cursor, setCursor] = useState<string | null>(null);
  const [auditDays, setAuditDays] = useState<number | null>(null);
  const [eventTypes, setEventTypes] = useState<string[]>([]);
  // Null until the address has been read.
  const [filters, setFilters] = useState<AuditFilters | null>(null);
  const latestLoad = useRef(0);
  const people = usePeople(isAdmin);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(async (wanted: AuditFilters, after: string | null) => {
    // An answer to a question since replaced is dropped, whichever arrives last.
    const mine = ++latestLoad.current;
    setLoading(true);
    setError(null);
    if (!after) {
      setEvents([]);
      setCursor(null);
    }
    try {
      const res = await fetch(`/v1/admin/audit?${auditApiQuery(wanted, after)}`);
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.detail || `Failed to load the audit log (${res.status})`);
      if (mine !== latestLoad.current) return;
      const page = data as AuditPage;
      setEventTypes(page.event_types ?? []);
      setEvents((previous) => (after ? [...previous, ...page.events] : page.events));
      setCursor(page.next_cursor);
      setAuditDays(page.retention.audit_days);
    } catch (err) {
      if (mine !== latestLoad.current) return;
      setError(err instanceof Error ? err.message : "Failed to load the audit log");
    } finally {
      if (mine === latestLoad.current) setLoading(false);
    }
  }, []);

  useEffect(() => {
    setFilters(auditFiltersFromSearch(window.location.search));
  }, []);

  useEffect(() => {
    if (isAdmin && filters) void load(filters, null);
  }, [isAdmin, filters, load]);

  const applyFilters = (next: AuditFilters) => {
    window.history.replaceState(null, "", `${window.location.pathname}${auditFiltersToSearch(next)}`);
    setFilters(next);
  };

  if (!isAdmin) {
    return (
      <SettingsPage section="Governance" title="Audit log" icon={<ScrollText className="h-5 w-5" aria-hidden="true" />}>
        <p className="text-sm text-neutral-500">The audit log is managed by organization administrators.</p>
      </SettingsPage>
    );
  }

  const actorIds = [filters?.actor, ...people.map((p) => p.id), ...events.map((e) => e.actor_user_id)];
  const actors = [...new Set(actorIds.filter((id): id is string => Boolean(id)))].map((id) => ({
    id,
    label: nameOf(people, id),
  }));
  const retentionNote =
    auditDays === null ? "Events are kept indefinitely." : `Events are kept for ${auditDays} days (Settings → Security & data).`;

  return (
    <SettingsPage
      section="Governance"
      title="Audit log"
      icon={<ScrollText className="h-5 w-5" aria-hidden="true" />}
      description={`Approvals, tool calls, credential and settings changes, newest first. ${retentionNote}`}
      actions={
        <>
        <a
          href="/v1/admin/feedback"
          download="answer-ratings.json"
          data-testid="feedback-export"
          className="flex items-center gap-1.5 px-3 py-1.5 rounded-lg border border-border bg-surface-elevated text-xs text-foreground"
        >
          <Download className="w-3.5 h-3.5" aria-hidden="true" />
          <span>Export answer ratings</span>
        </a>
        <button
          type="button"
          onClick={() => filters && void load(filters, null)}
          className="flex items-center gap-1.5 px-3 py-1.5 rounded-lg border border-border bg-surface-elevated text-xs text-neutral-300"
        >
          <RefreshCw className={`w-3.5 h-3.5 ${loading ? "animate-spin" : ""}`} />
          <span>Refresh</span>
        </button>
        </>
      }
    >
      {error && (
        <div role="alert" className="flex items-center gap-2 p-3 rounded-lg border border-rose-500/30 bg-rose-500/10 text-xs text-rose-500">
          <AlertCircle className="w-4 h-4 shrink-0" />
          <span>{error}</span>
        </div>
      )}

      {filters && (
        <AuditFilterBar filters={filters} eventTypes={eventTypes} actors={actors} onChange={applyFilters} />
      )}

      {/* Focusable so that the keyboard can scroll it sideways on a narrow screen. */}
      <div className="border border-border rounded-lg overflow-x-auto" role="region" aria-label="Audit events" tabIndex={0}>
        <table className="w-full text-left text-xs" data-testid="audit-table">
          <thead className="bg-surface-subnav/80 border-b border-border text-muted-foreground">
            <tr>
              <th className="p-2.5">Time</th>
              <th className="p-2.5">Event</th>
              <th className="p-2.5">Actor</th>
              <th className="p-2.5">Target</th>
              <th className="p-2.5">Risk</th>
              <th className="p-2.5">Summary</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-border/60">
            {events.map((event) => (
              <tr key={event.id}>
                <td className="p-2.5 whitespace-nowrap text-muted-foreground">
                  {new Date(event.created_at * 1000).toLocaleString()}
                </td>
                <td className="p-2.5 font-medium text-brand">{event.event_type}</td>
                <td className="p-2.5 font-mono">{event.actor_user_id ? nameOf(people, event.actor_user_id) : "—"}</td>
                <td className="p-2.5 font-mono">{event.tool_name || "—"}</td>
                <td className="p-2.5">{event.risk_level || "—"}</td>
                <td className="p-2.5 max-w-xs">
                  <div className="truncate" title={event.result_summary || undefined}>
                    {event.result_summary || "—"}
                    {event.redacted && <span className="ml-1 text-muted-foreground">({event.redaction_count} redacted)</span>}
                  </div>
                  <EventDetails event={event} />
                </td>
              </tr>
            ))}
            {events.length === 0 && !loading && !error && (
              <tr>
                <td colSpan={6} className="p-4 text-center text-muted-foreground">
                  {filters && auditFiltersToSearch(filters) ? "No events match these filters." : "No events recorded."}
                </td>
              </tr>
            )}
          </tbody>
        </table>
      </div>

      {cursor && (
        <button
          type="button"
          onClick={() => filters && void load(filters, cursor)}
          disabled={loading}
          className="px-3 py-1.5 rounded-lg border border-border text-xs text-foreground hover:bg-surface-elevated disabled:opacity-50"
        >
          Load older events
        </button>
      )}
    </SettingsPage>
  );
}
