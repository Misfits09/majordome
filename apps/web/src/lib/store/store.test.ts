import { beforeEach, describe, expect, test } from "vitest";
import type { SessionData } from "../../types/mission";
import { useMissionStore } from "./index";

const store = () => useMissionStore.getState();
const session = (id: string, conversation_history: object[] = []) =>
  ({ session_id: id, title: id, conversation_history }) as unknown as SessionData;
const asked = () => store().flightLog.filter((entry) => entry.role === "USER").map((entry) => entry.messageId);

let conversations = 0;
let id = "";
beforeEach(() => {
  id = `store-${++conversations}`;
  store().setSession(session(id));
});

describe("the messages of a conversation", () => {
  test("one sent here stays when the record was read before it arrived, and the same words sent twice are two", () => {
    for (const messageId of ["a", "b"]) store().appendOwnUserMessage({ messageId, content: "Again" });
    store().setSession(session(id, [{ role: "user", content: "Again", message_id: "a" }]));
    expect(asked()).toEqual(["a", "b"]);

    // Its echo adds nothing; another person's message with the same words is one more.
    store().ingestUserMessage({ messageId: "b", content: "Again", turn: 2 });
    store().ingestUserMessage({ messageId: "c", content: "Again", turn: 3 });
    expect(asked()).toEqual(["a", "b", "c"]);
  });

  test("an attempt that is retried takes its half answer back, and nothing that was recorded", () => {
    store().setSession(session(id, [{ role: "assistant", content: "The first answer" }]));
    store().discardPartialTokens();
    store().updateLastAgentLog("Half an ans");
    store().discardPartialTokens();
    store().updateLastAgentLog("The whole answer");
    expect(store().flightLog.map((entry) => entry.content)).toEqual(["The first answer", "The whole answer"]);
  });
});

test("another conversation shows nothing of the one before it, and reconnecting to the same one keeps its card", () => {
  store().openApproval({ action_id: "gate", action_type: "command", description: "rm", risk_level: "high" });
  store().addPendingMessage({ messageId: "queued", content: "Then test", delivery: "queue", attachments: [] });
  store().appendTerminalLog("secret output");
  store().setSession(session(id));
  expect(store().approvals).toHaveLength(1);
  expect(store().pendingMessages).toHaveLength(1);

  store().setSession(session(`${id}-other`));
  expect([store().approvals, store().pendingMessages, store().flightLog]).toEqual([[], [], []]);
  expect(store().terminalLogs).not.toContain("secret output");
});
