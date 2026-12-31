import { test, expect, type Page } from "@playwright/test";

type Person = { user_id: string; org_id: string } | null;

/** Who the sign-in check answers, which the test changes between page loads. */
async function signedInAs(page: Page, who: { current: Person }) {
  await page.route("**/api/auth/me", (route) =>
    who.current
      ? route.fulfill({ json: { ...who.current, id: who.current.user_id, email: "someone@example.test", name: who.current.user_id, roles: ["developer"] } })
      : route.fulfill({ status: 401, json: {} }),
  );
  await page.route("**/api/auth/logout", (route) => {
    who.current = null;
    return route.fulfill({ json: {} });
  });
}

const storedKeys = (page: Page) =>
  page.evaluate(() => Object.keys(localStorage).filter((key) => /^majordome(:draft:|_sessions_cache|_last_session|_selected_sandbox)/.test(key)).sort());

async function typeDraft(page: Page, text: string) {
  await page.goto("/chat/draft");
  await expect(page.getByTestId("user-menu-trigger")).toBeVisible();
  await page.getByTestId("instruction-input").fill(text);
  await expect.poll(() => storedKeys(page)).toContain("majordome:draft:draft");
}

test("signing out leaves nothing of one's work in the browser", async ({ page }) => {
  const who = { current: { user_id: "alice", org_id: "org_a" } as Person };
  await signedInAs(page, who);
  await typeDraft(page, "the acquisition of the other company");

  await page.getByTestId("user-menu-trigger").click();
  await page.getByTestId("sign-out").click();
  await expect(page).toHaveURL(/\/login/);
  expect(await storedKeys(page)).toEqual([]);
});

test("signing out leaves nothing of what arrives while the sign-in page loads", async ({ page, context }) => {
  // The page that signs out answers nothing while it leaves: another tab looks at the storage.
  const beside = await context.newPage();
  await beside.route("**/blank", (route) => route.fulfill({ contentType: "text/html", body: "" }));
  await beside.goto("/blank");
  const who = { current: { user_id: "alice", org_id: "org_a" } as Person };
  await signedInAs(page, who);
  let signedOut = () => {};
  const leaving = new Promise<void>((resolve) => (signedOut = resolve));
  await page.route(/\/v1\/sessions(\?|$)/, async (route) => {
    await leaving;
    await route.fulfill({ json: [{ session_id: "s1", title: "The other company", status: "completed" }] });
  });
  await typeDraft(page, "the acquisition of the other company");
  await page.route(/\/login/, async (route) => {
    signedOut();
    await expect.poll(() => storedKeys(beside)).toContain("majordome_sessions_cache_v1");
    await route.continue();
  });

  await page.getByTestId("user-menu-trigger").click();
  await page.getByTestId("sign-out").click();
  await expect(page).toHaveURL(/\/login/);
  expect(await storedKeys(page)).toEqual([]);
});

for (const [case_, next] of [
  ["another person", { user_id: "bob", org_id: "org_a" }],
  ["the same person in another organization", { user_id: "alice", org_id: "org_b" }],
] as const) {
  test(`${case_} does not find the unsent text of a sign-in that just ran out`, async ({ page }) => {
    const who = { current: { user_id: "alice", org_id: "org_a" } as Person };
    await signedInAs(page, who);
    await typeDraft(page, "the acquisition of the other company");
    // Still theirs after a reload.
    await page.reload();
    await expect(page.getByTestId("instruction-input")).toHaveValue("the acquisition of the other company");

    who.current = next;
    await page.reload();
    await expect(page.getByTestId("user-menu-trigger")).toBeVisible();
    await expect(page.getByTestId("instruction-input")).toHaveValue("");
    expect(await storedKeys(page)).not.toContain("majordome:draft:draft");
  });
}
