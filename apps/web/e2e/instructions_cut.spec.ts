import { test, expect, type WebSocketRoute } from "@playwright/test";

/** A repository instructions file too long to give the agent whole is said in the conversation. */
test("a cut instructions file is said in the conversation", async ({ page }) => {
  let socket: WebSocketRoute | null = null;
  await page.routeWebSocket(/\/v1\/sessions\/[^/]+\/ws/, (ws) => {
    socket = ws;
    ws.send(JSON.stringify({ type: "sync" }));
  });
  await page.goto("/");
  await page.getByTestId("instruction-input").fill("Say hello");
  await page.getByTestId("ignite-button").click();
  await expect(page).toHaveURL(/\/chat\/session_.+/, { timeout: 15000 });

  const notice = page.getByText("/workspace/api/AGENTS.md is 48 KB: the agent was given 32 KB of it.");
  // The cockpit resets session state once the snapshot loads, so the frame is re-sent until
  // the notice shows (as in the approval-gate spec).
  await expect
    .poll(
      async () => {
        (socket as WebSocketRoute | null)?.send(
          JSON.stringify({
            event_type: "instructions_cut",
            payload: { path: "/workspace/api/AGENTS.md", bytes: 49152, limit: 32768 },
          }),
        );
        return notice.count();
      },
      { timeout: 15000, intervals: [200, 400, 800, 1000] },
    )
    .toBeGreaterThan(0);
});
