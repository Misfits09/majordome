import { useCallback, useEffect, useRef, useState } from "react";

/**
 * Fills a form with what the server holds, without ever replacing what the person has typed or
 * chosen meanwhile: an answer that arrives late is dropped once they have touched the form, or
 * saving would store the old value over their choice.
 *
 * Spread `guard` on an element around the form's controls, and disable them until `loaded`.
 */
export function useFormLoad<T>(fetchData: () => Promise<T | null>, apply: (data: T) => void) {
  const [loaded, setLoaded] = useState(false);
  const touched = useRef(false);
  const latest = useRef(0);
  const applyRef = useRef(apply);
  applyRef.current = apply;

  const run = useCallback(async () => {
    const turn = ++latest.current;
    const data = await fetchData().catch(() => null);
    if (turn !== latest.current || touched.current || data === null) return;
    applyRef.current(data);
    setLoaded(true);
  }, [fetchData]);

  useEffect(() => {
    touched.current = false;
    setLoaded(false);
    void run();
    return () => {
      latest.current += 1;
    };
  }, [run]);

  /** Reads the server again and shows what it has, after a save or a discard. */
  const reload = useCallback(() => {
    touched.current = false;
    return run();
  }, [run]);

  const guard = {
    onChange: () => {
      touched.current = true;
    },
  };
  return { loaded, reload, guard };
}
