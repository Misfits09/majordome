import { test, expect } from "@playwright/test";
import { openNew, openRow } from "./support/resources";

/**
 * The form must send credentials in the shape the API reads; it used to send a flat payload the
 * API silently ignored, so keys and OAuth settings were never saved.
 */
test("the MCP form saves credentials and per-member OAuth mode", async ({ page }) => {
  const bodies: Record<string, unknown>[] = [];
  await page.route(/\/v1\/mcp\/servers$/, async (route) => {
    if (route.request().method() === "POST") {
      bodies.push(route.request().postDataJSON());
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          id: "srv-e2e", name: "E2E Linear", transport: "http", endpoint_or_command: "https://mcp.example/mcp",
          scope: "org", auth_type: "oauth2", status: "connected", tools_count: 0, tools: [],
          oauth_mode: "member", oauth_status: "pending",
        }),
      });
      return;
    }
    await route.fallback();
  });

  await page.goto("/settings/mcp");
  await openNew(page, "mcp");
  await expect(page.getByTestId("mcp-server-modal").getByRole("heading", { name: "Register an organization MCP server" })).toBeVisible();
  await page.getByTestId("mcp-next").click();
  await page.getByPlaceholder("e.g. Stripe Billing MCP").fill("E2E Linear");
  await page.getByPlaceholder("https://api.internal.service/mcp").fill("https://mcp.example/mcp");
  await page.getByTestId("mcp-next").click();
  await page.getByLabel("Authentication Mode").selectOption("oauth2");
  await page.getByTestId("mcp-oauth-member-mode").check();
  const signIn = page.context().waitForEvent("page");
  await page.getByRole("button", { name: /Add & sign in/i }).click();
  await (await signIn).close();

  await expect.poll(() => bodies.length).toBe(1);
  const auth = (bodies[0] as { auth: Record<string, unknown> }).auth;
  expect(auth.auth_type).toBe("oauth2");
  expect(auth.oauth_mode).toBe("member");
  expect(bodies[0]).not.toHaveProperty("auth_config");
});


/**
 * A URL is enough: the form asks the server whether it signs people in, switches to OAuth with
 * nothing to fill in, and saving opens the sign-in in its own tab.
 */
test("a server that signs people in needs only its URL", async ({ page }) => {
  await page.route(/\/v1\/mcp\/servers\/validate$/, (route) =>
    route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        valid: false, status: "needs_sign_in", tools: [], sign_in: "automatic",
        error: "This server signs you in with your account: save it, then sign in.",
      }),
    })
  );
  await page.route(/\/v1\/mcp\/servers$/, async (route) => {
    if (route.request().method() !== "POST") return route.fallback();
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        id: "srv-kb", name: "Knowledge base", transport: "http", endpoint_or_command: "https://kb.example/mcp",
        scope: "user", auth_type: "oauth2", status: "needs_sign_in", tools_count: 0, tools: [], oauth_status: "pending",
      }),
    });
  });

  await page.goto("/settings/mcp");
  await openNew(page, "mcp");
  await page.getByTestId("mcp-next").click();
  await page.getByTestId("mcp-owner").selectOption("me");
  await page.getByPlaceholder("e.g. Stripe Billing MCP").fill("Knowledge base");
  const url = page.getByPlaceholder("https://api.internal.service/mcp");
  await url.fill("https://kb.example/mcp");
  await url.blur();
  await expect(page.getByTestId("mcp-save-label")).toHaveText("Add & sign in");
  await page.getByTestId("mcp-next").click();

  await expect(page.getByLabel("Authentication Mode")).toHaveValue("oauth2");
  await expect(page.getByTestId("mcp-sign-in-summary")).toContainText("Nothing to set up");
  await expect(page.getByLabel("Client ID")).toHaveCount(0);

  const signIn = page.context().waitForEvent("page");
  await page.getByRole("button", { name: /Add & sign in/i }).click();
  const tab = await signIn;
  await expect.poll(() => tab.url()).toContain("/v1/mcp/servers/srv-kb/oauth/authorize");
  await tab.close();
});

test("the outcome of a sign-in is shown when it lands on the settings page", async ({ page }) => {
  await page.goto("/settings/mcp?status=connected&server_id=srv-kb");
  await expect(page.getByText(/Signed in: the server's tools are available/)).toBeVisible();
  await expect(page).toHaveURL(/\/settings\/mcp$/);
});

test("a sign-in whose tools could not be listed says why", async ({ page }) => {
  await page.goto("/settings/mcp?status=no_tools&server_id=srv-kb&error=No%20MCP%20response%20within%2010s");
  await expect(
    page.getByText(/Signed in, but the server's tools could not be listed: No MCP response within 10s/)
  ).toBeVisible();
  await expect(page).toHaveURL(/\/settings\/mcp$/);
});

test("a header provided by the caller stores no value", async ({ page }) => {
  const name = `Caller CRM ${Date.now().toString(36)}`;
  await page.goto("/settings/mcp");
  await openNew(page, "mcp");
  await page.getByTestId("mcp-next").click();
  await page.getByPlaceholder("e.g. Stripe Billing MCP").fill(name);
  await page.getByPlaceholder("https://api.internal.service/mcp").fill("https://203.0.113.9/mcp");
  await page.getByTestId("mcp-next").click();
  await page.getByLabel("Authentication Mode").selectOption("custom_headers");
  await page.getByLabel("Header key").fill("Authorization");
  // A value typed first is dropped with the choice.
  await page.getByLabel("Header value").fill("Bearer typed-by-mistake");
  await page.getByTestId("mcp-header-from-caller").check();
  await expect(page.getByLabel("Header value")).toBeDisabled();
  await page.getByRole("button", { name: "Add Header" }).click();
  await expect(page.getByText("Authorization: provided by the caller")).toBeVisible();

  const answered = page.waitForResponse((res) => res.url().endsWith("/v1/mcp/servers") && res.request().method() === "POST");
  await page.getByTestId("mcp-save-label").click();
  const response = await answered;
  expect(response.request().postData()).not.toContain("typed-by-mistake");
  expect(response.status(), await response.text()).toBe(200);
  const saved = (await response.json()) as { id: string; caller_values: string[] };
  expect(saved.caller_values).toEqual(["Authorization"]);
});

test("sharing a signed-in server disconnects the account unless it is kept", async ({ page }) => {
  const server = {
    id: "srv-mail", name: "Mailbox", transport: "http", endpoint_or_command: "https://mail.example/mcp",
    scope: "user", user_id: "usr_admin", auth_type: "oauth2", status: "connected", oauth_status: "connected",
    tools_count: 0, tools: [],
  };
  let kept: boolean | undefined;
  await page.route(/\/v1\/mcp\/servers$/, async (route) => {
    if (route.request().method() === "POST") {
      kept = route.request().postDataJSON().keep_account;
      return route.fulfill({ json: { ...server, scope: "org" } });
    }
    await route.fulfill({ json: [server] });
  });
  await page.route(/\/v1\/ownership\/preview$/, (route) =>
    route.fulfill({ json: { audience: "Everyone in the organization", allowed: true, reason: "", problems: [] } })
  );

  await page.goto("/settings/mcp");
  await openRow(page, "mcp", "Mailbox");
  await page.getByRole("button", { name: "Edit Mailbox" }).click();
  const keep = page.getByRole("checkbox", { name: /Keep the signed-in account/ });
  await expect(keep).toHaveCount(0);
  await page.getByTestId("mcp-owner").selectOption("org");
  await expect(keep).not.toBeChecked();
  await keep.check();
  await page.getByTestId("mcp-save-label").click();
  await page.getByTestId("confirm-accept").click();

  await expect.poll(() => kept).toBe(true);
});
