import type { SessionData } from "../types/mission";
import type { SessionUpdate } from "./session-update";
import { useMissionStore } from "./store";
import { claimAnnouncement, openInSomeTab } from "./tab-presence";
import { type Attention, chime, loadPreferences, notify } from "./turn-attention";

interface Standing {
  processing: boolean;
  awaiting: string;
  outcome: string;
}

const NOTHING: Standing = { processing: false, awaiting: "", outcome: "" };

function standingOf(session: SessionData): Standing {
  const metadata = session.metadata ?? {};
  return {
    processing: Boolean(session.is_processing),
    awaiting: String(metadata.awaiting_input ?? ""),
    outcome: String(metadata.last_turn_status ?? ""),
  };
}

function after(before: Standing, update: SessionUpdate): Standing {
  return {
    processing: update.is_processing ?? before.processing,
    awaiting: update.awaiting_input ?? before.awaiting,
    outcome: update.last_turn_status ?? before.outcome,
  };
}

function raised(before: Standing, now: Standing): Attention {
  if (now.awaiting && now.awaiting !== before.awaiting) return "needs-you";
  // A turn that ends to wait for something (CI, a timer) is not done.
  const done = before.processing && !now.processing && !now.awaiting && now.outcome !== "waiting";
  return done ? "done" : null;
}

async function sessionOf(sessionId: string): Promise<SessionData | undefined> {
  const listed = useMissionStore.getState().sessions.find((s) => s.session_id === sessionId);
  if (listed) return listed;
  // Not in the list shown (another view, a further page): read it to know whose it is.
  const res = await fetch(`/v1/sessions/${sessionId}?tail=1`).catch(() => null);
  return res?.ok ? ((await res.json()) as SessionData) : undefined;
}

async function announce(attention: Exclude<Attention, null>, sessionId: string, userId: string): Promise<void> {
  const preferences = await loadPreferences();
  if (!preferences.turn_notifications && !preferences.notification_sound) return;
  const session = await sessionOf(sessionId);
  // Others' conversations are theirs to watch, and a mission's run ending is the mission's report.
  // No sign-in of one's own (a development install without accounts): everything listed is theirs.
  if (!session || (userId && session.tenant_user_id !== userId)) return;
  if (attention === "done" && session.metadata?.mission_id) return;
  // The tab that has it open tells its person itself; of the others, one speaks.
  if ((await openInSomeTab(sessionId)) || !(await claimAnnouncement(`${attention}:${sessionId}`))) return;
  if (preferences.turn_notifications) notify(attention, sessionId, session.title);
  if (preferences.notification_sound) chime();
}

/**
 * Tells the person when one of their conversations starts to need them or finishes, whichever one
 * is on screen. One a tab has open, looked at or hidden, is that tab's `useTurnAttention`'s. What
 * a conversation already was when first seen is not news.
 */
export function watchAttention(userId: string): { heard: (sessionId: string, update: SessionUpdate) => void; stop: () => void } {
  const seen = new Map<string, Standing>();
  const observe = (sessionId: string, now: Standing, before: Standing) => {
    seen.set(sessionId, now);
    const attention = raised(before, now);
    if (!attention || useMissionStore.getState().session?.session_id === sessionId) return;
    void announce(attention, sessionId, userId);
  };
  // What a re-read of the list learns (the live connection was down) is observed as well.
  const stop = useMissionStore.subscribe((state, previous) => {
    if (state.sessions === previous.sessions) return;
    for (const session of state.sessions) {
      const now = standingOf(session);
      observe(session.session_id, now, seen.get(session.session_id) ?? now);
    }
  });
  return {
    heard: (sessionId, update) => {
      const before = seen.get(sessionId) ?? NOTHING;
      observe(sessionId, after(before, update), before);
    },
    stop,
  };
}
