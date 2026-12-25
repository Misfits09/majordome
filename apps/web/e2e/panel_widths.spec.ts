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
});
