import { test, expect, type APIRequestContext, type Page } from "@playwright/test";
import { API_URL } from "./support/env";
import { expectAccessibleInBothThemes, PHONE } from "./support/accessibility";

/** What the list of conversations says when the server disagrees with what the page holds. */

async function newSession(request: APIRequestContext, title: string): Promise<string> {
  const created = await request.post(`${API_URL}/v1/sessions`, { data: { title } });
  return (await created.json()).session_id;
}

const rowOf = (page: Page, title: string) =>
  page.getByTestId("session-sidebar").getByTestId("session-row").filter({ hasText: title });

async function deleteFromRow(page: Page, title: string): Promise<void> {
  await rowOf(page, title).hover();
  await rowOf(page, title).getByTestId("delete-session-btn").click();
  await page.getByRole("alertdialog").getByRole("button", { name: "Delete" }).click();
}

test("a conversation that could not be deleted stays, and the list says why", async ({ page, request }) => {
  const title = `Kept conversation ${Date.now()}`;
  const id = await newSession(request, title);
  const other = await newSession(request, `Open meanwhile ${Date.now()}`);
  let answer: "offline" | "refused" | "gone" = "offline";
  await page.route(`**/v1/sessions/${id}`, async (route) => {
    if (route.request().method() !== "DELETE") return route.fallback();
    if (answer === "offline") return route.abort("internetdisconnected");
    if (answer === "refused") {
      return route.fulfill({ status: 403, json: { detail: "Forbidden: Only session owner or admin can delete session" } });
    }
    // Deleted from another tab a moment before.
    await request.delete(`${API_URL}/v1/sessions/${id}`);
    return route.fulfill({ status: 404, json: { detail: "Session not found" } });
  });

  await page.goto(`/chat/${other}`);
  const failure = page.getByTestId("delete-session-error");

  await deleteFromRow(page, title);
  await expect(failure).toContainText("could not be deleted");
  await expect(rowOf(page, title)).toBeVisible();

  answer = "refused";
  await deleteFromRow(page, title);
  await expect(failure).toContainText("Only session owner or admin");
  await page.setViewportSize(PHONE);
  await expect(failure).toBeVisible();
  await expectAccessibleInBothThemes(page);
  await page.setViewportSize({ width: 1280, height: 720 });
  await page.reload();
  await expect(rowOf(page, title)).toBeVisible();

  answer = "gone";
  await deleteFromRow(page, title);
  await expect(rowOf(page, title)).toHaveCount(0);
  await expect(failure).toHaveCount(0);
  await page.reload();
  await expect(rowOf(page, `Open meanwhile`).first()).toBeVisible();
  await expect(rowOf(page, title)).toHaveCount(0);
});

test("a conversation deleted elsewhere leaves the list, and the older pages stay", async ({ page }) => {
  const listed = (name: string, at: number) => ({
    session_id: `session_listed_${name}`,
    title: `Listed ${name}`,
    tenant_org_id: "default_org",
    tenant_user_id: "dev_user",
    sandbox_status: "non_existent",
    updated_at: at,
    created_at: at,
    metadata: {},
  });
  const now = Math.floor(Date.now() / 1000);
  let firstPage = [listed("newest", now), listed("deleted", now - 10), listed("last of page", now - 20)];
  await page.route(/\/v1\/sessions\?/, async (route) => {
    const older = new URL(route.request().url()).searchParams.has("cursor");
    await route.fulfill({
      json: older ? [listed("from an older page", now - 1000)] : firstPage,
      headers: older ? {} : { "X-Next-Cursor": "older" },
    });
  });

  await page.goto("/chat/draft");
  await page.getByTestId("load-more-sessions-btn").click();
  await expect(rowOf(page, "Listed from an older page")).toBeVisible();
  await expect(rowOf(page, "Listed deleted")).toBeVisible();

  firstPage = firstPage.filter((s) => s.title !== "Listed deleted");
  // Coming back to the tab reads the list again.
  await page.evaluate(() => window.dispatchEvent(new Event("focus")));

  await expect(rowOf(page, "Listed deleted")).toHaveCount(0);
  await expect(rowOf(page, "Listed last of page")).toBeVisible();
  await expect(rowOf(page, "Listed from an older page")).toBeVisible();
});
