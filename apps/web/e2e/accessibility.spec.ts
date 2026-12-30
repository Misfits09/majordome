import AxeBuilder from "@axe-core/playwright";
import { test, expect } from "@playwright/test";
import { expectAccessible, PHONE } from "./support/accessibility";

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
  "/settings/user/preferences",
  "/settings/github",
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

test.describe("WCAG 2.1 AA on a phone (light)", () => {
  test.use({ colorScheme: "light", viewport: PHONE });
  for (const path of PAGES) {
    test(`${path} has no serious or critical violations on a phone`, async ({ page }) => {
      await page.goto(path);
      await page.waitForLoadState("networkidle");
      await expectAccessible(page);
    });
  }
});

for (const scheme of ["light", "dark"] as const) {
  test(`a conversation list with one that needs an answer reads well (${scheme})`, async ({ page }) => {
    await page.emulateMedia({ colorScheme: scheme });
    await page.route(/\/v1\/sessions\?/, (route) =>
      route.fulfill({
        json: [
          {
            session_id: "session_waiting",
            title: "Waiting for you",
            tenant_org_id: "default_org",
            tenant_user_id: "dev_user",
            sandbox_status: "running",
            updated_at: Math.floor(Date.now() / 1000),
            metadata: { awaiting_input: "approval" },
          },
        ],
      })
    );
    await page.goto("/chat/draft");
    await expect(page.getByRole("heading", { name: /^Needs you/ })).toBeVisible();
    await page.waitForLoadState("networkidle");
    await expectAccessible(page);
  });
}

test("the account badge of a signed-in person reads well in the light theme", async ({ page }) => {
  await page.route("**/api/auth/me", (route) =>
    route.fulfill({ json: { user_id: "dev_user", name: "Ada Lovelace", email: "ada@example.invalid", org_id: "default_org", roles: ["owner"] } })
  );
  await page.emulateMedia({ colorScheme: "light" });
  await page.goto("/chat/draft");
  await expect(page.getByTestId("user-menu-trigger")).toContainText("A");
  await page.waitForLoadState("networkidle");
  await expectAccessible(page);
});
