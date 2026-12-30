import { test, expect, type Page } from "@playwright/test";
import { API_URL } from "./support/env";

/** The model catalogue as the API returns it, far more than the placeholder list. */
const CATALOGUE = {
  default_model: "openrouter/deepseek/deepseek-v4.1-flash",
  models: Array.from({ length: 240 }, (_, i) => ({
    id: `openrouter/vendor-${i % 12}/model-${i}`,
    name: `Vendor ${i % 12} Model ${i}`,
    context_window: 131072,
    provider: `Vendor ${i % 12}`,
  })).concat([
    {
      id: "openrouter/acme/thinker-pro",
      name: "Acme Thinker Pro",
      context_window: 200000,
      provider: "Acme",
    },
  ]),
};

async function serveCatalogue(page: Page) {
  // The composer's list and the agent editor's (`?scope=agents`).
  await page.route(/\/v1\/models(\?.*)?$/, (route) => route.fulfill({ json: CATALOGUE }));
}

test("the agent editor searches the full model catalogue", async ({ page }) => {
  await serveCatalogue(page);
  await page.goto("/settings/agents");
  await page.getByTestId("agent-new").click();
  await page.getByTestId("agent-section-model").click();

  const picker = page.getByTestId("agent-model");
  await expect(picker).toContainText("Organization default");
  await picker.click();
  const search = page.getByTestId("agent-model-search");
  await expect(search).toHaveAttribute("placeholder", /Search 241 models/);
  await search.fill("acme thinker");
  await page.getByRole("option", { name: /Acme Thinker Pro/ }).click();

  await expect(picker).toContainText("Acme Thinker Pro");
  await expect(picker).toContainText("openrouter/acme/thinker-pro");
});

test("an answer keeps the agent that wrote it when the selection changes", async ({ page, request }) => {
  const created = await request.post(`${API_URL}/v1/sessions`, { data: { title: "Who answered" } });
  const sessionId = (await created.json()).session_id as string;
  const sent: Record<string, unknown>[] = [];
  await page.routeWebSocket(/\/v1\/sessions\/[^/]+\/ws/, (ws) => {
    const server = ws.connectToServer();
    ws.onMessage((message) => {
      const frame = JSON.parse(String(message));
      if (frame.type === "turn") sent.push(frame);
      server.send(message);
    });
    server.onMessage((message) => {
      const frame = JSON.parse(String(message));
      if (frame.session?.session_id === sessionId) {
        frame.session.conversation_history = [
          {
            role: "user",
            content: "Review this",
            agent_id: "persona-security",
            agent_name: "Security & Penetration Auditor",
            model: "openrouter/acme/thinker-pro",
          },
          { role: "assistant", content: "Reviewed: no findings." },
        ];
      }
      ws.send(JSON.stringify(frame));
    });
  });

  await serveCatalogue(page);
  await page.goto(`/chat/${sessionId}`);
  const answeredBy = page.getByTestId("answered-by").first();
  await expect(answeredBy).toHaveText("Security & Penetration Auditor");

  // A raw model for the next message: the answer above still names its own agent.
  await page.getByTestId("agent-model-picker").click();
  await page.getByPlaceholder(/Filter models/).fill("thinker");
  await page.getByRole("button", { name: /Acme Thinker Pro/ }).click();
  await expect(answeredBy).toHaveText("Security & Penetration Auditor");

  await page.getByTestId("instruction-input").fill("Now fix it");
  await page.getByTestId("ignite-button").click();
  await expect.poll(() => sent.length).toBeGreaterThan(0);
  expect(sent[0]).toMatchObject({ mode: "direct", model: "openrouter/acme/thinker-pro" });
  expect(sent[0]).not.toHaveProperty("agent_id");
});

test("the agents are listed even when the first read of them fails", async ({ page, request }) => {
  const id = `second-try-${Date.now()}`;
  const name = `Second try ${id}`;
  const created = await request.post(`${API_URL}/v1/agents`, {
    data: { id, name, role_title: "Helper", model: "openrouter/deepseek/deepseek-v4.1-flash", system_prompt: "Help." },
  });
  expect(created.ok()).toBeTruthy();
  let refused = 0;
  await page.route(/\/v1\/agents$/, async (route) => {
    // Every read of the page's start: React's strict mode runs it twice.
    if (refused < 2) {
      refused += 1;
      await route.abort();
    } else {
      await route.fallback();
    }
  });
  try {
    await page.goto("/chat/draft");
    await page.getByTestId("agent-model-picker").click();
    await expect(page.getByRole("button", { name: new RegExp(name) }).first()).toBeVisible();
  } finally {
    await request.delete(`${API_URL}/v1/agents/${id}`);
  }
});

test("a message to an agent names no model: the server's default applies", async ({ page }) => {
  // The page used to send a model of its own for an agent without one. With only an Anthropic or
  // OpenAI key, the first message then asked for a provider nobody had set up.
  const sent: Record<string, unknown>[] = [];
  page.on("request", (request) => {
    if (request.method() === "POST" && /\/v1\/sessions$/.test(request.url())) sent.push(request.postDataJSON());
  });
  const frames: string[] = [];
  page.on("websocket", (ws) => ws.on("framesent", ({ payload }) => frames.push(String(payload))));

  await page.goto("/chat/draft");
  await page.getByTestId("instruction-input").fill("first");
  await page.getByTestId("ignite-button").click();
  await expect(page).toHaveURL(/\/chat\/session_/);
  expect(sent[0]).toMatchObject({ mode: "agent" });
  expect(sent[0]).not.toHaveProperty("model");

  await expect(page.getByText(/Stub answer/).first()).toBeVisible();
  await page.getByTestId("instruction-input").fill("second");
  await page.getByTestId("ignite-button").click();
  await expect.poll(() => frames.some((frame) => frame.includes('"second"'))).toBe(true);
  expect(frames.find((frame) => frame.includes('"second"'))).not.toMatch(/"model":\s*"/);
});

test("a message sent before the agents are listed goes to the conversation's own agent", async ({ page, request }) => {
  const id = `own-agent-${Date.now()}`;
  const created = await request.post(`${API_URL}/v1/agents`, {
    data: { id, name: `Own ${id}`, role_title: "Helper", model: "openrouter/deepseek/deepseek-v4.1-flash", system_prompt: "Help." },
  });
  expect(created.ok()).toBeTruthy();
  const session = await request.post(`${API_URL}/v1/sessions`, { data: { title: "Early message", agent_id: id } });
  const sessionId = (await session.json()).session_id as string;
  let list = () => {};
  const listed = new Promise<void>((resolve) => (list = resolve));
  await page.route(/\/v1\/agents$/, async (route) => {
    await listed;
    await route.fallback().catch(() => {});
  });
  const started: Record<string, unknown>[] = [];
  page.on("request", (r) => {
    if (r.method() === "POST" && /\/v1\/sessions$/.test(r.url())) started.push(r.postDataJSON());
  });
  const frames: string[] = [];
  page.on("websocket", (ws) => ws.on("framesent", ({ payload }) => frames.push(String(payload))));
  try {
    await page.goto(`/chat/${sessionId}`);
    await page.getByTestId("instruction-input").fill("early");
    await page.getByTestId("ignite-button").click();
    await expect.poll(() => frames.find((frame) => frame.includes('"early"')) ?? "").toContain(`"agent_id":"${id}"`);
    await expect(page.getByText(/Stub answer/).first()).toBeVisible();
    expect((await (await request.get(`${API_URL}/v1/sessions/${sessionId}`)).json()).agent_id).toBe(id);

    // A new conversation names none: the server knows whose default applies.
    await page.goto("/chat/draft");
    await page.getByTestId("instruction-input").fill("first of all");
    await page.getByTestId("ignite-button").click();
    await expect(page).toHaveURL(/\/chat\/session_/);
    expect(started[0]).not.toHaveProperty("agent_id");
  } finally {
    list();
    await page.unrouteAll({ behavior: "ignoreErrors" });
    await request.delete(`${API_URL}/v1/agents/${id}`);
  }
});
