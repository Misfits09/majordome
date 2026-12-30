import { test, expect } from "@playwright/test";
import { expectPartAccessible } from "./support/accessibility";
import { API_URL } from "./support/env";

/**
 * The deterministic E2E backend runs with `TEST_DATABASE_URL=""`, so `GET
 * /v1/sessions/{id}/turns` answers 503 and there is no durable trace to read. This spec
 * therefore stubs the API response — it exercises the inspector's rendering and its
 * interrupted-turn retry affordance, which is the cockpit half of the contract. The
 * DB-backed persistence itself is covered by `tests/integration/test_turn_traces.py`.
 */
test.describe("Cockpit Turn Inspector", () => {
  test("lists persisted turns and offers retry only for an interrupted turn", async ({
    page,
    request,
  }) => {
    const createRes = await request.post(`${API_URL}/v1/sessions`, {
      data: { title: "Turn Inspector Mission" },
    });
    expect(createRes.ok()).toBeTruthy();
    const sessionId: string = (await createRes.json()).session_id;

    // Give the session a prior prompt so the retry affordance has something to re-run.
    await request.post(`${API_URL}/v1/dev/sessions/${sessionId}/transcript`, {
      data: { messages: [{ role: "user", content: "inspect the workspace" }] },
    });

    await page.route(/\/v1\/sessions\/[^/]+\/turns/, async (route) => {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          session_id: sessionId,
          total: 3,
          limit: 50,
          offset: 0,
          turns: [
            {
              id: "trace-1",
              session_id: sessionId,
              turn_index: 1,
              last_turn_index: 1,
              started_at: 1_700_000_000,
              ended_at: 1_700_000_004,
              status: "completed",
              reasoning_summary: "Inspected the workspace and listed three files.",
              tool_calls: [{ name: "list_dir", status: "success" }],
              diff_paths: ["src/app.py"],
              attachments: [{ id: "att_1", name: "failing-test.log", mime: "text/plain", size: 2048 }],
              approvals: [],
              tokens: { total_tokens: 128 },
              error: null,
            },
            {
              id: "trace-2",
              session_id: sessionId,
              turn_index: 2,
              last_turn_index: 2,
              started_at: 1_700_000_010,
              ended_at: null,
              status: "interrupted",
              reasoning_summary: null,
              tool_calls: [],
              diff_paths: [],
              approvals: [],
              tokens: {},
              error: "process died mid-turn",
              prompt: "inspect the workspace",
            },
            {
              id: "trace-3",
              session_id: sessionId,
              turn_index: 2,
              last_turn_index: 2,
              started_at: 1_700_000_020,
              ended_at: 1_700_000_030,
              status: "completed",
              reasoning_summary: null,
              tool_calls: [],
              diff_paths: [],
              approvals: [],
              tokens: {},
              error: null,
              resume_attempt: 1,
            },
          ],
        }),
      });
    });

    await page.goto(`/chat/${sessionId}`);
    await expect(page).toHaveURL(`/chat/${sessionId}`);

    await page.getByTestId("view-menu-trigger").click();
    const toggle = page.getByTestId("turn-inspector-toggle");
    await expect(toggle).toBeVisible();
    await toggle.click();

    const inspector = page.getByTestId("turn-inspector");
    await expect(inspector).toBeVisible();

    const items = inspector.getByTestId("turn-inspector-item");
    await expect(items).toHaveCount(3);

    // The completed turn renders its status, tool call and reasoning summary.
    const completed = page
      .locator('[data-testid="turn-inspector-item"][data-turn-status="completed"]')
      .first();
    await expect(completed.getByTestId("turn-status")).toHaveText(/completed/i);
    await expect(completed.getByText("list_dir")).toBeVisible();
    // What the model was given is listed by reference: name and size, never the content.
    await expect(completed.getByTestId("turn-attachments")).toContainText("failing-test.log");
    await expect(completed.getByTestId("turn-attachments")).toContainText("2.0 KB");
    await completed.getByTestId("turn-reasoning-toggle").click();
    await expect(completed.getByText("Inspected the workspace and listed three files.")).toBeVisible();

    // The interrupted turn is flagged and carries the retry affordance; the completed
    // turn must not.
    const interrupted = page.locator(
      '[data-testid="turn-inspector-item"][data-turn-status="interrupted"]',
    );
    await expect(interrupted.getByTestId("turn-status")).toHaveText(/interrupted/i);
    await expect(interrupted.getByText("process died mid-turn")).toBeVisible();
    await expect(interrupted.getByTestId("turn-retry")).toBeVisible();
    await expect(interrupted.getByTestId("turn-retry")).toBeEnabled();

    await expect(inspector.getByTestId("turn-retry")).toHaveCount(1);

    // A task the platform continued after a restart says so.
    await expect(inspector.getByTestId("turn-resumed")).toHaveCount(1);

    // The slide-over can be dismissed again.
    await page.getByLabel("Close turn inspector").click();
    await expect(inspector).toHaveCount(0);
  });

  test("a turn that is still running shows what it has used so far", async ({ page, request }) => {
    const created = await request.post(`${API_URL}/v1/sessions`, { data: { title: "Running turn" } });
    const sessionId: string = (await created.json()).session_id;
    const none = { calls: 0, prompt_tokens: 0, cache_read_tokens: 0, cache_creation_tokens: 0, completion_tokens: 0, total_tokens: 0, cost_usd: 0, own_key_cost_usd: 0 };

    await page.route(/\/v1\/sessions\/[^/]+\/turns/, (route) =>
      route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          session_id: sessionId,
          total: 1,
          limit: 50,
          offset: 0,
          // The trace has no tokens until the turn ends.
          turns: [{ id: "t1", session_id: sessionId, turn_index: 1, last_turn_index: 1, started_at: 1_700_000_000, ended_at: null, status: "running", tool_calls: [], diff_paths: [], approvals: [], tokens: {}, error: null }],
        }),
      })
    );
    await page.route(`**/v1/sessions/${sessionId}/usage`, (route) =>
      route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          session_id: sessionId,
          totals: { ...none, calls: 6, prompt_tokens: 250000, completion_tokens: 3000, total_tokens: 253000, cost_usd: 0.1234 },
          turns: [{ turn_index: 1, started_at: 1_700_000_000, ended_at: null, status: "running", ...none, calls: 6, prompt_tokens: 250000, completion_tokens: 3000, total_tokens: 253000, cost_usd: 0.1234 }],
          models: [],
          before_first_turn: none,
        }),
      })
    );

    await page.goto(`/chat/${sessionId}`);
    await page.getByTestId("view-menu-trigger").click();
    await page.getByTestId("turn-inspector-toggle").click();

    const live = page.getByTestId("turn-live-usage");
    await expect(live).toBeVisible();
    await expect(live).toContainText("250,000 in");
    await expect(live).toContainText("$0.1234");
  });
});


test("retrying an old turn sends its own message, with older turns a page away", async ({ page, request }) => {
  const created = await request.post(`${API_URL}/v1/sessions`, { data: { title: "Long history" } });
  const sessionId: string = (await created.json()).session_id;
  await request.post(`${API_URL}/v1/dev/sessions/${sessionId}/transcript`, {
    data: { messages: [{ role: "user", content: "the latest message" }] },
  });
  const turns = Array.from({ length: 130 }, (_, n) => ({
    id: `t${n + 1}`, session_id: sessionId, turn_index: n + 1, last_turn_index: n + 1,
    started_at: 1_700_000_000 + n, ended_at: 1_700_000_001 + n,
    status: n === 4 ? "error" : "completed", prompt: n === 4 ? "the message of turn five" : null,
    tool_calls: [], diff_paths: [], approvals: [], error: null,
    // A large cost is dollars like any other.
    tokens: n === 4 ? { prompt_tokens: 10, completion_tokens: 1, cost_usd: 120 } : {},
  }));
  await page.route(/\/v1\/sessions\/[^/]+\/turns\?/, (route) => {
    const asked = new URL(route.request().url()).searchParams;
    const [offset, limit] = [Number(asked.get("offset")), Number(asked.get("limit"))];
    return route.fulfill({ json: { session_id: sessionId, total: turns.length, limit, offset, turns: turns.slice(offset, offset + limit) } });
  });
  await page.goto(`/chat/${sessionId}`);
  await page.getByTestId("view-menu-trigger").click();
  await page.getByTestId("turn-inspector-toggle").click();

  const items = page.getByTestId("turn-inspector-item");
  await expect(items).toHaveCount(50);
  await page.getByTestId("turns-older").click();
  await expect(items).toHaveCount(100);
  await page.getByTestId("turns-older").click();
  await expect(items).toHaveCount(130);
  await expect(page.getByTestId("turns-older")).toHaveCount(0);

  const failed = page.locator('[data-testid="turn-inspector-item"][data-turn-status="error"]');
  await expect(failed).toContainText("$120");
  await expectPartAccessible(page, '[data-testid="turn-inspector"]');
  await failed.getByTestId("turn-retry").click();
  await page.getByLabel("Close turn inspector").click();
  await expect(page.getByText("the message of turn five").first()).toBeVisible();
});
