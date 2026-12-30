import { test, expect, type Locator, type Page } from "@playwright/test";
import { expectAccessible, PHONE } from "./support/accessibility";
import { API_URL } from "./support/env";

/** The cockpit with a keyboard only, and with a finger only. */

async function newSession(page: Page, title: string): Promise<string> {
  const created = await page.request.post(`${API_URL}/v1/sessions`, { data: { title } });
  return (await created.json()).session_id;
}

/** Tab goes round inside the dialog, both ways; Escape closes it and gives the focus back. */
async function keepsTheFocus(page: Page, dialog: Locator, opener?: Locator): Promise<void> {
  await expect(dialog).toBeVisible();
  const inside = () => dialog.evaluate((el) => el === document.activeElement || el.contains(document.activeElement));
  await expect.poll(inside).toBe(true);
  for (const key of ["Tab", "Shift+Tab"]) {
    for (let step = 0; step < 25; step++) {
      await page.keyboard.press(key);
      expect(await inside(), `${key} left the dialog at step ${step}`).toBe(true);
    }
  }
  await page.keyboard.press("Escape");
  await expect(dialog).toHaveCount(0);
  if (opener) await expect(opener).toBeFocused();
}

test("every dialog of the conversation keeps the keyboard inside", async ({ page }) => {
  await page.goto(`/chat/${await newSession(page, "Dialogs")}`);
  await page.getByTestId("instruction-input").waitFor();

  await page.getByTestId("instruction-input").focus();
  await page.keyboard.press("ControlOrMeta+k");
  await keepsTheFocus(page, page.getByTestId("command-palette"), page.getByTestId("instruction-input"));

  const share = page.getByRole("button", { name: /^Share/ }).first();
  await share.click();
  await keepsTheFocus(page, page.getByTestId("share-dialog"), share);

  for (const [item, dialog] of [
    ["turn-inspector-toggle", "turn-inspector"],
    ["memory-inspector-trigger", "memory-inspector"],
  ]) {
    await page.getByTestId("view-menu-trigger").click();
    await page.getByTestId(item).click();
    await keepsTheFocus(page, page.getByTestId(dialog), page.getByTestId("view-menu-trigger"));
  }
});

test("a new conversation is ready to type in, and a skip link reaches the composer", async ({ page }) => {
  await page.goto(`/chat/${await newSession(page, "Somewhere else")}`);
  const composer = page.getByTestId("instruction-input");
  await expect(composer).toBeEnabled();
  await page.getByTestId("new-conversation-btn").click();
  await expect(page).toHaveURL(/\/chat\/draft/);
  await expect(page.getByTestId("user-message")).toHaveCount(0);
  await expect(composer).toBeFocused();
  await page.keyboard.type("typed at once");
  await expect(composer).toHaveValue("typed at once");

  await page.reload();
  await expect(composer).toBeFocused();
  // Choosing who answers changes the draft: the focus stays where the person is.
  await composer.blur();
  await page.getByTestId("agent-model-picker").click();
  await page.getByTestId("agent-model-picker").locator("xpath=following-sibling::div").getByRole("button", { name: /Engineer/i }).first().click();
  await expect(composer).not.toBeFocused();
  await page.goto(`/chat/${await newSession(page, "Skipping")}`);
  await expect(page.getByTestId("session-sidebar")).toBeVisible();
  await page.keyboard.press("Tab");
  const skip = page.getByRole("link", { name: "Skip to the message field" });
  await expect(skip).toBeFocused();
  await expectAccessible(page);
  await page.keyboard.press("Enter");
  await expect(composer).toBeFocused();
});

test("a conversation in the list is one tab stop, and the arrows reach its buttons", async ({ page }) => {
  await page.goto(`/chat/${await newSession(page, "Arrow keys")}`);
  const rows = page.getByTestId("session-sidebar").getByTestId("session-row");
  const row = rows.filter({ hasText: "Arrow keys" }).first();
  await row.focus();
  await page.keyboard.press("Tab");
  // Straight to another conversation or past the list: never this one's buttons.
  expect(await row.evaluate((el) => el.contains(document.activeElement))).toBe(false);

  await row.focus();
  await page.keyboard.press("ArrowRight");
  await expect(row.getByTestId("pin-session-btn")).toBeFocused();
  await page.keyboard.press("Enter");
  await expect(row).toHaveAttribute("data-pinned", "true");
  await page.reload();
  await expect(row).toHaveAttribute("data-pinned", "true");
  await row.focus();
  await page.keyboard.press("ArrowRight");
  await page.keyboard.press("ArrowRight");
  await expect(row.getByTestId("archive-session-btn")).toBeFocused();
  await page.keyboard.press("ArrowLeft");
  await page.keyboard.press("ArrowLeft");
  await expect(row).toBeFocused();
});

test("the arrows walk the model list", async ({ page }) => {
  await page.goto("/settings/user/preferences");
  const picker = page.getByTestId("preferred-model");
  await expect(picker).toBeEnabled();
  await picker.click();
  const search = page.getByTestId("preferred-model-search");
  await expect(search).toBeFocused();
  const options = page.getByRole("listbox", { name: "Models" }).getByRole("option");
  await page.keyboard.press("ArrowDown");
  await expect(options.first().getByRole("button")).toBeFocused();
  await page.keyboard.press("ArrowDown");
  await expect(options.nth(1).getByRole("button")).toBeFocused();
  await page.keyboard.press("ArrowUp");
  await page.keyboard.press("ArrowUp");
  await expect(search).toBeFocused();
});

test.describe("by touch", () => {
  test.use({ viewport: PHONE, hasTouch: true, isMobile: true });

  test("the buttons of a conversation show without a pointer to hover with", async ({ page }) => {
    await newSession(page, "Touched");
    await page.goto("/chat/draft");
    // A phone does not take the screen for a keyboard nobody asked for.
    await expect(page.getByTestId("instruction-input")).not.toBeFocused();
    await page.getByRole("button", { name: /conversations|sidebar/i }).first().click();
    const row = page.getByTestId("session-sidebar").getByTestId("session-row").filter({ hasText: "Touched" }).first();
    await expect(row.getByTestId("archive-session-btn").locator("..")).toHaveCSS("opacity", "1");
  });
});
