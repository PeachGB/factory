// Drives agent and pipeline creators against a scratch demo service:
// node e2e/creators.mjs [OUTDIR]
// Starts its own service and Vite dev server in fresh temporary folders and stops both by pid.
// All paths come from the folder this script creates; queue.db is only opened after proving it is inside it.
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { closeSync, existsSync, mkdirSync, mkdtempSync, openSync, readFileSync, writeFileSync } from "node:fs";
import { createServer } from "node:http";
import { connect } from "node:net";
import { tmpdir } from "node:os";
import { dirname, isAbsolute, join, relative, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { DatabaseSync } from "node:sqlite";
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
const scratch = mkdtempSync(join(baseTmp, "creators-e2e-"));
const scratchRoot = resolve(scratch);
const home = join(scratch, "home");
const configRoot = join(scratch, "config");
const stateXdg = join(scratch, "state-xdg");
const runtime = join(scratch, "run");
const cacheRoot = join(scratch, "cache");
const dataRoot = join(scratch, "data");
const stateDir = join(dataRoot, "state");
for (const path of [home, configRoot, stateXdg, runtime, cacheRoot, dataRoot, stateDir]) {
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
assertInsideScratch(socketPath);

let browser = null;
let page = null;
const errors = [];
const audit = {};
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
      params: { client: "creators-e2e", version: "0.1.0", notify: false },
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
async function until(predicate, what, timeout = 20000, step = 50) {
  const end = Date.now() + timeout;
  for (;;) {
    const found = await predicate();
    if (found) return found;
    if (Date.now() > end) throw new Error(`timed out waiting for ${what}`);
    await sleep(step);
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
async function setLang(lang) {
  await page.evaluate(async (value) => {
    localStorage.setItem("lang", value);
    const mod = await import("/src/text/index.ts");
    mod.setLang(value);
  }, lang);
}
async function setTheme(theme) {
  await page.evaluate(async (value) => {
    localStorage.setItem("theme", value);
    const mod = await import("/src/app/theme.ts");
    mod.applyTheme(value);
  }, theme);
}
async function capture(name, target = page) {
  if (out) await target.screenshot({ path: join(out, `${name}.png`) });
  audit[name] = await page.evaluate(() => {
    const clipped = [];
    for (const el of document.querySelectorAll("body *")) {
      if (el.clientWidth <= 0 || el.scrollWidth - el.clientWidth <= 1) continue;
      if (el.closest("pre")) continue;
      const cls = typeof el.className === "string" ? el.className.split(" ").join(".") : "";
      clipped.push(`${el.tagName.toLowerCase()}.${cls} (${el.scrollWidth - el.clientWidth}px cut): ${(el.textContent || "").trim().slice(0, 50)}`);
    }
    return { url: location.hash, text: document.body.innerText, clipped };
  });
}
async function shootAll(name, settle, { viewport = null, clipSelector = null } = {}) {
  const previous = page.viewportSize();
  if (viewport) await page.setViewportSize(viewport);
  for (const [lang, theme] of [["es", "light"], ["es", "dark"], ["en", "light"], ["en", "dark"]]) {
    await setLang(lang);
    await setTheme(theme);
    await settle();
    await page.waitForTimeout(120);
    const target = clipSelector ? page.locator(clipSelector) : page;
    if (clipSelector) await target.waitFor();
    await capture(`${name}-${lang}-${theme}`, target);
  }
  await setLang("es");
  await setTheme("light");
  if (viewport) await page.setViewportSize(previous);
  await page.waitForTimeout(80);
}

const piece = (name) => page.locator(".react-flow__node", {
  has: page.locator(".bp-name", { hasText: new RegExp(`^${name}$`) }),
}).first();
const agentName = "Constructor E2E";
const agentId = "constructor-e2e";
const pipelineName = "Pipeline Creador";
const pipelineId = "pipeline-creador";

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
  const base = `http://127.0.0.1:${devPort}`;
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

  // New agent: empty and filled.
  await page.goto(`${base}#/agentes`);
  await page.waitForSelector(".agents-page");
  await page.getByRole("button", { name: "Nuevo agente" }).click();
  await page.waitForFunction(() => location.hash.endsWith("/nuevo-agente"));
  await page.getByLabel("Rol", { exact: true }).waitFor();
  assert.equal(await page.getByRole("button", { name: "Crear", exact: true }).isDisabled(), true, "empty agent cannot be created");
  await shootAll("new-agent-empty", async () => { await page.locator(".agent-top select").waitFor(); });

  await page.getByLabel("Nombre").fill(agentName);
  await page.getByLabel("Descripción").fill("Arma la interfaz y corrige lo que le marcan.");
  await page.getByLabel("Rol", { exact: true }).selectOption("build");
  await page.locator(".agent-top").getByText("Este rol permite como máximo: lee, escribe y corre comandos.").waitFor();
  assert.equal(await page.getByRole("button", { name: "Crear", exact: true }).isEnabled(), true, "filled agent can be created");
  await shootAll("new-agent-filled", async () => { await page.locator(".agent-top select").waitFor(); });

  await page.getByRole("button", { name: "Crear", exact: true }).click();
  await page.waitForFunction((id) => location.hash.endsWith(`/agentes/${id}`), agentId);
  await page.locator(".toast").getByText(`${agentName} quedó guardado`).waitFor();
  await page.locator(".toast").waitFor({ state: "detached", timeout: 8000 });
  const savedAgent = (await rpcOk("agent.get", { id: agentId })).doc;
  assert.equal(savedAgent.name, agentName);
  assert.equal(savedAgent.role, "build");
  assert.equal(savedAgent.access, "write");
  assert.ok(savedAgent.models.length >= 2);

  // New pipeline dialog, blank start, use the new agent.
  await page.goto(`${base}#/pipelines`);
  await page.waitForSelector(".pipe-list");
  await page.getByRole("button", { name: "Nueva pipeline" }).click();
  await page.getByRole("dialog", { name: "Nueva pipeline" }).waitFor();
  await page.getByRole("dialog").getByLabel("Nombre").fill(pipelineName);
  await page.getByRole("dialog").getByLabel("¿Para qué sirve?").selectOption("work");
  await page.getByRole("dialog").getByLabel("Empezar desde").selectOption("");
  await shootAll("new-pipeline-dialog", async () => { await page.locator("dialog[open]").waitFor(); });
  await page.getByRole("dialog").getByRole("button", { name: "Crear", exact: true }).click();
  await page.waitForFunction((id) => location.hash.endsWith(`/pipelines/${id}`), pipelineId);
  await piece("Builder").waitFor();
  await piece("Checks").waitFor();
  await page.waitForTimeout(500);
  assert.equal(await page.locator(".issues .issue-error").count(), 0, "blank work pipeline starts without errors");
  await shootAll("blank-editor", async () => {
    await piece("Builder").waitFor();
    await page.keyboard.press("Escape");
  });

  // Use the new agent in the blank pipeline.
  await piece("Builder").click();
  await page.locator(".pipe-side").getByLabel("Agente").selectOption(agentId);
  await piece(agentName).waitFor();

  // Add a reviewer after checks and connect accept and reject.
  await piece("Checks").click();
  const addPiece = page.locator(".pipe-side").getByLabel("Agregar una pieza");
  const reviewOption = await addPiece.locator("option", { hasText: "Merge Reviewer" }).getAttribute("value");
  assert.ok(reviewOption, "the reviewer option exists");
  await addPiece.selectOption(reviewOption);
  await piece("Merge Reviewer").waitFor();
  await piece("Merge Reviewer").click();
  await page.locator(".pipe-side").getByLabel("Si acepta, sigue").selectOption("review");
  await page.locator(".pipe-side").getByLabel("Si rechaza, sigue").selectOption("build");
  assert.equal(await page.locator(".pipe-side").getByLabel("Si acepta, sigue").inputValue(), "review");
  assert.equal(await page.locator(".pipe-side").getByLabel("Si rechaza, sigue").inputValue(), "build");

  // Remove a node to see a readable validation error, then undo it.
  await piece("Checks").click();
  await page.locator(".pipe-side").getByRole("button", { name: "Sacar" }).click();
  await page.locator(".issues .issue-error").first().waitFor();
  const issueText = await page.locator(".issues").innerText();
  assert.ok(issueText.includes("checks"), `readable validation issue: ${issueText}`);
  await shootAll("editor-error", async () => { await page.locator(".issues .issue-error").first().waitFor(); });
  await page.locator(".pipe-page header").getByRole("button", { name: "Deshacer" }).click();
  await piece("Checks").waitFor();
  await until(async () => (await page.locator(".issues .issue-error").count()) === 0, "validation errors gone after undo");

  // Save and set as default.
  await page.locator(".pipe-page header").getByRole("button", { name: "Guardar", exact: true }).click();
  await until(async () => {
    const got = await rpc("pipeline.get", { id: pipelineId });
    const doc = got.result?.doc;
    return !!doc && doc.nodes.some((node) => node.agent === agentId) && doc.nodes.some((node) => node.agent === "merge-reviewer");
  }, "saved pipeline with the new agent and reviewer");
  const savedPipeline = await rpcOk("pipeline.get", { id: pipelineId });
  assert.deepEqual(savedPipeline.issues.filter((i) => i.severity === "error"), [], "saved pipeline has no errors");
  const defaultButton = page.locator(".pipe-page header").getByRole("button", { name: "Usar por defecto en proyectos nuevos" });
  await defaultButton.waitFor();
  assert.equal(await defaultButton.isEnabled(), true, "default button is enabled on a clean saved pipeline");
  await defaultButton.click();
  await page.locator(".pipe-page header").getByText("por defecto", { exact: true }).waitFor();
  const list = await rpcOk("pipeline.list", {});
  assert.equal(list.defaults.work, pipelineId);
  await shootAll("after-default", async () => { await page.locator(".pipe-page header .tag-ok").waitFor(); });

  // Taken agent name: new agent and Duplicate.
  await page.goto(`${base}#/nuevo-agente`);
  await page.getByLabel("Rol", { exact: true }).waitFor();
  await page.getByLabel("Nombre").fill(agentName);
  await page.getByLabel("Rol", { exact: true }).selectOption("build");
  await page.getByRole("button", { name: "Crear", exact: true }).click();
  await page.getByText("Ya hay un agente con ese nombre").waitFor();
  assert.equal(await page.getByText("Cambió mientras lo editabas").count(), 0, "no generic conflict for a taken agent name");
  await page.getByLabel("Nombre").fill(`${agentName} 2`);
  await page.getByText("Ya hay un agente con ese nombre").waitFor({ state: "detached" });

  await page.goto(`${base}#/agentes/${agentId}`);
  await page.getByRole("button", { name: "Duplicar", exact: true }).waitFor();
  await page.getByRole("button", { name: "Duplicar", exact: true }).click();
  const duplicate = page.getByRole("dialog");
  await duplicate.getByLabel("Nombre").fill(agentName);
  await duplicate.getByRole("button", { name: "Crear", exact: true }).click();
  await duplicate.getByText("Ya hay un agente con ese nombre").waitFor();
  await duplicate.getByRole("button", { name: "Volver", exact: true }).click();

  // Taken pipeline name: new pipeline and Save as.
  await page.goto(`${base}#/pipelines`);
  await page.getByRole("button", { name: "Nueva pipeline" }).click();
  const newPipeline = page.getByRole("dialog", { name: "Nueva pipeline" });
  await newPipeline.getByLabel("Nombre").fill(pipelineName);
  await newPipeline.getByRole("button", { name: "Crear", exact: true }).click();
  await newPipeline.getByText("Ya hay una pipeline con ese nombre").waitFor();
  assert.equal(await page.getByText("Cambió mientras lo editabas").count(), 0, "no generic conflict for a taken pipeline name");
  await newPipeline.getByLabel("Nombre").fill(`${pipelineName} 2`);
  await newPipeline.getByText("Ya hay una pipeline con ese nombre").waitFor({ state: "detached" });
  await newPipeline.getByRole("button", { name: "Volver", exact: true }).click();

  await page.goto(`${base}#/pipelines/${pipelineId}`);
  await piece(agentName).waitFor();
  await page.locator(".pipe-page header").getByRole("button", { name: "Guardar como" }).click();
  const saveAs = page.getByRole("dialog");
  await saveAs.getByLabel("Nombre").fill(pipelineName);
  await saveAs.getByRole("button", { name: "Guardar", exact: true }).click();
  await saveAs.getByText("Ya hay una pipeline con ese nombre").waitFor();
  assert.equal(await page.getByText("Cambió mientras lo editabas").count(), 0, "no generic conflict in Save as");
  await saveAs.getByRole("button", { name: "Volver", exact: true }).click();

  const dbPath = assertInsideScratch(join(stateDir, "queue.db"));
  assert.ok(existsSync(dbPath), "the scratch queue.db exists");
  const db = new DatabaseSync(dbPath);
  try {
    assert.ok(db.prepare("SELECT 1").get());
  } finally {
    db.close();
  }

  assert.deepEqual(errors, [], "no console errors");
  if (out) writeFileSync(join(out, "..", "creators-audit.json"), JSON.stringify(audit, null, 1));
  console.log("creators ok", scratch, agentId, pipelineId);
} catch (error) {
  if (out) {
    try { writeFileSync(join(out, "..", "creators-audit.json"), JSON.stringify(audit, null, 1)); } catch { /* keep going */ }
  }
  if (errors.length) console.error("page errors:", errors);
  for (const [name, path] of logs) {
    if (!existsSync(path)) continue;
    const text = readFileSync(path, "utf8");
    if (text.trim()) console.error(`${name} log (${path}):\n${text.slice(-4000)}`);
  }
  try {
    if (out && page) await page.screenshot({ path: join(out, "creators-fail.png") });
    if (page) console.error("at", page.url(), "body:", (await page.locator("body").innerText().catch(() => ""))?.slice(0, 1200).replace(/\n/g, " | "));
  } catch { /* page gone */ }
  console.error(error);
  process.exitCode = 1;
} finally {
  try { await browser?.close(); } catch { /* already closed */ }
  for (const entry of processes.reverse()) await stopProcess(entry.child);
}
