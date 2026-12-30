import AxeBuilder from "@axe-core/playwright";
import { test, expect } from "@playwright/test";
import { API_URL } from "./support/env";

const PAGES = [
  "/",
  "/missions",
  "/settings",
  "/settings/mcp",
  "/settings/agents",
  "/settings/members",
  "/settings/agents?owner=me",
  "/settings/skills",
  "/settings/sources",
  "/settings/user/harness",
  "/settings/knowledge",
  "/settings/proposals",
  "/settings/slack",
  "/settings/chat",
  "/settings/org",
  "/settings/org/automation",
  "/settings/user",
  "/settings/user/api-tokens",
];

for (const scheme of ["light", "dark"] as const) {
  test.describe(`WCAG 2.1 AA (${scheme})`, () => {
    test.use({ colorScheme: scheme });
    for (const path of PAGES) {
      test(`${path} has no serious or critical violations`, async ({ page }) => {
        await page.goto(path);
        await page.waitForLoadState("networkidle");
        const results = await new AxeBuilder({ page }).withTags(["wcag2a", "wcag2aa", "wcag21aa"]).analyze();
        const blocking = results.violations.filter((v) => v.impact === "serious" || v.impact === "critical");
        expect(blocking.map((v) => `${v.id}: ${v.nodes.slice(0, 3).map((n) => n.target.join(" ")).join(" | ")}`)).toEqual([]);
      });
    }

    test("a member's read-only organization settings have no serious or critical violations", async ({ page }) => {
      await page.route("**/v1/me/access", (route) =>
        route.fulfill({ json: { org_id: "default_org", org_name: "Default organization", role: "member", roles: ["member"], capabilities: [] } }),
      );
      await page.goto("/settings/org");
      await expect(page.getByTestId("settings-read-only").first()).toBeVisible();
      const results = await new AxeBuilder({ page }).withTags(["wcag2a", "wcag2aa", "wcag21aa"]).analyze();
      const blocking = results.violations.filter((v) => v.impact === "serious" || v.impact === "critical");
      expect(blocking.map((v) => `${v.id}: ${v.nodes.slice(0, 3).map((n) => n.target.join(" ")).join(" | ")}`)).toEqual([]);
    });

    test("the agent tool picker, with a group open, has no serious or critical violations", async ({ page }) => {
      await page.goto("/settings/agents");
      await page.getByTestId("agent-new").click();
      await page.getByTestId("agent-section-tools").click();
      await page.getByTestId("agent-allow-all").uncheck();
      await page.getByTestId("agent-add-core").click();
      await page.getByTestId("agent-tool-group-header-git").click();
      const results = await new AxeBuilder({ page }).withTags(["wcag2a", "wcag2aa", "wcag21aa"]).analyze();
      const blocking = results.violations.filter((v) => v.impact === "serious" || v.impact === "critical");
      expect(blocking.map((v) => `${v.id}: ${v.nodes.slice(0, 3).map((n) => n.target.join(" ")).join(" | ")}`)).toEqual([]);
    });
  });
}

test.describe("mobile cockpit", () => {
  test.use({ viewport: { width: 390, height: 844 } });
  test("the cockpit does not scroll horizontally on a phone", async ({ page }) => {
    await page.goto("/");
    await page.waitForLoadState("networkidle");
    const overflow = await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth);
    expect(overflow).toBeLessThanOrEqual(0);
  });
});

// Only there while a session waits for a person, which the pages above may not show.
test("the sidebar group of sessions waiting for you is readable, light and dark", async ({ page, request }) => {
  await request.post(`${API_URL}/v1/sessions`, { data: { title: "Waiting for you" } });
  await page.route("**/v1/sessions?**", async (route) => {
    const response = await route.fetch();
    const body = await response.json();
    for (const session of (Array.isArray(body) ? body : body.sessions).slice(0, 2)) {
      session.metadata = { ...(session.metadata ?? {}), awaiting_input: true };
    }
    await route.fulfill({ response, json: body });
  });
  for (const colorScheme of ["light", "dark"] as const) {
    await page.emulateMedia({ colorScheme });
    await page.goto("/");
    await expect(page.getByRole("heading", { name: /Needs you/ })).toBeVisible({ timeout: 15000 });
    const { violations } = await new AxeBuilder({ page }).withRules(["color-contrast"]).include("aside").analyze();
    expect(violations.flatMap((v) => v.nodes.map((n) => n.failureSummary))).toEqual([]);
  }
});
