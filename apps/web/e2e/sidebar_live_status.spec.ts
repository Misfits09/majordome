import { test, expect } from "@playwright/test";
import { API_URL } from "./support/env";

test("a sidebar row follows a change to another conversation without a reload", async ({ page }) => {
  const created = await page.request.post(`${API_URL}/v1/sessions`, { data: { title: "Watched from the list" } });
  const watched = (await created.json()).session_id as string;
  const open = (await (await page.request.post(`${API_URL}/v1/sessions`, { data: { title: "Open one" } })).json())
    .session_id as string;

  // Only the sidebar socket may refresh the list from here on: any read of it fails the test.
  // The page reads it once more when that socket says it is ready.
  const caughtUp = new Promise<void>((resolve) => {
    page.on("websocket", (ws) => {
      if (!ws.url().includes("/v1/sidebar/ws")) return;
      ws.on("framereceived", ({ payload }) => {
        if (!String(payload).includes('"ready"')) return;
        void page.waitForResponse((res) => new URL(res.url()).pathname === "/v1/sessions").then(() => resolve());
      });
    });
  });
  await page.goto(`/chat/${open}`);
  await caughtUp;
  const row = page.locator(`[data-testid="session-row"][data-session-id="${watched}"]`);
  await expect(row).toHaveAttribute("data-pinned", "false");
  let listedAgain = false;
  page.on("request", (request) => {
    if (new URL(request.url()).pathname === "/v1/sessions" && request.method() === "GET") listedAgain = true;
  });

  // Changed elsewhere (another tab, a teammate, the agent): the open conversation's socket is not told.
  const pinned = await page.request.patch(`${API_URL}/v1/sessions/${watched}/flags`, { data: { is_pinned: true } });
  expect(pinned.ok()).toBe(true);

  await expect(row).toHaveAttribute("data-pinned", "true", { timeout: 4000 });
  expect(listedAgain).toBe(false);
});

test("a change heard while the list is being read is not undone by the list", async ({ page }) => {
  const created = await page.request.post(`${API_URL}/v1/sessions`, { data: { title: "Pinned meanwhile" } });
  const watched = (await created.json()).session_id as string;

  // The list is read when the page opens and again once the live connection is ready: that second
  // answer, made before the change, is held until the change has been shown.
  let release: () => void = () => {};
  const held = new Promise<void>((resolve) => (release = resolve));
  let ready = false;
  let waiting = 0;
  page.on("websocket", (ws) => {
    if (!ws.url().includes("/v1/sidebar/ws")) return;
    ws.on("framereceived", ({ payload }) => {
      if (String(payload).includes('"ready"')) ready = true;
    });
  });
  await page.route(/\/v1\/sessions\?/, async (route) => {
    const catchingUp = ready;
    const response = await route.fetch();
    if (catchingUp) {
      waiting += 1;
      await held;
    }
    await route.fulfill({ response });
  });
  await page.goto("/chat/draft");
  const row = page.locator(`[data-testid="session-row"][data-session-id="${watched}"]`);
  await expect(row).toHaveAttribute("data-pinned", "false");
  await expect.poll(() => waiting).toBeGreaterThan(0);

  const pinned = await page.request.patch(`${API_URL}/v1/sessions/${watched}/flags`, { data: { is_pinned: true } });
  expect(pinned.ok()).toBe(true);
  await expect(row).toHaveAttribute("data-pinned", "true");

  const late = page.waitForResponse((res) => new URL(res.url()).pathname === "/v1/sessions");
  release();
  await (await late).finished();
  await page.evaluate(() => new Promise((resolve) => setTimeout(resolve, 300)));
  await expect(row).toHaveAttribute("data-pinned", "true", { timeout: 1000 });
});
