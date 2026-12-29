import { test, expect, type Page, type WebSocketRoute } from "@playwright/test";

/** Sends one turn event until the conversation shows ``text``. */
async function eventShows(page: Page, event: { event_type: string; payload: object }, text: string) {
  let socket: WebSocketRoute | null = null;
  await page.routeWebSocket(/\/v1\/sessions\/[^/]+\/ws/, (ws) => {
    socket = ws;
    ws.send(JSON.stringify({ type: "sync" }));
  });
  await page.goto("/");
  await page.getByTestId("instruction-input").fill("Say hello");
  await page.getByTestId("ignite-button").click();
  await expect(page).toHaveURL(/\/chat\/session_.+/, { timeout: 15000 });

  const notice = page.getByText(text);
  // The cockpit resets session state once the snapshot loads, so the frame is re-sent until
  // the notice shows (as in the approval-gate spec).
  await expect
    .poll(
      async () => {
        (socket as WebSocketRoute | null)?.send(JSON.stringify(event));
        return notice.count();
      },
      { timeout: 15000, intervals: [200, 400, 800, 1000] },
    )
    .toBeGreaterThan(0);
}

/** A repository instructions file too long to give the agent whole is said in the conversation. */
test("a cut instructions file is said in the conversation", async ({ page }) => {
  await eventShows(
    page,
    {
      event_type: "instructions_cut",
      payload: { path: "/workspace/api/AGENTS.md", bytes: 49152, limit: 32768 },
    },
    "/workspace/api/AGENTS.md is 48 KB: the agent was given 32 KB of it.",
  );
});

test("a checkpoint that could not be saved is said in the conversation", async ({ page }) => {
  await eventShows(
    page,
    {
      event_type: "checkpoint_failed",
      payload: { path: "/workspace/api", reason: "timed out after 60 seconds" },
    },
    "No checkpoint could be saved of /workspace/api, so the changes that follow cannot be undone from here: timed out after 60 seconds",
  );
});
