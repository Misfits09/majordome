import { TERMINAL_PREFIX } from "./browser-data";

/**
 * The name a tab gives its shell in each session: the same name after a page reload brings the
 * same shell back. `sessionStorage` holds it only while the page is reloading, because
 * duplicating a tab copies that storage, and the copy would take over the first tab's shell.
 */
const names = new Map<string, string>();

function takeFromStorage(): void {
  for (const key of Object.keys(window.sessionStorage)) {
    if (!key.startsWith(TERMINAL_PREFIX)) continue;
    names.set(key.slice(TERMINAL_PREFIX.length), window.sessionStorage.getItem(key) ?? "");
    window.sessionStorage.removeItem(key);
  }
}

if (typeof window !== "undefined") {
  takeFromStorage();
  window.addEventListener("pagehide", () => {
    names.forEach((name, sessionId) => window.sessionStorage.setItem(TERMINAL_PREFIX + sessionId, name));
  });
  // Shown again from the back/forward cache, which does not run the module again.
  window.addEventListener("pageshow", takeFromStorage);
}

export function terminalId(sessionId: string): string {
  const existing = names.get(sessionId);
  if (existing) return existing;
  // Not `randomUUID`, which needs HTTPS.
  const bytes = window.crypto.getRandomValues(new Uint8Array(16));
  const created = Array.from(bytes, (byte) => byte.toString(16).padStart(2, "0")).join("");
  names.set(sessionId, created);
  return created;
}
