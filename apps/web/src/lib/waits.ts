import type { FlightLogEntry, WaitEntry } from "../types/mission";

// What the agent's own transcript says when a session is reloaded: the live events are gone,
// so the wait is known to have happened but not how it ended.
const RECORDED_WAIT = /^Waiting for (\w+) on (\S+?)\. Durable wait registered/;

/** The wait an entry stands for: its own record, or one read from a reloaded transcript line. */
export function waitOf(entry: FlightLogEntry): WaitEntry | null {
  if (entry.wait) return entry.wait;
  const match = entry.role === "SYSTEM" ? RECORDED_WAIT.exec(entry.content) : null;
  return match
    ? { waitId: entry.id, waitType: match[1], target: match[2], timeoutSeconds: null, status: "recorded" }
    : null;
}

/**
 * Where a wait that just started is already in the conversation: the stored transcript's line
 * for it, when the page opened as the turn paused and the turn's events followed. -1 when it
 * is not. An earlier turn's wait on the same thing is another wait.
 */
export function recordedWaitIndex(log: FlightLogEntry[], waitType: string, target: string): number {
  for (let index = log.length - 1; index >= 0 && log[index].role !== "USER"; index -= 1) {
    const wait = waitOf(log[index]);
    if (wait?.status === "recorded" && wait.waitType === waitType && wait.target === target) return index;
  }
  return -1;
}
