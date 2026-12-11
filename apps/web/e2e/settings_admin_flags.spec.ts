import { test, expect } from "@playwright/test";
import { asMember } from "./support/access";

/** Administrators see which settings are theirs alone: they apply to every member. */
test("admin-only settings are flagged for administrators too", async ({ page }) => {
  await page.goto("/settings/github");

  const nav = page.getByRole("link", { name: /Members & teams/ });
  await expect(nav.getByTestId("nav-admin-only")).toHaveText("Admin");
  await expect(page.getByRole("link", { name: /^Profile/ }).getByTestId("nav-admin-only")).toHaveCount(0);
  // Every member links their own Slack account there: not an administrator's page.
  await expect(page.getByRole("link", { name: /^Slack/ }).getByTestId("nav-admin-only")).toHaveCount(0);

  // Signing with a member's own key is an organization choice; the member section says where.
  await expect(page.getByTestId("git-signing-mode-note")).toContainText("member_gpg");

  await page.goto("/settings/slack");
  await expect(page.getByText("Admin only · whole organization").first()).toBeVisible();
});

test("a member finds Slack under Resources, links their account, and sees no bots", async ({ page }) => {
  await asMember(page);
  await page.goto("/settings/user/profile");

  const integrations = page.getByRole("navigation", { name: "Resources" });
  await expect(integrations.getByRole("link", { name: /^Slack/ })).toBeVisible();
  // Administrators' pages are hidden from members, not dimmed.
  await expect(page.getByRole("link", { name: /Members & teams/ })).toHaveCount(0);

  await integrations.getByRole("link", { name: /^Slack/ }).click();
  await expect(page).toHaveURL(/\/settings\/slack$/);
  await expect(page.getByTestId("slack-connection-panel")).toBeVisible();
  await expect(page.getByTestId("slack-bots-admin-only")).toBeVisible();
  await expect(page.getByTestId("new-bot-button")).toHaveCount(0);
  await expect(page.getByTestId("slack-workspace-binding")).toHaveCount(0);
});

/** In a narrow window the list and the editor stack: neither overlaps the other or leaves the page. */
test("/settings/knowledge: the list and the editor fit a narrow window", async ({ page }) => {
  // Narrow enough that the navigation leaves the content column little room.
  await page.setViewportSize({ width: 820, height: 800 });
  await page.goto("/settings/knowledge");

  const list = page.getByTestId("kb-list");
  const detail = page.getByTestId("kb-detail");
  await expect(page.getByTestId("kb-new")).toBeVisible();
  await expect(detail).toBeVisible();

  const [listBox, detailBox] = [await list.boundingBox(), await detail.boundingBox()];
  expect(detailBox!.y).toBeGreaterThanOrEqual(listBox!.y + listBox!.height);
  const overflow = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
  expect(overflow).toBeLessThanOrEqual(0);
});

/** An administrator never sees "Read-only" flash while their access is still loading. */
test("/settings/org: an administrator is not told the settings are read-only while access loads", async ({ page }) => {
  let release: () => void = () => {};
  const held = new Promise<void>((resolve) => (release = resolve));
  await page.route("**/v1/me/access", async (route) => {
    await held;
    await route.fallback();
  });
  await page.goto("/settings/org");
  await expect(page.getByTestId("settings-form-general")).toBeVisible();
  await expect(page.getByTestId("settings-read-only")).toHaveCount(0);
  release();
  await page.waitForLoadState("networkidle");
  await expect(page.getByTestId("settings-read-only")).toHaveCount(0);
});
