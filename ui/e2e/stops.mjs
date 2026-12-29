// Drives a stopped ticket: why it stopped and the one button that fixes it, with the demo harness and the real sandbox.
// Usage: node e2e/stops.mjs [OUTDIR]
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
const scratch = mkdtempSync(join(baseTmp, "stops-e2e-"));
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

writeFileSync(configPath, "");

const gitEnv = { ...process.env, GIT_CONFIG_GLOBAL: "/dev/null", GIT_CONFIG_SYSTEM: "/dev/null" };
const git = (...args) => execFileSync("git", ["-C", repo, ...args], { env: gitEnv, encoding: "utf8" }).trim();
git("init", "-q", "-b", "main");
writeFileSync(join(repo, "README.md"), "# Stops E2E\n");
writeFileSync(join(repo, "pyproject.toml"), '[project]\nname = "demo"\nversion = "0"\nrequires-python = ">=3.9"\ndependencies = []\n');
execFileSync("uv", ["lock", "--offline", "--quiet"], { cwd: repo });
git("add", "-A");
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
  const doc = { ...probed.suggested, name: "Stops E2E", mode: "auto", checks: [], check_timeout_s: 10 };
  delete doc.id;
  const projectId = (await rpcOk("project.add", { doc })).doc.id;
  const project = async () => (await rpcOk("project.list", {})).projects.find((p) => p.doc.id === projectId);
  const setChecks = async (checks) => {
    const now = await project();
    await rpcOk("project.update", { doc: { ...now.doc, checks }, base_hash: now.hash });
  };
  const ticket = async (title) => {
    const made = await rpcOk("ticket.create", {
      project_id: projectId, template: "free", title, fields: { description: title },
      priority: "normal", assumptions: [], answers: [], start: true,
    });
    return made.id;
  };
  const reach = (id, state) => until(async () => {
    const detail = await rpcOk("ticket.get", { id });
    if (detail.ticket.state === state) return detail;
    if (["failed", "done"].includes(detail.ticket.state)) throw new Error(`${id} ended as ${detail.ticket.state}: ${detail.ticket.error}`);
    return null;
  }, `${id} to be ${state}`, 90000);
  const open = async (id) => {
    await page.goto(`${base}#/p/${projectId}/t/${id}`);
    await page.reload();
    await page.waitForSelector(".call");
  };
  const builds = (detail) => detail.runs.filter((run) => run.role === "build").length;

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

  const shoot = async (name) => {
    if (!out) return;
    for (const [lang, theme] of [["es", "light"], ["es", "dark"], ["en", "light"], ["en", "dark"]]) {
      await setLang(lang);
      await setTheme(theme);
      await page.waitForTimeout(250);
      await page.screenshot({ path: join(out, `${name}-${lang}-${theme}.png`), fullPage: true });
    }
    await setLang("es");
    await setTheme("light");
  };
  const fix = page.getByRole("button", { name: "Arreglar y seguir" });

  // 1. The dependencies are missing: nothing was built, one press downloads them and the ticket ends by itself.
  await setChecks(["test -d $HOME/.cache/uv || { echo 'error: Temporary failure in name resolution'; exit 1; }"]);
  const deps = await ticket("Sumar un saludo");
  const others = [await ticket("Sumar una despedida"), await ticket("Sumar un título")];
  for (const id of [deps, ...others]) assert.equal(builds(await reach(id, "needs_you")), 0, "no build was spent");
  await open(deps);
  await page.getByText("Los checks no pueden correr acá").waitFor();
  await page.locator(".stop-command", { hasText: "uv sync --frozen" }).waitFor();
  await shoot("dependencies");
  // The project changes while they wait: the open card says so, and still asks for the download.
  await setChecks(["test -d $HOME/.cache/uv || { echo 'getaddrinfo ENOTFOUND pypi.org'; exit 1; }"]);
  await page.getByText("El proyecto cambió después de esta parada").waitFor();
  await page.locator(".stop-command", { hasText: "ENOTFOUND" }).waitFor();
  await shoot("project-changed");
  // One press for the three: the others have the same lock files and go on by themselves.
  await fix.click();
  for (const id of [deps, ...others]) await reach(id, "done");
  const looked = await Promise.all([deps, ...others].map((id) => rpcOk("ticket.get", { id })));
  assert.equal(looked.flatMap((d) => d.runs).filter((run) => run.node === "diagnose").length, 1, "one diagnosis for the three");

  // 2. The time limit, and a faster check that the agent proposes. The project keeps it.
  await setChecks(["sleep 30 # [faster]"]);
  const slow = await ticket("Cambiar el título");
  await reach(slow, "needs_you");
  await open(slow);
  await page.locator(".stop-command", { hasText: "test -f README.md" }).waitFor();
  await page.getByText("Qué queda sin probar, según el agente: Ya no se corren las pruebas lentas.").waitFor();
  await shoot("faster-check");
  await fix.click();
  await reach(slow, "done");
  assert.deepEqual((await project()).doc.checks, ["test -f README.md"]);

  // 3. The agent cannot say why: the card says so, keeps the change that is certain, and looks again on request.
  await setChecks(["sleep 31 # [nodiagnosis]"]);
  const unknown = await ticket("Otra cosa");
  await reach(unknown, "needs_you");
  await open(unknown);
  await page.getByText("Un agente intentó buscar el motivo y no pudo").waitFor();
  await page.getByText("de 10 s a 30 s").waitFor();
  await shoot("no-diagnosis");
  const before = (await rpcOk("ticket.get", { id: unknown })).ticket.question.interrupt_id;
  await page.getByRole("button", { name: "Buscar el motivo de nuevo" }).click();
  await until(async () => {
    const now = (await rpcOk("ticket.get", { id: unknown })).ticket;
    return now.state === "needs_you" && now.question.interrupt_id !== before;
  }, "a second look");
  const stale = await rpc("ticket.fix", { id: unknown, interrupt_id: before });
  assert.ok(stale.error, "an old card fixes nothing");
  await rpcOk("ticket.cancel", { id: unknown });

  // 4. The round limit explains itself and offers an instruction for the agent.
  await setChecks(["test -f nunca"]);
  const rounds = await ticket("Algo imposible");
  await reach(rounds, "needs_you");
  await open(rounds);
  await page.getByText("Se acabaron las vueltas de construcción").waitFor();
  await page.locator(".stop-command", { hasText: "Follow the ticket step by step" }).waitFor();
  await shoot("round-limit");
  await page.getByText("Prefiero responder otra cosa").click();
  await page.getByRole("button", { name: "Dar otra tanda" }).waitFor();
  await rpcOk("ticket.cancel", { id: rounds });
  if (out) {
    await page.goto(`${base}#/p/${projectId}/ajustes`);
    await page.waitForTimeout(500);
  }
  assert.deepEqual(pageErrors, [], "no browser console or page errors");
  console.log(`stops ok ${scratch}`);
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
