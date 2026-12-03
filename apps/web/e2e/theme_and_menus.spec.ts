import { test, expect, type Page } from "@playwright/test";
import { asMember } from "./support/access";

const PREFLIGHT_GRAY = "rgb(229, 231, 235)";

/** The computed border colour of the first element carrying `className`. */
async function borderOf(page: Page, className: string): Promise<string> {
  const element = page.locator(`.${className.replace("/", "\\/")}`).first();
  await expect(element).toBeAttached();
  return element.evaluate((node) => getComputedStyle(node).borderTopColor);
}

test.describe("The account menu", () => {
  test.beforeEach(async ({ page }) => {
    await asMember(page);
  });

  test("opens on the avatar, lands on Sign out, and Escape gives focus back", async ({ page }) => {
    await page.goto("/settings");
    const trigger = page.getByTestId("user-menu-trigger");
    await trigger.click();
    await expect(trigger).toHaveAttribute("aria-expanded", "true");
    await expect(page.getByRole("menuitem", { name: "Sign out" })).toBeFocused();

    await page.keyboard.press("Escape");
    await expect(page.getByRole("menu")).toHaveCount(0);
    await expect(trigger).toBeFocused();

    await trigger.click();
    await page.getByRole("heading", { level: 1 }).click();
    await expect(page.getByRole("menu")).toHaveCount(0);
  });

  test("signs out to the login page", async ({ page }) => {
    let loggedOut = false;
    await page.route("**/api/auth/logout", (route) => {
      loggedOut = true;
      return route.fulfill({ status: 200, body: "{}" });
    });
    await page.goto("/settings");
    await page.getByTestId("user-menu-trigger").click();
    await page.getByTestId("sign-out").click();
    await expect(page).toHaveURL(/\/login/);
    expect(loggedOut).toBe(true);
  });
});

test("the composer's agent menu closes on Escape and on a click outside", async ({ page }) => {
  await page.goto("/");
  const picker = page.getByTestId("agent-model-picker");
  await picker.click();
  await expect(picker).toHaveAttribute("aria-expanded", "true");
  await page.keyboard.press("Escape");
  await expect(picker).toHaveAttribute("aria-expanded", "false");

  await picker.click();
  await expect(picker).toHaveAttribute("aria-expanded", "true");
  await page.mouse.click(5, 5);
  await expect(picker).toHaveAttribute("aria-expanded", "false");
});

for (const scheme of ["light", "dark"] as const) {
  test.describe(`Theme colours (${scheme})`, () => {
    test.use({ colorScheme: scheme });

    test("a theme colour with an opacity renders that colour, faded", async ({ page }) => {
      await page.goto("/settings/knowledge");
      const border = await page.evaluate(() => getComputedStyle(document.documentElement).getPropertyValue("--border-rgb").trim());
      const [r, g, b] = border.split(/\s+/);
      // border-border/60 is the most used faded token: Tailwind dropped it, leaving the preflight grey.
      const faded = await borderOf(page, "border-border/60");
      expect(faded).not.toBe(PREFLIGHT_GRAY);
      expect(faded).toBe(`rgba(${r}, ${g}, ${b}, 0.6)`);
    });

    test("a router bot's badge shows its tone, readably", async ({ page }) => {
      const bot = {
        id: "bot_router",
        org_id: "default_org",
        name: "Router bot",
        enabled: true,
        response_mode: "thread",
        respond_in_dms: true,
        listen_channels: [],
        private_reaction: "eyes",
        router: { classifier_agent_id: "default", routes: [] },
        policy: {},
        created_at: 0,
        updated_at: 0,
      };
      await page.route("**/v1/admin/slack/bots", (route) =>
        route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify([bot]) }),
      );
      await page.goto("/settings/slack");
      const card = page.getByTestId("slack-bot-card-bot_router");
      const router = card.getByText("Router (0 routes)").locator("..");
      // Read as the eye sees it: the badge's text over its translucent tint, laid on the card.
      const { text, body, ratio } = await router.evaluate((node) => {
        const channels = (value: string) => (value.match(/[\d.]+/g) ?? []).map(Number);
        const [tr, tg, tb] = channels(getComputedStyle(node).color);
        const [br, bg, bb, alpha = 1] = channels(getComputedStyle(node).backgroundColor);
        const [cr, cg, cb] = channels(getComputedStyle(node.closest("[data-testid^=slack-bot-card]") as Element).backgroundColor);
        const over = (top: number, under: number) => top * alpha + under * (1 - alpha);
        const luminance = (r: number, g: number, b: number) =>
          [r, g, b]
            .map((c) => c / 255)
            .map((c) => (c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4))
            .reduce((sum, c, i) => sum + c * [0.2126, 0.7152, 0.0722][i], 0);
        const a = luminance(tr, tg, tb);
        const b = luminance(over(br, cr), over(bg, cg), over(bb, cb));
        return {
          text: getComputedStyle(node).color,
          body: getComputedStyle(document.body).color,
          ratio: (Math.max(a, b) + 0.05) / (Math.min(a, b) + 0.05),
        };
      });
      // A colour scale the theme had replaced built no class, leaving the badge as plain text.
      expect(text).not.toBe(body);
      // WCAG 2.1 AA for small text. axe skips this badge, so the ratio is computed here.
      expect(ratio).toBeGreaterThanOrEqual(4.5);
    });
  });
}
