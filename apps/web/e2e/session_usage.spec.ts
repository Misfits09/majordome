import { test, expect, type Page } from "@playwright/test";
import { API_URL } from "./support/env";

const totals = (over: Record<string, number> = {}) => ({
  calls: 0,
  prompt_tokens: 0,
  cache_read_tokens: 0,
  cache_creation_tokens: 0,
  completion_tokens: 0,
  total_tokens: 0,
  cost_usd: 0,
  own_key_cost_usd: 0,
  ...over,
});

const usage = (sessionId: string, cost: number) => ({
  session_id: sessionId,
  totals: totals({
    calls: 18,
    prompt_tokens: 650_000,
    cache_read_tokens: 600_000,
    completion_tokens: 9_000,
    total_tokens: 659_000,
    cost_usd: cost,
    own_key_cost_usd: 0.1,
  }),
  turns: [
    { turn_index: 1, started_at: 1, ended_at: 2, status: "completed", ...totals({ calls: 12, prompt_tokens: 400_000, completion_tokens: 6_000, cost_usd: 0.08 }) },
    { turn_index: 2, started_at: 3, ended_at: null, status: "running", ...totals({ calls: 6, prompt_tokens: 250_000, completion_tokens: 3_000, cost_usd: cost - 0.08 }) },
  ],
  models: [
    { model: "openrouter/deepseek/deepseek-v4-pro-0813", ...totals({ calls: 16, cost_usd: cost - 0.01 }) },
    { model: "openrouter/deepseek/deepseek-v4.1-flash", ...totals({ calls: 2, cost_usd: 0.01 }) },
  ],
  before_first_turn: totals(),
});

async function newSession(page: Page): Promise<string> {
  const created = await page.request.post(`${API_URL}/v1/sessions`, { data: { title: "Usage" } });
  return (await created.json()).session_id;
}

test.describe("Session usage", () => {
  test("the header shows what the session cost and what it is made of", async ({ page }) => {
    const sessionId = await newSession(page);
    await page.route(`**/v1/sessions/${sessionId}/usage`, (route) =>
      route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(usage(sessionId, 0.118)) })
    );
    await page.goto(`/chat/${sessionId}`);

    const chip = page.getByTestId("session-usage-chip");
    await expect(chip).toBeVisible();
    await expect(page.getByTestId("session-usage-cost")).toHaveText("$0.118");
    // The tokens processed by every call are no measure of the conversation: not in the header.
    await expect(chip).not.toContainText("tok");

    await chip.click();
    const popover = page.getByTestId("session-usage-popover");
    await expect(popover).toBeVisible();
    await expect(page.getByTestId("session-usage-total")).toHaveText("$0.118");
    await expect(page.getByTestId("session-usage-processed").first()).toContainText("Tokens processed over 18 calls: 659k, 92% from the cache");
    await expect(popover).toContainText("92%"); // 600k of 650k prompt tokens came from the cache
    await expect(popover).toContainText("$0.100 of it was paid with your own provider key");

    const rows = page.getByTestId("session-usage-turn");
    await expect(rows).toHaveCount(2);
    await expect(rows.nth(0)).toContainText("#1");
    await expect(rows.nth(0)).toContainText("$0.080");
    await expect(rows.nth(1)).toContainText("running");
    await expect(popover).toContainText("deepseek/deepseek-v4-pro-0813");

    await page.keyboard.press("Escape");
    await expect(popover).toHaveCount(0);
    await expect(chip).toHaveAttribute("aria-expanded", "false");
  });

  test("the context gauge is drawn against the organization's thresholds", async ({ page }) => {
    const sessionId = await newSession(page);
    const active_context = {
      tokens: 110_000,
      limit: 200_000,
      model_limit: 200_000,
      target_tokens: 0,
      source: "catalogue",
      tier2_tokens: 100_000,
      tier3_tokens: 120_000,
    };
    await page.route(`**/v1/sessions/${sessionId}/usage`, (route) =>
      route.fulfill({ json: { ...usage(sessionId, 0.118), active_context } })
    );
    await page.goto(`/chat/${sessionId}`);
    // Past the pruning threshold, which a fixed 70% would not show.
    await expect(page.getByTestId("session-usage-ctx-fill")).toHaveClass(/text-amber-500/);
    await page.getByTestId("session-usage-chip").click();

    await expect(page.getByTestId("session-usage-thresholds")).toHaveText("Pruning at 50% · Compaction at 60%");
    await page.getByRole("button", { name: /Details/ }).click();
    await expect(page.getByTitle("Pruning threshold (50%)")).toHaveAttribute("style", /left: 50%/);
    await expect(page.getByTestId("session-usage-popover")).toContainText("Tier 3 Compaction (60%)");
  });

  test("the same model from two providers says which is which", async ({ page }) => {
    const sessionId = await newSession(page);
    const body = {
      ...usage(sessionId, 0.118),
      models: [
        { model: "openrouter/anthropic/claude-sonnet-5.5", ...totals({ calls: 10, cost_usd: 0.07 }) },
        { model: "anthropic/claude-sonnet-5.5", ...totals({ calls: 6, cost_usd: 0.04 }) },
        { model: "openrouter/deepseek/deepseek-v4.1-flash", ...totals({ calls: 2, cost_usd: 0.008 }) },
      ],
    };
    await page.route(`**/v1/sessions/${sessionId}/usage`, (route) => route.fulfill({ json: body }));
    await page.goto(`/chat/${sessionId}`);
    await page.getByTestId("session-usage-chip").click();

    const popover = page.getByTestId("session-usage-popover");
    await expect(popover).toContainText("anthropic/claude-sonnet-5.5 · OpenRouter");
    await expect(popover).toContainText("anthropic/claude-sonnet-5.5 · Anthropic");
    // A model no other one could be taken for keeps its short name.
    await expect(popover).toContainText("deepseek/deepseek-v4.1-flash");
    await expect(popover).not.toContainText("deepseek-v4.1-flash · OpenRouter");
  });

  test("the figures refresh when a turn ends", async ({ page }) => {
    const sessionId = await newSession(page);
    let cost = 0.118;
    await page.route(`**/v1/sessions/${sessionId}/usage`, (route) =>
      route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(usage(sessionId, cost)) })
    );
    await page.goto(`/chat/${sessionId}`);
    await expect(page.getByTestId("session-usage-cost")).toHaveText("$0.118");

    cost = 0.25;
    await page.getByTestId("instruction-input").fill("hello");
    await page.getByTestId("instruction-input").press("Enter");

    await expect(page.getByTestId("session-usage-cost")).toHaveText("$0.250", { timeout: 30000 });
  });

  test("a page follows a running turn with one read at a time", async ({ page }) => {
    const sessionId = await newSession(page);
    let reads = 0;
    await page.route(`**/v1/sessions/${sessionId}/usage`, (route) => {
      reads += 1;
      return route.fulfill({ json: usage(sessionId, 0.118 + reads / 100) });
    });
    await page.clock.install();
    await page.goto(`/chat/${sessionId}`);
    await expect(page.getByTestId("session-usage-chip")).toBeVisible();
    await page.getByTestId("instruction-input").fill('[stub:call ask_question {"question": "Which one?", "options": ["A", "B"]}]');
    await page.getByTestId("instruction-input").press("Enter");
    await expect(page.getByText("Which one?").first()).toBeVisible();

    for (let interval = 0; interval < 3; interval++) {
      const before = reads;
      await page.clock.runFor(8_000);
      // The header and the turn inspector both show the figures.
      await expect(page.getByTestId("session-usage-cost")).toHaveText(`$${(0.118 + (before + 1) / 100).toFixed(3)}`);
      expect(reads).toBe(before + 1);
    }

    // The server is shared: a session left waiting shows as "Needs you" in every other spec.
    expect((await page.request.delete(`/v1/sessions/${sessionId}`)).ok()).toBe(true);
  });

  test("a session that has not called a model shows nothing", async ({ page }) => {
    const sessionId = await newSession(page);
    await page.route(`**/v1/sessions/${sessionId}/usage`, (route) =>
      route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({ session_id: sessionId, totals: totals(), turns: [], models: [], before_first_turn: totals() }),
      })
    );

    await page.goto(`/chat/${sessionId}`);
    await expect(page.getByTestId("flight-log-stream").or(page.getByTestId("instruction-input")).first()).toBeVisible();

    await expect(page.getByTestId("session-usage-chip")).toHaveCount(0);
  });

  test("on a phone the chip keeps to the cost and the popover stays inside the window", async ({ page }) => {
    const sessionId = await newSession(page);
    await page.route(`**/v1/sessions/${sessionId}/usage`, (route) =>
      route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(usage(sessionId, 0.118)) })
    );
    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto(`/chat/${sessionId}`);

    const chip = page.getByTestId("session-usage-chip");
    await expect(chip).toBeVisible();
    await expect(chip).not.toContainText("tok");
    await chip.click();

    const box = await page.getByTestId("session-usage-popover").boundingBox();
    expect(box!.x).toBeGreaterThanOrEqual(0);
    expect(box!.x + box!.width).toBeLessThanOrEqual(390);
  });
});
