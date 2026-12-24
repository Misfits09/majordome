import { createHmac } from "node:crypto";
import AxeBuilder from "@axe-core/playwright";
import { test, expect, type APIRequestContext, type Page } from "@playwright/test";
import { API_URL } from "./support/env";

async function newTeam(request: APIRequestContext, prefix: string): Promise<{ id: string; name: string }> {
  const res = await request.post(`${API_URL}/v1/teams`, { data: { name: `${prefix} ${Date.now().toString(36)}` } });
  expect(res.status()).toBe(201);
  return (await res.json()) as { id: string; name: string };
}

async function expectNoBlockingViolations(page: Page): Promise<void> {
  await page.waitForLoadState("networkidle");
  const results = await new AxeBuilder({ page }).withTags(["wcag2a", "wcag2aa", "wcag21aa"]).analyze();
  const blocking = results.violations.filter((v) => v.impact === "serious" || v.impact === "critical");
  expect(blocking.map((v) => `${v.id}: ${v.nodes.slice(0, 3).map((n) => n.target.join(" ")).join(" | ")}`)).toEqual([]);
}

test.describe("Missions", () => {
  test("a pull request review mission is created from its preset for a team", async ({ page, request }) => {
    const team = await newTeam(request, "Review team");
    await page.goto("/");
    await page.getByTestId("sidebar-missions-link").click();
    await expect(page).toHaveURL(/\/missions/);

    await page.getByTestId("mission-new").click();
    await page.getByTestId("mission-preset-pr-review").click();
    await expect(page.getByTestId("mission-trigger-0-source-github_pr")).toHaveAttribute("aria-checked", "true");
    // Each step of the flow says what it holds without being opened.
    await expect(page.getByTestId("mission-step-agent-summary")).toContainText("reviews the pull request");
    await expect(page.getByTestId("mission-step-deliver-summary")).toContainText("A pull request review");
    await page.getByTestId("mission-step-agent").click();
    await expect(page.getByTestId("mission-mode-review")).toHaveAttribute("aria-checked", "true");
    await page.getByTestId("mission-step-deliver").click();
    await expect(page.getByTestId("mission-delivery-github_review")).toBeVisible();
    await page.getByTestId("mission-owner").selectOption(`team:${team.id}`);
    const name = `PR review ${Date.now().toString(36)}`;
    await page.getByTestId("mission-name").fill(name);

    const created = page.waitForResponse((res) => res.url().endsWith("/v1/missions") && res.request().method() === "POST");
    await page.getByTestId("mission-save").click();
    const body = (await (await created).json()) as { scope: string; team_id: string; mode: string; deliveries: { kind: string }[] };
    expect(body).toMatchObject({ scope: "team", team_id: team.id, mode: "review" });
    expect(body.deliveries.map((d) => d.kind)).toContain("github_review");

    const card = page.getByTestId(`mission-group-team:${team.id}`).getByTestId("mission-item").filter({ hasText: name });
    await expect(card.getByTestId("owner-badge")).toHaveText(team.name);
    await expect(card).toContainText("A pull request review");
  });

  test("Run now starts a run, listed with its session; a mission is paused and deleted", async ({ page, request }) => {
    const name = `Nightly triage ${Date.now().toString(36)}`;
    const res = await request.post(`${API_URL}/v1/missions`, {
      data: { name, instructions: "Triage new issues", triggers: [{ source: "schedule", schedule: "0 3 * * *" }] },
    });
    expect(res.status()).toBe(200);
    await page.goto("/missions");
    const card = page.getByTestId("mission-item").filter({ hasText: name });
    await expect(card).toContainText("Every night at 03:00");

    await card.getByTestId("mission-run").click();
    const run = card.getByTestId("mission-runs").getByTestId("mission-run").first();
    await expect(run).toBeVisible();
    await expect(run.getByRole("link", { name: "Open the session" })).toHaveAttribute("href", /\/chat\/.+/);

    await card.getByTestId("mission-toggle").uncheck();
    await expect(card).toContainText("paused");
    await card.getByRole("button", { name: `Delete ${name}` }).click();
    await page.getByTestId("confirm-accept").click();
    await expect(card).toHaveCount(0);
  });

  test("a webhook mission shows its secret once, and a signed call starts a run", async ({ page, request }) => {
    await page.goto("/missions");
    await page.getByTestId("mission-new").click();
    const name = `Alert triage ${Date.now().toString(36)}`;
    await page.getByTestId("mission-name").fill(name);
    await page.getByTestId("mission-start-webhook").click();
    await page.getByTestId("mission-step-task").click();
    await page.getByTestId("mission-instructions").fill("Triage the alert");
    await page.getByTestId("mission-step-deliver").click();
    await page.getByTestId("mission-delivery-toggle-webhook").click();
    await page.getByTestId("mission-webhook-url").fill("https://hooks.example.com/majordome");
    // The result schema is an advanced setting.
    await expect(page.getByTestId("mission-webhook-schema")).toHaveCount(0);
    await page.getByTestId("mission-advanced").click();
    await page.getByTestId("mission-webhook-schema").fill("{ not json");
    await page.getByTestId("mission-save").click();
    await expect(page.getByTestId("mission-error")).toHaveText("The schema is not valid JSON.");
    // Saving checks a webhook delivery's URL resolves to a public address: no network here, so
    // the run reports to its session only.
    await page.getByTestId("mission-delivery-toggle-webhook").click();
    await expect(page.getByTestId("mission-delivery-webhook")).toHaveCount(0);
    await expect(page.getByTestId("mission-save")).toBeDisabled();
    await page.getByTestId("mission-delivery-toggle-session").click();

    const created = page.waitForResponse((res) => res.url().endsWith("/v1/missions") && res.request().method() === "POST");
    await page.getByTestId("mission-save").click();
    const saved = (await (await created).json()) as { id: string; inbound_path: string; inbound_secret: string };

    const dialog = page.getByTestId("mission-secret-dialog");
    await expect(dialog.getByTestId("mission-inbound-secret")).toHaveText(saved.inbound_secret);
    await expect(dialog.getByTestId("mission-inbound-curl")).toContainText("X-Majordome-Signature: sha256=$SIG");
    await dialog.getByTestId("mission-secret-close").click();
    await expect(dialog).toHaveCount(0);

    // Shown once: the list never returns it.
    await page.reload();
    const card = page.getByTestId("mission-item").filter({ hasText: name });
    await expect(card.getByTestId("mission-inbound-path")).toContainText(saved.inbound_path);
    await expect(page.getByText(saved.inbound_secret)).toHaveCount(0);

    // A call signed with the secret starts a run.
    const body = JSON.stringify({ alert: "disk full" });
    const timestamp = Math.floor(Date.now() / 1000);
    const signature = `sha256=${createHmac("sha256", saved.inbound_secret).update(`${timestamp}.${body}`).digest("hex")}`;
    const call = await request.post(`${API_URL}${saved.inbound_path}`, {
      headers: { "Content-Type": "application/json", "X-Majordome-Timestamp": String(timestamp), "X-Majordome-Signature": signature },
      data: body,
    });
    expect(call.status()).toBe(200);
    expect(((await call.json()) as { session_id: string }).session_id).not.toBe("");
    const unsigned = await request.post(`${API_URL}${saved.inbound_path}`, { headers: { "Content-Type": "application/json" }, data: body });
    expect(unsigned.status()).toBe(401);
  });

  test("a Slack delivery offers the organization's bots to every member", async ({ page }) => {
    // Without a Slack workspace in the test stack, the list of bots is fixed here.
    await page.route("**/v1/missions/chat-bots", (route) => route.fulfill({ json: [{ id: "bot_e2e", name: "Majordome E2E bot" }] }));
    await page.route("**/v1/me/access", (route) =>
      route.fulfill({ json: { org_id: "default_org", org_name: "Default organization", role: "member", roles: ["member"], capabilities: [] } }),
    );
    await page.goto("/missions");
    await page.getByTestId("mission-new").click();
    await page.getByTestId("mission-step-deliver").click();
    await page.getByTestId("mission-delivery-toggle-chat").click();
    const delivery = page.getByTestId("mission-delivery-chat");
    await expect(delivery.getByLabel("Slack bot").locator("option")).toHaveText(["The organization's bot", "Majordome E2E bot"]);
  });

  test("a mission's form says what is missing, and saves only once every step is complete", async ({ page }) => {
    await page.goto("/missions");
    await page.getByTestId("mission-new").click();
    const save = page.getByTestId("mission-save");
    const missing = page.getByTestId("mission-missing");
    await expect(save).toBeDisabled();
    await expect(missing).toContainText("Give the mission a name.");
    await expect(missing).toContainText("When: Choose what starts the mission");
    await expect(missing).toContainText("Task: Say what the agent should do.");
    await expect(missing).toContainText("Deliver: Choose where the result goes");
    await expect(page.getByTestId("mission-step-when")).toHaveAttribute("data-complete", "false");

    await page.getByTestId("mission-name").fill("Review without a pull request");
    await page.getByTestId("mission-start-by-hand").click();
    await expect(page.getByTestId("mission-step-when")).toHaveAttribute("data-complete", "true");
    await page.getByTestId("mission-step-next").click();
    await page.getByTestId("mission-mode-review").click();
    await expect(missing).toContainText("needs a pull request");
    await expect(save).toBeDisabled();
  });

  test("a schedule is picked in plain words and saved as its cron", async ({ page }) => {
    await page.goto("/missions");
    await page.getByTestId("mission-new").click();
    const name = `Weekly digest ${Date.now().toString(36)}`;
    await page.getByTestId("mission-name").fill(name);
    await page.getByTestId("mission-start-schedule").click();
    await page.getByTestId("mission-trigger-frequency-0").selectOption("weekly");
    await page.getByTestId("mission-trigger-time-0").fill("07:30");
    await expect(page.getByTestId("mission-step-when-summary")).toHaveText("Every Monday at 07:30 (UTC)");
    // Advanced shows the cron the picker wrote.
    await page.getByTestId("mission-advanced").click();
    await expect(page.getByTestId("mission-trigger-cron-0")).toHaveValue("30 7 * * 1");
    await page.getByTestId("mission-step-task").click();
    await page.getByTestId("mission-instructions").fill("Summarise the week");
    await page.getByTestId("mission-step-deliver").click();
    await page.getByTestId("mission-delivery-toggle-session").click();

    const created = page.waitForResponse((res) => res.url().endsWith("/v1/missions") && res.request().method() === "POST");
    await page.getByTestId("mission-save").click();
    const body = (await (await created).json()) as { triggers: { schedule: string }[] };
    expect(body.triggers[0].schedule).toBe("30 7 * * 1");
    await expect(page.getByTestId("mission-item").filter({ hasText: name })).toBeVisible();
  });

  test("a monthly schedule runs on the nth weekday of the month", async ({ page }) => {
    await page.goto("/missions");
    await page.getByTestId("mission-new").click();
    await page.getByTestId("mission-name").fill(`Monthly report ${Date.now().toString(36)}`);
    await page.getByTestId("mission-start-schedule").click();
    await page.getByTestId("mission-trigger-frequency-0").selectOption("monthly");
    await page.getByTestId("mission-trigger-week-0").selectOption("2");
    await page.getByTestId("mission-trigger-weekday-0").selectOption("3");
    await page.getByTestId("mission-trigger-time-0").fill("10:00");
    await expect(page.getByTestId("mission-step-when-summary")).toHaveText("Every month on the second Wednesday at 10:00 (UTC)");
    await page.getByTestId("mission-step-next").click();
    await page.getByTestId("mission-step-next").click();
    await page.getByTestId("mission-instructions").fill("Write the monthly report");
    await page.getByTestId("mission-step-next").click();
    await page.getByTestId("mission-delivery-toggle-session").click();

    const created = page.waitForResponse((res) => res.url().endsWith("/v1/missions") && res.request().method() === "POST");
    await page.getByTestId("mission-save").click();
    const body = (await (await created).json()) as { triggers: { schedule: string }[] };
    expect(body.triggers[0].schedule).toBe("0 10 * * 3#2");
  });

  test("a pull request delivery works in several repositories, needs GitHub writes and may be optional", async ({ page }) => {
    await page.goto("/missions");
    await page.getByTestId("mission-new").click();
    const name = `Dependency bumps ${Date.now().toString(36)}`;
    await page.getByTestId("mission-name").fill(name);
    await page.getByTestId("mission-start-by-hand").click();
    await page.getByTestId("mission-step-task").click();
    await page.getByTestId("mission-instructions").fill("Bump the outdated dependencies");
    await page.getByTestId("mission-repo-0").fill("acme/api");
    await page.getByTestId("mission-repo-add").click();
    await page.getByTestId("mission-repo-1").fill("acme/web");
    const writes = page.getByTestId("mission-github-write");
    await expect(writes).not.toBeChecked();
    await expect(writes).toBeEnabled();

    await page.getByTestId("mission-step-deliver").click();
    await page.getByTestId("mission-delivery-toggle-pull_request").click();
    await page.getByTestId("mission-delivery-optional-pull_request").check();
    await expect(page.getByTestId("mission-step-deliver-summary")).toContainText("A pull request (optional)");
    await page.getByTestId("mission-step-task").click();
    await expect(writes).toBeChecked();
    await expect(writes).toBeDisabled();

    const created = page.waitForResponse((res) => res.url().endsWith("/v1/missions") && res.request().method() === "POST");
    await page.getByTestId("mission-save").click();
    const body = (await (await created).json()) as {
      git_repos: string[];
      github_write: boolean;
      deliveries: { kind: string; optional: boolean }[];
    };
    expect(body.git_repos).toEqual(["acme/api", "acme/web"]);
    expect(body.github_write).toBe(true);
    expect(body.deliveries).toContainEqual(expect.objectContaining({ kind: "pull_request", optional: true }));
    const card = page.getByTestId("mission-item").filter({ hasText: name });
    await expect(card.getByTestId("mission-access")).toHaveText("In acme/api, acme/web · may change GitHub");
  });

  test("a required review check runs on tagged repositories, reviews the whole pull request and runs pre-checks", async ({ page }) => {
    await page.goto("/missions");
    await page.getByTestId("mission-new").click();
    const name = `Sandbox gate ${Date.now().toString(36)}`;
    await page.getByTestId("mission-name").fill(name);
    await page.getByTestId("mission-start-github_pr").click();
    await page.getByTestId("mission-advanced").click();
    await page.getByTestId("mission-trigger-topics").fill("sandbox-internal, Sandbox-External");

    await page.getByTestId("mission-step-agent").click();
    await page.getByTestId("mission-mode-review").click();
    await expect(page.getByTestId("mission-full-review")).toBeEnabled();
    await page.getByTestId("mission-full-review").check();
    await expect(page.getByTestId("mission-step-agent-summary")).toContainText("reviews the whole pull request");

    await page.getByTestId("mission-step-task").click();
    await page.getByTestId("mission-repo-0").fill("acme/sandbox-guidelines");
    await page.getByTestId("mission-pre-check-add").click();
    await page.getByTestId("mission-pre-check-name-0").fill("paths");
    await page.getByTestId("mission-pre-check-command-0").fill('git diff --name-only "$BASE_SHA" "$HEAD_SHA"');

    await page.getByTestId("mission-step-deliver").click();
    await page.getByTestId("mission-delivery-toggle-github_check").click();
    await expect(page.getByTestId("mission-delivery-optional-github_check")).toHaveCount(0);
    await page.getByTestId("mission-check-name").fill("sandbox-review");
    // A required check judges the whole pull request: the choice is no longer one.
    await page.getByTestId("mission-step-agent").click();
    await expect(page.getByTestId("mission-full-review")).toBeChecked();
    await expect(page.getByTestId("mission-full-review")).toBeDisabled();
    await page.getByTestId("mission-step-deliver").click();

    const created = page.waitForResponse((res) => res.url().endsWith("/v1/missions") && res.request().method() === "POST");
    await page.getByTestId("mission-save").click();
    const response = await created;
    expect(response.status()).toBe(200);
    const body = (await response.json()) as {
      triggers: { filter: { topics: string[] } }[];
      full_review: boolean;
      git_repos: string[];
      pre_checks: { name: string; command: string }[];
      deliveries: { kind: string; check_name?: string }[];
    };
    expect(body.triggers[0].filter.topics).toEqual(["sandbox-internal", "sandbox-external"]);
    expect(body.full_review).toBe(true);
    expect(body.git_repos).toEqual(["acme/sandbox-guidelines"]);
    expect(body.pre_checks).toEqual([{ name: "paths", command: 'git diff --name-only "$BASE_SHA" "$HEAD_SHA"' }]);
    expect(body.deliveries).toContainEqual(expect.objectContaining({ kind: "github_check", check_name: "sandbox-review" }));
    await expect(page.getByTestId("mission-item").filter({ hasText: name })).toContainText("A required check on the pull request");
  });

  test("a mission with a custom schedule opens in Advanced, hiding nothing", async ({ page, request }) => {
    const name = `Odd hours ${Date.now().toString(36)}`;
    const res = await request.post(`${API_URL}/v1/missions`, {
      data: { name, instructions: "Check the queue", triggers: [{ source: "schedule", schedule: "15 */6 * * *" }] },
    });
    expect(res.status()).toBe(200);
    await page.goto("/missions");
    await page.getByTestId("mission-item").filter({ hasText: name }).getByRole("button", { name: `Edit ${name}` }).click();
    await expect(page.getByTestId("mission-advanced")).toHaveAttribute("aria-pressed", "true");
    await expect(page.getByTestId("mission-trigger-cron-0")).toHaveValue("15 */6 * * *");

    // Simple says the schedule is a custom one instead of offering a picker that cannot show it.
    await page.getByTestId("mission-simple").click();
    await expect(page.getByTestId("mission-trigger-custom-0")).toContainText("15 */6 * * *");
  });

  test("a webhook that waits an hour says so, and its run waits as scheduled", async ({ page, request }) => {
    const name = `After deploy ${Date.now().toString(36)}`;
    const res = await request.post(`${API_URL}/v1/missions`, {
      data: { name, instructions: "Check the logs", triggers: [{ source: "webhook", delay_minutes: 60 }] },
    });
    expect(res.status()).toBe(200);
    const mission = await res.json();
    const body = JSON.stringify({ environment: "omega" });
    const stamp = Math.floor(Date.now() / 1000);
    const signature = `sha256=${createHmac("sha256", mission.inbound_secret).update(`${stamp}.${body}`).digest("hex")}`;
    const call = await request.post(`${API_URL}${mission.inbound_path}`, {
      data: body,
      headers: { "Content-Type": "application/json", "X-Majordome-Timestamp": String(stamp), "X-Majordome-Signature": signature },
    });
    expect((await call.json()).status).toBe("scheduled");

    await page.goto("/missions");
    const card = page.getByTestId("mission-item").filter({ hasText: name });
    await expect(card).toContainText("When its webhook is called, 1 h later");
    await card.getByTestId("mission-runs-toggle").click();
    await expect(card.getByTestId("mission-runs").getByTestId("mission-run").first()).toContainText("scheduled");

    await card.getByRole("button", { name: `Edit ${name}` }).click();
    await expect(page.getByTestId("mission-advanced")).toHaveAttribute("aria-pressed", "false");
    await expect(page.getByTestId("mission-trigger-delay-0")).toHaveValue("60");
  });

  test("a failed run says why, with the setting that fixes it; a postponed run says when it starts", async ({ page, request }) => {
    const name = `Nightly triage ${Date.now().toString(36)}`;
    const res = await request.post(`${API_URL}/v1/missions`, { data: { name, instructions: "Triage", triggers: [{ source: "schedule", schedule: "0 8 * * 1" }] } });
    expect(res.status()).toBe(200);
    const mission = await res.json();
    const now = Math.floor(Date.now() / 1000);
    const run = { session_id: "s-run", source: "schedule", title: name, deliveries: [], started_at: now - 60, finished_at: now - 30 };
    await page.route(`**/v1/missions/${mission.id}/runs`, (route) =>
      route.fulfill({
        json: [
          { ...run, id: "run_limited", status: "postponed", error: "Your subscription's usage limit is reached. The run starts again at 2026-12-04 08:00 UTC.", error_kind: "harness_limit" },
          { ...run, id: "run_refused", status: "failed", error: "Failed to authenticate. API Error: 401 Invalid bearer token", error_kind: "harness_auth" },
        ],
      }),
    );

    await page.goto("/missions");
    const card = page.getByTestId("mission-item").filter({ hasText: name });
    await card.getByTestId("mission-runs-toggle").click();
    const runs = card.getByTestId("mission-runs").getByTestId("mission-run");
    await expect(runs.first()).toContainText("postponed");
    await expect(runs.first().getByTestId("mission-run-error")).toContainText("starts again at 2026-12-04 08:00 UTC");
    const refused = runs.nth(1).getByTestId("mission-run-error");
    await expect(refused).toContainText("401 Invalid bearer token");
    await expect(refused.getByRole("link", { name: "Open subscriptions & runners" })).toHaveAttribute("href", "/settings/user/harness");
  });

  test("an unsafe schedule is explained, not silently accepted", async ({ request }) => {
    const res = await request.post(`${API_URL}/v1/missions`, {
      data: { name: "x", triggers: [{ source: "schedule", schedule: "* * * * *" }] },
    });
    expect(res.status()).toBe(422);
    expect((await res.json()).detail).toContain("5 minutes");
  });

  for (const scheme of ["light", "dark"] as const) {
    test(`the missions page and its form have no serious or critical violations (${scheme})`, async ({ page }) => {
      await page.emulateMedia({ colorScheme: scheme });
      await page.goto("/missions");
      await page.getByTestId("mission-new").click();
      await page.getByTestId("mission-advanced").click();
      await expectNoBlockingViolations(page);
      await page.getByTestId("mission-step-deliver").click();
      await page.getByTestId("mission-delivery-toggle-chat").click();
      await expectNoBlockingViolations(page);
    });
  }
});

test.describe("Session templates", () => {
  test("save a template and start a configured session from it", async ({ page }) => {
    await page.goto("/missions");
    await page.getByTestId("template-new").click();
    await page.getByTestId("template-name").fill("E2E bug hunt");
    await page.getByTestId("template-prompt").fill("Hunt for the flaky test");
    await expect(page.getByTestId("template-owner")).toHaveValue("me");
    await page.getByTestId("template-create").click();

    const item = page.getByTestId("template-item").filter({ hasText: "E2E bug hunt" });
    await expect(item.getByTestId("owner-badge")).toHaveText("You");
    await item.getByTestId("template-start").click();

    await expect(page).toHaveURL(/\/chat\/session_.+/, { timeout: 15000 });
    await expect(page.getByText("Hunt for the flaky test").first()).toBeVisible({ timeout: 15000 });

    await page.goto("/missions");
    await page
      .getByTestId("template-item")
      .filter({ hasText: "E2E bug hunt" })
      .getByRole("button", { name: /Delete template/ })
      .click();
    await expect(page.getByTestId("template-item").filter({ hasText: "E2E bug hunt" })).toHaveCount(0);
  });

  test("a template is made for a team", async ({ page, request }) => {
    const team = await newTeam(request, "Template team");
    await page.goto("/missions");
    await page.getByTestId("template-new").click();
    const name = `Team playbook ${Date.now().toString(36)}`;
    await page.getByTestId("template-name").fill(name);
    await page.getByTestId("template-prompt").fill("Check the release notes");
    await page.getByTestId("template-owner").selectOption(`team:${team.id}`);
    const created = page.waitForResponse((res) => res.url().endsWith("/v1/templates") && res.request().method() === "POST");
    await page.getByTestId("template-create").click();
    expect(((await (await created).json()) as { scope: string; team_id: string })).toMatchObject({ scope: "team", team_id: team.id });
    await expect(page.getByTestId("template-item").filter({ hasText: name }).getByTestId("owner-badge")).toHaveText(team.name);
  });

  test("a personal template is edited and moved to a team after its preview", async ({ page, request }) => {
    const team = await newTeam(request, "Template move team");
    const name = `Movable playbook ${Date.now().toString(36)}`;
    await page.goto("/missions");
    await page.getByTestId("template-new").click();
    await page.getByTestId("template-name").fill(name);
    await page.getByTestId("template-prompt").fill("Summarise the open incidents");
    await page.getByTestId("template-create").click();
    const item = page.getByTestId("template-item").filter({ hasText: name });
    await expect(item.getByTestId("owner-badge")).toHaveText("You");

    await item.getByTestId("template-edit").click();
    await page.getByTestId("template-prompt").fill("Summarise the open incidents of the week");
    await page.getByTestId("template-owner").selectOption(`team:${team.id}`);
    await page.getByTestId("template-create").click();
    const dialog = page.getByTestId("confirm-dialog");
    await expect(dialog.getByTestId("move-audience")).toContainText(`the members of the team ${team.name}`);
    const saved = page.waitForResponse((res) => /\/v1\/templates\/[^/]+$/.test(res.url()) && res.request().method() === "PUT");
    await dialog.getByTestId("confirm-accept").click();
    expect((await saved).status()).toBe(200);
    await expect(item.getByTestId("owner-badge")).toHaveText(team.name);
    await expect(item).toContainText("of the week");
  });
});
