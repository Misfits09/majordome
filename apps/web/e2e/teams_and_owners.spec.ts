import AxeBuilder from "@axe-core/playwright";
import { test, expect, type Page } from "@playwright/test";
import { API_URL } from "./support/env";

async function expectNoBlockingViolations(page: Page): Promise<void> {
  await page.waitForLoadState("networkidle");
  const results = await new AxeBuilder({ page }).withTags(["wcag2a", "wcag2aa", "wcag21aa"]).analyze();
  const blocking = results.violations.filter((v) => v.impact === "serious" || v.impact === "critical");
  expect(blocking.map((v) => `${v.id}: ${v.nodes.slice(0, 3).map((n) => n.target.join(" ")).join(" | ")}`)).toEqual([]);
}

/** A team made through the page, with a name no other spec uses. */
async function createTeam(page: Page, prefix: string): Promise<{ id: string; name: string }> {
  const name = `${prefix} ${Date.now().toString(36)}`;
  await page.goto("/settings/members");
  // The server renders a lone Teams tab with no handler yet; the administrator's Members tab
  // appears once the page is hydrated and knows the role, so a click before it is lost.
  await expect(page.getByTestId("members-tab-members")).toBeVisible();
  await page.getByTestId("members-tab-teams").click();
  await expect(page.getByTestId("members-tab-teams")).toHaveAttribute("aria-selected", "true");
  await page.getByTestId("team-new-name").fill(name);
  const created = page.waitForResponse((res) => res.url().endsWith("/v1/teams") && res.request().method() === "POST");
  await page.getByTestId("team-create").click();
  const response = await created;
  expect(response.status()).toBe(201);
  const { id } = (await response.json()) as { id: string };
  await expect(page.getByTestId("team-detail-name")).toHaveText(name);
  return { id, name };
}

test.describe("settings reorganized by owner", () => {
  test("retired pages land on their new home", async ({ page }) => {
    await page.goto("/settings/user/agents");
    await expect(page).toHaveURL(/\/settings\/agents\?owner=me$/);
    await expect(page.getByTestId("owner-filter-select")).toHaveValue("me");

    await page.goto("/settings/org/users");
    await expect(page).toHaveURL(/\/settings\/members$/);
    await expect(page.getByRole("heading", { level: 1, name: "Members & teams" })).toBeVisible();
  });

  test("the owner filter narrows the navigation, travels in the URL and is remembered", async ({ page }) => {
    await page.goto("/settings/agents");
    const filter = page.getByTestId("owner-filter-select");
    await expect(filter).toHaveValue("all");

    await filter.selectOption("me");
    await expect(page).toHaveURL(/owner=me/);
    // Only pages about the person's own objects remain, and "You" always does.
    await expect(page.getByRole("link", { name: /^Sandboxes/ })).toHaveCount(0);
    await expect(page.getByRole("link", { name: /^My usage/ })).toBeVisible();
    await expect(page.getByRole("link", { name: "Profile", exact: true })).toBeVisible();
    await expect(page.getByRole("link", { name: /^Skills/ })).toHaveAttribute("href", "/settings/skills?owner=me");

    await filter.selectOption("org");
    await expect(page).toHaveURL(/owner=org/);
    await expect(page.getByRole("link", { name: /^Audit log/ })).toBeVisible();
    await expect(page.getByRole("link", { name: /^My usage/ })).toHaveCount(0);

    // A page opened without the parameter gets the remembered choice.
    await page.goto("/settings/skills");
    await expect(page).toHaveURL(/\/settings\/skills\?owner=org/);
    // The list says it is narrowed, so nothing looks lost.
    await expect(page.getByTestId("owner-scope-notice")).toContainText("Showing only the organization's skills");
    await expect(page.getByTestId("skill-group-me")).toHaveCount(0);

    await page.getByTestId("owner-filter-select").selectOption("all");
    await expect(page).toHaveURL(/\/settings\/skills$/);
    await expect(page.getByTestId("owner-scope-notice")).toHaveCount(0);
  });

  test("a member of an organization without teams sees no owner filter", async ({ page }) => {
    await page.route("**/v1/me/access", (route) =>
      route.fulfill({
        json: { org_id: "default_org", org_name: "Default organization", role: "member", roles: ["member"], capabilities: ["create_personal_agents"] },
      }),
    );
    await page.route("**/v1/teams", (route) => route.fulfill({ json: { teams: [] } }));
    await page.goto("/settings/agents");
    await expect(page.getByRole("heading", { level: 1, name: "Agents" })).toBeVisible();
    await expect(page.getByTestId("owner-filter")).toHaveCount(0);
  });

  test("an administrator creates a team and adds a member to it", async ({ page, request }) => {
    // Only members of the organization can join a team: on PostgreSQL the teammate's first call
    // provisions them as one, so adding them below is accepted.
    const teammate = await request.get(`${API_URL}/v1/me/access`, {
      headers: { "X-Tenant-User-Id": "teammate_e2e", "X-User-Role": "developer" },
    });
    expect(teammate.ok()).toBe(true);
    const team = await createTeam(page, "Platform");
    // Searching the organization needs its member directory (a database); the reply is fixed here.
    await page.route(`**/v1/teams/${team.id}/candidates**`, (route) =>
      route.fulfill({ json: { members: [{ user_id: "teammate_e2e", email: "teammate@example.com", name: "Teammate", role: "member" }] } }),
    );
    await page.getByTestId("team-candidate-query").fill("team");
    await page.getByTestId("team-candidate-search").click();
    await page.getByTestId("team-candidate-add-teammate_e2e").click();

    const row = page.getByTestId("team-member-teammate_e2e");
    await expect(row).toBeVisible();
    await page.getByTestId("team-member-role-teammate_e2e").selectOption("admin");
    await expect(page.getByTestId("team-status")).toHaveText("Member saved.");
    await expect(page.getByTestId(`team-item-${team.id}`)).toContainText("1 member");

    // The owner filter offers the team, and naming it opens it on this page.
    await page.getByTestId("owner-filter-select").selectOption(`team:${team.id}`);
    await expect(page).toHaveURL(new RegExp(`owner=team%3A${team.id}|owner=team:${team.id}`));
    await expect(page.getByTestId("team-detail-name")).toHaveText(team.name);
  });

  test("an agent is created for a team, then moved to the organization", async ({ page }) => {
    const team = await createTeam(page, "Agents team");
    await page.goto("/settings/agents");
    await page.getByTestId("agent-new").click();
    const name = `Team helper ${Date.now().toString(36)}`;
    await page.getByTestId("agent-name").fill(name);
    await page.getByTestId("agent-owner").selectOption(`team:${team.id}`);

    const saved = page.waitForResponse((res) => res.url().endsWith("/v1/agents") && res.request().method() === "POST");
    await page.getByTestId("agent-save").click();
    const body = (await (await saved).json()) as { scope: string; team_id: string };
    expect(body.scope).toBe("team");
    expect(body.team_id).toBe(team.id);

    const teamGroup = page.getByTestId(`agent-group-team:${team.id}`);
    await expect(teamGroup.getByText(name)).toBeVisible();
    await expect(teamGroup).toContainText(team.name);

    await page.getByTestId("agent-owner").selectOption("org");
    await page.getByTestId("agent-save").click();
    const dialog = page.getByTestId("confirm-dialog");
    await expect(dialog).toContainText(`the members of the team ${team.name}`);
    await expect(dialog).toContainText("everyone in the organization");
    const moved = page.waitForResponse((res) => res.url().endsWith("/v1/agents") && res.request().method() === "POST");
    await page.getByTestId("confirm-accept").click();
    expect(((await (await moved).json()) as { scope: string }).scope).toBe("org");
    await expect(page.getByTestId("agent-group-org").getByText(name)).toBeVisible();
    await expect(page.getByTestId(`agent-group-team:${team.id}`)).toHaveCount(0);

    // The team owns nothing any more, so it can be deleted.
    await page.goto("/settings/members");
    await page.getByTestId("members-tab-teams").click();
    await page.getByTestId(`team-item-${team.id}`).click();
    await expect(page.getByTestId("team-owned")).toHaveText("Owns nothing yet.");
  });

  test("a team that still owns an object is not deleted, and says why", async ({ page }) => {
    const team = await createTeam(page, "Busy team");
    await page.goto(`/settings/skills?owner=team:${team.id}`);
    await page.getByTestId("skill-new").click();
    const skillName = `Team skill ${Date.now().toString(36)}`;
    await page.getByLabel("Skill Title *").fill(skillName);
    await page.getByLabel("Skill Instructions / Prompt Body *").fill("Prefer small pull requests.");
    await expect(page.getByTestId("skill-owner")).toHaveValue(`team:${team.id}`);
    await page.getByRole("button", { name: "Save skill" }).click();
    await expect(page.getByTestId(`skill-group-team:${team.id}`).getByText(skillName)).toBeVisible();
    await expect(page.getByTestId("skill-form").getByTestId("owner-badge")).toHaveText(team.name);

    await page.goto("/settings/members");
    await page.getByTestId("members-tab-teams").click();
    await page.getByTestId(`team-item-${team.id}`).click();
    await expect(page.getByTestId("team-owned")).toHaveText("Owns 1 skills.");
    await page.getByTestId("team-delete").click();
    await page.getByTestId("confirm-accept").click();
    await expect(page.getByTestId("team-status")).toContainText("still owns 1 skills");
  });
});

test.describe("moving and binding under a team", () => {
  test("a personal knowledge base is moved to a team", async ({ page }) => {
    const team = await createTeam(page, "Knowledge team");
    await page.goto("/settings/knowledge");
    await page.getByRole("button", { name: "New collection", exact: true }).click();
    const name = `Runbooks ${Date.now().toString(36)}`;
    await page.getByTestId("knowledge-owner").selectOption("me");
    await page.getByLabel("Collection Name *").fill(name);
    const created = page.waitForResponse((res) => res.url().endsWith("/v1/knowledge/bases") && res.request().method() === "POST");
    await page.getByTestId("kb-submit").click();
    const { id } = (await (await created).json()) as { id: string };

    await page.getByTestId(`kb-edit-${id}`).click();
    await page.getByTestId("knowledge-owner").selectOption(`team:${team.id}`);
    await page.getByTestId("kb-submit").click();
    const dialog = page.getByTestId("confirm-dialog");
    await expect(dialog).toContainText("only you");
    await expect(dialog).toContainText(`the members of the team ${team.name}`);
    const moved = page.waitForResponse((res) => res.url().endsWith(`/v1/knowledge/bases/${id}`) && res.request().method() === "PATCH");
    await page.getByTestId("confirm-accept").click();
    const body = (await (await moved).json()) as { scope: string; team_id: string };
    expect(body).toMatchObject({ scope: "team", team_id: team.id });

    await expect(page.getByTestId(`kb-group-team:${team.id}`).getByText(name)).toBeVisible();
    await expect(page.getByTestId("kb-group-me").getByText(name)).toHaveCount(0);
  });

  test("a team administrator binds a key shared with the team's agent, never an organization key", async ({ page }) => {
    const team = await createTeam(page, "Binding team");
    const agentResponse = await page.request.post("/v1/agents", {
      data: {
        id: `persona-team-${Date.now().toString(36)}`,
        name: `Team bound ${Date.now().toString(36)}`,
        role_title: "Specialist",
        system_prompt: "Work carefully.",
        model: "",
        scope: "team",
        team_id: team.id,
      },
    });
    expect(agentResponse.status()).toBe(200);
    const agent = (await agentResponse.json()) as { id: string; name: string };
    const key = (id: string, label: string, shared: string[]) => ({
      id, label, provider: "anthropic", kind: "api_key", owner: "user", owner_user_id: "member_user", fingerprint: "ab12",
      api_base: null, default_for_provider: false, restricted_to_agents: false, shared_with_org_agents: shared, created_at: 0,
    });  // prettier-ignore

    // The page as a plain member who administers the team.
    await page.route("**/v1/me/access", (route) =>
      route.fulfill({ json: { org_id: "default_org", org_name: "Default organization", role: "member", roles: ["member"], capabilities: ["bring_own_keys"] } }),
    );
    await page.route("**/v1/teams", (route) =>
      route.fulfill({ json: { teams: [{ ...team, description: "", member_count: 1, my_role: "admin", can_manage: true }] } }),
    );
    // What the API offers this person on the agent (the test stack runs every call as the
    // development administrator, so the member's answer is fixed here).
    await page.route(`**/v1/agents/${agent.id}/bindable-credentials`, (route) =>
      route.fulfill({ json: [key("cred_shared", "Shared with the agent", [agent.id])] }),
    );
    await page.route("**/v1/user/credentials", (route) =>
      route.fulfill({ json: [key("cred_shared", "Shared with the agent", [agent.id]), key("cred_private", "Not shared", [])] }),
    );
    await page.goto(`/settings/agents?owner=team:${team.id}`);
    await page.getByTestId(`agent-item-${agent.id}`).click();
    await page.getByTestId("agent-section-model").click();

    await expect(page.getByTestId("agent-team-binding-note")).toContainText("Organization keys are bound by organization administrators");
    const options = page.getByTestId("agent-bind-credential").locator("option");
    await expect(options).toHaveText(["Choose a credential", "Shared with the agent (anthropic)"]);
    await page.getByTestId("agent-bind-credential").selectOption("cred_shared");
    await page.getByTestId("agent-bind").click();
    await expect(page.getByTestId("agent-binding-anthropic")).toContainText("Shared with the agent");
  });
});

async function createTeamAgent(page: Page, teamId: string): Promise<{ id: string; name: string }> {
  const stamp = Date.now().toString(36);
  const res = await page.request.post("/v1/agents", {
    data: { id: `persona-t-${stamp}`, name: `Team agent ${stamp}`, role_title: "Specialist", system_prompt: "Work carefully.", model: "", scope: "team", team_id: teamId },
  });
  expect(res.status()).toBe(200);
  return (await res.json()) as { id: string; name: string };
}

test.describe("who may use a team's agent", () => {
  test("what is chosen while its access is still loading is what gets saved", async ({ page }) => {
    const team = await createTeam(page, "Slow team");
    const agent = await createTeamAgent(page, team.id);
    // Every read of the access is slow, and the last one ends after the choice is made.
    let reads = 0;
    await page.route(`**/v1/agents/${agent.id}/access`, async (route) => {
      if (route.request().method() === "GET") await new Promise((resolve) => setTimeout(resolve, 400 * ++reads));
      await route.continue();
    });
    await page.goto(`/settings/agents?owner=team:${team.id}`);
    await page.getByTestId(`agent-item-${agent.id}`).click();
    await page.getByTestId("agent-section-access").click();

    const access = page.getByTestId("agent-access");
    await access.getByTestId("agent-access-guests").check();
    await page.waitForTimeout(1000);
    await expect(access.getByTestId("agent-access-guests")).toBeChecked();
    const saved = page.waitForResponse((res) => res.url().endsWith(`/v1/agents/${agent.id}/access`) && res.request().method() === "PUT");
    await access.getByTestId("agent-access-save").click();
    const body = (await (await saved).json()) as { grants: { principal_kind: string }[] };
    expect(body.grants.map((g) => g.principal_kind)).toEqual(["guests"]);
  });

  test("its Access tab keeps it the team's by default and opens it to guests", async ({ page }) => {
    const team = await createTeam(page, "Access team");
    const agent = await createTeamAgent(page, team.id);
    await page.goto(`/settings/agents?owner=team:${team.id}`);
    await page.getByTestId(`agent-item-${agent.id}`).click();
    await page.getByTestId("agent-section-access").click();

    const access = page.getByTestId("agent-access");
    await expect(access.getByTestId("agent-access-team")).toBeChecked();
    await expect(access).toContainText("No grants: the team only.");

    await access.getByTestId("agent-access-guests").check();
    const saved = page.waitForResponse((res) => res.url().endsWith(`/v1/agents/${agent.id}/access`) && res.request().method() === "PUT");
    await access.getByTestId("agent-access-save").click();
    const body = (await (await saved).json()) as { grants: { principal_kind: string }[] };
    expect(body.grants.map((g) => g.principal_kind)).toEqual(["guests"]);
    await expect(access.getByRole("status")).toHaveText("Access saved.");
    await expect(access.getByTestId("agent-access-team")).toBeChecked();
    await expectNoBlockingViolations(page);
  });
});

test.describe("a team's keys and limits", () => {
  test("a team's keys are added, rotated and deleted from Models & keys", async ({ page }) => {
    const team = await createTeam(page, "Keys team");
    await page.goto(`/settings/org/models?owner=team:${team.id}`);
    await expect(page.getByTestId("credentials-panel-org")).toHaveCount(0);
    const panel = page.getByTestId(`credentials-panel-team-${team.id}`);
    await expect(panel.getByRole("heading", { name: `Team keys · ${team.name}` })).toBeVisible();

    await panel.getByLabel("Label").fill("Team Anthropic");
    await panel.getByTestId(`credential-key-team-${team.id}`).fill("sk-ant-team-key-0123456789");
    const created = page.waitForResponse((res) => res.url().endsWith(`/v1/teams/${team.id}/credentials`) && res.request().method() === "POST");
    await panel.getByTestId(`credential-save-team-${team.id}`).click();
    const credential = (await (await created).json()) as { id: string; owner: string; team_id: string };
    expect(credential).toMatchObject({ owner: "team", team_id: team.id });

    const row = panel.getByTestId(`credential-${credential.id}`);
    await expect(row.getByTestId("owner-badge")).toHaveText(team.name);
    await row.getByRole("button", { name: "Rotate Team Anthropic" }).click();
    await row.getByLabel("New key").fill("sk-ant-team-key-rotated-99");
    const rotated = page.waitForResponse((res) => res.url().endsWith(`/credentials/${credential.id}/rotate`));
    await row.getByRole("button", { name: "Rotate", exact: true }).click();
    expect((await rotated).status()).toBe(200);

    await row.getByRole("button", { name: "Delete Team Anthropic" }).click();
    await page.getByTestId("confirm-accept").click();
    await expect(panel.getByTestId(`credential-${credential.id}`)).toHaveCount(0);

    // The Everything view of an administrator shows the organization's keys and each team's.
    await page.getByTestId("owner-filter-select").selectOption("all");
    await expect(page.getByTestId("credentials-panel-org")).toBeVisible();
    await expect(page.getByTestId(`credentials-panel-team-${team.id}`)).toBeVisible();
  });

  test("a team's limits: its own are changed, the organization's on it are read-only", async ({ page }) => {
    const team = await createTeam(page, "Limits team");
    const agent = await createTeamAgent(page, team.id);

    // The organization limits the team from its own view.
    await page.goto("/settings/org/spend?owner=org");
    const orgForm = page.getByTestId("spend-limits-panel").getByTestId("spend-limit-form");
    await orgForm.getByTestId("spend-limit-subject").selectOption("team");
    await orgForm.getByTestId("spend-limit-team").selectOption(team.id);
    await orgForm.getByTestId("spend-limit-amount").fill("777");
    const orgLimit = page.waitForResponse((res) => res.url().endsWith("/v1/admin/spend-limits") && res.request().method() === "POST");
    await orgForm.getByTestId("spend-limit-save").click();
    const orgOwned = (await (await orgLimit).json()) as { id: string };

    await page.getByTestId("owner-filter-select").selectOption(`team:${team.id}`);
    const panel = page.getByTestId(`spend-limits-panel-team-${team.id}`);
    await expect(page.getByTestId("spend-limits-panel")).toHaveCount(0);
    const orgRow = panel.getByTestId(`spend-limit-${orgOwned.id}`);
    await expect(orgRow.getByTestId("spend-limit-org-note")).toHaveText("Set by the organization");
    await expect(orgRow.getByRole("button", { name: /Delete the limit/ })).toHaveCount(0);
    await expect(orgRow.getByRole("button", { name: "block" })).toBeDisabled();

    // The team limits one of its agents.
    const form = panel.getByTestId("spend-limit-form");
    await expect(form.getByTestId("spend-limit-subject").locator("option")).toHaveText(["The team", "One of its agents", "One of its agents, for each member"]);
    await form.getByTestId("spend-limit-subject").selectOption("agent");
    await form.getByTestId("spend-limit-agent").selectOption(agent.id);
    await form.getByTestId("spend-limit-amount").fill("55");
    const teamLimit = page.waitForResponse((res) => res.url().endsWith(`/v1/teams/${team.id}/spend-limits`) && res.request().method() === "POST");
    await form.getByTestId("spend-limit-save").click();
    const created = (await (await teamLimit).json()) as { id: string; team_id: string };
    expect(created.team_id).toBe(team.id);
    const teamRow = panel.getByTestId(`spend-limit-${created.id}`);
    await expect(teamRow).toContainText(agent.name);
    await teamRow.getByRole("button", { name: "block" }).click();
    await expect(teamRow.getByRole("button", { name: "warn" })).toBeVisible();
    await teamRow.getByRole("button", { name: /Delete the limit/ }).click();
    await page.getByTestId("confirm-accept").click();
    await expect(panel.getByTestId(`spend-limit-${created.id}`)).toHaveCount(0);
  });

  test("the agent editor offers the keys the API says are bindable, the team's included", async ({ page }) => {
    const team = await createTeam(page, "Bindable team");
    const agent = await createTeamAgent(page, team.id);
    const key = await page.request.post(`/v1/teams/${team.id}/credentials`, {
      data: { provider: "anthropic", api_key: "sk-ant-bindable-0123456789", label: "Team bindable key" },
    });
    expect(key.status()).toBe(200);
    const { id: keyId } = (await key.json()) as { id: string };

    const listed = page.waitForResponse((res) => res.url().endsWith(`/v1/agents/${agent.id}/bindable-credentials`));
    await page.goto(`/settings/agents?owner=team:${team.id}`);
    await page.getByTestId(`agent-item-${agent.id}`).click();
    await page.getByTestId("agent-section-model").click();
    const response = await listed;
    expect(response.status(), await response.text()).toBe(200);
    const bindable = (await response.json()) as { id: string }[];
    expect(bindable.map((c) => c.id)).toContain(keyId);

    await page.getByTestId("agent-bind-credential").selectOption(keyId);
    await page.getByTestId("agent-bind").click();
    await expect(page.getByTestId("agent-binding-anthropic")).toContainText("Team bindable key");
    const saved = page.waitForResponse((res) => res.url().endsWith("/v1/agents") && res.request().method() === "POST");
    await page.getByTestId("agent-save").click();
    expect((await saved).status()).toBe(200);
  });
});

test.describe("a team's defaults and sandboxes", () => {
  test("a team sets a default for its agents' turns; a key the organization locked stays locked", async ({ page }) => {
    // Lock one organization default for the length of the test, keeping every stored value.
    const stored = (await (await page.request.get("/v1/admin/settings/user_preferences")).json()) as {
      config: Record<string, unknown>;
      locked_keys: string[];
    };
    const put = (locked: string[]) =>
      page.request.put("/v1/admin/settings/user_preferences", { data: { config: stored.config, locked_keys: locked } });
    expect((await put([...stored.locked_keys, "suggest_next_questions"])).status()).toBe(200);
    try {
      const team = await createTeam(page, "Defaults team");
      const panel = page.getByTestId("team-defaults");
      await expect(panel.getByTestId("team-defaults-domain")).toHaveValue("user_preferences");
      const scope = `team-${team.id}-user_preferences`;

      await panel.getByTestId(`settings-advanced-${scope}`).click();
      const prefix = page.getByTestId(`settings-field-${scope}-git_branch_prefix`);
      await expect(prefix).toBeEnabled();
      await prefix.fill("platform/");
      const saved = page.waitForResponse(
        (res) => res.url().endsWith(`/v1/teams/${team.id}/settings/user_preferences`) && res.request().method() === "PUT",
      );
      await page.getByTestId("settings-save-all").click();
      expect(((await (await saved).json()) as { config: Record<string, unknown> }).config).toEqual({ git_branch_prefix: "platform/" });
      await expect(page.getByTestId(`settings-inheritance-${scope}-git_branch_prefix`)).toHaveText(`From team "${team.name}"`);

      // Locked by the organization: shown, not editable.
      await expect(page.getByTestId(`settings-field-${scope}-suggest_next_questions`)).toBeDisabled();
      await expect(panel.locator(`#setting-${scope}-suggest_next_questions`)).toContainText("LOCKED BY ORG");

      // Back to the organization's value.
      await page.getByTestId(`settings-inheritance-${scope}-git_branch_prefix`).getByRole("button", { name: "Use the organization's value" }).click();
      await expect(page.getByTestId(`settings-inheritance-${scope}-git_branch_prefix`)).not.toContainText("From team");
    } finally {
      await put(stored.locked_keys);
    }
  });

  test("choosing another team asks before dropping what one team's defaults hold unsaved", async ({ page }) => {
    const first = await createTeam(page, "Unsaved team");
    const second = await createTeam(page, "Other team");
    await page.getByTestId(`team-item-${first.id}`).click();
    const panel = page.getByTestId("team-defaults");
    const scope = `team-${first.id}-user_preferences`;
    await panel.getByTestId(`settings-advanced-${scope}`).click();
    const prefix = page.getByTestId(`settings-field-${scope}-git_branch_prefix`);
    await expect(prefix).toBeEnabled();
    await prefix.fill("half/");

    await page.getByTestId(`team-item-${second.id}`).click();
    await expect(page.getByTestId("confirm-dialog")).toContainText("Discard your unsaved changes?");
    await page.getByRole("button", { name: "Cancel" }).click();
    await expect(prefix).toHaveValue("half/");
    await page.getByTestId(`team-item-${second.id}`).click();
    await page.getByTestId("confirm-accept").click();
    await expect(prefix).toHaveCount(0);
    await page.reload();
    await expect(page.getByTestId("settings-unsaved")).toHaveCount(0);
  });

  test("a team's sandbox types are added, edited and removed; a team agent may pick one", async ({ page }) => {
    const team = await createTeam(page, "Sandbox team");
    await page.goto(`/settings/org/sandboxes?owner=team:${team.id}`);
    await expect(page.getByTestId("sandbox-catalogue")).toHaveCount(0);
    const panel = page.getByTestId(`sandbox-catalogue-team-${team.id}`);
    await panel.getByTestId("team-sandbox-add").click();
    const name = `GPU box ${Date.now().toString(36)}`;
    await panel.getByTestId("sandbox-name").fill(name);
    await panel.getByTestId("sandbox-image").fill("registry.example.com/team/gpu:1");
    const created = page.waitForResponse((res) => res.url().endsWith(`/v1/teams/${team.id}/sandboxes`) && res.request().method() === "POST");
    await panel.getByTestId("sandbox-save").click();
    const box = (await (await created).json()) as { id: string; team_id: string };
    expect(box.team_id).toBe(team.id);

    const row = panel.getByTestId("team-sandbox-row").filter({ hasText: name });
    await expect(row.getByTestId("owner-badge")).toHaveText(team.name);
    await expect(row.getByTestId("sandbox-make-default")).toHaveCount(0);
    await row.getByTestId("sandbox-edit").click();
    await panel.getByTestId("sandbox-cpu").fill("2");
    const patched = page.waitForResponse((res) => res.url().endsWith(`/v1/teams/${team.id}/sandboxes/${box.id}`) && res.request().method() === "PATCH");
    await panel.getByTestId("sandbox-save").click();
    expect((await patched).status()).toBe(200);
    await expect(panel.getByTestId("team-sandbox-row").filter({ hasText: name })).toContainText("2 CPU");

    // The team's agent offers the team's type, named with its team.
    const agent = await createTeamAgent(page, team.id);
    await page.goto(`/settings/agents?owner=team:${team.id}`);
    await page.getByTestId(`agent-item-${agent.id}`).click();
    await page.getByTestId("agent-section-sandbox").click();
    await page.getByTestId("agent-sandbox").selectOption(box.id);
    await expect(page.getByTestId("agent-sandbox").locator("option:checked")).toHaveText(`${name} · ${team.name}`);
    const saved = page.waitForResponse((res) => res.url().endsWith("/v1/agents") && res.request().method() === "POST");
    await page.getByTestId("agent-save").click();
    expect(((await (await saved).json()) as { sandbox_id: string }).sandbox_id).toBe(box.id);

    // An organization agent is not offered it.
    await page.goto("/settings/agents?owner=org");
    await page.getByTestId("agent-item-persona-general").click();
    await page.getByTestId("agent-section-sandbox").click();
    await expect(page.getByTestId("agent-sandbox").locator(`option[value="${box.id}"]`)).toHaveCount(0);

    // In the composer, a member of the team sees the type with its team's name (the test stack's
    // API runs as the development identity, `dev_user`).
    expect((await page.request.put(`/v1/teams/${team.id}/members/dev_user`, { data: { role: "member" } })).status()).toBe(200);
    try {
      await page.goto("/chat/draft");
      await expect(page.getByTestId("sandbox-picker").locator(`option[value="${box.id}"]`)).toHaveText(`${name} · ${team.name}`);
    } finally {
      // The in-memory stack outlives the test: a membership left behind would leak into others.
      await page.request.delete(`/v1/teams/${team.id}/members/dev_user`);
    }

    await page.goto(`/settings/org/sandboxes?owner=team:${team.id}`);
    await page.getByTestId(`sandbox-catalogue-team-${team.id}`).getByRole("button", { name: `Remove ${name}` }).click();
    await expect(page.getByTestId(`sandbox-catalogue-team-${team.id}`).getByText(name)).toHaveCount(0);
  });

  test("a team administrator's sandbox form has no placement profile and says the organization's sizes", async ({ page }) => {
    const team = await createTeam(page, "Sizing team");
    await page.route("**/v1/me/access", (route) =>
      route.fulfill({ json: { org_id: "default_org", org_name: "Default organization", role: "member", roles: ["member"], capabilities: [] } }),
    );
    await page.route("**/v1/teams", (route) =>
      route.fulfill({ json: { teams: [{ ...team, description: "", member_count: 1, my_role: "admin", can_manage: true }] } }),
    );
    await page.goto(`/settings/org/sandboxes?owner=team:${team.id}`);
    const panel = page.getByTestId(`sandbox-catalogue-team-${team.id}`);
    await panel.getByTestId("team-sandbox-add").click();
    await expect(panel.getByTestId("sandbox-profile")).toHaveCount(0);
    await expect(panel.getByText(/the organization's sandbox settings/).first()).toBeVisible();
  });
});

test.describe("move previews", () => {
  test("moving a sandbox type an organization agent starts in to a team is refused, with the agent named", async ({ page }) => {
    const team = await createTeam(page, "Move team");
    const stamp = Date.now().toString(36);
    const box = await page.request.post("/v1/admin/sandboxes", { data: { name: `Shared box ${stamp}`, image: "registry.example.com/box:1" } });
    expect(box.status()).toBe(200);
    const { id: boxId, name: boxName } = (await box.json()) as { id: string; name: string };
    const agent = await page.request.post("/v1/agents", {
      data: { id: `persona-mv-${stamp}`, name: `Boxed agent ${stamp}`, role_title: "S", system_prompt: "x", model: "", scope: "org", sandbox_id: boxId },
    });
    expect(agent.status()).toBe(200);

    await page.goto("/settings/org/sandboxes?owner=org");
    const row = page.getByTestId("sandbox-catalogue").getByTestId("sandbox-row").filter({ hasText: boxName });
    await row.getByTestId("sandbox-move").click();
    const dialog = page.getByTestId("confirm-dialog");
    await expect(dialog.getByTestId("confirm-accept")).toBeDisabled();
    await dialog.getByTestId("move-owner").selectOption(`team:${team.id}`);
    await expect(dialog.getByTestId("move-problem-breaks")).toContainText(`Boxed agent ${stamp}`);
    await expect(dialog.getByTestId("move-refused")).toContainText("would break");
    await expect(dialog.getByTestId("confirm-accept")).toBeDisabled();
    await dialog.getByTestId("confirm-cancel").click();
    await page.request.delete(`/v1/agents/persona-mv-${stamp}`);
    await page.request.delete(`/v1/admin/sandboxes/${boxId}`);
  });

  test("an organization key moves to a team after its preview", async ({ page }) => {
    const team = await createTeam(page, "Key move team");
    const key = await page.request.post("/v1/admin/credentials", {
      data: { provider: "anthropic", api_key: "sk-ant-move-0123456789", label: `Movable key ${Date.now().toString(36)}` },
    });
    expect(key.status()).toBe(200);
    const { id, label } = (await key.json()) as { id: string; label: string };
    await page.goto("/settings/org/models?owner=org");
    await page.getByTestId(`credential-move-${id}`).click();
    const dialog = page.getByTestId("confirm-dialog");
    await dialog.getByTestId("move-owner").selectOption(`team:${team.id}`);
    await expect(dialog.getByTestId("move-audience")).toContainText(`the members of the team ${team.name}`);
    const moved = page.waitForResponse((res) => res.url().endsWith(`/v1/credentials/${id}/move`));
    await dialog.getByTestId("confirm-accept").click();
    expect((await moved).status()).toBe(200);
    await page.goto(`/settings/org/models?owner=team:${team.id}`);
    await expect(page.getByTestId(`credentials-panel-team-${team.id}`).getByText(label)).toBeVisible();
  });
});

for (const scheme of ["light", "dark"] as const) {
  test.describe(`teams pages, WCAG 2.1 AA (${scheme})`, () => {
    test.use({ colorScheme: scheme });
    test("the teams tab and a team's detail have no serious or critical violations", async ({ page }) => {
      await createTeam(page, `A11y ${scheme}`);
      await expectNoBlockingViolations(page);
    });

    test("a team's keys, limits and sandboxes have no serious or critical violations", async ({ page }) => {
      const team = await createTeam(page, `A11y keys ${scheme}`);
      for (const [path, testId] of [
        [`/settings/org/models?owner=team:${team.id}`, `credentials-panel-team-${team.id}`],
        [`/settings/org/spend?owner=team:${team.id}`, `spend-limits-panel-team-${team.id}`],
        [`/settings/org/sandboxes?owner=team:${team.id}`, `sandbox-catalogue-team-${team.id}`],
      ] as const) {
        await page.goto(path);
        await expect(page.getByTestId(testId)).toBeVisible();
        await expectNoBlockingViolations(page);
      }
    });

    test("a team's defaults have no serious or critical violations", async ({ page }) => {
      await createTeam(page, `A11y defaults ${scheme}`);
      await expect(page.getByTestId("team-defaults").locator("[data-testid^=settings-form-]")).toBeVisible();
      await expectNoBlockingViolations(page);
    });
  });
}
