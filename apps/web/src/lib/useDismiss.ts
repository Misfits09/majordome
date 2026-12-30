"use client";

import { useEffect, useRef, type RefObject } from "react";
import { isComposing } from "./composing";

/**
 * Close a popover (menu, dropdown, tooltip) on a press outside `ref` or on Escape, while `open`.
 * Mousedown rather than click: a press that starts outside and ends inside still closes it, as
 * native menus do, and the trigger inside `ref` keeps toggling it itself. `dismiss` may be a new
 * closure on every render: the listeners read the latest one instead of re-subscribing.
 */
export function useDismiss(ref: RefObject<HTMLElement | null>, open: boolean, dismiss: () => void): void {
  const latest = useRef(dismiss);
  latest.current = dismiss;
  useEffect(() => {
    if (!open) return;
    const away = (event: MouseEvent) => {
      if (ref.current && !ref.current.contains(event.target as Node)) latest.current();
    };
    const escape = (event: KeyboardEvent) => {
      if (event.key === "Escape" && !isComposing(event)) latest.current();
    };
    document.addEventListener("mousedown", away);
    document.addEventListener("keydown", escape);
    return () => {
      document.removeEventListener("mousedown", away);
      document.removeEventListener("keydown", escape);
    };
  }, [ref, open]);
}
