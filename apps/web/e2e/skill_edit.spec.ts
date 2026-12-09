import { test, expect, type Page } from "@playwright/test";
import { API_URL } from "./support/env";
import { listRow, openNew, openRow } from "./support/resources";
import { zip } from "./support/zip";

interface StoredSkill {
  id: string;
  name: string;
  body: string;
  is_active?: boolean;
  files?: string[];
}

async function createSkill(page: Page, data: Record<string, unknown>): Promise<string> {
  const res = await page.request.post(`${API_URL}/v1/skills`, { data: { body: "Instructions", scope: "user", ...data } });
  expect(res.ok()).toBeTruthy();
  return (await res.json()).id;
}

async function stored(page: Page, name: string): Promise<StoredSkill | undefined> {
  const skills: StoredSkill[] = await (await page.request.get(`${API_URL}/v1/skills`)).json();
  return skills.find((s) => s.name === name);
}

async function removeNamed(page: Page, ...names: string[]): Promise<void> {
  const skills: StoredSkill[] = await (await page.request.get(`${API_URL}/v1/skills`)).json();
  for (const skill of skills.filter((s) => names.includes(s.name))) {
    await page.request.delete(`${API_URL}/v1/skills/${skill.id}`);
  }
}

test.describe("The list of skills", () => {
  test("is split by owner and searchable, and a switched-off skill sits at the end, smaller", async ({ page }) => {
    const tag = `${Date.now()}`;
    const names = [`b-review ${tag}`, `a-deploy ${tag}`, `a-old ${tag}`];
    await createSkill(page, { title: names[0], description: "Review a diff" });
    await createSkill(page, { title: names[1], description: "Ship to production" });
    await createSkill(page, { title: names[2], is_active: false });
    try {
      await page.goto("/settings/skills");
      const mine = page.getByTestId("skill-group-me");
      const rows = mine.locator('[data-testid^="skill-item-"]').filter({ hasText: tag });
      await expect(rows).toHaveCount(3);
      // On, by name; then off.
      await expect(rows.nth(0)).toContainText(names[1]);
      await expect(rows.nth(1)).toContainText(names[0]);
      await expect(rows.nth(2)).toContainText(names[2]);
      await expect(rows.nth(2)).toHaveAttribute("data-enabled", "false");
      await expect(mine.getByText("Off · 1")).toBeVisible();

      // The search matches descriptions too.
      await page.getByTestId("skill-search").fill(`production`);
      await expect(page.getByTestId("skill-list").locator('[data-testid^="skill-item-"]').filter({ hasText: tag })).toHaveCount(1);
      await expect(listRow(page, "skill", names[1])).toBeVisible();
      await page.getByTestId("skill-search").fill(`nothing like this ${tag}`);
      await expect(page.getByTestId("skill-empty")).toContainText("No skill matches");
    } finally {
      await removeNamed(page, ...names);
    }
  });

  test("filtered to one owner, it says so and shows everything again in one click", async ({ page }) => {
    const name = `Mine ${Date.now()}`;
    await createSkill(page, { title: name });
    try {
      await page.goto("/settings/skills?owner=org");
      await expect(page.getByTestId("owner-scope-notice")).toContainText("Showing only the organization's skills");
      await expect(listRow(page, "skill", name)).toHaveCount(0);

      await page.getByTestId("owner-scope-show-all").click();
      await expect(page.getByTestId("owner-scope-notice")).toHaveCount(0);
      await expect(listRow(page, "skill", name)).toBeVisible();
      await expect(page).not.toHaveURL(/owner=/);
    } finally {
      await removeNamed(page, name);
    }
  });

  test("starter skills are folded away until asked for", async ({ page }) => {
    await page.goto("/settings/skills");
    await expect(page.getByTestId("starter-skills")).toHaveCount(0);
    await page.getByTestId("starter-skills-toggle").click();
    await expect(page.getByTestId("starter-skills")).toBeVisible();
  });
});

test.describe("Editing a skill", () => {
  test("the editor of a skill far down the list is in view, and a rename is saved", async ({ page }) => {
    const prefix = `Edit skill ${Date.now()}`;
    const names = Array.from({ length: 12 }, (_, i) => `${prefix} ${String(i).padStart(2, "0")}`);
    for (const name of names) await createSkill(page, { title: name });
    try {
      await page.goto("/settings/skills");
      await openRow(page, "skill", names[11]);

      const form = page.getByTestId("skill-form");
      await expect(form).toBeInViewport({ ratio: 0.5 });
      await expect(form.getByTestId("skill-editor-title")).toHaveText("Edit skill");
      await expect(form.getByLabel("Skill Title *")).toHaveValue(names[11]);

      await form.getByLabel("Skill Title *").fill(`${prefix} renamed`);
      await form.getByTestId("skill-save").click();
      await expect(listRow(page, "skill", `${prefix} renamed`)).toHaveAttribute("aria-current", "true");
      expect(await stored(page, `${prefix} renamed`)).toBeTruthy();
    } finally {
      await removeNamed(page, ...names, `${prefix} renamed`);
    }
  });
});

test.describe("Supporting files", () => {
  test("a file added by hand and one uploaded come back when the editor is reopened", async ({ page }) => {
    const title = `Files skill ${Date.now()}`;
    await page.goto("/settings/skills");
    await openNew(page, "skill");

    const form = page.getByTestId("skill-form");
    await form.getByLabel("Skill Title *").fill(title);
    await form.getByLabel("Skill Instructions / Prompt Body *").fill("# Steps\n\nRead references/refund-policy.md before answering.");

    await form.getByTestId("skill-file-add").click();
    await form.getByTestId("skill-file-path-0").fill("references/refund-policy.md");
    await form.getByTestId("skill-file-content-0").fill("Refunds within 30 days.");

    // An uploaded file keeps its name as its path; a script (#!) arrives executable.
    await form.getByTestId("skill-file-upload").setInputFiles({ name: "run.sh", mimeType: "text/x-shellscript", buffer: Buffer.from("#!/bin/sh\necho run") });
    await expect(form.getByTestId("skill-file-path-1")).toHaveValue("run.sh");
    await expect(form.getByTestId("skill-file-executable-1")).toBeChecked();

    try {
      await form.getByTestId("skill-save").click();
      await expect(listRow(page, "skill", title).getByTestId("skill-file-count")).toHaveText("2");

      await page.reload();
      await openRow(page, "skill", title);
      const reopened = page.getByTestId("skill-form");
      await expect(reopened.getByTestId("skill-file-path-0")).toHaveValue("references/refund-policy.md");
      await expect(reopened.getByTestId("skill-file-content-0")).toHaveValue("Refunds within 30 days.");
      await expect(reopened.getByTestId("skill-file-path-1")).toHaveValue("run.sh");
      await expect(reopened.getByTestId("skill-file-content-1")).toHaveValue("#!/bin/sh\necho run");
      await expect(reopened.getByTestId("skill-file-executable-1")).toBeChecked();
    } finally {
      await removeNamed(page, title);
    }
  });

  test("files that could not be loaded are never erased by a save", async ({ page }) => {
    const title = `Kept files ${Date.now()}`;
    const id = await createSkill(page, { title, files: [{ path: "a.md", content: "keep me" }] });
    try {
      await page.route(`**/v1/skills/${id}/files`, (route) => route.fulfill({ status: 500, body: "down" }));
      await page.goto("/settings/skills");
      await openRow(page, "skill", title);
      const form = page.getByTestId("skill-form");
      await expect(form.getByTestId("skill-files-failed")).toBeVisible();
      await expect(form.getByTestId("skill-file-add")).toHaveCount(0);

      await form.getByLabel("Skill Instructions / Prompt Body *").fill("Edited instructions");
      await form.getByTestId("skill-save").click();
      await expect(page.getByRole("status").filter({ hasText: `Updated skill '${title}'` })).toBeVisible();

      const files = await (await page.request.get(`${API_URL}/v1/skills/${id}/files`)).json();
      expect(files).toEqual([{ path: "a.md", content: "keep me", executable: false }]);
      expect((await stored(page, title))?.body).toBe("Edited instructions");
    } finally {
      await page.request.delete(`${API_URL}/v1/skills/${id}`);
    }
  });

  test("a zipped skill folder fills the editor, says what it leaves out, and saves with its files", async ({ page }) => {
    const name = `zip-skill-${Date.now()}`;
    const archive = zip([
      { name: `${name}/SKILL.md`, content: `---\nname: ${name}\ndescription: Fill PDF forms\n---\n\n# Steps\n\nRun scripts/fill.sh.\n` },
      { name: `${name}/scripts/fill.sh`, content: "#!/bin/sh\necho filled", executable: true },
      { name: `${name}/references/fields.md`, content: "# Fields" },
      { name: `${name}/assets/logo.png`, content: Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x00, 0x01]) },
    ]);
    try {
      await page.goto("/settings/skills");
      await openNew(page, "skill");
      const form = page.getByTestId("skill-form");
      await form.getByTestId("skill-import-file").setInputFiles({ name: `${name}.skill`, mimeType: "application/zip", buffer: archive });

      await expect(form.getByLabel("Skill Title *")).toHaveValue(name);
      await expect(form.getByLabel("Short Description")).toHaveValue("Fill PDF forms");
      await expect(form.getByTestId("skill-import-skipped")).toContainText("assets/logo.png (not UTF-8 text)");
      await expect(form.getByTestId("skill-file-path-0")).toHaveValue("references/fields.md");
      await expect(form.getByTestId("skill-file-path-1")).toHaveValue("scripts/fill.sh");
      await expect(form.getByTestId("skill-file-executable-1")).toBeChecked();

      await form.getByTestId("skill-save").click();
      await expect(listRow(page, "skill", name).getByTestId("skill-file-count")).toHaveText("2");
      const skill = await stored(page, name);
      const files = await (await page.request.get(`${API_URL}/v1/skills/${skill!.id}/files`)).json();
      expect(files).toEqual([
        { path: "references/fields.md", content: "# Fields", executable: false },
        { path: "scripts/fill.sh", content: "#!/bin/sh\necho filled", executable: true },
      ]);
    } finally {
      await removeNamed(page, name);
    }
  });
});
