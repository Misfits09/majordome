import { test, expect } from "@playwright/test";
import { asMember } from "./support/access";

/**
 * An administrator configures Slack bots, response modes, and routing in Settings -> Slack.
 */
test("administrator views slack bots, opens editor and configures routing", async ({ page }) => {
  await page.goto("/settings/slack");

  await expect(page.getByRole("heading", { name: "Slack", exact: true })).toBeVisible();
  await expect(page.getByRole("heading", { name: "Slack bots" })).toBeVisible();
  // Whether linked members' own requests keep the restricted tools is an organization setting.
  await expect(page.getByText("Restrict Linked Members")).toBeVisible();
  // The default agent is the bot's own now, not an organization setting.
  await expect(page.getByTestId("settings-field-slack-default_agent_persona")).toHaveCount(0);

  await page.getByTestId("new-bot-button").click();
  await expect(page.getByTestId("slack-bot-editor")).toBeVisible();
  await expect(page.getByRole("heading", { name: "New Slack Bot" })).toBeVisible();
  // A new bot has no activity yet.
  await expect(page.getByTestId("bot-tab-activity")).toHaveCount(0);

  // Connection Tab fields
  await page.getByTestId("bot-name-input").fill("Playwright Test Bot");
  await page.getByTestId("bot-token-input").fill("xoxb-dummy-test-token");
  await page.getByTestId("app-token-input").fill("xapp-dummy-test-token");

  // Behaviour Tab
  await page.getByRole("tab", { name: "Behaviour" }).click();
  await page.getByTestId("bot-response-mode-select").selectOption("private");
  await expect(page.getByText("Acknowledgement Reaction")).toBeVisible();
  // Private requests run in the requester's direct messages: nothing to switch on.
  await expect(page.getByText("thread of the requester's direct messages")).toBeVisible();
  // Thread replies without a mention: the classifier mode asks for its model.
  const followUps = page.getByTestId("bot-thread-follow-ups");
  await expect(followUps).toHaveValue("");
  await expect(page.getByTestId("bot-follow-up-classifier-model")).toHaveCount(0);
  await followUps.selectOption("classifier");
  await page.getByTestId("bot-follow-up-classifier-model").fill("openrouter/typesafe/jev-latest");
  await followUps.selectOption("mention");
  await expect(page.getByTestId("bot-follow-up-classifier-model")).toHaveCount(0);

  // Routing Tab: one table, the default row first; intents bring the classifier's settings.
  await page.getByRole("tab", { name: "Routing" }).click();
  await expect(page.getByTestId("routing-table")).toBeVisible();
  await expect(page.getByTestId("routing-row-0")).toContainText("Default");
  await expect(page.getByTestId("routing-remove-0")).toHaveCount(0);
  await expect(page.getByTestId("classifier-settings")).toHaveCount(0);
  await page.getByTestId("routing-add-intent").click();
  await expect(page.getByTestId("classifier-agent-select")).toBeVisible();
  await page.getByTestId("routing-remove-1").click();
  await expect(page.getByTestId("classifier-settings")).toHaveCount(0);

  // Close editor
  await page.getByRole("button", { name: "Cancel" }).click();
  await expect(page.getByTestId("slack-bot-editor")).toHaveCount(0);
});

test("the routing table maps channels and intents to an agent, a repository and a branch", async ({ page }) => {
  let saved: Record<string, unknown> | null = null;
  await page.route("**/v1/admin/slack/bots", async (route) => {
    if (route.request().method() === "POST") {
      saved = route.request().postDataJSON();
      return route.fulfill({ status: 400, contentType: "application/json", body: JSON.stringify({ detail: "stop" }) });
    }
    return route.fulfill({ status: 200, contentType: "application/json", body: "[]" });
  });

  await page.goto("/settings/slack");
  await page.getByTestId("new-bot-button").click();
  await page.getByTestId("bot-name-input").fill("Routing Bot");
  await page.getByTestId("bot-token-input").fill("xoxb-dummy");
  await page.getByTestId("app-token-input").fill("xapp-dummy");
  await page.getByTestId("bot-tab-routing").click();

  const defaultAgent = await page.getByTestId("routing-agent-0").inputValue();

  await page.getByTestId("routing-add-channel").click();
  await page.getByTestId("routing-match-1").fill("C0123ABCD");
  await page.getByTestId("routing-repository-1").fill("acme/api");
  await page.getByTestId("routing-branch-1").fill("main");

  await page.getByTestId("routing-add-intent").click();
  await page.getByTestId("routing-match-2").fill("bug_report");
  await page.getByTestId("routing-repository-2").fill("acme/web");
  await page.getByTestId("routing-details-2").click();
  await page.getByLabel("When to choose it").fill("The person reports a bug");

  // A channel listed twice cannot be saved, and the editor says why.
  await page.getByTestId("routing-add-channel").click();
  await page.getByTestId("routing-match-3").fill("C0123ABCD");
  await page.getByTestId("save-bot-button").click();
  await expect(page.getByTestId("bot-editor-error")).toContainText("'C0123ABCD' appears twice");
  expect(saved).toBeNull();
  await page.getByTestId("routing-remove-3").click();

  await page.getByTestId("save-bot-button").click();
  await expect.poll(() => saved).not.toBeNull();
  const body = saved as unknown as {
    agent_id: string;
    policy: Record<string, unknown>;
    router: { classifier_agent_id: string; routes: Record<string, unknown>[] };
  };
  expect(body.agent_id).toBe(defaultAgent);
  expect(body.policy).toEqual({ channel_profiles: { C0123ABCD: { repository: "acme/api", branch: "main" } } });
  expect(body.router.classifier_agent_id).toBe(defaultAgent);
  expect(body.router.routes).toEqual([
    expect.objectContaining({ name: "bug_report", description: "The person reports a bug", repository: "acme/web" }),
  ]);
});

test("a member sees that Slack bots are managed by administrators", async ({ page }) => {
  await asMember(page);
  await page.goto("/settings/slack");

  await expect(page.getByTestId("slack-bots-admin-only")).toBeVisible();
  await expect(page.getByTestId("new-bot-button")).toHaveCount(0);
  await expect(page.getByTestId("slack-workspace-binding")).toHaveCount(0);
  await expect(page.getByTestId("slack-connection-panel")).toBeVisible();
});

test("each bot says whether it is connected, and who from outside the organization may use it", async ({ page }) => {
  // Creating a bot checks its tokens with Slack: the browser holds this one instead.
  const bot = (id: string, name: string) => ({
    id, name, enabled: true, handle: name.toLowerCase(), slash_command: `/${name.toLowerCase()}`, agent_id: null,
    response_mode: "thread", respond_in_dms: true, listen_channels: [], private_reaction: "white_check_mark",
    router: null, policy: {} as Record<string, unknown>, bot_token_fingerprint: "…1111", app_token_fingerprint: "…2222",
    created_at: 0, updated_at: 0,
  });
  const bots = [bot("b-ok", "Helper"), bot("b-broken", "Oncall")];
  await page.route("**/v1/admin/slack/bots**", async (route) => {
    const edited = bots.find((b) => route.request().url().endsWith(`/bots/${b.id}`));
    if (route.request().method() === "PUT" && edited) {
      edited.policy = route.request().postDataJSON().policy;
      return route.fulfill({ json: edited });
    }
    return route.fulfill({ json: edited ?? bots });
  });
  const reported = Math.floor(Date.now() / 1000);
  await page.route("**/v1/slack/status", (route) =>
    route.fulfill({
      json: {
        is_configured: true,
        is_connected: false,
        status_message: "1 of 2 bots is connected",
        bots: [
          { id: "b-ok", name: "Helper", state: "connected", error: "", reported_at: reported, quota_counters: {} },
          { id: "b-broken", name: "Oncall", state: "error", error: "Slack refused the app token", reported_at: reported, quota_counters: {} },
        ],
      },
    }),
  );

  await page.goto("/settings/slack");
  await expect(page.getByTestId("slack-bot-state-b-ok")).toHaveText("Connected");
  await expect(page.getByTestId("slack-bot-state-b-broken")).toContainText("Not connected");
  await expect(page.getByTestId("slack-bot-state-b-broken")).toContainText("Slack refused the app token");
  await expect(page.getByTestId("slack-connection-summary")).toContainText("1 of 2 bots is connected");

  await page.getByTestId("edit-bot-b-ok").click();
  await page.getByRole("tab", { name: "Behaviour" }).click();
  await expect(page.getByTestId("bot-external-people")).toHaveValue("");
  await page.getByTestId("bot-external-people").selectOption("allow");
  await page.getByTestId("slack-bot-editor").getByRole("button", { name: /save/i }).click();
  await expect(page.getByTestId("slack-bot-editor")).toHaveCount(0);

  await page.reload();
  await page.getByTestId("edit-bot-b-ok").click();
  await page.getByRole("tab", { name: "Behaviour" }).click();
  await expect(page.getByTestId("bot-external-people")).toHaveValue("allow");
});
