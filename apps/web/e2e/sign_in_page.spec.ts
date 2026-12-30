import { expect, test } from "@playwright/test";

// This web app runs with the switch that spares the suite the sign-in page.
test("the test switch does not skip the sign-in page of a deployed address", async ({ request }) => {
  const opened = (host: string) => request.get("/settings", { headers: { "x-forwarded-host": host }, maxRedirects: 0 });

  const deployed = await opened("agents.example.com");
  expect(deployed.status()).toBe(307);
  expect(deployed.headers()["location"]).toContain("/login?return_to=%2Fsettings");

  expect((await opened("localhost")).headers()["location"] ?? "").not.toContain("/login");
});
