import { test, expect } from "@playwright/test";
import { expectPartAccessible } from "./support/accessibility";
import { API_URL } from "./support/env";

test.describe("Settings: one save bar, search and grouped fields", () => {
  test.afterEach(async ({ request }) => {
    await request.delete(`${API_URL}/v1/settings/user_preferences`);
    await request.put(`${API_URL}/v1/admin/settings/budgets`, { data: { config: {}, locked_keys: [] } });
  });

  test("edits across several sections are saved or discarded together", async ({ page }) => {
    await page.goto("/settings/user/preferences");
    const suggest = page.getByTestId("settings-field-user_preferences-suggest_next_questions");
    const notify = page.getByTestId("settings-field-notify-user_preferences-turn_notifications");
    await expect(suggest).toBeEnabled();
    await expect(notify).toBeEnabled();
    await expect(page.getByTestId("settings-save-bar")).toBeHidden();
    const [suggestBefore, notifyBefore] = [await suggest.isChecked(), await notify.isChecked()];

    await suggest.setChecked(!suggestBefore);
    await notify.setChecked(!notifyBefore);

    await expect(page.getByTestId("settings-unsaved")).toContainText("2 unsaved changes");
    await expect(page.getByTestId("settings-unsaved")).toContainText("in 2 sections");
    // One button saves the whole page: no section has a Save of its own.
    await expect(page.getByRole("button", { name: /^save$/i })).toHaveCount(0);
    await expect(page.getByTestId("settings-save-all")).toHaveCount(1);

    await page.getByTestId("settings-discard-all").click();
    await expect(suggest).toBeChecked({ checked: suggestBefore });
    await expect(page.getByTestId("settings-save-bar")).toBeHidden();

    await suggest.setChecked(!suggestBefore);
    await notify.setChecked(!notifyBefore);
    await page.getByTestId("settings-save-all").click();
    await expect(page.getByRole("status").filter({ hasText: "All changes saved" })).toBeVisible();

    await page.reload();
    await expect(suggest).toBeChecked({ checked: !suggestBefore });
    await expect(notify).toBeChecked({ checked: !notifyBefore });
  });

  test("a number shows what it counts and a changed value can go back to its default", async ({ page }) => {
    await page.goto("/settings/org/spend");
    const field = page.getByTestId("settings-field-budgets-max_turn_cost_usd");
    await expect(field).toBeEnabled();
    await expect(field.locator("xpath=..")).toContainText("USD");

    await field.fill("99");
    await page.getByTestId("settings-default-budgets-max_turn_cost_usd").click();
    await expect(field).toHaveValue("15");
  });

  test("saving one setting leaves the rest on the default, and it can be sent back to it", async ({ page, request }) => {
    const settings = `${API_URL}/v1/admin/settings/budgets`;
    const stored = async () => {
      const { provenance } = (await (await request.get(settings)).json()) as { provenance: Record<string, { source: string }> };
      return Object.keys(provenance).filter((key) => provenance[key].source === "org").sort();
    };
    const before = await stored();
    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto("/settings/org/spend");
    const field = page.getByTestId("settings-field-budgets-max_turn_cost_usd");
    await expect(field).toBeEnabled();
    await field.fill("42");
    await page.getByTestId("settings-save-all").click();
    await expect(page.getByRole("status").filter({ hasText: "All changes saved" })).toBeVisible();
    expect(await stored()).toEqual([...new Set([...before, "max_turn_cost_usd"])].sort());

    await page.reload();
    await expect(field).toHaveValue("42");
    await page.getByTestId("settings-default-budgets-max_turn_cost_usd").click();
    await expect(page.getByTestId("settings-reverted-budgets-max_turn_cost_usd")).toBeVisible();
    await expectPartAccessible(page, '[data-testid="settings-form-budgets"]');
    await page.getByTestId("settings-save-all").click();
    await expect(page.getByRole("status").filter({ hasText: "All changes saved" })).toBeVisible();
    await page.reload();
    await expect(field).toHaveValue("15");
    await expect(page.getByTestId("settings-inheritance-budgets-max_turn_cost_usd").locator("[data-provenance]")).toHaveAttribute("data-provenance", "default");
    expect(await stored()).toEqual(before.filter((key) => key !== "max_turn_cost_usd"));
  });

  test("a save keeps what another administrator changed since the page was opened", async ({ page, request }) => {
    const settings = `${API_URL}/v1/admin/settings/budgets`;
    await page.goto("/settings/org/spend");
    const cost = page.getByTestId("settings-field-budgets-max_turn_cost_usd");
    await expect(cost).toBeEnabled();

    const other = await request.put(settings, { data: { config: { max_continuations: 7 }, locked_keys: [] } });
    expect(other.ok()).toBeTruthy();

    await cost.fill("12");
    await page.getByTestId("settings-save-all").click();
    await expect(page.getByRole("status").filter({ hasText: "All changes saved" })).toBeVisible();

    const { config } = await (await request.get(settings)).json();
    expect([config.max_turn_cost_usd, config.max_continuations]).toEqual([12, 7]);
  });

  test("a setting is found by what it does and the page scrolls to it", async ({ page }) => {
    await page.goto("/settings/user/profile");
    await page.getByTestId("settings-search-open").click();
    await page.getByTestId("settings-search-input").fill("max_turn_cost");

    await expect(page.getByTestId("settings-search-dialog")).toContainText("Spend");
    await page.keyboard.press("Enter");

    await expect(page).toHaveURL(/\/settings\/org\/spend#setting-budgets-max_turn_cost_usd/);
    await expect(page.getByTestId("settings-field-budgets-max_turn_cost_usd")).toBeVisible();
  });

  test("the navigation is grouped by topic", async ({ page }) => {
    await page.goto("/settings/user/profile");
    for (const group of ["Build", "Resources", "Governance", "You"]) {
      await expect(page.getByRole("navigation", { name: group })).toBeVisible();
    }
    const build = page.getByRole("navigation", { name: "Build" });
    for (const name of ["Agents", "Skills", "MCP servers", "Knowledge bases"]) {
      await expect(build.getByRole("link", { name, exact: true })).toBeVisible();
    }
    const you = page.getByRole("navigation", { name: "You" });
    for (const name of ["Profile", "Preferences", "Git identity", "API tokens"]) {
      await expect(you.getByRole("link", { name, exact: true })).toBeVisible();
    }
    const governance = page.getByRole("navigation", { name: "Governance" });
    for (const name of ["Members & teams", "Spend & usage", "Automation", "Audit log"]) {
      await expect(governance.getByRole("link", { name: new RegExp(`^${name}`) })).toBeVisible();
    }
    // One Agents page: personal agents are no longer a page of their own.
    await expect(page.getByRole("link", { name: "My agents", exact: true })).toHaveCount(0);
  });
});

test("the memory half-life shows the value in force, and another one is kept", async ({ page }) => {
  const url = "/settings/org/governance#setting-memory-decay_half_life_days";
  await page.goto(url);
  const field = page.getByTestId("settings-field-memory-decay_half_life_days");
  await expect(field).toBeEnabled();
  await expect(field).toHaveValue("30");

  await field.fill("90");
  await page.getByTestId("settings-save-all").click();
  await expect(page.getByText("All changes saved.")).toBeVisible();
  await page.reload();
  await expect(field).toHaveValue("90");

  await page.getByTestId("settings-default-memory-decay_half_life_days").click();
  await expect(field).toHaveValue("30");
  await page.getByTestId("settings-save-all").click();
  await expect(page.getByText("All changes saved.")).toBeVisible();
  await page.reload();
  await expect(field).toHaveValue("30");
});
