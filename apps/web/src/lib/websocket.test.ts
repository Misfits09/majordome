import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";
import type { FlightLogEntry } from "../types/mission";
import { useMissionStore } from "./store";
import { readCursor } from "./session-cursor";
import { FakeSocket, LiveSession } from "./testing/live-session";
import { MissionWebSocket } from "./websocket";

let conversations = 0;
let page: MissionWebSocket;

/** Opens a conversation of its own, as a page does. */
function open(earlierEvents = 0): LiveSession {
  const server = new LiveSession(`session-${++conversations}`, earlierEvents);
  useMissionStore.setState({ session: null, flightLog: [], pendingSelfPrompts: [], isExecuting: false });
  page = new MissionWebSocket(server.id, "ws://test");
  page.connect();
  server.accept(socket());
  return server;
}

const socket = () => FakeSocket.opened.at(-1)!;

/** The conversation as it reads: what was thought, said and done, in order, however it is split. */
function transcript(log: FlightLogEntry[] = useMissionStore.getState().flightLog): string[] {
  const lines: [kind: string, text: string][] = [];
  const add = (kind: string, text?: string) => {
    if (!text) return;
    const last = lines.at(-1);
    if (last?.[0] === kind && kind !== "tool") last[1] += text;
    else lines.push([kind, text]);
  };
  for (const { role, content, reasoning, toolCall } of log) {
    add("thought", reasoning);
    if (toolCall) add("tool", `${toolCall.id} ${toolCall.status} ${toolCall.result}`);
    else add(role === "USER" ? "asked" : "said", content);
  }
  return lines.map(([kind, text]) => `${kind}: ${text}`);
}

const TURN: [type: string, payload: Record<string, unknown>][] = [
  ["status_changed", { status: "running", model: "m" }],
  ["user_message", { content: "Fix the build", message_id: "asked-1", turn_index: 1 }],
  ["reasoning_token", { delta: "Let me " }],
  ["reasoning_token", { delta: "look." }],
  ["token", { delta: "I read " }],
  ["token", { delta: "the log." }],
  ["tool_started", { id: "call-1", name: "bash_exec", arguments: { command: "make" }, preface: "I read the log." }],
  ["log_chunk", { tool_call_id: "call-1", text: "compiling" }],
  ["tool_completed", { id: "call-1", name: "bash_exec", status: "success", result: "one error" }],
  ["reasoning_token", { delta: "A typo." }],
  ["tool_started", { id: "call-2", name: "file_edit", arguments: {} }],
  ["tool_completed", { id: "call-2", name: "file_edit", status: "error", result: "no such file" }],
  ["token", { delta: "It is " }],
  ["token", { delta: "fixed " }],
  ["token", { delta: "now." }],
  ["status_changed", { status: "completed", final: true }],
  ["session_updated", { title: "Fix the build" }],
];
const AS_READ = [
  "asked: Fix the build",
  "thought: Let me look.",
  "said: I read the log.",
  "tool: call-1 success one error",
  "thought: A typo.",
  "tool: call-2 error no such file",
  "said: It is fixed now.",
];

/** Small deterministic generator: a failing seed is the reproduction. */
function randomFrom(seed: number): () => number {
  let state = seed + 1;
  return () => {
    state = (Math.imul(state, 1_103_515_245) + 12_345) >>> 0;
    return ((state >>> 8) & 0xffff) / 0x10000;
  };
}

beforeEach(() => {
  vi.useFakeTimers();
  vi.stubGlobal("WebSocket", FakeSocket);
  vi.stubGlobal("fetch", vi.fn(async () => new Response("[]")));
  FakeSocket.opened = [];
});

afterEach(() => {
  page.disconnect();
  vi.useRealTimers();
});

describe("a conversation followed over a bad connection", () => {
  test.each([0, 40])("reads the same whatever is lost, repeated, late or cut off (after %i events)", (earlier) => {
    for (let seed = 0; seed < 400; seed++) {
      const random = randomFrom(seed);
      const server = open(earlier);
      const late: object[] = [];
      for (const [index, [type, payload]] of TURN.entries()) {
        const event = server.publish(type, payload);
        const luck = random();
        // The last one arrives: nothing after it could show that it is missing.
        const isLast = index === TURN.length - 1;
        if (luck < 0.15 && !isLast) late.push(event);
        else if (luck >= 0.3 || isLast) socket().receive(event);
        if (luck > 0.85) socket().receive(event);
        if (late.length && random() < 0.4) socket().receive(late.splice(Math.floor(random() * late.length), 1)[0]);
        if (random() < 0.2) vi.advanceTimersByTime(20);
        if (random() < 0.08) {
          socket().drop();
          vi.advanceTimersByTime(2_000);
          server.accept(socket());
        }
      }
      for (const event of late) socket().receive(event);
      vi.advanceTimersByTime(20);

      expect(transcript(), `seed ${seed}`).toEqual(AS_READ);
      expect(useMissionStore.getState().isExecuting, `seed ${seed}`).toBe(false);
      expect(readCursor(server.id), `seed ${seed}`).toBe(earlier + TURN.length);
      page.disconnect();
    }
  });
});

const running = (server: LiveSession) => {
  for (const [type, payload] of TURN.slice(0, 6)) socket().receive(server.publish(type, payload));
};
const sentTurns = () => FakeSocket.opened.flatMap((one) => one.sent.filter((frame) => frame.type === "turn"));

describe("a missing event nobody can send again", () => {
  test("starts again from a snapshot, and follows the turn from there", () => {
    const server = open(3);
    running(server);
    server.publish(...TURN[6]);
    server.forgottenThrough = 10;
    const connections = FakeSocket.opened.length;
    socket().receive(server.publish(...TURN[7]));

    expect(FakeSocket.opened.length).toBe(connections + 1);
    server.accept(socket());
    for (const [type, payload] of TURN.slice(8)) socket().receive(server.publish(type, payload));
    // The call that ran meanwhile shows as it ends; what led to it is back once the turn is recorded.
    expect(transcript()).toEqual(AS_READ.filter((line) => !/look|log/.test(line)));
    socket().drop();
    vi.advanceTimersByTime(2_000);
    server.accept(socket());
    expect(transcript()).toEqual(AS_READ);
  });

  test("a server that restarted counts from the start, and its events still show", () => {
    const before = open(500);
    running(before);
    socket().drop();
    vi.advanceTimersByTime(2_000);
    const restarted = new LiveSession(before.id);
    restarted.accept(socket());
    for (const [type, payload] of TURN) socket().receive(restarted.publish(type, payload));

    expect(transcript()).toEqual(AS_READ);
    expect(readCursor(before.id)).toBe(TURN.length);
  });
});

describe("what a person sends over a connection that dies", () => {
  test("a message is sent again with its own id until it is seen to have arrived, and shows once", async () => {
    const server = open(2);
    const id = "sent-1";
    useMissionStore.getState().appendOwnUserMessage({ messageId: id, content: "Ship it" });
    await page.sendTurn("Ship it", undefined, id);
    socket().drop();
    vi.advanceTimersByTime(2_000);
    server.accept(socket());
    await vi.advanceTimersByTimeAsync(0);
    expect(sentTurns().map((frame) => frame.message_id)).toEqual([id, id]);

    // The second one arrived, and the connection died before the server could say so.
    server.publish("status_changed", { status: "running" });
    server.publish("user_message", { content: "Ship it", message_id: id, turn_index: 1 });
    socket().drop();
    vi.advanceTimersByTime(2_000);
    server.accept(socket());
    await vi.advanceTimersByTimeAsync(0);
    expect(sentTurns()).toHaveLength(2);
    expect(transcript()).toEqual(["asked: Ship it"]);
  });

  test("an answer the server refused asks again, and one given elsewhere does not", () => {
    const server = open(2);
    const approval = { action_id: "gate-1", command_or_path: "git push" };
    socket().receive(server.publish("status_changed", { status: "running" }));
    socket().receive(server.publish("approval_required", approval));
    page.submitApproval("gate-1", true);
    expect(useMissionStore.getState().answeredGates).toEqual(["gate-1"]);
    socket().receive({ type: "error", code: "approval_unanswered", action_id: "gate-1", retry: true, detail: "Busy" });
    expect(useMissionStore.getState().answeredGates).toEqual([]);
    expect(useMissionStore.getState().approvals.map((gate) => gate.action_id)).toEqual(["gate-1"]);

    socket().drop();
    vi.advanceTimersByTime(2_000);
    server.accept(socket());
    expect(useMissionStore.getState().approvals).toEqual([]);
  });

  test("a long outage never makes the page give up", () => {
    open(2);
    const before = FakeSocket.opened.length;
    for (let minute = 0; minute < 120; minute++) {
      if (socket().readyState !== FakeSocket.CLOSED) socket().drop();
      vi.advanceTimersByTime(60_000);
    }
    expect(FakeSocket.opened.length).toBeGreaterThan(before + 100);
    socket().readyState = FakeSocket.CLOSED;
    socket().drop(1008, "Access denied");
    const last = FakeSocket.opened.length;
    vi.advanceTimersByTime(600_000);
    expect(FakeSocket.opened.length).toBe(last);
  });
});
