import { test, expect, type Page } from "@playwright/test";
import { expectAccessible, PHONE } from "./support/accessibility";
import { WEB_URL } from "./support/env";

// The backend contract (hashing, lock-out, audit) is covered by tests/security/test_local_accounts.py;
// this proves the login form is wired to it. Password accounts need PostgreSQL, which the e2e
// stack does not run, so the two endpoints are stubbed at the network layer.
test.describe("Password sign-in form", () => {
  test("shows the form when enabled, reports a refusal, and honours a forced password change", async ({ page }) => {
    await page.route("**/api/auth/configured-providers", (route) =>
      route.fulfill({
        json: { google: false, github: false, oidc: false, devLogin: false, local: true },
      })
    );
    let attempts = 0;
    await page.route("**/api/auth/local/login", (route) => {
      attempts += 1;
      if (attempts === 1) {
        return route.fulfill({ status: 401, json: { detail: "Incorrect e-mail or password." } });
      }
      return route.fulfill({ json: { status: "authenticated", must_change_password: true } });
    });

    await page.goto("/login");
    const form = page.getByTestId("local-login");
    await expect(form).toBeVisible();

    await form.getByLabel("E-mail").fill("alice@acme.test");
    await form.getByLabel("Password").fill("not the right one");
    await form.getByRole("button", { name: "Sign in" }).click();
    await expect(page.getByText("Incorrect e-mail or password.")).toBeVisible();

    await form.getByLabel("Password").fill("a temporary password");
    await form.getByRole("button", { name: "Sign in" }).click();
    await expect(page).toHaveURL(/\/settings\/user\/profile\?change_password=1&return_to=%2F/);
    await expect(page.getByTestId("change-password")).toBeVisible();
    await expect(page.getByText("An administrator issued you a temporary password")).toBeVisible();
  });

  test("hides the form when password sign-in is not enabled", async ({ page }) => {
    await page.route("**/api/auth/configured-providers", (route) =>
      route.fulfill({
        json: { google: false, github: false, oidc: false, devLogin: true, local: false },
      })
    );
    await page.goto("/login");
    await expect(page.getByTestId("local-login")).toHaveCount(0);
  });
});

const PROVIDERS = { google: false, github: false, oidc: false, devLogin: true, local: true };

test.describe("Sign-in page", () => {
  // Both forms fit: on a lower screen the page still scrolls to the button as it is pressed.
  test.use({ viewport: { width: 1280, height: 1000 } });

  const withProviders = (page: Page) =>
    page.route("**/api/auth/configured-providers", (route) => route.fulfill({ json: PROVIDERS }));

  const signIn = async (page: Page, returnTo: string, form: "local-login" | "dev-login") => {
    await page.goto(`/login?return_to=${encodeURIComponent(returnTo)}`);
    const fields = page.getByTestId(form);
    if (form === "local-login") {
      await fields.getByLabel("E-mail").fill("alice@acme.test");
      await fields.getByLabel("Password").fill("an invented passphrase");
    }
    await fields.getByRole("button", { name: "Sign in" }).click();
  };

  test("leads back to the page that asked for it, never to another site", async ({ page }) => {
    await withProviders(page);
    await page.route("**/api/auth/local/login", (route) => route.fulfill({ json: { must_change_password: false } }));
    await page.route("**/api/auth/dev-login", (route) => route.fulfill({ json: { status: "authenticated" } }));
    await page.route("**://evil.example/**", (route) => route.fulfill({ body: "elsewhere" }));
    for (const form of ["local-login", "dev-login"] as const) {
      await signIn(page, "/settings/members?owner=me", form);
      await expect(page).toHaveURL(`${WEB_URL}/settings/members?owner=me`);
      await page.reload();
      await expect(page.getByRole("heading", { name: "Members & teams" })).toBeVisible();
      const hostile = ["//evil.example/x", "/\\evil.example/x", "https://evil.example/x", "/\t/evil.example/x"];
      hostile.push("/..//evil.example/x", "/.//evil.example/x", "/%2e%2e//evil.example/x", "/a/..//evil.example/x");
      for (const elsewhere of hostile) {
        await signIn(page, elsewhere, form);
        await page.waitForURL((url) => url.pathname !== "/login");
        expect(new URL(page.url()).origin, elsewhere).toBe(WEB_URL);
      }
    }
  });

  test("a temporary password is replaced before anything else, then the page opens", async ({ page }) => {
    let temporary = true;
    await withProviders(page);
    await page.route("**/api/auth/me", async (route) => {
      const answer = await route.fetch();
      await route.fulfill({ json: { ...(await answer.json()), must_change_password: temporary } });
    });
    await page.route("**/api/auth/local/password", (route) => {
      temporary = false;
      return route.fulfill({ json: { status: "changed" } });
    });
    await page.goto("/settings/members");
    await expect(page.getByText("An administrator issued you a temporary password")).toBeVisible();
    await page.getByLabel("Current password").fill("temporary invented");
    await page.getByLabel("New password").fill("an invented passphrase");
    await page.getByRole("button", { name: "Change password" }).click();
    await expect(page).toHaveURL(`${WEB_URL}/settings/members`);
    await page.reload();
    await expect(page).toHaveURL(`${WEB_URL}/settings/members`);
    // The page may still be asking who is signed in.
    await page.unrouteAll({ behavior: "ignoreErrors" });
  });

  for (const scheme of ["light", "dark"] as const) {
    test.describe(scheme, () => {
      test.use({ colorScheme: scheme, viewport: PHONE });

      test("says that the server does not answer and tries again", async ({ page }) => {
        await page.route("**/api/auth/configured-providers", (route) => route.fulfill({ status: 503, body: "" }));
        await page.goto("/login");
        await expect(page.getByTestId("providers-unavailable")).toContainText("The server does not answer");
        await expect(page.getByTestId("dev-login")).toHaveCount(0);
        await expectAccessible(page);

        await withProviders(page);
        await page.getByRole("button", { name: "Try again" }).click();
        await expect(page.getByTestId("local-login")).toBeVisible();

        await page.goto("/login?error=AccessEnded");
        await expect(page.getByText("Your access to this organization was ended")).toBeVisible();
        await expect(page.getByTestId("local-login")).toBeVisible();
        await expectAccessible(page);
      });
    });
  }
});
