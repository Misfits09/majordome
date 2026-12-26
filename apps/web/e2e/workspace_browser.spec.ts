import { test, expect } from "@playwright/test";
import { openConversation } from "./support/conversation";
import { API_URL } from "./support/env";

test("browse the workspace and save an edit that the API (and so the agent) sees", async ({
  page,
  request,
}) => {
  // [stub:tool] makes the agent list the workspace, which starts the (fake) sandbox.
  await page.goto("/");
  await page.getByTestId("instruction-input").fill("[stub:tool] look around");
  await page.getByTestId("ignite-button").click();
  await expect(page).toHaveURL(/\/chat\/session_.+/, { timeout: 15000 });
  const sessionId = page.url().split("/chat/")[1];
  await expect(page.getByText(/Stub answer/).first()).toBeVisible({ timeout: 20000 });

  await page.getByRole("button", { name: /Expand Right Panel/ }).click();
  await page.getByTestId("tab-files").click();

  const browser = page.getByTestId("workspace-browser");
  await expect(browser.getByTestId("ws-folder").filter({ hasText: "src" })).toBeVisible({ timeout: 15000 });
  await browser.getByTestId("ws-folder").filter({ hasText: "src" }).click();
  await browser.getByTestId("ws-file").filter({ hasText: "util.py" }).click();
  await expect(page.getByTestId("ws-current")).toHaveText(/util\.py/);

  // Monaco is served by this app (/monaco/vs), not a CDN, so it loads offline too.
  const editor = browser.locator(".monaco-editor").first();
  await expect(editor).toBeVisible({ timeout: 30000 });
  await editor.click();
  await page.keyboard.press("ControlOrMeta+End");
  await page.keyboard.type("\n# edited in the browser\n");
  await page.getByTestId("ws-save").click();
  await expect(browser.getByRole("status")).toHaveText("Saved.");

  const file = await (
    await request.get(`${API_URL}/v1/sessions/${sessionId}/workspace/file`, {
      params: { path: "src/util.py" },
    })
  ).json();
  expect(file.content).toContain("# edited in the browser");
});

test("a folder with too many entries says that some are missing", async ({ page, request }) => {
  const created = await request.post(`${API_URL}/v1/sessions`, { data: { title: "Many files" } });
  const sessionId = (await created.json()).session_id;
  await page.route(`**/v1/sessions/${sessionId}/workspace/tree**`, async (route) => {
    const path = new URL(route.request().url()).searchParams.get("path");
    const entry = (name: string, is_dir: boolean) => ({ name, path: `${path}/${name}`, is_dir, size_bytes: 1 });
    const crowded = path === "/workspace/data";
    await route.fulfill({
      json: { path, entries: [crowded ? entry("0001.csv", false) : entry("data", true)], truncated: crowded },
    });
  });
  await openConversation(page, sessionId);
  await page.getByRole("button", { name: /Expand Right Panel/ }).click();
  await page.getByTestId("tab-files").click();

  const browser = page.getByTestId("workspace-browser");
  const folder = browser.getByTestId("ws-folder").filter({ hasText: "data" });
  await expect(folder).toBeVisible({ timeout: 15000 });
  await expect(browser.getByText(/too many entries/)).toHaveCount(0);
  await folder.click();
  await expect(browser.getByTestId("ws-file").filter({ hasText: "0001.csv" })).toBeVisible();
  await expect(browser.getByText(/too many entries/)).toBeVisible();
});
