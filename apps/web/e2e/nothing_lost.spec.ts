import { test, expect, type Page, type WebSocketRoute } from "@playwright/test";
import { API_URL } from "./support/env";
import { expectPartAccessible } from "./support/accessibility";
import { openConversation } from "./support/conversation";

type Frame = Record<string, unknown>;

interface Wire {
  /** The connections the page opened, oldest first. */
  sockets: WebSocketRoute[];
  sent: Frame[];
  emit: (eventType: string, payload: Frame) => void;
}

interface Rules {
  /** A frame of the server as the page gets it; null loses it. */
  toPage?: (frame: Frame, connection: number) => Frame | null;
  /** Whether a frame of the page reaches the server. */
  toServer?: (frame: Frame, connection: number) => boolean;
  /** Whether a connection can be opened at all. */
  opens?: () => boolean;
  /** Why the server turns a connection down, once it accepted it. */
  refuses?: () => string | null;
}

async function wireUp(page: Page, rules: Rules = {}): Promise<Wire> {
  const wire: Wire = {
    sockets: [],
    sent: [],
    emit: (event_type, payload) => wire.sockets[wire.sockets.length - 1].send(JSON.stringify({ event_type, payload })),
  };
  // Not this browser's first visit, when the shortcuts open over the cards.
  await page.addInitScript(() => localStorage.setItem("majordome.composerHintsSeen", "1"));
  await page.routeWebSocket(/\/v1\/sessions\/[^/]+\/ws/, (ws) => {
    const connection = wire.sockets.push(ws);
    if (rules.opens && !rules.opens()) return void ws.close({ code: 1011 });
    const reason = rules.refuses?.();
    if (reason) return void ws.close({ code: 1008, reason });
    const server = ws.connectToServer();
    server.onMessage((message) => {
      const frame = JSON.parse(message.toString()) as Frame;
      const passed = rules.toPage ? rules.toPage(frame, connection) : frame;
      if (passed) ws.send(JSON.stringify(passed));
    });
    ws.onMessage((message) => {
      const frame = JSON.parse(message.toString()) as Frame;
      wire.sent.push(frame);
      if (!rules.toServer || rules.toServer(frame, connection)) server.send(message);
    });
  });
  return wire;
}

/** Opens a conversation and waits for the connection it keeps (the page may open another first,
 * until it knows who is signed in). Returns how many it opened. */
async function openLive(page: Page, wire: Wire, sessionId: string): Promise<number> {
  await openConversation(page, sessionId);
  await page.waitForLoadState("networkidle");
  return wire.sockets.length;
}

async function newSession(page: Page, title: string): Promise<string> {
  const created = await page.request.post(`${API_URL}/v1/sessions`, { data: { title } });
  return (await created.json()).session_id;
}

async function send(page: Page, text: string): Promise<void> {
  await page.getByTestId("instruction-input").fill(text);
  await page.getByTestId("instruction-input").press("Enter");
}

interface Message {
  role: string;
  content: string;
}

async function history(page: Page, sessionId: string): Promise<Message[]> {
  return (await (await page.request.get(`${API_URL}/v1/sessions/${sessionId}`)).json()).conversation_history;
}

/** The message ran once: one entry on screen and in the record, with one answer, after a reload too. */
async function expectAskedOnce(page: Page, sessionId: string, text: string): Promise<void> {
  await expect.poll(async () => (await history(page, sessionId)).map((m) => m.role).join()).toBe("user,assistant");
  const shown = page.getByTestId("user-message").filter({ hasText: text });
  await expect(shown).toHaveCount(1);
  await page.reload();
  await expect(shown).toHaveCount(1);
  expect((await history(page, sessionId)).filter((m) => m.content === text)).toHaveLength(1);
}

const syncWith = (more: Frame) => (frame: Frame) => (frame.type === "sync" ? { ...frame, ...more } : frame);

test("a message sent on a connection that died without saying so arrives, once", async ({ page }) => {
  // The laptop slept: the first connection still looks open, and carries nothing either way.
  let dead = 0;
  const wire = await wireUp(page, {
    toPage: (frame, connection) => (connection <= dead ? null : frame),
    toServer: (_frame, connection) => connection > dead,
  });
  const id = await newSession(page, "Silent");
  dead = await openLive(page, wire, id);

  await send(page, "are you still there");
  await expect(page.getByTestId("user-message")).toHaveCount(1);

  await expect.poll(() => wire.sockets.length, { timeout: 20_000 }).toBeGreaterThan(dead);
  await expectAskedOnce(page, id, "are you still there");
});

test("a message whose page was reloaded before the server had it arrives, once", async ({ page }) => {
  let reloaded = false;
  const wire = await wireUp(page, { toServer: (frame) => reloaded || frame.type !== "turn" });
  const id = await newSession(page, "Reloaded");
  await openLive(page, wire, id);

  await send(page, "keep this one");
  await expect.poll(() => wire.sent.filter((f) => f.type === "turn").length).toBe(1);
  reloaded = true;
  await page.reload();

  await expect(page.getByTestId("user-message").filter({ hasText: "keep this one" })).toHaveCount(1);
  await expectAskedOnce(page, id, "keep this one");
});

test("a message that arrived but was never confirmed does not run a second time", async ({ page }) => {
  // The page hears nothing of it: neither the acknowledgement, nor the message, nor the answer.
  let deaf = true;
  const wire = await wireUp(page, { toPage: (frame) => (deaf && frame.type !== "sync" ? null : frame) });
  const id = await newSession(page, "Unconfirmed");
  await openLive(page, wire, id);

  await send(page, "only once please");
  await expect.poll(async () => (await history(page, id)).length).toBe(2);
  deaf = false;
  await page.reload();

  await expectAskedOnce(page, id, "only once please");
  await expect(page.getByTestId("ignite-button")).toBeVisible();
});

test("without a live connection a refused message comes back with its reason, and goes out as a request", async ({ page }) => {
  let blocked = true;
  await wireUp(page, { opens: () => !blocked });
  const id = await newSession(page, "Refused");
  const input = page.getByTestId("instruction-input");
  let refuse = true;
  await page.route(/\/v1\/sessions\/[^/]+\/turns$/, (route) =>
    refuse ? route.fulfill({ status: 429, json: { detail: "Spend limit reached" } }) : route.continue(),
  );
  await page.goto(`/chat/${id}`);
  await expect(input).toBeEditable();
  await page.getByTestId("composer").locator('input[type="file"]').setInputFiles({ name: "notes.txt", mimeType: "text/plain", buffer: Buffer.from("n") });
  await expect(page.getByTestId("attachment-chip")).toHaveAttribute("data-status", "ready");

  await send(page, "read my notes");
  await expect(page.getByRole("alert").filter({ hasText: "Your message was not sent" })).toContainText("Spend limit reached");
  await expect(input).toHaveValue("read my notes");
  await expect(page.getByTestId("attachment-chip")).toHaveCount(1);
  await expect(page.getByTestId("user-message")).toHaveCount(0);

  refuse = false;
  await input.press("Enter");
  await expect.poll(async () => (await history(page, id)).map((m) => m.role).join()).toBe("user,assistant");
  blocked = false;
  await expectAskedOnce(page, id, "read my notes");
});

test("Stop without a connection gives back what would have started, and still sends what was queued", async ({ page }) => {
  let blocked = false;
  const wire = await wireUp(page, { opens: () => !blocked });
  const id = await newSession(page, "Stopped offline");
  const open = await openLive(page, wire, id);
  await page.route(/\/v1\/sessions\/[^/]+\/turns$/, (route) => (blocked ? route.abort() : route.continue()));
  blocked = true;
  await wire.sockets[open - 1].close({ code: 1011 });
  await expect(page.getByTestId("connection-banner")).toBeVisible();

  const input = page.getByTestId("instruction-input");
  await send(page, "start with this");
  await expect(page.getByTestId("user-message")).toHaveCount(1);
  await input.fill("then do that");
  await input.press("Alt+Enter");
  await expect(page.getByTestId("pending-message-queue")).toContainText("then do that");
  await page.getByTestId("stop-button").first().click();

  await expect(page.getByRole("alert").filter({ hasText: "Your message was not sent" })).toContainText("you stopped it first");
  await expect(input).toHaveValue("start with this");
  await expect(page.getByTestId("user-message")).toHaveCount(0);
  await expect(page.getByTestId("pending-message-queue")).toContainText("then do that");

  blocked = false;
  await page.reload();
  await expectAskedOnce(page, id, "then do that");
});

test("Stop on a connection that died gives the message back once the server shows it never came", async ({ page }) => {
  let dead = 0;
  const wire = await wireUp(page, {
    toPage: (frame, connection) => (connection <= dead ? null : frame),
    toServer: (_frame, connection) => connection > dead,
  });
  const id = await newSession(page, "Stopped silent");
  dead = await openLive(page, wire, id);

  await send(page, "never mind");
  await expect(page.getByTestId("user-message")).toHaveCount(1);
  await page.getByTestId("stop-button").first().click();

  await expect(page.getByTestId("instruction-input")).toHaveValue("never mind", { timeout: 20_000 });
  await expect(page.getByTestId("user-message")).toHaveCount(0);
  expect(wire.sent.filter((f) => f.type === "turn")).toHaveLength(1);
  expect(await history(page, id)).toEqual([]);
});

const approval = (id: string, what: string): Frame => ({
  action_id: id,
  action_type: "bash_exec",
  command_or_path: what,
  risk_level: "medium",
  policy_decision: "require_human",
});

test("every request that waits is shown, also after a reload, and leaves with its own answer", async ({ page }) => {
  const waiting = {
    pending_approvals: [approval("ap_1", "deploy api"), approval("ap_2", "deploy web")],
    pending_approval: approval("ap_2", "deploy web"),
    pending_decisions: [{ question_id: "q_1", question_text: "Which region?", options: ["EU", "US"] }],
  };
  const wire = await wireUp(page, {
    toPage: syncWith(waiting),
    toServer: (frame) => !["approval", "answer_question"].includes(String(frame.type)),
  });
  await openLive(page, wire, await newSession(page, "Gates"));
  const approvals = page.getByTestId("approval-card");
  const question = page.getByTestId("decision-card");
  await expect(approvals).toHaveCount(2);
  await expect(question).toHaveCount(1);
  await expectPartAccessible(page, '[data-testid="gate-dock"]');

  wire.emit("status_changed", { state: "paused_for_input", action_id: "ap_1" });
  await expect(page.getByText("paused_for_input")).toHaveCount(0);
  // A subagent beside them starts to think: the question stays.
  wire.emit("reasoning_token", { delta: "weighing it" });
  await expect(page.getByText("weighing it").first()).toBeAttached();
  await expect(question).toHaveCount(1);
  // One is answered in Slack.
  wire.emit("approval_decided", { action_id: "ap_2", approved: true });
  await expect(approvals).toHaveCount(1);
  await expect(approvals).toContainText("deploy api");

  await page.reload();
  await expect(approvals).toHaveCount(2);
  await approvals.filter({ hasText: "deploy web" }).getByTestId("approval-approve").click();
  await expect(approvals).toHaveCount(1);
  await expect(question).toHaveCount(1);
  expect(wire.sent.filter((f) => f.type === "approval")).toEqual([{ type: "approval", action_id: "ap_2", approved: true }]);

  // The answer never arrived: the next connection carries it again, and the card stays away.
  await page.reload();
  await expect.poll(() => wire.sent.filter((f) => f.type === "approval" && f.action_id === "ap_2").length).toBe(2);
  await expect(approvals).toHaveCount(1);
  await expect(approvals).toContainText("deploy api");
});

test("an answer given while disconnected goes out as a request, or its card stays", async ({ page }) => {
  let blocked = false;
  const wire = await wireUp(page, { opens: () => !blocked });
  const open = await openLive(page, wire, await newSession(page, "Disconnected"));
  wire.emit("approval_required", approval("ap_1", "deploy"));
  let answer: Frame | null = null;
  let reachable = false;
  await page.route(/\/approvals\/ap_1$/, (route) => {
    answer = route.request().postDataJSON() as Frame;
    return reachable ? route.fulfill({ json: { status: "submitted" } }) : route.abort();
  });
  blocked = true;
  await wire.sockets[open - 1].close({ code: 1011 });
  await expect(page.getByTestId("connection-banner")).toBeVisible();

  await page.getByTestId("approval-approve").click();
  await expect(page.getByText("your answer was not sent")).toBeVisible();
  await expect(page.getByTestId("approval-card")).toBeVisible();

  reachable = true;
  await page.getByTestId("approval-approve").click();
  await expect(page.getByTestId("approval-card")).toHaveCount(0);
  expect(answer).toMatchObject({ approved: true });
});

test("an answer of one's own is sent without an option nobody chose", async ({ page }) => {
  const wire = await wireUp(page, { toServer: (frame) => frame.type !== "answer_question" });
  await openLive(page, wire, await newSession(page, "Other"));
  const card = page.getByTestId("decision-card");
  const ask = (question_id: string, more: Frame = {}) =>
    wire.emit("decision_required", { question_id, question_text: "Delete it?", options: ["Yes", "No"], ...more });
  const answers = () => wire.sent.filter((f) => f.type === "answer_question").map((f) => [f.selected_options, f.custom_text]);

  ask("q1");
  await expect(card.getByTestId("decision-submit")).toBeDisabled();
  await card.getByTestId("decision-other").fill("do not do that");
  await card.getByTestId("decision-submit").click();

  // What the agent recommends is chosen in advance, until the person writes something else.
  ask("q2", { default_recommended_option: "Yes" });
  await expect(card.getByLabel("Yes")).toBeChecked();
  await card.getByTestId("decision-other").fill("wait");
  await card.getByTestId("decision-submit").click();

  // A choice made by hand goes with its details, unless they take it back.
  ask("q3");
  const details = async () => {
    await card.getByLabel("No").check();
    await card.getByTestId("decision-other").fill("keep the backups");
    await expect(card.getByTestId("decision-both")).toContainText("Sent with your choice, “No”");
  };
  await details();
  await expectPartAccessible(page, '[data-testid="gate-dock"]');
  // (Another layout, on a phone, starts the card again.)
  await details();
  await card.getByTestId("decision-submit").click();
  await expect.poll(answers).toEqual([[[], "do not do that"], [[], "wait"], [["No"], "keep the backups"]]);
});

test("someone who can only read is told so instead of writing for nothing", async ({ page }) => {
  let reason: string | null = "You can read this conversation, not write in it.";
  const wire = await wireUp(page, { toPage: (frame) => syncWith({ read_only: reason })(frame) });
  await page.goto(`/chat/${await newSession(page, "Read only")}`);
  const input = page.getByTestId("instruction-input");
  await expect(page.getByTestId("composer-read-only")).toHaveText("You can read this conversation, not write in it.");
  await expect(input).not.toBeEditable();
  await expect(input).toHaveAccessibleDescription("You can read this conversation, not write in it.");
  await expect(page.getByTestId("ignite-button")).toBeDisabled();
  await expectPartAccessible(page, '[data-testid="composer"]');

  // The run that nobody could write in has ended.
  reason = null;
  wire.emit("status_changed", { status: "completed", final: true });
  await expect(input).toBeEditable();
  await expect(page.getByTestId("composer-read-only")).toHaveCount(0);
});

test("a page whose sign-in ended says so and leads back, one that lost access does not retry", async ({ page }) => {
  let refusal: string | null = null;
  const wire = await wireUp(page, { refuses: () => refusal });
  const id = await newSession(page, "Signed out");
  const open = await openLive(page, wire, id);
  const banner = page.getByTestId("connection-refused");

  await wire.sockets[open - 1].close({ code: 1008, reason: "Forbidden: Access to session denied" });
  await expect(banner).toContainText("You no longer have access to this conversation");
  await page.evaluate(() => window.dispatchEvent(new Event("focus")));
  await expect(page.getByTestId("connection-banner")).toHaveCount(0);

  expect(wire.sockets).toHaveLength(open);

  await page.route("**/api/auth/me", (route) => route.fulfill({ status: 503, json: {} }));
  const again = await openLive(page, wire, id);
  // Asked once more, in case another tab renewed the sign-in, and not again.
  refusal = "Unauthorized: authentication required";
  await wire.sockets[again - 1].close({ code: 1008, reason: refusal });
  await expect(banner).toContainText("You are signed out");
  await page.evaluate(() => window.dispatchEvent(new Event("focus")));
  await page.waitForTimeout(4500); // longer than a second retry would wait
  expect(wire.sockets).toHaveLength(again + 1);
  await expect(banner.getByRole("link", { name: "Sign in again" })).toHaveAttribute("href", `/login?return_to=${encodeURIComponent(`/chat/${id}`)}`);
  await expectPartAccessible(page, '[data-testid="connection-refused"]');
});

test("a refused change of mode or model is taken back, with the reason", async ({ page }) => {
  const id = await newSession(page, "Choices");
  await openConversation(page, id);
  const patched: Frame[] = [];
  await page.route(new RegExp(`/v1/sessions/${id}$`), (route) => {
    if (route.request().method() !== "PATCH") return route.continue();
    patched.push(route.request().postDataJSON() as Frame);
    return route.fulfill({ status: 403, json: { detail: "Only the owner can change how the agent is supervised." } });
  });
  const picker = page.getByTestId("permission-mode");
  const before = await picker.inputValue();
  await picker.selectOption("plan");
  await picker.selectOption("bypass");

  await expect(page.getByRole("alert").filter({ hasText: "The supervision mode was not changed" })).toContainText("Only the owner can change");
  await expect(picker).toHaveValue(before);
  expect(Object.keys(patched[0].metadata as Frame)).toEqual(["permission_mode"]);
});

test("the composer shows the mode a plan was approved in, until the person chooses another", async ({ page }) => {
  let catchUp: Frame | null = null;
  const wire = await wireUp(page, { toPage: (frame) => (catchUp ? syncWith(catchUp)(frame) : frame) });
  const id = await newSession(page, "Plan mode");
  await openLive(page, wire, id);
  const mode = page.getByTestId("permission-mode");
  await mode.selectOption("plan");
  const decided = { action_id: "plan_1", approved: true, permission_mode: "auto_edit" };
  await page.route(/\/plan\/decision$/, async (route) => {
    await page.request.patch(`${API_URL}/v1/sessions/${id}`, { data: { metadata: { permission_mode: "auto_edit" } } });
    wire.emit("plan_decided", decided);
    await route.fulfill({ json: { ...decided, edited: false } });
  });
  wire.emit("approval_required", { ...approval("plan_1", "1. Do it"), action_type: "execute_plan" });
  await page.getByTestId("plan-approve").click();
  await expect(page.getByTestId("plan-card")).toHaveCount(0);
  await expect(mode).toHaveValue("auto_edit");

  const saved = page.waitForResponse((r) => r.request().method() === "PATCH" && r.url().endsWith(id));
  await mode.selectOption("ask");
  await saved;
  // The turn still runs: its events since it began come with the snapshot.
  const runs = (record_seq: number): Frame => ({
    last_seq: 6,
    running_turn: { turn_index: 1, started_at: Math.floor(Date.now() / 1000), status: "running", seq: 6, current_text: "Doing it now", steps: [] },
    catch_up: { from_seq: 0, record_seq, events: [event(3, "plan_decided", decided)] },
  });
  catchUp = runs(6);
  await page.reload();
  await expect(page.getByText("Doing it now")).toBeVisible();
  await expect(mode).toHaveValue("ask");

  // Approved while the record was being read: only the event says so.
  catchUp = runs(2);
  await page.reload();
  await expect(page.getByText("Doing it now")).toBeVisible();
  await expect(mode).toHaveValue("auto_edit");
});

test("a first message whose answer was lost makes one conversation, which keeps its effort", async ({ page }) => {
  let lost = 0;
  const sent: Frame[] = [];
  await page.route(/\/v1\/sessions$/, async (route) => {
    if (route.request().method() !== "POST") return route.continue();
    sent.push(route.request().postDataJSON() as Frame);
    if (lost++ > 0) return route.continue();
    await route.fetch(); // the server made it, and the page never hears so
    await route.abort();
  });
  await page.goto("/chat/draft");
  await page.getByTestId("agent-model-picker").click();
  await page.getByTestId("reasoning-effort-selector").selectOption("high");
  await page.keyboard.press("Escape");
  const text = `make it once ${Date.now()}`;
  await send(page, text);

  await expect(page).toHaveURL(/\/chat\/session_/);
  const id = page.url().split("/chat/")[1];
  expect(sent).toHaveLength(2);
  await expectAskedOnce(page, id, text);
  const listed = await (await page.request.get(`${API_URL}/v1/sessions?limit=100`)).json();
  const same = [];
  for (const { session_id } of listed.sessions ?? listed) {
    if ((await history(page, session_id))?.some((m) => m.content === text)) same.push(session_id);
  }
  expect(same).toEqual([id]);
  const record = await (await page.request.get(`${API_URL}/v1/sessions/${id}`)).json();
  expect(record.metadata.reasoning_effort).toBe("high");
});

test("a message made only of files says so and runs", async ({ page }) => {
  await page.goto("/chat/draft");
  await expect(page.getByTestId("instruction-input")).toBeEditable();
  await page.getByTestId("composer").locator('input[type="file"]').setInputFiles({ name: "plan.txt", mimeType: "text/plain", buffer: Buffer.from("p") });
  await page.getByTestId("ignite-button").click();
  await expect(page).toHaveURL(/\/chat\/session_/);
  await expectAskedOnce(page, page.url().split("/chat/")[1], "See the attached files.");
});

const event = (seq: number, event_type: string, payload: Frame): Frame => ({ seq, event_type, payload });

test("a reload while the answer streams keeps the order of what came before it", async ({ page }) => {
  await wireUp(page, {
    toPage: syncWith({
      last_seq: 9,
      running_turn: {
        turn_index: 1,
        started_at: Math.floor(Date.now() / 1000),
        status: "running",
        seq: 9,
        current_text: "C1 is where the answer starts",
        steps: [{ id: "call_1", name: "bash_exec", status: "success", result: "ok", seq: 3 }],
      },
      catch_up: {
        from_seq: 0,
        events: [
          event(2, "tool_started", { id: "call_1", name: "bash_exec" }),
          event(4, "subagent_started", { subagent_id: "sub_1", role: "explorer", task: "look around" }),
          event(6, "subagent_completed", { subagent_id: "sub_1", status: "completed", summary: "looked" }),
          event(9, "token", { delta: "C1 is where the answer starts" }),
        ],
      },
    }),
  });
  await openConversation(page, await newSession(page, "Order"));

  const answer = page.getByText("C1 is where the answer starts");
  await expect(answer).toHaveCount(1);
  await expect(answer).toBeVisible();
});

test("a conversation whose server restarted says the work goes on, and shows what was done", async ({ page }) => {
  await wireUp(page, {
    toPage: syncWith({
      running_turn: {
        turn_index: 1,
        started_at: Math.floor(Date.now() / 1000),
        status: "interrupted",
        steps: [{ id: "call_1", name: "bash_exec", status: "success", result: "ok", preface: "I built it first" }],
      },
    }),
  });
  await openConversation(page, await newSession(page, "Restarted"));

  await expect(page.getByTestId("processing-indicator")).toContainText("The server restarted. The work continues");
  await expect(page.getByText("I built it first")).toBeVisible();
});

test("a server that restarted and has no replay to give does not blank the turn, nor what follows", async ({ page }) => {
  let restarted = false;
  const wire = await wireUp(page, {
    toPage: (frame) => {
      if (!restarted && frame.type === "sync") return { ...frame, last_seq: 500 };
      if (!restarted) return frame;
      if (frame.type === "replay") return { ...frame, continuous: false, last_seq: 500, events: [] };
      // It counts its events from the start again, and none was published yet.
      return syncWith({
        last_seq: 0,
        running_turn: {
          turn_index: 1,
          started_at: Math.floor(Date.now() / 1000),
          status: "running",
          seq: 0,
          current_text: "",
          steps: [{ id: "call_1", name: "bash_exec", status: "success", result: "ok", preface: "Built before the restart" }],
        },
      })(frame);
    },
  });
  const open = await openLive(page, wire, await newSession(page, "Counting again"));
  restarted = true;
  await wire.sockets[open - 1].close({ code: 1011 });
  await expect.poll(() => wire.sockets.length).toBeGreaterThan(open);
  await expect.poll(() => wire.sent.filter((f) => f.type === "resume" && f.last_seq === 500).length).toBeGreaterThan(0);
  await expect(page.getByText("Built before the restart")).toBeVisible();

  const last = wire.sockets[wire.sockets.length - 1];
  last.send(JSON.stringify(event(1, "token", { delta: "and going on" })));
  await expect(page.getByText("and going on")).toBeVisible();
  // (Folded, now that an answer follows.)
  await expect(page.getByRole("button", { name: "Ran 1 command" })).toBeVisible();
  await expect(page.getByTestId("processing-indicator")).toContainText("Working…");
});

test("earlier messages that load slowly erase nothing that arrived meanwhile", async ({ page }) => {
  const wire = await wireUp(page, {
    toPage: (frame) =>
      frame.type === "sync"
        ? { ...frame, session: { ...(frame.session as Frame), has_older_history: true, total_messages: 60, user_turns_before: 1, conversation_history: [{ role: "assistant", content: "the latest page" }] } }
        : frame,
  });
  let asked = false;
  let give: () => void = () => undefined;
  const wait = new Promise<void>((resolve) => (give = resolve));
  await page.route(/\/messages\?before_index/, async (route) => {
    asked = true;
    await wait;
    await route.fulfill({ json: { messages: [{ role: "user", content: "the earlier page" }], has_more: false, start_index: 0, user_turns_before: 0 } });
  });
  await openLive(page, wire, await newSession(page, "Earlier"));
  if (!asked) await page.getByTestId("load-older-history").click();
  await expect.poll(() => asked).toBe(true);

  wire.emit("user_message", { message_id: "msg-now", content: "said meanwhile" });
  await expect(page.getByText("said meanwhile")).toBeVisible();
  give();

  await expect(page.getByText("the earlier page")).toBeVisible();
  await expect(page.getByText("said meanwhile")).toHaveCount(1);
});

test("the earlier pages that were read stay after the connection drops", async ({ page }) => {
  let drops = 0;
  const wire = await wireUp(page, {
    toPage: (frame) =>
      frame.type === "sync"
        ? {
            ...frame,
            session: {
              ...(frame.session as Frame),
              has_older_history: true,
              total_messages: 3 + drops,
              user_turns_before: 1,
              conversation_history: [
                { role: "assistant", content: "the latest answer" },
                ...(drops ? [{ role: "user", content: "added while away" }] : []),
              ],
            },
          }
        : frame,
  });
  await page.route(/\/messages\?before_index/, (route) =>
    route.fulfill({ json: { messages: [{ role: "user", content: "the first question" }, { role: "assistant", content: "the first answer" }], has_more: false, start_index: 0, user_turns_before: 0 } }),
  );
  const open = await openLive(page, wire, await newSession(page, "Scrolled back"));
  const first = page.getByText("the first question");
  if (!(await first.isVisible())) await page.getByTestId("load-older-history").click();
  await expect(first).toBeVisible();

  drops = 1;
  await wire.sockets[open - 1].close({ code: 1012 });
  await expect(page.getByText("added while away")).toBeVisible();
  await expect(first).toHaveCount(1);
  await expect(page.getByText("the first answer")).toHaveCount(1);
  await expect(page.getByText("the latest answer")).toHaveCount(1);
  await expect(page.getByTestId("load-older-history")).toHaveCount(0);
});
