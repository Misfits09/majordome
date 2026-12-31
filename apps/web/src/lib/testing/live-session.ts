import type { RunningTurnData, SessionData, TelemetryFrame } from "../../types/mission";

type Frame = Record<string, unknown>;

/** The browser's `WebSocket`, driven by a test: it keeps what the page sent. */
export class FakeSocket {
  static readonly CONNECTING = 0;
  static readonly OPEN = 1;
  static readonly CLOSED = 3;
  static opened: FakeSocket[] = [];

  readyState = FakeSocket.CONNECTING;
  readonly sent: Frame[] = [];
  onopen: (() => void) | null = null;
  onclose: ((event: { code: number; reason: string }) => void) | null = null;
  onerror: (() => void) | null = null;
  onmessage: ((event: { data: string }) => void) | null = null;
  /** What answers the page's frames. */
  onsent: ((frame: Frame) => void) | null = null;

  constructor(readonly url: string) {
    FakeSocket.opened.push(this);
  }

  send(data: string): void {
    const frame = JSON.parse(data) as Frame;
    this.sent.push(frame);
    this.onsent?.(frame);
  }

  close(): void {
    this.readyState = FakeSocket.CLOSED;
  }

  receive(frame: object): void {
    this.onmessage?.({ data: JSON.stringify(frame) });
  }

  /** The network goes away: neither end chose it. */
  drop(code = 1006, reason = ""): void {
    this.readyState = FakeSocket.CLOSED;
    this.onclose?.({ code, reason });
  }
}

/** What the server of one session does: numbers its events, and answers a connection as
 *  `session_socket.py` does, with a snapshot, a catch-up and a replay. */
export class LiveSession {
  readonly events: TelemetryFrame[] = [];
  readonly record: SessionData;
  /** Events it no longer holds: a replay from before them is not continuous. */
  forgottenThrough = 0;
  private turnStart: number | null = null;

  constructor(readonly id: string, private seq = 0) {
    this.record = { session_id: id, title: "Live", conversation_history: [] } as unknown as SessionData;
  }

  publish(event_type: string, payload: Frame = {}): TelemetryFrame {
    const event = { event_type, session_id: this.id, payload, seq: ++this.seq, timestamp_ms: 1_700_000_000_000 + this.seq };
    this.events.push(event as TelemetryFrame);
    const history = this.record.conversation_history!;
    if (event_type === "status_changed" && payload.status === "running") this.turnStart ??= this.seq - 1;
    if (event_type === "user_message") history.push({ role: "user", content: payload.content, message_id: payload.message_id } as never);
    if (payload.final === true) {
      const turn = this.runningTurn()!;
      history.push({ role: "assistant", content: turn.current_text, reasoning: turn.current_reasoning, tool_calls: turn.steps } as never);
      this.turnStart = null;
    }
    return event as TelemetryFrame;
  }

  /** The person reaches the server: what it says first, and its answers to `resume`. */
  accept(socket: FakeSocket): void {
    socket.onsent = (frame) => {
      if (frame.type !== "resume") return;
      const from = Number(frame.last_seq);
      const continuous = from >= this.forgottenThrough && from <= this.seq;
      const events = continuous ? this.events.filter((event) => event.seq! > from) : [];
      socket.receive({ type: "replay", session_id: this.id, continuous, last_seq: this.seq, events });
    };
    socket.readyState = FakeSocket.OPEN;
    socket.receive(this.snapshot());
    socket.onopen?.();
  }

  snapshot(): object {
    const from = this.turnStart ?? this.seq;
    const events = this.events.filter((event) => event.seq! > from);
    return {
      type: "sync",
      session_id: this.id,
      session: structuredClone(this.record),
      last_seq: this.seq,
      running_turn: this.runningTurn(),
      catch_up: events.length && from >= this.forgottenThrough ? { from_seq: from, record_seq: this.seq, events } : null,
    };
  }

  private runningTurn(): RunningTurnData | null {
    if (this.turnStart === null) return null;
    const turn = { turn_index: 1, started_at: 1_700_000_000, status: "running", seq: this.seq };
    const steps: RunningTurnData["steps"] = [];
    // A call takes what was thought and said before it when it starts; it is a step once it ends.
    const taken: Record<string, { reasoning: string; preface: string }> = {};
    let text = "";
    let reasoning = "";
    for (const { event_type, payload = {}, seq } of this.events.filter((event) => event.seq! > this.turnStart!)) {
      if (event_type === "token") text += payload.delta;
      if (event_type === "reasoning_token") reasoning += payload.delta;
      if (event_type === "tool_started") {
        taken[String(payload.id)] = { reasoning, preface: text };
        text = reasoning = "";
      }
      if (event_type === "tool_completed") steps.push({ ...(payload as RunningTurnData["steps"][number]), ...taken[String(payload.id)], seq });
    }
    return { ...turn, steps, current_text: text, current_reasoning: reasoning };
  }
}
