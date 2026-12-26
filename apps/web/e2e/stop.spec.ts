import { test, expect } from "@playwright/test";
import { API_URL } from "./support/env";

/**
 * Stop, on a real turn (stub model, "Ask" mode, so the turn waits at an approval): a message with
 * a file sent meanwhile is kept by the server, runs once when the turn is stopped, and the
 * stopped turn does not come back.
 */
test("stopping a turn runs the message that was kept, and nothing else", async ({ page, request }) => {
  await page.goto("/");
  await page.getByTestId("permission-mode").selectOption("ask");
  await page.getByTestId("instruction-input").fill("[stub:bash] list the workspace");
  await page.getByTestId("ignite-button").click();
  const approval = page.getByTestId("approval-card");
  await expect(approval).toBeVisible({ timeout: 20000 });
  await expect(page).toHaveURL(/\/chat\/.+/);
  const sessionId = new URL(page.url()).pathname.split("/").pop();

  await page.getByTestId("attachment-input").setInputFiles({
    name: "server.log",
    mimeType: "text/plain",
    buffer: Buffer.from("ERROR boom\n", "utf-8"),
  });
  await expect(page.getByTestId("attachment-chip")).toHaveAttribute("data-status", "ready");
  await page.getByTestId("instruction-input").fill("Read this log next");
  await page.getByTestId("queue-button").click();
  await expect(page.getByTestId("pending-message-queue")).toContainText("Read this log next");

  await page.reload();
  await expect(approval).toBeVisible({ timeout: 20000 });
  await expect(page.getByTestId("pending-message-queue")).toContainText("Read this log next");

  await page.getByTestId("stop-button").click();
  await expect(page.getByTestId("pending-message-queue")).toHaveCount(0);
  const taken = page.getByTestId("user-message").filter({ hasText: "Read this log next" });
  await expect(taken).toHaveCount(1);
  await expect(page.getByTestId("stop-button")).toHaveCount(0, { timeout: 20000 });
  await expect(approval).toHaveCount(0);

  const stored = await (await request.get(`${API_URL}/v1/sessions/${sessionId}`)).json();
  const roles = stored.conversation_history.map((entry: { role: string }) => entry.role);
  expect(roles.filter((role: string) => role === "user")).toHaveLength(2);
  expect(JSON.stringify(stored.conversation_history)).not.toContain("stub-ran");
});
