/**
 * What the browser keeps of one person's work: titles, unsent text, the conversation to reopen.
 * The next person at the same computer, or the same one in another organization, starts without it.
 */
import { forgetOutboxes } from "./outbox";

export const SESSIONS_CACHE_KEY = "majordome_sessions_cache_v1";
export const LAST_SESSION_KEY = "majordome_last_session_id";
export const SANDBOX_KEY = "majordome_selected_sandbox_id";
export const DRAFT_PREFIX = "majordome:draft:";
export const CURSOR_PREFIX = "majordome_ws_cursor:";
export const TERMINAL_PREFIX = "majordome-terminal:";
export const KEPT_PREFIX = "majordome:kept:";

/** Who the stored data belongs to. It outlives a sign-out: what another tab writes afterwards is theirs. */
const OWNER_KEY = "majordome_browser_owner";

function remove(storage: Storage, matches: (key: string) => boolean): void {
  for (const key of Object.keys(storage)) if (matches(key)) storage.removeItem(key);
}

/** Every caller then loads another page. */
export function forgetPersonalData(): void {
  drop();
  // Until that page replaces this one, a session update or a keystroke can still be stored.
  window.addEventListener("pagehide", drop, { once: true });
}

function drop(): void {
  forgetOutboxes();
  try {
    remove(window.localStorage, (key) => [SESSIONS_CACHE_KEY, LAST_SESSION_KEY, SANDBOX_KEY].includes(key) || key.startsWith(DRAFT_PREFIX));
    remove(window.sessionStorage, (key) => [CURSOR_PREFIX, TERMINAL_PREFIX, KEPT_PREFIX].some((prefix) => key.startsWith(prefix)));
  } catch {
    // Storage is blocked: nothing was kept.
  }
}

/**
 * Records who is signed in. True when the browser held another person's or organization's work,
 * which is then dropped: the page must be loaded again, it may have read it.
 */
export function claimBrowserData(orgId: string, userId: string): boolean {
  const owner = JSON.stringify([orgId, userId]);
  try {
    const previous = window.localStorage.getItem(OWNER_KEY);
    if (previous === owner) return false;
    window.localStorage.setItem(OWNER_KEY, owner);
    if (previous === null) {
      // Kept before owners were recorded, so possibly someone else's: drop what shows without opening anything.
      window.localStorage.removeItem(SESSIONS_CACHE_KEY);
      window.localStorage.removeItem(`${DRAFT_PREFIX}draft`);
      return false;
    }
  } catch {
    return false;
  }
  forgetPersonalData();
  return true;
}
