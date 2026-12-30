import type { SessionData } from "../../types/mission";
import type { SessionUpdate } from "../session-update";

/** `session` with the fields a live update carries. */
export function withUpdate<T extends SessionData>(session: T, update: SessionUpdate): T {
  return {
    ...session,
    ...(update.title !== undefined ? { title: update.title } : {}),
    ...(update.is_pinned !== undefined ? { is_pinned: update.is_pinned } : {}),
    ...(update.is_archived !== undefined ? { is_archived: update.is_archived } : {}),
    ...(update.sandbox_status !== undefined ? { sandbox_status: update.sandbox_status } : {}),
    ...(update.is_processing !== undefined ? { is_processing: update.is_processing } : {}),
    ...(update.awaiting_input !== undefined || update.last_turn_status !== undefined
      ? {
          metadata: {
            ...(session.metadata ?? {}),
            ...(update.awaiting_input !== undefined ? { awaiting_input: update.awaiting_input || undefined } : {}),
            ...(update.last_turn_status !== undefined ? { last_turn_status: update.last_turn_status } : {}),
          },
        }
      : {}),
  };
}

// What the live connection said while lists were being read. The server may have made a list just
// before a change whose update is shown first: the list then put the old value back for good.
let reading = 0;
let heard: { sessionId: string; update: SessionUpdate }[] = [];

// Deleted from this page: a list asked for before the server committed it still holds them.
const deleted = new Set<string>();

export function hearDelete(sessionId: string): void {
  deleted.add(sessionId);
}

export function hearUpdate(sessionId: string, update: SessionUpdate): void {
  if (reading > 0) heard.push({ sessionId, update });
}

/** A page of the session list with what was heard since it was asked, or null without one. */
export async function readSessions(
  params: URLSearchParams
): Promise<{ sessions: SessionData[]; nextCursor: string | null } | null> {
  const before = heard.length;
  reading += 1;
  try {
    const res = await fetch(`/v1/sessions?${params.toString()}`, { signal: AbortSignal.timeout(8000) });
    if (!res.ok) return null;
    const listed: unknown = await res.json();
    if (!Array.isArray(listed)) return null;
    const since = heard.slice(before);
    const sessions = (listed as SessionData[])
      .filter((session) => !deleted.has(session.session_id))
      .map((session) =>
        since.filter((h) => h.sessionId === session.session_id).reduce((s, h) => withUpdate(s, h.update), session)
      );
    return { sessions, nextCursor: res.headers.get("X-Next-Cursor") };
  } finally {
    reading -= 1;
    if (reading === 0) heard = [];
  }
}

/** Where a session sorts in the server's list: newest `(updated_at, session_id)` first. */
function listedBefore(a: SessionData, b: SessionData): boolean {
  const [left, right] = [Number(a.updated_at ?? 0), Number(b.updated_at ?? 0)];
  return left > right || (left === right && a.session_id > b.session_id);
}

/**
 * The list after its first page was read again: that page, then the sessions loaded further down
 * ("load more"). One the page should hold and does not was deleted, or is no longer shared.
 */
export function refreshedList(
  current: SessionData[],
  page: { sessions: SessionData[]; nextCursor: string | null },
  shown: Set<string>
): SessionData[] {
  const listed = new Set(page.sessions.map((s) => s.session_id));
  const last = page.sessions[page.sessions.length - 1];
  const kept = current.filter((session) => {
    if (listed.has(session.session_id)) return false;
    if (!shown.has(session.session_id)) return true;
    // Older than everything on the page: it belongs to a page this read did not ask for.
    return page.nextCursor !== null && last !== undefined && !listedBefore(session, last);
  });
  return [...page.sessions, ...kept];
}
