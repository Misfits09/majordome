import { test, expect, type WebSocketRoute } from "@playwright/test";
import { API_URL } from "./support/env";

/** A password changed in one tab ends the connections of the others, which hold the new cookie. */
test("open pages follow again after the sign-in was renewed in another tab", async ({ page }) => {
  const ready: Record<string, WebSocketRoute[]> = { session: [], sidebar: [] };
  const follow = (name: string, path: RegExp, first: string) =>
    page.routeWebSocket(path, (ws) => {
      ws.connectToServer().onMessage((message) => {
        ws.send(message);
        if (JSON.parse(String(message)).type === first) ready[name].push(ws);
      });
    });
  await follow("session", /\/v1\/sessions\/[^/]+\/ws/, "sync");
  await follow("sidebar", /\/v1\/sidebar\/ws/, "ready");

  const created = await page.request.post(`${API_URL}/v1/sessions`, { data: { title: "Renewed" } });
  const sessionId = (await created.json()).session_id as string;
  await page.goto(`/chat/${sessionId}`);

  for (const name of ["session", "sidebar"]) {
    await expect.poll(() => ready[name].length, { message: `the ${name} is live` }).toBeGreaterThan(0);
    const before = ready[name].length;
    await ready[name][before - 1].close({ code: 1008, reason: "Unauthorized: authentication required" });
    await expect.poll(() => ready[name].length, { message: `the ${name} is live again` }).toBeGreaterThan(before);
  }
  await expect(page.getByTestId("connection-banner")).toHaveCount(0);

  const pinned = await page.request.patch(`${API_URL}/v1/sessions/${sessionId}/flags`, { data: { is_pinned: true } });
  expect(pinned.ok()).toBe(true);
  const row = page.locator(`[data-testid="session-row"][data-session-id="${sessionId}"]`);
  await expect(row).toHaveAttribute("data-pinned", "true", { timeout: 4000 });
});
