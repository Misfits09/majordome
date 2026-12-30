import { test, expect } from "@playwright/test";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { splitMarkdownBlocks } from "../src/lib/markdown-blocks";
import { routeSessionSocket } from "./support/session-socket";
import { API_URL } from "./support/env";

/**
 * A streamed answer is parsed block by block, so that only its last block is parsed again at each
 * fragment. That must never change what is on screen, at any point of the stream.
 */

const ANSWERS: Record<string, string> = {
  "an ordinary answer": "# Title\n\nSome **bold** text\nover two lines.\n\n| a | b |\n| - | - |\n| 1 | 2 |\n\n> quoted\n\n> quoted apart\n\nSetext\n---\n\n***\n\nEnd.",
  "lists that go on": "Steps:\n\n1. one\n\n2. two\n\n   still two\n\n3. three\n\n- a\n\n- b\n\nafter\n\n    indented code\n\n    more of it",
  "fences over blank lines": "a\n\n```python\nx = 1\n\ny = 2\n```\n\nb\n\n~~~~\n```\n\nstill code\n~~~~\n\nc\n\n``` not ` a fence\n\nd",
  "fences in list items": "1. run\n\n   ```bash\n   make\n\n   make test\n   ```\n\n- ```js\n  a()\n\n  b()\n  ```\n\nafter the list\n\n```\nlast\n\nblock\n```",
  "a fence a list item closes": "- item\n\n  ```\n  code\n\noutside\n\n```\ninside\n\nstill inside\n```\n\nend",
  "definitions used elsewhere": "See [the docs][d].\n\nAnd a note.[^1]\n\nMore.\n\n[d]: https://example.invalid/d\n\n[^1]: The note.",
  "quotes, tasks and divs": "> ```\n> a\n\n> b\n> ```\n\n- [x] done\n\n- [ ] to do\n\n<div>\n\n**x**\n\n</div>\n\n10) ten\n\n+ plus\n\n\tindented by a tab",
  "windows line endings": "a\r\n\r\n```\r\nx\r\n\r\ny\r\n```\r\n\r\nz\r\n\r\n- b\r\n\r\n- c",
  "a fence marker indented as code, inside a fence": "```\nShow:\n    ```\n```\n\ntext\n\n```\na\n\nb\n```\n\nend",
  "a fence marker in indented code": "a\n\n    ```\n\ntext\n\n```\nx\n\ny\n```\n\n\t```\n\n```\nz\n\nw\n```\n\nend",
  "a fence marker indented past an indented fence": "  ```\ncode\n      ```\n\nstill code\n```\n\nend",
  "fences under deep list items": "1. run\n\n    ```bash\n    make\n\n        ```\n    ```\n\n2. then\n\n    ```\n    a\n\n    b\n    ```\n\nafter\n\n```\nc\n\nd\n```\n\nend",
  "a list closing a fence at the margin": "- ```\n  code\n```\n\nstill code\n\nand on\n```\n\nend",
  "html over blank lines": "a\n\n<!-- hidden\n\nstill hidden\n-->\n\nb\n\n<pre>\n\nx\n</pre>\n\nc",
};

test("cutting an answer into blocks renders the same page at every point of the stream", async () => {
  const { default: ReactMarkdown } = await import("react-markdown");
  const { default: remarkGfm } = await import("remark-gfm");
  const render = (text: string) =>
    renderToStaticMarkup(React.createElement(ReactMarkdown, { remarkPlugins: [remarkGfm] }, text));
  const onScreen = (html: string) => html.replace(/>\s+</g, "><").trim();

  for (const [name, answer] of Object.entries(ANSWERS)) {
    for (let end = 1; end <= answer.length; end++) {
      const soFar = answer.slice(0, end);
      const blockByBlock = splitMarkdownBlocks(soFar).map(render).join("\n");
      expect(onScreen(blockByBlock), `${name}, after ${JSON.stringify(soFar.slice(-40))}`).toBe(onScreen(render(soFar)));
    }
  }
});

test("a long answer is cut, so that only its end is parsed again", () => {
  const section = "## Step\n\nText.\n\n```py\na\n\nb\n```\n\n1. one\n2. two\n\nThen more.\n\n";
  const blocks = splitMarkdownBlocks(section.repeat(50));
  expect(blocks.length).toBeGreaterThan(150);
  expect(Math.max(...blocks.map((block) => block.length))).toBeLessThan(section.length);
});

test("a fragment added to a long answer costs a small part of parsing it whole", async ({ page, request }) => {
  const created = await request.post(`${API_URL}/v1/sessions`, { data: { title: "Long answer" } });
  const sessionId: string = (await created.json()).session_id;
  const socket = await routeSessionSocket(page, sessionId);
  await page.goto(`/chat/${sessionId}`);
  await socket.ready;

  await page.evaluate(() => {
    const seen = window as unknown as { longTasks: number[] };
    seen.longTasks = [];
    new PerformanceObserver((list) => seen.longTasks.push(...list.getEntries().map((entry) => entry.duration))).observe({
      type: "longtask",
    });
  });
  /** The long tasks since the last call, once the page is at rest again. */
  const longTasks = () =>
    page.evaluate(async () => {
      await new Promise((resolve) => setTimeout(resolve, 200));
      return (window as unknown as { longTasks: number[] }).longTasks.splice(0);
    });

  const section =
    "## Step\n\nSome **bold** text with `code` and a [link](https://example.invalid).\n\n" +
    "| file | lines |\n| - | - |\n| a.py | 12 |\n| b.py | 7 |\n\n```\nmake build\n\nmake test\n```\n\n";
  const answer = section.repeat(Math.ceil(60_000 / section.length));
  socket.emit("status_changed", { status: "running" });
  await longTasks();
  socket.emit("token", { delta: `${answer}The end.\n\n` });
  const stream = page.getByTestId("flight-log-stream");
  await expect(stream).toContainText("The end.");
  const whole = Math.max(...(await longTasks()));

  const fragments = 10;
  for (let at = 0; at < fragments; at++) {
    socket.emit("token", { delta: ` word${at}` });
    await expect(stream).toContainText(`word${at}`);
  }
  const spent = (await longTasks()).reduce((total, duration) => total + duration, 0);
  test.info().annotations.push({
    type: "timing",
    description: `${answer.length} characters: ${Math.round(whole)} ms at once, then ${Math.round(spent / fragments)} ms of long tasks per fragment`,
  });
  console.log(test.info().annotations.at(-1)?.description);
  // Parsing the whole answer at every fragment would cost about `whole` each time.
  expect(spent / fragments).toBeLessThan(whole / 4);
});
