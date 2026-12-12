import { test, expect, type WebSocketRoute } from "@playwright/test";
import fs from "node:fs";
import path from "node:path";
import { API_URL } from "../support/env";
import { asAda } from "../support/docs";

/**
 * Records the animated demo in the README (doc/assets/demo.gif): the real cockpit, with a person
 * typing a request and the run that answers it replayed live through the session's socket, as the
 * backend would publish it. The browser's own screencast is saved frame by frame with its
 * timestamps; scripts/make_demo_gif.py captions it and assembles the GIF. Skipped unless
 * DOCS_SCREENSHOTS=1:
 *
 *     pnpm run docs:demo
 */
test.skip(!process.env.DOCS_SCREENSHOTS, "Only runs when regenerating the documentation images");

const FRAMES = path.resolve(__dirname, "../../../../.demo-frames");
const TITLE = "Fix the failing refund test";
const PROMPT = "Fix the failing refund test in acme/billing-api and open a pull request.";
const PULL = "https://github.com/acme/billing-api/pull/412";
const EDIT = {
  path: "billing-api/billing/refunds.py",
  target_block: "return sum(round(item.amount, 2) for item in items)",
  replacement_block: "return round(sum(item.amount for item in items), 2)",
};
const REVIEW_EDIT = {
  path: "billing-api/tests/test_refunds.py",
  target_block: "def test_refund_rounding():",
  replacement_block: "def test_three_way_split_loses_no_cent():",
};

// Small, so the text stays readable at the width GitHub shows the GIF.
test.use({ viewport: { width: 960, height: 600 }, colorScheme: "light" });

const sleep = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms));

test("the demo recording", async ({ page }) => {
  test.setTimeout(120_000);
  fs.rmSync(FRAMES, { recursive: true, force: true });
  fs.mkdirSync(FRAMES, { recursive: true });
  await asAda(page);

  // Only the scripted run below is shown: the test backend's own answer, title and figures are
  // kept out of every way they reach the page.
  let route: WebSocketRoute | null = null;
  let synced = false;
  await page.route(/\/v1\/sessions\/[^/]+\/turns$/, (request) =>
    request.request().method() === "POST"
      ? request.fulfill({ status: 202, contentType: "application/json", body: "{}" })
      : request.fulfill({ json: [] }),
  );
  await page.route(/\/v1\/sessions\/session_[^/?]+(\?.*)?$/, async (request) => {
    if (request.request().method() !== "GET") return request.continue();
    const response = await request.fetch();
    const record = (await response.json()) as Record<string, unknown>;
    await request.fulfill({ response, json: { ...record, title: TITLE, metadata: {}, conversation_history: [] } });
  });
  await page.route(/\/v1\/sessions\/[^/]+\/(usage|spend)/, (request) => request.abort());
  await page.route(/\/v1\/sessions(\?.*)?$/, async (request) => {
    if (request.request().method() !== "GET") return request.continue();
    const response = await request.fetch();
    const rows = (await response.json()) as Record<string, unknown>[];
    await request.fulfill({ response, json: rows.map((row) => ({ ...row, title: TITLE })) });
  });
  await page.routeWebSocket(/\/v1\/sidebar\/ws/, () => undefined);
  await page.routeWebSocket(/\/v1\/sessions\/.*\/ws/, (ws) => {
    route = ws;
    const server = ws.connectToServer();
    server.onMessage((message) => {
      const frame = JSON.parse(String(message));
      if (frame.type !== "sync") return;
      frame.session.title = TITLE;
      frame.session.is_processing = true;
      frame.session.metadata = {};
      frame.session.suggested_prompt = null;
      frame.session.conversation_history = [{ role: "user", content: PROMPT, created_at: Math.floor(Date.now() / 1000) }];
      ws.send(JSON.stringify({ ...frame, running_turn: null, catch_up: null, pending_approval: null, pending_decision: null }));
      synced = true;
    });
    ws.onMessage(() => undefined);
  });
  let sessionId = "";
  let seq = 10_000;
  const emit = (eventType: string, payload: Record<string, unknown>) =>
    route!.send(JSON.stringify({ event_type: eventType, session_id: sessionId, payload, seq: ++seq, timestamp_ms: Date.now() }));
  const stream = async (eventType: string, text: string, step: number, pause: number) => {
    for (let at = 0; at < text.length; at += step) {
      emit(eventType, { delta: text.slice(at, at + step) });
      await sleep(pause);
    }
  };
  let calls = 0;
  const tool = async (name: string, args: Record<string, unknown>, result: string, ms: number) => {
    const id = `c${++calls}`;
    emit("tool_started", { id, name, arguments: args });
    await sleep(ms);
    emit("tool_completed", { id, name, arguments: args, result, status: "completed", duration_ms: ms });
    await sleep(160);
  };

  await page.goto("/chat/draft");
  await expect(page.getByTestId("cockpit-empty-state")).toBeVisible();
  await expect(page.getByText("Ada Lovelace")).toBeVisible();
  await page.getByRole("button", { name: "Collapse sidebar" }).click();
  await page.waitForLoadState("networkidle");
  await page.evaluate(() => document.fonts.ready);

  const marks: { t: number; caption: string }[] = [];
  const mark = (caption: string) => marks.push({ t: Date.now() / 1000, caption });
  const cdp = await page.context().newCDPSession(page);
  cdp.on("Page.screencastFrame", async ({ data, metadata, sessionId: frame }) => {
    fs.writeFileSync(path.join(FRAMES, `${metadata.timestamp!.toFixed(3)}.png`), Buffer.from(data, "base64"));
    await cdp.send("Page.screencastFrameAck", { sessionId: frame }).catch(() => undefined);
  });
  // PNG, not JPEG: a lossless frame is identical wherever the page did not change, so the GIF
  // needs no noise filtering (which leaves ghosts of anything that fades out).
  await cdp.send("Page.startScreencast", { format: "png", everyNthFrame: 1 });

  mark("Ask for the outcome you want");
  const input = page.getByTestId("instruction-input");
  await input.click();
  await input.pressSequentially(PROMPT, { delay: 22 });
  await sleep(450);
  await page.getByTestId("ignite-button").click();
  await expect(page).toHaveURL(/\/chat\/session_.+/, { timeout: 15000 });
  sessionId = page.url().split("/chat/")[1];
  await expect.poll(() => synced, { timeout: 15000 }).toBe(true);

  mark("It works in its own sandbox: clones, edits, runs your tests");
  emit("status_changed", { status: "running" });
  await sleep(300);
  await stream("reasoning_token", "Rounding every line item loses a cent. I should round the sum once.", 4, 24);
  const cwd = "/workspace/billing-api";
  await tool("clone_repository", { repository: "acme/billing-api" }, "Cloned acme/billing-api", 700);
  await tool("bash_exec", { command: "grep -n round billing/refunds.py", cwd }, "14: return sum(round(item.amount, 2) for item in items)", 450);
  await tool("file_edit", EDIT, "ok", 550);
  await tool("bash_exec", { command: "uv run pytest -q", cwd }, "48 passed in 3.41s", 1500);
  await tool("git_open_pr", { title: "fix: round refunds once, on the total" }, `Pull request opened: ${PULL}`, 800);

  mark("You get a pull request, with signed commits");
  await stream("token", "Fixed: `refund_amount` rounded each line item, so a three-way split lost a cent. It now rounds the total once. All 48 tests pass, and the fix is in a pull request.", 6, 22);
  emit("status_changed", { status: "completed", final: true });
  emit("session_updated", { is_processing: false, last_turn_status: "completed", session_id: sessionId });
  await expect(page.getByTestId("turn-summary-pr")).toBeVisible();
  await sleep(2200);

  mark("A reviewer comments, and it answers");
  emit("github_event", {
    kind: "comment.created", repo: "acme/billing-api", pr_number: 412, url: PULL, actor: "grace", outcome: "", forge: "github",
    summary: "grace commented: name the test after the case it covers", at: Math.floor(Date.now() / 1000), woke: true,
  });
  await sleep(1300);
  emit("status_changed", { status: "running" });
  await tool("file_edit", REVIEW_EDIT, "ok", 600);
  await tool("bash_exec", { command: "uv run pytest -q", cwd }, "48 passed in 3.38s", 1000);
  await tool("git_push", {}, "Pushed fix/refund-rounding to acme/billing-api", 600);
  await tool("github_pull_request", { repository: "acme/billing-api", number: 412, actions: ["reply_to_thread"] }, "Replied to review comment 88 on #412", 500);
  await stream("token", "Renamed it to `test_three_way_split_loses_no_cent`, pushed, and replied to Grace in her thread.", 6, 24);
  emit("status_changed", { status: "completed", final: true });
  emit("session_updated", { is_processing: false, last_turn_status: "completed", session_id: sessionId });
  await sleep(3000);

  await cdp.send("Page.stopScreencast");
  fs.writeFileSync(path.join(FRAMES, "marks.json"), JSON.stringify(marks, null, 2));
});
