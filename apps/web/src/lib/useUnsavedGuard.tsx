"use client";

/**
 * One guard for work that would be lost: leaving the site asks, so does following a link to
 * another page, and a switch made in code asks through `askToLeave`.
 */
import React, { useCallback, useEffect } from "react";
import { useConfirm } from "../components/ui/ConfirmDialog";

type Ask = () => Promise<boolean>;

/** Those holding unsaved work; the last one asks, and leaving discards what all of them hold. */
const guards: Ask[] = [];
let following = false;

/** Before a switch made in code. True when nothing is unsaved or the person agrees to lose it. */
export function askToLeave(): Promise<boolean> {
  return guards.at(-1)?.() ?? Promise.resolve(true);
}

/** Whether going to `href` replaces this page: elsewhere on it (a fragment) keeps what it holds. */
export function leavesPage(href: string): boolean {
  const to = new URL(href, window.location.href);
  return to.pathname !== window.location.pathname || to.search !== window.location.search;
}

/** The page another link leads to, when a click would open it here in place of this one. */
function pageLeftFor(event: MouseEvent): HTMLAnchorElement | null {
  if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return null;
  const link = (event.target as Element | null)?.closest?.("a[href]") as HTMLAnchorElement | null;
  if (!link || link.hasAttribute("download") || (link.target && link.target !== "_self")) return null;
  const to = new URL(link.href, window.location.href);
  // Another site unloads this page, which the browser asks about itself.
  if (to.origin !== window.location.origin) return null;
  return leavesPage(to.href) ? link : null;
}

/** `links: false` for work that is kept (`useKept`): only closing the page would lose it. */
export function useUnsavedGuard(dirty: boolean, { links = true } = {}): { leave: () => Promise<boolean>; dialog: React.ReactNode } {
  const [confirm, dialog] = useConfirm();
  const ask = useCallback(
    () =>
      confirm({
        title: "Discard your unsaved changes?",
        message: "What you changed here has not been saved.",
        confirmLabel: "Discard",
        tone: "danger",
      }),
    [confirm],
  );

  useEffect(() => {
    if (!dirty) return;
    const warn = (event: BeforeUnloadEvent) => event.preventDefault();
    window.addEventListener("beforeunload", warn);
    if (!links) return () => window.removeEventListener("beforeunload", warn);
    guards.push(ask);
    const follow = (event: MouseEvent) => {
      const link = following || guards.at(-1) !== ask ? null : pageLeftFor(event);
      if (!link) return;
      // Before the router sees it.
      event.preventDefault();
      event.stopPropagation();
      const href = link.href;
      void ask().then((agreed) => {
        if (!agreed) return;
        following = true;
        if (link.isConnected) link.click();
        else window.location.assign(href);
        following = false;
      });
    };
    document.addEventListener("click", follow, true);
    return () => {
      guards.splice(guards.indexOf(ask), 1);
      window.removeEventListener("beforeunload", warn);
      document.removeEventListener("click", follow, true);
    };
  }, [dirty, ask, links]);

  const leave = useCallback(() => (dirty ? ask() : Promise.resolve(true)), [dirty, ask]);
  return { leave, dialog };
}
