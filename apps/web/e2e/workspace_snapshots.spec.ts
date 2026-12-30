import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Page } from "@playwright/test";
import { API_URL } from "./support/env";

async function openSnapshots(page: Page) {
  await page.getByTestId("view-menu-trigger").click();
  await page.getByTestId("turn-inspector-toggle").click();
  return page.getByTestId("snapshots-panel");
}

for (const scheme of ["light", "dark"] as const) {
  test.describe(`workspace snapshots (${scheme})`, () => {
    test.use({ colorScheme: scheme });

    test("one is saved, restored over later changes and deleted", async ({ page, request }) => {
      const created = await request.post(`${API_URL}/v1/sessions`, { data: { title: `Snapshots ${scheme}` } });
      const sessionId: string = (await created.json()).session_id;
      const file = `${API_URL}/v1/sessions/${sessionId}/workspace/file`;
      const write = async (content: string) => {
        const saved = await request.put(file, { data: { path: "notes.md", content } });
        expect(saved.ok(), await saved.text()).toBe(true);
      };
      const read = async () => {
        const answer = await request.get(`${file}?path=notes.md`);
        expect(answer.ok(), await answer.text()).toBe(true);
        return (await answer.json()).content;
      };

      await page.goto(`/chat/${sessionId}`);
      // The sandbox starts, or restarts, with a command.
      const runCommand = async (answers: number) => {
        const composer = page.getByTestId("instruction-input");
        await composer.fill('[stub:call bash_exec {"command": "true"}]');
        await composer.press("Enter");
        await expect(page.getByText(/Stub answer/)).toHaveCount(answers, { timeout: 30_000 });
      };
      await runCommand(1);
      await write("before");

      const panel = await openSnapshots(page);
      await panel.getByTestId("snapshot-create").click();
      await expect(panel.getByTestId("snapshot-item")).toContainText("Saved from the web app");
      await write("after");

      await page.reload();
      await openSnapshots(page);
      await panel.getByTestId("snapshot-restore").click();
      await page.getByRole("button", { name: "Restore workspace" }).click();
      await expect(panel.getByTestId("snapshot-message")).toContainText("Workspace restored.");
      await runCommand(2);
      expect(await read()).toBe("before");

      const audit = () =>
        new AxeBuilder({ page }).include('[data-testid="snapshots-panel"]').withTags(["wcag2a", "wcag2aa", "wcag21aa"]).analyze();
      expect((await audit()).violations.map((v) => v.id)).toEqual([]);
      await page.setViewportSize({ width: 390, height: 844 });
      await page.reload();
      await openSnapshots(page);
      await expect(panel.getByTestId("snapshot-delete")).toBeInViewport();
      expect((await audit()).violations.map((v) => v.id)).toEqual([]);

      await panel.getByTestId("snapshot-delete").click();
      await page.getByRole("alertdialog").getByRole("button", { name: "Delete", exact: true }).click();
      await expect(panel.getByTestId("snapshot-item")).toHaveCount(0);
      await page.reload();
      await openSnapshots(page);
      await expect(panel).toContainText("None yet");
      expect((await (await request.get(`${API_URL}/v1/sessions/${sessionId}/snapshots`)).json()).snapshots).toEqual([]);
    });
  });
}
