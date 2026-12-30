import AxeBuilder from "@axe-core/playwright";
import { expect, test, type APIRequestContext, type Page } from "@playwright/test";
import { API_URL } from "./support/env";

/** A session whose agent may take one step a turn, so work left in its checklist continues. */
async function longTask(request: APIRequestContext, name: string): Promise<string> {
  const agent = await request.post(`${API_URL}/v1/agents`, {
    data: { id: name.toLowerCase().replace(/ /g, "-"), name, role_title: "Engineer", system_prompt: "Work through the checklist.", model: "", max_turns: 1 },
  });
  expect(agent.ok(), await agent.text()).toBe(true);
  const session = await request.post(`${API_URL}/v1/sessions`, {
    data: { title: name, agent_id: (await agent.json()).id },
  });
  return (await session.json()).session_id;
}

async function ask(page: Page, text: string) {
  // Until the agent list is read, a message would go to the default agent, which takes many steps.
  await expect(page.getByRole("button", { name: /Agent or model/ })).toContainText(/One step|Over|Read only/);
  const composer = page.getByTestId("instruction-input");
  await composer.fill(text);
  await composer.press("Enter");
}

const UNFINISHED =
  '[stub:call update_task_checklist {"tasks":[{"id":"1","title":"Migrate the callers","status":"pending"}]}]';

/** The same, with the continuation still running for as long as a test looks at it. */
const STILL_CONTINUING = `[stub:slow-after] ${UNFINISHED}`;

async function expectAccessible(page: Page) {
  const results = await new AxeBuilder({ page })
    .include('[data-testid="goal-chip"]')
    .withTags(["wcag2a", "wcag2aa", "wcag21aa"])
    .analyze();
  expect(results.violations.map((v) => v.id)).toEqual([]);
}

for (const scheme of ["light", "dark"] as const) {
  test.describe(`a long task (${scheme})`, () => {
    test.use({ colorScheme: scheme });

    test("shows what it has used, survives a reload and can be stopped from continuing", async ({ page, request }) => {
      const sessionId = await longTask(request, `One step ${scheme}`);
      await page.goto(`/chat/${sessionId}`);
      await ask(page, STILL_CONTINUING);

      const bar = page.getByTestId("goal-chip");
      await expect(bar).toContainText("continuation 1 of 10", { timeout: 30_000 });
      await expect(bar.getByTestId("goal-usage")).toContainText(/tokens · .+ of 4h 0m/);
      await expectAccessible(page);

      await page.reload();
      await expect(bar).toContainText("continuation 1 of 10");

      // A new conversation has no long task of the one left behind.
      await page.getByTestId("new-conversation-btn").click();
      await expect(page).toHaveURL(/\/chat\/draft$/);
      await expect(page.getByTestId("instruction-input")).toBeEditable();
      await expect(page.getByTestId("user-message")).toHaveCount(0);
      // The bar would be drawn with the page: give the draft the time to draw itself.
      await page.waitForLoadState("networkidle");
      await expect(bar).toBeHidden();
      await page.goto(`/chat/${sessionId}`);
      await expect(bar).toContainText("continuation 1 of 10");

      // Opened on a phone.
      await page.setViewportSize({ width: 390, height: 844 });
      await page.reload();
      await expect(bar.getByTestId("goal-stop")).toBeInViewport();
      await expectAccessible(page);

      await bar.getByTestId("goal-stop").click();
      await expect(bar).toBeHidden();
      const goal = await request.get(`${API_URL}/v1/sessions/${sessionId}/goals`);
      expect((await goal.json()).status).toBe("cancelled");

      await page.reload();
      await expect(page.getByTestId("task-checklist")).toBeVisible();
      await expect(bar).toBeHidden();
      await request.delete(`${API_URL}/v1/sessions/${sessionId}/turns`);
    });

    test("is no longer shown once nothing will carry it on", async ({ page, request }) => {
      const sessionId = await longTask(request, `Over ${scheme}`);
      await page.goto(`/chat/${sessionId}`);
      // The one continuation answers without finishing the work, and nothing follows it.
      await ask(page, UNFINISHED);

      const goal = async () => (await (await request.get(`${API_URL}/v1/sessions/${sessionId}/goals`)).json()).status;
      await expect.poll(goal, { timeout: 30_000 }).toBe("paused");
      await expect(page.getByTestId("goal-chip")).toBeHidden();
      await page.reload();
      await expect(page.getByTestId("task-checklist")).toBeVisible();
      await expect(page.getByTestId("goal-chip")).toBeHidden();
    });

    test("offers a reader of the session nothing to do about it", async ({ page, request }) => {
      const sessionId = await longTask(request, `Read only ${scheme}`);
      await page.goto(`/chat/${sessionId}`);
      await ask(page, STILL_CONTINUING);
      const bar = page.getByTestId("goal-chip");
      await expect(bar.getByTestId("goal-stop")).toBeVisible({ timeout: 30_000 });

      await page.routeWebSocket(/\/v1\/sessions\/[^/]+\/ws/, (ws) => {
        ws.connectToServer().onMessage((message) => {
          const frame = JSON.parse(message.toString());
          ws.send(JSON.stringify(frame.type === "sync" ? { ...frame, read_only: "You can only read it." } : frame));
        });
      });
      await page.setViewportSize({ width: 390, height: 844 });
      await page.reload();

      await expect(page.getByTestId("composer-read-only")).toBeVisible();
      await expect(bar).toContainText("continuation 1 of 10");
      await expect(bar.getByTestId("goal-stop")).toHaveCount(0);
      await expectAccessible(page);
      await page.getByTestId("view-menu-trigger").click();
      await page.getByTestId("turn-inspector-toggle").click();
      await expect(page.getByTestId("snapshots-panel")).toBeVisible();
      await expect(page.getByTestId("snapshot-create")).toHaveCount(0);
      await request.delete(`${API_URL}/v1/sessions/${sessionId}/turns`);
    });
  });
}
