import { test, expect, type Locator } from "@playwright/test";
import { routeSessionSocket } from "./support/session-socket";
import { API_URL } from "./support/env";

async function newSession(request: import("@playwright/test").APIRequestContext, title: string): Promise<string> {
  const created = await request.post(`${API_URL}/v1/sessions`, { data: { title } });
  return (await created.json()).session_id;
}

/**
 * Send a mocked live update until ``seen`` holds. The state exists only in the mocked event, so a
 * sidebar reload landing after it (slower on PostgreSQL) restores the stored state: everything a
 * test then asserts must be part of ``seen``, or a reload between the two leaves it waiting for
 * a state nobody sends again.
 */
async function emitUntil(
  socket: Awaited<ReturnType<typeof routeSessionSocket>>,
  payload: Record<string, unknown>,
  seen: () => Promise<boolean>,
): Promise<void> {
  await expect
    .poll(async () => {
      socket.emit("session_updated", payload);
      return seen().catch(() => false);
    })
    .toBe(true);
}

async function statusOf(row: Locator): Promise<string | null> {
  return row.getByTestId("session-status").getAttribute("data-status", { timeout: 1000 }).catch(() => null);
}

async function emitUntilStatus(
  socket: Awaited<ReturnType<typeof routeSessionSocket>>,
  row: Locator,
  payload: Record<string, unknown>,
  status: string,
): Promise<void> {
  await emitUntil(socket, payload, async () => (await statusOf(row)) === status);
}

test.describe("Session sidebar", () => {
  test("conversations are grouped by when they moved and can be searched", async ({ page, request }) => {
    const alpha = await newSession(request, "Alpha refund bug");
    await newSession(request, "Beta migration plan");

    await page.goto(`/chat/${alpha}`);
    const sidebar = page.getByTestId("session-sidebar");
    await expect(sidebar.getByRole("heading", { name: /^Today/ })).toBeVisible();

    await page.getByTestId("session-search").fill("refund");
    await expect(sidebar.getByTestId("session-row").filter({ hasText: "Alpha refund bug" })).toBeVisible();
    await expect(sidebar.getByText("Beta migration plan")).toHaveCount(0);

    await page.getByTestId("session-search").fill("nothing matches this");
    await expect(sidebar).toContainText("No conversation matches");
  });

  test("a session that waits on a person is surfaced and marked", async ({ page, request }) => {
    const waiting = await newSession(request, "Needs an answer");
    const socket = await routeSessionSocket(page, waiting);

    await page.goto(`/chat/${waiting}`);
    await socket.ready;
    const sidebar = page.getByTestId("session-sidebar");
    const row = sidebar.locator(`[data-testid="session-row"][data-session-id="${waiting}"]`);
    await expect(row).toBeVisible();
    const heading = sidebar.getByRole("heading", { name: /^Needs you/ });
    const chip = page.getByTestId("status-chip");
    await emitUntil(socket, { session_id: waiting, awaiting_input: "approval" }, async () => {
      const marked = (await statusOf(row)) === "needs_you" && (await heading.count()) > 0;
      return marked && (await chip.getAttribute("data-status", { timeout: 1000 })) === "needs_you";
    });

    socket.emit("session_updated", { session_id: waiting, awaiting_input: "" });
    await expect(sidebar.getByRole("heading", { name: /^Needs you/ })).toHaveCount(0);
  });

  test("a failed turn shows as failed", async ({ page, request }) => {
    const failed = await newSession(request, "Broke");
    const socket = await routeSessionSocket(page, failed);

    await page.goto(`/chat/${failed}`);
    await socket.ready;
    const sidebar = page.getByTestId("session-sidebar");
    const row = sidebar.locator(`[data-testid="session-row"][data-session-id="${failed}"]`);
    await expect(row).toBeVisible();
    await emitUntilStatus(socket, row, { session_id: failed, last_turn_status: "error" }, "failed");
  });

  test("collapsing leaves a rail with the essentials, and the context menu has the row's actions", async ({ page, request }) => {
    const id = await newSession(request, "Menu target");
    await page.goto(`/chat/${id}`);

    await page.getByRole("button", { name: "Collapse sidebar" }).click();
    await expect(page.getByTestId("session-sidebar")).toHaveCount(0);
    const rail = page.getByTestId("session-rail");
    await expect(rail).toBeVisible();
    await rail.getByRole("button", { name: "New conversation" }).click();
    await expect(page).toHaveURL(/\/chat\/draft/);
    await rail.getByRole("button", { name: "Open conversations" }).click();

    const row = page.locator(`[data-testid="session-row"][data-session-id="${id}"]`);
    await row.click({ button: "right" });
    const menu = page.getByTestId("session-context-menu");
    await expect(menu).toContainText("Pin");
    await expect(menu).toContainText("Copy link");
    await menu.getByRole("menuitem", { name: /Pin/ }).click();
    await expect(page.locator(`[data-testid="session-row"][data-session-id="${id}"]`)).toHaveAttribute("data-pinned", "true");
  });

  test("an archived conversation leaves the list at once and is found only in the Archived view", async ({ page, request }) => {
    const title = `Archive ${Date.now()}`;
    const sessionId = await newSession(request, title);
    const keep = await newSession(request, `Keep ${Date.now()}`);

    await page.goto(`/chat/${sessionId}`);
    const sidebar = page.getByTestId("session-sidebar");
    const row = sidebar.locator(`[data-testid="session-row"][data-session-id="${sessionId}"]`);
    await expect(row).toBeVisible();
    await row.hover();
    await row.getByTestId("archive-session-btn").click();
    await expect(row).toHaveCount(0);
    await expect(sidebar.locator(`[data-testid="session-row"][data-session-id="${keep}"]`)).toBeVisible();

    await sidebar.getByTestId("toggle-archived-btn").click();
    await expect(sidebar.locator(`[data-testid="session-row"][data-session-id="${sessionId}"]`)).toBeVisible();
    await expect(sidebar.locator(`[data-testid="session-row"][data-session-id="${keep}"]`)).toHaveCount(0);

    await sidebar.getByTestId("toggle-archived-btn").click();
    await expect(row).toHaveCount(0);
  });

  test("the filters other than Mine are icons that explain themselves on hover", async ({ page, request }) => {
    const sessionId = await newSession(request, "Filters");
    await page.goto(`/chat/${sessionId}`);

    const filters = page.getByRole("group", { name: "Filter conversations" });
    await expect(filters.getByRole("button", { name: "Mine" })).toHaveText("Mine");
    for (const [name, detail] of [
      ["Team", /your teams' conversations/],
      ["Shared", /shared with you/],
      ["Slack", /started from Slack/],
      ["Archived", /archived conversations/],
    ] as const) {
      const button = filters.getByRole("button", { name });
      await expect(button).toHaveText("");
      await expect(button).toHaveAttribute("title", detail);
    }
  });

  test("the sidebar opens on your own conversations, and Team and Shared list the others", async ({ page }) => {
    const byView: Record<string, { session_id: string; title: string }[]> = {
      personal: [{ session_id: "session_view_mine", title: "My own work" }],
      team: [{ session_id: "session_view_team", title: "Team mission run" }],
      shared: [{ session_id: "session_view_shared", title: "Shared by a colleague" }],
    };
    const asked: string[] = [];
    await page.route("**/v1/sessions?*", async (route) => {
      const url = new URL(route.request().url());
      if (url.searchParams.get("q")) return route.fallback();
      const view = url.searchParams.get("view") ?? "all";
      asked.push(view);
      const now = Math.floor(Date.now() / 1000);
      await route.fulfill({
        json: (byView[view] ?? []).map((s) => ({ ...s, tenant_org_id: "default_org", tenant_user_id: "u", created_at: now, updated_at: now, sandbox_status: "NON_EXISTENT", metadata: {} })),
      });
    });
    await page.goto("/");
    const sidebar = page.getByRole("complementary");
    const filters = page.getByRole("group", { name: "Filter conversations" });

    await expect(sidebar.getByText("My own work")).toBeVisible();
    await expect(sidebar.getByText("Team mission run")).toHaveCount(0);
    await expect(filters.getByTestId("sessions-view-personal")).toHaveAttribute("aria-pressed", "true");

    await filters.getByTestId("sessions-view-team").click();
    await expect(sidebar.getByText("Team mission run")).toBeVisible();
    await expect(sidebar.getByText("My own work")).toHaveCount(0);

    await filters.getByTestId("sessions-view-shared").click();
    await expect(sidebar.getByText("Shared by a colleague")).toBeVisible();

    // A second click on the pressed icon comes back to your own conversations.
    await filters.getByTestId("sessions-view-shared").click();
    await expect(sidebar.getByText("My own work")).toBeVisible();
    expect(asked).toEqual(expect.arrayContaining(["personal", "team", "shared"]));
    expect(asked).not.toContain("all");
  });
});
