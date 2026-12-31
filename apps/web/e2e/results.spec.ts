import { readFile } from "node:fs/promises";
import { expect, test } from "@playwright/test";
import { expectPartAccessible } from "./support/accessibility";
import { API_URL } from "./support/env";

const ended = { opened: 5, merged: 3, closed: 1, still_open: 1, merge_rate: 0.75, cost_usd: 9, cost_per_merged_usd: 3, median_hours_to_merge: 50 };
const waiting = { opened: 1, merged: 0, closed: 0, still_open: 1, merge_rate: null, cost_usd: 2, cost_per_merged_usd: null, median_hours_to_merge: null };

test("an administrator reads what the agent's pull requests became, by mission, agent and team", async ({ page }) => {
  const asked: string[] = [];
  const since = Math.floor(Date.UTC(2026, 0, 5) / 1000);
  // Pull requests are opened and merged on forges the suite does not have: the figures are given.
  await page.route("**/v1/admin/results?*", (route) => {
    asked.push(new URL(route.request().url()).search);
    return route.fulfill({
      json: {
        since,
        recorded_since: since,
        total: ended,
        by_mission: [{ key: "m1", name: "Fix flaky tests", ...ended }, { key: "none", name: "No mission", ...waiting }],
        by_agent: [{ key: "a1", name: "Maintainer", ...ended }],
        by_team: [{ key: "t1", name: "Payments", ...ended }],
      },
    });
  });
  await page.goto("/settings/org/spend");
  const panel = page.getByTestId("results-panel");
  await expect(panel).toContainText("75% (3 of 4)");
  await expect(panel).toContainText("$3.00");
  await expect(panel.getByTestId("results-since")).toContainText("What came before is unknown");
  // Nothing ended yet is not the same as nothing merged.
  await expect(panel.getByRole("row", { name: /No mission/ })).toContainText("—");
  await panel.getByRole("tab", { name: "By team" }).click();
  await expect(panel.getByRole("row", { name: /Payments/ })).toBeVisible();
  await panel.getByRole("tab", { name: "By team" }).press("ArrowLeft");
  await expect(panel.getByRole("row", { name: /Maintainer/ })).toBeVisible();
  await panel.getByLabel("Period").selectOption("30");
  await expect.poll(() => asked.at(-1)).toBe("?days=30");
  await expectPartAccessible(page, '[data-testid="results-panel"]');
});

test("the CSV holds the pull requests of the period", async ({ page, request }) => {
  await page.goto("/settings/org/spend");
  const panel = page.getByTestId("results-panel");
  await expect(panel.getByRole("tabpanel")).toBeVisible();
  const download = page.waitForEvent("download");
  await panel.getByRole("link", { name: "CSV" }).click();
  const text = await readFile(await (await download).path(), "utf8");
  expect(text.split("\r\n")[0]).toBe("opened_at,ended_at,state,forge,repository,number,url,mission,agent,team,cost_usd");
  expect((await request.get(`${API_URL}/v1/admin/results/pull-requests.csv`)).ok()).toBe(true);
});
