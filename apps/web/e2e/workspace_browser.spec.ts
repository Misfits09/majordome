import { test, expect, type Page } from "@playwright/test";
import { expectPartAccessible } from "./support/accessibility";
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

async function sessionWithSandbox(page: Page): Promise<string> {
  await page.goto("/");
  await page.getByTestId("instruction-input").fill("[stub:tool] look around");
  await page.getByTestId("ignite-button").click();
  await expect(page).toHaveURL(/\/chat\/session_.+/, { timeout: 15000 });
  await expect(page.getByText(/Stub answer/).first()).toBeVisible({ timeout: 20000 });
  return page.url().split("/chat/")[1];
}

/** Opens `src/util.py` and types `text` at its end, without saving. */
async function editUtil(page: Page, text: string) {
  await page.getByRole("button", { name: /Expand Right Panel/ }).click();
  await page.getByTestId("tab-files").click();
  const browser = page.getByTestId("workspace-browser");
  await browser.getByTestId("ws-folder").filter({ hasText: "src" }).click();
  await browser.getByTestId("ws-file").filter({ hasText: "util.py" }).click();
  const editor = browser.locator(".monaco-editor").first();
  await expect(editor).toBeVisible({ timeout: 30000 });
  await editor.click();
  await page.keyboard.press("ControlOrMeta+End");
  await page.keyboard.type(text);
  await expect(page.getByTestId("ws-current")).toContainText("•");
}

test("a save does not replace what the agent wrote since the file was opened", async ({ page, request }) => {
  const sessionId = await sessionWithSandbox(page);
  const url = `${API_URL}/v1/sessions/${sessionId}/workspace/file`;
  const stored = async () => (await (await request.get(url, { params: { path: "src/util.py" } })).json()).content as string;
  await editUtil(page, "# mine");
  expect((await request.put(url, { data: { path: "src/util.py", content: "# the agent's work\n" } })).ok()).toBeTruthy();

  // On a phone the panel is a sheet of its own; the unsaved edit comes with it.
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(page.getByTestId("ws-current")).toContainText("•");
  await page.getByTestId("ws-save").click();
  const conflict = page.getByTestId("ws-conflict");
  await expect(conflict).toContainText("changed since you opened");
  expect(await stored()).toBe("# the agent's work\n");
  await expectPartAccessible(page, '[data-testid="workspace-browser"] [data-testid="ws-conflict"]');

  await page.getByTestId("ws-overwrite").click();
  await expect(conflict).toHaveCount(0);
  expect(await stored()).toContain("# mine");
});

test("an unsaved edit stays through another tab and a reload, and is asked about before another file", async ({ page }) => {
  await sessionWithSandbox(page);
  await editUtil(page, "# not saved yet");

  await page.getByTestId("tab-changes").click();
  await page.getByTestId("tab-files").click();
  await expect(page.getByTestId("ws-current")).toContainText("util.py •");
  page.on("dialog", (dialog) => void dialog.accept());
  await page.reload();
  const panel = page.getByTestId("workspace-browser");
  if (!(await panel.isVisible())) {
    await page.getByRole("button", { name: /Expand Right Panel/ }).click();
    await page.getByTestId("tab-files").click();
  }
  await expect(panel.locator(".view-lines")).toContainText("not saved yet", { timeout: 30000 });

  await panel.getByTestId("ws-file").filter({ hasText: "README.md" }).click();
  await expect(page.getByTestId("confirm-dialog")).toContainText("Discard your unsaved changes?");
  await page.getByRole("button", { name: "Cancel" }).click();
  await expect(page.getByTestId("ws-current")).toContainText("util.py •");
  await panel.getByTestId("ws-file").filter({ hasText: "README.md" }).click();
  await page.getByTestId("confirm-accept").click();
  await expect(page.getByTestId("ws-current")).toHaveText(/README\.md$/);
});

test("choosing the open file again shows what the agent wrote since", async ({ page, request }) => {
  const sessionId = await sessionWithSandbox(page);
  const url = `${API_URL}/v1/sessions/${sessionId}/workspace/file`;
  await page.getByRole("button", { name: /Expand Right Panel/ }).click();
  await page.getByTestId("tab-files").click();
  const browser = page.getByTestId("workspace-browser");
  await browser.getByTestId("ws-folder").filter({ hasText: "src" }).click();
  const util = browser.getByTestId("ws-file").filter({ hasText: "util.py" });
  await util.click();
  await expect(browser.locator(".view-lines")).toBeVisible({ timeout: 30000 });
  expect((await request.put(url, { data: { path: "src/util.py", content: "# the agent's work\n" } })).ok()).toBeTruthy();

  await util.click();

  await expect(browser.locator(".view-lines")).toContainText("the agent's work");
  await expect(page.getByTestId("ws-current")).not.toContainText("•");
});

test("what is typed while a save is on its way stays, unsaved", async ({ page, request }) => {
  const sessionId = await sessionWithSandbox(page);
  let release = () => {};
  const held = new Promise<void>((resolve) => (release = resolve));
  await page.route(`**/v1/sessions/${sessionId}/workspace/file`, async (route) => {
    if (route.request().method() === "PUT") await held;
    await route.continue();
  });
  await editUtil(page, "# first");
  const answered = page.waitForResponse((res) => res.request().method() === "PUT" && res.url().endsWith("/workspace/file"));
  await page.getByTestId("ws-save").click();
  await page.locator('[data-testid="workspace-browser"] .monaco-editor').first().click();
  await page.keyboard.press("ControlOrMeta+End");
  await page.keyboard.type(" second");
  release();
  await answered;

  const panel = page.getByTestId("workspace-browser");
  await expect(panel.getByRole("status")).toHaveText("Saved.");
  await expect(panel.locator(".view-lines")).toContainText("second");
  await expect(page.getByTestId("ws-current")).toContainText("util.py •");
  const url = `${API_URL}/v1/sessions/${sessionId}/workspace/file`;
  const stored = async () => (await (await request.get(url, { params: { path: "src/util.py" } })).json()).content as string;
  expect(await stored()).not.toContain("second");

  // The rest is saved over the version the first save made, and is what a reload shows.
  await page.getByTestId("ws-save").click();
  await expect(page.getByTestId("ws-current")).not.toContainText("•");
  await expect(page.getByTestId("ws-conflict")).toHaveCount(0);
  expect(await stored()).toContain("# first second");
  await page.reload();
  if (!(await panel.isVisible())) {
    await page.getByRole("button", { name: /Expand Right Panel/ }).click();
    await page.getByTestId("tab-files").click();
  }
  await panel.getByTestId("ws-folder").filter({ hasText: "src" }).click();
  await panel.getByTestId("ws-file").filter({ hasText: "util.py" }).click();
  await expect(panel.locator(".view-lines")).toContainText("# first second", { timeout: 30000 });
});
