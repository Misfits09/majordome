import { test, expect, type Page, type WebSocketRoute } from "@playwright/test";
import { API_URL } from "./support/env";

interface Wire {
  socket: () => WebSocketRoute;
  sent: Array<Record<string, unknown>>;
  opened: () => number;
}

type Intercept = (message: string, forward: () => void) => void;

/** Opens a session with its live socket in the test's hands, in both directions. */
async function openSession(page: Page, title: string, toPage?: Intercept, toServer?: Intercept): Promise<Wire> {
  const sockets: WebSocketRoute[] = [];
  const sent: Array<Record<string, unknown>> = [];
  let delivered = 0;
  await page.routeWebSocket(/\/v1\/sessions\/[^/]+\/ws/, (ws) => {
    const server = ws.connectToServer();
    sockets.push(ws);
    server.onMessage((message) => {
      delivered++;
      const forward = () => ws.send(message);
      if (toPage) toPage(message.toString(), forward);
      else forward();
    });
    ws.onMessage((message) => {
      sent.push(JSON.parse(message.toString()));
      const forward = () => server.send(message);
      if (toServer) toServer(message.toString(), forward);
      else forward();
    });
  });
  const created = await page.request.post(`${API_URL}/v1/sessions`, { data: { title } });
  await page.goto(`/chat/${(await created.json()).session_id}`);
  await expect.poll(() => delivered, { message: "the session socket delivers its snapshot" }).toBeGreaterThan(0);
  return { socket: () => sockets[sockets.length - 1], sent, opened: () => sockets.length };
}

async function send(page: Page, text: string): Promise<void> {
  const composer = page.getByTestId("composer").locator("textarea");
  await composer.fill(text);
  await composer.press("Enter");
}

test("events lost on the way are asked for again, so the answer is whole", async ({ page }) => {
  let dropped = 0;
  const wire = await openSession(page, "Gap", (message, forward) => {
    // Lose one piece of the answer while it streams.
    if (dropped === 0 && JSON.parse(message).event_type === "token") dropped++;
    else forward();
  });
  const whole: string[] = [];
  await send(page, "hello");

  await expect.poll(() => wire.sent.filter((frame) => frame.type === "resume").length).toBeGreaterThan(0);
  expect(dropped).toBe(1);
  await expect
    .poll(async () => {
      const id = page.url().split("/chat/")[1];
      const record = await (await page.request.get(`${API_URL}/v1/sessions/${id}`)).json();
      const answer = record.conversation_history.find((m: { role: string }) => m.role === "assistant");
      whole[0] = answer?.content ?? "";
      return whole[0].length;
    })
    .toBeGreaterThan(0);
  await expect(page.getByText(whole[0].trim().split("\n")[0], { exact: false }).first()).toBeVisible();
});

test("a replay the server could not serve ends in a new connection, not a frozen page", async ({ page }) => {
  let dropped = false;
  let refused = false;
  let wire: Wire | null = null;
  wire = await openSession(
    page,
    "Failed replay",
    (message, forward) => {
      if (!dropped && JSON.parse(message).event_type === "token") dropped = true;
      else forward();
    },
    (message, forward) => {
      if (!refused && JSON.parse(message).type === "resume") {
        refused = true;
        wire?.socket().send(JSON.stringify({ type: "error", code: "not_handled", frame: "resume" }));
      } else forward();
    },
  );

  const connections = wire.opened();
  await send(page, "hello");

  await expect.poll(() => wire.opened()).toBeGreaterThan(connections);
  expect(refused).toBe(true);
  await send(page, "and after that");
  await expect(page.getByTestId("composer").locator("textarea")).toHaveValue("");
  await expect
    .poll(async () => {
      const id = page.url().split("/chat/")[1];
      const record = await (await page.request.get(`${API_URL}/v1/sessions/${id}`)).json();
      return record.conversation_history.filter((m: { role: string }) => m.role === "assistant").length;
    })
    .toBe(2);
  await expect(page.getByText("and after that").first()).toBeVisible();
});

test("a message the dying connection swallowed is sent again, and runs once", async ({ page }) => {
  let swallowed = false;
  let wire: Wire | null = null;
  wire = await openSession(page, "Resend", undefined, (message, forward) => {
    if (!swallowed && JSON.parse(message).type === "turn") {
      swallowed = true;
      void wire?.socket().close({ code: 1011, reason: "connection lost" });
    } else forward();
  });
  const sessionId = page.url().split("/chat/")[1];

  await send(page, "are you there");

  await expect.poll(() => wire.sent.filter((frame) => frame.type === "turn").length).toBe(2);
  await expect
    .poll(async () => {
      const record = await (await page.request.get(`${API_URL}/v1/sessions/${sessionId}`)).json();
      return record.conversation_history.map((m: { role: string }) => m.role).join(",");
    })
    .toBe("user,assistant");
});

const APPROVAL = {
  action_id: "ap_gone",
  action_type: "git_revert_hard",
  command_or_path: "Discard uncommitted work",
  risk_level: "critical",
};

test("an approval no turn could take is said so, and can be answered again when it is still open", async ({ page }) => {
  // The decision stays in the test, which answers as a server that could not place it.
  const wire = await openSession(page, "Refused", undefined, (message, forward) => {
    if (JSON.parse(message).type !== "approval") forward();
  });
  const refuse = (retry: boolean, detail: string) =>
    wire.socket().send(
      JSON.stringify({ type: "error", code: "approval_unanswered", action_id: APPROVAL.action_id, retry, detail }),
    );
  const card = page.getByTestId("approval-card");
  const approve = async () => {
    await card.getByTestId("approval-confirm").fill("approve");
    await page.getByTestId("approval-approve").click();
    await expect(card).toBeHidden();
  };
  await expect
    .poll(async () => {
      wire.socket().send(JSON.stringify({ event_type: "approval_required", payload: APPROVAL }));
      return card.count();
    })
    .toBeGreaterThan(0);
  await approve();

  refuse(true, "The turn did not take your answer yet. Try again.");

  await expect(page.getByText("The turn did not take your answer yet. Try again.")).toBeVisible();
  await approve();
  refuse(false, "This request has expired and nothing was run.");
  await expect(page.getByText("This request has expired and nothing was run.")).toBeVisible();
  await expect(card).toBeHidden();
});

test("an approval for a request the server no longer holds is refused out loud", async ({ page }) => {
  const wire = await openSession(page, "Expired");
  const card = page.getByTestId("approval-card");
  await expect
    .poll(async () => {
      wire.socket().send(JSON.stringify({ event_type: "approval_required", payload: APPROVAL }));
      return card.count();
    })
    .toBeGreaterThan(0);

  await page.getByTestId("approval-reject").click();

  await expect(page.getByText(/This request is no longer waiting for a decision/)).toBeVisible();
});
