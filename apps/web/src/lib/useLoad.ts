import { useCallback, useEffect, useRef, useState } from "react";
import { detailOf } from "./responseDetail";

export const UNREACHABLE = "The server could not be reached.";

/** The body of a GET; else an `Error` that says why, in words for the person. */
export async function getJson<T>(url: string): Promise<T> {
  const res = await fetch(url).catch(() => null);
  if (!res) throw new Error(UNREACHABLE);
  if (!res.ok) throw new Error(await detailOf(res, `The server answered ${res.status}.`));
  return (await res.json()) as T;
}

/**
 * What a page reads from the server, in its four states: loading (`data` and `error` null), error,
 * empty and data. A failure is never an empty list: what was already read stays, with the reason.
 * `load` must be stable (`useCallback`); `reload` reads again (Retry, after a change).
 */
export function useLoad<T>(load: () => Promise<T>) {
  const [state, setState] = useState<{ data: T | null; error: string | null }>({ data: null, error: null });
  const latest = useRef(0);
  const reload = useCallback(async () => {
    const asked = ++latest.current;
    try {
      const data = await load();
      if (asked === latest.current) setState({ data, error: null });
    } catch (err) {
      const error = err instanceof Error ? err.message : UNREACHABLE;
      if (asked === latest.current) setState((known) => ({ data: known.data, error }));
    }
  }, [load]);
  useEffect(() => {
    void reload();
    return () => {
      latest.current += 1;
    };
  }, [reload]);
  /** For a change shown before the server confirms it. */
  const setData = useCallback((change: (data: T) => T) => {
    setState((known) => (known.data === null ? known : { ...known, data: change(known.data) }));
  }, []);
  return { ...state, loading: state.data === null && state.error === null, reload, setData };
}
