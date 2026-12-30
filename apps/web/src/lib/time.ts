/**
 * A moment as the cockpit writes it: the time alone today, with the date on any other day (and the
 * year in another year). The clock follows the browser's habits; the words stay English.
 */
export function formatMoment(ms: number, now: number = Date.now()): string {
  const moment = new Date(ms);
  const today = new Date(now);
  const time = moment.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  if (moment.toDateString() === today.toDateString()) return time;
  const year = moment.getFullYear() === today.getFullYear() ? undefined : "numeric";
  return `${moment.toLocaleDateString("en", { day: "numeric", month: "short", year })}, ${time}`;
}

/**
 * The time of a conversation entry, which keeps it as epoch milliseconds in text: it is written
 * when shown, so that yesterday's message gains its date without being read again.
 */
export function showMoment(timestamp: string): string {
  const ms = Number(timestamp);
  return timestamp && Number.isFinite(ms) ? formatMoment(ms) : timestamp;
}
