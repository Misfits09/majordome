import { test, expect, type Page } from "@playwright/test";

const widthOfInspector = async (page: Page) =>
  (await page.locator("#telemetry-inspector-panel").boundingBox())?.width ?? 0;

async function openInspector(page: Page) {
  await page.goto("/chat/draft");
  await page.getByRole("button", { name: "Expand Right Panel (Inspector / Terminal)" }).click();
  await expect(page.locator("#telemetry-inspector-panel")).toBeVisible();
}

test.describe("Cockpit panel widths", () => {
  test("the width given to the inspector is still there after a reload", async ({ page }) => {
    await openInspector(page);
    const opened = await widthOfInspector(page);

    const separator = page.getByRole("separator", { name: "Resize the inspector" });
    const box = (await separator.boundingBox())!;
    await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2);
    await page.mouse.down();
    await page.mouse.move(box.x + 200, box.y + box.height / 2, { steps: 10 });
    await page.mouse.up();
    await expect.poll(() => widthOfInspector(page)).toBeLessThan(opened - 100);
    const narrowed = await widthOfInspector(page);

    await openInspector(page);
    await expect.poll(async () => Math.abs((await widthOfInspector(page)) - narrowed)).toBeLessThan(3);

    await separator.dblclick();
    await expect.poll(async () => Math.abs((await widthOfInspector(page)) - opened)).toBeLessThan(3);
  });

  test("a width saved by the previous cockpit is taken over", async ({ page }) => {
    // The stored form of react-resizable-panels 2, which every existing browser still holds.
    await page.addInitScript(() => {
      window.localStorage.setItem(
        "react-resizable-panels:majordome-cockpit-panels",
        JSON.stringify({ "flight-stream-panel,telemetry-inspector-panel": { expandToSizes: {}, layout: [70, 30] } }),
      );
    });
    await openInspector(page);

    const conversation = (await page.locator("#flight-stream-panel").boundingBox())!.width;
    const inspector = await widthOfInspector(page);
    expect(inspector / (conversation + inspector)).toBeCloseTo(0.3, 1);
  });

  test("the terminal is fitted again when its panel is resized", async ({ page }) => {
    await openInspector(page);
    await page.getByRole("button", { name: "Show the terminal" }).click();
    const terminal = page.getByTestId("agent-terminal");
    const screen = terminal.locator(".xterm-screen");
    await expect(screen).toBeVisible();
    /** The room left beside the terminal's columns, which a fit keeps under one column or two. */
    const unused = async () => (await terminal.boundingBox())!.width - (await screen.boundingBox())!.width;
    const separator = page.getByRole("separator", { name: "Resize the inspector" });
    const before = (await screen.boundingBox())!.width;
    await expect.poll(unused).toBeLessThan(48);

    // Widen the inspector, which holds the terminal.
    const box = (await separator.boundingBox())!;
    await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2);
    await page.mouse.down();
    await page.mouse.move(box.x - 250, box.y + box.height / 2, { steps: 10 });
    await page.mouse.up();

    await expect.poll(async () => (await screen.boundingBox())!.width).toBeGreaterThan(before + 100);
    await expect.poll(unused).toBeLessThan(48);

    // And narrow again: columns that no longer fit would be cut off.
    await separator.dblclick();
    await expect.poll(unused).toBeGreaterThanOrEqual(0);
    await expect.poll(unused).toBeLessThan(48);
  });
});

test("a closed sidebar and the chosen inspector tab are still so after a reload", async ({ page }) => {
  await openInspector(page);
  await page.getByTestId("tab-files").click();
  await page.getByRole("button", { name: "Collapse sidebar" }).click();
  await expect(page.getByTestId("session-rail")).toBeVisible();

  await page.reload();
  await expect(page.getByTestId("session-rail")).toBeVisible();
  await page.getByRole("button", { name: "Expand Right Panel (Inspector / Terminal)" }).click();
  await expect(page.getByTestId("tab-files")).toHaveAttribute("aria-selected", "true");
});
