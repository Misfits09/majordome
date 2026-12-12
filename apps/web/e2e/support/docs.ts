import type { Page } from "@playwright/test";

/** What every documentation image shares: a signed-in person in an organization, and no first-visit popover. */
export async function asAda(page: Page, options: { sidebar?: boolean } = {}): Promise<void> {
  await page.addInitScript((sidebar) => {
    try {
      localStorage.setItem("majordome.composerHintsSeen", "1");
      localStorage.setItem("majordome.sidebar.open", sidebar ? "open" : "closed");
    } catch {
      // Storage blocked: nothing to set.
    }
  }, options.sidebar ?? false);
  await page.route("**/api/auth/me", (route) =>
    route.fulfill({ json: { id: "ada", name: "Ada Lovelace", email: "ada@acme.example", org_id: "Acme", roles: ["admin"] } }),
  );
  await page.route("**/v1/me/access", async (route) => {
    const response = await route.fetch();
    const access = (await response.json()) as Record<string, unknown>;
    await route.fulfill({ response, json: { ...access, org_name: "Acme" } });
  });
}
