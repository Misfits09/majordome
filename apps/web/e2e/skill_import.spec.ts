import { test, expect } from "@playwright/test";
import { API_URL } from "./support/env";
import { listRow, openNew } from "./support/resources";

const SKILL_MD = `---
name: e2e-release-notes
description: Draft release notes from merged pull requests
---

# Release notes

1. List merged PRs since the last tag.
`;

test.describe("Skills: SKILL.md upload", () => {
  test("an uploaded SKILL.md fills the editor, and saving it creates the skill", async ({ page, request }) => {
    await page.goto("/settings/skills");
    await openNew(page, "skill");
    const form = page.getByTestId("skill-form");
    await form.getByTestId("skill-import-file").setInputFiles({ name: "SKILL.md", mimeType: "text/markdown", buffer: Buffer.from(SKILL_MD) });

    // Nothing is saved until the person has read it.
    await expect(form.getByLabel("Skill Title *")).toHaveValue("e2e-release-notes");
    await expect(form.getByLabel("Skill Instructions / Prompt Body *")).toHaveValue(/List merged PRs/);
    let skills = await (await request.get(`${API_URL}/v1/skills`)).json();
    expect(skills.some((s: { name: string }) => s.name === "e2e-release-notes")).toBe(false);

    await form.getByTestId("skill-save").click();
    await expect(listRow(page, "skill", "e2e-release-notes")).toBeVisible();

    skills = await (await request.get(`${API_URL}/v1/skills`)).json();
    const imported = skills.find((s: { name: string }) => s.name === "e2e-release-notes");
    expect(imported.body).toContain("List merged PRs");
    expect(imported.description).toBe("Draft release notes from merged pull requests");
    await request.delete(`${API_URL}/v1/skills/${imported.id}`);
  });

  test("a malformed SKILL.md shows the reason instead of failing silently", async ({ page }) => {
    await page.goto("/settings/skills");
    await openNew(page, "skill");
    await page.getByTestId("skill-import-file").setInputFiles({ name: "SKILL.md", mimeType: "text/markdown", buffer: Buffer.from("no front matter here") });
    await expect(page.getByRole("alert").filter({ hasText: /front matter/i })).toBeVisible();
  });
});
