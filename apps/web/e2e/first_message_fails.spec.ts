import { test, expect } from "@playwright/test";

/**
 * A first message the server could not take used to look sent: the page stayed empty, said "Ready",
 * and the text was gone.
 */
for (const { name, status, body, says } of [
  { name: "a server error", status: 500, body: "oops", says: "the server answered with an error (500)" },
  { name: "a refusal", status: 429, body: JSON.stringify({ detail: "Spend limit reached" }), says: "Spend limit reached" },
  { name: "a sign-in that ended", status: 401, body: JSON.stringify({ detail: "Authentication required" }), says: "Sign in again" },
]) {
  test(`after ${name}, the first message is back in the box with the reason`, async ({ page }) => {
    let refuse = true;
    await page.route(/\/v1\/sessions$/, async (route) => {
      if (route.request().method() !== "POST" || !refuse) return route.continue();
      await route.fulfill({ status, body, contentType: "application/json" });
    });
    await page.goto("/chat/draft");
    const input = page.getByTestId("instruction-input");
    await input.fill("Explain this project");
    await page.getByTestId("ignite-button").click();

    await expect(page.getByRole("alert").filter({ hasText: "Your message was not sent" })).toContainText(says);
    await expect(input).toHaveValue("Explain this project");
    await expect(page.getByTestId("user-message")).toHaveCount(0);

    refuse = false;
    await page.getByTestId("ignite-button").click();
    await expect(page).toHaveURL(/\/chat\/session_/);
    await expect(page.getByTestId("user-message").filter({ hasText: "Explain this project" })).toHaveCount(1);
    await expect(page.getByText("Your message was not sent")).toHaveCount(0);
  });
}
