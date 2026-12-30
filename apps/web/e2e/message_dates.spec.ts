import { test, expect } from "@playwright/test";

/** A conversation read days later says which day each message was sent. */
test("messages of another day carry their date, today's only their time", async ({ page }) => {
  await page.goto("/chat/draft");
  await page.getByTestId("instruction-input").fill("when was this");
  await page.getByTestId("ignite-button").click();
  await expect(page).toHaveURL(/\/chat\/session_.+/);
  const sent = page.getByTestId("user-message");
  await expect(sent).toContainText(/\d{1,2}:\d{2}/);
  const dated = /[A-Z][a-z]{2} \d{1,2}(, \d{4})?, \d{1,2}:\d{2}/;
  await expect(sent).not.toContainText(dated);
  await page.reload();
  await expect(sent).not.toContainText(dated);

  await page.clock.setFixedTime(new Date(Date.now() + 3 * 24 * 3600 * 1000));
  await page.reload();
  await expect(sent).toContainText(dated);
});
