import { test, expect } from "@playwright/test";
import { routeSessionSocket } from "./support/session-socket";
import { API_URL } from "./support/env";
import { expectPartAccessible } from "./support/accessibility";

test.describe("Provider credentials and spend limits", () => {
  test.describe.configure({ mode: "serial" });

  test("a member stores a provider key; only its fingerprint is shown; it can be removed", async ({ page }) => {
    await page.goto("/settings/user/keys");
    const panel = page.getByTestId("credentials-panel-user");
    await expect(panel.getByText("My provider keys")).toBeVisible();

    const label = `E2E member key ${Date.now()}`;
    await panel.getByLabel("Provider").selectOption("anthropic");
    await panel.getByLabel("Label").fill(label);
    await panel.getByTestId("credential-key-user").fill("sk-ant-api03-E2E-SECRET-VALUE-4321");
    await panel.getByTestId("credential-save-user").click();

    const row = panel.locator("li").filter({ hasText: label });
    await expect(row).toContainText("4321");
    await expect(page.getByText("E2E-SECRET-VALUE")).toHaveCount(0);

    await row.getByRole("button", { name: `Delete ${label}` }).click();
    await page.getByTestId("confirm-accept").click();
    await expect(row).toHaveCount(0);
  });

  test("signing in with OpenRouter goes to the provider and a failed sign-in says why", async ({ page }) => {
    await page.route("**/v1/credentials/oauth/openrouter/start**", (route) =>
      route.fulfill({ json: { authorization_url: "/settings/user/keys?signin=failed&reason=The%20sign-in%20was%20cancelled." } }),
    );
    await page.goto("/settings/user/keys");
    const panel = page.getByTestId("credentials-panel-user");
    await panel.getByRole("button", { name: "Sign in with OpenRouter" }).click();
    await expect(page).toHaveURL(/signin=failed/);
    await expect(page.getByTestId("credentials-panel-user").getByRole("alert")).toContainText("The sign-in was cancelled.");
  });

  test("a key set in the deployment's environment is shown beside the organization's own", async ({ page }) => {
    await page.route("**/v1/admin/credentials/platform", (route) =>
      route.fulfill({ json: [{ provider: "mistral", env_var: "MISTRAL_API_KEY", fingerprint: "sk-...9999" }] }),
    );
    await page.goto("/settings/org/models");
    const panel = page.getByTestId("credentials-panel-org");
    const platformRow = panel.getByTestId("platform-key-mistral");
    await expect(platformRow).toContainText("Set by operator (MISTRAL_API_KEY)");
    await expect(platformRow).toContainText("sk-...9999");

    const label = `E2E restricted key ${Date.now()}`;
    await panel.getByLabel("Label").fill(label);
    await panel.getByTestId("credential-key-org").fill("sk-org-RESTRICTED-VALUE-2468");
    await panel.getByLabel("Only for the agents I bind it to").check();
    await panel.getByTestId("credential-save-org").click();

    const row = panel.locator("li").filter({ hasText: label });
    await expect(row).toContainText("Bound agents only");
    await expect(row).not.toContainText("Default");
    await expect(page.getByText("RESTRICTED-VALUE")).toHaveCount(0);

    await row.getByRole("button", { name: `Delete ${label}` }).click();
    await page.getByTestId("confirm-accept").click();
    await expect(row).toHaveCount(0);
  });

  test("an administrator adds a spend limit and removes it", async ({ page }) => {
    await page.goto("/settings/org/spend");
    const panel = page.getByTestId("spend-limits-panel");
    const form = panel.getByTestId("spend-limit-form");
    // A warning limit on a single turn, far above what any spec spends: it cannot block other specs.
    await form.getByTestId("spend-limit-period").selectOption("turn");
    await form.getByTestId("spend-limit-amount").fill("4321");
    await form.getByLabel("Mode").selectOption("warn");
    await form.getByTestId("spend-limit-save").click();

    const row = panel.locator("tr").filter({ hasText: "$4321.00" });
    await expect(row).toContainText("Per turn");
    await expect(row).toContainText("warn");

    await row.getByRole("button", { name: /Delete the limit/ }).click();
    await page.getByTestId("confirm-accept").click();
    await expect(row).toHaveCount(0);
  });

  test("what is left this month follows a running turn's spend", async ({ page, request }) => {
    // A limit with room left shows only on a wide screen; one running low shows on any.
    await page.setViewportSize({ width: 1600, height: 900 });
    const created = await request.post(`${API_URL}/v1/sessions`, { data: { title: "Spend live" } });
    const sessionId: string = (await created.json()).session_id;
    let remaining = 10;
    await page.route(`**/v1/sessions/${sessionId}/spend`, (route) => {
      const body = { tightest: { label: "Monthly", mode: "block", remaining, amount: 10, resets_at: null, period: "month" } };
      remaining -= 1;
      return route.fulfill({ json: body });
    });
    const socket = await routeSessionSocket(page, sessionId);

    await page.goto(`/chat/${sessionId}`);
    await socket.ready;
    const chip = page.getByTestId("spend-limit-chip");
    await expect(chip).toBeVisible();
    // A turn starting is read at once; the figure must then keep moving while it runs.
    socket.emit("status_changed", { status: "running" });
    await expect(chip).toContainText("$9.00 left");
    await expect(chip).toContainText("$8.00 left", { timeout: 20_000 });
    await expect(chip).toHaveAttribute("title", /left this month/);
  });
});

test("a key is stored for a provider the list does not name", async ({ page }) => {
  await page.goto("/settings/user/keys");
  const panel = page.getByTestId("credentials-panel-user");
  const label = `Azure ${Date.now().toString(36)}`;
  await panel.getByTestId("credential-provider-user").selectOption({ label: "Other…" });
  await panel.getByTestId("credential-provider-name-user").fill("Azure");
  await panel.getByRole("textbox", { name: "Label" }).fill(label);
  await panel.getByTestId("credential-key-user").fill("not-a-real-key-000000");
  await expectPartAccessible(page, '[data-testid="credential-form-user"]');
  await panel.getByTestId("credential-save-user").click();
  const row = page.getByTestId("credentials-panel-user").getByRole("listitem").filter({ hasText: label });
  await expect(row).toBeVisible();
  await page.reload();
  await expect(row).toContainText("azure");
});
