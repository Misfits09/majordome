import AxeBuilder from "@axe-core/playwright";
import { test, expect, type Page } from "@playwright/test";
import { API_URL } from "./support/env";

const SESSION = "slack_bot1_D1_1.0";
const SLACK_AUTHORIZE = "https://slack.com/oauth/v2/authorize?client_id=1.2&team=T1&state=s";

async function expectNoBlockingViolations(page: Page): Promise<void> {
  const results = await new AxeBuilder({ page }).withTags(["wcag2a", "wcag2aa", "wcag21aa"]).analyze();
  expect(results.violations.filter((v) => ["serious", "critical"].includes(v.impact ?? ""))).toEqual([]);
}

/** Slack's consent page stands in for the real one: the browser only has to be sent there. */
async function catchSlack(page: Page): Promise<string[]> {
  const opened: string[] = [];
  await page.route("https://slack.com/**", async (route) => {
    opened.push(route.request().url());
    await route.fulfill({ contentType: "text/html", body: "<title>Slack</title><main>Slack consent</main>" });
  });
  return opened;
}

test.describe("connecting a Slack account", () => {
  test("from Settings, Connect Slack goes to Slack and the return says so", async ({ page }) => {
    await page.route(/\/v1\/slack\/connection$/, (route) =>
      route.fulfill({ json: { available: true, connected: false, scopes: [], missing_scopes: [] } }),
    );
    let returnTo: string | null = null;
    await page.route(/\/v1\/slack\/connect\/start/, async (route) => {
      returnTo = new URL(route.request().url()).searchParams.get("return_to");
      await route.fulfill({ json: { authorization_url: SLACK_AUTHORIZE } });
    });
    const opened = await catchSlack(page);

    await page.goto("/settings/slack");
    await page.getByTestId("slack-connect").click();

    await expect.poll(() => opened).toEqual([SLACK_AUTHORIZE]);
    expect(returnTo).toBe("/settings/slack");
    // Arrived at Slack (the stand-in): going back before that interrupts the way there.
    await page.waitForURL(SLACK_AUTHORIZE);

    await page.goto("/settings/slack?slack=failed&reason=This+Slack+workspace+is+not+the+bot%27s");
    await expect(page.getByTestId("slack-connection-panel")).toContainText("not the bot's");
  });

  test("a connected account shows who it is, and disconnecting asks first", async ({ page }) => {
    let connected = true;
    await page.route(/\/v1\/slack\/connection$/, async (route) => {
      if (route.request().method() === "DELETE") {
        connected = false;
        return route.fulfill({ json: { disconnected: true } });
      }
      return route.fulfill({
        json: connected
          ? { available: true, connected: true, slack_user_id: "U021XG96V5E", team_id: "T1", scopes: [], missing_scopes: [] }
          : { available: true, connected: false, scopes: [], missing_scopes: [] },
      });
    });

    await page.goto("/settings/slack");
    await expect(page.getByTestId("slack-connected-as")).toContainText("U021XG96V5E");
    await page.getByTestId("slack-disconnect").click();
    await page.getByTestId("confirm-dialog").getByRole("button", { name: "Disconnect" }).click();

    await expect(page.getByTestId("slack-connect")).toBeVisible();
    expect(connected).toBe(false);
  });

  test("without an OAuth client the member is told an administrator sets it up", async ({ page }) => {
    await page.route(/\/v1\/slack\/connection$/, (route) =>
      route.fulfill({ json: { available: false, connected: false, scopes: [], missing_scopes: [] } }),
    );
    await page.goto("/settings/slack");
    await expect(page.getByTestId("slack-connection-panel")).toContainText("an administrator adds");
    await expect(page.getByTestId("slack-connect")).toHaveCount(0);
  });
});

test.describe("opening a Slack guest's conversation", () => {
  async function denySession(page: Page, owner: { connect_required: boolean; slack_user_id?: string }) {
    await page.route(new RegExp(`/v1/sessions/${SESSION}\\?tail=50`), (route) =>
      route.fulfill({ status: 403, json: { detail: "Forbidden: You do not have permission to access this session" } }),
    );
    await page.route(/\/v1\/slack\/session-owner/, (route) => route.fulfill({ json: owner }));
  }

  test("offers to connect Slack and comes back to the conversation", async ({ page }) => {
    await denySession(page, { connect_required: true, slack_user_id: "U021XG96V5E" });
    let returnTo: string | null = null;
    await page.route(/\/v1\/slack\/connect\/start/, async (route) => {
      returnTo = new URL(route.request().url()).searchParams.get("return_to");
      await route.fulfill({ json: { authorization_url: SLACK_AUTHORIZE } });
    });
    const opened = await catchSlack(page);

    await page.goto(`/chat/${SESSION}`);
    await expect(page.getByTestId("session-access-prompt")).toContainText("U021XG96V5E");
    await page.getByTestId("connect-slack").click();

    await expect.poll(() => opened).toEqual([SLACK_AUTHORIZE]);
    expect(returnTo).toBe(`/chat/${SESSION}`);
  });

  test("says why when connecting cannot start", async ({ page }) => {
    await denySession(page, { connect_required: true, slack_user_id: "U1" });
    await page.route(/\/v1\/slack\/connect\/start/, (route) =>
      route.fulfill({ status: 409, json: { detail: "Connecting Slack accounts is not set up: ask an administrator." } }),
    );

    await page.goto(`/chat/${SESSION}`);
    await page.getByTestId("connect-slack").click();

    await expect(page.getByTestId("connect-slack-error")).toContainText("ask an administrator");
    await expect(page.getByTestId("connect-slack")).toBeEnabled();
  });

  test("offers nothing for a conversation that connecting would not open", async ({ page }) => {
    await denySession(page, { connect_required: false });
    await page.goto(`/chat/${SESSION}`);
    await expect(page.getByTestId("session-access-prompt")).toContainText("Ask its owner to share it");
    await expect(page.getByTestId("connect-slack")).toHaveCount(0);
  });

  for (const scheme of ["light", "dark"] as const) {
    test(`the prompt has no accessibility violations (${scheme})`, async ({ page }) => {
      await page.emulateMedia({ colorScheme: scheme });
      await denySession(page, { connect_required: true, slack_user_id: "U1" });
      await page.goto(`/chat/${SESSION}`);
      await expect(page.getByTestId("connect-slack")).toBeVisible();
      await expectNoBlockingViolations(page);
    });
  }
});

test("a mission reading two private channels and reporting in a third says so; its manager unbinds one", async ({ page, request }) => {
  const name = `Incident digest ${Date.now().toString(36)}`;
  const created = await request.post(`${API_URL}/v1/missions`, {
    data: { name, instructions: "Summarise incidents", triggers: [{ source: "schedule", schedule: "0 8 * * 1" }] },
  });
  expect(created.status()).toBe(200);
  const mission = (await created.json()) as { id: string };
  const binding = (channel: string, label: string, isPrivate: boolean) => ({
    channel,
    bot_id: "b",
    name: label,
    private: isPrivate,
    bound_by: "u",
    bound_at: 1,
  });
  let bound = [binding("G1", "incidents", true), binding("G2", "outages", true), binding("C3", "reports", false)];
  await page.route(/\/v1\/missions(\?.*)?$/, async (route) => {
    const listed = (await (await route.fetch()).json()) as { id: string }[];
    await route.fulfill({ json: listed.map((m) => (m.id === mission.id ? { ...m, slack_bindings: bound } : m)) });
  });
  let removed = "";
  await page.route(new RegExp(`/v1/missions/${mission.id}/slack-bindings/`), async (route) => {
    removed = decodeURIComponent(new URL(route.request().url()).pathname.split("/").pop() ?? "");
    const forwarded = await route.fetch();
    if (forwarded.ok()) bound = bound.filter((b) => b.channel !== removed);
    await route.fulfill({ response: forwarded });
  });

  await page.goto("/missions");
  const card = page.getByTestId("mission-item").filter({ hasText: name });
  await expect(card.getByTestId("mission-slack-bindings")).toContainText("its runs post only to them");
  await expect(card.getByTestId("mission-slack-binding")).toHaveCount(3);
  await card.getByRole("button", { name: "Unbind #outages" }).click();
  await page.getByTestId("confirm-dialog").getByRole("button", { name: "Unbind" }).click();

  await expect(card.getByTestId("mission-slack-binding")).toHaveCount(2);
  expect(removed).toBe("G2");
  await expect(card.getByTestId("mission-slack-hint")).toContainText(`bind ${mission.id}`);
});
