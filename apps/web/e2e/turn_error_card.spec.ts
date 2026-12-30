import { test, expect } from "@playwright/test";
import { asMember } from "./support/access";
import { expectPartAccessible } from "./support/accessibility";
import { routeSessionSocket } from "./support/session-socket";
import { API_URL } from "./support/env";

/** A failed turn is a card where it happened, with Retry, another model, and the setting to fix. */
test("a provider failure offers retry, another model and the model settings", async ({ page, request }) => {
  const created = await request.post(`${API_URL}/v1/sessions`, { data: { title: "Failure" } });
  const sessionId: string = (await created.json()).session_id;
  await request.post(`${API_URL}/v1/dev/sessions/${sessionId}/transcript`, {
    data: { messages: [{ role: "user", content: "Summarise the repository" }] },
  });
  const socket = await routeSessionSocket(page, sessionId);
  await page.goto(`/chat/${sessionId}`);
  await socket.ready;
  await expect(page.getByTestId("flight-log-stream")).toContainText("Summarise the repository");

  socket.emit("error", { error: "AuthenticationError: invalid api key", error_kind: "provider" });
  const card = page.getByTestId("turn-error-card");
  await expect(card).toBeVisible();
  await expect(card).toHaveAttribute("data-error-kind", "provider");
  await expect(card.getByTestId("turn-error-settings")).toHaveAttribute("href", "/settings/org/models");

  await card.getByTestId("turn-error-retry").click();
  await expect
    .poll(() => socket.sent.some((frame) => JSON.stringify(frame).includes("Summarise the repository")))
    .toBe(true);
});

test("one failed turn is shown once, as the card", async ({ page, request }) => {
  const created = await request.post(`${API_URL}/v1/sessions`, { data: { title: "Once" } });
  const sessionId: string = (await created.json()).session_id;
  const socket = await routeSessionSocket(page, sessionId);
  await page.goto(`/chat/${sessionId}`);
  await socket.ready;

  // What the server sends for one refused key: the engine's status, the error, the closing status.
  const refusal = "anthropic refused the credentials (invalid x-api-key)";
  socket.emit("status_changed", { status: "error", error: refusal });
  socket.emit("error", { error: refusal, error_kind: "provider" });
  socket.emit("status_changed", { status: "error", message: `The turn failed: ${refusal}`, final: true });
  // Shown after them, so all three have been applied when it is there.
  socket.emit("post_failure_synthesis", { turns_taken: 3, reason: "Marker" });

  await expect(page.getByText(/Marker after 3 steps/)).toBeVisible();
  await expect(page.getByTestId("turn-error-card")).toHaveCount(1);
  await expect(page.getByTestId("flight-log-stream").getByText(/invalid x-api-key/)).toHaveCount(1);
});

test("an internal failure offers retry but no settings", async ({ page, request }) => {
  const created = await request.post(`${API_URL}/v1/sessions`, { data: { title: "Internal" } });
  const sessionId: string = (await created.json()).session_id;
  const socket = await routeSessionSocket(page, sessionId);
  await page.goto(`/chat/${sessionId}`);
  await socket.ready;

  socket.emit("error", { error: "KeyError: 'session'", error_kind: "internal" });
  const card = page.getByTestId("turn-error-card");
  await expect(card).toBeVisible();
  await expect(card.getByTestId("turn-error-settings")).toHaveCount(0);
});

test("a member is told who can fix it instead of being sent to a page they cannot open", async ({ page, request }) => {
  const created = await request.post(`${API_URL}/v1/sessions`, { data: { title: "Member failure" } });
  const sessionId: string = (await created.json()).session_id;
  await asMember(page);
  const socket = await routeSessionSocket(page, sessionId);
  await page.goto(`/chat/${sessionId}`);
  await socket.ready;
  socket.emit("error", { error: "AuthenticationError: invalid api key", error_kind: "provider" });
  const card = page.getByTestId("turn-error-card");
  await expect(card.getByTestId("turn-error-ask")).toContainText("Ask an administrator");
  await expect(card.getByTestId("turn-error-settings")).toHaveCount(0);
  await expectPartAccessible(page, '[data-testid="turn-error-card"]');
});
