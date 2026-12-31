import { test, expect, type APIRequestContext } from "@playwright/test";
import { API_URL } from "./support/env";

async function resetOrgSettings(request: APIRequestContext) {
  await request.put(`${API_URL}/v1/admin/settings/user_preferences`, {
    data: { config: {}, locked_keys: [] },
  });
  await request.put(`${API_URL}/v1/admin/settings/models`, { data: { config: {}, locked_keys: [] } });
  await request.put(`${API_URL}/v1/admin/settings/sandboxes`, { data: { config: {}, locked_keys: [] } });
}

test.describe("Schema-driven settings forms", () => {
  test.afterEach(async ({ request }) => {
    await resetOrgSettings(request);
  });

  test("an administrator saves model policy and it persists across a reload", async ({ page }) => {
    await page.goto("/settings/org/models");
    await page.getByTestId("settings-advanced-models").click();
    const temperature = page.getByTestId("settings-field-models-temperature");
    await expect(temperature).toBeVisible();

    await temperature.fill("0.5");
    await page.getByTestId("settings-save-all").click();
    await expect(page.getByRole("status").filter({ hasText: "All changes saved" })).toBeVisible();

    await page.reload();
    await page.getByTestId("settings-advanced-models").click();
    await expect(page.getByTestId("settings-field-models-temperature")).toHaveValue("0.5");
  });

  test("server-side validation errors are shown on the offending field", async ({ page }) => {
    await page.goto("/settings/org/models");
    await page.getByTestId("settings-advanced-models").click();
    await page.getByTestId("settings-field-models-max_tokens").fill("0");
    await page.getByTestId("settings-save-all").click();
    await expect(page.getByText(/must be at least 1/)).toBeVisible();
    await expect(page.getByRole("status").filter({ hasText: "rejected" })).toBeVisible();
  });

  test("sandbox policy is editable from the sandboxes page", async ({ page }) => {
    await page.goto("/settings/org/sandboxes");
    const memory = page.getByTestId("settings-field-sandboxes-memory_limit");
    await memory.fill("6Gi");
    await page.getByTestId("settings-save-all").click();
    await expect(page.getByRole("status").filter({ hasText: "All changes saved" })).toBeVisible();
    await page.reload();
    await expect(page.getByTestId("settings-field-sandboxes-memory_limit")).toHaveValue("6Gi");
    // The image list moved to the catalogue; a legacy key shows only while a value is stored.
    await expect(page.getByTestId("settings-field-sandboxes-default_image")).toHaveCount(0);
    await expect(page.getByTestId("settings-field-sandboxes-allowed_images")).toHaveCount(0);
  });

  test("images an earlier release allowed can be seen and removed", async ({ page, request }) => {
    const settings = `${API_URL}/v1/admin/settings/sandboxes`;
    await request.put(settings, { data: { config: { allowed_images: ["ghcr.io/example/*"] }, locked_keys: [] } });

    await page.goto("/settings/org/sandboxes");
    await page.getByTestId("settings-advanced-sandboxes").click();
    const allowed = page.getByTestId("settings-field-sandboxes-allowed_images");
    await expect(allowed).toHaveValue("ghcr.io/example/*");
    await allowed.fill("");
    await page.getByTestId("settings-save-all").click();
    await expect(page.getByRole("status").filter({ hasText: "All changes saved" })).toBeVisible();

    await page.reload();
    await page.getByTestId("settings-advanced-sandboxes").click();
    await expect(page.getByTestId("settings-field-sandboxes-memory_limit")).toBeVisible();
    await expect(allowed).toHaveCount(0);
    expect((await (await request.get(settings)).json()).config.allowed_images).toEqual([]);
  });

  test("a stored value arriving late does not overwrite what was typed", async ({ page }) => {
    // The form reads the stored values again after a save; that answer is held until the field
    // has been edited once more.
    let release: () => void = () => {};
    const held = new Promise<void>((resolve) => (release = resolve));
    let saved = false;
    let late = 0;
    await page.route("**/v1/admin/settings/sandboxes", async (route) => {
      if (route.request().method() !== "GET") {
        saved = true;
        return route.continue();
      }
      const response = await route.fetch();
      if (saved) {
        late += 1;
        await held;
      }
      await route.fulfill({ response });
    });
    await page.goto("/settings/org/sandboxes");
    const memory = page.getByTestId("settings-field-sandboxes-memory_limit");
    await memory.fill("5Gi");
    await page.getByTestId("settings-save-all").click();
    await expect.poll(() => late).toBeGreaterThan(0);
    await memory.fill("6Gi");
    const lateReply = page.waitForResponse(
      (res) => res.url().endsWith("/v1/admin/settings/sandboxes") && res.request().method() === "GET",
    );
    release();
    await lateReply;
    await expect(page.getByTestId("settings-unsaved")).toContainText("1 unsaved change");
    await expect(memory).toHaveValue("6Gi");
  });

  test("an organization can keep its sandboxes to package registries and forges", async ({ page }) => {
    await page.goto("/settings/org/governance");
    const access = page.getByTestId("settings-field-governance-network_access");
    await expect(access).toBeEnabled();
    await expect(access).toHaveValue("open");
    await access.selectOption("trusted");
    await page.getByTestId("settings-save-all").click();
    await expect(page.getByRole("status").filter({ hasText: "All changes saved" })).toBeVisible();

    await page.reload();
    await expect(access).toHaveValue("trusted");
    await access.selectOption("open");
    await page.getByTestId("settings-save-all").click();
    await expect(page.getByRole("status").filter({ hasText: "All changes saved" })).toBeVisible();
  });

  test("a redaction pattern keeps its comma, and one that could stall is refused", async ({ page }) => {
    const patterns = page.getByTestId("settings-field-governance-redaction_patterns");
    const save = page.getByTestId("settings-save-all");
    const saved = page.getByRole("status").filter({ hasText: "All changes saved" });
    await page.goto("/settings/org/governance");
    await page.getByTestId("settings-advanced-governance").click();
    await expect(patterns).toBeEnabled();
    await patterns.fill("EMP\\d{1,3}\nBUILD-\\d+");
    await save.click();
    await expect(saved).toBeVisible();

    await page.reload();
    await page.getByTestId("settings-advanced-governance").click();
    await expect(patterns).toHaveValue("EMP\\d{1,3}\nBUILD-\\d+");
    await patterns.fill("(?<=badge )\\d+");
    await save.click();
    await expect(page.getByText(/could take unbounded time/).first()).toBeVisible();
    await patterns.fill("");
    await save.click();
    await expect(saved).toBeVisible();
  });

  test("a locked member default is shown as locked on the member's page", async ({ page }) => {
    await page.goto("/settings/org");
    const memberDefault = page.getByTestId("settings-field-user_preferences-suggest_next_questions");
    // Unchecking a box that is not checked yet is a no-op that does not wait, and the form
    // shows booleans unchecked until the stored values arrive: wait for them first.
    await expect(memberDefault).toBeEnabled();
    await memberDefault.uncheck();
    await page.getByTestId("settings-lock-user_preferences-suggest_next_questions").check();
    await page.getByTestId("settings-save-all").click();
    await expect(page.getByRole("status").filter({ hasText: "All changes saved" })).toBeVisible();

    await page.goto("/settings/user/preferences");
    const field = page.getByTestId("settings-field-user_preferences-suggest_next_questions");
    await expect(field).toBeDisabled();
    await expect(field).not.toBeChecked();
    await expect(page.getByText("LOCKED BY ORG")).toBeVisible();
  });
});
