import { test, expect } from "@playwright/test";
import { expectAccessible, PHONE } from "./support/accessibility";

const MESSAGE = [
  "```python",
  "def refund(total):  # <img src=x onerror=alert(1)>",
  '    return round(total, 2) if total > 0 else "nothing"',
  "```",
  "",
  "```unknownlang",
  "def not_coloured(): pass",
  "```",
].join("\n");

for (const scheme of ["light", "dark"] as const) {
  test(`code in a conversation is coloured and readable (${scheme}, phone)`, async ({ page }) => {
    await page.emulateMedia({ colorScheme: scheme });
    await page.goto("/chat/draft");
    await page.getByTestId("instruction-input").fill(MESSAGE);
    await page.getByTestId("ignite-button").click();
    await expect(page).toHaveURL(/\/chat\/session_.+/);
    await page.setViewportSize(PHONE);
    await page.reload();

    const blocks = page.getByTestId("user-message").locator("pre code");
    await expect(blocks.first().locator(".hljs-keyword").first()).toHaveText("def");
    await expect(blocks.first().locator(".hljs-string")).toHaveText('"nothing"');
    // Markup in the code is text, not markup.
    await expect(blocks.first()).toContainText("<img src=x onerror=alert(1)>");
    await expect(blocks.first().locator("img")).toHaveCount(0);
    await expect(blocks.nth(1)).toHaveText("def not_coloured(): pass");
    await expect(blocks.nth(1).locator("span")).toHaveCount(0);
    await expectAccessible(page);
  });
}
