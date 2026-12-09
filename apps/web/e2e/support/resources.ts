import type { Locator, Page } from "@playwright/test";

/**
 * The owned lists of Settings (agents, skills, MCP servers, knowledge bases) share one browser:
 * a list of rows `${prefix}-item-<id>` beside the selected object's editor. These name a row by
 * what a person reads on it.
 */
export function listRow(page: Page, prefix: string, title: string): Locator {
  return page.getByTestId(`${prefix}-list`).locator(`[data-testid^="${prefix}-item-"]`).filter({ hasText: title }).first();
}

export async function openRow(page: Page, prefix: string, title: string): Promise<void> {
  await listRow(page, prefix, title).click();
}

/** The list's "New …" / "Add …" button; the owner is chosen in the editor it opens. */
export async function openNew(page: Page, prefix: string): Promise<void> {
  await page.getByTestId(`${prefix}-new`).click();
}
