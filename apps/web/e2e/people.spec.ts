import { test, expect, type Browser, type Page } from "@playwright/test";
import { expectAccessible, PHONE } from "./support/accessibility";
import { API_URL } from "./support/env";

// People, invitations and removals are kept in PostgreSQL only: this runs in the job that has one.
test.skip(!process.env.E2E_DATABASE_URL, "needs E2E_DATABASE_URL");

const PASSWORD = "an invented passphrase 71";

/** A browser of somebody else. The suite's API signs anonymous visitors in as a developer; here
 * they are nobody until they hold a session. */
async function anotherBrowser(browser: Browser, scheme: "light" | "dark"): Promise<Page> {
  const context = await browser.newContext({ colorScheme: scheme, viewport: PHONE });
  const page = await context.newPage();
  await page.route("**/api/auth/me", async (route) => {
    const signedIn = (await context.cookies()).some((cookie) => cookie.name === "majordome_session");
    await (signedIn ? route.continue() : route.fulfill({ status: 401, json: { detail: "Not signed in" } }));
  });
  return page;
}

for (const scheme of ["light", "dark"] as const) {
  test.describe(scheme, () => {
    test.use({ colorScheme: scheme });

    test("an invited person makes their account, is removed, and what they made is handed over", async ({ page, browser }) => {
      const email = `noa-${scheme}-${Date.now()}@partner.test`;
      const colleague = `ada-${scheme}-${Date.now()}@partner.test`;
      const created = await page.request.post("/v1/admin/users", { data: { email: colleague, name: "Ada", role: "member" } });
      expect(created.status()).toBe(200);
      await page.goto("/settings/members");
      await page.getByTestId("invite-email").fill(email);
      await page.getByTestId("invite-create").click();
      const link = (await page.getByTestId("invite-link").locator("span").first().textContent()) ?? "";

      const theirs = await anotherBrowser(browser, scheme);
      await theirs.goto(link);
      await expect(theirs.getByText(email)).toBeVisible();
      await expectAccessible(theirs);
      await theirs.getByLabel("Your name").fill("Noa Partner");
      await theirs.getByLabel("Password").fill(`${email} 1`);
      await theirs.getByRole("button", { name: "Create my account and join" }).click();
      await expect(theirs.getByTestId("invite-sign-up").getByRole("alert")).toContainText("must not contain your e-mail");
      await theirs.getByLabel("Password").fill(PASSWORD);
      await theirs.getByRole("button", { name: "Create my account and join" }).click();
      await expect(theirs).toHaveURL(/\/chat\//);
      await theirs.goto("/settings/user/profile");
      await theirs.reload();
      await expect(theirs.getByText(email)).toBeVisible();
      const [cookie] = (await theirs.context().cookies()).filter((c) => c.name === "majordome_session");
      const asThem = { headers: { Cookie: `${cookie.name}=${cookie.value}` } };
      const made = await theirs.request.post(`${API_URL}/v1/sessions`, { ...asThem, data: { title: "Noa's migration" } });
      expect(made.status()).toBe(200);

      await page.reload();
      await page.getByRole("button", { name: `Remove ${email}` }).click();
      await expect(page.getByTestId("confirm-dialog")).toContainText("stop working at once");
      await expectAccessible(page);
      await page.getByTestId("confirm-accept").click();
      await expect(page.getByTestId("role-change-notice")).toContainText(`${email} was removed`);
      await expect(page.getByTestId("former-members")).toContainText(email);

      expect((await theirs.request.get(`${API_URL}/v1/sessions`, asThem)).status()).toBe(401);
      await theirs.goto("/login");
      await theirs.getByLabel("E-mail").fill(email);
      await theirs.getByLabel("Password").fill(PASSWORD);
      await theirs.getByTestId("local-login").getByRole("button", { name: "Sign in" }).click();
      await expect(theirs.getByRole("alert").filter({ hasText: "access to this organization was ended" })).toBeVisible();

      await page.reload();
      await page.setViewportSize(PHONE);
      const row = page.getByTestId("former-members").getByRole("listitem").filter({ hasText: email });
      await expect(row).toContainText("1 session");
      await row.getByRole("button", { name: `What ${email} left` }).click();
      const left = page.getByTestId("left-objects");
      await expect(left.getByRole("link", { name: "Noa's migration" })).toBeVisible();
      await expectAccessible(page);
      await left.getByLabel("Give all of it to").selectOption(colleague);
      await left.getByRole("button", { name: "Transfer" }).click();
      await expect(left).toBeHidden();
      await page.reload();
      await expect(row).toContainText("Nothing left");
      await theirs.context().close();
    });

    test("signing out everywhere ends the other browser too", async ({ page, browser }) => {
      const email = `kim-${scheme}-${Date.now()}@partner.test`;
      const invited = await page.request.post("/v1/admin/invites", { data: { email, role: "member" } });
      const laptop = await anotherBrowser(browser, scheme);
      await laptop.goto(`/invite?token=${encodeURIComponent((await invited.json()).token)}`);
      await laptop.getByLabel("Your name").fill("Kim");
      await laptop.getByLabel("Password").fill(PASSWORD);
      await laptop.getByRole("button", { name: "Create my account and join" }).click();
      await expect(laptop).toHaveURL(/\/chat\//);

      const phone = await anotherBrowser(browser, scheme);
      await phone.goto("/login?return_to=%2Fsettings%2Fuser%2Fprofile");
      await phone.getByLabel("E-mail").fill(email);
      await phone.getByLabel("Password").fill(PASSWORD);
      await phone.getByTestId("local-login").getByRole("button", { name: "Sign in" }).click();
      await expect(phone.getByTestId("sign-out-everywhere")).toBeVisible();
      await expectAccessible(phone);
      await phone.getByTestId("sign-out-everywhere").getByRole("button").click();
      await phone.getByTestId("confirm-accept").click();
      await expect(phone).toHaveURL(/\/login/);

      await laptop.goto("/settings/user/profile");
      await expect(laptop).toHaveURL(/\/login\?return_to=%2Fsettings%2Fuser%2Fprofile/);
      await Promise.all([laptop.context().close(), phone.context().close()]);
    });
  });
}

test("an administrator resets a forgotten password, which the member changes at sign-in", async ({ page, browser }) => {
  const email = `forgetful-${Date.now()}@partner.test`;
  const created = await page.request.post("/v1/admin/users", { data: { email, name: "Fay", role: "member" } });
  expect(created.status()).toBe(200);
  await page.goto("/settings/members");
  await page.getByRole("button", { name: `Reset the password of ${email}` }).click();
  await page.getByTestId("confirm-accept").click();
  const shown = page.getByTestId("temporary-password");
  const temporary = (await shown.getByTestId("temporary-password-value").textContent()) ?? "";
  expect(temporary.length).toBeGreaterThan(8);
  await expectAccessible(page);
  await page.reload();
  await expect(page.getByTestId("temporary-password")).toHaveCount(0);

  const theirs = await anotherBrowser(browser, "light");
  await theirs.goto("/login");
  await theirs.getByLabel("E-mail").fill(email);
  await theirs.getByLabel("Password").fill(temporary);
  await theirs.getByTestId("local-login").getByRole("button", { name: "Sign in" }).click();
  await expect(theirs).toHaveURL(/change_password=1/);
});
