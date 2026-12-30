import AxeBuilder from "@axe-core/playwright";
import { expect, test } from "@playwright/test";

for (const scheme of ["light", "dark"] as const) {
  test.describe(`a catalogue that cannot be read (${scheme})`, () => {
    test.use({ colorScheme: scheme, viewport: { width: 390, height: 844 } });

    test("no agent or model is offered in its place, and they appear once it can", async ({ page }) => {
      const lists = /\/v1\/(agents|models)$/;
      await page.route(lists, (route) => route.fulfill({ status: 500, json: { detail: "down" } }));

      await page.goto("/");
      await page.getByTestId("agent-model-picker").click();
      await expect(page.getByTestId("agents-unread")).toBeVisible();
      for (const madeUp of ["Security Auditor", "Claude 3.5 Sonnet", "DeepSeek V4.1 Flash"]) {
        await expect(page.getByText(madeUp)).toHaveCount(0);
      }
      const audit = await new AxeBuilder({ page })
        .include('[data-testid="composer"]')
        .withTags(["wcag2a", "wcag2aa", "wcag21aa"])
        .analyze();
      expect(audit.violations.map((v) => v.id)).toEqual([]);

      await page.unroute(lists);
      await page.reload();
      await page.getByTestId("agent-model-picker").click();
      await expect(page.getByText("Security Auditor").first()).toBeVisible();
      await expect(page.getByTestId("agents-unread")).toHaveCount(0);
    });
  });
}
