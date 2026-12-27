#!/usr/bin/env node
// majordome-browser-session serve | act '<json actions>'
//
// A browser that keeps its state between the agent's calls: one headless Chromium context
// (cookies, storage, the open page) served on a Unix socket inside the sandbox. `act` starts the
// server when it is not running, sends a list of actions and prints ONE JSON result. Actions:
//   {"do":"start","record":true}      record a video of the session (saved when it closes)
//   {"do":"navigate","url":"http://localhost:3000/"}
//   {"do":"click","selector":"text=Sign in"}   (any Playwright selector)
//   {"do":"type","selector":"#email","text":"a@b.c"}   {"do":"press","key":"Enter"}
//   {"do":"wait","ms":500}   {"do":"snapshot"}   {"do":"screenshot","path":"/workspace/..."}
//   {"do":"select","selector":"#plan","text":"Pro"}   (by value or label)
//   {"do":"hover","selector":"nav >> text=More"}   {"do":"scroll","selector":"#end"} or {"y":600}
//   {"do":"upload","selector":"input[type=file]","path":"/workspace/..."}
//   {"do":"viewport","width":390,"height":844}   {"do":"evaluate","script":"document.title"}
//   {"do":"close"}
// The browser runs in the sandbox, so it reaches exactly what the sandbox may reach.
import http from "node:http";
import fs from "node:fs";
import { spawn } from "node:child_process";
import { chromium } from "playwright-core";

const SOCKET = process.env.MAJORDOME_BROWSER_SOCKET || "/tmp/majordome-browser.sock";
const VIDEO_DIR = "/workspace/.majordome/recordings";
const IDLE_EXIT_MS = 15 * 60 * 1000;
const SCRIPT_TIMEOUT_MS = 10000;
const clip = (text, limit) => (text.length > limit ? `${text.slice(0, limit)}\n… [truncated]` : text);

async function serve() {
  let browser = null;
  let context = null;
  let page = null;
  let recording = false;
  const consoleErrors = [];
  const failedRequests = [];
  let idle = setTimeout(() => process.exit(0), IDLE_EXIT_MS);

  const open = async (record) => {
    if (page) return;
    browser = await chromium.launch({ args: ["--no-sandbox", "--disable-dev-shm-usage"] });
    if (record) fs.mkdirSync(VIDEO_DIR, { recursive: true });
    context = await browser.newContext({
      viewport: { width: 1280, height: 800 },
      ...(record ? { recordVideo: { dir: VIDEO_DIR, size: { width: 1280, height: 800 } } } : {}),
    });
    recording = Boolean(record);
    page = await context.newPage();
    page.on("console", (m) => m.type() === "error" && consoleErrors.push(clip(m.text(), 300)));
    page.on("pageerror", (e) => consoleErrors.push(clip(String(e), 300)));
    page.on("requestfailed", (r) =>
      failedRequests.push(clip(`${r.method()} ${r.url()} ${r.failure()?.errorText ?? ""}`.trim(), 300)),
    );
  };

  const close = async () => {
    const video = recording && page ? await page.video()?.path() : null;
    await context?.close();
    await browser?.close();
    browser = context = page = null;
    recording = false;
    return video;
  };

  // A script that never returns would hold the page for every later call: it loses the browser.
  const evaluate = async (script) => {
    let timer;
    const late = new Promise((_, reject) => {
      timer = setTimeout(() => reject(new Error("The script did not finish; the browser was closed.")), SCRIPT_TIMEOUT_MS);
    });
    try {
      return await Promise.race([page.evaluate(script), late]);
    } catch (error) {
      if (String(error).includes("did not finish")) {
        await browser?.close();
        browser = context = page = null;
      }
      throw error;
    } finally {
      clearTimeout(timer);
    }
  };

  const run = async (action) => {
    switch (action.do) {
      case "start":
        await close();
        await open(Boolean(action.record));
        return { started: true, recording };
      case "navigate":
        await open(false);
        return { status: (await page.goto(action.url, { waitUntil: "load", timeout: 30000 }))?.status() ?? null };
      case "click":
        await open(false);
        await page.locator(action.selector).first().click({ timeout: 10000 });
        return { clicked: action.selector };
      case "type":
        await open(false);
        await page.locator(action.selector).first().fill(String(action.text ?? ""), { timeout: 10000 });
        return { typed: action.selector };
      case "select":
        await open(false);
        return { selected: await page.locator(action.selector).first().selectOption(String(action.text ?? ""), { timeout: 10000 }) };
      case "hover":
        await open(false);
        await page.locator(action.selector).first().hover({ timeout: 10000 });
        return { hovered: action.selector };
      case "scroll":
        await open(false);
        if (action.selector) await page.locator(action.selector).first().scrollIntoViewIfNeeded({ timeout: 10000 });
        else await page.mouse.wheel(0, Number(action.y ?? 600));
        await page.waitForTimeout(100);
        return { scrolled_to: await page.evaluate("Math.round(window.scrollY)") };
      case "upload":
        await open(false);
        await page.locator(action.selector).first().setInputFiles(action.path, { timeout: 10000 });
        return { uploaded: action.path };
      case "viewport":
        await open(false);
        await page.setViewportSize({ width: Number(action.width), height: Number(action.height) });
        return { viewport: page.viewportSize() };
      case "evaluate":
        await open(false);
        return { value: clip(JSON.stringify(await evaluate(action.script)) ?? "undefined", 3000) };
      case "press":
        await open(false);
        await page.keyboard.press(String(action.key));
        return { pressed: action.key };
      case "wait":
        await open(false);
        await page.waitForTimeout(Math.min(Number(action.ms) || 500, 10000));
        return { waited: true };
      case "screenshot":
        await open(false);
        await page.screenshot({ path: action.path, fullPage: false });
        return { screenshot: action.path };
      case "snapshot":
        await open(false);
        return {
          url: page.url(),
          title: await page.title(),
          text: clip(await page.locator("body").innerText().catch(() => ""), 3000),
          accessibility: clip(await page.locator("body").ariaSnapshot().catch(() => ""), 4000),
        };
      case "close":
        return { closed: true, video: await close() };
      default:
        throw new Error(`Unknown action ${JSON.stringify(action.do)}`);
    }
  };

  // What went wrong since the last call, said once.
  const problems = () => ({
    console_errors: consoleErrors.splice(0, 20),
    failed_requests: failedRequests.splice(0, 20),
  });

  if (fs.existsSync(SOCKET)) fs.unlinkSync(SOCKET);
  http
    .createServer((req, res) => {
      let body = "";
      req.on("data", (chunk) => (body += chunk));
      req.on("end", async () => {
        clearTimeout(idle);
        idle = setTimeout(() => process.exit(0), IDLE_EXIT_MS);
        const results = [];
        try {
          for (const action of JSON.parse(body)) results.push({ do: action.do, ...(await run(action)) });
          res.end(JSON.stringify({ results, url: page?.url() ?? null, ...problems() }));
        } catch (error) {
          res.end(
            JSON.stringify({ results, error: clip(String(error), 500), url: page?.url() ?? null, ...problems() }),
          );
        }
      });
    })
    .listen(SOCKET);
}

function post(body) {
  return new Promise((resolve, reject) => {
    const req = http.request({ socketPath: SOCKET, method: "POST", path: "/" }, (res) => {
      let data = "";
      res.on("data", (chunk) => (data += chunk));
      res.on("end", () => resolve(data));
    });
    req.on("error", reject);
    req.end(body);
  });
}

async function act(raw) {
  try {
    console.log(await post(raw));
    return;
  } catch {
    // Not running yet: start it, then retry for a few seconds while it opens its socket.
  }
  spawn(process.execPath, [process.argv[1], "serve"], { detached: true, stdio: "ignore" }).unref();
  for (let attempt = 0; attempt < 50; attempt += 1) {
    await new Promise((r) => setTimeout(r, 200));
    try {
      console.log(await post(raw));
      return;
    } catch {
      // still starting
    }
  }
  console.log(JSON.stringify({ error: "The browser session could not be started." }));
  process.exitCode = 1;
}

const [mode, payload] = process.argv.slice(2);
if (mode === "serve") await serve();
else if (mode === "act") await act(payload ?? "[]");
else {
  console.log(JSON.stringify({ error: "Usage: majordome-browser-session serve | act '<json actions>'" }));
  process.exitCode = 2;
}
