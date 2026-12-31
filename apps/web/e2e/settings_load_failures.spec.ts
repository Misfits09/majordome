import { test, expect, type Page } from "@playwright/test";
import { expectPartAccessible } from "./support/accessibility";
import { API_URL } from "./support/env";
import { removeOwnMissions } from "./support/missions";

test.afterEach(removeOwnMissions);

/** A list that cannot be read says so and can be read again; it never passes for an empty one. */
const LISTS: { name: string; page: string; api: string; empty: string; failure?: string; healed?: unknown; what?: string; region?: string; panel?: string }[] = [
  { name: "missions", page: "/missions", api: "/v1/missions", empty: "No mission yet" },
  { name: "session templates", page: "/missions", api: "/v1/templates", empty: "No template yet" },
  { name: "provider keys", page: "/settings/user/keys", api: "/v1/user/credentials", empty: "No keys stored." },
  { name: "spend limits", page: "/settings/org/spend", api: "/v1/admin/spend-limits", empty: "No limits: spend is not capped.", panel: "spend-limits-panel" },
  { name: "usage", page: "/settings/org/spend", api: "/v1/settings/org/usage", empty: "Nothing spent yet this month." },
  { name: "sources", page: "/settings/sources", api: "/v1/external-sources", empty: "No repository connected" },
  { name: "proposals", page: "/settings/proposals", api: "/v1/proposals", empty: "No proposals" },
  { name: "skills", page: "/settings/skills", api: "/v1/skills", empty: "No skill yet", failure: "skill-load-failed" },
  { name: "knowledge", page: "/settings/knowledge", api: "/v1/knowledge/bases", empty: "yet.", failure: "-load-failed" },
  { name: "MCP servers", page: "/settings/mcp", api: "/v1/mcp/servers", empty: "yet.", failure: "-load-failed" },
  { name: "outgoing webhooks", page: "/settings/org/automation", api: "/v1/admin/webhooks", empty: "No webhook" },
  { name: "invitations", page: "/settings/members", api: "/v1/admin/invites", empty: "No invitation", healed: { invites: [] }, what: "the invitations" },
  { name: "repository setups", page: "/settings/org/sandboxes", api: "/v1/repository-setups", empty: "No setup" },
  { name: "remembered approvals", page: "/settings/user/preferences", api: "/v1/approval-rules", empty: "None." },
  { name: "Slack bots", page: "/settings/slack", api: "/v1/admin/slack/bots", empty: "No Slack bots configured yet" },
  { name: "the GitLab token", page: "/settings/github", api: "/v1/user/credentials/gitlab", empty: "Token added", region: "GitLab" },
];

async function failing(page: Page, path: string, healed?: unknown): Promise<{ heal: () => void }> {
  let broken = true;
  await page.route(
    (url) => url.pathname === path,
    (route) => {
      if (route.request().method() !== "GET") return route.fallback();
      if (broken) return route.fulfill({ status: 500, json: { detail: "The database is away." } });
      // Some lists need a database: the in-memory stack has none, so the answer is given here.
      return healed === undefined ? route.fallback() : route.fulfill({ json: healed });
    },
  );
  return { heal: () => (broken = false) };
}

test.describe("A list that cannot be read", () => {
  for (const list of LISTS) {
    test(`${list.name}: the failure is said and Retry reads again`, async ({ page }) => {
      const api = await failing(page, list.api, list.healed);
      await page.goto(list.page);
      // Other cards of the page may have their own list, or their own trouble reading it: one per
      // team, for the teams other specs made.
      const card = list.panel
        ? page.getByTestId(list.panel)
        : list.region
          ? page.getByRole("region", { name: list.region })
          : page.locator("body");
      const failure = list.failure
        ? page.locator(`[data-testid$="${list.failure}"]`)
        : card.getByTestId("load-error").filter({ hasText: list.what ?? "" });
      await expect(failure).toBeVisible();
      await expect(card.getByText(list.empty, { exact: false })).toHaveCount(0);
      api.heal();
      await failure.getByRole("button", { name: "Retry" }).click();
      await expect(failure).toHaveCount(0);
    });
  }

  test("the runs of a mission say why they are missing", async ({ page, request }) => {
    const name = `Unread runs ${Date.now().toString(36)}`;
    const res = await request.post(`${API_URL}/v1/missions`, { data: { name, instructions: "Triage", triggers: [{ source: "webhook" }] } });
    const { id } = await res.json();
    const api = await failing(page, `/v1/missions/${id}/runs`);
    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto("/missions");
    const card = page.getByTestId("mission-item").filter({ hasText: name });
    await card.getByTestId("mission-runs-toggle").click();
    await expect(card.getByTestId("load-error")).toContainText("The database is away.");
    await expect(card.getByText("No run yet.")).toHaveCount(0);
    await expectPartAccessible(page, '[data-testid="load-error"]');
    api.heal();
    await card.getByRole("button", { name: "Retry" }).click();
    await expect(card.getByText("No run yet.")).toBeVisible();
  });
});
