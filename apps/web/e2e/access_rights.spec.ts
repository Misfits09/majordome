import { createServer } from "node:http";
import type { AddressInfo } from "node:net";
import { test, expect } from "@playwright/test";
import { proxyToBackend } from "../src/lib/backend-proxy";
import { APPEARANCES, expectAccessible } from "./support/checks";
import { API_URL } from "./support/env";
import { routeSessionSocket } from "./support/session-socket";

/**
 * What a person may do, as the cockpit shows it: a turn past the rate limit, the supervision
 * mode of a session and its remembered approvals, and an organization memory of somebody else.
 */
for (const appearance of APPEARANCES) {
  test.describe(appearance.name, () => {
    test.use({ colorScheme: appearance.colorScheme, viewport: appearance.viewport });

    test("a message refused for the rate limit comes back to the box", async ({ page, request }) => {
      const created = await request.post(`${API_URL}/v1/sessions`, { data: { title: "Too fast" } });
      const sessionId: string = (await created.json()).session_id;
      const socket = await routeSessionSocket(page, sessionId, { intercept: ["turn"] });
      await page.goto(`/chat/${sessionId}`);
      await socket.ready;

      const box = page.getByTestId("instruction-input");
      await box.fill("Deploy the preview");
      await box.press("Enter");
      await expect.poll(() => socket.sent.filter((frame) => frame.type === "turn").length).toBe(1);
      socket.answer({
        type: "error",
        code: "rate_limited",
        frame: "turn",
        message_id: socket.sent.find((frame) => frame.type === "turn")?.message_id,
        detail: "Rate limit exceeded for this user; retry shortly.",
      });

      await expect(page.getByText("Rate limit exceeded for this user").first()).toBeVisible();
      await expect(box).toHaveValue("Deploy the preview");
      await expect(page.getByTestId("stop-button")).toHaveCount(0);
      await expectAccessible(page);

      await page.reload();
      await socket.ready;
      await expect(page.getByTestId("instruction-input")).toBeVisible();
      await expect(page.getByTestId("user-message")).toHaveCount(0);
    });

    test("an organization memory somebody else wrote offers no way to forget it", async ({ page, request }) => {
      const created = await request.post(`${API_URL}/v1/sessions`, { data: { title: "Shared memory" } });
      const sessionId: string = (await created.json()).session_id;
      const memory = { kind: "fact", confidence: 1, source_session_id: null, created_at: 1_700_000_000, last_used_at: null };
      // Durable memory needs PostgreSQL: the list is the API's, as it answers a member.
      await page.route(/\/v1\/memories(\?.*)?$/, (route) =>
        route.fulfill({
          json: {
            total: 2,
            memories: [
              { ...memory, memory_id: "theirs", scope: "org", content: "Deploys need two approvals.", can_forget: false },
              { ...memory, memory_id: "mine", scope: "user", content: "I prefer small commits.", can_forget: true },
            ],
          },
        }),
      );
      await page.goto(`/chat/${sessionId}`);

      for (let pass = 0; pass < 2; pass += 1) { // as opened, then after a reload
        await page.getByTestId("view-menu-trigger").click();
        await page.getByTestId("memory-inspector-trigger").click();
        const items = page.getByTestId("memory-item");
        await expect(items.filter({ hasText: "two approvals" }).getByTestId("memory-forget")).toHaveCount(0);
        await expect(items.filter({ hasText: "small commits" }).getByTestId("memory-forget")).toBeVisible();
        await expectAccessible(page);
        await page.reload();
      }
    });

    test("a session goes back to the organization's supervision mode", async ({ page, request }) => {
      const created = await request.post(`${API_URL}/v1/sessions`, { data: { title: "Supervised" } });
      const sessionId: string = (await created.json()).session_id;
      const stored = async () =>
        (await (await request.get(`${API_URL}/v1/sessions/${sessionId}`)).json()).metadata.permission_mode ?? null;
      const socket = await routeSessionSocket(page, sessionId);
      await page.goto(`/chat/${sessionId}`);
      await socket.ready;
      const picker = page.getByTestId("permission-mode");

      await picker.selectOption("ask");
      await expect.poll(stored).toBe("ask");
      await picker.selectOption({ label: "Org default" });
      await expect.poll(stored).toBeNull();
      await page.reload();
      await expect(page.getByTestId("instruction-input")).toBeVisible();
      await expect(picker).toHaveValue("");
      await expectAccessible(page);
    });

    test("what was allowed for a session is listed there and can be taken back", async ({ page, request }) => {
      const created = await request.post(`${API_URL}/v1/sessions`, {
        data: { title: "Allowed once", permission_mode: "ask" },
      });
      const sessionId: string = (await created.json()).session_id;
      const socket = await routeSessionSocket(page, sessionId);
      await page.goto(`/chat/${sessionId}`);
      await socket.ready;
      const box = page.getByTestId("instruction-input");
      const card = page.getByTestId("approval-remember-session");
      const run = async () => {
        await box.fill('[stub:call bash_exec {"command": "git status"}]');
        await box.press("Enter");
      };

      await run();
      await card.click();
      const allowed = page.getByTestId("session-approvals");
      await expect(allowed).toHaveText("1 allowed");

      await page.reload();
      await allowed.click();
      const list = page.getByRole("dialog", { name: "Allowed for this session" });
      await expect(list).toContainText("every bash_exec call");
      await expectAccessible(page);
      await list.getByRole("button", { name: "Revoke bash_exec" }).click();
      await expect(allowed).toHaveCount(0);

      // Asked again, as before the approval.
      await run();
      await expect(card).toBeVisible();
      await page.getByRole("button", { name: /deny/i }).first().click();
    });

    test("an approval remembered for a repository says which calls it allows", async ({ page }) => {
      const rule = { scope: "repository", command: "", repository: "acme/app", last_used_at: null };
      // Saved only for a session with a repository, which the fake sandbox has none of.
      await page.route("**/v1/approval-rules", (route) =>
        route.fulfill({
          json: {
            allowed_scopes: ["session", "repository"],
            rules: [
              { ...rule, id: "own", tool: "run_tests" },
              { ...rule, id: "named", tool: "run_tests", command: "pytest -q" },
              { ...rule, id: "tool", tool: "file_write" },
            ],
          },
        }),
      );
      await page.goto("/settings/user/preferences");

      const rows = page.getByTestId("remembered-approvals").getByRole("listitem");
      await expect(rows).toHaveText([
        /^run_tests with the project's own command/,
        /^pytest -q/,
        /^every file_write call/,
      ]);
      await expectAccessible(page);
    });
  });
}

test("the web app passes on no address a caller wrote, unless a proxy in front writes it", async () => {
  const seen: (string | undefined)[] = [];
  const api = createServer((incoming, answer) => {
    seen.push(incoming.headers["x-forwarded-for"] as string | undefined);
    answer.end("{}");
  });
  await new Promise<void>((listening) => api.listen(0, "127.0.0.1", listening));
  const before = { url: process.env.BACKEND_INTERNAL_URL, trust: process.env.MAJORDOME_WEB_TRUST_FORWARDED_FOR };
  process.env.BACKEND_INTERNAL_URL = `http://127.0.0.1:${(api.address() as AddressInfo).port}`;
  const signIn = () =>
    proxyToBackend(
      new Request("http://cockpit.test/api/auth/local/login", { method: "POST", headers: { "X-Forwarded-For": "198.51.100.9" } }),
    );
  try {
    delete process.env.MAJORDOME_WEB_TRUST_FORWARDED_FOR;
    await signIn();
    process.env.MAJORDOME_WEB_TRUST_FORWARDED_FOR = "true";
    await signIn();
  } finally {
    for (const [name, value] of [["BACKEND_INTERNAL_URL", before.url], ["MAJORDOME_WEB_TRUST_FORWARDED_FOR", before.trust]] as const) {
      if (value === undefined) delete process.env[name];
      else process.env[name] = value;
    }
    api.close();
  }
  expect(seen).toEqual([undefined, "198.51.100.9"]);
});

