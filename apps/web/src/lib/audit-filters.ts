/** What the audit log page asks the API for, kept in the address so a reload shows the same. */
export interface AuditFilters {
  type: string;
  actor: string;
  session: string;
  /** Days as a date input writes them (YYYY-MM-DD), in the reader's time zone. */
  from: string;
  to: string;
}

export const NO_AUDIT_FILTERS: AuditFilters = { type: "", actor: "", session: "", from: "", to: "" };

const NAMES = Object.keys(NO_AUDIT_FILTERS) as (keyof AuditFilters)[];

export function auditFiltersFromSearch(search: string): AuditFilters {
  const params = new URLSearchParams(search);
  return NAMES.reduce((filters, name) => ({ ...filters, [name]: params.get(name) ?? "" }), NO_AUDIT_FILTERS);
}

export function auditFiltersToSearch(filters: AuditFilters): string {
  const params = new URLSearchParams(NAMES.filter((name) => filters[name]).map((name) => [name, filters[name]]));
  return params.size ? `?${params}` : "";
}

/** Epoch seconds at the start of ``day`` plus ``offset`` days, or null for no usable day. */
function startOfDay(day: string, offset = 0): number | null {
  const date = new Date(`${day}T00:00:00`);
  date.setDate(date.getDate() + offset);
  const seconds = Math.floor(date.getTime() / 1000);
  return Number.isNaN(seconds) || seconds < 0 ? null : seconds;
}

export function auditApiQuery(filters: AuditFilters, cursor: string | null): URLSearchParams {
  const wanted = {
    limit: "50",
    cursor,
    event_type: filters.type,
    actor: filters.actor,
    session_id: filters.session,
    since: filters.from && startOfDay(filters.from),
    until: filters.to && startOfDay(filters.to, 1),
  };
  return new URLSearchParams(
    Object.entries(wanted).flatMap(([name, value]) => (value ? [[name, String(value)]] : [])),
  );
}
