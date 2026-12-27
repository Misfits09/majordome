import { test, expect, type Page } from "@playwright/test";

/**
 * Every agent's steps carry the platform's own tools; MCP tools are listed by name and loaded when
 * the agent needs them, unless it keeps them active with a pin or a pattern. Past a number of MCP
 * tools kept active, the page warns.
 */
const TOOLS = ["search_logs", ...Array.from({ length: 31 }, (_, n) => `query_${n}`)];

async function openToolsOfNewAgent(page: Page, name: string): Promise<void> {
  await page.route("**/v1/mcp/servers", (route) =>
    route.request().method() === "GET"
      ? route.fulfill({
          json: [
            {
              id: "e2e-signoz",
              name: "SigNoz",
              transport: "streamable_http",
              endpoint_or_command: "https://mcp.example.test/signoz",
              status: "connected",
              tools_count: TOOLS.length,
              tools: TOOLS.map((tool) => ({ name: tool, description: "Reads telemetry" })),
            },
          ],
        })
      : route.fallback()
  );
  await page.goto("/settings/agents");
  await page.getByTestId("agent-new").click();
  await page.getByTestId("agent-name").fill(name);
  await page.getByTestId("agent-section-tools").click();
  // A new agent may use every tool, including ones added later.
  await expect(page.getByTestId("agent-allow-all")).toBeChecked();
  await page.getByRole("button", { name: "Advanced: MCP tools kept active" }).click();
  // Tools are grouped by domain, collapsed until opened.
  await page.getByTestId("agent-tool-group-header-git").click();
  await page.getByTestId("agent-tool-group-header-mcp-signoz").click();
}

test.describe("Agent tool loading", () => {
  test("platform tools need no pin, and kept-active MCP tools and patterns are saved", async ({ page }) => {
    await openToolsOfNewAgent(page, "Pinned Investigator");

    await expect(page.getByTestId("agent-tool-git_commit").getByTestId("tool-state-core")).toBeVisible();
    await expect(page.getByTestId("agent-tool-git_status").getByTestId("tool-state-active")).toBeVisible();
    await expect(page.getByTestId("agent-pin-git_status")).toHaveCount(0);
    const search = page.getByTestId("agent-tool-mcp__signoz__search_logs");
    await expect(search.getByTestId("tool-state-deferred")).toBeVisible();
    const pin = page.getByTestId("agent-pin-mcp__signoz__search_logs");
    await pin.click();
    await expect(pin).toHaveAttribute("aria-pressed", "true");
    await expect(search.getByTestId("tool-state-active")).toBeVisible();
    const kept = page.getByTestId("agent-active-tools");
    await expect(kept).toHaveValue("mcp__signoz__search_logs");
    await kept.fill("mcp__signoz__search_logs\nmcp__grafana*");

    await page.getByTestId("agent-save").click();
    await expect(page.getByTestId("agent-save")).toHaveText(/Saved/);

    const agents = await (await page.request.get("/v1/agents")).json();
    const saved = agents.find((a: { name: string }) => a.name === "Pinned Investigator");
    expect(saved.active_tools).toEqual(["mcp__signoz__search_logs", "mcp__grafana*"]);
  });

  test("the page counts what every step carries and warns past the limit", async ({ page }) => {
    await openToolsOfNewAgent(page, "Loading Preview Agent");

    await expect(page.getByTestId("tool-count-deferred")).toHaveText(String(TOOLS.length));
    await expect(page.getByTestId("tool-load-warning")).toHaveCount(0);
    const before = Number(await page.getByTestId("tool-count-active").textContent());

    await page.getByTestId("agent-pin-mcp__signoz__search_logs").click();
    await expect(page.getByTestId("tool-count-active")).toHaveText(String(before + 1));

    // Keeping a whole large server active sends all of it with every step: the page says so.
    await page.getByTestId("agent-active-tools").fill("mcp__signoz__*");
    await expect(page.getByTestId("tool-count-deferred")).toHaveText("0");
    await expect(page.getByTestId("tool-load-warning")).toContainText("32 MCP tools");
  });
});
