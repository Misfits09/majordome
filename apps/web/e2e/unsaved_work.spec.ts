import { test, expect, type Page } from "@playwright/test";
import { expectPartAccessible } from "./support/accessibility";
import { API_URL } from "./support/env";
import { removeOwnMissions } from "./support/missions";

test.afterEach(removeOwnMissions);

const dialog = (page: Page) => page.getByTestId("confirm-dialog");

test("moving through the settings menu with unsaved changes asks first", async ({ page }) => {
  await page.goto("/settings/org/spend");
  const field = page.getByTestId("settings-field-budgets-max_turn_cost_usd");
  await expect(field).toBeEnabled();
  const before = await field.inputValue();
  await field.fill("77");
  await expect(page.getByTestId("settings-unsaved")).toBeVisible();

  const elsewhere = page.getByRole("link", { name: "Profile" }).first();
  await elsewhere.click();
  await expect(dialog(page)).toContainText("Discard your unsaved changes?");
  await expectPartAccessible(page, '[data-testid="confirm-dialog"]');
  await page.setViewportSize({ width: 1280, height: 720 });
  await page.getByRole("button", { name: "Cancel" }).click();
  await expect(page).toHaveURL(/\/settings\/org\/spend/);
  await expect(field).toHaveValue("77");

  await elsewhere.click();
  await page.getByTestId("confirm-accept").click();
  await expect(page).toHaveURL(/\/settings\/user\/profile/);
  await page.goto("/settings/org/spend");
  await expect(field).toHaveValue(before);
});

test("an agent's and a skill's unsaved edits are not dropped by choosing another", async ({ page }) => {
  await page.goto("/settings/agents");
  const agents = page.locator('[data-testid^="agent-item"]');
  await agents.first().click();
  const editor = page.getByTestId("agent-editor");
  const enabled = editor.getByTestId("agent-enabled");
  await enabled.click();
  await agents.nth(1).click();
  await expect(dialog(page)).toBeVisible();
  await page.getByRole("button", { name: "Cancel" }).click();
  const kept = await page.getByTestId("agent-editor-title").textContent();
  await agents.nth(1).click();
  await page.getByTestId("confirm-accept").click();
  await expect(page.getByTestId("agent-editor-title")).not.toHaveText(kept ?? "");

  await page.getByTestId("agent-editor").getByTestId("agent-enabled").click();
  await page.getByTestId("agents-tab-subagent").click();
  await expect(dialog(page)).toBeVisible();
  await page.getByRole("button", { name: "Cancel" }).click();
  await expect(page.getByTestId("agent-editor")).toBeVisible();
  await page.getByTestId("agents-tab-subagent").click();
  await page.getByTestId("confirm-accept").click();
  await expect(page.getByTestId("agent-editor")).toHaveCount(0);

  await page.goto("/settings/skills");
  await page.getByRole("button", { name: "New skill" }).click();
  await page.getByTestId("skill-form").getByRole("textbox").first().fill("half-written");
  await page.getByRole("button", { name: "New skill" }).click();
  await expect(dialog(page)).toBeVisible();
  await page.getByRole("button", { name: "Cancel" }).click();
  await expect(page.getByTestId("skill-form").getByRole("textbox").first()).toHaveValue("half-written");
});

test("closing a half-filled mission or MCP server form asks first", async ({ page }) => {
  await page.goto("/missions");
  await page.getByTestId("mission-new").first().click();
  const form = page.getByTestId("mission-form");
  await form.getByTestId("mission-name").fill("Half written");
  await form.getByRole("button", { name: "Cancel" }).click();
  await expect(dialog(page)).toBeVisible();
  await page.getByRole("button", { name: "Cancel" }).last().click();
  await form.getByRole("button", { name: "Cancel" }).click();
  await page.getByTestId("confirm-accept").click();
  await expect(form).toHaveCount(0);

  await page.goto("/settings/mcp");
  await page.getByRole("button", { name: "Add server" }).first().click();
  const modal = page.getByTestId("mcp-server-modal");
  await modal.getByRole("button", { name: "Next" }).click();
  const name = modal.getByRole("textbox").first();
  await name.pressSequentially("halfway");
  // Typing is not interrupted by the guard taking the focus.
  await expect(name).toHaveValue("halfway");
  await page.keyboard.press("Escape");
  await expect(dialog(page)).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(dialog(page)).toHaveCount(0);
  await expect(name).toHaveValue("halfway");
  await page.keyboard.press("Escape");
  await page.getByTestId("confirm-accept").click();
  await expect(modal).toHaveCount(0);
});

test("commit and pull request text survive another tab and a reload", async ({ page, request }) => {
  const created = await request.post(`${API_URL}/v1/sessions`, { data: { title: "Unsent text" } });
  const sessionId: string = (await created.json()).session_id;
  await page.route(`**/v1/sessions/${sessionId}/git`, (route) =>
    route.fulfill({
      json: { repository: "acme/app", folder: "/workspace", branch: "fix/a", base: "main", ahead: 0, behind: 0, uncommitted: 2, commits: [], pull_request: null, pull_request_error: "", publish_as: "you", signing: "" },
    }),
  );
  const openGit = async () => {
    if (!(await page.getByTestId("tab-git").isVisible())) await page.getByRole("button", { name: /Expand Right Panel/ }).click();
    await page.getByTestId("tab-git").click();
  };
  await page.goto(`/chat/${sessionId}`);
  await openGit();
  await page.getByTestId("git-commit-message").fill("Round refunds half to even");
  await page.getByTestId("git-pr-title").fill("Refund rounding");
  await page.getByTestId("tab-changes").click();
  await openGit();
  await expect(page.getByTestId("git-commit-message")).toHaveValue("Round refunds half to even");
  await page.reload();
  await openGit();
  await expect(page.getByTestId("git-commit-message")).toHaveValue("Round refunds half to even");
  await expect(page.getByTestId("git-pr-title")).toHaveValue("Refund rounding");
});

test("review comments not sent yet survive a reload", async ({ page, request }) => {
  const created = await request.post(`${API_URL}/v1/sessions`, { data: { title: "Unsent review" } });
  const sessionId: string = (await created.json()).session_id;
  const files = [{ path: "src/app.py", status: "modified", additions: 1, deletions: 1, binary: false }];
  await page.route(`**/v1/sessions/${sessionId}/changes?**`, (route) =>
    route.fulfill({ json: { available: true, scope: "session", repositories: [{ path: "/workspace/app", name: "app", base_label: "since main", files, truncated: false }] } }),
  );
  await page.route(`**/v1/sessions/${sessionId}/changes/file?**`, (route) => route.fulfill({ json: { original: "a\n", modified: "b\n", binary: false, truncated: false } }));
  await page.route(`**/v1/sessions/${sessionId}/changes/hunks?**`, (route) => route.fulfill({ json: [] }));
  const openFile = async () => {
    if (!(await page.getByTestId("tab-changes").isVisible())) await page.getByTestId("right-panel-toggle").click();
    await page.getByTestId("tab-changes").click();
    await page.getByTestId("changes-files").getByRole("button", { name: /src\/app\.py/ }).click();
  };
  await page.goto(`/chat/${sessionId}`);
  await openFile();
  await page.getByTestId("review-comment-input").fill("Name this better");
  await page.getByTestId("review-comment-add").click();
  await page.reload();
  await openFile();
  await expect(page.getByTestId("changes-review")).toContainText("Name this better");
});

test("going to another page from the settings search asks first", async ({ page }) => {
  await page.goto("/settings/org/spend");
  const field = page.getByTestId("settings-field-budgets-max_turn_cost_usd");
  await expect(field).toBeEnabled();
  const before = await field.inputValue();
  await field.fill("78");
  await expect(page.getByTestId("settings-unsaved")).toBeVisible();

  const goToProfile = async () => {
    await page.keyboard.press("ControlOrMeta+k");
    await page.getByTestId("settings-search-input").fill("Profile");
    await page.keyboard.press("Enter");
  };
  await goToProfile();
  await expect(dialog(page)).toContainText("Discard your unsaved changes?");
  await page.getByRole("button", { name: "Cancel" }).click();
  await expect(page).toHaveURL(/\/settings\/org\/spend/);
  await expect(field).toHaveValue("78");

  await goToProfile();
  await page.getByTestId("confirm-accept").click();
  await expect(page).toHaveURL(/\/settings\/user\/profile/);
  await page.goto("/settings/org/spend");
  await expect(field).toHaveValue(before);
});

test("discarding a mission's edits by choosing Edit again shows what is stored", async ({ page, request }) => {
  const name = `Edited twice ${Date.now()}`;
  const made = await request.post(`${API_URL}/v1/missions`, { data: { name, instructions: "Triage", triggers: [{ source: "webhook" }] } });
  expect(made.ok(), await made.text()).toBeTruthy();
  await page.goto("/missions");
  const card = page.getByTestId("mission-item").filter({ hasText: name });
  await card.getByTestId("mission-edit").click();
  const field = page.getByTestId("mission-form").getByTestId("mission-name");
  await field.fill("Half written");

  await card.getByTestId("mission-edit").click();
  await page.getByTestId("confirm-accept").click();

  await expect(field).toHaveValue(name);
  await page.reload();
  await expect(page.getByTestId("mission-item").filter({ hasText: name })).toBeVisible();
});
