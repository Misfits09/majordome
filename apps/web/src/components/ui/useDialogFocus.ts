"use client";

import { useEffect, useRef, type RefObject } from "react";
import { isComposing } from "../../lib/composing";

const FOCUSABLE =
  'a[href], button:not(:disabled), input:not(:disabled):not([type="hidden"]), select:not(:disabled), textarea:not(:disabled), summary, iframe, [tabindex]:not([tabindex="-1"])';

/**
 * The keyboard behaviour of a dialog while `open`: focus moves into it (to `first` when given),
 * Tab stays inside, Escape closes it, and focus goes back to where it was afterwards. A dialog
 * opened on top of it (a confirmation) keeps its own keys.
 */
export function useDialogFocus(
  panel: RefObject<HTMLElement | null>,
  open: boolean,
  onClose: () => void,
  first?: RefObject<HTMLElement | null>
): void {
  // Read when the key is pressed: a new closure on each render must not move the focus again.
  const close = useRef(onClose);
  close.current = onClose;

  useEffect(() => {
    const dialog = panel.current;
    if (!open || !dialog) return;
    const before = document.activeElement as HTMLElement | null;
    if (first?.current) first.current.focus();
    else if (!dialog.contains(document.activeElement)) dialog.focus();

    const onKey = (event: KeyboardEvent) => {
      const at = document.activeElement;
      if (isComposing(event) || (at && at !== document.body && !dialog.contains(at))) return;
      if (event.key === "Escape") return close.current();
      if (event.key !== "Tab") return;
      const controls = [...dialog.querySelectorAll<HTMLElement>(FOCUSABLE)].filter((el) => el.getClientRects().length > 0);
      const index = controls.indexOf(at as HTMLElement);
      const leaving = index === -1 || index === (event.shiftKey ? 0 : controls.length - 1);
      if (!leaving) return;
      event.preventDefault();
      (controls[event.shiftKey ? controls.length - 1 : 0] ?? dialog).focus();
    };
    window.addEventListener("keydown", onKey);
    return () => {
      window.removeEventListener("keydown", onKey);
      before?.focus?.();
    };
  }, [panel, open, first]);
}
