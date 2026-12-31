// Drives the split state and the subdivide pipeline against a scratch demo service.
// Usage: node e2e/split.mjs [OUTDIR]
// Starts its own `--harness demo` service and Vite dev server in fresh temporary folders and stops both by pid.
import assert from "node:assert/strict";
import { execFileSync, spawn } from "node:child_process";
import { closeSync, existsSync, mkdirSync, mkdtempSync, openSync, readFileSync, writeFileSync } from "node:fs";
import { createServer } from "node:http";
import { connect } from "node:net";
import { tmpdir } from "node:os";
import { dirname, isAbsolute, join, relative, resolve } from "node:path";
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

const baseTmp = existsSync("/tmp/opencode") ? "/tmp/opencode" : tmpdir();
const scratch = mkdtempSync(join(baseTmp, "split-e2e-"));
const scratchRoot = resolve(scratch);
const home = join(scratch, "home");
const configRoot = join(scratch, "config");
const stateXdg = join(scratch, "state-xdg");
const runtime = join(scratch, "run");
const cacheRoot = join(scratch, "cache");
const dataRoot = join(scratch, "data");
const stateDir = join(dataRoot, "state");
const repo = join(scratch, "repo");
for (const path of [home, configRoot, stateXdg, runtime, cacheRoot, dataRoot, stateDir, repo]) {
  mkdirSync(path, { recursive: true, mode: 0o700 });
}
const socketPath = join(runtime, "api.sock");
const sleep = (ms) => new Promise((done) => setTimeout(done, ms));
const MEMORY_LIMIT = String(8 * 1024 * 1024 * 1024);

function assertInsideScratch(path) {
  const target = resolve(path);
  const rel = relative(scratchRoot, target);
  assert.ok(rel !== "" && !rel.startsWith("..") && !isAbsolute(rel),
    `refusing path outside the scratch folder ${scratchRoot}: ${target}`);
  return target;
}
assertInsideScratch(stateDir);
assertInsideScratch(repo);
assertInsideScratch(socketPath);

const gitEnv = { ...process.env, GIT_CONFIG_GLOBAL: "/dev/null", GIT_CONFIG_SYSTEM: "/dev/null" };
const git = (...args) => execFileSync("git", ["-C", repo, ...args], { env: gitEnv, encoding: "utf8" }).trim();

let browser = null;
let page = null;
let base = "";
const errors = [];
const processes = [];
const logs = new Map();

function spawnLogged(name, command, args, options) {
  const logPath = join(scratch, `${name}.log`);
  const fd = openSync(logPath, "a");
  const child = spawn("prlimit", [`--as=${MEMORY_LIMIT}`, "--", command, ...args], {
    ...options, stdio: ["ignore", fd, fd], detached: true,
  });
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
function freePort() {
  return new Promise((done, fail) => {
    const server = createServer();
    server.once("error", fail);
    server.listen(0, "127.0.0.1", () => {
      const { port } = server.address();
      server.close((error) => (error ? fail(error) : done(port)));
    });
  });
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
function sayHello(path) {
  return new Promise((done, fail) => {
    const socket = connect(path);
    let buffer = "";
    const timer = setTimeout(() => { socket.destroy(); fail(new Error("hello timeout")); }, 2000);
    socket.setEncoding("utf8");
    socket.on("connect", () => socket.write(`${JSON.stringify({
      jsonrpc: "2.0", id: 1, method: "system.hello",
      params: { client: "split-e2e", version: "0.1.0", notify: false },
    })}\n`));
    socket.on("data", (chunk) => {
      buffer += chunk;
      const end = buffer.indexOf("\n");
      if (end < 0) return;
      clearTimeout(timer);
      socket.destroy();
      try { done(JSON.parse(buffer.slice(0, end))); } catch (error) { fail(error); }
    });
    socket.on("error", (error) => { clearTimeout(timer); socket.destroy(); fail(error); });
  });
}
async function waitService(path, timeout = 20000) {
  const end = Date.now() + timeout;
  for (;;) {
    try {
      const answer = await sayHello(path);
      if (!answer.error) return;
    } catch { /* not ready */ }
    if (Date.now() > end) throw new Error("timed out waiting for the scratch service");
    await sleep(100);
  }
}
async function rpc(method, params) {
  return page.evaluate(async ({ method, params }) => {
    const token = document.querySelector('meta[name="factory-dev-token"]')?.getAttribute("content") ?? "";
    const answer = await fetch("/__factory/rpc", {
      method: "POST", headers: { "content-type": "application/json", "x-factory-token": token },
      body: JSON.stringify({ method, params }),
    });
    return answer.json();
  }, { method, params });
}
async function rpcOk(method, params) {
  const answer = await rpc(method, params);
  assert.equal(answer.error ?? null, null, `${method}: ${JSON.stringify(answer.error)}`);
  return answer.result;
}
const piece = (name) => page.locator(".react-flow__node", {
  has: page.locator(".bp-name", { hasText: new RegExp(`^${name}$`) }),
}).first();
async function capture(name) {
  if (!out) return;
  await page.screenshot({ path: join(out, `${name}.png`) });
}
async function openRoute(route) {
  await page.goto(`${base}${route}`);
  await page.reload();
}

const title = "Tarea E2E [split]";
const pipelineName = "Pipeline Subdivisión E2E";
const pipelineId = "pipeline-subdivision-e2e";

try {
  git("init", "-q", "-b", "main");
  writeFileSync(join(repo, "README.md"), "# Split E2E\n");
  git("add", "README.md");
  git("-c", "user.name=U", "-c", "user.email=u@example.invalid", "commit", "-qm", "Base");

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
    FACTORY_GRAPH_DEMO_DELAY_MS: "600",
    NODE_OPTIONS: "--max-old-space-size=1024",
  };
  spawnLogged("service", factoryGraph, [
    "--state-dir", stateDir,
    "--harness", "demo",
    "serve",
    "--socket", socketPath,
  ], { cwd: rootDir, env: isolatedEnv });
  await waitService(socketPath);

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
  base = `http://127.0.0.1:${devPort}`;
  await waitHttp(base);

  browser = await chromium.launch({ executablePath: process.env.CHROMIUM ?? "/usr/bin/chromium" });
  page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
  page.setDefaultTimeout(20000);
  page.on("console", (m) => m.type() === "error" && errors.push(m.text()));
  page.on("pageerror", (e) => errors.push(e.message));
  await page.addInitScript(() => {
    if (!localStorage.getItem("lang")) localStorage.setItem("lang", "es");
    if (!localStorage.getItem("theme")) localStorage.setItem("theme", "light");
  });
  await page.goto(base);
  await page.waitForSelector(".shell, .gate");

  const probe = await rpcOk("project.probe", { path: repo });
  const doc = {
    ...probe.suggested,
    name: "Proyecto Split E2E",
    mode: "manual",
    checks: ["test -f README.md"],
    extra_ro_paths: [],
    try_command: null,
    try_network: false,
  };
  delete doc.id;
  const pid = (await rpcOk("project.add", { doc })).doc.id;
  const created = await rpcOk("ticket.create", {
    project_id: pid,
    template: "feature",
    title,
    fields: { description: "Dos entregables independientes para partir en subtickets." },
    priority: "normal",
    assumptions: [],
    answers: [],
    start: false,
    client_key: null,
  });
  const ticketId = created.id;

  // Queued -> start -> running in the subdivide phase -> split.
  await openRoute(`#/p/${pid}/t/${ticketId}`);
  await page.locator(".ticket-head").waitFor();
  const stateTag = page.locator(".ticket-head .tag").first();
  assert.equal((await stateTag.innerText()).trim(), "sin arrancar", "manual queued ticket says not started");
  await page.locator(".ticket-head").getByRole("button", { name: "Arrancar", exact: true }).click();

  await page.waitForFunction(() => {
    const tag = document.querySelector(".ticket-head .tag");
    const text = document.body.innerText;
    return tag?.textContent?.trim() === "trabajando"
      && text.includes("Se está partiendo en subtickets. Motivo:");
  }, null, { timeout: 30000 });
  assert.equal((await stateTag.innerText()).trim(), "trabajando", "subdivide phase shows the working chip");
  await capture("subdivide-phase");

  const splitDone = page.getByText("Se partió en 2 subtickets", { exact: true });
  await splitDone.waitFor({ timeout: 30000 });
  assert.equal((await stateTag.innerText()).trim(), "Partido", "split state chip");

  const split = (await rpcOk("ticket.get", { id: ticketId })).ticket;
  assert.equal(split.state, "split");
  assert.equal(split.phase, "subdivide");
  assert.equal(split.result.children.length, 2);
  const [first, second] = split.result.children;
  const notice = page.locator(".notice-ok").filter({ hasText: "Se partió en 2 subtickets" });
  const noticeText = await notice.innerText();
  assert.ok(noticeText.includes("Motivo:"), "the split notice shows the reason label");
  assert.ok(noticeText.includes(split.result.reason), "the split notice shows the reason");
  const firstLink = notice.getByRole("link", { name: first.title, exact: true });
  const secondLink = notice.getByRole("link", { name: second.title, exact: true });
  await firstLink.waitFor();
  await secondLink.waitFor();
  assert.equal(await firstLink.getAttribute("href"), `#/p/${pid}/t/${first.id}`);
  assert.equal(await secondLink.getAttribute("href"), `#/p/${pid}/t/${second.id}`);
  await capture("split-done");

  // A child links back to its origin ticket.
  await firstLink.click();
  await page.waitForFunction((id) => location.hash.endsWith(`/t/${id}`), first.id);
  await page.locator(".ticket-head").waitFor();
  await page.getByRole("link", { name: `Viene del ticket ${ticketId}`, exact: true }).waitFor();
  await capture("child-origin");

  // The finished group on the project page carries the split state.
  await openRoute(`#/p/${pid}`);
  await page.locator(".home-head").waitFor();
  const parentRow = page.locator(".tickets .ticket").filter({
    has: page.locator(`a[href="#/p/${pid}/t/${ticketId}"]`),
  }).first();
  await parentRow.waitFor();
  assert.equal((await parentRow.locator(".tag").first().innerText()).trim(), "Partido", "finished group chip");
  await capture("project-home");

  // The editor creates a blank subdivide pipeline and sets it as default.
  await openRoute("#/pipelines");
  await page.waitForSelector(".pipe-list");
  await page.getByRole("button", { name: "Nueva pipeline" }).click();
  const dialog = page.getByRole("dialog", { name: "Nueva pipeline" });
  await dialog.getByLabel("Nombre").fill(pipelineName);
  await dialog.getByLabel("¿Para qué sirve?").selectOption("subdivide");
  await dialog.getByText("Parte un ticket demasiado grande en subtickets.").waitFor();
  await dialog.getByLabel("Empezar desde").selectOption("");
  await dialog.getByRole("button", { name: "Crear", exact: true }).click();
  await page.waitForFunction((id) => location.hash.endsWith(`/pipelines/${id}`), pipelineId);
  await piece("Splitter").waitFor();
  await piece("Partir").waitFor();
  await page.waitForTimeout(500);
  assert.equal(await page.locator(".issues .issue-error").count(), 0, "blank subdivide pipeline has no errors");

  await piece("Splitter").click();
  const addPiece = page.locator(".pipe-side").getByLabel("Agregar una pieza");
  await addPiece.waitFor();
  const options = (await addPiece.locator("option").allInnerTexts()).map((text) => text.trim());
  assert.ok(options.some((text) => text.includes("Splitter")), `splitter piece offered: ${options}`);
  assert.ok(options.includes("Partir"), `split piece offered: ${options}`);
  for (const forbidden of ["Checks", "Tu OK", "Una pregunta para vos", "Una condición"]) {
    assert.ok(!options.includes(forbidden), `${forbidden} is not offered in a subdivide pipeline`);
  }
  await capture("subdivide-editor");

  const defaultButton = page.locator(".pipe-page header").getByRole("button", { name: "Usar por defecto en proyectos nuevos" });
  await defaultButton.waitFor();
  assert.equal(await defaultButton.isEnabled(), true, "default button enabled on clean subdivide pipeline");
  await defaultButton.click();
  await page.locator(".pipe-page header").getByText("por defecto", { exact: true }).waitFor();
  const list = await rpcOk("pipeline.list", {});
  assert.equal(list.defaults.subdivide, pipelineId);
  assert.ok(list.pipelines.some((p) => p.id === pipelineId && p.kind === "subdivide"));
  assert.ok(list.pipelines.some((p) => p.id === "subdivide" && p.kind === "subdivide"));

  assert.deepEqual(errors, [], "no console errors");
  console.log("split ok", scratch, ticketId, pipelineId);
} catch (error) {
  if (errors.length) console.error("page errors:", errors);
  for (const [name, path] of logs) {
    if (!existsSync(path)) continue;
    const text = readFileSync(path, "utf8");
    if (text.trim()) console.error(`${name} log (${path}):\n${text.slice(-4000)}`);
  }
  try {
    if (out && page) await page.screenshot({ path: join(out, "split-fail.png") });
    if (page) console.error("at", page.url(), "body:", (await page.locator("body").innerText().catch(() => ""))?.slice(0, 1200).replace(/\n/g, " | "));
  } catch { /* page gone */ }
  console.error(error);
  process.exitCode = 1;
} finally {
  try { await browser?.close(); } catch { /* already closed */ }
  for (const entry of processes.reverse()) await stopProcess(entry.child);
}
