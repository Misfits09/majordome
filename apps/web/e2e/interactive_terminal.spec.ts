import { test, expect } from "@playwright/test";
import { openConversation } from "./support/conversation";

// The PTY plumbing (auth, ACL, shell I/O, resize, audit) is covered by tests/security/test_terminal.py
// against the real WebSocket handler. This proves the cockpit's Shell tab speaks that protocol:
// binary keystrokes out, binary output in, JSON control, and the server's refusal shown to the user.
async function openShellTab(page: import("@playwright/test").Page) {
  // The shell belongs to a real session (a draft has no sandbox), so create one first.
  const created = await page.request.post("/v1/sessions", { data: { title: "terminal e2e" } });
  const { session_id: sessionId } = await created.json();
  await openConversation(page, sessionId);
  await page.getByTitle(/Expand Right Panel|Show Panel/i).click();
  await page.getByTestId("terminal-tab-shell").click();
}

async function showShell(page: import("@playwright/test").Page) {
  const expand = page.getByTitle(/Expand Right Panel|Show Panel/i);
  const shell = page.getByTestId("terminal-tab-shell");
  await expect(expand.or(shell).first()).toBeVisible();
  if (await expand.isVisible()) await expand.click();
  await shell.click();
}

test.describe("Interactive terminal (Shell tab)", () => {
  test("types into a shell and shows what comes back", async ({ page }) => {
    const received: string[] = [];
    await page.routeWebSocket(/\/v1\/sessions\/[^/]+\/terminal/, (ws) => {
      ws.send(Buffer.from("majordome$ "));
      ws.onMessage((message) => {
        if (typeof message === "string") return; // resize control frames
        received.push(Buffer.from(message).toString());
        ws.send(message); // a tty echoes what is typed
      });
    });

    await openShellTab(page);

    const terminal = page.getByTestId("interactive-terminal");
    await expect(terminal.locator(".xterm-rows")).toContainText("majordome$", { timeout: 10000 });

    await terminal.locator(".xterm").click();
    await page.keyboard.type("ls -la");
    await expect(terminal.locator(".xterm-rows")).toContainText("ls -la");
    expect(received.join("")).toContain("ls -la");
  });

  test("shows why the server refused the terminal and offers to reconnect", async ({ page }) => {
    await page.routeWebSocket(/\/v1\/sessions\/[^/]+\/terminal/, (ws) => {
      ws.send(
        JSON.stringify({
          type: "error",
          code: "sandbox_not_running",
          detail: "The sandbox is not running. Send a message to start it, then open the terminal.",
        })
      );
      ws.close({ code: 1008 });
    });

    await openShellTab(page);

    const terminal = page.getByTestId("interactive-terminal");
    await expect(terminal.getByText(/The sandbox is not running/)).toBeVisible({ timeout: 10000 });
    await expect(terminal.getByRole("button", { name: "Reconnect" })).toBeVisible();
  });

  test("asks for the same shell again after the page is reloaded", async ({ page }) => {
    const asked: (string | null)[] = [];
    await page.routeWebSocket(/\/v1\/sessions\/[^/]+\/terminal/, (ws) => {
      asked.push(new URL(ws.url()).searchParams.get("terminal_id"));
      ws.send(Buffer.from("majordome$ "));
    });

    await openShellTab(page);
    await expect.poll(() => asked.length).toBe(1);
    await page.reload();
    await showShell(page);

    await expect.poll(() => asked.length).toBe(2);
    expect(asked[0]).toMatch(/^[0-9a-f]{32}$/);
    expect(asked[1]).toBe(asked[0]);
  });

  test("keeps the shell's connection while the panel is hidden or another conversation is open", async ({ page }) => {
    const opened: string[] = [];
    const closed: number[] = [];
    await page.routeWebSocket(/\/v1\/sessions\/[^/]+\/terminal/, (ws) => {
      const number = opened.push(new URL(ws.url()).searchParams.get("terminal_id") ?? "");
      ws.onClose(() => void closed.push(number));
      ws.send(Buffer.from(`shell ${number}$ `));
    });
    const other = await page.request.post("/v1/sessions", { data: { title: "another conversation" } });
    const { session_id: otherId } = await other.json();
    await openShellTab(page);
    const rows = page.getByTestId("interactive-terminal").locator(".xterm-rows");
    await expect(rows).toContainText("shell 1$");

    await page.getByTitle("Collapse Right Panel").click();
    await expect(page.getByTestId("interactive-terminal")).toHaveCount(0);
    // Closing the connection would end what runs in the shell half a minute later.
    await page.waitForTimeout(500);
    expect(closed).toEqual([]);

    await showShell(page);
    await expect(rows).toContainText("shell 2$");
    expect(opened[1]).toBe(opened[0]);
    await expect.poll(() => closed).toEqual([1]);

    await page.locator(`[data-testid="session-row"][data-session-id="${otherId}"]`).click();
    await expect(page).toHaveURL(new RegExp(otherId));
    await page.waitForTimeout(500);
    expect(closed).toEqual([1]);
  });

  test("a duplicated tab opens a shell of its own", async ({ page, context }) => {
    const asked: (string | null)[] = [];
    await context.routeWebSocket(/\/v1\/sessions\/[^/]+\/terminal/, (ws) => {
      asked.push(new URL(ws.url()).searchParams.get("terminal_id"));
      ws.send(Buffer.from("majordome$ "));
    });
    await openShellTab(page);
    await expect.poll(() => asked.length).toBe(1);

    // Like duplicating the tab, opening the page from itself copies its sessionStorage.
    const opened = context.waitForEvent("page");
    await page.evaluate(() => void window.open(window.location.href));
    await showShell(await opened);

    await expect.poll(() => asked.length).toBe(2);
    expect(asked[1]).not.toBe(asked[0]);
  });
});
