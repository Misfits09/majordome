import { test, expect } from "@playwright/test";
import { API_URL } from "./support/env";
import { openRow } from "./support/resources";

/** Following a repository and going back: what a person decides about a skill's content. */

test("an earlier version of a skill is one click away", async ({ page, request }) => {
  const title = `versions-${Date.now()}`;
  const save = (data: Record<string, unknown>) => request.post(`${API_URL}/v1/skills`, { data: { title, scope: "org", ...data } });
  const skill = (await (await save({ body: "The reviewed steps." })).json()) as { id: string };
  expect((await save({ id: skill.id, body: "A bad change." })).ok()).toBeTruthy();

  try {
    await page.goto("/settings/skills");
    await openRow(page, "skill", title);
    const versions = page.getByTestId("skill-versions");
    await expect(versions.getByTestId("skill-version")).toHaveCount(1);
    await versions.getByTestId("skill-version-restore").click();

    await expect(page.getByLabel("Skill Instructions / Prompt Body *")).toHaveValue("The reviewed steps.");
    await expect(versions.getByTestId("skill-version")).toHaveCount(2);
    const stored = (await (await request.get(`${API_URL}/v1/skills`)).json()) as { id: string; body: string }[];
    expect(stored.find((s) => s.id === skill.id)?.body).toBe("The reviewed steps.");
  } finally {
    await request.delete(`${API_URL}/v1/skills/${skill.id}`);
  }
});

test("connecting warns about following a branch, and a pin needs a full commit", async ({ page, request }) => {
  const repository = `acme/pinned-${Date.now()}`;
  await page.goto("/settings/sources");
  await page.getByTestId("source-connect").click();
  const form = page.getByTestId("source-connect-form");
  await form.getByTestId("source-repository").fill(repository);
  await expect(form.getByTestId("source-branch-warning")).toContainText("no review");

  await form.getByTestId("source-follow").selectOption("commit");
  await expect(form.getByTestId("source-branch-warning")).toBeHidden();
  await form.getByTestId("source-ref").fill("abc1234");
  await expect(form.getByTestId("source-connect-submit")).toBeDisabled();
  await form.getByTestId("source-ref").fill("a".repeat(40));
  await form.getByTestId("source-connect-submit").click();

  const card = page.getByTestId("source-card").filter({ hasText: repository });
  await expect(card).toContainText("pinned at aaaaaaa");
  await card.getByTestId("source-pin").fill("b".repeat(40));
  await card.getByTestId("source-pin-move").click();
  await expect(card).toContainText("pinned at bbbbbbb");

  const sources = (await (await request.get(`${API_URL}/v1/external-sources`)).json()) as { id: string; repository: string; ref: string }[];
  const stored = sources.find((s) => s.repository === repository)!;
  expect(stored.ref).toBe("b".repeat(40));
  await request.delete(`${API_URL}/v1/external-sources/${stored.id}`);
});

test("a synchronised skill is switched off where it is, and stays off", async ({ page }) => {
  // No repository can be read here: the source's skill is served, and its saves kept, by the test.
  let skill = {
    id: "skill-follows",
    name: "deploy",
    title: "deploy",
    description: "Ship it",
    body: "Steps.",
    scope: "user",
    user_id: "dev-user",
    team_id: null,
    is_active: true,
    created_at: 0,
    updated_at: 0,
    overrides: ["org"],
    source: {
      source_id: "src_e2e",
      name: "Agent skills",
      repository: "acme/agent-skills",
      ref: "main",
      path: "deploy",
      plugin: null,
      commit: "abcdef1",
      status: "synced",
      problem: "",
      url: "https://github.com/acme/agent-skills/tree/main/deploy",
      files: [],
    },
  };
  const saves: Record<string, unknown>[] = [];
  await page.route("**/v1/skills", async (route) => {
    if (route.request().method() === "GET") return route.fulfill({ json: [skill] });
    const sent = route.request().postDataJSON() as { is_active: boolean };
    saves.push(sent);
    skill = { ...skill, is_active: sent.is_active };
    return route.fulfill({ json: skill });
  });
  await page.goto("/settings/skills");
  await openRow(page, "skill", "deploy");
  await expect(page.getByTestId("skill-same-name")).toContainText("organization's skill of the same name");
  await page.getByTestId("skill-active").uncheck();
  await page.getByTestId("skill-settings-save").click();
  await expect(page.getByText("Updated skill 'deploy'")).toBeVisible();

  await page.reload();
  await openRow(page, "skill", "deploy");
  await expect(page.getByTestId("skill-active")).not.toBeChecked();
  expect(saves).toHaveLength(1);
  expect(saves[0]).toMatchObject({ id: "skill-follows", body: "Steps.", description: "Ship it", is_active: false });
  expect(saves[0]).not.toHaveProperty("files");
});
