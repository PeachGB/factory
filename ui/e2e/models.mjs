// Drives model pickers in Agents and Chat against a scratch demo service with a local fake
// provider and fake claude executable: node e2e/models.mjs [OUTDIR]
// Starts its own service and Vite dev server with temporary XDG paths and stops both by pid.
import assert from "node:assert/strict";
import { execFileSync, spawn } from "node:child_process";
import { chmodSync, closeSync, existsSync, mkdirSync, mkdtempSync, openSync, readFileSync, writeFileSync } from "node:fs";
import { createServer } from "node:http";
import { connect } from "node:net";
import { tmpdir } from "node:os";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { chromium } from "playwright-core";

const outArg = process.argv[2];
const out = outArg ? resolve(outArg) : null;
if (out) mkdirSync(out, { recursive: true });
const here = dirname(fileURLToPath(import.meta.url));
const uiDir = dirname(here);
const rootDir = dirname(uiDir);
const factoryGraph = process.env.FACTORY_GRAPH_BIN ?? join(rootDir, ".venv", "bin", "factory-graph");
if (!existsSync(factoryGraph)) throw new Error(`missing ${factoryGraph}; set FACTORY_GRAPH_BIN`);

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
async function until(predicate, what, timeout = 15000, step = 50) {
  const end = Date.now() + timeout;
  for (;;) {
    const found = await predicate();
    if (found) return found;
    if (Date.now() > end) throw new Error(`timed out waiting for ${what}`);
    await sleep(step);
  }
}
const escapeRegExp = (text) => text.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");

const baseTmp = existsSync("/tmp/opencode") ? "/tmp/opencode" : tmpdir();
const scratch = mkdtempSync(join(baseTmp, "models-e2e-"));
const home = join(scratch, "home");
const configRoot = join(scratch, "config");
const stateXdg = join(scratch, "state");
const runtime = join(scratch, "run");
const cacheRoot = join(scratch, "cache");
const dataRoot = join(scratch, "data");
const stateDir = join(dataRoot, "state");
const binDir = join(scratch, "bin");
const repo = join(scratch, "repo");
for (const path of [home, configRoot, stateXdg, runtime, cacheRoot, dataRoot, stateDir, binDir, repo]) {
  mkdirSync(path, { recursive: true, mode: 0o700 });
}
const socketPath = join(runtime, "api.sock");
const configPath = join(configRoot, "factory-graph", "config.toml");
mkdirSync(dirname(configPath), { recursive: true, mode: 0o700 });

const PAGE_KEYS = {
  openai: "sk-e2e-openai-1234567890",
  anthropic: "sk-e2e-anthropic-1234567890",
  slow: "sk-e2e-slow-1234567890",
  offline: "sk-e2e-offline-1234567890",
};
const SLOW_MS = 3000;

function freePort() {
  return new Promise((resolve, reject) => {
    const server = createServer();
    server.once("error", reject);
    server.listen(0, "127.0.0.1", () => {
      const { port } = server.address();
      server.close((error) => (error ? reject(error) : resolve(port)));
    });
  });
}

async function startFakeProvider() {
  const state = { requests: [], slowStarted: false, slowDone: false };
  const timers = new Set();
  const send = (res, status, body) => {
    try {
      const text = JSON.stringify(body);
      res.writeHead(status, { "content-type": "application/json", "content-length": Buffer.byteLength(text) });
      res.end(text);
    } catch { /* the client closed early */ }
  };
  const server = createServer((req, res) => {
    res.on("error", () => {});
    const url = new URL(req.url ?? "/", "http://127.0.0.1");
    state.requests.push({ method: req.method, path: url.pathname, search: url.search, headers: req.headers });
    if (url.pathname === "/v1/models") {
      if (req.headers.authorization !== `Bearer ${PAGE_KEYS.openai}`) return send(res, 401, { error: "bad key" });
      return send(res, 200, {
        object: "list",
        data: [
          { id: "zeta-model", display_name: "Zeta Display" },
          { id: "alpha-model", display_name: "Alpha Display" },
          { id: "middle-model", type: "chat", display_name: "Middle Display" },
          { id: "embedded-model", type: "embedding", display_name: "Embedded" },
          { id: "zeta-model", display_name: "Duplicate Zeta" },
        ],
      });
    }
    if (url.pathname === "/anthropic/v1/models") {
      if (req.headers.authorization !== `Bearer ${PAGE_KEYS.anthropic}`
        || req.headers["anthropic-version"] !== "2026-10-21") return send(res, 401, { error: "bad key" });
      if (url.searchParams.get("limit") !== "1000") return send(res, 400, { error: "limit" });
      return send(res, 200, {
        data: [
          { id: "claude-opus-5-6", display_name: "Claude Opus 5.6" },
          { id: "claude-sonnet-5-6", display_name: "Claude Sonnet 5.6" },
        ],
        has_more: false,
      });
    }
    if (url.pathname === "/slow/v1/models") {
      if (req.headers.authorization !== `Bearer ${PAGE_KEYS.slow}`) return send(res, 401, { error: "bad key" });
      state.slowStarted = true;
      const timer = setTimeout(() => {
        timers.delete(timer);
        state.slowDone = true;
        send(res, 200, { data: [{ id: "slow-model", display_name: "Slow Model" }] });
      }, SLOW_MS);
      timers.add(timer);
      return;
    }
    if (url.pathname === "/nokey/v1/models") {
      return send(res, 200, { data: [{ id: "should-not-be-requested" }] });
    }
    send(res, 404, { error: "not found" });
  });
  await new Promise((resolve, reject) => {
    server.once("error", reject);
    server.listen(0, "127.0.0.1", resolve);
  });
  const { port } = server.address();
  return {
    url: `http://127.0.0.1:${port}`,
    state,
    close: async () => {
      for (const timer of timers) clearTimeout(timer);
      timers.clear();
      server.closeAllConnections?.();
      await new Promise((resolve) => server.close(resolve));
    },
  };
}

function writeFakeClaude() {
  const scriptPath = join(binDir, "claude");
  const modePath = join(scratch, "claude-mode");
  const logPath = join(scratch, "claude-log.jsonl");
  writeFileSync(modePath, "good");
  const payload = {
    type: "control_response",
    response: {
      subtype: "success",
      request_id: "1",
      response: {
        models: [
          { value: "default", resolvedModel: "claude-opus-5-6" },
          { value: "opus", resolvedModel: "claude-opus-5-6" },
          { value: "sonnet", resolvedModel: "claude-sonnet-5-6" },
          { value: "fable", resolvedModel: "claude-fable-5-2" },
          { value: "opus", resolvedModel: "claude-opus-5-6" },
        ],
      },
    },
  };
  const script = `#!${process.execPath}
const fs = require("node:fs");
const argv = process.argv.slice(2);
let stdin = "";
if (argv.includes("--input-format")) {
  try { stdin = fs.readFileSync(0, "utf8"); } catch {}
}
try { fs.appendFileSync(${JSON.stringify(logPath)}, JSON.stringify({ argv, stdin }) + "\\n"); } catch {}
if (argv.includes("auth")) {
  console.log(JSON.stringify({ loggedIn: true, authMethod: "claude.ai" }));
  process.exit(0);
}
let mode = "good";
try { mode = fs.readFileSync(${JSON.stringify(modePath)}, "utf8").trim(); } catch {}
if (mode === "garbage") {
  console.log("not a model list");
  process.exit(0);
}
if (mode === "exit1") process.exit(1);
console.log(${JSON.stringify(JSON.stringify(payload))});
`;
  writeFileSync(scriptPath, script);
  chmodSync(scriptPath, 0o755);
  return { scriptPath, modePath, logPath };
}

class Rpc {
  constructor(path) {
    this.path = path;
    this.next = 1;
    this.pending = new Map();
    this.buffer = "";
  }

  async connect() {
    await new Promise((resolve, reject) => {
      this.socket = connect(this.path);
      this.socket.once("connect", resolve);
      this.socket.once("error", reject);
    });
    this.socket.setEncoding("utf8");
    this.socket.on("data", (chunk) => {
      this.buffer += chunk;
      for (;;) {
        const end = this.buffer.indexOf("\n");
        if (end < 0) break;
        const line = this.buffer.slice(0, end);
        this.buffer = this.buffer.slice(end + 1);
        if (!line.trim()) continue;
        const message = JSON.parse(line);
        if (message.id === undefined) continue;
        const waiter = this.pending.get(message.id);
        if (!waiter) continue;
        clearTimeout(waiter.timer);
        this.pending.delete(message.id);
        if (message.error) waiter.reject(new Error(`${JSON.stringify(message.error)}`));
        else waiter.resolve(message.result);
      }
    });
    this.socket.on("close", () => {
      for (const waiter of this.pending.values()) {
        clearTimeout(waiter.timer);
        waiter.reject(new Error("service connection closed"));
      }
      this.pending.clear();
    });
    this.socket.on("error", () => {});
    await this.request("system.hello", { client: "models-e2e", version: "0.1.0", notify: false });
    return this;
  }

  request(method, params) {
    return new Promise((resolve, reject) => {
      const id = this.next++;
      const timer = setTimeout(() => {
        this.pending.delete(id);
        reject(new Error(`${method}: timed out`));
      }, 30000);
      this.pending.set(id, { resolve, reject, timer });
      this.socket.write(`${JSON.stringify({ jsonrpc: "2.0", id, method, params })}\n`);
    });
  }

  close() {
    this.socket?.destroy();
  }
}

async function startRpc(path) {
  let last = null;
  const end = Date.now() + 20000;
  for (;;) {
    const client = new Rpc(path);
    try {
      await client.connect();
      await client.request("provider.list", {});
      return client;
    } catch (error) {
      last = error;
      client.close();
      if (Date.now() > end) throw last;
      await sleep(100);
    }
  }
}

function gitEnv() {
  return { ...process.env, GIT_CONFIG_GLOBAL: "/dev/null", GIT_CONFIG_SYSTEM: "/dev/null" };
}
function makeRepo() {
  const git = (...args) => execFileSync("git", ["-C", repo, ...args], { env: gitEnv(), encoding: "utf8" }).trim();
  git("init", "-q", "-b", "main");
  writeFileSync(join(repo, "README.md"), "# Modelos E2E\n");
  git("add", "README.md");
  git("-c", "user.name=U", "-c", "user.email=u@example.invalid", "commit", "-qm", "Base");
}

const processes = [];
const logs = new Map();
function spawnLogged(name, command, args, options) {
  const logPath = join(scratch, `${name}.log`);
  const fd = openSync(logPath, "a");
  const child = spawn(command, args, {
    ...options,
    stdio: ["ignore", fd, fd],
    detached: true,
  });
  closeSync(fd);
  logs.set(name, logPath);
  processes.push({ name, child });
  return child;
}
async function stopProcess(child) {
  if (!child || child.exitCode !== null) return;
  try { process.kill(-child.pid, "SIGTERM"); } catch { try { child.kill("SIGTERM"); } catch {} }
  await new Promise((resolve) => {
    if (child.exitCode !== null) return resolve();
    const timer = setTimeout(resolve, 3000);
    child.once("exit", () => { clearTimeout(timer); resolve(); });
  });
  if (child.exitCode === null) {
    try { process.kill(-child.pid, "SIGKILL"); } catch { try { child.kill("SIGKILL"); } catch {} }
  }
}

async function waitHttp(url, timeout = 20000) {
  const end = Date.now() + timeout;
  for (;;) {
    try {
      const response = await fetch(url);
      if (response.ok) return;
    } catch { /* not listening yet */ }
    if (Date.now() > end) throw new Error(`timed out waiting for ${url}`);
    await sleep(100);
  }
}

let provider = null;
let rpc = null;
let browser = null;
const pageErrors = [];

try {
  provider = await startFakeProvider();
  const fakeClaude = writeFakeClaude();
  const offlinePort = await freePort();
  const offlineUrl = `http://127.0.0.1:${offlinePort}`;
  makeRepo();

  writeFileSync(configPath, [
    "[providers.claude-code]",
    'harness = "claude-code"',
    `binary = ${JSON.stringify(fakeClaude.scriptPath)}`,
    "",
    "[providers.openai-fake]",
    'kind = "openai"',
    `base_url = ${JSON.stringify(`${provider.url}/v1`)}`,
    'api_key_env = "E2E_OPENAI_KEY"',
    "",
    "[providers.anthropic-fake]",
    'kind = "anthropic"',
    `base_url = ${JSON.stringify(`${provider.url}/anthropic`)}`,
    'api_key_env = "E2E_ANTHROPIC_KEY"',
    "",
    "[providers.slow-fake]",
    'kind = "openai"',
    `base_url = ${JSON.stringify(`${provider.url}/slow/v1`)}`,
    'api_key_env = "E2E_SLOW_KEY"',
    "",
    "[providers.nokey-fake]",
    'kind = "openai"',
    `base_url = ${JSON.stringify(`${provider.url}/nokey/v1`)}`,
    'api_key_env = "E2E_NOKEY_KEY"',
    "",
    "[providers.offline-fake]",
    'kind = "openai"',
    `base_url = ${JSON.stringify(`${offlineUrl}/v1`)}`,
    'api_key_env = "E2E_OFFLINE_KEY"',
    "",
    "[roles.chat]",
    'models = ["openai-fake/alpha-model", "claude-code/sonnet"]',
    "",
  ].join("\n"));

  const baseEnv = { ...process.env };
  for (const name of [
    "FACTORY_GRAPH_CONFIG", "FACTORY_GRAPH_STATE", "FACTORY_GRAPH_SOCKET",
    "FACTORY_GRAPH_DEV_SOCKET", "FACTORY_GRAPH_DEV_PORT",
    "DBUS_SESSION_BUS_ADDRESS", "DBUS_SYSTEM_BUS_ADDRESS",
  ]) delete baseEnv[name];
  const isolatedEnv = {
    ...baseEnv,
    HOME: home,
    XDG_CONFIG_HOME: configRoot,
    XDG_STATE_HOME: stateXdg,
    XDG_CACHE_HOME: cacheRoot,
    XDG_DATA_HOME: dataRoot,
    XDG_RUNTIME_DIR: runtime,
    PATH: `${binDir}:${baseEnv.PATH ?? "/usr/bin:/bin"}`,
    PYTHONPATH: [join(rootDir, "src"), baseEnv.PYTHONPATH].filter(Boolean).join(":"),
  };

  spawnLogged("service", factoryGraph, [
    "--config", configPath,
    "--state-dir", stateDir,
    "--harness", "demo",
    "serve",
    "--socket", socketPath,
  ], { cwd: rootDir, env: isolatedEnv });

  rpc = await startRpc(socketPath);

  for (const [name, value] of [
    ["E2E_OPENAI_KEY", PAGE_KEYS.openai],
    ["E2E_ANTHROPIC_KEY", PAGE_KEYS.anthropic],
    ["E2E_SLOW_KEY", PAGE_KEYS.slow],
    ["E2E_OFFLINE_KEY", PAGE_KEYS.offline],
  ]) {
    await rpc.request("key.set", { name, value });
  }

  const providersList = await rpc.request("provider.list", {});
  const claudeInfo = providersList.providers.find((item) => item.id === "claude-code");
  assert.ok(claudeInfo, "claude-code provider is listed");
  assert.equal(claudeInfo.claude?.binary_exists, true, "fake claude binary exists");
  assert.equal(claudeInfo.claude?.signed_in, true, "fake claude reports signed in");

  const preset = await rpc.request("agent.get", { id: "product" });
  const customDoc = {
    ...preset.doc,
    id: "modelos-e2e",
    name: "Modelos E2E",
    description: "Prueba de modelos",
    models: ["openai-fake/legacy-model", "openai-fake/alpha-model"],
    escalation: [],
    prompt: null,
  };
  await rpc.request("agent.save", { doc: customDoc, base_hash: null });
  await rpc.request("agent.save", {
    doc: {
      ...customDoc,
      id: "modelos-e2e-unlisted",
      name: "No listado E2E",
      description: "Prueba de valor no listado",
      models: ["openai-fake/legacy-model", "openai-fake/alpha-model"],
    },
    base_hash: null,
  });

  const probed = await rpc.request("project.probe", { path: repo });
  const projectDoc = { ...probed.suggested, name: "Modelos E2E", mode: "manual", checks: [] };
  delete projectDoc.id;
  const added = await rpc.request("project.add", { doc: projectDoc });
  const projectId = added.doc.id;

  const devPort = await freePort();
  spawnLogged("vite", process.execPath, [
    join(uiDir, "node_modules", "vite", "bin", "vite.js"),
    "--host", "127.0.0.1",
    "--port", String(devPort),
    "--strictPort",
  ], {
    cwd: uiDir,
    env: {
      ...isolatedEnv,
      FACTORY_GRAPH_DEV_SOCKET: socketPath,
      FACTORY_GRAPH_DEV_PORT: String(devPort),
    },
  });
  const base = `http://127.0.0.1:${devPort}`;
  await waitHttp(base);

  browser = await chromium.launch({ executablePath: process.env.CHROMIUM ?? "/usr/bin/chromium" });
  const context = await browser.newContext({ viewport: { width: 1440, height: 900 } });
  const page = await context.newPage();
  page.setDefaultTimeout(20000);
  page.on("console", (message) => { if (message.type() === "error") pageErrors.push(message.text()); });
  page.on("pageerror", (error) => pageErrors.push(error.message));
  await page.addInitScript(() => {
    if (!localStorage.getItem("lang")) localStorage.setItem("lang", "es");
    if (!localStorage.getItem("theme")) localStorage.setItem("theme", "light");
  });

  const chatSetCalls = [];
  page.on("request", (request) => {
    if (request.method() !== "POST" || !request.url().endsWith("/__factory/rpc")) return;
    try {
      const body = JSON.parse(request.postData() ?? "{}");
      if (body.method === "chat.set_model") chatSetCalls.push(body.params);
    } catch { /* not json */ }
  });

  const shot = async (name) => {
    if (out) await page.screenshot({ path: join(out, `${name}.png`) });
  };

  const popupOpen = () => page.evaluate(() => [...document.querySelectorAll(".model-pop")].some((el) => el.matches(":popover-open")));
  const waitPopupOpen = () => until(async () => {
    const popup = page.locator(".model-pop:popover-open").first();
    return await popup.isVisible() ? popup : null;
  }, "model popup open");
  const waitPopupClosed = () => until(async () => !(await popupOpen()), "model popup closed");
  const waitFocused = (selector) => until(async () => await page.evaluate((sel) => document.activeElement?.matches(sel), selector), `focus on ${selector}`);
  const optionIds = async (popup) => (await popup.locator('[role="option"] .mono').allTextContents()).map((text) => text.trim());
  const waitOptionIds = async (popup, expected, exact = true) => {
    await until(async () => {
      const ids = await optionIds(popup);
      return exact ? JSON.stringify(ids) === JSON.stringify(expected) : expected.every((id) => ids.includes(id));
    }, `options ${exact ? JSON.stringify(expected) : expected.join(",")}`);
  };
  const waitStatus = async (popup, text) => {
    await until(async () => (await popup.locator(".model-status").innerText()).includes(text), `status ${text}`);
  };
  const waitStatusNot = async (popup, text) => {
    await until(async () => !(await popup.locator(".model-status").innerText()).includes(text), `status without ${text}`);
  };
  const optionWithId = (popup, id) => popup.locator('[role="option"]').filter({
    has: page.locator(".mono", { hasText: new RegExp(`^${escapeRegExp(id)}$`) }),
  });
  const openWithButton = async (button, keyboard = false) => {
    if (keyboard) {
      await button.focus();
      await page.keyboard.press("Enter");
    } else {
      await button.click();
    }
    const popup = await waitPopupOpen();
    await waitFocused("input.model-search");
    return popup;
  };
  const closeWithEsc = async (popup) => {
    await popup.locator("input.model-search").press("Escape");
    await waitPopupClosed();
  };
  const modelPicker = (n = 1) => page.locator(".agent-page .model-picker").nth(n - 1);
  const modelButton = (n = 1) => modelPicker(n).locator(".model-btn");
  const providerSelect = (n = 1) => modelPicker(n).locator("select");
  const buttonLabel = async (button) => (await button.innerText()).trim();
  const waitProviders = () => page.waitForFunction(() => {
    const select = document.querySelector(".agent-page .model-picker select");
    return select && [...select.options].some((option) => option.value === "openai-fake");
  });
  const waitChatProviders = () => page.waitForFunction(() => {
    const select = document.querySelector(".chat-model select");
    return select && [...select.options].some((option) => option.value === "offline-fake");
  });

  const agentUrl = `${base}#/agentes/modelos-e2e`;
  await page.goto(agentUrl);
  await page.reload();
  await page.locator(".agent-page .model-picker").nth(1).waitFor();
  await waitProviders();
  assert.equal(provider.state.requests.length, 0, "opening Agents does not contact providers");
  assert.equal(await buttonLabel(modelButton(1)), "legacy-model");

  // Saved value absent from the provider list stays first and selected; search then Esc changes nothing.
  let popup = await openWithButton(modelButton(1), true);
  await waitOptionIds(popup, ["alpha-model", "middle-model", "zeta-model"]);
  const firstOption = popup.locator('[role="option"]').first();
  assert.ok((await firstOption.innerText()).includes("No está en la lista del proveedor"));
  assert.ok((await firstOption.innerText()).includes("legacy-model"));
  assert.equal(await firstOption.getAttribute("aria-selected"), "true");
  const search = popup.locator("input.model-search");
  await search.fill("alpha");
  await waitOptionIds(popup, ["alpha-model"]);
  await search.press("Escape");
  await waitPopupClosed();
  await waitFocused("button.model-btn");
  assert.equal(await buttonLabel(modelButton(1)), "legacy-model", "Esc does not change the value");

  // Keyboard navigation: End, Home, Down, Enter; pick alpha-model.
  popup = await openWithButton(modelButton(1), true);
  await waitOptionIds(popup, ["alpha-model", "middle-model", "zeta-model"]);
  await page.keyboard.press("End");
  await until(async () => (await popup.locator('[role="option"][aria-selected="true"]').innerText()).includes("zeta-model"), "End selects zeta-model");
  await page.keyboard.press("Home");
  await until(async () => (await popup.locator('[role="option"][aria-selected="true"]').innerText()).includes("legacy-model"), "Home selects unlisted row");
  await page.keyboard.press("ArrowDown");
  await until(async () => (await popup.locator('[role="option"][aria-selected="true"]').innerText()).includes("alpha-model"), "ArrowDown selects alpha-model");
  await page.keyboard.press("Enter");
  await waitPopupClosed();
  assert.equal(await buttonLabel(modelButton(1)), "alpha-model");
  assert.equal(await modelButton(1).getAttribute("title"), "openai-fake/alpha-model");

  // Provider change empties the model and blocks Save; an Anthropic list re-enables it.
  await providerSelect(1).selectOption("anthropic-fake");
  await until(async () => (await buttonLabel(modelButton(1))) === "Elegí un modelo", "empty model after provider change");
  await page.getByText("Elegí un modelo en cada fila").waitFor();
  assert.equal(await page.getByRole("button", { name: "Guardar", exact: true }).isDisabled(), true);
  popup = await openWithButton(modelButton(1));
  await waitOptionIds(popup, ["claude-opus-5-6", "claude-sonnet-5-6"]);
  await waitStatusNot(popup, "Pidiendo la lista");
  const anthropicRequest = provider.state.requests.find((item) => item.path === "/anthropic/v1/models");
  assert.ok(anthropicRequest, "anthropic list requested");
  assert.equal(anthropicRequest.search, "?limit=1000");
  assert.equal(anthropicRequest.headers.authorization, `Bearer ${PAGE_KEYS.anthropic}`);
  assert.equal(anthropicRequest.headers["anthropic-version"], "2026-10-21");
  assert.ok((await popup.locator('[role="option"]').first().innerText()).includes("Claude Opus 5.6"));
  await popup.locator("input.model-search").fill("sonnet");
  await popup.locator("input.model-search").press("Enter");
  await waitPopupClosed();
  assert.equal(await buttonLabel(modelButton(1)), "Sonnet 5.6");
  assert.equal(await modelButton(1).getAttribute("title"), "anthropic-fake/claude-sonnet-5-6");
  assert.equal(await page.getByRole("button", { name: "Guardar", exact: true }).isDisabled(), false);
  assert.equal(await page.getByText("Elegí un modelo en cada fila").count(), 0);

  // OpenAI kind is alphabetical; embeddings are left out; search covers detail and words; Enter picks highlighted.
  popup = await openWithButton(modelButton(2));
  await waitOptionIds(popup, ["alpha-model", "middle-model", "zeta-model"]);
  const openaiRequest = provider.state.requests.find((item) => item.path === "/v1/models");
  assert.ok(openaiRequest, "openai list requested");
  assert.equal(openaiRequest.headers.authorization, `Bearer ${PAGE_KEYS.openai}`);
  assert.ok((await popup.locator('[role="option"]').first().innerText()).includes("Alpha Display"));
  await popup.locator("input.model-search").fill("DISPLAY zeta");
  await waitOptionIds(popup, ["zeta-model"]);
  await popup.locator("input.model-search").fill("model");
  await waitOptionIds(popup, ["alpha-model", "middle-model", "zeta-model"]);
  assert.equal(await optionWithId(popup, "alpha-model").getAttribute("aria-selected"), "true");
  await popup.locator("input.model-search").press("ArrowDown");
  await popup.locator("input.model-search").press("Enter");
  await waitPopupClosed();
  assert.equal(await buttonLabel(modelButton(2)), "middle-model", "Enter picks the highlighted row, not the raw text");

  // Typed id as the last row; accepted with Enter on that row.
  popup = await openWithButton(modelButton(2));
  await waitOptionIds(popup, ["alpha-model", "middle-model", "zeta-model"]);
  await popup.locator("input.model-search").fill("custom-model");
  await until(async () => (await popup.locator('[role="option"]').count()) === 1
    && (await popup.locator('[role="option"]').innerText()).includes('Usar "custom-model"'), "Use row");
  await popup.locator("input.model-search").press("Enter");
  await waitPopupClosed();
  assert.equal(await buttonLabel(modelButton(2)), "custom-model");
  assert.equal(await modelButton(2).getAttribute("title"), "openai-fake/custom-model");

  // Slow provider A leaves loading; provider B returns while A is still in flight.
  await providerSelect(2).selectOption("slow-fake");
  await until(async () => (await buttonLabel(modelButton(2))) === "Elegí un modelo", "empty model on slow provider");
  popup = await openWithButton(modelButton(2));
  await waitStatus(popup, "Pidiendo la lista");
  await until(async () => provider.state.slowStarted, "slow provider request started");
  assert.equal(provider.state.slowDone, false);
  await closeWithEsc(popup);
  await providerSelect(2).selectOption("openai-fake");
  await until(async () => (await buttonLabel(modelButton(2))) === "Elegí un modelo", "empty model back on openai");
  const fastStarted = Date.now();
  popup = await openWithButton(modelButton(2));
  await waitOptionIds(popup, ["alpha-model", "middle-model", "zeta-model"]);
  assert.ok(Date.now() - fastStarted < 1500, `fast provider was delayed: ${Date.now() - fastStarted} ms`);
  assert.equal(provider.state.slowDone, false, "slow provider was still pending when B answered");
  await closeWithEsc(popup);
  await until(async () => provider.state.slowDone, "slow provider finished", 10000);

  // No key: problem text, zero requests, typed model still works.
  await providerSelect(2).selectOption("nokey-fake");
  popup = await openWithButton(modelButton(2));
  await waitStatus(popup, "Falta la key de este proveedor. Cargala en Ajustes o escribí el modelo.");
  assert.equal(provider.state.requests.filter((item) => item.path === "/nokey/v1/models").length, 0, "no key sends no request");
  await popup.locator("input.model-search").fill("typed-ok");
  await popup.locator("input.model-search").press("Enter");
  await waitPopupClosed();
  assert.equal(await buttonLabel(modelButton(2)), "typed-ok");
  assert.equal(await modelButton(2).getAttribute("title"), "nokey-fake/typed-ok");

  // Unreachable provider: problem text and still usable typed row.
  await providerSelect(2).selectOption("offline-fake");
  popup = await openWithButton(modelButton(2));
  await waitStatus(popup, "No se pudo contactar al proveedor. Podés escribir el modelo.");
  await closeWithEsc(popup);
  await providerSelect(2).selectOption("openai-fake");
  popup = await openWithButton(modelButton(2));
  await waitOptionIds(popup, ["alpha-model", "middle-model", "zeta-model"]);
  await optionWithId(popup, "alpha-model").click();
  await waitPopupClosed();
  assert.equal(await buttonLabel(modelButton(2)), "alpha-model");

  // claude-code live list, fixed fallback on refresh, live again, and the short name of a pinned id.
  await providerSelect(2).selectOption("claude-code");
  await until(async () => (await buttonLabel(modelButton(2))) === "Elegí un modelo", "empty model on claude-code");
  popup = await openWithButton(modelButton(2));
  const liveClaudeIds = ["opus", "sonnet", "fable", "claude-opus-5-6", "claude-sonnet-5-6", "claude-fable-5-2"];
  await waitOptionIds(popup, liveClaudeIds);
  await waitStatusNot(popup, "Pidiendo la lista");
  assert.ok((await popup.locator('[role="option"]').first().innerText()).includes("claude-opus-5-6"));
  const claudeLines = readFileSync(fakeClaude.logPath, "utf8").trim().split("\n").map((line) => JSON.parse(line));
  const listCall = claudeLines.find((line) => line.argv.includes("--input-format"));
  assert.ok(listCall, "fake claude received the model listing call");
  for (const flag of [
    "-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
    "--restricted", "--strict-mcp-config", "--tools", "--no-session-persistence",
    "--disable-slash-commands", "--no-chrome",
  ]) {
    assert.ok(listCall.argv.includes(flag), `claude listing has ${flag}`);
  }
  assert.equal(listCall.argv[listCall.argv.indexOf("--tools") + 1], "");
  assert.deepEqual(JSON.parse(listCall.stdin.trim()), {
    type: "control_request", request_id: "1", request: { subtype: "initialize" },
  });
  writeFileSync(fakeClaude.modePath, "garbage");
  // Clear the cached live list so a failed fetch shows the fixed fallback list with its problem.
  await rpc.request("key.set", { name: "E2E_OPENAI_KEY", value: PAGE_KEYS.openai });
  await popup.getByRole("button", { name: "Actualizar" }).click();
  await waitStatus(popup, "Lista fija: Claude Code no devolvió la suya.");
  await waitStatus(popup, "El proveedor devolvió algo que no es una lista de modelos.");
  await waitOptionIds(popup, ["opus", "sonnet", "haiku", "fable", "claude-opus-5-6", "claude-sonnet-5-6", "claude-haiku-5-5", "claude-fable-5-2"]);
  writeFileSync(fakeClaude.modePath, "good");
  await popup.getByRole("button", { name: "Actualizar" }).click();
  await waitStatusNot(popup, "Lista fija: Claude Code no devolvió la suya.");
  await waitOptionIds(popup, liveClaudeIds);
  await optionWithId(popup, "claude-opus-5-6").click();
  await waitPopupClosed();
  assert.equal(await buttonLabel(modelButton(2)), "Opus 5.6");
  assert.equal(await modelButton(2).getAttribute("title"), "claude-code/claude-opus-5-6");
  assert.equal(await page.getByRole("button", { name: "Guardar", exact: true }).isDisabled(), false);
  await page.getByRole("button", { name: "Guardar", exact: true }).click();
  await page.waitForFunction(() => location.hash === "#/agentes");
  const savedAgent = await rpc.request("agent.get", { id: "modelos-e2e" });
  assert.deepEqual(savedAgent.doc.models, ["anthropic-fake/claude-sonnet-5-6", "claude-code/claude-opus-5-6"]);

  // Permissions offered by role: build write, qa verify, release/security/reviewer read only.
  for (const [id, expected] of [
    ["build", ["read", "verify", "write"]],
    ["qa", ["read", "verify"]],
    ["release", ["read"]],
    ["security", ["read"]],
    ["review", ["read"]],
  ]) {
    await page.goto(`${base}#/agentes/${id}`);
    await page.reload();
    const select = page.getByLabel("Qué puede hacer");
    await select.waitFor();
    assert.deepEqual(await select.locator("option").evaluateAll((options) => options.map((option) => option.value)), expected, `permissions for ${id}`);
  }

  // Chat: provider change empties; returning to the agent provider fills and saves its model;
  // one save per pick; nothing saves while empty.
  await page.goto(`${base}#/p/${projectId}`);
  await page.reload();
  await page.locator(".chat").waitFor();
  await page.waitForFunction(() => document.querySelector(".chat-model select")?.value === "openai-fake");
  await waitChatProviders();
  assert.ok((await page.locator(".chat-model").innerText()).includes("Predeterminado del agente de chat: openai-fake/alpha-model"));
  assert.equal(await buttonLabel(page.locator(".chat-model .model-btn")), "alpha-model");
  assert.equal(provider.state.requests.filter((item) => item.path === "/nokey/v1/models").length, 0);
  chatSetCalls.length = 0;

  await page.locator(".chat-model select").selectOption("claude-code");
  await until(async () => (await buttonLabel(page.locator(".chat-model .model-btn"))) === "Elegí un modelo", "chat empties on other provider");
  await page.locator(".chat-form textarea").fill("hola");
  assert.equal(await page.locator('.chat-form button[type="submit"]').isDisabled(), true, "cannot send without a model");
  await page.waitForTimeout(300);
  assert.equal(chatSetCalls.length, 0, "provider change to another provider does not save");
  await page.locator(".chat-form textarea").fill("");

  await page.locator(".chat-model select").selectOption("openai-fake");
  await until(async () => (await buttonLabel(page.locator(".chat-model .model-btn"))) === "alpha-model", "chat fills agent default");
  await until(async () => chatSetCalls.length === 1, "chat saves the agent default once");
  assert.equal(chatSetCalls[0].model, "openai-fake/alpha-model");
  const thread = await until(async () => {
    const listing = await rpc.request("chat.threads", { project_id: projectId });
    const found = listing.threads.find((item) => item.model === "openai-fake/alpha-model");
    return found ?? null;
  }, "chat thread with agent default model");
  await page.waitForTimeout(300);
  assert.equal(chatSetCalls.length, 1, "provider change saved once");

  await page.locator(".chat-model select").selectOption("claude-code");
  await until(async () => (await buttonLabel(page.locator(".chat-model .model-btn"))) === "Elegí un modelo", "chat empties again");
  await page.waitForTimeout(300);
  assert.equal(chatSetCalls.length, 1, "empty provider change does not save");
  popup = await openWithButton(page.locator(".chat-model .model-btn"));
  await waitOptionIds(popup, liveClaudeIds);
  await waitStatusNot(popup, "Pidiendo la lista");
  await popup.locator("input.model-search").fill("sonnet");
  await popup.locator("input.model-search").press("Enter");
  await waitPopupClosed();
  assert.equal(await buttonLabel(page.locator(".chat-model .model-btn")), "Sonnet");
  await until(async () => chatSetCalls.length === 2, "chat saves once on pick");
  assert.equal(chatSetCalls[1].model, "claude-code/sonnet");
  await until(async () => {
    const listing = await rpc.request("chat.threads", { project_id: projectId });
    return listing.threads.find((item) => item.id === thread.id)?.model === "claude-code/sonnet";
  }, "thread model saved on pick");
  await page.waitForTimeout(300);
  assert.equal(chatSetCalls.length, 2, "one save per pick");

  // Back to the chat agent's own provider after another one: fills and saves, once.
  await page.locator(".chat-model select").selectOption("openai-fake");
  await until(async () => (await buttonLabel(page.locator(".chat-model .model-btn"))) === "alpha-model", "chat fills agent default again");
  await until(async () => chatSetCalls.length === 3, "chat saves agent default on return");
  assert.equal(chatSetCalls[2].model, "openai-fake/alpha-model");
  await page.waitForTimeout(300);
  assert.equal(chatSetCalls.length, 3, "returning to the agent provider saved once");

  // Both languages and themes for the dropdowns and every requested state with OUTDIR.
  const unlistedAgentUrl = `${base}#/agentes/modelos-e2e-unlisted`;
  const projectUrl = `${base}#/p/${projectId}`;
  const chatButton = () => page.locator(".chat-model .model-btn");
  const chatSelect = () => page.locator(".chat-model select");
  const waitFirstOption = (popup, text) => until(async () => {
    const options = popup.locator('[role="option"]');
    await options.first().waitFor();
    return (await options.first().innerText()).includes(text);
  }, `first option ${text}`);
  for (const [lang, theme] of [["es", "light"], ["es", "dark"], ["en", "light"], ["en", "dark"]]) {
    await page.evaluate(({ lang, theme }) => {
      localStorage.setItem("lang", lang);
      localStorage.setItem("theme", theme);
    }, { lang, theme });
    const labels = lang === "es"
      ? {
        choose: "Elegí un modelo",
        search: "Buscar o escribir un modelo",
        refresh: "Actualizar",
        chatModel: "Modelo del chat",
        unlisted: "No está en la lista del proveedor",
        loading: "Pidiendo la lista",
        nokey: "Falta la key de este proveedor. Cargala en Ajustes o escribí el modelo.",
        offline: "No se pudo contactar al proveedor. Podés escribir el modelo.",
      }
      : {
        choose: "Choose a model",
        search: "Search or type a model",
        refresh: "Refresh",
        chatModel: "Chat model",
        unlisted: "Not in the provider's list",
        loading: "Getting the list",
        nokey: "This provider has no key. Add it in Settings or type the model.",
        offline: "Could not reach the provider. You can type the model.",
      };

    await page.goto(agentUrl);
    await page.reload();
    await page.locator(".agent-page .model-picker").nth(1).waitFor();
    await waitProviders();
    assert.equal(await buttonLabel(modelButton(1)), "Sonnet 5.6");
    await providerSelect(1).selectOption("nokey-fake");
    await until(async () => (await buttonLabel(modelButton(1))) === labels.choose, `choose label in ${lang}/${theme}`);
    await page.reload();
    await page.locator(".agent-page .model-picker").nth(1).waitFor();
    await waitProviders();

    // Agents list.
    popup = await openWithButton(modelButton(1));
    await waitOptionIds(popup, ["claude-opus-5-6", "claude-sonnet-5-6"]);
    await waitStatusNot(popup, labels.loading);
    assert.equal(await popup.locator("input.model-search").getAttribute("placeholder"), labels.search);
    assert.equal(await popup.getByRole("button", { name: labels.refresh }).count(), 1);
    await shot(`agents-list-${lang}-${theme}`);
    await closeWithEsc(popup);

    // Agents unlisted saved value.
    await page.goto(unlistedAgentUrl);
    await page.reload();
    await page.locator(".agent-page .model-picker").nth(1).waitFor();
    await waitProviders();
    assert.equal(await buttonLabel(modelButton(1)), "legacy-model");
    popup = await openWithButton(modelButton(1));
    await waitOptionIds(popup, ["alpha-model", "middle-model", "zeta-model"]);
    await waitStatusNot(popup, labels.loading);
    await waitFirstOption(popup, labels.unlisted);
    const unlistedRow = popup.locator('[role="option"]').first();
    assert.ok((await unlistedRow.innerText()).includes("legacy-model"));
    assert.equal(await unlistedRow.getAttribute("aria-selected"), "true");
    await shot(`agents-unlisted-${lang}-${theme}`);
    await closeWithEsc(popup);

    // Agents loading: clear the slow provider cache first.
    await page.goto(agentUrl);
    await page.reload();
    await page.locator(".agent-page .model-picker").nth(1).waitFor();
    await waitProviders();
    await rpc.request("key.set", { name: "E2E_SLOW_KEY", value: PAGE_KEYS.slow });
    await providerSelect(2).selectOption("slow-fake");
    await until(async () => (await buttonLabel(modelButton(2))) === labels.choose, "slow provider empties row");
    popup = await openWithButton(modelButton(2));
    await waitStatus(popup, labels.loading);
    await shot(`agents-loading-${lang}-${theme}`);
    await closeWithEsc(popup);

    // Agents no key.
    await page.goto(agentUrl);
    await page.reload();
    await page.locator(".agent-page .model-picker").nth(1).waitFor();
    await waitProviders();
    await providerSelect(2).selectOption("nokey-fake");
    popup = await openWithButton(modelButton(2));
    await waitStatus(popup, labels.nokey);
    await shot(`agents-nokey-${lang}-${theme}`);
    await closeWithEsc(popup);

    // Agents offline.
    await page.goto(agentUrl);
    await page.reload();
    await page.locator(".agent-page .model-picker").nth(1).waitFor();
    await waitProviders();
    await providerSelect(2).selectOption("offline-fake");
    popup = await openWithButton(modelButton(2));
    await waitStatus(popup, labels.offline);
    await shot(`agents-offline-${lang}-${theme}`);
    await closeWithEsc(popup);

    // Chat list.
    await page.goto(projectUrl);
    await page.reload();
    await page.locator(".chat").waitFor();
    await page.waitForFunction((providerId) => document.querySelector(".chat-model select")?.value === providerId, "openai-fake");
    assert.equal(await page.locator(".chat-model .field-label").innerText(), labels.chatModel);
    assert.equal(await buttonLabel(chatButton()), "alpha-model");
    popup = await openWithButton(chatButton());
    await waitOptionIds(popup, ["alpha-model", "middle-model", "zeta-model"]);
    await waitStatusNot(popup, labels.loading);
    assert.equal(await popup.locator("input.model-search").getAttribute("placeholder"), labels.search);
    assert.equal(await popup.getByRole("button", { name: labels.refresh }).count(), 1);
    await shot(`chat-list-${lang}-${theme}`);
    await closeWithEsc(popup);

    // Chat unlisted saved value.
    await rpc.request("chat.set_model", { thread_id: thread.id, model: "openai-fake/legacy-model" });
    await page.goto(projectUrl);
    await page.reload();
    await page.locator(".chat").waitFor();
    await page.waitForFunction(() => {
      const button = document.querySelector(".chat-model .model-btn");
      return button && button.textContent?.includes("legacy-model");
    });
    popup = await openWithButton(chatButton());
    await waitOptionIds(popup, ["alpha-model", "middle-model", "zeta-model"]);
    await waitStatusNot(popup, labels.loading);
    await waitFirstOption(popup, labels.unlisted);
    const chatUnlistedRow = popup.locator('[role="option"]').first();
    assert.ok((await chatUnlistedRow.innerText()).includes("legacy-model"));
    assert.equal(await chatUnlistedRow.getAttribute("aria-selected"), "true");
    await shot(`chat-unlisted-${lang}-${theme}`);
    await closeWithEsc(popup);
    await rpc.request("chat.set_model", { thread_id: thread.id, model: "openai-fake/alpha-model" });

    // Chat loading: clear the slow provider cache first.
    await page.goto(projectUrl);
    await page.reload();
    await page.locator(".chat").waitFor();
    await page.waitForFunction((providerId) => document.querySelector(".chat-model select")?.value === providerId, "openai-fake");
    await waitChatProviders();
    await rpc.request("key.set", { name: "E2E_SLOW_KEY", value: PAGE_KEYS.slow });
    await chatSelect().selectOption("slow-fake");
    await until(async () => (await buttonLabel(chatButton())) === labels.choose, "chat slow provider empties");
    popup = await openWithButton(chatButton());
    await waitStatus(popup, labels.loading);
    await shot(`chat-loading-${lang}-${theme}`);
    await closeWithEsc(popup);

    // Chat no key.
    await page.goto(projectUrl);
    await page.reload();
    await page.locator(".chat").waitFor();
    await page.waitForFunction((providerId) => document.querySelector(".chat-model select")?.value === providerId, "openai-fake");
    await waitChatProviders();
    await chatSelect().selectOption("nokey-fake");
    popup = await openWithButton(chatButton());
    await waitStatus(popup, labels.nokey);
    await shot(`chat-nokey-${lang}-${theme}`);
    await closeWithEsc(popup);

    // Chat offline.
    await page.goto(projectUrl);
    await page.reload();
    await page.locator(".chat").waitFor();
    await page.waitForFunction((providerId) => document.querySelector(".chat-model select")?.value === providerId, "openai-fake");
    await waitChatProviders();
    await chatSelect().selectOption("offline-fake");
    popup = await openWithButton(chatButton());
    await waitStatus(popup, labels.offline);
    await shot(`chat-offline-${lang}-${theme}`);
    await closeWithEsc(popup);
  }

  assert.deepEqual(pageErrors, [], "no browser console or page errors");
  console.log(`models ok ${scratch}`);
} catch (error) {
  if (pageErrors.length) console.error("page errors:", pageErrors);
  for (const [name, path] of logs) {
    if (existsSync(path)) {
      const text = readFileSync(path, "utf8");
      if (text.trim()) console.error(`${name} log (${path}):\n${text.slice(-4000)}`);
    }
  }
  console.error(error);
  process.exitCode = 1;
} finally {
  try { await browser?.close(); } catch { /* already closed */ }
  rpc?.close();
  for (const entry of processes.reverse()) await stopProcess(entry.child);
  try { await provider?.close(); } catch { /* already closed */ }
}
