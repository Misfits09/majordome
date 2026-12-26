import type { AttachmentInfo, FlightLogEntry } from "../types/mission";
import { useMissionStore } from "./store";

export interface TurnNumbers {
  /** The turn each entry belongs to, by entry id (0 before the first message). */
  ofEntry: Map<string, number>;
  /** The person's message that each loaded turn answers. */
  asked: Map<number, FlightLogEntry>;
  total: number;
}

/** Number the turns on screen as the server does: by the messages the person sent, from the start
 * of the conversation and not from the first message loaded (`before` of them came earlier). */
export function numberTurns(entries: FlightLogEntry[], before: number): TurnNumbers {
  const ofEntry = new Map<string, number>();
  const asked = new Map<number, FlightLogEntry>();
  let total = before;
  for (const entry of entries) {
    if (entry.role === "USER") {
      total += 1;
      asked.set(total, entry);
    }
    ofEntry.set(entry.id, total);
  }
  return { ofEntry, asked, total };
}

/** The files of a message that cannot be sent again: a fork shows them, its parent has them. */
export function filesLeftBehind(attachments: AttachmentInfo[]): string {
  const names = attachments.filter((a) => !a.attachmentId).map((a) => a.name);
  return names.length
    ? `Not sent again: ${names.join(", ")}, which only the conversation this one was forked from has. `
    : "";
}

export function laterTurns(count: number): string {
  return count === 1 ? "The turn after it is removed" : `The ${count} turns after it are removed`;
}

/** What became of one repository's files in a rewind that restores them. */
export interface RestoredRepository {
  repository: string;
  detail: string;
}

export type Rewound = { problem: string } | { problem: null; files: RestoredRepository[] };

async function readSession(sessionId: string): Promise<boolean> {
  const session = await fetch(`/v1/sessions/${sessionId}`)
    .then((r) => (r.ok ? r.json() : null))
    .catch(() => null);
  if (session?.session_id !== sessionId) return false;
  if (useMissionStore.getState().session?.session_id === sessionId) {
    useMissionStore.getState().setSession(session);
  }
  return true;
}

/** Remove every turn after `keep` and show what is left, without reloading the page. `shown` is
 * the number of turns the person decided on: a conversation that has others by now is refused. */
export async function rewindSession(
  sessionId: string,
  keep: number,
  options: { shown?: number; restoreFiles?: boolean } = {},
): Promise<Rewound> {
  const res = await fetch(`/v1/sessions/${sessionId}/rewind`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      target_turn: keep,
      ...(options.shown ? { expected_turns: options.shown } : {}),
      ...(options.restoreFiles ? { restore_files: true } : {}),
    }),
  }).catch(() => null);
  if (!res?.ok) {
    const detail = res ? ((await res.json().catch(() => ({}))) as { detail?: unknown }).detail : null;
    return { problem: typeof detail === "string" ? detail : "The conversation could not be rewound." };
  }
  const { files } = (await res.json().catch(() => ({}))) as { files?: RestoredRepository[] };
  if (!(await readSession(sessionId))) {
    // The turns are gone whether or not the session could be read again: stop showing them.
    const { flightLog, historyUserTurnsBefore, session } = useMissionStore.getState();
    if (session?.session_id === sessionId) {
      const { ofEntry } = numberTurns(flightLog, historyUserTurnsBefore);
      useMissionStore.setState({ flightLog: flightLog.filter((e) => (ofEntry.get(e.id) ?? 0) <= keep) });
    }
  }
  return { problem: null, files: files ?? [] };
}
