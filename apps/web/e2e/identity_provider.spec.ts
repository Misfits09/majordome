import { test, expect, type APIRequestContext } from "@playwright/test";
import { expectAccessible, PHONE } from "./support/accessibility";
import { API_URL } from "./support/env";

// People, teams' members and what an identity provider provisions are kept in PostgreSQL only.
test.skip(!process.env.E2E_DATABASE_URL, "needs E2E_DATABASE_URL");

/** The identity provider: it knows the address and the token an owner pasted there, nothing else. */
function provider(request: APIRequestContext, token: string) {
  return async (method: string, path: string, body?: unknown) => {
    const answer = await request.fetch(`${API_URL}/v1/scim/v2${path}`, {
      method,
      headers: { Authorization: `Bearer ${token}`, "Content-Type": "application/scim+json" },
      data: body === undefined ? undefined : JSON.stringify(body),
    });
    return { status: answer.status(), body: answer.status() === 204 ? null : await answer.json() };
  };
}

for (const scheme of ["light", "dark"] as const) {
  test(`an owner sets up groups and provisioning, and sees whom the provider manages (${scheme})`, async ({ browser, playwright }) => {
    const context = await browser.newContext({ colorScheme: scheme, extraHTTPHeaders: { "X-User-Role": "owner" } });
    const page = await context.newPage();
    const run = `${scheme}-${Date.now()}`;
    const email = `ida-${run}@corp.test`;
    const [group, teamName] = [`Platform ${run}`, `Team ${run}`];
    expect((await page.request.post("/v1/admin/users", { data: { email, name: "Ida", role: "admin" } })).status()).toBe(200);
    // Somebody stays an owner: an organization's last one is never demoted or removed.
    const colleague = { email: `ned-${run}@corp.test`, name: "Ned", role: "owner" };
    expect((await page.request.post("/v1/admin/users", { data: colleague })).status()).toBe(200);
    expect((await page.request.post("/v1/teams", { data: { name: teamName } })).status()).toBe(201);

    await page.goto("/settings/members");
    const row = page.getByRole("row").filter({ hasText: email });
    await expect(row).toBeVisible();
    await expect(row.getByText("Identity provider")).toHaveCount(0);

    await page.getByRole("tab", { name: "Identity provider" }).click();
    const mappings = page.getByTestId("group-mappings");
    await mappings.getByLabel("Group", { exact: true }).fill(group);
    await mappings.getByLabel("Gives").selectOption({ label: "Viewer" });
    await mappings.getByRole("button", { name: "Save" }).click();
    await expect(mappings.getByRole("status")).toContainText("Saved");
    await mappings.getByLabel("Group", { exact: true }).fill(group);
    await mappings.getByLabel("Gives").selectOption({ label: teamName });
    await mappings.getByLabel("Role in the team").selectOption("admin");
    await mappings.getByRole("button", { name: "Save" }).click();
    await expect(mappings.getByRole("listitem").filter({ hasText: group })).toHaveText([/Viewer of the organization/, new RegExp(`Admin of the team ${teamName}`)]);

    const scim = page.getByTestId("scim-provisioning");
    await expect(scim.getByTestId("scim-url")).toContainText("/v1/scim/v2");
    await scim.getByLabel("New token for").fill(`Okta ${run}`);
    await scim.getByRole("button", { name: "Create token" }).click();
    const token = (await page.getByTestId("scim-token-value").textContent()) ?? "";
    expect(token).toMatch(/^rcscim_/);
    await expectAccessible(page);
    await page.keyboard.press("Escape");
    await expect(page.getByTestId("scim-token")).toHaveCount(0);
    await expect(page.getByText(token)).toHaveCount(0);

    const outside = await playwright.request.newContext();
    const okta = provider(outside, token);
    const made = await okta("POST", "/Users", { userName: email, active: true });
    expect(made.status).toBe(201);
    const pushed = await okta("POST", "/Groups", { displayName: group, members: [{ value: made.body.id }] });
    expect(pushed.status).toBe(201);

    // Provisioned, and still the administrator somebody made them by hand.
    await page.reload();
    await expect(row.getByText("Identity provider")).toBeVisible();
    const role = page.getByLabel(`Role of ${email}`);
    await expect(role).toHaveValue("admin");
    await page.getByRole("button", { name: `Let their groups decide for ${email}` }).click();
    await page.getByTestId("confirm-accept").click();
    await expect(page.getByTestId("role-change-notice")).toContainText("Viewer");
    await expect(row.getByText("Role by groups")).toBeVisible();
    await expect(role).toHaveValue("viewer");
    await expectAccessible(page);

    await page.getByRole("tab", { name: "Teams" }).click();
    await page.getByRole("button", { name: new RegExp(teamName) }).click();
    const place = page.getByTestId("team-members").getByRole("listitem").filter({ hasText: email });
    await expect(place).toContainText("Group");
    await expect(place).toContainText("Team admin");
    await expect(place.getByRole("button")).toHaveCount(0);

    // Setting a role by hand asks first, then takes them out of their groups' hands.
    await page.getByRole("tab", { name: "Members", exact: true }).click();
    await role.selectOption("member");
    await expect(page.getByTestId("confirm-dialog")).toContainText("by hand");
    await page.getByTestId("confirm-accept").click();
    await expect(row.getByText("Role by groups")).toHaveCount(0);
    await okta("PUT", `/Groups/${pushed.body.id}`, { displayName: group, members: [] });
    await page.reload();
    await expect(role).toHaveValue("member");

    const leaving = { Operations: [{ op: "Replace", path: "active", value: "False" }] };
    expect((await okta("PATCH", `/Users/${made.body.id}`, leaving)).body.active).toBe(false);
    await page.reload();
    await expect(page.getByTestId("former-members")).toContainText(email);
    await expect(row).toHaveCount(0);

    await page.setViewportSize(PHONE);
    await page.getByRole("tab", { name: "Identity provider" }).click();
    await expect(scim.getByTestId("scim-counts")).toContainText("deactivated");
    await expectAccessible(page);
    await scim.getByRole("button", { name: `Revoke the token Okta ${run}` }).click();
    await page.getByTestId("confirm-accept").click();
    await expect(scim.getByText(`Okta ${run}`)).toHaveCount(0);
    expect((await okta("GET", "/Users")).status).toBe(401);
    for (const what of ["Viewer of the organization", `Admin of the team ${teamName}`]) {
      await mappings.getByRole("button", { name: `Remove: ${group}, ${what}` }).click();
      await page.getByTestId("confirm-accept").click();
      await expect(mappings.getByRole("button", { name: `Remove: ${group}, ${what}` })).toHaveCount(0);
    }

    // A colleague who made a token leaves: it stops working, and the page says so.
    const lee = { email: `lee-${run}@corp.test`, name: "Lee", role: "owner" };
    const joined = await page.request.post("/v1/admin/users", { data: lee });
    const known = await page.request.post("/v1/admin/identity-provider/scim-tokens", {
      data: { name: `Lee ${run}` },
      headers: { "X-Tenant-User-Id": (await joined.json()).user.id, "X-User-Role": "owner" },
    });
    const theirs = provider(outside, (await known.json()).token);
    expect((await theirs("GET", "/Users")).status).toBe(200);
    await page.reload();
    await page.getByRole("button", { name: `Remove ${lee.email}` }).click();
    await page.getByTestId("confirm-accept").click();
    await expect(page.getByTestId("role-change-notice")).toContainText("provisioning tokens they had made stopped working");
    await expectAccessible(page);
    expect((await theirs("GET", "/Users")).status).toBe(401);
    await outside.dispose();
    await context.close();
  });
}
