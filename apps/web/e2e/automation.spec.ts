import { test, expect } from "@playwright/test";

test.describe("Automation: outbound webhooks", () => {
  test.describe.configure({ mode: "serial" });

  test("the Automation page keeps only outbound webhooks and points to Missions", async ({ page }) => {
    await page.goto("/settings/org/automation");
    await expect(page.getByTestId("triggers-panel")).toHaveCount(0);
    await expect(page.getByTestId("webhooks-panel")).toBeVisible();
    const note = page.getByTestId("automation-missions-note");
    await expect(note).toContainText("is now a mission");
    await note.getByRole("link", { name: "Open Missions" }).click();
    await expect(page).toHaveURL(/\/missions$/);
  });

  test("a webhook that is not https is refused with the reason", async ({ page }) => {
    await page.goto("/settings/org/automation");
    const panel = page.getByTestId("webhooks-panel");
    await expect(panel.getByRole("heading", { name: "Outbound webhooks" })).toBeVisible();
    await page.route("**/v1/admin/webhooks", async (route) => {
      if (route.request().method() === "POST") {
        await route.fulfill({ status: 422, json: { detail: "A webhook URL starts with https://." } });
      } else {
        await route.continue();
      }
    });
    await panel.getByTestId("webhook-url").fill("https://hooks.example.com/majordome");
    await panel.getByTestId("webhook-add").click();
    await expect(panel.getByRole("alert")).toContainText("https://");
  });

  test("a webhook can report the turns a person stopped, and those that wait for one", async ({ page }) => {
    let asked: string[] = [];
    await page.route("**/v1/admin/webhooks", async (route) => {
      if (route.request().method() === "POST") asked = route.request().postDataJSON().events;
      await route.fulfill({ json: { webhooks: [] } });
    });
    await page.goto("/settings/org/automation");
    const panel = page.getByTestId("webhooks-panel");
    await panel.getByTestId("webhook-url").fill("https://hooks.example.com/stopped");
    await panel.getByLabel("A person stopped a turn").check();
    await panel.getByLabel("A turn waits for a person").check();
    await panel.getByTestId("webhook-add").click();
    await expect.poll(() => asked).toEqual(["turn.completed", "turn.failed", "turn.cancelled", "turn.needs_input"]);
  });

  test("a new webhook shows its signing secret once", async ({ page }) => {
    await page.route("**/v1/admin/webhooks", async (route) => {
      if (route.request().method() === "POST") {
        await route.fulfill({
          status: 201,
          json: {
            id: "owh_1",
            url: "https://hooks.example.com/majordome",
            events: ["turn.completed"],
            description: "",
            enabled: true,
            secret_fingerprint: "whs...abcd",
            secret: "whsec_E2E_SHOWN_ONCE",
          },
        });
      } else {
        await route.fulfill({ json: { webhooks: [] } });
      }
    });
    await page.goto("/settings/org/automation");
    const panel = page.getByTestId("webhooks-panel");
    await panel.getByTestId("webhook-url").fill("https://hooks.example.com/majordome");
    await panel.getByTestId("webhook-add").click();
    await expect(panel.getByTestId("webhook-secret")).toContainText("whsec_E2E_SHOWN_ONCE");
  });

  test("a failing webhook's delivery is shown, its webhook repaired and the report sent again", async ({ page }) => {
    // The receiver is on the internet: the API's answers about it are given here.
    const hook = {
      id: "owh_1",
      url: "https://hooks.example.com/broken",
      events: ["turn.completed"],
      description: "",
      enabled: true,
      secret_fingerprint: "whs...abcd",
    };
    const report = { id: "od_1", event: "turn.completed", status: "failed", attempts: 6, last_error: "HTTP 503", created_at: 1_700_000_000 };
    const changes: unknown[] = [];
    await page.route("**/v1/admin/webhooks**", async (route) => {
      const request = route.request();
      const path = new URL(request.url()).pathname.replace("/v1/admin/webhooks", "");
      if (request.method() === "PATCH") {
        const change = request.postDataJSON();
        changes.push(change);
        Object.assign(hook, change);
        await route.fulfill({ json: hook });
      } else if (path.endsWith("/resend")) {
        Object.assign(report, { status: "delivered", attempts: 1, last_error: "" });
        await route.fulfill({ json: report });
      } else if (path.endsWith("/deliveries")) {
        await route.fulfill({ json: { deliveries: [report] } });
      } else if (path.endsWith("/secret")) {
        await route.fulfill({ json: { ...hook, secret: "whsec_E2E_ROTATED" } });
      } else {
        await route.fulfill({ json: { webhooks: [hook] } });
      }
    });
    await page.goto("/settings/org/automation");
    const item = page.getByTestId("webhook-item");
    await item.getByTestId("webhook-deliveries").click();
    const delivery = item.getByTestId("webhook-delivery");
    await expect(delivery).toContainText("failed");
    await expect(delivery).toContainText("HTTP 503");

    await item.getByTestId("webhook-edit").click();
    const panel = page.getByTestId("webhooks-panel");
    await expect(panel.getByTestId("webhook-url")).toHaveValue("https://hooks.example.com/broken");
    await panel.getByTestId("webhook-url").fill("https://hooks.example.com/fixed");
    await panel.getByRole("button", { name: "Save changes" }).click();
    await expect(item).toContainText("https://hooks.example.com/fixed");

    await item.getByTestId("webhook-rotate").click();
    await page.getByRole("alertdialog").getByRole("button", { name: "New secret" }).click();
    await expect(panel.getByTestId("webhook-secret")).toContainText("whsec_E2E_ROTATED");

    await delivery.getByRole("button", { name: "Resend" }).click();
    await expect(item.getByRole("status")).toHaveText("Delivered.");
    await expect(delivery).toContainText("delivered");

    await item.getByTestId("webhook-switch").click();
    await expect(item.getByTestId("webhook-test")).toBeDisabled();
    expect(changes).toEqual([{ url: "https://hooks.example.com/fixed", events: ["turn.completed"] }, { enabled: false }]);
  });
});
