import type { RunningTurnData, SyncFrame, TelemetryFrame } from "../types/mission";

/**
 * What a `sync` frame asks of the tab, beyond replacing the transcript with its snapshot.
 *
 * The snapshot is the session record, which does not yet hold the answer of a turn still
 * running (or one that ended while the record was being read). Replacing the transcript
 * therefore throws away anything this tab built from live events, so the cursor must go back
 * to the point the snapshot reflects and the events since must be folded in again - whatever
 * the tab had applied before. This matters when two connections share one cursor (a remount,
 * a reconnect): the second would otherwise skip events the first applied to a transcript that
 * no longer exists.
 */
export type SettledItem = { step: RunningTurnData["steps"][number] } | { event: TelemetryFrame };

export interface SyncPlan {
  /** Rewind the cursor to this sequence (0 clears it) before applying `events`. */
  rewindCursorTo: number | null;
  /** What the running turn did before the text it is writing now: its recorded steps and the
   * events between them (a delegation, a message of the person), in the order they happened. */
  settled: SettledItem[];
  /** Events to apply on top of that, ascending. */
  events: TelemetryFrame[];
  /** The sequence the stream continues from once `events` are applied. */
  continueFrom: number | null;
  /** In-flight turn steps and state, recovered on mid-turn connect or refresh. */
  runningTurn?: RunningTurnData | null;
  /**
   * Streamed text (`token`, `reasoning_token`) up to this sequence is already in `runningTurn`;
   * the same events replayed or still arriving live must not add it again. Null without a turn.
   */
  textCoveredThrough: number | null;
}

const STREAMED_TEXT = new Set(["token", "reasoning_token"]);

/**
 * How far the running turn's snapshot covers what was streamed: through its own `seq` (what it
 * streamed since its last step is in `current_reasoning` / `current_text`), else through its
 * latest step (a step's `seq` is the sequence right after its `tool_completed`, and the text
 * before it is that step's reasoning and preface).
 */
export function textCoveredThrough(runningTurn: RunningTurnData | null): number | null {
  if (!runningTurn) return null;
  if (typeof runningTurn.seq === "number") return runningTurn.seq;
  return Math.max(0, ...(runningTurn.steps ?? []).map((step) => step.seq ?? 0));
}

/** Whether a frame repeats text the running turn's snapshot already shows. */
export function isCoveredText(event: Pick<TelemetryFrame, "event_type" | "seq">, coveredThrough: number | null): boolean {
  return coveredThrough !== null && STREAMED_TEXT.has(event.event_type) && (event.seq ?? 0) <= coveredThrough;
}

/** What led to a call still running: it took its thought and its words from the turn's text as it
 *  started, and is no step before it ends, so the snapshot holds neither. */
function beforeCall(event: TelemetryFrame, thought: TelemetryFrame[]): SettledItem[] {
  if (event.event_type !== "tool_started" || event.payload?.subagent_id) return [];
  const said = event.payload?.preface;
  const words = typeof said === "string" && said ? [{ ...event, event_type: "token", payload: { delta: said } }] : [];
  return [...thought, ...words].map((item) => ({ event: item }));
}

/**
 * The catch-up, with each finished step in the place of the call it records, split where the
 * running turn's snapshot ends. The catch-up starts where the turn began, so without this every
 * finished step would render twice, and what happened between two steps after the answer. A step
 * whose call is no longer among the retained events is older than all of them. Completions stay:
 * applying one again is harmless and clears the call's live output.
 */
function inOrder(events: TelemetryFrame[], runningTurn: RunningTurnData | null): Pick<SyncPlan, "settled" | "events"> {
  if (!runningTurn) return { settled: [], events };
  const steps = runningTurn.steps ?? [];
  const covered = textCoveredThrough(runningTurn) ?? 0;
  const startedCall = (event: TelemetryFrame) =>
    event.event_type === "tool_started" ? steps.find((step) => step.id && step.id === event.payload?.id) : undefined;
  const placed = new Set(events.map(startedCall));
  const settled: SettledItem[] = steps.filter((step) => !placed.has(step)).map((step) => ({ step }));
  const later: TelemetryFrame[] = [];
  let thought: TelemetryFrame[] = [];
  for (const event of events) {
    const step = startedCall(event);
    if (step) settled.push({ step });
    else if ((event.seq ?? 0) > covered) later.push(event);
    else if (event.event_type === "reasoning_token") thought.push(event);
    else if (!isCoveredText(event, covered)) settled.push(...beforeCall(event, thought), { event });
    if (event.event_type === "tool_started" && !event.payload?.subagent_id) thought = [];
  }
  return { settled, events: later };
}

export function planSync(frame: SyncFrame): SyncPlan {
  const runningTurn = frame.running_turn ?? null;
  // The mode a plan was approved in is in the record, with any the person chose since.
  const recordSeq = frame.catch_up?.record_seq ?? Infinity;
  const isOlderChoice = (event: TelemetryFrame) => event.event_type === "plan_decided" && (event.seq ?? 0) <= recordSeq;
  const caughtUp = (frame.catch_up?.events ?? []).filter((event) => !isOlderChoice(event)).sort((a, b) => (a.seq ?? 0) - (b.seq ?? 0));
  return {
    rewindCursorTo: frame.catch_up ? frame.catch_up.from_seq : null,
    ...inOrder(caughtUp, runningTurn),
    // An idle session's snapshot is complete through `last_seq`: the record holds every answer
    // published before it. A resuming tab adopts that mark too, so the replay that follows
    // skips events the record already covers instead of appending them a second time.
    continueFrom: typeof frame.last_seq === "number" ? frame.last_seq : null,
    runningTurn,
    textCoveredThrough: textCoveredThrough(runningTurn),
  };
}
