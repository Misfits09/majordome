import { test, expect, type APIRequestContext, type Page } from "@playwright/test";
import { openConversation } from "./support/conversation";
import { API_URL } from "./support/env";

/** Editing a message, regenerating an answer and rewinding, against the real API: what the person
 * sees, and what the conversation then holds. */

interface Message {
  role: string;
  content: string;
  files?: Array<{ id: string | null; name: string }> | null;
}

async function conversation(request: APIRequestContext, turns: number, toolCalls = 0): Promise<string> {
  const created = await request.post(`${API_URL}/v1/sessions`, { data: { title: `Rewind ${Date.now()}` } });
  const id: string = (await created.json()).session_id;
  const messages = Array.from({ length: turns }, (_, i) => [
    { role: "user", content: `question ${i + 1}.` },
    {
      role: "assistant",
      content: `answer ${i + 1}.`,
      tool_calls: Array.from({ length: toolCalls }, (_, n) => ({
        id: `call-${i}-${n}`,
        name: "bash_exec",
        arguments: { command: "true" },
        result: "",
      })),
    },
  ]).flat();
  const seeded = await request.post(`${API_URL}/v1/dev/sessions/${id}/transcript`, { data: { messages } });
  expect(seeded.ok()).toBeTruthy();
  return id;
}

async function history(request: APIRequestContext, id: string): Promise<Message[]> {
  const read = await request.get(`${API_URL}/v1/sessions/${id}`);
  return (await read.json()).conversation_history as Message[];
}

async function questions(request: APIRequestContext, id: string): Promise<string[]> {
  return (await history(request, id)).filter((m) => m.role === "user").map((m) => m.content);
}

const asked = (count: number) => Array.from({ length: count }, (_, i) => `question ${i + 1}.`);

const question = (page: Page, text: string) => page.getByTestId("user-message").filter({ hasText: text });
const answer = (page: Page, text: string) =>
  page.locator("div.group", { has: page.getByText(text, { exact: true }) }).last();

/** The conversation ends with an answer to its last question. */
async function answered(request: APIRequestContext, id: string, expected: string[]): Promise<void> {
  await expect.poll(() => questions(request, id)).toEqual(expected);
  await expect.poll(async () => (await history(request, id)).at(-1)?.role).toBe("assistant");
}

test("an old message found by loading earlier ones is edited in its own place", async ({ page, request }) => {
  // Enough steps for the page to open on the end of the conversation only.
  const id = await conversation(request, 60, 3);
  await openConversation(page, id);
  await expect(page.getByText("answer 60.", { exact: true })).toBeVisible();
  for (const first of ["question 11.", "question 1."]) {
    await page.getByTestId("load-older-history").click();
    await expect(page.getByText(first, { exact: true })).toBeAttached();
  }

  await question(page, "question 4.").getByTestId("message-edit").click();
  await expect(page.getByTestId("message-editor")).toContainText("The 56 turns after it are removed");
  await page.getByLabel("Edited message").fill("question four, better put.");
  await page.getByTestId("message-resend").click();

  await answered(request, id, [...asked(3), "question four, better put."]);
  await expect(page.getByText("question 5.", { exact: true })).toHaveCount(0);
  await expect(page.getByText("question 3.", { exact: true })).toBeVisible();
});

test("regenerating an earlier answer asks first; the last one takes one click", async ({ page, request }) => {
  const id = await conversation(request, 4);
  await openConversation(page, id);
  const dialog = page.getByTestId("confirm-dialog");
  const regenerate = async (text: string) => {
    await answer(page, text).hover();
    await answer(page, text).getByTestId("answer-regenerate").click();
  };

  await regenerate("answer 2.");
  await expect(dialog).toContainText("The 2 turns after it are removed");
  await page.getByTestId("confirm-cancel").click();
  await expect(dialog).toHaveCount(0);
  expect(await questions(request, id)).toEqual(asked(4));
  expect((await history(request, id)).at(-1)?.content).toBe("answer 4.");

  await regenerate("answer 4.");
  await expect.poll(async () => (await history(request, id)).at(-1)?.content).not.toBe("answer 4.");
  await answered(request, id, asked(4));
  await expect(dialog).toHaveCount(0);

  await expect(page.getByText("answer 4.", { exact: true })).toHaveCount(0);
  await regenerate("answer 3.");
  await page.getByTestId("confirm-accept").click();
  await expect.poll(async () => (await history(request, id))[5]?.content).not.toBe("answer 3.");
  await answered(request, id, asked(3));

  await regenerate("answer 2.");
  await page.getByTestId("regenerate-fork").click();
  await expect(page).not.toHaveURL(new RegExp(id));
  const fork = page.url().split("/").pop() as string;
  expect(await questions(request, fork)).toEqual(asked(2));
  expect(await questions(request, id)).toEqual(asked(3));
});

test("regenerating the last answer asks when the agent answered again after it", async ({ page, request }) => {
  const id = await conversation(request, 2);
  const messages = ["question 1.", "answer 1.", "question 2.", "answer 2.", "answer after waking."].map((content) => ({
    role: content.startsWith("question") ? "user" : "assistant",
    content,
  }));
  await request.post(`${API_URL}/v1/dev/sessions/${id}/transcript`, { data: { messages } });
  await openConversation(page, id);
  const kept = (await history(request, id)).map((m) => m.content);

  // By keyboard: the composer's shortcut list may lie over the last answer's buttons.
  await answer(page, "answer after waking.").getByTestId("answer-regenerate").press("Enter");

  await expect(page.getByTestId("confirm-dialog")).toContainText("This removes 2 answers");
  await expect(page.getByTestId("regenerate-fork")).toBeVisible();
  await page.getByTestId("confirm-cancel").click();
  expect((await history(request, id)).map((m) => m.content)).toEqual(kept);
});

test("an edit survives a conversation that changed elsewhere, and one that cannot be read again", async ({
  page,
  request,
}) => {
  const id = await conversation(request, 4);
  await openConversation(page, id);
  await question(page, "question 3.").getByTestId("message-edit").click();
  await page.getByLabel("Edited message").fill("question three, again.");

  // Someone else went back meanwhile: this page's turns are no longer the conversation's.
  const elsewhere = await request.post(`${API_URL}/v1/sessions/${id}/rewind`, { data: { target_turn: 3 } });
  expect(elsewhere.ok()).toBeTruthy();
  await page.getByTestId("message-resend").click();
  await expect(page.getByTestId("message-editor").getByRole("alert")).toContainText("The conversation has changed");
  await expect(page.getByLabel("Edited message")).toHaveValue("question three, again.");
  expect(await questions(request, id)).toEqual(asked(3));

  await page.reload();
  await question(page, "question 2.").getByTestId("message-edit").click();
  await page.getByLabel("Edited message").fill("question two, again.");
  await page.route(new RegExp(`/v1/sessions/${id}$`), (route) => route.abort());
  await page.getByTestId("message-resend").click();

  await answered(request, id, [...asked(1), "question two, again."]);
  await expect(page.getByText("question two, again.", { exact: true })).toBeVisible();
  await expect(page.getByText("question 3.", { exact: true })).toHaveCount(0);
});

test("a rewind keeps the files unless they are asked for, and says what became of them", async ({ page, request }) => {
  const id = await conversation(request, 3);
  // Traces need PostgreSQL: one per turn the conversation holds, as the API lists them.
  await page.route(/\/v1\/sessions\/[^/]+\/turns/, async (route) => {
    const turns = (await questions(request, id)).map((_, i) => ({
      id: `trace-${i}`,
      session_id: id,
      turn_index: i + 1,
      last_turn_index: i + 1,
      started_at: 1_700_000_000 + i,
      ended_at: 1_700_000_001 + i,
      status: "completed",
      reasoning_summary: null,
      tool_calls: [],
      diff_paths: [],
      approvals: [],
      tokens: {},
      error: null,
    }));
    await route.fulfill({ json: { session_id: id, total: turns.length, limit: 50, offset: 0, turns } });
  });
  await openConversation(page, id);

  const sent: unknown[] = [];
  await page.route(/\/rewind$/, async (route) => {
    const body = route.request().postDataJSON() as { target_turn: number; restore_files?: boolean };
    sent.push(body);
    if (!body.restore_files) return route.continue();
    // The suite's sandbox has no git repository: the conversation is really rewound, and the
    // answer says what the API says of one.
    const real = await route.fetch({ postData: JSON.stringify({ target_turn: body.target_turn }) });
    const files = [{ repository: "/workspace/app", restored: true, detail: "Its files are back as they were." }];
    await route.fulfill({ response: real, json: { ...(await real.json()), files } });
  });
  await page.getByTestId("view-menu-trigger").click();
  await page.getByTestId("turn-inspector-toggle").click();

  await page.getByTestId("turn-rewind-2").click();
  await expect(page.getByTestId("confirm-dialog")).toContainText("The turn after it is removed from the conversation");
  await expect(page.getByTestId("confirm-dialog")).toContainText("Files, commits and artifacts stay as they are");
  await expect(page.getByTestId("rewind-restore-files")).not.toBeChecked();
  await page.getByTestId("confirm-accept").click();
  await expect(page.getByTestId("turn-rewind-3")).toHaveCount(0);
  expect(await questions(request, id)).toEqual(asked(2));

  await page.getByTestId("turn-rewind-1").click();
  await page.getByTestId("rewind-restore-files").check();
  await page.getByTestId("confirm-accept").click();
  await expect(page.getByTestId("turn-rewind-files-1")).toContainText("/workspace/app: Its files are back");
  expect(await questions(request, id)).toEqual(asked(1));
  expect(sent).toEqual([
    { target_turn: 2, expected_turns: 3 },
    { target_turn: 1, expected_turns: 2, restore_files: true },
  ]);
});

test("rewinding to a turn keeps the message sent while it ran", async ({ page, request }) => {
  const id = await conversation(request, 4);
  await openConversation(page, id);
  await page.route(/\/v1\/sessions\/[^/]+\/turns/, async (route) => {
    // The second question was sent while the first one was being answered.
    const turns = [[1, 2], [3, 3], [4, 4]].map(([first, last]) => ({
      id: `trace-${first}`,
      session_id: id,
      turn_index: first,
      last_turn_index: last,
      started_at: 1_700_000_000 + first,
      ended_at: 1_700_000_001 + first,
      status: "completed",
      reasoning_summary: null,
      tool_calls: [],
      diff_paths: [],
      approvals: [],
      tokens: {},
      error: null,
    }));
    await route.fulfill({ json: { session_id: id, total: 3, limit: 50, offset: 0, turns } });
  });
  await page.getByTestId("view-menu-trigger").click();
  await page.getByTestId("turn-inspector-toggle").click();

  await page.getByTestId("turn-rewind-1").click();
  await expect(page.getByTestId("confirm-dialog")).toContainText("The 2 turns after it are removed");
  await page.getByTestId("confirm-accept").click();

  await expect(page.getByText("question 3.", { exact: true })).toHaveCount(0);
  expect(await questions(request, id)).toEqual(asked(2));
});

test("a message is edited and its answer regenerated with the file sent with it", async ({ page, request }) => {
  const id = await conversation(request, 1);
  const uploaded = await request.post(`${API_URL}/v1/sessions/${id}/attachments`, {
    multipart: { file: { name: "notes.txt", mimeType: "text/plain", buffer: Buffer.from("the notes") } },
  });
  const file = (await uploaded.json()).attachment_id as string;
  const started = await request.post(`${API_URL}/v1/sessions/${id}/turns`, {
    data: { prompt: "read the notes.", attachment_ids: [file] },
  });
  expect(started.ok()).toBeTruthy();
  await answered(request, id, ["question 1.", "read the notes."]);
  const sentWith = async () =>
    ((await history(request, id)).filter((m) => m.role === "user").at(-1)?.files ?? []).map((f) => f.id);
  expect(await sentWith()).toEqual([file]);

  await openConversation(page, id);
  await expect(question(page, "read the notes.").getByTestId("user-attachments")).toContainText("notes.txt");
  await question(page, "read the notes.").getByTestId("message-edit").click();
  await page.getByLabel("Edited message").fill("read them well.");
  await page.getByTestId("message-resend").click();
  await answered(request, id, ["question 1.", "read them well."]);
  expect(await sentWith()).toEqual([file]);
  await expect(question(page, "read them well.").getByTestId("user-attachments")).toContainText("notes.txt");

  await expect(page.getByTestId("answer-regenerate").last()).toBeEnabled();
  const wentBack = page.waitForResponse(/\/rewind$/);
  await page.getByTestId("answer-regenerate").last().click({ force: true });
  expect((await wentBack).ok()).toBeTruthy();
  await answered(request, id, ["question 1.", "read them well."]);
  expect(await sentWith()).toEqual([file]);

  const forked = await request.post(`${API_URL}/v1/sessions/${id}/fork`, { data: {} });
  const fork = (await forked.json()).session_id as string;
  await openConversation(page, fork);
  await question(page, "read them well.").getByTestId("message-edit").click();
  await page.getByLabel("Edited message").fill("read them once more.");
  await page.getByTestId("message-resend").click();
  await answered(request, fork, ["question 1.", "read them once more."]);
  // The fork has its own record of the file, sent again under the fork's id.
  const own = (await history(request, fork)).filter((m) => m.role === "user").at(-1)?.files ?? [];
  expect(own).toHaveLength(1);
  expect(own[0].id).toBeTruthy();
  expect(own[0].id).not.toBe(file);
});

test("the same words sent by someone else are a turn of their own", async ({ page, request }) => {
  const id = await conversation(request, 3);
  await openConversation(page, id);
  await expect(page.getByText("answer 3.", { exact: true })).toBeVisible();

  const elsewhere = await request.post(`${API_URL}/v1/sessions/${id}/turns`, { data: { prompt: "question 2." } });
  expect(elsewhere.ok()).toBeTruthy();
  await answered(request, id, [...asked(3), "question 2."]);
  await expect(page.getByText("question 2.", { exact: true })).toHaveCount(2);

  await expect(question(page, "question 3.").getByTestId("message-edit")).toBeEnabled();
  await question(page, "question 3.").getByTestId("message-edit").click();
  await page.getByLabel("Edited message").fill("question three, again.");
  await page.getByTestId("message-resend").click();
  await answered(request, id, ["question 1.", "question 2.", "question three, again."]);
});

test("the turn inspector never removes turns the person was not told about", async ({ page, request }) => {
  const id = await conversation(request, 5);
  await openConversation(page, id);
  // The inspector read the turns before a colleague's two more were recorded.
  await page.route(/\/v1\/sessions\/[^/]+\/turns/, async (route) => {
    const turns = [1, 2, 3].map((n) => ({
      id: `trace-${n}`,
      session_id: id,
      turn_index: n,
      last_turn_index: n,
      started_at: 1_700_000_000 + n,
      ended_at: 1_700_000_001 + n,
      status: "completed",
      reasoning_summary: null,
      tool_calls: [],
      diff_paths: [],
      approvals: [],
      tokens: {},
      error: null,
    }));
    await route.fulfill({ json: { session_id: id, total: 3, limit: 50, offset: 0, turns } });
  });
  await page.getByTestId("view-menu-trigger").click();
  await page.getByTestId("turn-inspector-toggle").click();

  await page.getByTestId("turn-rewind-3").click();
  await expect(page.getByTestId("confirm-dialog")).toContainText("The 2 turns after it are removed");
  // They go on while the person reads the question.
  const elsewhere = await request.post(`${API_URL}/v1/sessions/${id}/rewind`, { data: { target_turn: 4 } });
  expect(elsewhere.ok()).toBeTruthy();
  await page.getByTestId("confirm-accept").click();

  await expect(page.getByTestId("turn-rewind-error-3")).toContainText("The conversation has changed");
  expect(await questions(request, id)).toEqual(asked(4));
});
