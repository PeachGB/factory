// Drives closing and reopening project tabs against the built bundle, with the Tauri IPC stubbed.
// Usage: node e2e/tabs.mjs (run `pnpm build` in ui/ first).
import assert from "node:assert/strict";
import { existsSync } from "node:fs";
import { readFile, stat } from "node:fs/promises";
import { createServer } from "node:http";
import { extname, join, normalize, sep } from "node:path";
import { fileURLToPath } from "node:url";
import { open } from "./browser.mjs";

const root = fileURLToPath(new URL("../dist", import.meta.url));
if (!existsSync(root)) throw new Error(`missing ${root}; run the UI build first (pnpm build in ui/)`);
const types = { ".html": "text/html", ".js": "text/javascript", ".css": "text/css", ".woff2": "font/woff2", ".png": "image/png" };
const server = createServer(async (req, res) => {
  try {
    const raw = decodeURIComponent((req.url ?? "/").split("?")[0]);
    const name = raw === "/" ? "index.html" : raw.replace(/^\/+/, "");
    const file = normalize(join(root, name));
    if (!file.startsWith(root + sep) && file !== root) { res.writeHead(403).end(); return; }
    await stat(file);
    res.writeHead(200, { "content-type": types[extname(file)] ?? "application/octet-stream" });
    res.end(await readFile(file));
  } catch {
    res.writeHead(404).end();
  }
});
await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
const { port } = server.address();
const base = `http://127.0.0.1:${port}`;
const { page, errors, close } = await open({ width: 1440, height: 900 });

await page.addInitScript(() => {
  let next = 1;
  const callbacks = new Map();
  window.__TAURI_INTERNALS__ = {
    transformCallback: (callback) => { const id = next++; callbacks.set(id, callback); return id; },
    invoke: async (cmd, args) => {
      if (cmd === "bridge_state") return { connected: true, hello: { version: "test", pid: 1, cursor: 0 } };
      if (cmd === "plugin:event|listen") return 1;
      if (cmd === "plugin:event|unlisten") return null;
      if (cmd === "subscribe") return 1;
      if (cmd === "unsubscribe") return null;
      if (cmd !== "rpc") return null;
      const { method, params } = args ?? {};
      try {
        const all = JSON.parse(sessionStorage.getItem("__tabCalls") || "[]");
        all.push({ method, params });
        sessionStorage.setItem("__tabCalls", JSON.stringify(all));
      } catch { /* no storage */ }
      return answer(method, params);
    },
  };
  window.__TAURI_EVENT_PLUGIN_INTERNALS__ = { unregisterListener: () => {} };

  const now = "2026-01-02T03:04:05Z";
  const mkDoc = (id, name) => ({
    id, name, repo: `/tmp/${id}`, mode: "auto", checks: [], pipeline: "default", research_pipeline: "default",
    devops_pipeline: "default", integration_branch: "factory", target_branch: "main", extra_ro_paths: [],
    try_network: false, schema: 1,
  });
  const mkProject = (id, name, counts) => ({
    doc: mkDoc(id, name),
    counts: { failed: 0, needs_you: 0, queued: 0, requests: 0, running: 0, ...counts },
    hash: `h-${id}`, issues: [], merge: { ahead: 0, behind: 0, tickets: [] }, paused: false,
  });
  const projects = [
    mkProject("p1", "Alfa", {}),
    mkProject("p2", "Beta", { needs_you: 1 }),
    mkProject("p3", "Gama", { running: 1 }),
  ];
  const ticketRows = [{
    id: "t1", project_id: "p2", title: "Revisar la entrega", kind: "work", state: "needs_you",
    template: "feature", priority: "normal", start: "auto", created_at: now, updated_at: now,
    question_kind: "blocked", stage: null, error: null, parent_id: null, not_before: null,
  }];
  const fullTicket = (row) => ({
    ...row,
    assumptions: [], attempts: 0, changes: [], checks: [], details: "Detalle de prueba", fields: {},
    generation: 1, plan_assumptions: [], result: null, pipeline: null,
    question: row.state === "needs_you"
      ? { kind: "blocked", question: "¿Seguimos?", interrupt_id: "i1", context: {} }
      : null,
  });
  function answer(method, params) {
    switch (method) {
      case "project.list": return { cursor: 1, projects };
      case "ticket.list": {
        const states = params?.states;
        const projectId = params?.project_id;
        return {
          cursor: 0,
          tickets: ticketRows.filter((row) =>
            (!projectId || row.project_id === projectId) && (!states || states.includes(row.state))),
        };
      }
      case "ticket.get": {
        const row = ticketRows.find((item) => item.id === params?.id);
        if (!row) throw { message: "Not found", data: { kind: "NOT_FOUND" } };
        return { ticket: fullTicket(row), runs: [], cursor: 0 };
      }
      case "chat.threads": return { threads: [] };
      case "chat.messages": return { messages: [], cursor: 0, more: false };
      case "request.list": return { requests: [] };
      case "provider.list": return { providers: [] };
      case "branch_merge.list": return { merges: [] };
      case "pipeline.list": return { pipelines: [], defaults: { work: "default", merge: "default", research: "default" } };
      case "agent.list": return { agents: [] };
      case "skill.list": return { skills: [] };
      case "settings.get": return { defaults: {}, hash: "settings-h", pinned: [], values: {} };
      case "system.status": return { workers: [] };
      case "system.doctor": return { git: {}, sandbox: {}, keyring: { available: true }, service: { unit: true } };
      case "merge.status": return { ahead: 0, behind: 0, tickets: [] };
      default: return null;
    }
  }
});

const waitHash = (hash) => page.waitForFunction((value) => location.hash === value, hash);
const waitHome = (name) => page.waitForFunction((text) => document.querySelector(".home h1")?.textContent === text, name);
const tabNames = () => page.locator(".tab .tab-link .truncate").allInnerTexts();
const storedClosed = () => page.evaluate(() => JSON.parse(localStorage.getItem("closedTabs") ?? "[]"));
const closeButton = (name) => page.getByRole("button", { name: `Cerrar la pestaña de ${name}`, exact: true });
const closedButton = () => page.locator(".closed-tabs-btn");
const closedMenu = () => page.locator(".closed-tabs-list");

try {
  // The welcome route redirects to the first project that needs the user or is running, in project.list order.
  await page.goto(`${base}/`);
  await page.waitForSelector(".shell");
  await waitHash("#/p/p2");
  await waitHome("Beta");

  await page.evaluate(() => { location.hash = "#/p/p1"; });
  await waitHash("#/p/p1");
  await waitHome("Alfa");
  await page.waitForFunction(() => document.querySelectorAll(".tab").length === 3);
  assert.deepEqual(await tabNames(), ["Alfa", "Beta", "Gama"]);

  // Every tab has a real close button, outside the link, visible, with a Spanish accessible label.
  for (const name of ["Alfa", "Beta", "Gama"]) {
    const button = closeButton(name);
    await button.waitFor();
    assert.equal(await button.evaluate((el) => el.tagName), "BUTTON");
    assert.equal(await button.evaluate((el) => el.closest("a") === null), true, `${name}: close is not inside the link`);
    const box = await button.boundingBox();
    assert.ok(box && box.width > 0 && box.height > 0, `${name}: close button is visible`);
  }
  assert.equal(await page.locator('.tab-link[aria-current="page"] .truncate').innerText(), "Alfa");

  // Keyboard close of an inactive tab (Enter): route and screen stay, focus goes to the neighbour tab.
  await closeButton("Gama").focus();
  await page.keyboard.press("Enter");
  await page.waitForFunction(() => document.querySelectorAll(".tab").length === 2);
  await page.waitForFunction(() => document.activeElement?.matches(".tab-link") && document.activeElement.textContent.includes("Beta"));
  await page.waitForTimeout(100);
  assert.equal(await page.evaluate(() => location.hash), "#/p/p1");
  assert.equal(await page.locator(".home h1").innerText(), "Alfa");
  assert.deepEqual(await tabNames(), ["Alfa", "Beta"]);
  assert.deepEqual(await storedClosed(), ["p3"]);
  assert.equal(await page.locator("dialog[open]").count(), 0, "closing asks for no confirmation");
  assert.equal(await closedButton().getAttribute("aria-label"), "1 proyecto cerrado");
  assert.match(await closedButton().innerText(), /Cerradas\s*1/);

  // Closed-projects menu: Escape and click outside close it; choosing a project reopens its tab in place.
  await closedButton().click();
  await closedMenu().waitFor();
  assert.match(await closedMenu().innerText(), /Gama/);
  assert.equal(await closedButton().getAttribute("aria-expanded"), "true");
  await page.keyboard.press("Escape");
  await closedMenu().waitFor({ state: "detached" });
  await closedButton().click();
  await closedMenu().waitFor();
  await page.locator(".home h1").click();
  await closedMenu().waitFor({ state: "detached" });
  await closedButton().click();
  await closedMenu().locator("a", { hasText: "Gama" }).click();
  await waitHash("#/p/p3");
  await waitHome("Gama");
  await page.waitForFunction(() => document.querySelectorAll(".tab").length === 3);
  assert.deepEqual(await tabNames(), ["Alfa", "Beta", "Gama"], "reopened tab returns to its project.list position");
  assert.equal(await closedButton().count(), 0);

  // Middle-click closes an inactive tab once, without navigating or opening a window.
  const pagesBefore = page.context().pages().length;
  const alfaTab = page.locator(".tab", { has: page.locator(".tab-link .truncate", { hasText: "Alfa" }) });
  const alfaBox = await alfaTab.boundingBox();
  assert.ok(alfaBox);
  await page.mouse.move(alfaBox.x + alfaBox.width / 2, alfaBox.y + alfaBox.height / 2);
  await page.mouse.down({ button: "middle" });
  await page.mouse.up({ button: "middle" });
  await page.waitForFunction(() => document.querySelectorAll(".tab").length === 2);
  await page.waitForTimeout(100);
  assert.equal(page.context().pages().length, pagesBefore, "middle click opens no new window");
  assert.equal(await page.evaluate(() => location.hash), "#/p/p3");
  assert.deepEqual(await tabNames(), ["Beta", "Gama"]);
  assert.deepEqual(await storedClosed(), ["p1"]);

  // Ctrl+1..9 follows the visible tabs only and never goes to a closed project.
  await page.keyboard.press("Control+1");
  await waitHash("#/p/p2");
  await page.keyboard.press("Control+2");
  await waitHash("#/p/p3");
  await page.keyboard.press("Control+3");
  await page.waitForTimeout(100);
  assert.equal(await page.evaluate(() => location.hash), "#/p/p3");

  // Ctrl+N still opens a new ticket; closing the active tab from there goes to the left neighbour.
  await page.keyboard.press("Control+n");
  await waitHash("#/p/p3/nuevo");
  await closeButton("Gama").click();
  await waitHash("#/p/p2");
  await waitHome("Beta");
  await page.waitForFunction(() => document.querySelectorAll(".tab").length === 1);
  await page.waitForTimeout(100);
  assert.deepEqual(await tabNames(), ["Beta"], "the closed active tab does not reappear by itself");

  // Reopen two tabs from the menu, then close the active middle tab with Space: right neighbour wins.
  await closedButton().click();
  await closedMenu().locator("a", { hasText: "Alfa" }).click();
  await waitHash("#/p/p1");
  await waitHome("Alfa");
  await page.waitForFunction(() => document.querySelectorAll(".tab").length === 2);
  await closedButton().click();
  await closedMenu().locator("a", { hasText: "Gama" }).click();
  await waitHash("#/p/p3");
  await waitHome("Gama");
  await page.waitForFunction(() => document.querySelectorAll(".tab").length === 3);
  assert.deepEqual(await tabNames(), ["Alfa", "Beta", "Gama"]);
  await page.locator(".tab-link", { hasText: "Beta" }).click();
  await waitHash("#/p/p2");
  await waitHome("Beta");
  await closeButton("Beta").focus();
  await page.keyboard.press("Space");
  await waitHash("#/p/p3");
  await waitHome("Gama");
  await page.waitForFunction(() => document.querySelectorAll(".tab").length === 2);
  assert.deepEqual(await tabNames(), ["Alfa", "Gama"]);
  assert.deepEqual(await storedClosed(), ["p2"]);

  // Closing the active tab last in order goes left; closing the last tab shows the closed-tabs screen.
  await closeButton("Gama").click();
  await waitHash("#/p/p1");
  await waitHome("Alfa");
  await closeButton("Alfa").click();
  await waitHash("#/");
  await page.locator(".gate h2").waitFor();
  await page.waitForTimeout(150);
  assert.equal(await page.evaluate(() => location.hash), "#/", "the last-tab screen does not redirect to a closed project");
  assert.equal(await page.locator(".gate h2").innerText(), "No hay pestañas abiertas");
  assert.equal(await page.getByText("Agregá tu primer proyecto").count(), 0);
  assert.deepEqual(await page.locator(".closed-links a").allInnerTexts(), ["Alfa", "Beta", "Gama"]);
  assert.ok(await page.locator(".gate").getByRole("button", { name: "Agregar proyecto" }).isVisible());

  // Reopen a project from the last-tab screen.
  await page.locator(".closed-link", { hasText: "Beta" }).click();
  await waitHash("#/p/p2");
  await waitHome("Beta");
  await page.waitForFunction(() => document.querySelectorAll(".tab").length === 1);
  assert.deepEqual(await tabNames(), ["Beta"]);

  // An inbox ticket of a closed project stays visible and opening it reopens the project's tab.
  await closeButton("Beta").click();
  await waitHash("#/");
  await page.locator(".gate h2").waitFor();
  await page.getByRole("button", { name: /Te necesita/ }).click();
  const inbox = page.locator(".inbox-list:not(.closed-tabs-list)");
  await inbox.waitFor();
  assert.match(await inbox.innerText(), /Revisar la entrega/);
  assert.match(await inbox.innerText(), /Beta/);
  await inbox.locator("a", { hasText: "Revisar la entrega" }).click();
  await waitHash("#/p/p2/t/t1");
  await page.locator(".ticket-page h1").waitFor();
  assert.equal(await page.locator(".ticket-page h1").innerText(), "Revisar la entrega");
  await page.waitForFunction(() => document.querySelectorAll(".tab").length === 1);
  assert.deepEqual(await tabNames(), ["Beta"]);
  assert.ok(!(await storedClosed()).includes("p2"), "opening the ticket reopened the project's tab");

  // Closing an inactive tab on Pipelines, Agents and Settings leaves the route and screen untouched.
  await closedButton().click();
  await closedMenu().locator("a", { hasText: "Alfa" }).click();
  await waitHash("#/p/p1");
  await waitHome("Alfa");
  await closedButton().click();
  await closedMenu().locator("a", { hasText: "Gama" }).click();
  await waitHash("#/p/p3");
  await waitHome("Gama");
  await page.waitForFunction(() => document.querySelectorAll(".tab").length === 3);

  await page.locator('.tools a[href="#/pipelines"]').click();
  await waitHash("#/pipelines");
  await page.locator(".pipe-list").waitFor();
  await closeButton("Alfa").click();
  await page.waitForFunction(() => document.querySelectorAll(".tab").length === 2);
  await page.waitForTimeout(100);
  assert.equal(await page.evaluate(() => location.hash), "#/pipelines");
  assert.ok(await page.locator(".pipe-list").isVisible());

  await page.locator('.tools a[href="#/agentes"]').click();
  await waitHash("#/agentes");
  await page.locator(".agents-page").waitFor();
  await closeButton("Gama").focus();
  await page.keyboard.press("Space");
  await page.waitForFunction(() => document.querySelectorAll(".tab").length === 1);
  await page.waitForTimeout(100);
  assert.equal(await page.evaluate(() => location.hash), "#/agentes");
  assert.ok(await page.locator(".agents-page").isVisible());

  await closedButton().click();
  await closedMenu().locator("a", { hasText: "Gama" }).click();
  await waitHash("#/p/p3");
  await waitHome("Gama");
  await page.locator('.tools a[href="#/ajustes"]').click();
  await waitHash("#/ajustes");
  await page.locator(".form-page h1").waitFor();
  assert.equal(await page.locator(".form-page h1").innerText(), "Ajustes");
  await closeButton("Beta").click();
  await page.waitForFunction(() => document.querySelectorAll(".tab").length === 1);
  await page.waitForTimeout(100);
  assert.equal(await page.evaluate(() => location.hash), "#/ajustes");
  assert.equal(await page.locator(".form-page h1").innerText(), "Ajustes");

  // Closing the last tab while on Settings does not leave Settings; the start route shows the reopen screen.
  await closeButton("Gama").click();
  await page.waitForFunction(() => document.querySelectorAll(".tab").length === 0);
  await page.waitForTimeout(100);
  assert.equal(await page.evaluate(() => location.hash), "#/ajustes");
  assert.equal(await page.locator(".form-page h1").innerText(), "Ajustes");
  await page.evaluate(() => { location.hash = "#/"; });
  await waitHash("#/");
  await page.locator(".gate h2").waitFor();
  await page.waitForTimeout(150);
  assert.equal(await page.evaluate(() => location.hash), "#/");
  assert.equal(await page.locator(".gate h2").innerText(), "No hay pestañas abiertas");
  await page.locator(".closed-link", { hasText: "Alfa" }).click();
  await waitHash("#/p/p1");
  await waitHome("Alfa");
  await page.waitForFunction(() => document.querySelectorAll(".tab").length === 1);

  // Closed tabs survive a reload, and a direct link to a closed project opens its tab again.
  await page.reload();
  await page.waitForSelector(".shell");
  await waitHash("#/p/p1");
  await waitHome("Alfa");
  await page.waitForFunction(() => document.querySelectorAll(".tab").length === 1);
  assert.deepEqual(await tabNames(), ["Alfa"]);
  assert.deepEqual((await storedClosed()).slice().sort(), ["p2", "p3"]);
  assert.equal(await closedButton().getAttribute("aria-label"), "2 proyectos cerrados");

  await page.evaluate(() => { location.hash = "#/p/p2"; });
  await waitHash("#/p/p2");
  await waitHome("Beta");
  await page.waitForFunction(() => document.querySelectorAll(".tab").length === 2);
  assert.deepEqual(await tabNames(), ["Alfa", "Beta"]);
  assert.deepEqual(await storedClosed(), ["p3"]);

  // Closing the active Beta tab goes left to Alfa; the welcome route then picks only among open tabs.
  await closeButton("Beta").click();
  await waitHash("#/p/p1");
  await waitHome("Alfa");
  await page.waitForFunction(() => document.querySelectorAll(".tab").length === 1);
  await page.evaluate(() => { location.hash = "#/"; });
  await waitHash("#/p/p1");
  await waitHome("Alfa");
  await page.waitForTimeout(100);
  assert.equal(await page.evaluate(() => location.hash), "#/p/p1", "welcome never redirects to a closed project");

  // English labels for the close button and the closed-projects control.
  await page.locator('.tools a[href="#/ajustes"]').click();
  await waitHash("#/ajustes");
  await page.locator(".form-page h1").waitFor();
  await page.getByLabel("Idioma").selectOption("en");
  await page.waitForFunction(() => document.querySelector(".form-page h1")?.textContent === "Settings");
  const englishClose = page.getByRole("button", { name: "Close Alfa tab", exact: true });
  await englishClose.waitFor();
  assert.equal(await englishClose.evaluate((el) => el.tagName), "BUTTON");
  assert.equal(await closedButton().getAttribute("aria-label"), "2 closed projects");
  assert.match(await closedButton().innerText(), /Closed\s*2/);
  await closedButton().click();
  await closedMenu().waitFor();
  assert.match(await closedMenu().innerText(), /Beta/);
  assert.match(await closedMenu().innerText(), /Gama/);
  await page.keyboard.press("Escape");
  await closedMenu().waitFor({ state: "detached" });

  // No step in the whole run changed project or ticket data through the service.
  const calls = await page.evaluate(() => JSON.parse(sessionStorage.getItem("__tabCalls") || "[]"));
  const forbidden = calls.filter(({ method }) =>
    ["project.add", "project.remove", "project.update", "project.pause"].includes(method) ||
    (method.startsWith("ticket.") && !["ticket.list", "ticket.get"].includes(method)));
  assert.deepEqual(forbidden, [], `data-changing calls: ${JSON.stringify(forbidden)}`);
  if (errors.length) throw new Error("page errors: " + errors.join(" | "));
  console.log("project tabs: close, reopen, welcome, persistence and labels ok");
} catch (error) {
  if (errors.length) console.error("page errors:", errors);
  console.error(error);
  process.exitCode = 1;
} finally {
  await close();
  server.close();
}
