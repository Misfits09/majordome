import { test, expect, type Page } from "@playwright/test";
import { expectPartAccessible } from "./support/accessibility";
import { API_URL } from "./support/env";

/** Every removal in settings asks first, and says why when it did not happen. */
interface Panel {
  name: string;
  page: string;
  list: string;
  rows: unknown;
  remove: string;
  confirm: string;
  row: string;
  removeId?: string;
}

const soon = Math.floor(Date.now() / 1000) + 86_400;

const PANELS: Panel[] = [
  {
    name: "an organization's provider key",
    page: "/settings/org/models",
    list: "**/v1/admin/credentials",
    rows: { credentials: [{ id: "c1", label: "Billing key", provider: "anthropic", kind: "api_key", owner: "org", owner_user_id: null, fingerprint: "…abcd", api_base: null, default_for_provider: true, restricted_to_agents: false, shared_with_org_agents: [], created_at: 1 }], shared_by_members: [] },
    remove: "Delete Billing key",
    confirm: "Delete",
    row: "Billing key",
  },
  {
    name: "an outgoing webhook",
    page: "/settings/org/automation",
    list: "**/v1/admin/webhooks",
    rows: { webhooks: [{ id: "w1", url: "https://hooks.example.com/kept", events: ["turn.completed"], description: "", enabled: true, secret_fingerprint: "…abcd" }] },
    remove: "Delete the webhook to https://hooks.example.com/kept",
    confirm: "Delete",
    row: "https://hooks.example.com/kept",
  },
  {
    name: "a spend limit",
    page: "/settings/org/spend",
    list: "**/v1/admin/spend-limits",
    rows: [{ id: "l1", subject_kind: "org", subject_id: null, member_id: null, period: "month", amount_usd: 41.5, mode: "block", warn_at_percent: 80, is_ceiling: false, label: "monthly cap", spent_usd: 0, resets_at: null }],
    remove: "Delete the limit monthly cap",
    confirm: "Delete",
    row: "$41.50",
  },
  {
    name: "an invitation",
    page: "/settings/members",
    list: "**/v1/admin/invites",
    rows: { invites: [{ id: "i1", email: "kept@example.com", role: "member", expires_at: soon, created_at: 1, accepted_at: null }] },
    remove: "Withdraw the invitation for kept@example.com",
    confirm: "Withdraw",
    row: "kept@example.com",
  },
  {
    name: "a repository setup",
    page: "/settings/org/sandboxes",
    list: "**/v1/repository-setups",
    rows: [{ id: "r1", repository: "acme/kept", folder: "", command: "make setup", timeout_seconds: 900, enabled: true, blocks_on_failure: false }],
    remove: "Delete the setup of acme/kept",
    confirm: "Delete",
    row: "acme/kept",
  },
  {
    name: "a remembered approval",
    page: "/settings/user/preferences",
    list: "**/v1/approval-rules",
    rows: { allowed_scopes: ["repository"], rules: [{ id: "a1", scope: "repository", tool: "run_command", command: "make deploy", repository: "acme/kept", last_used_at: null }] },
    remove: "Revoke make deploy in acme/kept",
    confirm: "Revoke",
    row: "make deploy",
  },
  {
    name: "a forge token",
    page: "/settings/github",
    list: "**/v1/user/credentials/gitlab",
    rows: { linked: true, username: "kept-person", url: "https://gitlab.example.com" },
    remove: "Remove",
    // The other forges' panels may hold a token too.
    removeId: "gitlab-token-remove",
    confirm: "Remove",
    row: "Token added for @kept-person",
  },
  {
    name: "an API token",
    page: "/settings/user/api-tokens",
    list: "**/v1/user/api-tokens",
    rows: [{ id: "t1", name: "kept token", user_id: "u", guest: false, created_at: 1, expires_at: soon, last_used_at: null }],
    remove: "Revoke kept token",
    confirm: "Revoke",
    row: "kept token",
  },
  {
    name: "a session template",
    page: "/missions",
    list: "**/v1/templates",
    rows: [{ id: "p1", name: "Kept template", description: "", prompt: "Triage", scope: "user", git_repo: null, permission_mode: "auto" }],
    remove: "Delete template Kept template",
    confirm: "Delete",
    row: "Kept template",
  },
  {
    name: "a connected repository of skills",
    page: "/settings/sources",
    list: "**/v1/external-sources",
    rows: [{ id: "s1", name: "Kept source", repository: "acme/skills", ref: "main", auth: "app", scope: "org", user_id: null, team_id: null, status: "ok", last_commit: "a".repeat(40), last_synced_at: 1, last_error: "", url: "https://github.com/acme/skills", skill_count: 1, notes: [], can_manage: true, attention: [] }],
    remove: "Disconnect Kept source",
    confirm: "Disconnect",
    row: "Kept source",
  },
];

/** The list the panel reads holds one row; removing it is refused. */
async function refuseRemoval(page: Page, panel: Panel): Promise<string[]> {
  const asked: string[] = [];
  await page.route(panel.list, (route) => (route.request().method() === "GET" ? route.fulfill({ json: panel.rows }) : route.fallback()));
  await page.route(`${panel.list}{,/**}`, (route) => {
    if (route.request().method() !== "DELETE") return route.fallback();
    asked.push(route.request().url());
    return route.fulfill({ status: 500, json: { detail: "The database is away." } });
  });
  return asked;
}

test.describe("Removing something in settings", () => {
  for (const panel of PANELS) {
    test(`${panel.name} is removed only once confirmed, and a refusal is said`, async ({ page }) => {
      const asked = await refuseRemoval(page, panel);
      await page.goto(panel.page);
      const button = panel.removeId ? page.getByTestId(panel.removeId) : page.getByRole("button", { name: panel.remove, exact: true });
      await button.click();
      await page.getByTestId("confirm-cancel").click();
      expect(asked).toEqual([]);
      await button.click();
      await page.getByTestId("confirm-dialog").getByRole("button", { name: panel.confirm, exact: true }).click();
      await expect(page.getByTestId("delete-error")).toHaveText("The database is away.");
      await expect(page.getByText(panel.row).first()).toBeVisible();
      expect(asked).toHaveLength(1);
    });
  }

  test("clearing your own settings asks first, and a refusal is said", async ({ page }) => {
    await page.route("**/v1/settings/*", (route) =>
      route.request().method() === "DELETE" ? route.fulfill({ status: 500, json: { detail: "The database is away." } }) : route.fallback(),
    );
    await page.goto("/settings/user/preferences");
    await page.getByRole("button", { name: "Reset my overrides" }).first().click();
    await page.getByTestId("confirm-dialog").getByRole("button", { name: "Reset", exact: true }).click();
    await expect(page.getByTestId("delete-error")).toHaveText("The database is away.");
  });

  test("a provider key confirmed for removal is gone after a reload", async ({ page, request }) => {
    const label = `Short lived ${Date.now().toString(36)}`;
    const res = await request.post(`${API_URL}/v1/user/credentials`, { data: { provider: "anthropic", label, api_key: "not-a-real-key-000000" } });
    expect(res.ok()).toBe(true);
    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto("/settings/user/keys");
    await page.getByRole("button", { name: `Delete ${label}` }).click();
    await expectPartAccessible(page, '[data-testid="confirm-dialog"]');
    await page.getByTestId("confirm-accept").click();
    await expect(page.getByRole("button", { name: `Delete ${label}` })).toHaveCount(0);
    await page.reload();
    await expect(page.getByTestId("credentials-panel-user")).toBeVisible();
    await expect(page.getByTestId("credentials-panel-user").getByText(label)).toHaveCount(0);
  });
});
