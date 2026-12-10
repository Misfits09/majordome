import { useEffect, useState } from "react";

/** Short, butler-flavoured filler shown beside the step the agent is on. Purely decorative. */
export const LOADING_QUIPS: readonly string[] = [
  "Polishing the silver…",
  "Warming the plates…",
  "Straightening the bow tie…",
  "Consulting the pocket watch…",
  "Fetching the good tray…",
  "Ironing the newspaper…",
  "Laying out the cutlery, just so…",
  "Lifting the cloche, carefully…",
  "Checking the guest list twice…",
  "Dusting the bookshelves…",
  "Topping up the thruster…",
  "Folding the napkins into swans…",
  "Clearing a path through the pantry…",
  "Asking the cook nicely…",
  "Tuning the monocle…",
  "Very good, sir. One moment…",
  "Rehearsing the announcement…",
  "Checking the pantry for spare tests…",
  "Arranging the drawers alphabetically…",
  "Brushing crumbs off the keyboard…",
  "Winding the grandfather clock…",
  "Fluffing the cushions of the build…",
];

// Long enough to read, short enough to feel alive: a step often lasts only a few seconds.
const ROTATE_MS = 12000;

function shuffled(items: readonly string[]): string[] {
  const copy = [...items];
  for (let i = copy.length - 1; i > 0; i--) {
    const j = Math.floor(Math.random() * (i + 1));
    [copy[i], copy[j]] = [copy[j], copy[i]];
  }
  return copy;
}

/**
 * One quip at a time while `active`, each shown once before any repeats. The first render uses
 * the first entry so server and client markup agree; the shuffle happens after mounting.
 */
export function useLoadingQuip(active: boolean): string {
  const [order, setOrder] = useState<readonly string[]>(LOADING_QUIPS);
  const [index, setIndex] = useState(0);

  useEffect(() => {
    if (!active) return;
    setOrder(shuffled(LOADING_QUIPS));
    setIndex(0);
    const timer = setInterval(() => setIndex((i) => i + 1), ROTATE_MS);
    return () => clearInterval(timer);
  }, [active]);

  return order[index % order.length];
}
