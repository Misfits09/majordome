import { createHmac } from "node:crypto";
import AxeBuilder from "@axe-core/playwright";
import { test, expect, type APIRequestContext, type Page } from "@playwright/test";
import { API_URL } from "./support/env";
import { removeOwnMissions } from "./support/missions";

test.afterEach(removeOwnMissions);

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

    // One person's own mission may not answer for a required check.
    await page.getByTestId("mission-owner").selectOption("me");
    await page.getByTestId("mission-save").click();
    await expect(page.getByTestId("mission-form")).toContainText("only a team's or the organization's mission reports one");
    await page.getByTestId("mission-owner").selectOption("org");

    const created = page.waitForResponse(
      (res) => res.url().endsWith("/v1/missions") && res.request().method() === "POST" && res.ok(),
    );
    await page.getByTestId("mission-save").click();
    const response = await created;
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

  test("a mission can keep its sandboxes to package registries and forges", async ({ page, request }) => {
    const name = `Narrow ${Date.now().toString(36)}`;
    const res = await request.post(`${API_URL}/v1/missions`, {
      data: { name, instructions: "Update the dependencies", triggers: [{ source: "schedule", schedule: "0 6 * * *" }] },
    });
    const { id } = await res.json();
    const open = async () => {
      await page.goto("/missions");
      await page.getByTestId("mission-item").filter({ hasText: name }).getByRole("button", { name: `Edit ${name}` }).click();
      await page.getByTestId("mission-step-agent").click();
    };
    await open();
    await page.getByTestId("mission-advanced").click();
    await expect(page.getByTestId("mission-network")).toHaveValue("");
    await page.getByTestId("mission-network").selectOption("trusted");
    await page.getByTestId("mission-save").click();
    await expect(page.getByTestId("mission-save")).toBeHidden();

    // Reopened, the editor shows the choice (and opens in Advanced, so it is not hidden).
    await open();
    await expect(page.getByTestId("mission-network")).toHaveValue("trusted");
    const saved = await (await request.get(`${API_URL}/v1/missions`)).json();
    expect(saved.find((m: { id: string }) => m.id === id).network_access).toBe("trusted");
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

  test("the runs list follows a run that waits, narrows to a status and pages back to the first run", async ({ page, request }) => {
    const name = `Busy watcher ${Date.now().toString(36)}`;
    const res = await request.post(`${API_URL}/v1/missions`, { data: { name, instructions: "Watch", triggers: [{ source: "webhook" }] } });
    expect(res.status()).toBe(200);
    const mission = await res.json();
    const statusOf = (n: number, started: boolean) => (n === 130 ? (started ? "completed" : "queued") : n % 60 === 0 ? "failed" : "completed");
    let started = false;
    // The API's paging is proven against its stores; here the page is held to that contract.
    await page.route(new RegExp(`/v1/missions/${mission.id}/runs(\\?|$)`), (route) => {
      const query = new URL(route.request().url()).searchParams;
      const [before, statuses] = [query.get("before"), query.getAll("status")];
      const runs = Array.from({ length: 130 }, (_, i) => 130 - i)
        .map((n) => ({ id: `run_${n}`, session_id: "", source: "webhook", title: `Event ${n}`, deliveries: [], started_at: 1_700_000_000 + n, finished_at: null, status: statusOf(n, started) }))
        .filter((r) => (!before || Number(r.id.slice(4)) < Number(before.slice(4))) && (statuses.length === 0 || statuses.includes(r.status)));
      return route.fulfill({ json: runs.slice(0, runs[0]?.status === "queued" ? 51 : 50) });
    });

    await page.goto("/missions");
    const card = page.getByTestId("mission-item").filter({ hasText: name });
    await card.getByTestId("mission-runs-toggle").click();
    const runs = card.getByTestId("mission-runs").getByTestId("mission-run");
    await expect(runs.first()).toContainText("queued");
    await expect(runs.first()).toContainText("starts when the run before it ends");
    await expect(runs.first().getByTestId("mission-run-cancel")).toBeVisible();
    started = true;
    await expect(runs.first()).toContainText("completed");

    await card.getByTestId("mission-runs-older").click();
    await expect(runs).toHaveCount(100);
    await card.getByTestId("mission-runs-older").click();
    await expect(runs).toHaveCount(130);
    await expect(card.getByTestId("mission-runs-older")).toHaveCount(0);

    await card.getByTestId("mission-runs-filter").selectOption({ label: "With a problem" });
    await expect(runs).toHaveCount(2);
    await expect(runs.first()).toContainText("failed");
    await card.getByTestId("mission-runs-filter").selectOption({ label: "In progress" });
    await expect(card.getByText("No such run.")).toBeVisible();
  });

  test("an edit leaves a mission that was switched off meanwhile switched off", async ({ page, request }) => {
    const name = `Quiet mission ${Date.now().toString(36)}`;
    const res = await request.post(`${API_URL}/v1/missions`, { data: { name, instructions: "Triage", triggers: [{ source: "schedule", schedule: "0 8 * * 1" }] } });
    const { id } = await res.json();
    await page.goto("/missions");
    const card = page.getByTestId("mission-item").filter({ hasText: name });
    await card.getByTestId("mission-edit").click();
    await expect(page.getByTestId("mission-form")).toBeVisible();
    expect((await request.patch(`${API_URL}/v1/missions/${id}`, { data: { enabled: false } })).status()).toBe(200);
    await page.getByTestId("mission-name").fill(`${name} renamed`);
    await page.getByTestId("mission-save").click();
    await expect(page.getByTestId("mission-item").filter({ hasText: `${name} renamed` })).toContainText("paused");
    const saved = await (await request.get(`${API_URL}/v1/missions/${id}`)).json();
    expect(saved).toMatchObject({ name: `${name} renamed`, enabled: false });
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
    await page.getByTestId("confirm-accept").click();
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

/** A program connected to a live run: it answers pings and keeps what it receives. */
class LiveProgram {
  readonly received: Record<string, unknown>[] = [];
  private readonly socket: WebSocket;

  constructor(path: string, first: Record<string, unknown>) {
    this.socket = new WebSocket(`${API_URL.replace(/^http/, "ws")}${path}`);
    this.socket.onopen = () => this.send(first);
    this.socket.onmessage = (event) => {
      const message = JSON.parse(String(event.data)) as Record<string, unknown>;
      this.received.push(message);
      if (message.type === "ping") this.send({ type: "pong", id: message.id });
    };
  }

  send(message: Record<string, unknown>): void {
    this.socket.send(JSON.stringify(message));
  }

  leave(): void {
    this.socket.close();
  }

  async until(type: string): Promise<Record<string, unknown>> {
    await expect.poll(() => this.received.map((m) => m.type), { timeout: 30_000 }).toContain(type);
    return this.received.find((m) => m.type === type) as Record<string, unknown>;
  }
}

async function chooseSessionOnly(page: Page, instructions: string): Promise<void> {
  await page.getByTestId("mission-step-task").click();
  await page.getByTestId("mission-instructions").fill(instructions);
  await page.getByTestId("mission-step-deliver").click();
  await page.getByTestId("mission-delivery-toggle-session").click();
}

async function save<T>(page: Page): Promise<T> {
  const answered = page.waitForResponse((res) => res.url().endsWith("/v1/missions") && res.request().method() === "POST");
  await page.getByTestId("mission-save").click();
  const response = await answered;
  expect(response.status(), await response.text()).toBe(200);
  return (await response.json()) as T;
}

test.describe("Missions something calls", () => {
  test("a webhook is held to a team and to IP ranges", async ({ page, request }) => {
    const team = await newTeam(request, "Callers");
    await page.goto("/missions");
    await page.getByTestId("mission-new").click();
    const name = `Team hook ${Date.now().toString(36)}`;
    await page.getByTestId("mission-name").fill(name);
    await page.getByTestId("mission-start-webhook").click();
    await page.getByTestId("mission-access-mode").selectOption("member");
    await expect(page.getByTestId("mission-access-who")).toHaveText("Any member who may write can call it.");
    await page.getByTestId(`mission-access-team-${team.id}`).check();
    await page.getByTestId("mission-advanced").click();
    // The form says which address the platform sees, the one a range is compared with.
    const { address } = (await (await page.request.get("/v1/missions/caller-address")).json()) as { address: string };
    expect(address).not.toBe("");
    await expect(page.getByText(`You are seen at ${address}`)).toBeVisible();
    await page.getByTestId("mission-access-ips").fill("203.0.113.0/24, 198.51.100.7");
    await expectNoBlockingViolations(page);
    await chooseSessionOnly(page, "Do it");
    const saved = await save<{ id: string; inbound_path: string; triggers: { access: unknown }[] }>(page);
    expect(saved.triggers[0].access).toEqual({ mode: "member", ip_ranges: ["198.51.100.7", "203.0.113.0/24"], users: [], teams: [team.id] });

    // From another address the call is refused before anything else is looked at.
    const refused = await request.post(`${API_URL}${saved.inbound_path}`, { data: {} });
    expect(refused.status()).toBe(403);

    // No secret to show: the card says how a member calls it.
    const card = page.getByTestId("mission-item").filter({ hasText: name });
    await card.getByTestId("mission-call-webhook").click();
    await expect(card.getByTestId("mission-call-example-webhook")).toContainText("Authorization: Bearer $MAJORDOME_TOKEN");

    // Reopened, the form shows the same rule.
    await card.getByTestId("mission-edit").click();
    await expect(page.getByTestId("mission-access-mode")).toHaveValue("member");
    await expect(page.getByTestId(`mission-access-team-${team.id}`)).toBeChecked();
    await expect(page.getByTestId("mission-access-ips")).toHaveValue("198.51.100.7, 203.0.113.0/24");
  });

  test("a program runs a live mission, and the page follows it", async ({ page, request }) => {
    await page.goto("/missions");
    await page.getByTestId("mission-new").click();
    const name = `Live ${Date.now().toString(36)}`;
    await page.getByTestId("mission-name").fill(name);
    await page.getByTestId("mission-start-live").click();
    await page.getByTestId("mission-access-mode").selectOption("url_secret");
    await page.getByTestId("mission-advanced").click();
    await page.getByTestId("mission-live-grace_seconds").fill("0");
    await expectNoBlockingViolations(page);
    await chooseSessionOnly(page, "Greet the caller");
    const saved = await save<{ live_path: string; inbound_url_secret: string }>(page);

    const dialog = page.getByTestId("mission-secret-dialog");
    const address = `${saved.live_path}/${saved.inbound_url_secret}`;
    await expect(dialog.getByTestId("mission-live-curl")).toContainText(address);
    await dialog.getByTestId("mission-secret-close").click();

    const call = { input: { text: "Hello" }, tools: [{ name: "show", description: "Shows a message." }] };
    expect((await request.post(`${API_URL}${saved.live_path}/wrong`, { data: call })).status()).toBe(401);
    const opened = await request.post(`${API_URL}${address}`, { data: call });
    expect(opened.status(), await opened.text()).toBe(201);
    const { ticket, connect_path } = (await opened.json()) as { ticket: string; connect_path: string };
    const program = new LiveProgram(connect_path, { type: "start", ticket });
    const started = await program.until("started");
    expect(started.resume_token).toBeTruthy();
    const done = await program.until("run.completed");
    expect(done.status).toBe("completed");

    const card = page.getByTestId("mission-item").filter({ hasText: name });
    await card.getByTestId("mission-runs-toggle").click();
    const run = card.getByTestId("mission-runs").getByTestId("mission-run").first();
    await expect(run).toContainText("completed");
    await expect(run).toContainText("A program that stays connected");
    // Only its caller can start a live run.
    await expect(run.getByTestId("mission-run-again")).toHaveCount(0);

    // Rotating makes a new address; the old one is refused.
    await card.getByRole("button", { name: `Rotate the secrets of ${name}` }).click();
    await page.getByTestId("confirm-accept").click();
    await expect(dialog.getByTestId("mission-inbound-url-secret")).not.toHaveText(saved.inbound_url_secret);
    expect((await request.post(`${API_URL}${address}`, { data: call })).status()).toBe(401);
  });

  test("a program that leaves pauses its run and comes back to finish it; a paused run is cancelled from the page", async ({ page, request }) => {
    const name = `Paused ${Date.now().toString(36)}`;
    const created = await request.post(`${API_URL}/v1/missions`, {
      data: {
        name, instructions: '[stub:call mcp__caller__show {"text": "Hello"}]',
        triggers: [{ source: "live", access: { mode: "url_secret" }, live: { grace_seconds: 0 } }],
      },
    });
    const { live_path, inbound_url_secret } = (await created.json()) as { live_path: string; inbound_url_secret: string };
    const tools = [{ name: "show", description: "Shows a message.", input_schema: { type: "object", properties: { text: { type: "string" } } } }];
    const connect = async () => {
      const opened = await request.post(`${API_URL}${live_path}/${inbound_url_secret}`, { data: { tools } });
      const { ticket, connect_path } = (await opened.json()) as { ticket: string; connect_path: string };
      const program = new LiveProgram(connect_path, { type: "start", ticket });
      const { resume_token } = await program.until("started");
      return { program, comeBack: () => new LiveProgram(connect_path, { type: "resume", resume_token }) };
    };
    const { program, comeBack } = await connect();
    expect(await program.until("tool.call")).toMatchObject({ name: "show", arguments: { text: "Hello" } });

    await page.goto("/missions");
    const card = page.getByTestId("mission-item").filter({ hasText: name });
    await card.getByTestId("mission-runs-toggle").click();
    const run = card.getByTestId("mission-runs").getByTestId("mission-run").first();
    await expect(run).toContainText("running");
    program.leave();
    // The open list follows the run without being reloaded.
    await expect(run).toContainText("paused", { timeout: 20_000 });

    const back = comeBack();
    await back.until("resumed");
    expect((await back.until("run.completed")).status).toBe("completed");
    await expect(run).toContainText("completed");

    const second = await connect();
    await second.program.until("tool.call");
    second.program.leave();
    await page.reload();
    await card.getByTestId("mission-runs-toggle").click();
    await expect(run).toContainText("paused", { timeout: 20_000 });
    await run.getByTestId("mission-run-cancel").click();
    await expect(run).toContainText("cancelled");
    expect((await second.comeBack().until("run.completed")).status).toBe("cancelled");
  });

  test("on a phone, every action of a mission stays within reach", async ({ page, request }) => {
    const name = `Phone ${Date.now().toString(36)}`;
    await request.post(`${API_URL}/v1/missions`, {
      data: { name, instructions: "x", triggers: [{ source: "webhook", access: { mode: "url_secret" } }] },
    });
    await page.setViewportSize({ width: 375, height: 800 });
    await page.goto("/missions");
    const card = page.getByTestId("mission-item").filter({ hasText: name });
    const remove = card.getByRole("button", { name: `Delete ${name}` });
    await expect(remove).toBeVisible();
    const box = await remove.boundingBox();
    expect((box?.x ?? 999) + (box?.width ?? 0)).toBeLessThanOrEqual(375);
    await remove.click();
    await page.getByTestId("confirm-accept").click();
    await expect(card).toHaveCount(0);
  });

  test("Run now asks for the caller's credentials, and so does running again", async ({ page, request }) => {
    const serverName = `CRM ${Date.now().toString(36)}`;
    const server = await request.post(`${API_URL}/v1/mcp/servers`, {
      data: {
        name: serverName, transport: "http", endpoint_or_command: "https://203.0.113.9/mcp", scope: "org",
        auth: { auth_type: "custom_headers", headers: [{ name: "Authorization", value: "", is_secret: true, caller_provided: true }] },
      },
    });
    expect(server.status(), await server.text()).toBe(200);
    const { id } = (await server.json()) as { id: string };

    await page.goto("/missions");
    await page.getByTestId("mission-new").click();
    const name = `Sync ${Date.now().toString(36)}`;
    await page.getByTestId("mission-name").fill(name);
    await page.getByTestId("mission-start-by-hand").click();
    await page.getByTestId("mission-step-agent").click();
    await page.getByTestId(`mission-caller-server-${id}`).check();
    await chooseSessionOnly(page, "Sync the deals");
    const saved = await save<{ id: string; caller_servers: unknown }>(page);
    expect(saved.caller_servers).toEqual([{ server_id: id, required: true }]);

    const card = page.getByTestId("mission-item").filter({ hasText: name });
    await card.getByTestId("mission-run").click();
    const dialog = page.getByTestId("mission-run-dialog");
    await expect(dialog).toContainText(serverName);
    await expectNoBlockingViolations(page);
    // The browser holds the form back until the required value is given.
    await dialog.getByTestId("mission-run-start").click();
    await expect(dialog).toBeVisible();
    await dialog.getByTestId("mission-run-credential-Authorization").fill("Bearer e2e-secret-value");
    await dialog.getByTestId("mission-run-start").click();
    await expect(dialog).toHaveCount(0);
    const run = card.getByTestId("mission-runs").getByTestId("mission-run").first();
    await expect(run.getByTestId("mission-run-again")).toBeVisible({ timeout: 30_000 });
    const runs = await (await request.get(`${API_URL}/v1/missions/${saved.id}/runs`)).text();
    expect(runs).not.toContain("e2e-secret-value");

    // The value was deleted with the run: running again asks for one.
    await run.getByTestId("mission-run-again").click();
    await expect(dialog.getByTestId("mission-run-credential-Authorization")).toHaveValue("");
    await expect(dialog.getByTestId("mission-run-text")).toHaveCount(0);
    await dialog.getByTestId("mission-run-credential-Authorization").fill("Bearer another");
    await dialog.getByTestId("mission-run-start").click();
    await expect(card.getByTestId("mission-runs").getByTestId("mission-run")).toHaveCount(2);
  });

  test("a mission is duplicated, a refusal names its step, and a waiting run is cancelled", async ({ page, request }) => {
    const name = `Original ${Date.now().toString(36)}`;
    const created = await request.post(`${API_URL}/v1/missions`, {
      data: { name, instructions: "Look at it", triggers: [{ source: "webhook", delay_minutes: 60, access: { mode: "url_secret" } }] },
    });
    const original = (await created.json()) as { inbound_path: string; inbound_url_secret: string };
    expect((await request.post(`${API_URL}${original.inbound_path}/${original.inbound_url_secret}`, { data: { a: 1 } })).status()).toBe(200);

    await page.goto("/missions");
    const card = page.getByTestId("mission-item").filter({ has: page.getByRole("heading", { name, exact: true }) });
    await card.getByTestId("mission-runs-toggle").click();
    await expect(card.getByTestId("mission-runs").getByTestId("mission-run")).toContainText("scheduled");
    await card.getByTestId("mission-run-cancel").click();
    await expect(card.getByTestId("mission-run-cancel")).toHaveCount(0);

    await card.getByTestId("mission-duplicate").click();
    await expect(page.getByTestId("mission-name")).toHaveValue(`${name} (copy)`);
    await expect(page.getByTestId("mission-access-mode")).toHaveValue("url_secret");
    // An address only the API can judge: the refusal opens the step that holds it.
    await page.getByTestId("mission-advanced").click();
    await page.getByTestId("mission-access-ips").fill("300.1.2.3");
    await page.getByTestId("mission-step-task").click();
    await page.getByTestId("mission-save").click();
    const refused = page.getByTestId("mission-refused");
    await expect(refused).toContainText("'300.1.2.3' is not an IP address or range");
    await refused.getByRole("button").first().click();
    await page.getByTestId("mission-access-ips").fill("");
    const copy = await save<{ inbound_path: string; inbound_url_secret: string }>(page);
    expect(copy.inbound_url_secret).not.toBe(original.inbound_url_secret);
    expect(copy.inbound_path).not.toBe(original.inbound_path);
  });

  test("lists typed key by key are kept, and each trigger keeps its own", async ({ page }) => {
    await page.goto("/missions");
    await page.getByTestId("mission-new").click();
    const name = `Two repositories ${Date.now().toString(36)}`;
    await page.getByTestId("mission-name").fill(name);
    await page.getByTestId("mission-start-github_issue_label").click();
    await page.getByTestId("mission-advanced").click();
    await page.getByTestId("mission-trigger-repositories").pressSequentially("acme/api, acme/web");
    await page.getByTestId("mission-trigger-labels").pressSequentially("good first issue, help wanted");
    await expect(page.getByTestId("mission-trigger-repositories")).toHaveValue("acme/api, acme/web");
    await page.getByTestId("mission-step-task").click();
    await page.getByTestId("mission-instructions").fill("Triage it");
    await page.getByTestId("mission-step-deliver").click();
    await page.getByTestId("mission-delivery-toggle-session").click();
    await page.getByTestId("mission-save").click();
    await expect(page.getByTestId("mission-item").filter({ hasText: name })).toBeVisible();

    await page.reload();
    await page.getByTestId("mission-item").filter({ hasText: name }).getByRole("button", { name: `Edit ${name}` }).click();
    await expect(page.getByTestId("mission-trigger-repositories")).toHaveValue("acme/api, acme/web");
    await expect(page.getByTestId("mission-trigger-labels")).toHaveValue("good first issue, help wanted");

    // Removing the first of two webhook triggers leaves the second one's addresses, not the removed one's.
    await page.getByRole("button", { name: "Remove trigger 1" }).click();
    await page.getByTestId("mission-start-webhook").click();
    await page.getByTestId("mission-access-ips").pressSequentially("10.0.0.0/8 192.0.2.1");
    await page.getByTestId("mission-trigger-add").click();
    await page.getByTestId("mission-trigger-1-source-webhook").click();
    await page.getByTestId("mission-trigger-1").getByTestId("mission-access-ips").pressSequentially("203.0.113.0/24, ");
    await page.getByRole("button", { name: "Remove trigger 1" }).click();
    await expect(page.getByTestId("mission-access-ips")).toHaveValue("203.0.113.0/24, ");
  });
});

test.describe("Missions page", () => {
  const make = async (request: APIRequestContext, name: string, extra: object = {}) => {
    const res = await request.post(`${API_URL}/v1/missions`, {
      data: { name, instructions: "Check the queue", triggers: [{ source: "webhook" }], ...extra },
    });
    expect(res.status()).toBe(200);
  };

  test("a secret already renewed is shown when the next one fails", async ({ page, request }) => {
    const name = `Half renewed ${Date.now().toString(36)}`;
    await make(request, name, { deliveries: [{ kind: "webhook", url: "https://example.com/hook" }] });
    let calls = 0;
    await page.route("**/v1/missions/*/secrets/*", (route) =>
      ++calls === 1 ? route.continue() : route.fulfill({ status: 500, json: { detail: "The vault is away." } }),
    );
    await page.goto("/missions");
    await page.getByTestId("mission-item").filter({ hasText: name }).getByRole("button", { name: `Rotate the secrets of ${name}` }).click();
    await page.getByTestId("confirm-accept").click();
    await expect(page.getByTestId("mission-secret-problem")).toContainText("The vault is away.");
    await expect(page.getByTestId("mission-inbound-secret").or(page.getByTestId("mission-inbound-url-secret"))).not.toBeEmpty();
    await expect(page.getByTestId("mission-webhook-secret")).toHaveCount(0);
  });

  test("editing the last mission of a long list brings its form to the person", async ({ page, request }) => {
    const stamp = Date.now().toString(36);
    for (let n = 0; n < 8; n++) await make(request, `zz long ${stamp} ${n}`);
    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto("/missions");
    const last = page.getByTestId("mission-item").filter({ hasText: `zz long ${stamp}` }).last();
    await last.getByRole("button", { name: /^Edit / }).click();
    await expect(page.getByTestId("mission-name")).toBeFocused();
    await expect(page.getByTestId("mission-name")).toBeInViewport();
  });
});
