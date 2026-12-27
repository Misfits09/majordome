import { test, expect, type APIRequestContext, type Page } from "@playwright/test";
import { API_URL } from "./support/env";

/**
 * Stop, on a real turn that started a background subagent (stub model, both held back so they
 * are still working): the subagent goes on, the notice names it, and "Cancel all" ends it.
 */
async function stopWithOneRunning(page: Page, request: APIRequestContext) {
  await page.goto("/");
  await page
    .getByTestId("instruction-input")
    .fill('[stub:call delegate_subagent {"role": "researcher", "task": "Watch the queue [stub:slow]", "background": true}]');
  await page.getByTestId("ignite-button").click();
  await expect(page).toHaveURL(/\/chat\/(?!draft).+/);
  const sessionId = new URL(page.url()).pathname.split("/").pop();
  const running = async (): Promise<(string | { role: string })[]> => {
    const res = await request.get(`${API_URL}/v1/sessions/${sessionId}/background-subagents`);
    return res.ok() ? ((await res.json()) as { role: string }[]) : [`HTTP ${res.status()}`];
  };
  await expect.poll(async () => (await running()).map((run) => (typeof run === "string" ? run : run.role)), { timeout: 20000 }).toEqual(["researcher"]);

  await page.getByTestId("stop-button").click();
  const notice = page.locator('[data-testid="system-notice"][data-kind="background_subagents"]');
  await expect(notice).toHaveCount(1);
  await expect(notice).toContainText("Still running in the background: researcher (sub_");
  expect(await running()).toHaveLength(1);
  return { notice, running };
}

test("Stop leaves a background subagent running, names it and cancels it on request", async ({ page, request }) => {
  const { notice, running } = await stopWithOneRunning(page, request);

  await notice.getByRole("button", { name: "Cancel all" }).click();
  await expect(notice).toContainText("Cancelled the background subagents.");
  await expect(notice.getByRole("button")).toHaveCount(0);
  await expect.poll(running).toEqual([]);
  await page.getByRole("button", { name: /Delegated to 1 specialist/ }).click();
  await page.getByRole("button", { name: /Delegated to researcher/ }).click();
  await expect(page.getByTestId("subagent-status")).toHaveText("Cancelled");
});

// The notice is not replayed: a reloaded page asks the server again.
test("a reloaded page still names the background subagent and cancels it", async ({ page, request }) => {
  const { notice, running } = await stopWithOneRunning(page, request);

  await page.reload();
  await expect(notice).toHaveCount(1);
  await expect(notice).toContainText("Still running in the background: researcher (sub_");
  await notice.getByRole("button", { name: "Cancel all" }).click();
  await expect(notice).toContainText("Cancelled the background subagents.");
  await expect.poll(running).toEqual([]);
});
