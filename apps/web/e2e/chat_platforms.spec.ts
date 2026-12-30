import { test, expect, type Page } from "@playwright/test";
import { botSaid, say } from "./support/services";

/**
 * Mattermost and Discord, both ways: a person writes in the chat, the bot answers there, and the
 * cockpit is where they link who they are. Microsoft Teams shares the bridge; its own path (signed
 * activities in, connector replies out) is `tests/integration/test_teams_end_to_end.py`.
 */

test.describe.configure({ mode: "serial" });

async function linkCode(page: Page): Promise<string> {
  await page.goto("/settings/chat");
  await page.getByRole("button", { name: "Make a link code" }).click();
  return (await page.getByTestId("chat-link-code").innerText()).trim();
}

test("a Mattermost mention is answered in its thread, which is a session in the cockpit", async ({ page, request }) => {
  const root = await say(request, "mattermost", { user: "grace", channel: "town", text: "@majordome what broke?" });
  await expect.poll(() => botSaid(request, "mattermost", root)).toContain("Stub answer");
  // Someone else's chatter, without a mention, is theirs.
  const chatter = await say(request, "mattermost", { user: "bob", channel: "town", text: "lunch?" });
  expect(await botSaid(request, "mattermost", chatter)).toBe("");

  await page.goto(`/chat/mattermost_town_${root}`);
  await expect(page.getByText("what broke?").first()).toBeVisible();
});

test("a code posted in a channel is cancelled, one sent directly links the account", async ({ page, request }) => {
  const leaked = await linkCode(page);
  const root = await say(request, "mattermost", { user: "ada", channel: "town", text: `@majordome ${leaked}` });
  await expect.poll(() => botSaid(request, "mattermost", root)).toContain("I cancelled this one");
  const stolen = await say(request, "mattermost", { user: "mallory", channel: "dm-mallory", direct: true, text: leaked });
  await expect.poll(() => botSaid(request, "mattermost", stolen)).toContain("not valid any more");

  const connect = await linkCode(page);
  const sent = await say(request, "mattermost", { user: "ada", channel: "dm-ada", direct: true, text: connect });
  await expect.poll(() => botSaid(request, "mattermost", sent)).toContain("Linked.");
  await expect(page.getByTestId("chat-account-mattermost")).toContainText("Linked as ada");
  await expect(page.getByTestId("chat-link-code")).toHaveCount(0);
});

test("a linked person's direct message is their own session", async ({ page, request }) => {
  const root = await say(request, "mattermost", { user: "ada", channel: "dm-ada", direct: true, text: "is the build green?" });
  await expect.poll(() => botSaid(request, "mattermost", root)).toContain("Stub answer");
  await page.goto("/");
  await expect(page.locator(`[data-testid="session-row"][data-session-id="mattermost_dm-ada_${root}"]`)).toBeVisible();
});

test("Discord works only for linked people, in a thread of its own", async ({ page, request }) => {
  const refused = await say(request, "discord", { user: "ada", channel: "general", guild: "g1", mention: true, text: "hello" });
  await expect.poll(() => botSaid(request, "discord", refused)).toContain("only work for linked members");

  const connect = await linkCode(page);
  await say(request, "discord", { user: "ada", channel: "dm1", text: connect });
  await expect.poll(() => botSaid(request, "discord", "dm1")).toContain("Linked.");

  const asked = await say(request, "discord", { user: "ada", channel: "general", guild: "g1", mention: true, text: "what broke?" });
  await expect.poll(() => botSaid(request, "discord", asked)).toContain("Stub answer");
  // In the thread the bot opened, a follow-up continues the same session.
  await say(request, "discord", { user: "ada", channel: asked, guild: "g1", mention: true, text: "and since when?" });
  await page.goto(`/chat/discord_general_${asked}`);
  await expect(page.getByText("what broke?").first()).toBeVisible();
  await expect(page.getByText("and since when?").first()).toBeVisible();

  // The session says where it lives, leads back there and is listed with the chats.
  await expect(page.getByTestId("thread-banner")).toHaveAttribute("data-platform", "discord");
  await expect(page.getByTestId("open-thread-header")).toHaveAttribute("href", /^https:\/\/discord\.com\//);
  await page.getByRole("button", { name: "Slack", exact: true }).click();
  const row = page.locator(`[data-testid="session-row"][data-session-id="discord_general_${asked}"]`);
  await expect(row.getByTestId("session-platform")).toHaveAttribute("data-platform", "discord");
});

test("a question asked in a direct chat without threads is answered by its number", async ({ request }) => {
  const question = `[stub:call ask_question ${JSON.stringify({ question: "Which region?", options: ["EU", "US"] })}]`;
  await say(request, "discord", { user: "ada", channel: "dm1", text: `new ${question}` });
  await expect.poll(() => botSaid(request, "discord", "dm1")).toContain("Which region?");
  await say(request, "discord", { user: "ada", channel: "dm1", text: "2" });
  await expect.poll(() => botSaid(request, "discord", "dm1")).toMatch(/Stub answer[^]*US/);
});

test("an administrator closes a channel to the bot and opens it again", async ({ page, request }) => {
  await page.goto("/settings/chat");
  const channels = page.getByTestId("settings-field-chat-allowed_channels");
  await channels.fill("elsewhere");
  await page.getByTestId("settings-save-all").click();
  await expect
    .poll(async () => (await (await page.request.get("/v1/admin/settings/chat")).json()).config.allowed_channels)
    .toEqual(["elsewhere"]);
  const closed = await say(request, "mattermost", { user: "grace", channel: "town", text: "@majordome hello?" });
  await expect.poll(() => botSaid(request, "mattermost", closed)).toContain("not enabled in this conversation");

  await page.reload();
  await expect(channels).toHaveValue("elsewhere");
  await channels.fill("");
  await page.getByTestId("settings-save-all").click();
  await expect
    .poll(async () => (await (await page.request.get("/v1/admin/settings/chat")).json()).config.allowed_channels)
    .toEqual([]);
  const open = await say(request, "mattermost", { user: "grace", channel: "town", text: "@majordome hello again" });
  await expect.poll(() => botSaid(request, "mattermost", open)).toContain("Stub answer");
});

test("unlinking makes the person a guest again", async ({ page, request }) => {
  await page.goto("/settings/chat");
  const account = page.getByTestId("chat-account-discord");
  await account.getByRole("button", { name: "Unlink" }).click();
  await expect(account).toContainText("Not linked");
  await say(request, "discord", { user: "ada", channel: "dm2", text: "still there?" });
  await expect.poll(() => botSaid(request, "discord", "dm2")).toContain("only work for linked members");
});
