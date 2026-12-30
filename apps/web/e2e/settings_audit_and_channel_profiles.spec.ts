import { test, expect } from "@playwright/test";
import { APPEARANCES, expectAccessible } from "./support/checks";

const row = (id: string, eventType: string, extra: Record<string, unknown> = {}) => ({
  id, event_type: eventType, actor_user_id: "u1", session_id: null, tool_name: "slack", risk_level: null,
  approved_by: null, result_summary: "updated", created_at: 1700000000, redacted: false, redaction_count: 0,
  metadata: {}, ...extra,
});

for (const appearance of APPEARANCES) {
  test.describe(appearance.name, () => {
    test.use({ colorScheme: appearance.colorScheme, viewport: appearance.viewport });

    test("an administrator searches the whole audit log and keeps the search on reload", async ({ page }) => {
      const recent = row("1", "settings_change");
      const old = row("2", "credential_change", {
        actor_user_id: "u_old", session_id: "s_old", tool_name: "rotated-long-ago",
        redacted: true, redaction_count: 2, metadata: { provider: "github" },
      });
      const asked: string[] = [];
      // The API does the filtering (tests/integration/test_audit_events.py); here the older
      // event is only ever answered to a question that names it.
      await page.route("**/v1/admin/audit*", (route) => {
        const query = new URL(route.request().url()).searchParams;
        asked.push(query.toString());
        const found = query.get("event_type") === "credential_change" ? [old] : [recent];
        return route.fulfill({
          status: 200,
          contentType: "application/json",
          body: JSON.stringify({
            events: found,
            next_cursor: null,
            retention: { audit_days: 90 },
            event_types: ["credential_change", "settings_change"],
          }),
        });
      });
      await page.goto("/settings/org/audit");
      await expect(page.getByRole("heading", { name: "Audit log" })).toBeVisible();
      await expect(page.getByText("Events are kept for 90 days")).toBeVisible();
      const table = page.getByTestId("audit-table");
      await expect(table.getByRole("row")).toHaveCount(2);
      await expect(table).not.toContainText("rotated-long-ago");

      await page.getByTestId("audit-type-filter").selectOption("credential_change");
      await expect(table).toContainText("rotated-long-ago");
      await page.getByTestId("audit-actor-filter").selectOption("u_old");
      await page.getByTestId("audit-session-filter").fill("s_old");
      await page.getByTestId("audit-session-filter").press("Enter");
      await page.getByTestId("audit-from-filter").fill("2023-11-01");
      await page.getByTestId("audit-to-filter").fill("2023-11-30");
      const sent = () => Object.fromEntries(new URLSearchParams(asked.at(-1)));
      await expect.poll(sent).toMatchObject({ event_type: "credential_change", actor: "u_old", session_id: "s_old" });
      // Both days count in full.
      await expect.poll(() => Number(sent().until) - Number(sent().since)).toBeGreaterThan(29 * 86400);

      await page.getByTestId("audit-details").click();
      await expect(table).toContainText("provider: github");
      await expect(table).toContainText("session_id: s_old");
      await expectAccessible(page);

      asked.length = 0;
      await page.reload();
      await expect(page.getByTestId("audit-type-filter")).toHaveValue("credential_change");
      await expect(page.getByTestId("audit-actor-filter")).toHaveValue("u_old");
      await expect(page.getByTestId("audit-session-filter")).toHaveValue("s_old");
      await expect(page.getByTestId("audit-to-filter")).toHaveValue("2023-11-30");
      await expect.poll(sent).toMatchObject({ event_type: "credential_change", actor: "u_old", session_id: "s_old" });

      await page.getByTestId("audit-clear-filters").click();
      await expect(table).not.toContainText("rotated-long-ago");
      await expect(page).toHaveURL(/\/settings\/org\/audit$/);
    });
  });
}

test("an administrator configures a channel profile on a Slack bot", async ({ page }) => {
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
  await page.getByTestId("bot-name-input").fill("Profiles Bot");
  await page.getByTestId("bot-token-input").fill("xoxb-dummy");
  await page.getByTestId("app-token-input").fill("xapp-dummy");

  await page.getByRole("tab", { name: "Routing" }).click();
  await page.getByTestId("routing-add-channel").click();
  await page.getByTestId("routing-match-1").fill("C0123ABCD");
  await page.getByTestId("routing-details-1").click();
  await page.getByLabel("Response mode").selectOption("private");
  await page.getByLabel("Allowed tools").fill("file_read, grep_search");
  await page.getByLabel("House rules").fill("Answer in French.");

  await page.getByTestId("save-bot-button").click();
  await expect.poll(() => saved).not.toBeNull();
  expect((saved as unknown as { policy: Record<string, unknown> }).policy).toEqual({
    channel_profiles: {
      C0123ABCD: { response_mode: "private", allowed_tools: ["file_read", "grep_search"], instructions: "Answer in French." },
    },
  });

  await page.getByRole("button", { name: "Remove C0123ABCD" }).click();
  await expect(page.getByTestId("routing-row-1")).toHaveCount(0);
});
