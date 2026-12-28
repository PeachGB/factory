// Drives the Usage tab's account section with fake claude executables and the demo harness.
// Usage: node e2e/quota.mjs [OUTDIR]
// Starts its own service and Vite dev server in temporary folders and stops both by pid.
import assert from "node:assert/strict";
import { execFileSync, spawn } from "node:child_process";
import { chmodSync, closeSync, existsSync, mkdirSync, mkdtempSync, openSync, readFileSync, writeFileSync } from "node:fs";
import { createServer } from "node:http";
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

const sleep = (ms) => new Promise((done) => setTimeout(done, ms));
async function until(predicate, what, timeout = 60000, step = 50) {
  const end = Date.now() + timeout;
  for (;;) {
    const found = await predicate();
    if (found) return found;
    if (Date.now() > end) throw new Error(`timed out waiting for ${what}`);
    await sleep(step);
  }
}

const baseTmp = existsSync("/tmp/opencode") ? "/tmp/opencode" : tmpdir();
const scratch = mkdtempSync(join(baseTmp, "quota-e2e-"));
const home = join(scratch, "home");
const configRoot = join(scratch, "config");
const stateXdg = join(scratch, "state-xdg");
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

function freePort() {
  return new Promise((resolvePort, fail) => {
    const server = createServer();
    server.once("error", fail);
    server.listen(0, "127.0.0.1", () => {
      const { port } = server.address();
      server.close((error) => (error ? fail(error) : resolvePort(port)));
    });
  });
}

function writeFakeClaude(name, limits) {
  const scriptPath = join(binDir, name);
  const logPath = join(scratch, `${name}.jsonl`);
  const script = `#!${process.execPath}
const fs = require("node:fs");
const argv = process.argv.slice(2);
if (argv.includes("auth")) {
  console.log(JSON.stringify({ loggedIn: true, authMethod: "claude.ai" }));
  process.exit(0);
}
try { fs.appendFileSync(${JSON.stringify(logPath)}, JSON.stringify({ argv }) + "\\n"); } catch {}
const hours = (n) => new Date(Date.now() + n * 3600 * 1000).toISOString();
console.log(JSON.stringify({ type: "system", subtype: "init", session_id: "FAKE_SESSION" }));
console.log(JSON.stringify({
  type: "assistant",
  message: { content: [{ type: "text", text: "Uso de la cuenta" }] },
  usage_report: {
    session: { total_cost_usd: 0 },
    rate_limits: {
      limits: ${JSON.stringify(limits)}.map((row) => ({
        ...row,
        resets_at: hours(row.hours),
      })),
    },
  },
}));
console.log(JSON.stringify({ type: "result", result: "ok", session_id: "FAKE_SESSION" }));
`;
  writeFileSync(scriptPath, script);
  chmodSync(scriptPath, 0o755);
  return { scriptPath, logPath };
}

const good = writeFakeClaude("claude-good", [
  { kind: "session", group: "session", percent: 42, hours: 3, scope: null, severity: "normal", is_active: true },
  { kind: "weekly_all", group: "weekly", percent: 68, hours: 72, scope: null, severity: "warning", is_active: false },
]);
const limit = writeFakeClaude("claude-limit", [
  { kind: "session", group: "session", percent: 75, hours: 2, scope: null, severity: "normal", is_active: true },
  { kind: "weekly_all", group: "weekly", percent: 100, hours: 48, scope: null, severity: "critical", is_active: false },
]);

const roleModels = {
  lead: "claude-good/opus",
  architect: "claude-good/opus",
  review: "claude-good/opus",
  security: "claude-good/opus",
  build: "claude-limit/opus",
  release: "claude-limit/opus",
  qa: "native-other/model",
  product: "claude-good/opus",
  design: "claude-good/opus",
  chat: "claude-good/opus",
  intake: "claude-good/opus",
};
writeFileSync(configPath, [
  "[providers.claude-good]",
  'harness = "claude-code"',
  `binary = ${JSON.stringify(good.scriptPath)}`,
  "",
  "[providers.claude-limit]",
  'harness = "claude-code"',
  `binary = ${JSON.stringify(limit.scriptPath)}`,
  "",
  "[providers.native-other]",
  'kind = "openai"',
  'base_url = "https://example.com/v1"',
  'api_key_env = "E2E_OTHER_KEY"',
  "",
  ...Object.entries(roleModels).flatMap(([role, model]) => [
    `[roles.${role}]`,
    `models = [${JSON.stringify(model)}]`,
    ...(role === "build" ? ["escalation = []"] : []),
    "",
  ]),
].join("\n"));

const gitEnv = { ...process.env, GIT_CONFIG_GLOBAL: "/dev/null", GIT_CONFIG_SYSTEM: "/dev/null" };
const git = (...args) => execFileSync("git", ["-C", repo, ...args], { env: gitEnv, encoding: "utf8" }).trim();
git("init", "-q", "-b", "main");
writeFileSync(join(repo, "README.md"), "# Quota E2E\n");
git("add", "README.md");
git("-c", "user.name=U", "-c", "user.email=u@example.invalid", "commit", "-qm", "Base");

const processes = [];
const logs = new Map();
function spawnLogged(name, command, args, options) {
  const logPath = join(scratch, `${name}.log`);
  const fd = openSync(logPath, "a");
  const child = spawn(command, args, { ...options, stdio: ["ignore", fd, fd], detached: true });
  closeSync(fd);
  logs.set(name, logPath);
  processes.push({ name, child });
  return child;
}
async function stopProcess(child) {
  if (!child || child.exitCode !== null) return;
  try { process.kill(-child.pid, "SIGTERM"); } catch { try { child.kill("SIGTERM"); } catch { /* gone */ } }
  await new Promise((done) => {
    if (child.exitCode !== null) return done();
    const timer = setTimeout(done, 3000);
    child.once("exit", () => { clearTimeout(timer); done(); });
  });
  if (child.exitCode === null) {
    try { process.kill(-child.pid, "SIGKILL"); } catch { try { child.kill("SIGKILL"); } catch { /* gone */ } }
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

let browser = null;
let page = null;
const pageErrors = [];
const usageCalls = [];

try {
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
    PATH: baseEnv.PATH ?? "/usr/bin:/bin",
    PYTHONPATH: [join(rootDir, "src"), baseEnv.PYTHONPATH].filter(Boolean).join(":"),
    FACTORY_GRAPH_DEMO_DELAY_MS: "10",
  };
  spawnLogged("service", factoryGraph, [
    "--config", configPath,
    "--state-dir", stateDir,
    "--harness", "demo",
    "serve",
    "--socket", socketPath,
  ], { cwd: rootDir, env: isolatedEnv });
  await until(() => existsSync(socketPath), "service socket", 20000);

  const devPort = await freePort();
  spawnLogged("vite", process.execPath, [
    join(uiDir, "node_modules", "vite", "bin", "vite.js"),
    "--host", "127.0.0.1",
    "--port", String(devPort),
    "--strictPort",
  ], {
    cwd: uiDir,
    env: { ...isolatedEnv, FACTORY_GRAPH_DEV_SOCKET: socketPath, FACTORY_GRAPH_DEV_PORT: String(devPort) },
  });
  const base = `http://127.0.0.1:${devPort}`;
  await waitHttp(base);

  browser = await chromium.launch({ executablePath: process.env.CHROMIUM ?? "/usr/bin/chromium" });
  page = await browser.newPage({ viewport: { width: 1440, height: 1000 } });
  page.setDefaultTimeout(20000);
  page.on("console", (message) => { if (message.type() === "error") pageErrors.push(message.text()); });
  page.on("pageerror", (error) => pageErrors.push(error.message));
  page.on("request", (request) => {
    if (request.method() !== "POST" || !request.url().endsWith("/__factory/rpc")) return;
    try {
      const body = JSON.parse(request.postData() ?? "{}");
      if (body.method === "provider.usage") usageCalls.push(body.params);
    } catch { /* not json */ }
  });
  await page.addInitScript(() => {
    if (!localStorage.getItem("lang")) localStorage.setItem("lang", "es");
    if (!localStorage.getItem("theme")) localStorage.setItem("theme", "light");
  });
  await page.goto(base);
  await page.waitForSelector(".shell, .gate");

  const rpc = (method, params) => page.evaluate(async ({ method, params }) => {
    const token = document.querySelector('meta[name="factory-dev-token"]')?.getAttribute("content") ?? "";
    const answer = await fetch("/__factory/rpc", {
      method: "POST", headers: { "content-type": "application/json", "x-factory-token": token },
      body: JSON.stringify({ method, params }),
    });
    return answer.json();
  }, { method, params });
  const rpcOk = async (method, params) => {
    const answer = await rpc(method, params);
    assert.equal(answer.error ?? null, null, `${method}: ${JSON.stringify(answer.error)}`);
    return answer.result;
  };

  await until(async () => {
    try {
      const answer = await rpc("provider.list", {});
      return !answer.error;
    } catch { return false; }
  }, "service ready", 20000);

  const probed = await rpcOk("project.probe", { path: repo });
  const projectDoc = { ...probed.suggested, name: "Quota E2E", mode: "auto", checks: [] };
  delete projectDoc.id;
  const projectId = (await rpcOk("project.add", { doc: projectDoc })).doc.id;
  const created = await rpcOk("ticket.create", {
    project_id: projectId, template: "feature", title: "Uso de la cuenta",
    fields: { description: "Un ticket para ver el uso de la cuenta." },
    priority: "normal", assumptions: [], answers: [], start: true,
  });
  const ticketId = created.id;
  await until(async () => {
    const detail = await rpcOk("ticket.get", { id: ticketId });
    return detail.ticket.state === "done" ? detail : null;
  }, "ticket done", 60000);

  const detail = await rpcOk("ticket.get", { id: ticketId });
  assert.ok(detail.runs.some((run) => run.usage.some((u) => u.model.startsWith("claude-good/"))));
  assert.ok(detail.runs.some((run) => run.usage.some((u) => u.model.startsWith("claude-limit/"))));
  assert.ok(detail.runs.some((run) => run.usage.some((u) => u.model.startsWith("native-other/"))));

  await page.goto(`${base}#/p/${projectId}/t/${ticketId}`);
  await page.reload();
  await page.waitForSelector(".segments");
  await page.waitForTimeout(300);
  assert.equal(usageCalls.length, 0, "account usage is not asked for before the tab opens");

  await page.getByRole("button", { name: "Consumo" }).click();
  await page.locator(".account-usage").waitFor();
  await until(async () => (await page.locator(".account-provider").count()) === 3, "three provider cards");
  await page.locator(".account-provider", { hasText: "claude-good" }).getByText("42%").waitFor();
  await page.locator(".account-provider", { hasText: "claude-limit" }).getByText("límite alcanzado").waitFor();
  await page.locator(".account-provider", { hasText: "native-other" }).getByText("No disponible para este proveedor").waitFor();
  assert.ok(usageCalls.length >= 3, "provider.usage was asked for once the tab opened");
  assert.deepEqual(new Set(usageCalls.map((call) => call.id)), new Set(["claude-good", "claude-limit", "native-other"]));

  const goodLines = () => readFileSync(good.logPath, "utf8").trim().split("\n").filter(Boolean).length;
  const limitLines = () => readFileSync(limit.logPath, "utf8").trim().split("\n").filter(Boolean).length;
  assert.equal(goodLines(), 1, "claude-good was read once");
  assert.equal(limitLines(), 1, "claude-limit was read once");
  await page.locator(".account-provider", { hasText: "claude-good" }).getByRole("button", { name: /claude-good/ }).click();
  await until(async () => goodLines() === 2, "refresh reads claude-good again");

  const setLang = async (lang) => {
    await page.evaluate(async (value) => {
      localStorage.setItem("lang", value);
      const mod = await import("/src/text/index.ts");
      mod.setLang(value);
    }, lang);
  };
  const setTheme = async (theme) => {
    await page.evaluate(async (value) => {
      localStorage.setItem("theme", value);
      const mod = await import("/src/app/theme.ts");
      mod.applyTheme(value);
    }, theme);
  };

  for (const [lang, theme] of [["es", "light"], ["es", "dark"], ["en", "light"], ["en", "dark"]]) {
    await setLang(lang);
    await setTheme(theme);
    const title = lang === "es" ? "Uso de la cuenta" : "Account usage";
    await page.locator(".account-usage h2").getByText(title, { exact: true }).waitFor();
    if (lang === "es") {
      await page.locator(".account-usage").getByText("Estos límites son de la cuenta, no de este ticket.").waitFor();
      await page.locator(".account-provider", { hasText: "claude-good" }).getByText("5 horas").waitFor();
      await page.locator(".account-provider", { hasText: "claude-good" }).getByText("Semana").waitFor();
      await page.locator(".account-provider", { hasText: "claude-limit" }).getByText("límite alcanzado").waitFor();
      await page.locator(".account-provider", { hasText: "native-other" }).getByText("No disponible para este proveedor").waitFor();
    } else {
      await page.locator(".account-usage").getByText("These limits belong to the account, not to this ticket.").waitFor();
      await page.locator(".account-provider", { hasText: "claude-good" }).getByText("5 hours").waitFor();
      await page.locator(".account-provider", { hasText: "claude-good" }).getByText("Week").waitFor();
      await page.locator(".account-provider", { hasText: "claude-limit" }).getByText("limit reached").waitFor();
      await page.locator(".account-provider", { hasText: "native-other" }).getByText("Not available for this provider").waitFor();
    }
    await page.waitForTimeout(120);
    if (out) await page.locator(".ticket-tab").screenshot({ path: join(out, `quota-${lang}-${theme}.png`) });
  }

  assert.deepEqual(pageErrors, [], "no browser console or page errors");
  console.log(`quota ok ${scratch}`);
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
  for (const entry of processes.reverse()) await stopProcess(entry.child);
}
