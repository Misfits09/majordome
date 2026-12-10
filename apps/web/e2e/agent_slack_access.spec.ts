import { test, expect } from "@playwright/test";
import { API_URL } from "./support/env";

/**
 * The Slack section of an agent: the channels it may read outside a Slack thread, and the bot
 * that carries those calls. A grant is granted in Slack (`/majordome grant <agent id>`), so the
 * section lists it, states the read-only scope and removes one; a bot that no longer exists is
 * shown as unavailable, with the global bot as the one that applies.
 */
test("an agent's Slack access states its scope, removes a grant and flags a missing bot", async ({
  page,
  request,
}) => {
  const suffix = Date.now();
  const name = `Slack reader ${suffix}`;
  const created = await request.post(`${API_URL}/v1/agents`, {
    data: {
      id: `agent-slack-${suffix}`,
      name,
      role_title: "Support reader",
      system_prompt: "Read the support channel.",
      model: "",
      scope: "org",
      slack_channels: ["C0123"],
      slack_bot_id: "bot-no-longer-there",
    },
  });
  expect(created.ok()).toBeTruthy();
  const agent = await created.json();

  try {
    await page.goto("/settings/agents");
    await page.getByTestId(`agent-item-${agent.id}`).click();
    await page.getByTestId("agent-section-slack").click();

    await expect(page.getByTestId("agent-slack-scope")).toContainText("read tools alone");
    await expect(page.getByTestId("agent-slack-bot")).toBeVisible();
    await expect(page.getByTestId("agent-slack-bot-unavailable")).toBeVisible();

    await page.getByTestId("agent-slack-remove-C0123").click();
    await expect(page.getByTestId("agent-slack-remove-C0123")).toHaveCount(0);
    await page.getByTestId("agent-save").click();
    await expect(page.getByTestId("agent-save")).toHaveText(/Saved/);

    const agents = await (await request.get(`${API_URL}/v1/agents`)).json();
    const saved = agents.find((a: { id: string }) => a.id === agent.id);
    expect(saved.slack_channels).toEqual([]);
  } finally {
    await request.delete(`${API_URL}/v1/agents/${agent.id}`);
  }
});
