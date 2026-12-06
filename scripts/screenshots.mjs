#!/usr/bin/env node
// Portfolio screenshots of the dashboard. No dependencies: drives the system Chrome over the
// DevTools Protocol (Node 22+ has a built-in WebSocket). Signs in through the real /login form.
//
//   ADMIN_PASSWORD=devpass uv run uvicorn app.web.main:app --port 8001   # in another terminal
//   ADMIN_PASSWORD=devpass node scripts/screenshots.mjs                  # writes docs/screenshots/*.png
//
// Env: BASE_URL (default http://localhost:8001), ADMIN_PASSWORD, CHROME (default google-chrome), OUT_DIR.
import { spawn } from "node:child_process";
import { mkdtempSync, mkdirSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

const BASE = process.env.BASE_URL || "http://localhost:8001";
const PASSWORD = process.env.ADMIN_PASSWORD;
const OUT = process.env.OUT_DIR || "docs/screenshots";
const WIDTH = 1440, HEIGHT = 900, MAX_HEIGHT = 2400, PORT = 9333;
if (!PASSWORD) throw new Error("set ADMIN_PASSWORD to the dashboard password");

const SHOTS = [
  // [file, path, full page?]
  ["02-inbox", "/", false],
  ["03-ticket-trace", "/tickets/T-0018", true],
  ["04-injection-blocked", "/tickets/T-0159", true],
  ["05-approvals", "/approvals", false],
  ["06-decision-log", "/decisions?kind=blocked", false],
  ["07-metrics", "/metrics", true],
];

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const profile = mkdtempSync(join(tmpdir(), "desk-shots-"));
const chrome = spawn(process.env.CHROME || "google-chrome", [
  "--headless=new", `--remote-debugging-port=${PORT}`, `--user-data-dir=${profile}`,
  "--hide-scrollbars", "--no-first-run", "--no-default-browser-check", `--window-size=${WIDTH},${HEIGHT}`,
  "about:blank",
], { stdio: "ignore" });

async function pageSocket() {
  for (let i = 0; i < 50; i++) {
    try {
      const targets = await (await fetch(`http://127.0.0.1:${PORT}/json/list`)).json();
      const page = targets.find((t) => t.type === "page");
      if (page) return page.webSocketDebuggerUrl;
    } catch { /* Chrome still starting */ }
    await sleep(200);
  }
  throw new Error("Chrome did not start");
}

const ws = new WebSocket(await pageSocket());
await new Promise((r, j) => { ws.onopen = r; ws.onerror = j; });
let seq = 0;
const pending = new Map();
const waiters = [];
ws.onmessage = (ev) => {
  const msg = JSON.parse(ev.data);
  if (msg.id && pending.has(msg.id)) {
    const { resolve, reject } = pending.get(msg.id);
    pending.delete(msg.id);
    msg.error ? reject(new Error(msg.error.message)) : resolve(msg.result);
  } else if (msg.method) {
    for (const w of waiters.filter((w) => w.method === msg.method)) { waiters.splice(waiters.indexOf(w), 1); w.resolve(); }
  }
};
const send = (method, params = {}) => new Promise((resolve, reject) => {
  const id = ++seq;
  pending.set(id, { resolve, reject });
  ws.send(JSON.stringify({ id, method, params }));
});
const once = (method) => new Promise((resolve) => waiters.push({ method, resolve }));
const evaluate = async (expression) =>
  (await send("Runtime.evaluate", { expression, awaitPromise: true, returnByValue: true })).result.value;

async function go(path) {
  const loaded = once("Page.loadEventFired");
  await send("Page.navigate", { url: BASE + path });
  await loaded;
  await sleep(400); // fonts and HTMX swaps
}

async function shoot(name, fullPage = false) {
  let height = HEIGHT;
  if (fullPage) height = Math.min(MAX_HEIGHT, Math.max(HEIGHT, await evaluate("document.documentElement.scrollHeight")));
  await send("Emulation.setDeviceMetricsOverride", { width: WIDTH, height, deviceScaleFactor: 1, mobile: false });
  const { data } = await send("Page.captureScreenshot", { format: "png" });
  writeFileSync(join(OUT, `${name}.png`), Buffer.from(data, "base64"));
  await send("Emulation.setDeviceMetricsOverride", { width: WIDTH, height: HEIGHT, deviceScaleFactor: 1, mobile: false });
  console.log(`  ${name}.png  ${WIDTH}x${height}`);
}

try {
  mkdirSync(OUT, { recursive: true });
  await send("Page.enable");
  await send("Runtime.enable");
  await send("Emulation.setDeviceMetricsOverride", { width: WIDTH, height: HEIGHT, deviceScaleFactor: 1, mobile: false });

  await go("/login");
  await shoot("01-login");
  const loggedIn = once("Page.loadEventFired");
  await evaluate(`(() => {
    document.querySelector("#password").value = ${JSON.stringify(PASSWORD)};
    document.querySelector("form.login-card").submit();
  })()`);
  await loggedIn;
  if (new URL(await evaluate("location.href")).pathname === "/login") throw new Error("login failed: wrong ADMIN_PASSWORD?");

  for (const [name, path, full] of SHOTS) { await go(path); await shoot(name, full); }

  // Kill switch: turn it on for one frame, then always turn it back off.
  const setKill = (on) => evaluate(`fetch("/api/kill-switch", {method: "POST", headers: {"Content-Type": "application/json"},
    body: JSON.stringify({on: ${on}})}).then(r => r.json())`);
  try {
    await setKill(true);
    await go("/");
    await shoot("08-kill-switch-on");
  } finally {
    await setKill(false);
  }
} finally {
  ws.close();
  chrome.kill();
  await sleep(300);
  rmSync(profile, { recursive: true, force: true });
}
