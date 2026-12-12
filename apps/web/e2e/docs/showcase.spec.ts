import { test, expect, type APIRequestContext, type Locator, type Page } from "@playwright/test";
import path from "node:path";
import { API_URL } from "../support/env";
import { asAda } from "../support/docs";

/**
 * The README's and the launch posts' images, in doc/assets/showcase, from a deterministic stack
 * (stub model, fake sandbox, seeded conversations). Skipped unless DOCS_SCREENSHOTS=1:
 *
 *     pnpm run docs:screenshots
 */
test.skip(!process.env.DOCS_SCREENSHOTS, "Only runs when regenerating the documentation images");

const OUT = path.resolve(__dirname, "../../../../doc/assets/showcase");
const PERMALINK = "https://acme.slack.com/archives/C123/p1700000000000100";

// Small and at twice the pixels: what is shown stays readable at the width of a README.
test.use({ viewport: { width: 1040, height: 640 }, deviceScaleFactor: 2, colorScheme: "light" });

test.beforeEach(async ({ page }) => {
  await asAda(page);
});

/** Part of a page, from the top of one element to the bottom of another, with a margin around it. */
async function shoot(page: Page, name: string, from: Locator, to: Locator): Promise<void> {
  // Colours fade for a moment after a click.
  await page.waitForTimeout(400);
  const [top, bottom] = [(await from.boundingBox())!, (await to.boundingBox())!];
  const margin = 24;
  await page.screenshot({
    path: path.join(OUT, name),
    clip: { x: top.x - margin, y: top.y - margin, width: top.width + 2 * margin, height: bottom.y + bottom.height - top.y + 2 * margin },
  });
}

async function foldSidebar(page: Page): Promise<void> {
  await page.getByRole("button", { name: "Collapse sidebar" }).click();
  // Off every control, so no image shows something hovered.
  await page.mouse.move(1030, 150);
}

const seeded: string[] = [];
test.afterEach(async ({ page, request }) => {
  await page.unrouteAll({ behavior: "ignoreErrors" });
  for (const id of seeded.splice(0)) await request.delete(`${API_URL}/v1/sessions/${id}`);
});

const FIX = {
  role: "assistant",
  content:
    "Fixed. `refund_amount` rounded each line item separately, so a refund of three items at €3.335 lost a cent.\n\nI now round the total once, in `billing/refunds.py`, and added a regression test. All 48 tests pass.\n\nOpened acme/billing-api#412: *fix: round refunds once, on the total*.",
  reasoning: "Rounding per line item accumulates error, so the fix is to round once at the end.",
  tool_calls: [
    { id: "c1", name: "clone_repository", arguments: { repository: "acme/billing-api" }, result: "Cloned acme/billing-api into /workspace/billing-api", status: "success" },
    {
      id: "c2",
      name: "file_edit",
      arguments: {
        path: "billing-api/billing/refunds.py",
        target_block: "return sum(round(item.amount, 2) for item in items)",
        replacement_block: "return round(sum(item.amount for item in items), 2)",
      },
      result: "ok",
      status: "success",
    },
    { id: "c3", name: "bash_exec", arguments: { command: "cd billing-api && uv run pytest -q" }, result: "48 passed", status: "success" },
    { id: "c4", name: "git_open_pr", arguments: { title: "fix: round refunds once, on the total" }, result: "Opened acme/billing-api#412", status: "success" },
  ],
};

async function seed(request: APIRequestContext, title: string, messages: unknown[]): Promise<string> {
  const created = await request.post(`${API_URL}/v1/sessions`, { data: { title } });
  const { session_id: sessionId } = await created.json();
  seeded.push(sessionId);
  await request.post(`${API_URL}/v1/dev/sessions/${sessionId}/transcript`, { data: { messages } });
  return sessionId as string;
}

/** The session as the Slack bridge would have written it: its thread, and several people in it. */
async function asSlackThread(page: Page, sessionId: string): Promise<void> {
  const slack = { slack_channel_id: "C123", slack_thread_ts: "1700000000.000100", slack_permalink: PERMALINK };
  await page.routeWebSocket(/\/v1\/sessions\/[^/]+\/ws/, (ws) => {
    const server = ws.connectToServer();
    ws.onMessage((message) => server.send(message));
    server.onMessage((message) => {
      const frame = JSON.parse(String(message));
      if (frame.session?.session_id === sessionId) {
        frame.session.source = "slack";
        frame.session.metadata = { ...frame.session.metadata, ...slack };
      }
      ws.send(JSON.stringify(frame));
    });
  });
  await page.route(/\/v1\/sessions(\?.*)?$/, async (route) => {
    if (route.request().method() !== "GET") return route.continue();
    const response = await route.fetch();
    const rows = (await response.json()) as Array<Record<string, unknown>>;
    const patched = rows.map((row) =>
      row.session_id === sessionId ? { ...row, source: "slack", metadata: { ...(row.metadata as object), ...slack } } : row,
    );
    await route.fulfill({ response, json: patched });
  });
}

const DECISION = {
  event_type: "decision_required",
  payload: {
    question_id: "q_showcase",
    question_text: "Two services still call the old endpoint. How should I remove it?",
    options: [
      "Keep it one release, with a deprecation warning",
      "Migrate both services in this pull request",
      "Remove it now",
    ],
    is_multi_select: false,
    default_recommended_option: "Migrate both services in this pull request",
  },
};

async function showQuestion(page: Page): Promise<void> {
  let socket: { send: (m: string) => void } | null = null;
  await page.routeWebSocket(/\/v1\/sessions\/[^/]+\/ws/, (ws) => {
    const server = ws.connectToServer();
    socket = ws;
    ws.onMessage((message) => server.send(message));
    server.onMessage((message) => ws.send(message));
  });
  const card = page.getByTestId("decision-card");
  await page.goto("/chat/draft");
  return void (await expect
    .poll(
      async () => {
        socket?.send(JSON.stringify(DECISION));
        return card.count();
      },
      { timeout: 15000, intervals: [300, 500, 1000] },
    )
    .toBeGreaterThan(0));
}

test.describe("dark", () => {
  test.use({ colorScheme: "dark" });

  test("a finished task, in the dark theme", async ({ page, request }) => {
    const sessionId = await seed(request, "Fix the refund rounding bug", [
      { role: "user", content: "Clone acme/billing-api, find why test_refund_rounding fails and fix it. Open a pull request." },
      FIX,
    ]);
    await page.goto(`/chat/${sessionId}`);
    await expect(page.getByText("Fixed. ")).toBeVisible();
    await foldSidebar(page);
    await page.screenshot({ path: path.join(OUT, "task-dark.png") });
  });
});

test("a question card instead of a guess", async ({ page, request }) => {
  await page.setViewportSize({ width: 1040, height: 830 });
  const sessionId = await seed(request, "Remove the v1 invoices endpoint", [
    { role: "user", content: "Remove the v1 invoices endpoint from acme/billing-api." },
  ]);
  await page.route("**/chat/draft", (route) => route.fulfill({ status: 302, headers: { location: `/chat/${sessionId}` } }));
  await showQuestion(page);
  await foldSidebar(page);
  await page.screenshot({ path: path.join(OUT, "question.png") });
});

test("a Slack thread, with the people in it", async ({ page, request }) => {
  const sessionId = await seed(request, "Checkout 500s since this morning", [
    { role: "user", content: "[Speaker: Ada Lovelace (<@U1>)] Checkout returns 500 since this morning, can you look?", author_user_id: "slack:T1:U1" },
    {
      role: "assistant",
      content:
        "Found it: the 09:12 deploy renamed `PAYMENT_TIMEOUT` to `PAYMENT_TIMEOUT_MS`, and checkout still reads the old one, so every call times out at 0 ms.\n\nI opened acme/checkout#88 that reads the new name with a fallback. CI is green.",
    },
    { role: "user", content: "[Speaker: Grace Hopper (<@U2>)] Nice. Can you add a test so this can't happen again?", author_user_id: "slack:T1:U2" },
    { role: "assistant", content: "Added `test_payment_timeout_reads_the_new_variable` to the same PR. 212 tests pass." },
  ]);
  await asSlackThread(page, sessionId);
  await page.goto(`/chat/${sessionId}`);
  await expect(page.getByTestId("thread-banner")).toBeVisible();
  await expect(page.getByTestId("user-message-author")).toHaveCount(2);
  await foldSidebar(page);
  await page.screenshot({ path: path.join(OUT, "slack-thread.png") });
});

test("an agent, shaped to the work", async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 1300 });
  // Both command-line agents allowed, as on a deployment that enabled them.
  await page.route("**/v1/harness", async (route) => {
    const response = await route.fetch();
    const overview = (await response.json()) as { kinds: Record<string, unknown>[] };
    await route.fulfill({ response, json: { ...overview, hosts: ["sandbox", "runner"], kinds: overview.kinds.map((kind) => ({ ...kind, enabled: true, problem: "" })) } });
  });
  await page.goto("/settings/agents");
  await page.getByTestId("agent-new").click();
  await page.getByTestId("agent-name").fill("Backend reviewer");
  await page.getByTestId("agent-section-runtime").click();
  await page.getByTestId("runtime-claude_code").check();
  await page.getByTestId("runtime-auth").selectOption("api_key");
  await page.getByTestId("runtime-host").selectOption("sandbox");
  await page.mouse.move(5, 5);
  await shoot(page, "agent-editor.png", page.getByTestId("agent-editor"), page.getByTestId("runtime-readiness"));
});

test("a mission: what starts it, who works, where the result goes", async ({ page }) => {
  await page.setViewportSize({ width: 1180, height: 1500 });
  await page.goto("/missions");
  await page.getByTestId("mission-new").click();
  await page.getByTestId("mission-preset-pr-review").click();
  await expect(page.getByTestId("mission-step-deliver-summary")).toContainText("A pull request review");
  await page.getByTestId("mission-name").fill("Review every pull request");
  await page.mouse.move(5, 5);
  await shoot(page, "mission.png", page.getByTestId("mission-form"), page.getByTestId("mission-step-when"));
});

test.describe("phone", () => {
  test.use({ viewport: { width: 402, height: 874 }, isMobile: true, hasTouch: true });

  test("answering from a phone", async ({ page, request }) => {
    const sessionId = await seed(request, "Remove the v1 invoices endpoint", [
      { role: "user", content: "Remove the v1 invoices endpoint." },
    ]);
    await page.route("**/chat/draft", (route) => route.fulfill({ status: 302, headers: { location: `/chat/${sessionId}` } }));
    await showQuestion(page);
    await page.screenshot({ path: path.join(OUT, "question-phone.png") });
  });
});

test("the architecture diagram, as a social card", async ({ page }) => {
  await page.setViewportSize({ width: 1200, height: 630 });
  await page.goto(`file://${path.join(OUT, "architecture.svg")}`);
  await page.screenshot({ path: path.join(OUT, "architecture.png") });
});
