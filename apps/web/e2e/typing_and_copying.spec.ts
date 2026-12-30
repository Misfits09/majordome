import { test, expect, type Page } from "@playwright/test";
import { expectAccessibleInBothThemes, PHONE } from "./support/accessibility";
import { API_URL } from "./support/env";

/** Keys and copies on the machines people really use: an input method, a site over plain HTTP. */

async function newSession(page: Page, title: string): Promise<string> {
  const created = await page.request.post(`${API_URL}/v1/sessions`, { data: { title } });
  return (await created.json()).session_id;
}

const composingKey = { key: "Enter", bubbles: true, cancelable: true, isComposing: true };

test("the Enter that accepts a composed word sends and saves nothing", async ({ page }) => {
  await page.goto(`/chat/${await newSession(page, "Composed title")}`);
  const composer = page.getByTestId("instruction-input");
  await composer.fill("こんにちは");
  await composer.dispatchEvent("keydown", composingKey);
  await expect(composer).toHaveValue("こんにちは");
  await expect(page.getByTestId("user-message")).toHaveCount(0);

  const row = page.getByTestId("session-sidebar").getByTestId("session-row").filter({ hasText: "Composed title" }).first();
  // The menu closes on any scroll, and in a long list the row has to be brought into view: that
  // scroll is over before the right click.
  await row.scrollIntoViewIfNeeded();
  await page.evaluate(() => new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(done))));
  await row.click({ button: "right" });
  await page.getByTestId("rename-session").click();
  const rename = page.getByTestId("session-rename-input");
  await rename.fill("未完");
  await rename.dispatchEvent("keydown", composingKey);
  await rename.dispatchEvent("keydown", { ...composingKey, key: "Escape" });
  await expect(rename).toBeVisible();
  await rename.press("Escape");

  await composer.press("Enter");
  await expect(page.getByTestId("user-message")).toContainText("こんにちは");
  await expect(page.getByTestId("user-message")).toHaveCount(1);
});

test("without the clipboard API a button still copies, or says that it did not", async ({ page }) => {
  await page.addInitScript(() => {
    Object.defineProperty(navigator, "clipboard", { value: undefined });
    const page_ = window as unknown as { copied: string[]; refuseCopy: boolean };
    page_.copied = [];
    const real = document.execCommand.bind(document);
    document.execCommand = (command: string) => {
      if (command !== "copy") return real(command);
      if (page_.refuseCopy) return false;
      const field = document.activeElement as HTMLTextAreaElement;
      page_.copied.push(field.value.slice(field.selectionStart, field.selectionEnd));
      return true;
    };
  });
  await page.goto(`/chat/${await newSession(page, "Copy without a clipboard")}`);
  await page.getByTestId("instruction-input").fill("```js\nconst answer = 42;\n```");
  await page.getByTestId("ignite-button").click();
  const copy = page.getByTestId("user-message").getByRole("button", { name: "Copy", exact: true });

  await copy.click();
  await expect(page.getByTestId("user-message")).toContainText("Copied");
  expect(await page.evaluate(() => (window as unknown as { copied: string[] }).copied)).toEqual(["const answer = 42;"]);

  await page.reload();
  await page.setViewportSize(PHONE);
  await page.evaluate(() => ((window as unknown as { refuseCopy: boolean }).refuseCopy = true));
  await copy.click();
  const notice = page.getByTestId("copy-failed");
  await expect(notice.getByRole("textbox", { name: "Text to copy" })).toHaveValue("const answer = 42;");
  await expect(page.getByTestId("user-message")).not.toContainText("Copied");
  await expectAccessibleInBothThemes(page);
  await notice.getByRole("button", { name: "Dismiss" }).click();
  await expect(notice).toHaveCount(0);
});
