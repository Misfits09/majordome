import { test, expect } from "@playwright/test";
import { expectAccessibleInBothThemes, PHONE } from "./support/accessibility";
import { API_URL } from "./support/env";

/** A conversation the page cannot get says so: it does not load for ever, or go quiet. */

test("a conversation that cannot be read says so and opens on Retry", async ({ page, request }) => {
  const created = await request.post(`${API_URL}/v1/sessions`, { data: { title: "Hard to open" } });
  const sessionId: string = (await created.json()).session_id;
  let down = true;
  await page.route(`**/v1/sessions/${sessionId}?tail=50`, (route) =>
    down ? route.fulfill({ status: 500, json: { detail: "boom" } }) : route.fallback()
  );
  await page.routeWebSocket(new RegExp(`/v1/sessions/${sessionId}/ws`), (ws) => {
    if (down) void ws.close({ code: 1011 });
    else ws.connectToServer();
  });
  await page.setViewportSize(PHONE);

  await page.goto(`/chat/${sessionId}`);
  const failure = page.getByTestId("session-open-failed");
  await expect(failure).toContainText("did not open");
  await expectAccessibleInBothThemes(page);

  down = false;
  await failure.getByRole("button", { name: "Retry" }).click();
  await expect(failure).toHaveCount(0);
  await expect(page.getByTestId("instruction-input")).toBeEnabled();
  await page.reload();
  await expect(page.getByTestId("instruction-input")).toBeEnabled();
  await expect(failure).toHaveCount(0);
});

test("a live connection that never opens is announced", async ({ page, request }) => {
  const created = await request.post(`${API_URL}/v1/sessions`, { data: { title: "Never live" } });
  const sessionId: string = (await created.json()).session_id;
  await page.routeWebSocket(new RegExp(`/v1/sessions/${sessionId}/ws`), (ws) => void ws.close({ code: 1011 }));

  await page.goto(`/chat/${sessionId}`);
  // The conversation itself was read: only what would arrive live is missing.
  await expect(page.getByTestId("connection-banner")).toContainText("Reconnecting");
  await expect(page.getByTestId("session-open-failed")).toHaveCount(0);
});
