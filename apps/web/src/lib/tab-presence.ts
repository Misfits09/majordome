/**
 * What the browser's tabs of the cockpit know of each other, through Web Locks, so that several
 * open tabs tell the person once. Without them (plain HTTP on a remote host) each speaks for itself.
 */

const shown = (sessionId: string) => `majordome:shown:${sessionId}`;

/** Says that this tab has the conversation open, until the returned function is called. */
export function showConversation(sessionId: string): () => void {
  let release = () => {};
  const held = new Promise<void>((resolve) => {
    release = resolve;
  });
  void navigator.locks?.request(shown(sessionId), { mode: "shared" }, () => held);
  return release;
}

export async function openInSomeTab(sessionId: string): Promise<boolean> {
  const locks = await navigator.locks?.query();
  return Boolean(locks?.held?.some((lock) => lock.name === shown(sessionId)));
}

// Every tab hears of an event within this time of the others.
const CLAIMED_FOR_MS = 3000;

/** True for one tab only among those that ask about the same news at about the same time. */
export function claimAnnouncement(news: string): Promise<boolean> {
  if (!navigator.locks) return Promise.resolve(true);
  return new Promise((answer) => {
    void navigator.locks.request(`majordome:told:${news}`, { ifAvailable: true }, async (lock) => {
      answer(lock !== null);
      if (lock) await new Promise((resolve) => setTimeout(resolve, CLAIMED_FOR_MS));
    });
  });
}
