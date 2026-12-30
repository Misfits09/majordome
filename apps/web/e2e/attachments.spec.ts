import { createHash } from "node:crypto";
import { test, expect, type Page } from "@playwright/test";
import { API_URL } from "./support/env";
import { expectAccessibleInBothThemes, PHONE } from "./support/accessibility";

/**
 * Attachment upload flow.
 *
 * A screenshot pasted or picked in the composer must become a visible chip with a
 * thumbnail, and a rejected file must fail visibly rather than disappear. The model
 * round-trip is asserted by the backend integration suite; this spec owns the cockpit.
 */

const PNG_BYTES = Buffer.from(
  "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4" +
    "890000000a49444154789c6360000002000100ffff03000006000557bfabd400" +
    "00000049454e44ae426082",
  "hex"
);

async function createSession(request: Page["request"], title: string): Promise<string> {
  const res = await request.post(`${API_URL}/v1/sessions`, {
    data: { title, initial_prompt: `${title} bootstrap turn` },
  });
  expect(res.ok()).toBeTruthy();
  const data = await res.json();
  return data.session_id as string;
}

async function openLoadedSession(page: Page, sessionId: string, prompt: string): Promise<void> {
  await page.goto(`/chat/${sessionId}`);
  await expect(page).toHaveURL(`/chat/${sessionId}`);
  // Waiting for the rehydrated transcript is the deterministic proof that the session
  // record (not just the URL) has loaded into the store before we upload against it.
  await expect(page.getByTestId("user-message").filter({ hasText: prompt })).toBeVisible({
    timeout: 15000,
  });
}

test.describe("Attachment upload", () => {
  test.describe.configure({ mode: "serial" });

  test("stages an image with a thumbnail and removes it", async ({ page, request }) => {
    const sessionId = await createSession(request, "Attachment Upload Mission");
    await openLoadedSession(page, sessionId, "bootstrap turn");

    await page.getByTestId("attachment-input").setInputFiles({
      name: "screenshot.png",
      mimeType: "image/png",
      buffer: PNG_BYTES,
    });

    const chip = page.getByTestId("attachment-chip").filter({ hasText: "screenshot.png" });
    await expect(chip).toBeVisible();
    await expect(chip).toHaveAttribute("data-status", "ready");
    // An image preview renders as a data URL thumbnail.
    await expect(chip.locator("img")).toBeVisible();

    // Removing the chip clears it from the staging tray.
    await chip.getByTestId("attachment-remove").click();
    await expect(page.getByTestId("attachment-chip")).toHaveCount(0);
  });

  for (const reads of [false, true]) {
    test(`an image attached for a model that ${reads ? "reads" : "cannot read"} images ${reads ? "is not warned about" : "is warned about"}`, async ({
      page,
      request,
    }) => {
      // Whatever model the turn runs on, the listing says whether it reads images.
      await page.route(/\/v1\/models(\?.*)?$/, async (route) => {
        const response = await route.fetch();
        const body = (await response.json()) as { models: Record<string, unknown>[] };
        await route.fulfill({ response, json: { ...body, models: body.models.map((m) => ({ ...m, accepts_images: reads })) } });
      });
      const sessionId = await createSession(request, `Image warning ${reads}`);
      await openLoadedSession(page, sessionId, "bootstrap turn");
      const warning = page.getByTestId("attachment-image-warning");

      await page.getByTestId("attachment-input").setInputFiles({ name: "server.log", mimeType: "text/plain", buffer: Buffer.from("ERROR boom") });
      await expect(page.getByTestId("attachment-chip").filter({ hasText: "server.log" })).toHaveAttribute("data-status", "ready");
      await expect(warning).toHaveCount(0);

      await page.getByTestId("attachment-input").setInputFiles({ name: "screenshot.png", mimeType: "image/png", buffer: PNG_BYTES });
      await expect(page.getByTestId("attachment-chip").filter({ hasText: "screenshot.png" })).toHaveAttribute("data-status", "ready");
      if (reads) {
        await expect(warning).toHaveCount(0);
      } else {
        await expect(warning).toContainText("cannot read images");
        await page.getByTestId("attachment-chip").filter({ hasText: "screenshot.png" }).getByTestId("attachment-remove").click();
        await expect(warning).toHaveCount(0);
      }
    });
  }

  test("carries a staged log attachment into the dispatched turn", async ({ page, request }) => {
    const sessionId = await createSession(request, "Attachment Dispatch Mission");
    await openLoadedSession(page, sessionId, "bootstrap turn");

    await page.getByTestId("attachment-input").setInputFiles({
      name: "server.log",
      mimeType: "text/plain",
      buffer: Buffer.from("ERROR boom\nTraceback line\n", "utf-8"),
    });

    const chip = page.getByTestId("attachment-chip").filter({ hasText: "server.log" });
    await expect(chip).toHaveAttribute("data-status", "ready");

    const input = page.getByTestId("instruction-input");
    await input.fill("what failed in this log?");
    await page.getByTestId("ignite-button").click();

    // The optimistic user bubble shows the attachment it carried, proving the composer
    // associated the upload with *this* turn rather than dropping it.
    const ownMessage = page.getByTestId("user-message").filter({ hasText: "what failed in this log?" });
    await expect(ownMessage).toBeVisible();
    await expect(
      ownMessage.getByTestId("user-attachments").filter({ hasText: "server.log" })
    ).toBeVisible();
  });

  // The web server passes uploads to the API: it must not cap or buffer them on the way.
  test("uploads a file larger than 10 MB whole", async ({ page, request }) => {
    const sessionId = await createSession(request, "Large Attachment Mission");
    await openLoadedSession(page, sessionId, "bootstrap turn");
    const size = 12 * 1024 * 1024;

    await page.getByTestId("attachment-input").setInputFiles({
      name: "large.log",
      mimeType: "text/plain",
      buffer: Buffer.alloc(size, "a large log line\n"),
    });

    const chip = page.getByTestId("attachment-chip").filter({ hasText: "large.log" });
    await expect(chip).toHaveAttribute("data-status", "ready", { timeout: 45_000 });
    const listed = await (await request.get(`${API_URL}/v1/sessions/${sessionId}/attachments`)).json();
    expect(listed.attachments.map((a: { size: number }) => a.size)).toEqual([size]);
  });

  test("passes on an upload that asks whether to go on, as curl does", async ({ request }) => {
    const sessionId = await createSession(request, "Script Attachment Mission");

    const answer = await request.post(`/v1/sessions/${sessionId}/attachments`, {
      headers: { Expect: "100-continue" },
      multipart: { file: { name: "from-a-script.log", mimeType: "text/plain", buffer: Buffer.from("line\n") } },
    });

    expect(answer.status(), await answer.text()).toBeLessThan(300);
    const listed = await (await request.get(`${API_URL}/v1/sessions/${sessionId}/attachments`)).json();
    expect(listed.attachments.map((a: { name: string }) => a.name)).toEqual(["from-a-script.log"]);
  });

  test("a PDF attached to a first message is in the sandbox when the agent reads it", async ({ page }) => {
    const pdf = Buffer.from(`%PDF-1.4\nthe-specification-${Date.now()}\n`);
    const path = `/workspace/.attachments/${createHash("sha256").update(pdf).digest("hex")}/spec.pdf`;
    await page.goto("/");
    await page.getByTestId("attachment-input").setInputFiles({ name: "spec.pdf", mimeType: "application/pdf", buffer: pdf });
    await page.getByTestId("instruction-input").fill(`read it [stub:call file_read {"path": "${path}"}]`);
    await page.getByTestId("ignite-button").click();

    await expect(page).toHaveURL(/\/chat\/session_/);
    await page.getByTestId("action-group-toggle").first().click();
    await page.getByTestId("activity-step").filter({ hasText: "spec.pdf" }).click();
    // The marker is only in the file: seeing it in the step means the tool read the file.
    await expect(page.getByText(pdf.toString().split("\n")[1]).first()).toBeVisible();
  });

  test("shows a visible failure for a rejected file type", async ({ page, request }) => {
    const sessionId = await createSession(request, "Attachment Rejection Mission");
    await openLoadedSession(page, sessionId, "bootstrap turn");

    await page.getByTestId("attachment-input").setInputFiles({
      name: "payload.exe",
      mimeType: "application/x-msdownload",
      buffer: Buffer.from("MZ", "utf-8"),
    });

    const failedChip = page.getByTestId("attachment-chip").filter({ hasText: "payload.exe" });
    await expect(failedChip).toHaveAttribute("data-status", "error");
  });

  test("attaches a file in a new chat and sends it with the first message", async ({ page }) => {
    await page.goto("/");
    await expect(page.getByTestId("instruction-input")).toBeVisible();

    await page.getByTestId("attachment-input").setInputFiles({
      name: "first.log",
      mimeType: "text/plain",
      buffer: Buffer.from("ERROR first\n", "utf-8"),
    });
    // Before the first message there is no session to upload to: the file waits in the tray.
    const chip = page.getByTestId("attachment-chip").filter({ hasText: "first.log" });
    await expect(chip).toHaveAttribute("data-status", "staged");
    await expect(page.getByText(/before attaching files/)).toHaveCount(0);

    const turn = page.waitForRequest((r) => /\/v1\/sessions\/[^/]+\/turns$/.test(r.url()) && r.method() === "POST");
    await page.getByTestId("instruction-input").fill("what failed in this first log?");
    await page.getByTestId("ignite-button").click();

    const body = (await turn).postDataJSON();
    expect(body.attachment_ids).toHaveLength(1);
    await expect(page).toHaveURL(/\/chat\/session_/);
    await expect(
      page.getByTestId("user-message").filter({ hasText: "what failed in this first log?" })
    ).toHaveCount(1);
  });

  test("keeps the files of a new chat when the first send is rejected", async ({ page }) => {
    await page.goto("/");
    await page.getByTestId("attachment-input").setInputFiles({
      name: "payload.exe",
      mimeType: "application/x-msdownload",
      buffer: Buffer.from("MZ", "utf-8"),
    });
    await page.getByTestId("instruction-input").fill("run this");
    await page.getByTestId("ignite-button").click();

    await expect(page.getByText(/Could not send with attachments/)).toBeVisible();
    await expect(page.getByTestId("attachment-chip").filter({ hasText: "payload.exe" })).toBeVisible();
    await expect(page).not.toHaveURL(/\/chat\/session_/);
  });

  test("a first message with files whose answer was lost keeps its conversation, whatever fails next", async ({ page }) => {
    const deleted: string[] = [];
    page.on("request", (r) => {
      if (r.method() === "DELETE" && /\/v1\/sessions\/[^/]+$/.test(r.url())) deleted.push(r.url());
    });
    // The server takes the message, the page never hears so, and its second request is refused.
    let asked = 0;
    let sessionId = "";
    await page.route(/\/v1\/sessions\/[^/]+\/turns$/, async (route) => {
      asked += 1;
      sessionId = route.request().url().split("/").at(-2) ?? "";
      if (asked > 1) return route.fulfill({ status: 429, json: { detail: "Rate limit exceeded" } });
      expect((await route.fetch()).ok()).toBe(true);
      await route.abort();
    });
    await page.goto("/chat/draft");
    await page.getByTestId("attachment-input").setInputFiles({
      name: "kept.log",
      mimeType: "text/plain",
      buffer: Buffer.from("ERROR kept\n", "utf-8"),
    });
    await page.getByTestId("instruction-input").fill("read the kept log");
    await page.getByTestId("ignite-button").click();
    await expect(page.getByText(/Could not send with attachments/)).toContainText("Rate limit exceeded");
    expect(asked).toBe(2);

    // Sent again, its file does not even reach the server.
    await page.route(/\/v1\/sessions\/[^/]+\/attachments/, (route) => route.fulfill({ status: 500, json: { detail: "Storage is away" } }));
    await page.getByTestId("ignite-button").click();
    await expect(page.getByText(/Could not send with attachments/)).toContainText("Storage is away");

    expect(deleted).toEqual([]);
    const kept = await page.request.get(`${API_URL}/v1/sessions/${sessionId}`);
    expect((await kept.json()).conversation_history[0].content).toBe("read the kept log");
  });

  test("a sent file is still named and opened after a reload, and in a fork", async ({ page, request }) => {
    const sessionId = await createSession(request, "Files that stay");
    await openLoadedSession(page, sessionId, "bootstrap turn");
    await page.getByTestId("attachment-input").setInputFiles({ name: "init.sql", mimeType: "text/plain", buffer: Buffer.from("select 1;") });
    await expect(page.getByTestId("attachment-chip").filter({ hasText: "init.sql" })).toHaveAttribute("data-status", "ready");
    await page.getByTestId("instruction-input").fill("read this file");
    await page.getByTestId("ignite-button").click();
    await expect(page.getByTestId("flight-log-stream")).toContainText("read this file");
    await expect(page.getByTestId("fork-from-here").last()).toBeVisible();

    const opens = async () => {
      const download = page.waitForEvent("download");
      await page.getByRole("button", { name: "Download init.sql" }).click();
      const saved = await download;
      expect(saved.suggestedFilename()).toBe("init.sql");
      const content = await (await saved.createReadStream()).toArray();
      expect(Buffer.concat(content).toString()).toBe("select 1;");
    };
    await opens();
    await page.reload();
    await opens();

    await page.getByTestId("fork-from-here").last().click();
    await expect(page).not.toHaveURL(new RegExp(sessionId));
    await expect(page.getByTestId("user-message").filter({ hasText: "read this file" })).toBeVisible();
    await opens();

    await page.setViewportSize(PHONE);
    await expect(page.getByRole("button", { name: "Download init.sql" })).toBeVisible();
    await expectAccessibleInBothThemes(page);
  });
});
