// Drives the chat's proposal cards, waits, open buttons and screenshots against a scratch demo service.
// Usage: node e2e/chat.mjs [OUTDIR]              (OUTDIR defaults to the shared .handoff/chat-all/shots)
// Starts its own demo service and Vite dev server in fresh temporary folders and stops both by pid.
// Inserted proposals mirror what proposals.prepare stores; the demo harness itself only proposes ticket.create.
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

const here = dirname(fileURLToPath(import.meta.url));
const uiDir = dirname(here);
const rootDir = dirname(uiDir);
const outArg = process.argv[2];
const out = outArg ? resolve(outArg) : resolve(here, "../../../.handoff/chat-all/shots");
mkdirSync(out, { recursive: true });
const factoryGraph = process.env.FACTORY_GRAPH_BIN ?? join(rootDir, ".venv", "bin", "factory-graph");
if (!existsSync(factoryGraph)) throw new Error(`missing ${factoryGraph}; set FACTORY_GRAPH_BIN`);

const baseTmp = existsSync("/tmp/opencode") ? "/tmp/opencode" : tmpdir();
const scratch = mkdtempSync(join(baseTmp, "chat-e2e-"));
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
const commitFile = (file, text, message, branch = null) => {
  if (branch) git("checkout", "-q", "-b", branch, "main");
  writeFileSync(join(repo, file), text);
  git("add", file);
  git("-c", "user.name=U", "-c", "user.email=u@example.invalid", "commit", "-qm", message);
  const sha = git("rev-parse", "HEAD");
  if (branch) git("checkout", "-q", "main");
  return sha;
};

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
      params: { client: "chat-e2e", version: "0.1.0", notify: false },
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
async function capture(name) {
  await page.screenshot({ path: join(out, `${name}.png`) });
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
async function shootAll(name, settle, height = 900) {
  if (height !== 900) await page.setViewportSize({ width: 1440, height });
  for (const [lang, theme] of [["es", "light"], ["es", "dark"], ["en", "light"], ["en", "dark"]]) {
    await setLang(lang);
    await setTheme(theme);
    await settle();
    // Let the one-second wait end so the screenshot shows the cards as the user can use them.
    await page.waitForFunction(() => {
      const buttons = [...document.querySelectorAll(".chat-lines section.proposal button")];
      return buttons.length > 0 && buttons.every((button) => !button.disabled);
    }, null, { timeout: 5000 }).catch(() => {});
    await page.waitForTimeout(120);
    await capture(`${name}-${lang}-${theme}`);
  }
  await setLang("es");
  await setTheme("light");
  if (height !== 900) await page.setViewportSize({ width: 1440, height: 900 });
  await page.waitForTimeout(80);
}
async function waitEnabled(locator, what, timeout = 4000) {
  await locator.waitFor();
  const end = Date.now() + timeout;
  while (Date.now() < end) {
    if (await locator.isEnabled().catch(() => false)) return;
    await sleep(50);
  }
  throw new Error(`timed out waiting for enabled button: ${what}`);
}

let pid = "";
let db = null;
let messageSeq = 0;
const stamp = () => new Date().toISOString().slice(0, 19) + "Z";

function insertMessage(threadId, author, text, createdAt = stamp()) {
  return Number(db.prepare("INSERT INTO messages(thread_id, author, text, created_at) VALUES (?, ?, ?, ?)")
    .run(threadId, author, text, createdAt).lastInsertRowid);
}
function insertProposals(messageId, entries) {
  const insert = db.prepare("INSERT INTO proposals(message_id, kind, params_json) VALUES (?, ?, ?)");
  for (const [kind, params] of entries) insert.run(messageId, kind, JSON.stringify(params));
}
async function addThread(title) {
  const thread = await rpcOk("chat.create", { project_id: pid });
  db.prepare("UPDATE threads SET title = ? WHERE id = ?").run(title, thread.id);
  return thread.id;
}
async function proposalThread(title, entries, text = "Te propongo esto.") {
  const threadId = await addThread(title);
  insertProposals(insertMessage(threadId, "factory", text), entries);
  return threadId;
}
async function showThread(threadId) {
  await page.goto(`${base}#/p/${pid}`);
  await page.reload();
  const select = page.locator(".chat-history select");
  await select.waitFor();
  await select.selectOption(threadId);
  await page.waitForTimeout(100);
}
const cardByTitle = (title, hasText) => {
  const base = page.locator("section.proposal").filter({ has: page.getByRole("heading", { name: title, exact: true }) });
  return hasText ? base.filter({ hasText }).first() : base.first();
};
async function patchTicket(id, patch) {
  const sets = [];
  const values = [];
  for (const [key, value] of Object.entries(patch)) {
    sets.push(`${key} = ?`);
    values.push(key === "question_json" && value !== null && typeof value !== "string" ? JSON.stringify(value) : value);
  }
  sets.push("updated_at = ?");
  values.push(stamp());
  values.push(id);
  db.prepare(`UPDATE tickets SET ${sets.join(", ")} WHERE id = ?`).run(...values);
}
async function makeTicket(title, patch = {}) {
  const made = await rpcOk("ticket.create", {
    project_id: pid, template: "free", title, fields: { description: `Descripción de ${title}.` },
    priority: "normal", assumptions: [], answers: [], start: false, client_key: null,
  });
  if (Object.keys(patch).length) patchTicket(made.id, patch);
  return made.id;
}

let base = "";
let projectDoc = null;
let integrationBranch = "";
let mainSha = "";
let mejoraSha = "";
let suciaSha = "";
let aheadSha = "";
let tickets = {};
let branchSeedTicket = "";
let mergeSeedId = "m-seed0001";
let threadIds = {};

try {
  // --- repository with two branches and one dirty worktree ---------------------------------------
  git("init", "-q", "-b", "main");
  mainSha = commitFile("README.md", "# Chat E2E\n", "Base");
  mejoraSha = commitFile("mejora.txt", "de mejora\n", "Rama mejora", "mejora");
  suciaSha = commitFile("sucia.txt", "de sucia\n", "Rama sucia", "sucia");
  const suciaWt = join(scratch, "wt-sucia");
  git("worktree", "add", "-q", suciaWt, "sucia");
  writeFileSync(join(suciaWt, "sucia.txt"), "de sucia\nsin commitear\n");

  // --- scratch demo service and Vite dev server -------------------------------------------------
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
    NODE_OPTIONS: "--max-old-space-size=1024",
  };
  spawnLogged("service", factoryGraph, ["--state-dir", stateDir, "--harness", "demo", "serve", "--socket", socketPath], { cwd: rootDir, env: isolatedEnv });
  await waitService(socketPath);
  const devPort = await freePort();
  spawnLogged("vite", process.execPath, [
    join(uiDir, "node_modules", "vite", "bin", "vite.js"), "--host", "127.0.0.1", "--port", String(devPort), "--strictPort",
  ], { cwd: uiDir, env: { ...isolatedEnv, FACTORY_GRAPH_DEV_SOCKET: socketPath, FACTORY_GRAPH_DEV_PORT: String(devPort) } });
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

  db = new DatabaseSync(assertInsideScratch(join(stateDir, "queue.db")));
  db.exec("PRAGMA busy_timeout = 10000");

  // --- project and fixtures ----------------------------------------------------------------------
  const probe = await rpcOk("project.probe", { path: repo });
  const doc = {
    ...probe.suggested, name: "Chat E2E", mode: "manual", checks: ["test -f README.md"],
    extra_ro_paths: [], try_command: null, try_network: false,
  };
  delete doc.id;
  const added = await rpcOk("project.add", { doc });
  pid = added.doc.id;
  integrationBranch = added.doc.integration_branch;
  // Integration branch ahead by one commit, so the factory merge has something to prepare.
  const intWt = join(scratch, "wt-int");
  git("worktree", "add", "-q", "-b", "int-tmp", intWt, "main");
  writeFileSync(join(intWt, "listo.txt"), "listo\n");
  execFileSync("git", ["-C", intWt, "add", "listo.txt"], { env: gitEnv });
  execFileSync("git", ["-C", intWt, "-c", "user.name=U", "-c", "user.email=u@example.invalid", "commit", "-qm", "Trabajo listo"], { env: gitEnv });
  aheadSha = execFileSync("git", ["-C", intWt, "rev-parse", "HEAD"], { env: gitEnv, encoding: "utf8" }).trim();
  git("worktree", "remove", "--force", intWt);
  git("update-ref", `refs/heads/${integrationBranch}`, aheadSha);
  projectDoc = (await rpcOk("project.list", {})).projects.find((p) => p.doc.id === pid).doc;

  tickets = {
    done: await makeTicket("Ticket terminado", { state: "done", result_json: JSON.stringify({ sha: mainSha }) }),
    hidden: await makeTicket("Ticket oculto\u202e", { state: "done" }),
    question: await makeTicket("Ticket con pregunta", {
      state: "needs_you", stage: "build",
      question_json: { interrupt_id: "i-q1", kind: "question", question: "¿Qué nombre querés para la exportación?\nPodés elegir uno o proponer otro.", context: {} },
    }),
    approval: await makeTicket("Ticket con resultado", {
      state: "needs_you", stage: "review",
      question_json: { interrupt_id: "i-a1", kind: "approval", question: "Listo para probar", context: { tree: "b".repeat(40), files: ["README.md", "demo/ejemplo.md"] } },
    }),
    running: await makeTicket("Ticket en curso", { state: "queued", stage: "build" }),
    queued: await makeTicket("Ticket en cola"),
    start: await makeTicket("Ticket para arrancar"),
    cancel: await makeTicket("Ticket para cancelar"),
    failed: await makeTicket("Ticket falló", { state: "failed", error: "falla de prueba" }),
    branchSeed: await makeTicket("Merge de ramas", { state: "queued", stage: null }),
  };
  branchSeedTicket = tickets.branchSeed;
  patchTicket(branchSeedTicket, { kind: "merge" });
  db.prepare(`INSERT INTO branch_merges(ticket_id, project_id, target_branch, target_sha, start_sha, sources_json, merge_sha, state, updated_at)
    VALUES (?, ?, 'main', ?, ?, ?, NULL, 'preparing', ?)`)
    .run(branchSeedTicket, pid, mainSha, mainSha, JSON.stringify([{ name: "mejora", sha: mejoraSha, inside: null }]), stamp());
  db.prepare(`INSERT INTO merges(ticket_id, project_id, target_branch, target_sha, integration_sha, merge_sha, state, updated_at)
    VALUES (?, ?, 'main', ?, ?, ?, 'preparing', ?)`)
    .run(mergeSeedId, pid, mainSha, aheadSha, aheadSha, stamp());

  const branches = await rpcOk("branch.list", { project_id: pid, target: "main" });
  const byName = Object.fromEntries(branches.branches.map((row) => [row.name, row]));
  assert.equal(branches.target.name, "main");
  assert.equal(byName.mejora.ahead, 1);
  assert.equal(byName.sucia.dirty, true, "sucia is checked out with uncommitted changes");

  // --- the demo answer, the wait, typing and hidden characters ---------------------------------
  threadIds.wait = await proposalThread("Espera", [["ticket.create", {
    project_id: pid, template: "feature", title: "Tarjeta vieja", fields: { description: "Un texto" },
    priority: "normal", assumptions: [], answers: [], start: false,
  }]]);
  await showThread(threadIds.wait);
  const oldCard = page.locator("section.proposal").first();
  await waitEnabled(oldCard.getByRole("button", { name: "Crear", exact: true }), "old card Crear");
  const positions = await page.evaluate(() => [...document.querySelectorAll(".chat-lines section.proposal button")]
    .filter((b) => !b.disabled)
    .map((b) => { const r = b.getBoundingClientRect(); return { x: r.x + r.width / 2, y: r.y + r.height / 2 }; }));
  assert.equal(positions.length > 0, true, "there was an active card button before the answer");
  await page.getByLabel("Mensaje", { exact: true }).fill("Agregá un botón de exportar al listado");
  await page.getByRole("button", { name: "Mandar" }).click();
  await until(async () => (await page.locator(".chat-lines section.proposal").count()) >= 2, "the demo answer card");
  const activeAtPoints = await page.evaluate((points) => points.filter((p) => {
    const el = document.elementFromPoint(p.x, p.y);
    const button = el?.closest("button");
    const card = el?.closest(".chat-lines section.proposal");
    return !!card && !!button && !button.disabled;
  }).length, positions);
  assert.equal(activeAtPoints, 0, "no active button landed under a previous button position when the answer arrived");
  const newestCard = page.locator("section.proposal").last();
  assert.equal(await newestCard.getByRole("button", { name: "Crear", exact: true }).isDisabled(), true, "a new answer starts with its card buttons disabled");
  const waitStarted = Date.now();
  await waitEnabled(newestCard.getByRole("button", { name: "Crear", exact: true }), "new card Crear after the wait", 4000);
  const waited = Date.now() - waitStarted;
  assert.ok(waited >= 500, `the wait lasted (${waited} ms)`);
  await newestCard.getByLabel("Título").fill("Título escrito mientras espera");
  await sleep(120);
  assert.equal(await newestCard.getByRole("button", { name: "Crear", exact: true }).isEnabled(), true, "typing in the title does not restart the wait");
  await page.evaluate(() => { location.hash = "#/ajustes"; });
  await page.locator("section.proposal").first().waitFor({ state: "detached" });
  await page.goBack();
  await page.locator(".chat-history select").selectOption(threadIds.wait);
  await page.locator("section.proposal").nth(1).waitFor();
  assert.equal(await page.locator("section.proposal").last().getByLabel("Título").inputValue(), "Título escrito mientras espera", "leaving the chat keeps the edited text");

  // --- cards: hidden characters in facts and under editable fields --------------------------------
  const hiddenBuild = (await rpcOk("agent.get", { id: "build" })).doc;
  await rpcOk("agent.save", { doc: { ...hiddenBuild, id: "ag-oculto", name: "Ague\u200bnte", description: "Prueba" }, base_hash: null });
  threadIds.hidden = await proposalThread("Ocultos", [
    ["ticket.create", { project_id: pid, template: "free", title: "T\u200btulo oculto", fields: { description: "Texto\u200b oculto" }, priority: "normal", assumptions: ["sup\u202euesto"], start: false }],
    ["ticket.change", { id: tickets.hidden, text: "Cambio\u200b con marca", now: false }],
    ["ticket.answer", { id: tickets.approval, text: "Respuesta\u200b propuesta", interrupt_id: "i-a1", seen: { question: { kind: "approval", question: "Pregunta\u200b oculta" } } }],
    ["ticket.reject", { id: tickets.approval, feedback: "Comentario\u200b propuesto", interrupt_id: "i-a1", tree: "b".repeat(40), seen: { files: 2 } }],
    ["branch_merge.create", { target: { name: "main\u202e", sha: mainSha }, sources: [{ name: "mejora\u200b", sha: mejoraSha }], seen: { sources: [{ name: "mejora\u200b", ahead: 1, uncommitted: false }] } }],
    ["project.update", { changes: [{ field: "name", from: "A\u200b", to: "B\u202e" }], seen: { lost: [] } }],
    ["chat.set_model", { model: "p\u202e2/m", from: "p\u200b1/m" }],
    ["open", { screen: "agents", id: "ag-oculto" }],
  ]);
  await showThread(threadIds.hidden);
  await page.locator("section.proposal").nth(7).waitFor();
  const hiddenText = await page.locator(".chat-lines").innerText();
  for (const escaped of ["T\\u200btulo", "Texto\\u200b oculto", "sup\\u202euesto", "Cambio\\u200b con marca", "Pregunta\\u200b oculta", "Respuesta\\u200b propuesta", "Comentario\\u200b propuesto", "main\\u202e", "mejora\\u200b", "A\\u200b", "B\\u202e", "p\\u200b1", "p\\u202e2", "Ague\\u200bnte"]) {
    assert.ok(hiddenText.includes(escaped), `hidden characters surfaced as ${escaped}`);
  }
  // The model still gets the real editable text in the field, with a visible line below.
  const answerCard = cardByTitle("Responder un ticket");
  assert.equal(await answerCard.getByLabel("Tu respuesta").inputValue(), "Respuesta\u200b propuesta");
  assert.ok((await answerCard.innerText()).includes("Respuesta\\u200b propuesta"), "editable answer has its visible line");

  // --- open buttons, including the two new screens ------------------------------------------------
  threadIds.open = await proposalThread("Abrir pantallas", [
    ["open", { screen: "ticket", id: tickets.done }],
    ["open", { screen: "agents", id: "build" }],
    ["open", { screen: "pipelines", id: "default" }],
    ["open", { screen: "settings" }],
    ["open", { screen: "add-project" }],
    ["open", { screen: "new-agent" }],
    ["open", { screen: "new-pipeline" }],
  ]);
  await showThread(threadIds.open);
  await page.locator("section.proposal-open").nth(6).waitFor();
  const openButtons = await page.locator("section.proposal-open button").allTextContents();
  assert.deepEqual(openButtons, [
    "Abrir el ticket «Ticket terminado»", "Abrir el agente Builder", "Abrir la pipeline Estándar",
    "Abrir los ajustes", "Abrir el diálogo para agregar un proyecto", "Abrir un agente nuevo", "Abrir una pipeline nueva",
  ]);
  // Open buttons are active right away, even while another card waits.
  threadIds.openWait = await proposalThread("Abrir sin espera", [
    ["open", { screen: "settings" }],
    ["ticket.create", { project_id: pid, template: "free", title: "En espera", fields: {}, priority: "normal", assumptions: [], start: false }],
  ]);
  await showThread(threadIds.openWait);
  await page.locator("section.proposal-open button").waitFor();
  assert.equal(await page.locator("section.proposal-open button").first().isEnabled(), true, "open button does not wait");
  assert.equal(await cardByTitle("Crear un ticket").getByRole("button", { name: "Crear", exact: true }).isDisabled(), true, "the other pending card still waits");

  for (const [label, check] of [
    ["Abrir el agente Builder", async () => { await page.waitForFunction(() => location.hash.endsWith("/agentes/build")); }],
    ["Abrir la pipeline Estándar", async () => { await page.waitForFunction(() => location.hash.endsWith("/pipelines/default")); }],
    ["Abrir los ajustes", async () => { await page.waitForFunction(() => location.hash.endsWith("/ajustes")); }],
    ["Abrir un agente nuevo", async () => { await page.waitForFunction(() => location.hash.endsWith("/nuevo-agente")); }],
    ["Abrir una pipeline nueva", async () => {
      await page.waitForFunction(() => location.hash.endsWith("/nueva-pipeline"));
      await page.getByRole("dialog", { name: "Nueva pipeline" }).waitFor();
      await page.getByRole("dialog").getByRole("button", { name: "Cerrar" }).click();
    }],
    ["Abrir el diálogo para agregar un proyecto", async () => { await page.getByRole("dialog", { name: "Agregar proyecto" }).waitFor(); await page.getByRole("dialog").getByRole("button", { name: "Cerrar" }).click(); }],
    ["Abrir el ticket «Ticket terminado»", async () => {
      await page.waitForFunction((id) => location.hash.endsWith(`/t/${id}`), tickets.done);
      await page.getByRole("heading", { name: "Ticket terminado" }).waitFor();
    }],
  ]) {
    await showThread(threadIds.open);
    await page.getByRole("button", { name: label, exact: true }).click();
    await check();
  }
  // The ticket label names the ticket, not its id.
  await showThread(threadIds.open);
  await page.getByRole("button", { name: "Abrir el ticket «Ticket terminado»", exact: true }).waitFor();
  assert.equal(await page.getByRole("button", { name: "Abrir el ticket", exact: true }).count(), 0, "the ticket button names the ticket");

  // --- old kinds: six rows on an old message, confirmed and dismissed -----------------------------
  const oldThread = await addThread("Historial viejo");
  const oldIds = [];
  for (let i = 1; i <= 240; i++) oldIds.push(insertMessage(oldThread, i % 2 ? "user" : "factory", `semilla ${i}`));
  const oldProposal = (title) => ({
    project_id: pid, template: "free", title, fields: { description: `Hacer ${title}` },
    priority: "normal", assumptions: [], answers: [], start: false,
  });
  insertProposals(oldIds[59], [
    ["ticket.create", oldProposal("viejo dismiss")],
    ["ticket.create", oldProposal("viejo confirm")],
  ]);
  await showThread(oldThread);
  await page.locator(".chat-lines .message").first().waitFor();
  for (let i = 0; i < 20; i++) {
    if (await page.locator('section.proposal input[value="viejo dismiss"]').count()) break;
    await page.locator(".chat-lines").evaluate((el) => { el.scrollTop = 0; });
    await page.waitForTimeout(250);
  }
  const oldByTitle = (title) => page.locator("section.proposal").filter({ has: page.locator(`input[value="${title}"]`) });
  const oldByText = (title) => page.locator("section.proposal").filter({ hasText: title });
  const oldDismiss = oldByTitle("viejo dismiss");
  await oldDismiss.waitFor();
  assert.equal(await page.locator(".message").count() > 100, true, "old history page loaded");
  await waitEnabled(oldDismiss.getByRole("button", { name: "Descartar" }), "old dismiss");
  await oldDismiss.getByRole("button", { name: "Descartar" }).click();
  await oldByText("viejo dismiss").getByText("descartado").waitFor();
  assert.equal(await oldByText("viejo dismiss").getByRole("button").count(), 0, "a dismissed card keeps no buttons");
  const oldConfirm = oldByTitle("viejo confirm");
  await waitEnabled(oldConfirm.getByRole("button", { name: "Crear" }), "old confirm");
  await oldConfirm.getByRole("button", { name: "Crear" }).click();
  await oldByText("viejo confirm").getByText("hecho").waitFor();
  assert.equal(await oldByText("viejo confirm").getByRole("button").count(), 0, "a confirmed card keeps no buttons");
  assert.equal(await oldByText("viejo confirm").getByRole("link", { name: "Ver el ticket" }).count(), 1, "a confirmed ticket card links to the ticket");

  // --- unreadable rows and unknown kinds: a plain line, never a button ----------------------------
  threadIds.plain = await proposalThread("Raras", [
    ["ticket.create", { noTitle: true }],
    ["ticket.answer", { id: tickets.question, text: "x" }],
    ["project.update", { changes: [], seen: { lost: [] } }],
    ["branch_merge.create", { target: { name: "main" }, sources: [], seen: { sources: [] } }],
  ]);
  await showThread(threadIds.plain);
  await page.locator("section.proposal-plain").nth(3).waitFor();
  assert.equal(await page.locator("section.proposal-plain").count(), 4);
  assert.equal(await page.locator("section.proposal button").count(), 0, "unreadable proposals have no buttons");

  // --- confirm edits and new kinds through the window ---------------------------------------------
  const fromModel = (await rpcOk("agent.get", { id: "chat" })).doc.models[0];
  threadIds.functional = await proposalThread("Funcional", [
    ["ticket.answer", { id: tickets.question, text: "La primera", interrupt_id: "i-q1", seen: { question: { kind: "question", question: "¿Qué nombre querés para la exportación?\nPodés elegir uno o proponer otro." } } }],
    ["ticket.reject", { id: tickets.approval, feedback: "Falta un test", interrupt_id: "i-a1", tree: "b".repeat(40), seen: { files: 2 } }],
    ["ticket.cancel", { id: tickets.cancel }],
    ["ticket.priority", { id: tickets.queued, priority: "high" }],
    ["ticket.interrupt", { id: tickets.running }],
    ["branch_merge.create", {
      target: { name: "main", sha: branches.target.sha },
      sources: [{ name: "mejora", sha: mejoraSha }],
      seen: { sources: [{ name: "mejora", ahead: 1, uncommitted: false }] },
    }],
    ["branch_merge.discard", { ticket_id: branchSeedTicket }],
    ["merge.prepare", {}],
    ["merge.discard", { ticket_id: mergeSeedId }],
    ["chat.set_model", { model: fromModel, from: null }],
  ]);
  await showThread(threadIds.functional);
  const functional = page.locator("section.proposal");

  const answer = cardByTitle("Responder un ticket", "¿Qué nombre querés");
  await answer.getByLabel("Tu respuesta").fill("La segunda");
  await waitEnabled(answer.getByRole("button", { name: "Responder", exact: true }), "answer Responder");
  await answer.getByRole("button", { name: "Responder", exact: true }).click();
  await answer.getByText("hecho").waitFor();
  let ticket = (await rpcOk("ticket.get", { id: tickets.question })).ticket;
  assert.equal(ticket.state, "queued");
  assert.equal(JSON.parse(db.prepare("SELECT answer_json FROM tickets WHERE id = ?").get(tickets.question).answer_json).text, "La segunda");
  assert.equal(await answer.getByRole("link", { name: "Ver el ticket" }).count(), 1);

  const reject = cardByTitle("Rechazar un resultado");
  await reject.getByLabel("¿Qué tiene que cambiar?").fill("Falta un test nuevo");
  await waitEnabled(reject.getByRole("button", { name: "Rechazar y decir por qué", exact: true }), "reject button");
  await reject.getByRole("button", { name: "Rechazar y decir por qué", exact: true }).click();
  await reject.getByText("hecho").waitFor();
  ticket = (await rpcOk("ticket.get", { id: tickets.approval })).ticket;
  assert.equal(ticket.state, "queued");
  const rejected = JSON.parse(db.prepare("SELECT answer_json FROM tickets WHERE id = ?").get(tickets.approval).answer_json);
  assert.equal(rejected.decision, "reject");
  assert.equal(rejected.text, "Falta un test nuevo");

  const cancel = cardByTitle("Cancelar un ticket");
  await waitEnabled(cancel.getByRole("button", { name: "Cancelar el ticket", exact: true }), "cancel button");
  const cancelClass = await cancel.getByRole("button", { name: "Cancelar el ticket", exact: true }).getAttribute("class");
  assert.ok(cancelClass.includes("btn-danger"), "a destructive card uses the danger button");
  await cancel.getByRole("button", { name: "Cancelar el ticket", exact: true }).click();
  await cancel.getByText("hecho").waitFor();
  assert.equal((await rpcOk("ticket.get", { id: tickets.cancel })).ticket.state, "cancelled");

  const priority = cardByTitle("Cambiar la prioridad");
  await waitEnabled(priority.getByRole("button", { name: "Cambiar", exact: true }), "priority button");
  await priority.getByRole("button", { name: "Cambiar", exact: true }).click();
  await priority.getByText("hecho").waitFor();
  assert.equal((await rpcOk("ticket.get", { id: tickets.queued })).ticket.priority, "high");

  const interrupt = cardByTitle("Pausar un ticket");
  await waitEnabled(interrupt.getByRole("button", { name: "Pausar el ticket", exact: true }), "interrupt button");
  await interrupt.getByRole("button", { name: "Pausar el ticket", exact: true }).click();
  await interrupt.getByText("hecho").waitFor();
  assert.equal(db.prepare("SELECT start FROM tickets WHERE id = ?").get(tickets.running).start, "hold");

  const branchCreate = cardByTitle("Mergear ramas");
  await waitEnabled(branchCreate.getByRole("button", { name: "Crear el ticket", exact: true }), "branch create button");
  await branchCreate.getByRole("button", { name: "Crear el ticket", exact: true }).click();
  await branchCreate.getByText("hecho").waitFor();
  const mergesAfter = (await rpcOk("branch_merge.list", { project_id: pid })).merges;
  assert.equal(mergesAfter.some((m) => m.target_branch === "main"), true, "branch merge created from the card");
  assert.equal(await branchCreate.getByRole("link", { name: "Ver el ticket" }).count(), 1);

  const branchDiscard = cardByTitle("Descartar un merge de ramas");
  await waitEnabled(branchDiscard.getByRole("button", { name: "Descartar el merge", exact: true }), "branch discard button");
  await branchDiscard.getByRole("button", { name: "Descartar el merge", exact: true }).click();
  await branchDiscard.getByText("hecho").waitFor();
  assert.equal((await rpcOk("branch_merge.get", { ticket_id: branchSeedTicket })).merge.state, "discarded");

  const mergeDiscard = cardByTitle("Descartar el merge de la factory");
  await waitEnabled(mergeDiscard.getByRole("button", { name: "Descartar el merge", exact: true }), "merge discard button");
  await mergeDiscard.getByRole("button", { name: "Descartar el merge", exact: true }).click();
  await mergeDiscard.getByText("hecho").waitFor();
  assert.equal(await mergeDiscard.getByRole("link", { name: "Ver el merge" }).count(), 1);
  assert.equal((await rpcOk("merge.status", { project_id: pid })).current ?? null, null);

  const modelCard = cardByTitle("Modelo del chat");
  await waitEnabled(modelCard.getByRole("button", { name: "Cambiar el modelo", exact: true }), "model button");
  await modelCard.getByRole("button", { name: "Cambiar el modelo", exact: true }).click();
  await modelCard.getByText("hecho").waitFor();
  const threadAfterModel = (await rpcOk("chat.threads", { project_id: pid })).threads.find((t) => t.id === threadIds.functional);
  assert.equal(threadAfterModel.model, fromModel);

  // --- out of date card: CONFLICT leaves only Discard ---------------------------------------------
  threadIds.stale = await proposalThread("Desactualizado", [[
    "project.update", { changes: [{ field: "name", from: "Nombre que ya no está", to: "Nombre nuevo" }], seen: { lost: [] } },
  ]]);
  await showThread(threadIds.stale);
  const staleCard = cardByTitle("Cambiar los ajustes del proyecto");
  await waitEnabled(staleCard.getByRole("button", { name: "Aplicar los cambios", exact: true }), "stale card button");
  await staleCard.getByRole("button", { name: "Aplicar los cambios", exact: true }).click();
  await staleCard.getByText("Cambió desde que se preparó. Pedilo de nuevo.", { exact: true }).waitFor();
  assert.equal(await staleCard.getByRole("button").count(), 1, "a stale card only keeps Discard");
  assert.equal(await staleCard.getByRole("button", { name: "Descartar", exact: true }).count(), 1);

  // --- screenshots: the design's list, Spanish and English, light and dark ------------------------
  threadIds.shotMerge = await proposalThread("Merge de ramas", [[
    "branch_merge.create", {
      target: { name: "main", sha: mainSha },
      sources: [
        { name: "mejora", sha: mejoraSha },
        { name: "sucia", sha: suciaSha },
      ],
      seen: { sources: [
        { name: "mejora", ahead: 1, uncommitted: false },
        { name: "sucia", ahead: 1, uncommitted: true },
      ] },
    },
  ]]);
  await showThread(threadIds.shotMerge);
  await cardByTitle("Mergear ramas").scrollIntoViewIfNeeded();
  await shootAll("branch-merge", async () => { await page.locator("section.proposal").first().waitFor(); });

  threadIds.shotAnswer = await proposalThread("Responder", [[
    "ticket.answer", {
      id: tickets.done, text: "La llamo export.csv y la dejo en el menú de pedidos.",
      interrupt_id: "i-q9", seen: { question: { kind: "question", question: "¿Cómo querés que se llame el archivo exportado y desde dónde se descarga?" } },
    },
  ]]);
  await showThread(threadIds.shotAnswer);
  await cardByTitle("Responder un ticket").scrollIntoViewIfNeeded();
  await shootAll("answer", async () => { await page.locator("section.proposal").first().waitFor(); });

  threadIds.shotSettings = await proposalThread("Ajustes con aviso", [[
    "project.update", {
      changes: [
        { field: "mode", from: projectDoc.mode, to: "auto" },
        { field: "checks", from: projectDoc.checks, to: ["test -f README.md", "true # corre los tests\necho otra"] },
        { field: "try_command", from: projectDoc.try_command ?? null, to: "npm run dev" },
        { field: "extra_ro_paths", from: projectDoc.extra_ro_paths, to: ["/home/ejemplo/.cargo/bin"] },
        { field: "network", from: projectDoc.network ?? null, to: true },
        { field: "try_network", from: projectDoc.try_network, to: true },
        { field: "pipeline", from: projectDoc.pipeline, to: "classic" },
      ],
      seen: { lost: ["qa", "security"] },
    },
  ]]);
  await showThread(threadIds.shotSettings);
  await cardByTitle("Cambiar los ajustes del proyecto").scrollIntoViewIfNeeded();
  const check = cardByTitle("Cambiar los ajustes del proyecto").locator(".proposal-add code").first();
  assert.equal(await check.innerText(), "true # corre los tests\necho otra", "a check with a line break shows its second line as a line");
  await shootAll("project-settings-w", async () => { await page.locator("section.proposal").first().waitFor(); }, 1400);

  threadIds.shotRemove = await proposalThread("Sacar el proyecto", [["project.remove", {}]]);
  await showThread(threadIds.shotRemove);
  await cardByTitle("Sacar el proyecto").scrollIntoViewIfNeeded();
  await shootAll("remove-project", async () => { await page.locator("section.proposal").first().waitFor(); });

  threadIds.shotModel = await proposalThread("Modelo del chat", [[
    "chat.set_model", { model: "claude-code/opus", from: null },
  ]]);
  await showThread(threadIds.shotModel);
  await cardByTitle("Modelo del chat").scrollIntoViewIfNeeded();
  await shootAll("chat-model", async () => { await page.locator("section.proposal").first().waitFor(); });

  // The out-of-date card is captured right after its failed confirm, before it can reload.
  await showThread(threadIds.stale);
  const staleShot = cardByTitle("Cambiar los ajustes del proyecto");
  await waitEnabled(staleShot.getByRole("button", { name: "Aplicar los cambios", exact: true }), "stale screenshot button");
  await staleShot.getByRole("button", { name: "Aplicar los cambios", exact: true }).click();
  await staleShot.getByText("Cambió desde que se preparó. Pedilo de nuevo.", { exact: true }).waitFor();
  await staleShot.scrollIntoViewIfNeeded();
  await shootAll("out-of-date", async () => { await page.locator(".proposal-stale").waitFor(); });

  await showThread(threadIds.open);
  await page.locator("section.proposal-open").first().scrollIntoViewIfNeeded();
  await shootAll("open-buttons", async () => { await page.locator("section.proposal-open").first().waitFor(); }, 1400);

  // --- removing the project goes to the welcome screen --------------------------------------------
  db.prepare("UPDATE tickets SET state = 'done' WHERE project_id = ? AND state = 'running'").run(pid);
  db.prepare("UPDATE tickets SET state = 'done' WHERE project_id = ? AND state = 'queued' AND start = 'now'").run(pid);
  await showThread(threadIds.shotRemove);
  const remove = cardByTitle("Sacar el proyecto");
  await waitEnabled(remove.getByRole("button", { name: "Sacar el proyecto", exact: true }), "remove button");
  await remove.getByRole("button", { name: "Sacar el proyecto", exact: true }).click();
  await page.waitForFunction(() => location.hash === "#/" || location.hash === "");
  await page.getByText("Agregá tu primer proyecto").waitFor();
  assert.equal((await rpcOk("project.list", {})).projects.length, 0, "the project was removed");

  assert.deepEqual(errors, [], "no console or page errors");
  writeFileSync(join(out, "chat-audit.json"), JSON.stringify(audit, null, 1));
  console.log("chat ok", scratch);
} catch (error) {
  try { writeFileSync(join(out, "chat-audit.json"), JSON.stringify(audit, null, 1)); } catch { /* keep going */ }
  if (errors.length) console.error("page errors:", errors);
  for (const [name, path] of logs) {
    if (!existsSync(path)) continue;
    const text = readFileSync(path, "utf8");
    if (text.trim()) console.error(`${name} log (${path}):\n${text.slice(-4000)}`);
  }
  try {
    if (page) await page.screenshot({ path: join(out, "chat-fail.png") });
    if (page) console.error("at", page.url(), "body:", (await page.locator("body").innerText().catch(() => ""))?.slice(0, 2000).replace(/\n/g, " | "));
  } catch { /* page gone */ }
  console.error(error);
  process.exitCode = 1;
} finally {
  try { db?.close(); } catch { /* already closed */ }
  try { await browser?.close(); } catch { /* already closed */ }
  for (const entry of processes.reverse()) await stopProcess(entry.child);
}
