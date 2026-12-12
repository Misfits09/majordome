import { test, expect, type Page, type WebSocketRoute } from "@playwright/test";
import { API_URL } from "./support/env";

async function openSession(page: Page): Promise<{ socket: WebSocketRoute; sessionId: string }> {
  let socket: WebSocketRoute | null = null;
  await page.routeWebSocket(/\/v1\/sessions\/[^/]+\/ws/, (ws) => {
    ws.connectToServer();
    socket = ws;
  });
  const created = await page.request.post(`${API_URL}/v1/sessions`, { data: { title: "Thinking" } });
  const sessionId = (await created.json()).session_id as string;
  await page.request.post(`${API_URL}/v1/dev/sessions/${sessionId}/transcript`, {
    data: { messages: [{ role: "user", content: "Look into it" }] },
  });
  await page.goto(`/chat/${sessionId}`);
  await expect(page.getByTestId("flight-log-stream")).toContainText("Look into it");
  await expect.poll(() => socket !== null, { message: "the session socket opens" }).toBe(true);
  if (!socket) throw new Error("no session socket");
  return { socket, sessionId };
}

/** The cockpit ignores frames while its first snapshot is applied: re-send until it shows. */
async function pushUntil(socket: WebSocketRoute, frame: object, shown: () => Promise<boolean>): Promise<void> {
  await expect
    .poll(
      async () => {
        const done = await shown();
        if (!done) socket.send(JSON.stringify(frame));
        return done;
      },
      { timeout: 15000, intervals: [200, 300, 500] },
    )
    .toBe(true);
}

test("a thought still being written looks different from a finished one", async ({ page }) => {
  const { socket, sessionId } = await openSession(page);
  const live = page.locator('[data-testid="activity-step"][aria-expanded="true"]').locator("xpath=ancestor::li[@data-live='true']");

  await pushUntil(
    socket,
    { event_type: "reasoning_token", session_id: sessionId, payload: { delta: "Checking the retry path. " } },
    async () => (await live.count()) > 0,
  );
  // Live: marked, titled "Thinking…", open on its text without a click.
  await expect(live).toContainText("Thinking…");
  await expect(live).toContainText("Checking the retry path.");
  // A butler-flavoured filler line sits above the step message at the bottom loader (not in the
  // group header), with Rocky's loader; both are hidden from assistive tech.
  const indicator = page.getByTestId("processing-indicator");
  const quip = indicator.getByTestId("loading-quip");
  await expect(quip).toBeVisible();
  await expect(quip).toHaveAttribute("aria-hidden", "true");
  await expect(indicator.getByTestId("majordome-loader")).toBeVisible();
  await expect(page.getByTestId("action-group-toggle").getByTestId("loading-quip")).toHaveCount(0);
  const [quipBox, statusBox] = await Promise.all([
    quip.boundingBox(),
    indicator.locator("span.truncate").boundingBox(),
  ]);
  expect(quipBox!.y).toBeLessThan(statusBox!.y);

  // Rocky acts out the step in progress: thinking while the model reasons, searching once a
  // search starts, and back to thinking when the next thought streams in.
  const rocky = indicator.getByTestId("majordome-loader");
  await expect(rocky).toHaveAttribute("data-pose", "thinking");
  socket.send(JSON.stringify({
    event_type: "tool_started",
    session_id: sessionId,
    payload: { id: "call_search", name: "grep_search", arguments: { query: "retry" } },
  }));
  await expect(rocky).toHaveAttribute("data-pose", "searching");
  socket.send(JSON.stringify({
    event_type: "tool_completed",
    session_id: sessionId,
    payload: { id: "call_search", name: "grep_search", result: "retry.py:3", status: "success" },
  }));
  socket.send(JSON.stringify({ event_type: "reasoning_token", session_id: sessionId, payload: { delta: "Found it. " } }));
  await expect(rocky).toHaveAttribute("data-pose", "thinking");

  socket.send(JSON.stringify({ event_type: "status_changed", session_id: sessionId, payload: { status: "completed", final: true } }));

  // Finished: the same thought is a plain "Thought" row in a collapsed group.
  await expect(page.locator("[data-live='true']")).toHaveCount(0);
  await expect(page.getByTestId("loading-quip")).toHaveCount(0);
  await page.getByTestId("action-group-toggle").click();
  await expect(page.getByTestId("activity-step").filter({ hasText: "Checking the retry path." })).toContainText("Thought");
  await expect(page.getByTestId("activity-step").filter({ hasText: "Thinking…" })).toHaveCount(0);
});

test("Rocky keeps one size from pose to pose, and does not flash between two quick steps", async ({ page }) => {
  // Without motion a pose is a still picture, so what is measured is the drawing's frame.
  await page.emulateMedia({ reducedMotion: "reduce" });
  const { socket, sessionId } = await openSession(page);
  const send = (event_type: string, payload: object) => socket.send(JSON.stringify({ event_type, session_id: sessionId, payload }));
  const rocky = page.getByTestId("processing-indicator").getByTestId("majordome-loader");
  const body = () =>
    rocky.evaluate((loader) => {
      const [box, frame] = [loader.querySelector(".mj-body")!.getBoundingClientRect(), loader.getBoundingClientRect()];
      // Not the width: an arm held out, with or without the tray, belongs to the pose.
      return [box.x - frame.x, box.y - frame.y, box.height].map((value) => Math.round(value));
    });

  await pushUntil(socket, { event_type: "status_changed", session_id: sessionId, payload: { status: "running" } }, () => rocky.isVisible());
  await expect(rocky).toHaveAttribute("data-pose", "loading");
  const resting = await body();

  await rocky.evaluate((loader) => {
    const poses: string[] = [];
    (window as unknown as { poses: string[] }).poses = poses;
    new MutationObserver(() => poses.push(loader.getAttribute("data-pose")!)).observe(loader, { attributeFilter: ["data-pose"] });
  });
  for (const id of ["a", "b", "c"]) {
    send("tool_started", { id, name: "bash_exec", arguments: { command: "make test" } });
    await page.waitForTimeout(400);
    send("tool_completed", { id, name: "bash_exec", result: "ok", status: "success" });
    await page.waitForTimeout(200);
  }
  expect(await page.evaluate(() => (window as unknown as { poses: string[] }).poses)).toEqual(["working"]);
  expect(await body()).toEqual(resting);
  // Nothing more to do for a while: back to the loading show.
  await expect(rocky).toHaveAttribute("data-pose", "loading");
});

test("the sparks fall from Rocky's nozzle, and go out while he is in the air", async ({ page }) => {
  const { socket, sessionId } = await openSession(page);
  const rocky = page.getByTestId("processing-indicator").getByTestId("majordome-loader");
  await pushUntil(socket, { event_type: "status_changed", session_id: sessionId, payload: { status: "running" } }, () => rocky.isVisible());
  await expect(rocky).toHaveAttribute("data-pose", "loading");
  const at = (ms: number) =>
    rocky.evaluate((loader, time) => {
      for (const animation of loader.getAnimations({ subtree: true })) {
        animation.pause();
        animation.currentTime = time;
      }
      const [flame, spark] = [".mj-flame", ".mj-exhaust circle"].map((part) => loader.querySelector(part)!.getBoundingClientRect());
      return {
        aside: Math.abs(spark.x + spark.width / 2 - flame.x - flame.width / 2),
        below: spark.y + spark.height / 2 - flame.y,
        lit: Number(getComputedStyle(loader.querySelector(".mj-exhaust")!).opacity),
      };
    }, ms);

  const resting = await at(0);
  expect(resting.lit).toBe(1);
  expect(resting.aside).toBeLessThan(1);
  expect(resting.below).toBeGreaterThan(0);
  expect(resting.below).toBeLessThan(4);
  // The top of the backflip.
  expect((await at(4700)).lit).toBe(0);
});

test("command output in the agent terminal starts every line at the left edge", async ({ page }) => {
  const { socket, sessionId } = await openSession(page);
  await page.getByTitle(/Expand Right Panel|Show Panel/i).click();
  const frame = {
    event_type: "log_chunk",
    session_id: sessionId,
    payload: { text: "first line of output\nsecond line of output\n 3 files changed\n" },
  };
  const rows = page.locator(".xterm-rows");
  await expect
    .poll(
      async () => {
        const shown = (await rows.allInnerTexts()).join("").includes("second line of output");
        if (!shown) socket.send(JSON.stringify(frame));
        return shown;
      },
      { timeout: 15000, intervals: [200, 300, 500] },
    )
    .toBe(true);

  const lines = await rows.first().evaluate((el) => Array.from(el.children).map((row) => row.textContent ?? ""));
  const second = lines.find((line) => line.includes("second line of output"))!;
  // A bare "\n" without a carriage return would indent each line by the length of the one above.
  expect(second.search(/\S/)).toBe(0);
});
