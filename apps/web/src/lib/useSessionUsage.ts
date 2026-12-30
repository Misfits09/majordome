"use client";

import { useCallback, useEffect, useSyncExternalStore } from "react";
import type { SessionUsage } from "./session-usage";
import { useMissionStore } from "./store";

const POLL_MS = 8000;

/** One session's usage, read once for every component that shows it. */
class UsageFeed {
  usage: SessionUsage | null = null;
  private readonly watchers = new Set<() => void>();
  private readonly closed = new AbortController();
  private timer: ReturnType<typeof setInterval> | null = null;

  constructor(private readonly sessionId: string) {
    void this.load();
  }

  watch(watcher: () => void): void {
    this.watchers.add(watcher);
  }

  /** Whether nobody is left. */
  unwatch(watcher: () => void): boolean {
    this.watchers.delete(watcher);
    if (this.watchers.size > 0) return false;
    this.closed.abort();
    if (this.timer) clearInterval(this.timer);
    return true;
  }

  setRunning(running: boolean): void {
    if (running === (this.timer !== null)) return;
    if (running) {
      this.timer = setInterval(() => void this.load(), POLL_MS);
      return;
    }
    if (this.timer) clearInterval(this.timer);
    this.timer = null;
    void this.load();
  }

  private async load(): Promise<void> {
    try {
      const res = await fetch(`/v1/sessions/${this.sessionId}/usage`, { signal: this.closed.signal });
      if (!res.ok) return;
      const usage = (await res.json()) as SessionUsage;
      if (this.closed.signal.aborted) return;
      this.usage = usage;
      this.shareContext(usage);
      for (const watcher of this.watchers) watcher();
    } catch {
      // A missed read leaves the last figures: the next one corrects them.
    }
  }

  private shareContext({ active_context: context }: SessionUsage): void {
    if (!context || typeof context.tokens !== "number" || typeof context.limit !== "number") return;
    const store = useMissionStore.getState();
    // While a turn runs its own events say more precisely where the context stands.
    if (this.timer !== null && store.contextTokens != null) return;
    store.setContextUsage(context.tokens, context.limit, {
      modelLimit: context.model_limit,
      targetTokens: context.target_tokens,
      source: context.source,
      tier2Tokens: context.tier2_tokens,
      tier3Tokens: context.tier3_tokens,
    });
  }
}

const feeds = new Map<string, UsageFeed>();

/**
 * The session's tokens and cost. Read when the session opens, again every few seconds while a turn
 * runs (the ledger is written call by call, so the figure climbs live) and once more when the turn
 * ends, which is when the calls that title and summarise it have been made. The components that
 * show it share those reads.
 */
export function useSessionUsage(sessionId: string | undefined, running: boolean) {
  const subscribe = useCallback(
    (watcher: () => void) => {
      if (!sessionId) return () => {};
      const feed = feeds.get(sessionId) ?? new UsageFeed(sessionId);
      feeds.set(sessionId, feed);
      feed.watch(watcher);
      return () => {
        if (feed.unwatch(watcher)) feeds.delete(sessionId);
      };
    },
    [sessionId],
  );
  const usage = useSyncExternalStore(
    subscribe,
    () => (sessionId && feeds.get(sessionId)?.usage) || null,
    () => null,
  );

  useEffect(() => {
    if (sessionId) feeds.get(sessionId)?.setRunning(running);
  }, [sessionId, running]);

  return usage;
}
