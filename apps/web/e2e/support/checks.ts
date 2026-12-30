import AxeBuilder from "@axe-core/playwright";
import { expect, type Page } from "@playwright/test";

/** No serious or critical WCAG 2.1 AA violation on the page as it stands. */
export async function expectAccessible(page: Page): Promise<void> {
  // A button fading from disabled to enabled is measured once it has its colours.
  await page.evaluate(() =>
    Promise.all(
      document
        .getAnimations()
        .filter((animation) => animation.effect?.getComputedTiming().iterations !== Infinity)
        .map((animation) => animation.finished.catch(() => undefined)),
    ),
  );
  const results = await new AxeBuilder({ page }).withTags(["wcag2a", "wcag2aa", "wcag21aa"]).analyze();
  const blocking = results.violations.filter((v) => v.impact === "serious" || v.impact === "critical");
  expect(blocking.map((v) => `${v.id}: ${v.nodes.slice(0, 3).map((n) => n.target.join(" ")).join(" | ")}`)).toEqual([]);
}

/** Light and dark, on a desktop and on a phone. */
export const APPEARANCES = [
  { name: "light desktop", colorScheme: "light", viewport: { width: 1280, height: 800 } },
  { name: "dark desktop", colorScheme: "dark", viewport: { width: 1280, height: 800 } },
  { name: "light phone", colorScheme: "light", viewport: { width: 390, height: 844 } },
  { name: "dark phone", colorScheme: "dark", viewport: { width: 390, height: 844 } },
] as const;
