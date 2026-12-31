import AxeBuilder from "@axe-core/playwright";
import { expect, test } from "@playwright/test";
import { API_URL } from "./support/env";

// Imports need the database, which the in-memory stack has not: the answer of the import is
// stubbed here, and tests/unit/test_knowledge_import.py covers what makes it.
for (const { theme, width } of [
  { theme: "dark", width: 1280 },
  { theme: "light", width: 390 },
] as const) {
  test(`a person is told what an import left out (${theme}, ${width}px)`, async ({ page, request }) => {
    await page.emulateMedia({ colorScheme: theme });
    await page.setViewportSize({ width, height: 844 });
    const name = `Imports ${theme} ${Date.now()}`;
    const created = await request.post(`${API_URL}/v1/knowledge/bases`, { data: { name } });
    const { id } = await created.json();
    const notice = "https://docs.example.com/guide is larger than 2 MB: only its beginning was imported.";
    await page.route(`**/v1/knowledge/bases/${id}/import`, (route) =>
      route.fulfill({ json: { documents: [{ id: "d1", title: "Guide", chunk_count: 3 }], notices: [notice] } }),
    );

    await page.goto("/settings/knowledge");
    await page.getByText(name).first().click();
    await page.getByRole("button", { name: "Ingest document" }).click();
    await page.getByTestId("kb-import-source").selectOption("url");
    await page.getByRole("dialog").getByLabel(/address|URL/i).fill("https://docs.example.com/guide");
    await page.getByRole("dialog").getByRole("button", { name: "Add", exact: true }).click();

    const banner = page.getByTestId("knowledge-added");
    await expect(banner).toContainText("as 3 chunks");
    await expect(banner).toContainText(notice);
    const audit = await new AxeBuilder({ page })
      .include('[data-testid="knowledge-added"]')
      .withTags(["wcag2a", "wcag2aa", "wcag21aa"])
      .analyze();
    expect(audit.violations.map((v) => v.id)).toEqual([]);
    expect((await request.delete(`${API_URL}/v1/knowledge/bases/${id}`)).ok()).toBe(true);
  });
}
