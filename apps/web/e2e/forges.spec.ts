import { test, expect, type Page } from "@playwright/test";
import { API_URL } from "./support/env";
import { callsTo, signedBitbucketEvent } from "./support/services";

/**
 * GitLab and Bitbucket, from the cockpit to the forge: a person adds their token, the agent reads a
 * review and answers it as them once they approve, and a mission posts its review back. The forges
 * are `support/fake_services.py`, which refuses any call without the right credential.
 */

async function addToken(page: Page, kind: "gitlab" | "bitbucket", token: string, email?: string) {
  await page.goto("/settings/github");
  const panel = page.getByTestId(`${kind}-token-panel`);
  await expect(panel).toBeVisible();
  const remove = panel.getByTestId(`${kind}-token-remove`);
  if (await remove.isVisible()) {
    await remove.click();
    await page.getByTestId("confirm-accept").click();
  }
  if (email) await panel.getByTestId(`${kind}-token-email`).fill(email);
  await panel.getByTestId(`${kind}-token-input`).fill(token);
  await panel.getByTestId(`${kind}-token-save`).click();
  return panel;
}

async function ask(page: Page, prompt: string, mode: "ask" | "auto") {
  // A conversation of its own: "/" reopens the last one, whose turn may still be running.
  await page.goto("/chat/draft");
  await page.getByTestId("permission-mode").selectOption(mode);
  await page.getByTestId("instruction-input").fill(prompt);
  await page.getByTestId("ignite-button").click();
  await expect(page).toHaveURL(/\/chat\/session_.+/);
}

const call = (name: string, args: unknown) => `[stub:call ${name} ${JSON.stringify(args)}]`;

/** A text as the platform posts it: no mission starts from a comment with this hidden last line. */
const signed = (text: string) => `${text}\n\n[//]: # (majordome-agent)`;

test.describe.configure({ mode: "serial" });

test("a token the forge refuses is not kept, a good one says whose it is", async ({ page }) => {
  let panel = await addToken(page, "gitlab", "glpat-wrong-token");
  await expect(panel.getByRole("alert")).toContainText("GitLab did not accept this token");
  await page.reload();
  await expect(page.getByTestId("gitlab-token-input")).toBeVisible();

  panel = await addToken(page, "gitlab", "glpat-e2e-token");
  await expect(panel).toContainText("Token added for @ada");
  panel = await addToken(page, "bitbucket", "ATATTe2e", "ada@example.com");
  await expect(panel).toContainText("Token added for @ada-bb");
});

test("the agent reads a GitLab review and replies to it once the person approves", async ({ page, request }) => {
  const repository = "https://127.0.0.1/acme/billing";
  await ask(page, call("forge_change_request", { repository, number: 7, actions: ["threads", "checks"] }), "auto");
  // The stub answers with what the tool gave it: the open thread and the failing job.
  await expect(page.getByText(/thread d1 \[open\] refund\.py:12/).first()).toBeVisible();

  const reply = { repository, number: 7, actions: ["reply", "resolve"], thread_id: "d1", body: "Uses half-even now." };
  await ask(page, call("forge_change_request", reply), "ask");
  await expect(page.getByTestId("approval-card")).toContainText("forge_change_request");
  expect((await callsTo(request, "gitlab")).some((c) => c.path.includes("/discussions/d1"))).toBe(false);
  await page.getByTestId("approval-approve").click();

  await expect
    .poll(async () => (await callsTo(request, "gitlab")).filter((c) => c.path.includes("/discussions/d1")))
    .toEqual([
      expect.objectContaining({ method: "POST", body: { body: signed("Uses half-even now.") } }),
      expect.objectContaining({ method: "PUT", body: { resolved: true } }),
    ]);
});

test("the Git tab shows the merge request of the branch the session cloned", async ({ page }) => {
  const config = '[remote "origin"]\n\turl = https://127.0.0.1/acme/billing.git\n';
  await ask(page, call("file_write", { path: "/workspace/.git/config", content: config }), "auto");
  // Each step's own answer: a message sent while the turn runs joins it, and the stubbed model
  // makes only the call it was asked last.
  await expect(page.getByText(/wrote \d+ characters to '\/workspace\/\.git\/config'/).first()).toBeVisible();
  for (const [name, args, answer] of [
    ["file_write", { path: "/workspace/.git/HEAD", content: "ref: refs/heads/fix/refund\n" }, /wrote \d+ characters to '\/workspace\/\.git\/HEAD'/],
    ["set_active_repository", { path: "/workspace" }, /is now the active repository/],
  ] as const) {
    await page.getByTestId("instruction-input").fill(call(name, args));
    await page.getByTestId("ignite-button").click();
    await expect(page.getByText(answer).first()).toBeVisible();
  }

  await page.getByTestId("tab-git").click();
  const panel = page.getByTestId("git-panel");
  await expect(panel).toContainText("acme/billing");
  const pull = page.getByTestId("git-pull-request");
  await expect(pull).toContainText("#7 Round refunds");
  await expect(pull.getByRole("list", { name: "Checks" })).toContainText("test/unit");
  await expect(pull.getByRole("list", { name: "Review threads" })).toContainText("use half-even");
});

test("a Bitbucket discussion is read as one thread", async ({ page }) => {
  const repository = "https://bitbucket.org/acme/billing";
  await ask(page, call("forge_change_request", { repository, number: 3, actions: ["threads"] }), "auto");
  await expect(page.getByText(/thread 31 \[open\] refund\.py:12.*grace: Please add a test\..*ada-bb: Which case\?/).first()).toBeVisible();
});

test("a merge request starts a review mission, which posts its review on GitLab", async ({ page, request }) => {
  const review = { github_review: { event: "comment", body: "Looks right.", comments: [{ path: "refund.py", line: 12, body: "Name it." }] } };
  const created = await request.post(`${API_URL}/v1/missions`, {
    data: {
      name: `GitLab review ${Date.now()}`,
      instructions: call("deliver", { output: review }),
      scope: "user",
      mode: "review",
      permission_mode: "auto",
      triggers: [{ source: "gitlab_mr", filter: { repositories: ["acme/billing"] } }],
      deliveries: [{ kind: "github_review" }],
    },
  });
  expect(created.ok(), await created.text()).toBe(true);
  const mission = await created.json();

  const hook = {
    project: { path_with_namespace: "acme/billing" },
    user: { username: "grace" },
    object_attributes: { action: "open", iid: 7, url: "https://gitlab.com/acme/billing/-/merge_requests/7", title: "Round refunds", source_branch: "fix/refund", target_branch: "main", source_project_id: 1, target_project_id: 1, last_commit: { id: "abc123" } },
  };
  const headers = { "X-Gitlab-Token": "e2e-gitlab-secret", "X-Gitlab-Event": "Merge Request Hook" };
  const refused = await request.post(`${API_URL}/v1/webhooks/gitlab`, { data: hook, headers: { ...headers, "X-Gitlab-Token": "wrong" } });
  expect(refused.status()).toBe(401);
  expect((await request.post(`${API_URL}/v1/webhooks/gitlab`, { data: hook, headers })).ok()).toBe(true);

  await expect
    .poll(async () => (await (await request.get(`${API_URL}/v1/missions/${mission.id}/runs`)).json())[0]?.status)
    .toBe("delivered");
  const sent = await callsTo(request, "gitlab");
  expect(sent.some((c) => c.path.endsWith("/merge_requests/7/notes") && c.body?.body === signed("Looks right."))).toBe(true);
  expect(sent.some((c) => c.path.endsWith("/merge_requests/7/discussions") && c.body?.body === signed("Name it."))).toBe(true);

  // The run's session says which merge request started it and leads back to it.
  const [run] = await (await request.get(`${API_URL}/v1/missions/${mission.id}/runs`)).json();
  await page.goto(`/chat/${run.session_id}`);
  const banner = page.getByTestId("thread-banner");
  await expect(banner).toContainText("GitLab started this session: acme/billing!7.");
  await expect(banner.getByTestId("open-thread")).toHaveAttribute("href", hook.object_attributes.url);
  await page.reload();
  await expect(banner).toHaveAttribute("data-platform", "gitlab");
  // In the list too, which is sent less of each session than the session itself.
  const row = page.locator(`[data-testid="session-row"][data-session-id="${run.session_id}"]`);
  await expect(row.getByTestId("session-platform")).toHaveAttribute("data-platform", "gitlab");
  await request.delete(`${API_URL}/v1/missions/${mission.id}`);
});

test("a Bitbucket comment starts a mission only when signed, from a private repository", async ({ request }) => {
  const created = await request.post(`${API_URL}/v1/missions`, {
    data: {
      name: `Bitbucket comment ${Date.now()}`,
      instructions: "Answer the comment.",
      scope: "user",
      triggers: [{ source: "bitbucket_comment" }],
      deliveries: [{ kind: "session" }],
    },
  });
  expect(created.ok(), await created.text()).toBe(true);
  const mission = await created.json();
  const runs = async () => (await (await request.get(`${API_URL}/v1/missions/${mission.id}/runs`)).json()).length;
  const comment = (isPrivate: boolean) => ({
    actor: { nickname: "grace" },
    repository: { full_name: "acme/billing", is_private: isPrivate },
    pullrequest: { id: 3, title: "Round refunds", source: { branch: { name: "fix" }, repository: { full_name: "acme/billing" } } },
    comment: { id: 31, content: { raw: "@majordome please look" } },
  });

  expect((await signedBitbucketEvent(request, "pullrequest:comment_created", comment(true), "wrong")).status()).toBe(401);
  await signedBitbucketEvent(request, "pullrequest:comment_created", comment(false));
  expect(await runs()).toBe(0);
  await signedBitbucketEvent(request, "pullrequest:comment_created", comment(true));
  await expect.poll(runs).toBe(1);
  await request.delete(`${API_URL}/v1/missions/${mission.id}`);
});
