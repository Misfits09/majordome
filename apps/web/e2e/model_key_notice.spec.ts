import { test, expect, type Page } from "@playwright/test";
import { expectPartAccessible } from "./support/accessibility";
import { asMember } from "./support/access";

/** The deterministic backend answers without keys, so the check's answer is given here. */
const keys = (page: Page, available: boolean) => page.route("**/v1/me/model-access", (route) => route.fulfill({ json: { available } }));

test("an administrator of an installation without a key is told before the first message", async ({ page }) => {
  await keys(page, false);
  await page.goto("/chat/draft");
  const notice = page.getByTestId("model-key-notice");
  await expect(notice).toContainText("No model provider key");
  await expectPartAccessible(page, '[data-testid="model-key-notice"]');
  await notice.getByRole("link", { name: "Add a provider key" }).click();
  await expect(page).toHaveURL(/\/settings\/org\/models/);
});

test("a member is told who to ask, or to bring a key when they may", async ({ page }) => {
  await keys(page, false);
  await asMember(page, []);
  await page.goto("/chat/draft");
  const notice = page.getByTestId("model-key-notice");
  await expect(notice).toContainText("Ask an administrator");
  await expect(notice.getByRole("link")).toHaveCount(0);

  await asMember(page, ["bring_own_keys"]);
  await page.reload();
  await expect(notice.getByRole("link", { name: "add your own" })).toHaveAttribute("href", "/settings/user/keys");
});

test("nothing is said when a model can answer", async ({ page }) => {
  const asked = page.waitForResponse("**/v1/me/model-access");
  await page.goto("/chat/draft");
  expect(await (await asked).json()).toEqual({ available: true });
  await expect(page.getByTestId("instruction-input")).toBeVisible();
  await expect(page.getByTestId("model-key-notice")).toHaveCount(0);
});
