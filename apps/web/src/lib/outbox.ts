import type { AttachmentInfo } from "../types/mission";

/** A message on its way: kept until the server says it has it. */
export interface HeldTurn {
  messageId: string;
  content: string;
  attachments: AttachmentInfo[];
  /** Sent while a turn ran: it waits above the composer, not in the conversation. */
  waits: boolean;
  /** What to send, on the socket or as the body of a request. */
  frame: Record<string, unknown>;
  /** When the person sent it (epoch milliseconds). */
  at: number;
  /** It left on a connection: only the server knows whether it arrived. */
  sent?: boolean;
  /** The person pressed Stop before the server confirmed it: it is not sent again. */
  stopped?: boolean;
}

/** An answer to an approval or a question, by the id of what it answers. */
interface HeldAnswer {
  frame: Record<string, unknown>;
  at: number;
}

interface Contents {
  turns: Record<string, HeldTurn>;
  answers: Record<string, HeldAnswer>;
}

const PREFIX = "majordome:outbox:";
/** Past this, what a person sent may no longer be what they want: it is theirs to send again. */
const STALE_MS = 10 * 60 * 1000;

const kept = new Map<string, Contents>();

function read(sessionId: string): Contents {
  try {
    const stored = JSON.parse(window.sessionStorage.getItem(PREFIX + sessionId) ?? "null") as Partial<Contents> | null;
    return { turns: stored?.turns ?? {}, answers: stored?.answers ?? {} };
  } catch {
    return { turns: {}, answers: {} };
  }
}

/**
 * What a person sent in one conversation and the server has not confirmed. A connection can die
 * between the send and the delivery without the page knowing, so it is sent again on the next one:
 * the server takes a message id, or an answer, once. It outlives the page's reload and the opening
 * of another conversation.
 */
export class Outbox {
  private readonly contents: Contents;

  constructor(private readonly sessionId: string) {
    this.contents = kept.get(sessionId) ?? read(sessionId);
    kept.set(sessionId, this.contents);
  }

  keepTurn(turn: HeldTurn): void {
    // A picture's preview can fill the browser's storage, and is not needed to send it.
    const attachments = turn.attachments.map((file) => ({ ...file, preview: null, file: undefined }));
    this.contents.turns[turn.messageId] = { ...turn, attachments };
    this.save();
  }

  keepAnswer(gateId: string, frame: Record<string, unknown>): void {
    this.contents.answers[gateId] = { frame, at: Date.now() };
    this.save();
  }

  turn(messageId: string): HeldTurn | undefined {
    return this.contents.turns[messageId];
  }

  turns(): HeldTurn[] {
    return Object.values(this.contents.turns);
  }

  answers(): [gateId: string, answer: HeldAnswer][] {
    return Object.entries(this.contents.answers);
  }

  static isStale(held: { at: number }): boolean {
    return Date.now() - held.at > STALE_MS;
  }

  /** The server has it, or it is not to be sent any more. */
  settle(id: string | undefined): void {
    if (!id || !(id in this.contents.turns || id in this.contents.answers)) return;
    delete this.contents.turns[id];
    delete this.contents.answers[id];
    this.save();
  }

  /** The turn that asked is stopped: nothing waits for these any more. */
  forgetAnswers(): void {
    this.contents.answers = {};
    this.save();
  }

  clear(): void {
    this.contents.turns = {};
    this.forgetAnswers();
  }

  private save(): void {
    try {
      const empty = this.turns().length === 0 && this.answers().length === 0;
      if (empty) window.sessionStorage.removeItem(PREFIX + this.sessionId);
      else window.sessionStorage.setItem(PREFIX + this.sessionId, JSON.stringify(this.contents));
    } catch {
      // Storage full or refused: what is held lives as long as the page.
    }
  }
}

/** Signing out: what one person left here is never sent as the next one. */
export function forgetOutboxes(): void {
  kept.clear();
  try {
    for (const key of Object.keys(window.sessionStorage)) {
      if (key.startsWith(PREFIX)) window.sessionStorage.removeItem(key);
    }
  } catch {
    // Nothing was stored.
  }
}
