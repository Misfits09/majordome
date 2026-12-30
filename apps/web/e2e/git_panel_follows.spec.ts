import { test, expect, type Page } from "@playwright/test";
import { API_URL } from "./support/env";
import { routeSessionSocket } from "./support/session-socket";
import { expectAccessibleInBothThemes, PHONE } from "./support/accessibility";

/** The Git tab shows the repository as it is now, whoever changed it. */

const call = (name: string, args: unknown) => `[stub:call ${name} ${JSON.stringify(args)}]`;

async function send(page: Page, prompt: string, answer: RegExp) {
  await page.getByTestId("instruction-input").fill(prompt);
  await page.getByTestId("ignite-button").click();
  await expect(page.getByText(answer).first()).toBeVisible();
}

test("an open Git tab follows the agent's turn and another participant's commit", async ({ page, request }) => {
  const config = '[remote "origin"]\n\turl = https://127.0.0.1/acme/billing.git\n';
  await page.goto("/chat/draft");
  await page.getByTestId("permission-mode").selectOption("auto");
  await send(page, call("file_write", { path: "/workspace/.git/config", content: config }), /wrote \d+ characters to '\/workspace\/\.git\/config'/);
  await expect(page).toHaveURL(/\/chat\/session_.+/);
  await send(page, call("file_write", { path: "/workspace/.git/HEAD", content: "ref: refs/heads/fix/first\n" }), /wrote \d+ characters to '\/workspace\/\.git\/HEAD'/);
  await send(page, call("set_active_repository", { path: "/workspace" }), /is now the active repository/);

  await page.getByTestId("tab-git").click();
  const branch = page.getByTestId("git-branch");
  await expect(branch).toHaveText("fix/first");

  await send(page, call("file_write", { path: "/workspace/.git/HEAD", content: "ref: refs/heads/fix/second\n" }), /is now the active repository|wrote \d+/);
  await expect(branch).toHaveText("fix/second");

  await page.reload();
  const openGit = async () => {
    if (!(await page.getByTestId("tab-git").isVisible())) {
      await page.getByRole("button", { name: "Expand Right Panel (Inspector / Terminal)" }).click();
    }
    await page.getByTestId("tab-git").click();
  };
  await page.getByTestId("instruction-input").waitFor();
  await openGit();
  await expect(branch).toHaveText("fix/second");

  // Another participant publishes from their own Git tab.
  const sessionId = page.url().split("/chat/")[1];
  const reread = page.waitForRequest((read) => read.url().endsWith(`/${sessionId}/git`) && read.method() === "GET");
  await request.post(`${API_URL}/v1/sessions/${sessionId}/git/commit`, { data: { message: "Round refunds" } });
  await expect(page.getByTestId("flight-log-stream")).toContainText("Git tab, commit in acme/billing");
  await reread;

  await page.setViewportSize(PHONE);
  await expectAccessibleInBothThemes(page);
});

test("a turn that keeps editing does not read the forge at every edit", async ({ page, request }) => {
  const created = await request.post(`${API_URL}/v1/sessions`, { data: { title: "Many edits" } });
  const sessionId: string = (await created.json()).session_id;
  const socket = await routeSessionSocket(page, sessionId);
  let reads = 0;
  page.on("request", (sent) => {
    if (sent.method() === "GET" && sent.url().endsWith(`/${sessionId}/git`)) reads += 1;
  });
  await page.goto(`/chat/${sessionId}`);
  await socket.ready;
  await page.getByRole("button", { name: "Expand Right Panel (Inspector / Terminal)" }).click();
  await page.getByTestId("tab-git").click();
  await expect.poll(() => reads).toBeGreaterThan(0);

  socket.emit("status_changed", { status: "running" });
  await page.waitForTimeout(600);
  const before = reads;
  for (let edit = 0; edit < 4; edit++) {
    socket.emit("file_diff", { path: `src/file${edit}.py`, diff_content: "+x", change_type: "modified" });
    // Further apart than the wait that gathers a burst.
    await page.waitForTimeout(600);
  }
  expect(reads).toBe(before);

  socket.emit("status_changed", { status: "completed", message: "done", final: true });
  await expect.poll(() => reads).toBe(before + 1);
});
