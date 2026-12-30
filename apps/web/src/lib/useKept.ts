import { useCallback, useState } from "react";
import { KEPT_PREFIX } from "./browser-data";

function read<T>(key: string, initial: T): T {
  try {
    const raw = window.sessionStorage.getItem(KEPT_PREFIX + key);
    return raw === null ? initial : (JSON.parse(raw) as T);
  } catch {
    return initial;
  }
}

function forget(key: string): void {
  try {
    window.sessionStorage.removeItem(KEPT_PREFIX + key);
  } catch {
    // Storage is blocked: nothing was kept.
  }
}

/**
 * State for what a person typed and has not sent: it survives leaving the panel and a reload of
 * the tab. `key` names whose it is (a conversation); `initial` must be stable, and is not stored.
 */
export function useKept<T>(key: string, initial: T): [T, (next: T | ((previous: T) => T)) => void] {
  const [held, setHeld] = useState(() => ({ key, value: read(key, initial) }));
  const current = held.key === key ? held : { key, value: read(key, initial) };
  if (current !== held) setHeld(current);
  const set = useCallback(
    (next: T | ((previous: T) => T)) => {
      setHeld((known) => {
        const previous = known.key === key ? known.value : read(key, initial);
        const value = typeof next === "function" ? (next as (previous: T) => T)(previous) : next;
        try {
          if (value === initial || value === "") window.sessionStorage.removeItem(KEPT_PREFIX + key);
          else window.sessionStorage.setItem(KEPT_PREFIX + key, JSON.stringify(value));
        } catch {
          // Storage is blocked or full: it stays in memory until the panel is left. An older copy
          // must not come back in its place.
          forget(key);
        }
        return { key, value };
      });
    },
    [key, initial],
  );
  return [current.value, set];
}
