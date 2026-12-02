/** "just now", "5 min ago", "3 h ago", "2 d ago": how long ago `timeMs` (epoch milliseconds) was. */
export function timeAgo(timeMs: number, now: number = Date.now()): string {
  const minutes = Math.max(0, Math.round((now - timeMs) / 60_000));
  if (minutes < 1) return "just now";
  if (minutes < 60) return `${minutes} min ago`;
  if (minutes < 60 * 24) return `${Math.round(minutes / 60)} h ago`;
  return `${Math.round(minutes / (60 * 24))} d ago`;
}
