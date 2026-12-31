import { test, expect } from "@playwright/test";
import { expectAccessibleInBothThemes, PHONE } from "./support/accessibility";
import { routeSessionSocket } from "./support/session-socket";
import { API_URL } from "./support/env";

/** A conversation in a background tab says it needs its person, or is done, in the title and a notification. */
test("the tab title and a notification say when a background turn needs you or is done", async ({ page, request, context }) => {
  await context.grantPermissions(["notifications"]);
  await page.addInitScript(() => {
    const shown: string[] = [];
    (window as unknown as { shownNotifications: string[] }).shownNotifications = shown;
    class FakeNotification {
      static permission = "granted";
      static requestPermission = async () => "granted";
      constructor(title: string) {
        shown.push(title);
      }
    }
    Object.defineProperty(window, "Notification", { value: FakeNotification });
    // The tab is in the background for the whole test.
    Object.defineProperty(document, "hidden", { get: () => true });
  });
  await request.put(`${API_URL}/v1/settings/user_preferences`, { data: { overrides: { turn_notifications: true } } });

  try {
    const created = await request.post(`${API_URL}/v1/sessions`, { data: { title: "Attention" } });
    const sessionId: string = (await created.json()).session_id;
    const socket = await routeSessionSocket(page, sessionId);
    // The person's choice is read when the conversation opens.
    const preferences = page.waitForResponse((res) => res.url().endsWith("/v1/settings/user_preferences") && res.ok());
    await page.goto(`/chat/${sessionId}`);
    await socket.ready;
    await preferences;

    socket.emit("status_changed", { status: "running", message: "Working" });
    socket.emit("approval_required", { action_id: "a1", action_type: "bash_exec", description: "ls", risk_level: "low" });
    await expect(page).toHaveTitle(/^\(!\) Needs you/);

    await page.getByTestId("approval-approve").click();
    socket.emit("status_changed", { status: "completed", message: "done", final: true });
    await expect(page).toHaveTitle(/^✓ Done/);

    await expect
      .poll(() => page.evaluate(() => (window as unknown as { shownNotifications: string[] }).shownNotifications))
      .toEqual(["Majordome needs you", "Majordome is done"]);
  } finally {
    await request.delete(`${API_URL}/v1/settings/user_preferences/turn_notifications`);
  }
});

interface FakedNotifications {
  shownNotifications: { title: string; body: string }[];
  permissionRequests: number;
}

/** A browser that has not been asked yet: it grants when asked, and keeps the grant. */
function fakeNotifications() {
  const faked = window as unknown as FakedNotifications;
  faked.shownNotifications = [];
  faked.permissionRequests = 0;
  class FakeNotification {
    static get permission() {
      return localStorage.getItem("faked-permission") ?? "default";
    }
    static requestPermission = async () => {
      faked.permissionRequests += 1;
      localStorage.setItem("faked-permission", "granted");
      return "granted";
    };
    constructor(title: string, options: { body: string }) {
      faked.shownNotifications.push({ title, body: options.body });
    }
  }
  Object.defineProperty(window, "Notification", { value: FakeNotification });
}

test("the browser is asked when notifications are switched on, and a turn elsewhere notifies", async ({ page, request }) => {
  await page.addInitScript(fakeNotifications);
  const faked = <T>(read: (w: FakedNotifications) => T) =>
    page.evaluate(`(${read.toString()})(window)`) as Promise<T>;
  const create = async (title: string): Promise<string> =>
    (await (await request.post(`${API_URL}/v1/sessions`, { data: { title } })).json()).session_id;

  try {
    await page.goto("/settings/user/preferences");
    const option = page.getByLabel("Browser notifications");
    await expect(option).toBeEnabled();
    expect(await faked((w) => w.permissionRequests)).toBe(0);
    await option.check();
    await expect(page.getByTestId("notification-permission")).toHaveText("This browser shows them.");
    expect(await faked((w) => w.permissionRequests)).toBe(1);
    await page.getByTestId("settings-save-all").click();
    await expect(page.getByText("Notifications saved.")).toBeVisible();
    await page.reload();
    await expect(option).toBeChecked();
    await expect(page.getByTestId("notification-permission")).toHaveText("This browser shows them.");
    await page.setViewportSize(PHONE);
    await expectAccessibleInBothThemes(page);
    await page.setViewportSize({ width: 1280, height: 720 });

    // A browser that was never asked, with the option already on, offers to ask.
    await page.evaluate(() => localStorage.removeItem("faked-permission"));
    await page.reload();
    await page.getByRole("button", { name: "Allow notifications" }).click();
    await expect(page.getByTestId("notification-permission")).toHaveText("This browser shows them.");

    const here = await create("Looked at");
    const elsewhere = await create("Running elsewhere");
    const listed = page.waitForEvent("websocket", (socket) => socket.url().includes("/v1/sidebar/ws"));
    await page.goto(`/chat/${here}`);
    await (await listed).waitForEvent("framereceived");
    await request.post(`${API_URL}/v1/sessions/${elsewhere}/turns`, { data: { prompt: "hello" } });

    await expect
      .poll(() => faked((w) => w.shownNotifications))
      .toEqual([{ title: "Majordome is done", body: "Running elsewhere: The turn finished." }]);
  } finally {
    await request.delete(`${API_URL}/v1/settings/user_preferences/turn_notifications`);
  }
});

test("several tabs tell the person once, and not of a conversation one of them shows", async ({ page, request, context }) => {
  await context.addInitScript(fakeNotifications);
  await context.addInitScript(() => localStorage.setItem("faked-permission", "granted"));
  const create = async (title: string): Promise<string> =>
    (await (await request.post(`${API_URL}/v1/sessions`, { data: { title } })).json()).session_id;
  await request.put(`${API_URL}/v1/settings/user_preferences`, { data: { overrides: { turn_notifications: true } } });

  try {
    const [watched, other, nowhere] = [await create("Watched"), await create("Other"), await create("Open nowhere")];
    const tabs = [page, await context.newPage()];
    for (const [index, sessionId] of [watched, other].entries()) {
      const listed = tabs[index].waitForEvent("websocket", (socket) => socket.url().includes("/v1/sidebar/ws"));
      await tabs[index].goto(`/chat/${sessionId}`);
      await (await listed).waitForEvent("framereceived");
    }
    const shown = async () =>
      (await Promise.all(tabs.map((tab) => tab.evaluate(() => (window as unknown as FakedNotifications).shownNotifications)))).flat();
    const run = async (sessionId: string) => {
      await request.post(`${API_URL}/v1/sessions/${sessionId}/turns`, { data: { prompt: "hello" } });
      await expect
        .poll(async () => (await (await request.get(`${API_URL}/v1/sessions/${sessionId}`)).json()).metadata.last_turn_status)
        .toBe("completed");
    };

    // The watched one first: a notification for it would be there before the next one's.
    await run(watched);
    await run(nowhere);

    await expect.poll(shown).toEqual([{ title: "Majordome is done", body: "Open nowhere: The turn finished." }]);
    // Long enough for a second tab to have spoken too.
    await page.waitForTimeout(500);
    expect(await shown()).toHaveLength(1);
  } finally {
    await request.delete(`${API_URL}/v1/settings/user_preferences/turn_notifications`);
  }
});

test("a person switches off the Slack message sent while they are away", async ({ page, request }) => {
  const reset = () => request.delete(`${API_URL}/v1/settings/user_preferences/slack_when_away`);
  await reset();
  try {
    await page.goto("/settings/user/preferences");
    const away = page.getByLabel("Slack message while away");
    await expect(away).toBeChecked();
    await away.uncheck();
    await page.getByTestId("settings-save-all").click();
    await expect(page.getByRole("status").filter({ hasText: "All changes saved" })).toBeVisible();
    await page.reload();
    await expect(away).not.toBeChecked();
    const held = await (await request.get(`${API_URL}/v1/settings/user_preferences`)).json();
    expect(held.effective.slack_when_away).toBe(false);
    await page.setViewportSize(PHONE);
    await expectAccessibleInBothThemes(page);
  } finally {
    await reset();
  }
});
