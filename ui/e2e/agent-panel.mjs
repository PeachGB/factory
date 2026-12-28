// Drives the agent panel, drafts, ticket panel and model subtitles against a scratch demo service.
// Usage: node e2e/agent-panel.mjs [OUTDIR]
// Starts its own demo service and Vite dev server in fresh temporary folders and stops both by pid.
// All paths come from the folder this script creates; queue.db is only opened after proving it is inside it.
import assert from "node:assert/strict";
import { execFileSync, spawn } from "node:child_process";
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
const scratch = mkdtempSync(join(baseTmp, "agent-panel-e2e-"));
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
function makeRepo(name) {
  const git = (...args) => execFileSync("git", ["-C", repo, ...args], { env: gitEnv, encoding: "utf8" }).trim();
  const commit = (file, text, message) => {
    writeFileSync(join(repo, file), text);
    git("add", file);
    git("-c", "user.name=U", "-c", "user.email=u@example.invalid", "commit", "-qm", message);
    return git("rev-parse", "HEAD");
  };
  git("init", "-q", "-b", "main");
  commit("README.md", `# ${name}\n`, "Base");
  git("checkout", "-q", "-b", "mejora");
  const branchSha = commit("mejora.txt", "de la rama\n", "Rama mejora");
  git("checkout", "-q", "main");
  const mainSha = commit("main.txt", "de main\n", "Main avanza");
  return { repo, mainSha, branchName: "mejora", branchSha };
}

let browser = null;
let page = null;
const errors = [];
const audit = {};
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
      params: { client: "agent-panel-e2e", version: "0.1.0", notify: false },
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

async function until(predicate, what, timeout = 150000, step = 50) {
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
const stage = (id) => page.locator(`.stage-piece[data-stage-id="${id}"]`);
const panel = () => page.locator(".ticket-panel");
const panelHeading = () => panel().locator(".agent-panel h2").first();
const tabs = () => page.locator(".segments button");
const activeTab = async (index) => (await tabs().nth(index).getAttribute("aria-pressed")) === "true";

async function ticketDetail(id) {
  return rpcOk("ticket.get", { id });
}
async function ticketState(id) {
  return (await ticketDetail(id)).ticket.state;
}
function currentRuns(detail) {
  return detail.runs.filter((run) => run.generation === detail.ticket.generation);
}
async function activeNode(id) {
  const detail = await ticketDetail(id);
  const runs = currentRuns(detail);
  return ([...runs].reverse().find((run) => run.state === "running") ?? runs.at(-1))?.node ?? null;
}
async function waitPanelHeading(expected, timeout = 10000) {
  await page.waitForFunction((text) => {
    const heading = document.querySelector(".ticket-panel .agent-panel h2");
    return heading?.textContent?.trim() === text;
  }, expected, { timeout });
}
async function waitTicketState(id, states, timeout = 150000) {
  const wanted = Array.isArray(states) ? states : [states];
  return until(async () => wanted.includes(await ticketState(id)), `ticket ${id} ${wanted.join("/")}`, timeout);
}

async function boardView() {
  return page.evaluate(() => {
    const el = document.querySelector(".react-flow__viewport");
    const matrix = new DOMMatrixReadOnly(getComputedStyle(el).transform);
    return { x: matrix.e, y: matrix.f, zoom: matrix.a };
  });
}
function closeView(a, b) {
  return Math.abs(a.x - b.x) <= 1.5 && Math.abs(a.y - b.y) <= 1.5 && Math.abs(a.zoom - b.zoom) <= 0.01;
}
async function panZoomBoard() {
  const box = await page.locator(".board").boundingBox();
  await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2);
  await page.mouse.wheel(0, -320);
  await page.waitForTimeout(350);
  await page.mouse.move(box.x + 18, box.y + 18);
  await page.mouse.down();
  await page.mouse.move(box.x + 96, box.y + 74, { steps: 8 });
  await page.mouse.up();
  await page.waitForTimeout(400);
}

async function measureStages() {
  return page.evaluate(() => {
    const strip = document.querySelector(".stages");
    const box = strip.getBoundingClientRect();
    return {
      strip: {
        width: Math.round(box.width * 10) / 10, height: Math.round(box.height * 10) / 10,
        clientWidth: strip.clientWidth, scrollWidth: strip.scrollWidth,
        clientHeight: strip.clientHeight, scrollHeight: strip.scrollHeight,
      },
      pieces: Object.fromEntries([...document.querySelectorAll(".stage-piece[data-stage-id]")].map((el) => {
        const r = el.getBoundingClientRect();
        return [el.getAttribute("data-stage-id"), { width: Math.round(r.width * 10) / 10, height: Math.round(r.height * 10) / 10 }];
      })),
    };
  });
}
function assertSameSizes(before, after, label) {
  assert.ok(Math.abs(before.strip.width - after.strip.width) <= 0.5, `${label}: strip width`);
  assert.ok(Math.abs(before.strip.height - after.strip.height) <= 0.5, `${label}: strip height`);
  assert.equal(before.strip.scrollWidth, after.strip.scrollWidth, `${label}: strip scrollWidth`);
  assert.deepEqual(Object.keys(after.pieces).sort(), Object.keys(before.pieces).sort(), `${label}: pieces`);
  for (const [id, size] of Object.entries(before.pieces)) {
    assert.ok(Math.abs(size.width - after.pieces[id].width) <= 0.5, `${label}: ${id} width`);
    assert.ok(Math.abs(size.height - after.pieces[id].height) <= 0.5, `${label}: ${id} height`);
  }
}

function updateRun(ticketId, node, { model, handovers, error } = {}) {
  const dbPath = assertInsideScratch(join(stateDir, "queue.db"));
  const db = new DatabaseSync(dbPath);
  db.exec("PRAGMA busy_timeout = 10000");
  db.exec("BEGIN IMMEDIATE");
  try {
    const sets = [];
    const values = [];
    if (model !== undefined) { sets.push("model = ?"); values.push(model); }
    if (handovers !== undefined) { sets.push("handovers_json = ?"); values.push(JSON.stringify(handovers)); }
    if (error !== undefined) { sets.push("error = ?"); values.push(error); }
    assert.ok(sets.length > 0);
    values.push(ticketId, node);
    db.prepare(`UPDATE runs SET ${sets.join(", ")} WHERE id = (SELECT id FROM runs WHERE ticket_id = ? AND node = ? ORDER BY id DESC LIMIT 1)`).run(...values);
    db.exec("COMMIT");
  } catch (cause) {
    try { db.exec("ROLLBACK"); } catch { /* already rolled back */ }
    throw cause;
  } finally {
    db.close();
  }
}

async function addProject(repo, name, mode, checks) {
  const probe = await rpcOk("project.probe", { path: repo });
  const doc = { ...probe.suggested, name, mode, checks };
  delete doc.id;
  return (await rpcOk("project.add", { doc })).doc.id;
}

async function createTicket(projectId, title, description, start = true) {
  return (await rpcOk("ticket.create", {
    project_id: projectId, template: "feature", title, fields: { description },
    priority: "normal", assumptions: [], answers: [], start,
  })).id;
}

const pipelineId = "panel-e2e";
const hostilePipelineId = "panel-hostile";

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
    FACTORY_GRAPH_DEMO_DELAY_MS: "20",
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

  const repoInfo = makeRepo("panel");
  const projectId = await addProject(repoInfo.repo, "Panel E2E", "auto", ["sleep 3"]);

  // Custom agents and pipelines for the editor tests.
  const build = (await rpcOk("agent.get", { id: "build" })).doc;
  await rpcOk("agent.save", {
    doc: { ...build, id: "panel-builder", name: "Builder", description: "Builder de prueba" },
    base_hash: null,
  });
  const hostilePrompt = "<!-- oculto -->\n[a](http://b)\n![x](http://c)\nOculto\u200by bidi\u202e";
  await rpcOk("agent.save", {
    doc: {
      ...build, id: "panel-hostile", name: "Agente hostil", description: "Instrucciones hostiles",
      prompt: hostilePrompt,
    },
    base_hash: null,
  });
  const defaultPipeline = (await rpcOk("pipeline.get", { id: "default" })).doc;
  const copyPipeline = (id, name, agent) => ({
    ...JSON.parse(JSON.stringify(defaultPipeline)),
    id, name, layout: {},
    nodes: defaultPipeline.nodes.map((node) =>
      node.type === "agent" && node.agent === "build" ? { ...node, agent } : node),
  });
  await rpcOk("pipeline.save", {
    doc: copyPipeline(pipelineId, "Pipeline del panel", "panel-builder"), base_hash: null,
  });
  await rpcOk("pipeline.save", {
    doc: copyPipeline(hostilePipelineId, "Pipeline hostil", "panel-hostile"), base_hash: null,
  });

  // --- Acceptance 3: editor drafts, return point, zoom and selection ---------------------------
  await page.goto(`${base}#/pipelines/${pipelineId}`);
  await page.reload();
  await piece("Builder").waitFor();
  await piece("Builder").click();
  await page.locator(".pipe-side .agent-panel").waitFor();
  assert.equal(await page.locator(".pipe-side .agent-panel h2").first().innerText(), "Builder");
  await shootAll("editor-agent-selected", async () => {
    await page.locator(".pipe-side .agent-panel").waitFor();
  });

  // Edit the pipeline name, select Builder and change the board view.
  await page.locator(".react-flow__pane").click({ position: { x: 10, y: 10 } });
  const nameInput = page.locator(".pipe-side").getByLabel("Nombre");
  await nameInput.waitFor();
  await nameInput.fill("Pipeline editado");
  await piece("Builder").click();
  await page.locator(".pipe-side .agent-panel").waitFor();
  assert.equal(await page.locator(".pipe-page h1").innerText(), "Pipeline editado");
  const view0 = await boardView();
  await panZoomBoard();
  const view = await boardView();
  assert.ok(!closeView(view, view0), "the board view changed (zoom and position)");

  // Edit in Agents and save: comes back to the pipeline with draft, selection and view.
  await page.locator(".pipe-side").getByRole("link", { name: "Editar en Agentes" }).click();
  await page.waitForFunction(() => location.hash.endsWith("/agentes/panel-builder"));
  await page.getByRole("button", { name: "Volver al pipeline" }).waitFor();
  await page.getByRole("button", { name: "Guardar", exact: true }).click();
  await page.waitForFunction((id) => location.hash.endsWith(`/pipelines/${id}`), pipelineId);
  await page.locator(".draft-notice").waitFor();
  await page.locator(".bp-selected .bp-name").waitFor();
  assert.equal(await page.locator(".bp-selected .bp-name").innerText(), "Builder");
  assert.equal(await page.locator(".pipe-page h1").innerText(), "Pipeline editado");
  assert.ok(closeView(await boardView(), view), "node selection and board view survive the return");
  assert.ok(await page.getByRole("button", { name: "Deshacer" }).isEnabled(), "undo history survives");
  await shootAll("editor-draft-restored", async () => {
    await page.locator(".draft-notice").waitFor();
    await page.locator(".bp-selected .bp-name").waitFor();
  });

  // Undo still works after coming back.
  await page.keyboard.press("Control+z");
  await page.waitForFunction(() => document.querySelector(".pipe-page h1")?.textContent === "Pipeline del panel");
  assert.equal(await page.getByRole("button", { name: "Deshacer" }).isDisabled(), true, "one edit was undone");

  // Edit again; leaving by the Agents tab and the browser back button keeps everything.
  await page.locator(".react-flow__pane").click({ position: { x: 10, y: 10 } });
  await page.locator(".pipe-side").getByLabel("Nombre").fill("Pipeline editado");
  await piece("Builder").click();
  await page.locator(".pipe-side .agent-panel").waitFor();
  await page.locator('.tools a[href="#/agentes"]').click();
  await page.locator(".agents-page").waitFor();
  await page.evaluate(() => history.back());
  await page.waitForFunction((id) => location.hash.endsWith(`/pipelines/${id}`), pipelineId);
  await page.locator(".draft-notice").waitFor();
  await page.locator(".bp-selected .bp-name").waitFor();
  assert.equal(await page.locator(".bp-selected .bp-name").innerText(), "Builder");
  assert.equal(await page.locator(".pipe-page h1").innerText(), "Pipeline editado");
  assert.ok(closeView(await boardView(), view), "view survives the tab and back button");

  // Edit in Agents and return with the back button too.
  await page.locator(".pipe-side").getByRole("link", { name: "Editar en Agentes" }).click();
  await page.waitForFunction(() => location.hash.endsWith("/agentes/panel-builder"));
  await page.getByRole("button", { name: "Volver al pipeline" }).click();
  await page.waitForFunction((id) => location.hash.endsWith(`/pipelines/${id}`), pipelineId);
  await page.locator(".draft-notice").waitFor();
  await page.locator(".bp-selected .bp-name").waitFor();
  assert.equal(await page.locator(".pipe-page h1").innerText(), "Pipeline editado");
  assert.ok(closeView(await boardView(), view), "view survives the back button in Agents");

  // Discard removes the draft.
  await page.locator(".draft-notice").getByRole("button", { name: "Descartar" }).click();
  await page.locator(".draft-notice").waitFor({ state: "detached" });
  await page.waitForFunction(() => document.querySelector(".pipe-page h1")?.textContent === "Pipeline del panel");
  await page.locator('.tools a[href="#/agentes"]').click();
  await page.locator(".agents-page").waitFor();
  await page.evaluate(() => history.back());
  await page.waitForFunction((id) => location.hash.endsWith(`/pipelines/${id}`), pipelineId);
  await piece("Builder").waitFor();
  assert.equal(await page.locator(".draft-notice").count(), 0, "no draft after discard");
  assert.equal(await page.locator(".pipe-page h1").innerText(), "Pipeline del panel");

  // Save removes the draft and stores the pipeline.
  await page.locator(".react-flow__pane").click({ position: { x: 10, y: 10 } });
  await page.locator(".pipe-side").getByLabel("Nombre").fill("Pipeline guardado");
  await piece("Builder").click();
  await page.locator(".pipe-page header").getByRole("button", { name: "Guardar", exact: true }).click();
  await page.waitForFunction(() => {
    const button = [...document.querySelectorAll("button")].find((b) => b.textContent?.trim() === "Guardar");
    return button instanceof HTMLButtonElement && button.disabled && button.getAttribute("aria-busy") === null;
  });
  assert.equal(await page.locator(".draft-notice").count(), 0, "no draft after save");
  assert.equal((await rpcOk("pipeline.get", { id: pipelineId })).doc.name, "Pipeline guardado");
  await page.locator('.tools a[href="#/agentes"]').click();
  await page.locator(".agents-page").waitFor();
  await page.evaluate(() => history.back());
  await page.waitForFunction((id) => location.hash.endsWith(`/pipelines/${id}`), pipelineId);
  await piece("Builder").waitFor();
  assert.equal(await page.locator(".draft-notice").count(), 0, "no draft remains after leaving and returning");
  assert.equal(await page.locator(".pipe-page h1").innerText(), "Pipeline guardado");

  // Acceptance 5: the board keeps each node's size with a long model subtitle.
  const nodeBoxes = await page.locator(".bp:not(.bp-group)").evaluateAll((els) => els.map((el) => {
    const sub = el.querySelector(".bp-sub");
    const style = sub ? getComputedStyle(sub) : null;
    return {
      width: el.offsetWidth, height: el.offsetHeight,
      sub: sub ? { text: sub.textContent, overflow: style.overflow, textOverflow: style.textOverflow } : null,
    };
  }));
  assert.ok(nodeBoxes.length > 0);
  for (const box of nodeBoxes) {
    assert.ok(Math.abs(box.width - 98) <= 0.5, `board node width ${box.width}`);
    assert.ok(Math.abs(box.height - 92) <= 0.5, `board node height ${box.height}`);
    if (box.sub) {
      assert.equal(box.sub.overflow, "hidden");
      assert.equal(box.sub.textOverflow, "ellipsis");
    }
  }

  // --- Acceptance 4: hostile instructions are text, not Markdown ------------------------------
  await page.goto(`${base}#/pipelines/${hostilePipelineId}`);
  await page.reload();
  await piece("Agente hostil").waitFor();
  await piece("Agente hostil").click();
  await page.locator(".pipe-side .agent-panel").waitFor();
  await page.locator(".pipe-side").getByRole("button", { name: "Instrucciones que recibe" }).click();
  const instructions = page.locator(".pipe-side .agent-panel pre.well.output");
  await instructions.waitFor();
  const instructionsText = await instructions.innerText();
  assert.ok(instructionsText.includes("<!-- oculto -->"));
  assert.ok(instructionsText.includes("[a](http://b)"));
  assert.ok(instructionsText.includes("![x](http://c)"));
  assert.ok(instructionsText.includes("\\u200b"), "zero-width space is visible as text");
  assert.ok(instructionsText.includes("\\u202e"), "bidi control is visible as text");
  assert.equal(await instructions.locator("a, img").count(), 0, "instructions are not rendered as Markdown");

  // --- Ticket: running panel, follow active stage, sizes and loading screenshots ---------------
  await rpcOk("project.pause", { id: projectId, paused: true });
  const slowId = await createTicket(projectId, "Preparar la entrega", "Preparar la entrega del panel\n[slow]", false);
  await page.goto(`${base}#/p/${projectId}/t/${slowId}`);
  await page.reload();
  await page.locator(".stages").waitFor();
  await page.locator(".stage-piece[data-stage-id]").first().waitFor();
  const beforeRun = await measureStages();
  await rpcOk("project.pause", { id: projectId, paused: false });
  await waitTicketState(slowId, "running");
  await until(async () => (await ticketDetail(slowId)).runs.some((run) => run.state === "running"), "a running run");
  const duringRun = await measureStages();
  assertSameSizes(beforeRun, duringRun, "before/while running");

  // Open the panel on the active stage, then pin another stage and follow the active one again.
  const firstActive = await activeNode(slowId);
  const stageIds = await page.locator(".stage-piece[data-stage-id]").evaluateAll((els) => els.map((el) => el.getAttribute("data-stage-id")));
  const activeId = stageIds.includes(firstActive) ? firstActive : "build";
  await stage(activeId).click();
  await panel().waitFor();
  const activeLabel = await panelHeading().innerText();
  const otherId = stageIds.find((id) => id !== activeId);
  assert.ok(otherId);
  await stage(otherId).click();
  await panel().waitFor();
  assert.notEqual(await panelHeading().innerText(), activeLabel);
  await page.getByRole("button", { name: "Volver a seguir la etapa activa" }).click();
  await until(async () => {
    const current = await activeNode(slowId);
    if (!stageIds.includes(current)) return false;
    const label = await stage(current).locator(".stage-name").innerText();
    return (await panelHeading().innerText()) === label;
  }, "the panel follows the active stage");
  await page.waitForTimeout(250);
  const nowActive = await activeNode(slowId);
  if (stageIds.includes(nowActive)) {
    const label = await stage(nowActive).locator(".stage-name").innerText();
    await waitPanelHeading(label);
  }
  await page.locator(".segments button").nth(0).click();
  await panel().waitFor();
  await shootAll("ticket-running-activity", async () => { await panel().waitFor(); });
  await page.locator(".segments button").nth(1).click();
  await panel().waitFor();
  await shootAll("ticket-running-changes", async () => {
    await panel().waitFor();
    assert.equal(await activeTab(1), true);
  });
  await waitTicketState(slowId, "done");

  // Fallback fixture on the finished ticket (demo cannot hand over across providers on its own).
  updateRun(slowId, "build", {
    model: "sonnet",
    handovers: ["opencode-go/deepseek-v4.1-flash -> claude-code/sonnet: demo limit [limit]"],
  });
  await page.goto(`${base}#/p/${projectId}/t/${slowId}`);
  await page.reload();
  await page.locator(".stages").waitFor();
  const afterFallback = await measureStages();
  assertSameSizes(beforeRun, afterFallback, "before/after fallback");
  assert.ok((await stage("build").locator(".stage-sub").innerText()).includes("Sonnet"));
  assert.ok((await stage("build").locator(".stage-sub").getAttribute("title")).includes("claude-code/sonnet"));
  await stage("build").click();
  await panel().waitFor();
  await page.locator(".segments button").nth(0).click();
  await page.locator(".run-result").waitFor();
  const fallbackRun = await page.locator(".run-result").innerText();
  assert.ok(fallbackRun.includes("Sonnet"));
  assert.ok(fallbackRun.includes("Cambió de modelo"), "the run shows the handover");
  await shootAll("ticket-fallback", async () => {
    await panel().waitFor();
    await page.locator(".run-result").waitFor();
  });
  await shootAll("run-header", async () => {
    await page.locator(".run-result > header").waitFor();
  }, { clipSelector: ".run-result > header" });

  // Ticket at 1100 px with the panel open: the run becomes one column.
  await page.locator(".run-result").waitFor();
  await shootAll("ticket-1100", async () => {
    await panel().waitFor();
    await page.locator(".run-result").waitFor();
  }, { viewport: { width: 1100, height: 800 } });
  await page.setViewportSize({ width: 1100, height: 800 });
  await panel().waitFor();
  const narrow = await page.evaluate(() => {
    const run = document.querySelector(".run");
    const styles = run ? getComputedStyle(run).gridTemplateColumns : "";
    const panelBox = document.querySelector(".ticket-panel")?.getBoundingClientRect();
    return { columns: styles.split(" ").filter(Boolean).length, panelWidth: panelBox?.width ?? 0 };
  });
  assert.equal(narrow.columns, 1, "the run is one column below 1250 px with the panel open");
  assert.ok(Math.abs(narrow.panelWidth - 320) <= 1, `panel width ${narrow.panelWidth}`);
  await page.setViewportSize({ width: 1440, height: 900 });

  // --- Acceptance 4: clicks, tabs, Esc, focus, keys 1 to 9 ------------------------------------
  await page.locator(".segments button").nth(1).click();
  await panel().waitFor();
  assert.equal(await activeTab(1), true);
  await stage("build").click();
  await panel().waitFor({ state: "detached" });
  assert.equal(await stage("build").getAttribute("aria-pressed"), "true", "closing keeps the selected stage");
  assert.equal(await activeTab(1), true, "closing does not change the tab");
  await stage("build").click();
  await panel().waitFor();
  assert.equal(await stage("build").getAttribute("aria-expanded"), "true");
  assert.equal(await stage("build").getAttribute("aria-controls"), "ticket-agent-panel");
  assert.ok((await page.locator(".ticket-page span.sr-only[role='status']").innerText()).includes("Detalle de"));
  // Escape from inside the panel closes it and returns the focus to the stage.
  await panel().getByRole("button", { name: "Ver la actividad" }).focus();
  await page.keyboard.press("Escape");
  await panel().waitFor({ state: "detached" });
  await page.waitForTimeout(100);
  assert.equal(await page.evaluate(() => document.activeElement?.getAttribute?.("data-stage-id")), "build");
  // A second Escape leaves the ticket.
  await page.keyboard.press("Escape");
  await page.waitForFunction((id) => location.hash === `#/p/${id}`, projectId);
  await page.locator(".home-head").waitFor();

  // Keyboard only: Tab to a stage, Space opens, Escape closes, Enter reopens.
  await page.goto(`${base}#/p/${projectId}/t/${slowId}`);
  await page.reload();
  await page.locator(".stages").waitFor();
  await page.evaluate(() => { if (document.activeElement instanceof HTMLElement) document.activeElement.blur(); });
  let reached = false;
  for (let i = 0; i < 120; i += 1) {
    await page.keyboard.press("Tab");
    const at = await page.evaluate(() => document.activeElement?.getAttribute?.("data-stage-id"));
    if (at === "build") { reached = true; break; }
  }
  assert.ok(reached, "Tab reaches the Builder stage");
  await page.keyboard.press("Space");
  await panel().waitFor();
  assert.equal(await panelHeading().innerText(), "Builder");
  await page.keyboard.press("Escape");
  await panel().waitFor({ state: "detached" });
  await page.waitForTimeout(80);
  assert.equal(await page.evaluate(() => document.activeElement?.getAttribute?.("data-stage-id")), "build");
  await page.keyboard.press("Enter");
  await panel().waitFor();
  assert.equal(await panelHeading().innerText(), "Builder");
  await page.keyboard.press("Escape");
  await panel().waitFor({ state: "detached" });

  // Keys 1 to 9 behave like clicks and keep the current tab.
  await page.evaluate(() => { if (document.activeElement instanceof HTMLElement) document.activeElement.blur(); });
  const ids = await page.locator(".stage-piece[data-stage-id]").evaluateAll((els) => els.map((el) => el.getAttribute("data-stage-id")));
  const buildIndex = ids.indexOf("build");
  assert.ok(buildIndex >= 0 && buildIndex < 9, "Builder has a number key");
  await page.locator(".segments button").nth(1).click();
  assert.equal(await activeTab(1), true);
  await page.keyboard.press("1");
  await panel().waitFor();
  const firstLabel = await stage(ids[0]).locator(".stage-name").innerText();
  assert.equal(await panelHeading().innerText(), firstLabel);
  await page.keyboard.press("1");
  await panel().waitFor({ state: "detached" });
  assert.equal(await stage(ids[0]).getAttribute("aria-pressed"), "true", "the key keeps the selected stage");
  await page.keyboard.press(String(buildIndex + 1));
  await panel().waitFor();
  assert.equal(await panelHeading().innerText(), "Builder");
  assert.equal(await activeTab(1), true, "keys do not change the tab");

  // --- Hostile output: hidden characters in errors and Markdown in summaries ------------------
  const failId = await createTicket(projectId, "Error hostil [fail]", "Falla hostil");
  await until(async () => {
    const detail = await ticketDetail(failId);
    return detail.runs.some((run) => run.node === "build" && run.state === "failed");
  }, "failed build run");
  updateRun(failId, "build", { error: "falla\u200boculta\u202e" });
  await page.goto(`${base}#/p/${projectId}/t/${failId}`);
  await page.reload();
  await page.locator(".stages").waitFor();
  await stage("build").click();
  await panel().waitFor();
  const errorPre = panel().locator("pre.well.output").first();
  await errorPre.waitFor();
  const errorText = await errorPre.innerText();
  assert.ok(errorText.includes("falla"));
  assert.ok(errorText.includes("\\u200b"), "hidden character in the error is visible");
  assert.ok(errorText.includes("\\u202e"), "bidi character in the error is visible");

  const hostileSummaryId = await createTicket(
    projectId, "Hostil [a](http://b) ![x](http://c)", "Resumen hostil con enlaces",
  );
  await waitTicketState(hostileSummaryId, "done");
  await page.goto(`${base}#/p/${projectId}/t/${hostileSummaryId}`);
  await page.reload();
  await page.locator(".stages").waitFor();
  await stage("plan").click();
  await panel().waitFor();
  await page.locator(".segments button").nth(0).click();
  assert.equal(await panel().locator("img").count(), 0, "the summary contains no image");
  const summaryLink = panel().getByRole("link", { name: "a", exact: true });
  await summaryLink.waitFor();
  await summaryLink.click();
  const linkDialog = page.getByRole("dialog");
  await linkDialog.waitFor();
  assert.ok((await linkDialog.innerText()).includes("¿Abrir este link?"));
  await page.keyboard.press("Escape");
  await linkDialog.waitFor({ state: "detached" });
  await panel().waitFor();
  await page.keyboard.press("Escape");
  await panel().waitFor({ state: "detached" });

  // --- A merge ticket with its group -----------------------------------------------------------
  const merge = await rpcOk("branch_merge.create", {
    project_id: projectId,
    target: { name: "main", sha: repoInfo.mainSha },
    sources: [{ name: repoInfo.branchName, sha: repoInfo.branchSha }],
    client_key: `panel-e2e-merge-${Date.now()}`,
  });
  await page.goto(`${base}#/p/${projectId}/t/${merge.ticket_id}`);
  await page.reload();
  await page.locator(".stages").waitFor();
  await page.locator(".stage-group").waitFor();
  assert.ok((await page.locator(".stage-group").count()) >= 1, "the merge ticket shows its group");
  await stage("reviewer").click();
  await panel().waitFor();
  assert.equal(await panelHeading().innerText(), "Merge Reviewer");
  await shootAll("merge-ticket", async () => {
    await page.locator(".stage-group").waitFor();
    await panel().waitFor();
  });

  assert.deepEqual(errors, [], "no console errors");
  if (out) writeFileSync(join(out, "..", "agent-panel-audit.json"), JSON.stringify(audit, null, 1));
  console.log("agent panel ok", scratch, projectId, slowId, merge.ticket_id);
} catch (error) {
  if (out) {
    try {
      writeFileSync(join(out, "..", "agent-panel-audit.json"), JSON.stringify(audit, null, 1));
    } catch { /* keep going */ }
  }
  if (errors.length) console.error("page errors:", errors);
  for (const [name, path] of logs) {
    if (!existsSync(path)) continue;
    const text = readFileSync(path, "utf8");
    if (text.trim()) console.error(`${name} log (${path}):\n${text.slice(-4000)}`);
  }
  try {
    if (out && page) await page.screenshot({ path: join(out, "agent-panel-fail.png") });
    if (page) console.error("at", page.url(), "body:", (await page.locator("body").innerText().catch(() => ""))?.slice(0, 800).replace(/\n/g, " | "));
  } catch { /* page gone */ }
  console.error(error);
  process.exitCode = 1;
} finally {
  try { await browser?.close(); } catch { /* already closed */ }
  for (const entry of processes.reverse()) await stopProcess(entry.child);
}
