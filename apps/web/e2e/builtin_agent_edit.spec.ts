import { test, expect } from "@playwright/test";

/**
 * Built-in agents are editable by an administrator for the whole organization, and can be reset
 * to what ships. The local dev identity is an administrator.
 */
test("an administrator edits the built-in agent in place and resets it", async ({ page }) => {
  try {
    await page.goto("/settings/agents");
    await page.getByTestId("agent-item-persona-general").click();
    await expect(page.getByTestId("agent-editor-title")).toHaveText("Rocky");
    await expect(page.getByTestId("agent-editor")).toContainText("persona-general");

    await page.getByLabel("Description").fill("Edited by the e2e administrator");
    const saved = page.waitForResponse(
      (res) => res.url().endsWith("/v1/agents") && res.request().method() === "POST"
    );
    await page.getByTestId("agent-save").click();
    const body = await (await saved).json();
    expect(body.id).toBe("persona-general");
    expect(body.customized).toBe(true);

    const refreshed = page.waitForResponse(
      (res) => res.url().endsWith("/v1/agents") && res.request().method() === "GET"
    );
    await page.reload();
    await refreshed;
    await page.getByTestId("agent-item-persona-general").click();
    await expect(page.getByLabel("Description")).toHaveValue("Edited by the e2e administrator");

    await page.getByRole("button", { name: /reset to default/i }).click();
    await page.getByTestId("confirm-accept").click();
    await expect(page.getByTestId("agent-editor")).toHaveCount(0);
    await page.getByTestId("agent-item-persona-general").click();
    await expect(page.getByLabel("Description")).not.toHaveValue("Edited by the e2e administrator");
    await expect(page.getByRole("button", { name: /reset to default/i })).toHaveCount(0);
  } finally {
    await page.request.delete("/v1/agents/persona-general");
  }
});

/**
 * The list starts from the shipped agents until the server's arrives: an agent opened then would
 * be edited from the shipped text, and saving it would overwrite the organization's version.
 */
test("no agent opens before the server's list arrives, and a failed load offers to retry", async ({ page }) => {
  let release: () => void = () => {};
  const held = new Promise<void>((resolve) => (release = resolve));
  let fail = false;
  await page.route(/\/v1\/agents$/, async (route) => {
    if (route.request().method() !== "GET") return route.fallback();
    if (fail) return route.fulfill({ status: 503, body: "down" });
    await held;
    const response = await route.fetch();
    const agents = (await response.json()) as { id: string; description: string }[];
    const customized = agents.map((a) => (a.id === "persona-general" ? { ...a, description: "The organization's own text" } : a));
    await route.fulfill({ response, json: customized });
  });

  await page.goto("/settings/agents");
  await expect(page.getByTestId("agent-loading")).toBeVisible();
  await expect(page.getByTestId("agent-item-persona-general")).toHaveCount(0);
  release();
  await page.getByTestId("agent-item-persona-general").click();
  await expect(page.getByLabel("Description")).toHaveValue("The organization's own text");

  fail = true;
  await page.reload();
  await expect(page.getByTestId("agent-load-failed")).toBeVisible();
  await expect(page.getByTestId("agent-item-persona-general")).toHaveCount(0);
  fail = false;
  await page.getByTestId("agent-load-failed").getByRole("button", { name: "Retry" }).click();
  await expect(page.getByTestId("agent-item-persona-general")).toBeVisible();
  await page.unrouteAll({ behavior: "ignoreErrors" });
});
