import { test, expect, type APIRequestContext } from "@playwright/test";
import { API_URL as API } from "./support/env";


async function harnessSettings(request: APIRequestContext, config: Record<string, unknown>): Promise<void> {
  const saved = await request.put(`${API}/v1/admin/settings/harness`, { data: { config } });
  expect(saved.ok()).toBeTruthy();
}

test.describe("External harnesses", () => {
  test.afterEach(async ({ request }) => {
    await harnessSettings(request, {});
    for (const item of await (await request.get(`${API}/v1/harness/subscriptions`)).json()) {
      await request.delete(`${API}/v1/harness/subscriptions/${item.id}`);
    }
    for (const runner of await (await request.get(`${API}/v1/harness/runners`)).json()) {
      await request.delete(`${API}/v1/harness/runners/${runner.id}`);
    }
  });

  test("an agent's runtime is chosen in the editor and saved", async ({ page, request }) => {
    await harnessSettings(request, { blocked_kinds: ["codex"] });
    const agentName = `Claude engineer ${Date.now()}`;
    try {
      await page.goto("/settings/agents");
      await page.getByTestId("agent-new").click();
      await page.getByTestId("agent-name").fill(agentName);
      await page.getByTestId("agent-section-runtime").click();
      await expect(page.getByTestId("runtime-codex")).toBeDisabled();
      await page.getByTestId("runtime-claude_code").check();
      await expect(page.getByTestId("runtime-subscription-notice")).toBeVisible();
      await page.getByTestId("runtime-auth").selectOption("api_key");
      await expect(page.getByTestId("runtime-subscription-notice")).toHaveCount(0);
      await page.getByTestId("runtime-model").selectOption("opus");
      await page.getByTestId("runtime-fallback").selectOption("native");
      await page.getByTestId("agent-save").click();
      await expect(page.getByTestId("agent-save")).toHaveText(/Saved/);

      const agents = await (await page.request.get("/v1/agents")).json();
      const saved = agents.find((a: { name: string }) => a.name === agentName);
      expect(saved.harness).toMatchObject({ kind: "claude_code", auth: "api_key", model: "opus", fallback: "native" });
    } finally {
      for (const agent of await (await request.get(`${API}/v1/agents`)).json()) {
        if (agent.name === agentName) await request.delete(`${API}/v1/agents/${agent.id}`);
      }
    }
  });

  test("the editor says what a runtime does not do with this agent's tools", async ({ page, request }) => {
    const id = `limits-${Date.now()}`;
    const created = await request.post(`${API}/v1/agents`, {
      data: { id, name: id, role_title: "Engineer", system_prompt: "x", sandbox_enabled: true, whitelisted_tools: ["file_read", "env_set"] },
    });
    expect(created.ok()).toBeTruthy();
    try {
      await page.goto("/settings/agents");
      await page.getByTestId(`agent-item-${(await created.json()).id}`).click();
      await page.getByTestId("agent-section-runtime").click();
      await expect(page.getByTestId("runtime-limits")).toHaveCount(0);
      await page.getByTestId("runtime-claude_code").check();

      await expect(page.getByTestId("runtime-missing-tools")).toContainText("env_set");
      await expect(page.getByTestId("runtime-missing-tools")).not.toContainText("file_read");
      const limits = page.getByTestId("runtime-limits");
      await limits.getByText("What works differently with Claude Code").click();
      await expect(limits.getByRole("listitem").filter({ hasText: "subagent roles are not used" })).toBeVisible();
    } finally {
      await request.delete(`${API}/v1/agents/${(await created.json()).id}`);
    }
  });

  test("choosing Claude Code says what is left to set up before it can run", async ({ page, request }) => {
    await harnessSettings(request, { allow_subscriptions: true });
    await page.goto("/settings/agents");
    await page.getByTestId("agent-new").click();
    await page.getByTestId("agent-section-runtime").click();
    await page.getByTestId("runtime-claude_code").check();

    // Subscriptions stay out of this deployment's sandboxes: the agent starts on a runner.
    const readiness = page.getByTestId("runtime-readiness");
    await expect(page.getByTestId("runtime-host")).toHaveValue("runner");
    await expect(readiness).toHaveAttribute("data-ready", "false");
    await expect(page.getByTestId("readiness-runner")).toHaveAttribute("data-state", "todo");
    await expect(page.getByTestId("readiness-runner").getByRole("link")).toHaveAttribute("href", "/settings/user/harness");

    await page.getByTestId("runtime-host").selectOption("sandbox");
    await expect(page.getByTestId("readiness-subscription")).toContainText("only on runners");

    await page.getByTestId("runtime-auth").selectOption("api_key");
    await expect(page.getByTestId("readiness-api-key")).toHaveAttribute("data-state", "info");
    await expect(readiness).toHaveAttribute("data-ready", "true");

    const created = await request.post(`${API}/v1/harness/runners`, { data: { name: "Laptop" } });
    expect(created.ok()).toBeTruthy();
    await page.getByTestId("runtime-host").selectOption("runner");
    await page.evaluate(() => window.dispatchEvent(new Event("focus")));
    await expect(page.getByTestId("readiness-runner")).toContainText("Laptop is offline");
  });

  test("a subscription is connected only with the notice accepted, and shown by its fingerprint", async ({ page, request }) => {
    await harnessSettings(request, { allow_subscriptions: true });
    const token = "sk-ant-oat01-e2e-subscription-token-0123456789";
    await page.goto("/settings/user/harness");
    const panel = page.getByTestId("subscriptions-panel");
    await panel.getByTestId("subscription-token").fill(token);
    await expect(panel.getByTestId("subscription-connect")).toBeDisabled();
    await panel.getByTestId("subscription-accept").check();
    await panel.getByTestId("subscription-connect").click();
    await expect(panel.getByTestId("subscription-row")).toHaveCount(1);
    await expect(panel).not.toContainText(token);
  });

  test("plan usage says when the CLI last reported it, in settings and in the session header", async ({ page, request }) => {
    await harnessSettings(request, { allow_subscriptions: true });
    const asOf = Math.floor(Date.now() / 1000) - 12 * 60;
    const quota = { as_of: asOf, windows: { five_hour: { utilization: 24, status: "allowed" }, seven_day: { utilization: 54, status: "allowed" } } };
    await page.route("**/v1/harness/subscriptions", (route) =>
      route.request().method() === "GET"
        ? route.fulfill({ json: [{ id: "c1", provider: "anthropic", label: "Claude subscription", fingerprint: "sk-ant-…6789", created_at: asOf, terms_accepted: true, quota }] })
        : route.fallback(),
    );
    await page.route("**/v1/harness/quota", (route) =>
      route.fulfill({ json: [{ kind: "claude_code", title: "Claude Code", source: "subscription", name: "Claude subscription", quota }] }),
    );

    await page.goto("/settings/user/harness");
    await expect(page.getByTestId("subscription-quota")).toContainText("5 hours: 24%");
    await expect(page.getByTestId("subscription-quota-seen")).toContainText("12 min ago");

    const agentName = `Plan usage ${Date.now()}`;
    const created = await request.post(`${API}/v1/agents`, {
      data: { id: `plan-usage-${Date.now()}`, name: agentName, role_title: "Engineer", system_prompt: "x", sandbox_enabled: true, harness: { kind: "claude_code", auth: "api_key", host: "sandbox", model: "", fallback: "refuse" } },
    });
    expect(created.ok()).toBeTruthy();
    const agentId = (await created.json()).id as string;
    const sessionId = (await (await request.post(`${API}/v1/sessions`, { data: { title: "A long conversation title that has to give way to the pills" } })).json()).session_id as string;
    await request.patch(`${API}/v1/sessions/${sessionId}`, { data: { metadata: { agent_id: agentId, inference_mode: "agent" } } });
    const none = { calls: 0, prompt_tokens: 0, cache_read_tokens: 0, cache_creation_tokens: 0, completion_tokens: 0, total_tokens: 0, cost_usd: 0, own_key_cost_usd: 0 };
    await page.route(`**/v1/sessions/${sessionId}/usage`, (route) =>
      route.fulfill({ json: { session_id: sessionId, totals: { ...none, calls: 3, cost_usd: 0.0014 }, turns: [], models: [], before_first_turn: none } }),
    );
    try {
      await page.goto(`/chat/${sessionId}`);
      // The header names the harness; the plan's windows and their age are in its tooltip and
      // the usage panel, and the header stays one line.
      const chip = page.getByTestId("agent-chip");
      await expect(page.getByTestId("harness-chip")).toHaveText("Claude Code");
      await expect(chip).toHaveAttribute("title", /Your plan, as of .* · 12 min ago:\n5 hours: 24%/);
      await expect(page.getByTestId("plan-warning")).toHaveCount(0);
      await page.getByTestId("session-usage-chip").click();
      await expect(page.getByTestId("session-usage-plan")).toContainText("5 hours");
      await expect(page.getByTestId("session-usage-plan-windows-seen")).toContainText("12 min ago");

      // Every pill keeps to one line and the header does not overflow.
      const header = page.locator("header").first();
      expect(await header.evaluate((el) => el.scrollWidth <= el.clientWidth)).toBe(true);
      for (const id of ["status-chip", "session-usage-chip", "agent-chip"]) {
        expect((await page.getByTestId(id).boundingBox())?.height ?? 0).toBeLessThanOrEqual(34);
      }
    } finally {
      for (const agent of await (await request.get(`${API}/v1/agents`)).json()) {
        if (agent.name === agentName) await request.delete(`${API}/v1/agents/${agent.id}`);
      }
    }
  });

  test("a token the provider refused is marked until a new one is connected", async ({ page, request }) => {
    await harnessSettings(request, { allow_subscriptions: true });
    const at = Math.floor(Date.now() / 1000) - 3600;
    await page.route("**/v1/harness/subscriptions", (route) =>
      route.request().method() === "GET"
        ? route.fulfill({
            json: [{ id: "c1", provider: "anthropic", label: "Claude subscription", fingerprint: "sk-ant-…6789", created_at: at - 600, terms_accepted: true, quota: null, refused: { error: "Failed to authenticate. API Error: 401 Invalid bearer token", at } }],
          })
        : route.fallback(),
    );

    await page.goto("/settings/user/harness");
    const refused = page.getByTestId("subscription-refused");
    await expect(refused).toContainText("401 Invalid bearer token");
    await expect(refused).toContainText("fail until you connect a new token");
  });

  test("harness agents and their sessions carry the harness's mark, explained on hover", async ({ page, request }) => {
    const agentName = `Marked ${Date.now()}`;
    const created = await request.post(`${API}/v1/agents`, {
      data: { id: `marked-${Date.now()}`, name: agentName, role_title: "Engineer", system_prompt: "x", sandbox_enabled: true, harness: { kind: "claude_code", auth: "api_key", host: "sandbox", model: "sonnet", fallback: "refuse" } },
    });
    expect(created.ok()).toBeTruthy();
    const agentId = (await created.json()).id as string;
    const sessionId = (await (await request.post(`${API}/v1/sessions`, { data: { title: "Marked session" } })).json()).session_id as string;
    await request.patch(`${API}/v1/sessions/${sessionId}`, { data: { metadata: { agent_id: agentId, inference_mode: "agent" } } });
    const explained = /Claude Code runs this session: the official Claude Code program answers with its own tools, in the session's sandbox, paid with an API key/;
    try {
      await page.goto(`/chat/${sessionId}`);
      const row = page.locator(`[data-testid="session-row"][data-session-id="${sessionId}"]`);
      await expect(row.getByTestId("session-harness")).toHaveAttribute("data-harness", "claude_code");
      await expect(row.getByTestId("session-harness")).toHaveAttribute("title", explained);
      await expect(page.getByTestId("harness-banner")).toContainText(explained);
      await expect(page.getByTestId("harness-chip")).toHaveAttribute("data-harness", "claude_code");

      await page.getByTestId("agent-model-picker").click();
      const option = page.getByRole("button", { name: new RegExp(agentName) }).first();
      await expect(option.getByTestId("agent-harness")).toHaveText("Claude Code · sonnet");

      await page.goto("/settings/agents");
      await expect(page.getByTestId(`agent-item-${agentId}`).getByTestId("agent-harness")).toHaveAttribute("title", explained);
    } finally {
      await request.delete(`${API}/v1/agents/${agentId}`);
    }
  });

  test("a runner's token and commands are shown once", async ({ page }) => {
    await page.goto("/settings/user/harness");
    const panel = page.getByTestId("runners-panel");
    await panel.getByTestId("runner-name").fill("Build box");
    await panel.getByTestId("runner-add").click();
    const created = panel.getByTestId("runner-created");
    await expect(created).toContainText("majordome-runner connect");
    await expect(created).toContainText("rcrun_");
    await expect(panel.getByTestId("runner-row")).toContainText("Build box");
    await page.reload();
    await expect(page.getByTestId("runner-created")).toHaveCount(0);
    await expect(page.getByTestId("runner-row")).toContainText("offline");
  });

  test("a runner without a Codex login says how to sign in before a Codex agent can run", async ({ page, request }) => {
    await harnessSettings(request, { allow_subscriptions: true });
    const { token } = await (await request.post(`${API}/v1/harness/runners`, { data: { name: "Codex box" } })).json();
    const socket = new WebSocket(`${API.replace(/^http/, "ws")}/v1/runners/connect`);
    await new Promise((resolve, reject) => {
      socket.onopen = () => socket.send(JSON.stringify({ op: "hello", token, version: "0.18.0", isolation: "container", capabilities: { codex: true, codex_signed_in: false, confined_writes: true } }));
      socket.onmessage = resolve;
      socket.onclose = reject;
    });
    try {
      await page.goto("/settings/agents");
      await page.getByTestId("agent-new").click();
      await page.getByTestId("agent-section-runtime").click();
      await page.getByTestId("runtime-codex").check();
      await page.getByTestId("runtime-host").selectOption("runner");
      await page.getByTestId("runtime-auth").selectOption("subscription");
      await expect(page.getByTestId("readiness-runner-login")).toContainText("codex login");
    } finally {
      socket.close();
    }
  });

  test("the owner of a runner without the write fix is told to update it", async ({ page, request }) => {
    const { token } = await (await request.post(`${API}/v1/harness/runners`, { data: { name: "Old box" } })).json();
    const socket = new WebSocket(`${API.replace(/^http/, "ws")}/v1/runners/connect`);
    await new Promise((resolve, reject) => {
      socket.onopen = () => socket.send(JSON.stringify({ op: "hello", token, version: "0.18.0", isolation: "container", capabilities: { claude: true } }));
      socket.onmessage = resolve;
      socket.onclose = reject;
    });
    try {
      await page.goto("/settings/user/harness");
      const row = page.getByTestId("runner-row").filter({ hasText: "Old box" });
      await expect(row.getByTestId("runner-outdated")).toContainText("uv tool install --force");
    } finally {
      socket.close();
    }
  });
});
