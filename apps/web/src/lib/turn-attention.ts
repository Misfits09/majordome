"use client";

import { useCallback, useEffect, useRef } from "react";
import { useShallow } from "zustand/react/shallow";
import { useMissionStore } from "./store";
import { claimAnnouncement, showConversation } from "./tab-presence";

export type Attention = "needs-you" | "done" | null;

interface AttentionPreferences {
  turn_notifications: boolean;
  notification_sound: boolean;
}

/** The tab title for a conversation that needs its person ("(!) Needs you") or has finished ("✓ Done"). */
export function attentionTitle(attention: Attention, base: string): string {
  if (attention === "needs-you") return `(!) Needs you · ${base}`;
  if (attention === "done") return `✓ Done · ${base}`;
  return base;
}

export async function loadPreferences(): Promise<AttentionPreferences> {
  try {
    const res = await fetch("/v1/settings/user_preferences");
    if (!res.ok) throw new Error(String(res.status));
    const effective = ((await res.json()) as { effective?: Partial<AttentionPreferences> }).effective ?? {};
    return {
      turn_notifications: effective["turn_notifications"] === true,
      notification_sound: effective["notification_sound"] === true,
    };
  } catch {
    return { turn_notifications: false, notification_sound: false };
  }
}

/** A short two-note chime, synthesised: no audio file to ship or fetch. */
export function chime(): void {
  try {
    const context = new AudioContext();
    const start = context.currentTime;
    [880, 1320].forEach((frequency, index) => {
      const oscillator = context.createOscillator();
      const gain = context.createGain();
      oscillator.frequency.value = frequency;
      gain.gain.setValueAtTime(0.0001, start + index * 0.12);
      gain.gain.exponentialRampToValueAtTime(0.15, start + index * 0.12 + 0.02);
      gain.gain.exponentialRampToValueAtTime(0.0001, start + index * 0.12 + 0.25);
      oscillator.connect(gain).connect(context.destination);
      oscillator.start(start + index * 0.12);
      oscillator.stop(start + index * 0.12 + 0.3);
    });
    setTimeout(() => void context.close(), 1000);
  } catch {
    // Audio is a courtesy: a browser that refuses it (no user gesture yet) loses nothing else.
  }
}

/** One notification per conversation: a later one, or another tab's, replaces it. */
export function notify(
  attention: Exclude<Attention, null>,
  sessionId: string,
  conversation = ""
): void {
  if (typeof Notification === "undefined" || Notification.permission !== "granted") return;
  const what = attention === "needs-you" ? "A turn is waiting for your approval or answer." : "The turn finished.";
  try {
    const shown = new Notification(attention === "needs-you" ? "Majordome needs you" : "Majordome is done", {
      body: conversation ? `${conversation.slice(0, 80)}: ${what}` : what,
      tag: `majordome:${sessionId}`,
    });
    shown.onclick = () => {
      window.focus();
      if (window.location.pathname !== `/chat/${sessionId}`) window.location.assign(`/chat/${sessionId}`);
    };
  } catch {
    // Some browsers only allow notifications from a service worker; the title still says it.
  }
}

/**
 * Tells the person when the open conversation needs them or has finished while they look
 * elsewhere: the tab title says so until they come back, and with their preferences on, a
 * browser notification and a chime do too.
 */
export function useTurnAttention(baseTitle: string): void {
  const { openId, isExecuting, waiting } = useMissionStore(
    useShallow((state) => ({
      openId: state.session?.session_id,
      isExecuting: state.isExecuting,
      waiting: state.approvals.length + state.decisions.length > state.answeredGates.length,
    }))
  );
  const preferences = useRef<AttentionPreferences | null>(null);
  const attention = useRef<Attention>(null);
  const wasExecuting = useRef(isExecuting);
  // Raised before the preferences arrived: told once they do, if it still holds.
  const unannounced = useRef<Attention>(null);

  const announce = useCallback(
    (next: Exclude<Attention, null>) => {
      const loaded = preferences.current;
      if (!loaded) {
        unannounced.current = next;
        return;
      }
      const sessionId = useMissionStore.getState().session?.session_id ?? "";
      // The same conversation may be open in several hidden tabs.
      void claimAnnouncement(`${next}:${sessionId}`).then((mine) => {
        if (!mine) return;
        if (loaded.turn_notifications) notify(next, sessionId);
        if (loaded.notification_sound) chime();
      });
    },
    []
  );

  useEffect(() => (openId ? showConversation(openId) : undefined), [openId]);

  useEffect(() => {
    void loadPreferences().then((loaded) => {
      preferences.current = loaded;
      const pending = unannounced.current;
      unannounced.current = null;
      if (pending && pending === attention.current && document.hidden) announce(pending);
    });
    // Read once per mount; a later change applies from the next conversation opened.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    const ended = wasExecuting.current && !isExecuting;
    wasExecuting.current = isExecuting;
    let next = attention.current;
    if (waiting) next = "needs-you";
    else if (ended && document.hidden) next = "done";
    else if (next === "needs-you" || isExecuting) next = null; // answered, or a new turn began
    const raised = next !== null && next !== attention.current && document.hidden;
    attention.current = next;
    document.title = attentionTitle(next, baseTitle);
    if (raised && next !== null) announce(next);
  }, [isExecuting, waiting, baseTitle, announce]);

  useEffect(() => {
    // Back on the tab: "done" has been seen; "needs you" stays until it is answered.
    const onVisible = () => {
      if (document.hidden || attention.current !== "done") return;
      attention.current = null;
      document.title = baseTitle;
    };
    document.addEventListener("visibilitychange", onVisible);
    return () => document.removeEventListener("visibilitychange", onVisible);
  }, [baseTitle]);
}
