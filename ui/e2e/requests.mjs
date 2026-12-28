// Drives external request cards against a real UI: node e2e/requests.mjs BASE OUTDIR [SOCKET]
// The demo service (with FACTORY_GRAPH_DEMO_DELAY_MS small) and `pnpm dev` are already running at
// BASE; SOCKET defaults to FACTORY_GRAPH_SOCKET or FACTORY_GRAPH_DEV_SOCKET. The script builds its
// own temporary repositories and projects and talks to the service's external socket for creates.
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { mkdirSync, mkdtempSync, writeFileSync } from "node:fs";
import { connect } from "node:net";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { chromium } from "playwright-core";

const [base, out, socketArg] = process.argv.slice(2);
if (!base || !out) throw new Error("usage: node e2e/requests.mjs BASE OUTDIR [SERVICE_SOCKET]");
const socket = socketArg ?? process.env.FACTORY_GRAPH_SOCKET ?? process.env.FACTORY_GRAPH_DEV_SOCKET;
if (!socket) throw new Error("pass the service socket or set FACTORY_GRAPH_SOCKET / FACTORY_GRAPH_DEV_SOCKET");
mkdirSync(out, { recursive: true });

const gitEnv = { ...process.env, GIT_CONFIG_GLOBAL: "/dev/null", GIT_CONFIG_SYSTEM: "/dev/null" };
function makeRepo(name) {
  const repo = mkdtempSync(join(tmpdir(), `requests-ui-${name}-`));
  const git = (...args) => execFileSync("git", ["-C", repo, ...args], { env: gitEnv, encoding: "utf8" }).trim();
  git("init", "-q", "-b", "main");
  writeFileSync(join(repo, "README.md"), `# ${name}\n`);
  git("add", "README.md");
  git("-c", "user.name=U", "-c", "user.email=u@example.invalid", "commit", "-qm", "Base");
  return repo;
}

async function externalCall(method, params, client = "e2e-chat") {
  return new Promise((resolve, reject) => {
    const sock = connect(socket);
    let buffer = "";
    let done = false;
    const timer = setTimeout(() => finish(new Error(`${method}: timed out`)), 15000);
    const cleanup = () => sock.destroy();
    const finish = (error, value) => {
      if (done) return;
      done = true;
      clearTimeout(timer);
      cleanup();
      if (error) reject(error); else resolve(value);
    };
    const write = (id, name, body) => sock.write(`${JSON.stringify({ jsonrpc: "2.0", id, method: name, params: body })}\n`);
    sock.setEncoding("utf8");
    sock.on("connect", () => write(1, "system.hello", {
      client: "requests-e2e", version: "0.1.0", notify: false, external: client,
    }));
    sock.on("error", (error) => finish(error));
    sock.on("data", (chunk) => {
      buffer += chunk;
      for (;;) {
        const end = buffer.indexOf("\n");
        if (end < 0) break;
        const line = buffer.slice(0, end);
        buffer = buffer.slice(end + 1);
        if (!line.trim()) continue;
        const message = JSON.parse(line);
        if (message.id === 1) {
          if (message.error) return finish(new Error(`system.hello: ${JSON.stringify(message.error)}`));
          write(2, method, params);
        } else if (message.id === 2) {
          if (message.error) return finish(new Error(`${method}: ${JSON.stringify(message.error)}`));
          finish(null, message.result);
        }
      }
    });
  });
}

const browser = await chromium.launch({ executablePath: process.env.CHROMIUM ?? "/usr/bin/chromium" });
const context = await browser.newContext();
const page = await context.newPage();
page.setDefaultTimeout(20000);
const errors = [];
const audit = {};
function watch(p) {
  p.on("console", (m) => m.type() === "error" && errors.push(m.text()));
  p.on("pageerror", (e) => errors.push(e.message));
}
watch(page);
await page.addInitScript(() => {
  if (!localStorage.getItem("lang")) localStorage.setItem("lang", "es");
  if (!localStorage.getItem("theme")) localStorage.setItem("theme", "light");
});

const shot = (name, p = page) => p.screenshot({ path: `${out}/${name}.png` }).then(async () => {
  audit[name] = await p.evaluate(() => {
    const clipped = [];
    for (const el of document.querySelectorAll("body *")) {
      if (el.clientWidth <= 0 || el.scrollWidth - el.clientWidth <= 1) continue;
      if (el.closest("pre")) continue;
      const cls = typeof el.className === "string" ? el.className.split(" ").join(".") : "";
      clipped.push(`${el.tagName.toLowerCase()}.${cls} (${el.scrollWidth - el.clientWidth}px cut): ${(el.textContent || "").trim().slice(0, 50)}`);
    }
    return { url: location.hash, text: document.body.innerText, clipped };
  });
});

async function rpcOn(p, method, params) {
  return p.evaluate(async ({ method, params }) => {
    const token = document.querySelector('meta[name="factory-dev-token"]')?.getAttribute("content") ?? "";
    const answer = await fetch("/__factory/rpc", {
      method: "POST", headers: { "content-type": "application/json", "x-factory-token": token },
      body: JSON.stringify({ method, params }),
    });
    return answer.json();
  }, { method, params });
}
const rpc = (method, params) => rpcOn(page, method, params);

async function until(predicate, what, timeout = 150000) {
  const end = Date.now() + timeout;
  for (;;) {
    const found = await predicate();
    if (found) return found;
    if (Date.now() > end) throw new Error(`timed out waiting for ${what}`);
    await page.waitForTimeout(250);
  }
}

async function shootAll(name, settle, english = true) {
  await settle();
  await shot(`${name}-light`);
  await page.evaluate(() => localStorage.setItem("theme", "dark"));
  await page.reload();
  await settle();
  await shot(`${name}-dark`);
  await page.evaluate(() => { localStorage.setItem("theme", "light"); localStorage.setItem("lang", "en"); });
  await page.reload();
  await settle();
  if (english) await shot(`${name}-en`);
  await page.evaluate(() => localStorage.setItem("lang", "es"));
  await page.reload();
  await settle();
}

const cardWith = (p, text) => p.locator("article.call").filter({ hasText: text }).first();

async function addProject(repo, name, mode) {
  const probe = await rpc("project.probe", { path: repo });
  assert.equal(probe.error ?? null, null, `project.probe ${name}`);
  const doc = { ...probe.result.suggested, name, mode, checks: [] };
  delete doc.id;
  const added = await rpc("project.add", { doc });
  assert.equal(added.error ?? null, null, `project.add ${name}`);
  return added.result.doc.id;
}

try {
  await page.goto(base);
  await page.waitForSelector(".shell, .gate");
  const autoId = await addProject(makeRepo("auto"), "Pedidos automáticos", "auto");
  const manualId = await addProject(makeRepo("manual"), "Pedidos manuales", "manual");

  // --- a project without requests has no request layout at all -----------------------------------
  await page.goto(`${base}#/p/${autoId}`);
  await page.reload();
  await page.locator(".home-head").waitFor();
  assert.equal(await page.getByText("Pedidos de chats externos").count(), 0, "no request section without requests");
  const before = await page.locator(".home-main").evaluate((el) => ({
    html: el.innerHTML.length, height: el.getBoundingClientRect().height, children: el.children.length,
  }));
  await page.waitForTimeout(500);
  const after = await page.locator(".home-main").evaluate((el) => ({
    html: el.innerHTML.length, height: el.getBoundingClientRect().height, children: el.children.length,
  }));
  assert.deepEqual(after, before, "no layout change when there are no requests");
  await shootAll("00-project-without-requests", () => page.locator(".home-head").waitFor());

  // --- automatic project: a pending request -------------------------------------------------------
  const autoTitle = "Agregar exportación CSV";
  const autoReq = await externalCall("external.create", {
    project_id: autoId, template: "feature", title: autoTitle,
    fields: { description: "Queremos exportar los pedidos a CSV desde la lista." },
  });
  assert.equal(autoReq.request_state, "pending", "external.create files a pending request");
  const autoCard = cardWith(page, autoTitle);
  await autoCard.waitFor();
  await autoCard.getByText("Ticket nuevo", { exact: true }).waitFor();
  await autoCard.getByText(/El cliente dice ser «e2e-chat» \(sin verificar\)/).waitFor();
  await autoCard.getByText("feature", { exact: true }).waitFor();
  await autoCard.getByText("El proyecto está en automático: al confirmar, empieza cuando le toque.").waitFor();
  await autoCard.getByRole("button", { name: "Confirmar", exact: true }).waitFor();
  assert.equal(await autoCard.getByRole("button", { name: "Confirmar y empezar", exact: true }).count(), 0);
  await shootAll("02-requests-auto", () => cardWith(page, autoTitle).waitFor());

  // --- a done ticket, a change to it, and the long hostile request --------------------------------
  const made = await rpc("ticket.create", {
    project_id: autoId, template: "feature", title: "Ticket terminado",
    fields: { description: "Un ticket que ya terminó." }, priority: "normal",
    assumptions: [], answers: [], start: true, client_key: null,
  });
  assert.equal(made.error ?? null, null, "ticket.create for done target");
  const doneId = made.result.id;
  await until(async () => (await rpc("ticket.get", { id: doneId })).result.ticket.state === "done", "done target ticket");
  const changeText = "Agregá una columna de moneda al export.";
  const changeReq = await externalCall("external.change", { id: doneId, text: changeText });
  const changeCard = cardWith(page, changeText);
  await changeCard.waitFor();
  await changeCard.getByText("Cambio para «Ticket terminado»").waitFor();
  await changeCard.getByText("Ese ticket ya terminó o se está integrando: se crea uno nuevo, que empieza solo.").waitFor();
  await shootAll("03-change-done", () => cardWith(page, changeText).waitFor());

  const longToken = "x".repeat(2500);
  const hostileDescription = [
    "<!-- hidden -->", "[a](http://b)", "![x](http://c)", longToken, "Última línea visible.",
  ].join("\n");
  const hostileTitle = "Texto hostil";
  const hostileReq = await externalCall("external.create", {
    project_id: autoId, template: "feature", title: hostileTitle,
    fields: { description: hostileDescription },
  });
  const hostileCard = cardWith(page, hostileTitle);
  await hostileCard.waitFor();
  const pre = hostileCard.locator("pre.well");
  const preText = await pre.textContent();
  assert.ok(preText.includes("<!-- hidden -->"), "HTML comment shown literally");
  assert.ok(preText.includes("[a](http://b)"), "markdown link shown literally");
  assert.ok(preText.includes("![x](http://c)"), "markdown image shown literally");
  assert.ok(preText.includes(longToken), "long hostile text shown in full");
  assert.ok(preText.includes("Última línea visible."), "end of long hostile text is present");
  assert.equal(await hostileCard.locator("a, img").count(), 0, "hostile text creates no link or image");
  const geometry = await pre.evaluate((el) => ({
    scrollHeight: el.scrollHeight, clientHeight: el.clientHeight,
    scrollWidth: el.scrollWidth, clientWidth: el.clientWidth,
    overflowY: getComputedStyle(el).overflowY,
  }));
  assert.ok(geometry.scrollHeight <= geometry.clientHeight + 1, `hostile text has no inner vertical scroll: ${JSON.stringify(geometry)}`);
  assert.ok(geometry.scrollWidth <= geometry.clientWidth + 1, `hostile text wraps without horizontal scroll: ${JSON.stringify(geometry)}`);
  assert.notEqual(geometry.overflowY, "scroll");
  assert.notEqual(geometry.overflowY, "auto");
  await shootAll("04-long-hostile", () => cardWith(page, hostileTitle).waitFor());

  // --- discard -------------------------------------------------------------------------------------
  await cardWith(page, hostileTitle).getByRole("button", { name: "Descartar", exact: true }).click();
  await cardWith(page, hostileTitle).waitFor({ state: "detached" });
  const discarded = await rpc("request.list", { project_id: autoId, states: ["discarded"] });
  assert.ok(discarded.result.requests.some((r) => r.id === hostileReq.request_id), "discard is recorded");

  // --- ticket page: pending change, then the confirmed provenance line ----------------------------
  await page.goto(`${base}#/p/${autoId}/t/${doneId}`);
  await page.reload();
  const ticketChangeCard = cardWith(page, changeText);
  await ticketChangeCard.waitFor();
  await ticketChangeCard.getByText("Cambio para «Ticket terminado»").waitFor();
  await shootAll("06-ticket-pending-change", () => cardWith(page, changeText).waitFor());

  await page.goto(`${base}#/p/${autoId}`);
  await page.reload();
  await cardWith(page, autoTitle).getByRole("button", { name: "Confirmar", exact: true }).click();
  await cardWith(page, autoTitle).waitFor({ state: "detached" });
  const confirmed = await rpc("request.list", { project_id: autoId, states: ["confirmed"] });
  const createdRequest = confirmed.result.requests.find((r) => r.id === autoReq.request_id);
  assert.ok(createdRequest?.ticket_id, "confirm returns the new ticket through request.list");
  const madeTicket = createdRequest.ticket_id;
  await page.goto(`${base}#/p/${autoId}/t/${madeTicket}`);
  await page.reload();
  await page.locator(".ticket-page").getByText("e2e-chat").waitFor();
  await page.getByText(/Lo pidió un chat externo que dice ser «e2e-chat»\. Lo confirmaste/).waitFor();
  await shootAll("07-ticket-provenance", () => page.locator(".ticket-page").getByText("e2e-chat").waitFor());

  // --- manual project: confirm waits in the queue -------------------------------------------------
  await page.goto(`${base}#/p/${manualId}`);
  await page.reload();
  const manualTitle = "Revisar textos de la tienda";
  const manualReq = await externalCall("external.create", {
    project_id: manualId, template: "feature", title: manualTitle,
    fields: { description: "Revisar los textos visibles de la tienda." },
  });
  const manualCard = cardWith(page, manualTitle);
  await manualCard.waitFor();
  await manualCard.getByText("Al confirmar queda en la cola, sin empezar.").waitFor();
  await manualCard.getByRole("button", { name: "Confirmar", exact: true }).waitFor();
  await manualCard.getByRole("button", { name: "Confirmar y empezar", exact: true }).waitFor();
  await shootAll("05-requests-manual", () => cardWith(page, manualTitle).waitFor());
  await cardWith(page, manualTitle).getByRole("button", { name: "Confirmar", exact: true }).click();
  await cardWith(page, manualTitle).waitFor({ state: "detached" });
  const manualConfirmed = await rpc("request.list", { project_id: manualId, states: ["confirmed"] });
  const manualMade = manualConfirmed.result.requests.find((r) => r.id === manualReq.request_id);
  assert.ok(manualMade?.ticket_id, "manual confirm creates a ticket");
  const manualTicket = await rpc("ticket.get", { id: manualMade.ticket_id });
  assert.equal(manualTicket.result.ticket.state, "queued", "manual confirm does not start the ticket");

  // --- an error after a double decision (events blocked on the stale page) ------------------------
  for (const [suffix, theme, lang] of [["light", "light", "es"], ["dark", "dark", "es"], ["en", "light", "en"]]) {
    const title = `Doble decisión ${suffix}`;
    const staleReq = await externalCall("external.create", {
      project_id: autoId, template: "feature", title,
      fields: { description: `Pedido para ${suffix}.` },
    });
    const staleContext = await browser.newContext();
    const stalePage = await staleContext.newPage();
    stalePage.setDefaultTimeout(20000);
    watch(stalePage);
    await stalePage.addInitScript(({ theme, lang }) => {
      localStorage.setItem("theme", theme);
      localStorage.setItem("lang", lang);
    }, { theme, lang });
    await stalePage.route("**/__factory/events", (route) => route.fulfill({
      status: 200, contentType: "application/x-ndjson", body: "",
    }));
    await stalePage.goto(`${base}#/p/${autoId}`);
    const staleCard = cardWith(stalePage, title);
    await staleCard.waitFor();
    await staleCard.getByText(lang === "en" ? "New ticket" : "Ticket nuevo", { exact: true }).waitFor();
    const settled = await rpc("request.discard", { id: staleReq.request_id });
    assert.equal(settled.error ?? null, null, "other window decides the request");
    await staleCard.getByRole("button", { name: lang === "en" ? "Confirm" : "Confirmar", exact: true }).click();
    const notice = stalePage.locator(".notice-bad");
    await notice.waitFor();
    const expectedError = lang === "en"
      ? "That can't be done anymore: the state changed while you were looking. Check it and try again."
      : "Eso ya no se puede hacer: el estado cambió mientras mirabas. Revisalo y probá de nuevo.";
    assert.ok((await notice.innerText()).includes(expectedError), `error after double decision (${suffix})`);
    await cardWith(stalePage, title).waitFor({ state: "detached" });
    assert.equal(await cardWith(stalePage, title).count(), 0, "the stale card disappears after the failed decision reloads");
    await shot(`08-error-double-decision-${suffix}`, stalePage);
    await staleContext.close();
  }

  // --- a request decided in another live window ---------------------------------------------------
  const windowTitle = "Decidido en otra ventana";
  const windowReq = await externalCall("external.create", {
    project_id: autoId, template: "feature", title: windowTitle,
    fields: { description: "Este pedido se descarta desde otra ventana." },
  });
  await page.goto(`${base}#/p/${autoId}`);
  await page.reload();
  await cardWith(page, windowTitle).waitFor();
  const other = await context.newPage();
  other.setDefaultTimeout(20000);
  watch(other);
  await other.goto(`${base}#/p/${autoId}`);
  await other.locator(".home-head").waitFor();
  await cardWith(other, windowTitle).waitFor();
  await page.evaluate(() => { window.__requestsNoReload = true; });
  await cardWith(other, windowTitle).getByRole("button", { name: "Descartar", exact: true }).click();
  await cardWith(other, windowTitle).waitFor({ state: "detached" });
  await cardWith(page, windowTitle).waitFor({ state: "detached" });
  assert.equal(await page.evaluate(() => window.__requestsNoReload), true, "the first page updates without reloading");
  const decided = await rpc("request.list", { project_id: autoId, states: ["discarded"] });
  assert.ok(decided.result.requests.some((r) => r.id === windowReq.request_id), "the other window's decision is final");
  await other.close();

  // --- security B1: a click must not land on a card that replaced another one ---------------------
  const securityFailures = [];
  async function securityTest(name, work) {
    try {
      await work();
      console.log("security ok:", name);
    } catch (error) {
      securityFailures.push(`${name}: ${error.message}`);
      console.error("security FAIL:", name, error.message);
    }
  }
  async function requestStates(projectId) {
    const result = await rpc("request.list", { project_id: projectId, states: ["pending", "confirmed", "discarded"] });
    assert.equal(result.error ?? null, null, "request.list for security checks");
    return result.result.requests;
  }
  async function waitEnabled(locator, what, timeout = 6000) {
    const end = Date.now() + timeout;
    for (;;) {
      if (await locator.isEnabled()) return;
      if (Date.now() > end) throw new Error(`timed out waiting for enabled: ${what}`);
      await page.waitForTimeout(50);
    }
  }
  async function doubleClickAt(locator, gap, what) {
    await locator.scrollIntoViewIfNeeded();
    await waitEnabled(locator, what);
    const box = await locator.boundingBox();
    assert.ok(box, `button box for ${what}`);
    const x = box.x + box.width / 2;
    const y = box.y + box.height / 2;
    await page.mouse.click(x, y);
    await page.waitForTimeout(gap);
    await page.mouse.click(x, y);
  }
  const sameDescription = "Texto de la misma longitud para las dos tarjetas.";
  async function doubleClickCase(name, mode, gap, projectName) {
    await securityTest(name, async () => {
      const projectId = await addProject(makeRepo(name.replace(/\W+/g, "-")), projectName, mode);
      await page.goto(`${base}#/p/${projectId}`);
      await page.reload();
      await page.locator(".home-head").waitFor();
      const first = await externalCall("external.create", {
        project_id: projectId, template: "feature", title: "Prueba uno",
        fields: { description: sameDescription },
      });
      const second = await externalCall("external.create", {
        project_id: projectId, template: "feature", title: "Prueba dos",
        fields: { description: sameDescription },
      });
      const firstCard = cardWith(page, "Prueba uno");
      const secondCard = cardWith(page, "Prueba dos");
      await firstCard.waitFor();
      await secondCard.waitFor();
      const label = mode === "manual" ? "Confirmar y empezar" : "Confirmar";
      await doubleClickAt(secondCard.getByRole("button", { name: label, exact: true }), gap, name);
      await until(async () => {
        const found = (await requestStates(projectId)).find((r) => r.id === second.request_id);
        return found?.state === "confirmed";
      }, `${name} first confirmation`, 5000);
      await page.waitForTimeout(gap + 300);
      const requests = (await requestStates(projectId)).filter((r) => r.id === first.request_id || r.id === second.request_id);
      const a = requests.find((r) => r.id === first.request_id);
      const b = requests.find((r) => r.id === second.request_id);
      assert.equal(b.state, "confirmed", `${name}: the clicked request is confirmed`);
      assert.equal(a.state, "pending", `${name}: the unread request under the pointer stays pending`);
      assert.equal(requests.filter((r) => r.state === "confirmed").length, 1, `${name}: exactly one confirmed`);
    });
  }
  await doubleClickCase("Confirmar 180ms", "auto", 180, "Seguridad confirmar 180");
  await doubleClickCase("Confirmar 350ms", "auto", 350, "Seguridad confirmar 350");
  await doubleClickCase("Confirmar y empezar 180ms", "manual", 180, "Seguridad empezar 180");
  await doubleClickCase("Confirmar y empezar 350ms", "manual", 350, "Seguridad empezar 350");

  await securityTest("A request arriving 150ms before a click stays pending", async () => {
    const projectId = await addProject(makeRepo("security-arrival"), "Seguridad llegada", "auto");
    await page.goto(`${base}#/p/${projectId}`);
    await page.reload();
    await page.locator(".home-head").waitFor();
    const first = await externalCall("external.create", {
      project_id: projectId, template: "feature", title: "Llegada uno",
      fields: { description: sameDescription },
    });
    const button = cardWith(page, "Llegada uno").getByRole("button", { name: "Confirmar", exact: true });
    await button.waitFor();
    await button.scrollIntoViewIfNeeded();
    await waitEnabled(button, "existing card button");
    const box = await button.boundingBox();
    assert.ok(box, "existing card button box");
    const x = box.x + box.width / 2;
    const y = box.y + box.height / 2;
    const arrival = Date.now();
    const late = await externalCall("external.create", {
      project_id: projectId, template: "feature", title: "Llegada dos",
      fields: { description: sameDescription },
    });
    await cardWith(page, "Llegada dos").waitFor();
    const elapsed = Date.now() - arrival;
    if (elapsed < 150) await page.waitForTimeout(150 - elapsed);
    await page.mouse.click(x, y);
    await page.waitForTimeout(400);
    const requests = (await requestStates(projectId)).filter((r) => r.id === first.request_id || r.id === late.request_id);
    assert.equal(requests.find((r) => r.id === late.request_id)?.state, "pending", "the late-arriving request stays pending");
    assert.equal(requests.find((r) => r.id === first.request_id)?.state, "pending", "the request that moved down stays pending");
  });

  await securityTest("Buttons work again after the settle second", async () => {
    const projectId = await addProject(makeRepo("security-settle"), "Seguridad espera", "auto");
    await page.goto(`${base}#/p/${projectId}`);
    await page.reload();
    await page.locator(".home-head").waitFor();
    const request = await externalCall("external.create", {
      project_id: projectId, template: "feature", title: "Espera uno",
      fields: { description: sameDescription },
    });
    const card = cardWith(page, "Espera uno");
    await card.waitFor();
    const confirm = card.getByRole("button", { name: "Confirmar", exact: true });
    const discard = card.getByRole("button", { name: "Descartar", exact: true });
    assert.equal(await confirm.isDisabled(), true, "Confirm is held briefly after the cards change");
    assert.equal(await discard.isDisabled(), true, "Discard is held briefly after the cards change");
    await waitEnabled(confirm, "Confirm after the settle second");
    await confirm.click();
    await card.waitFor({ state: "detached" });
    await until(async () => {
      const found = (await requestStates(projectId)).find((r) => r.id === request.request_id);
      return found?.state === "confirmed";
    }, "confirm works after the settle second", 5000);
  });

  if (securityFailures.length) throw new Error(`security checks failed:\n${securityFailures.join("\n")}`);
  assert.deepEqual(errors, [], "no console errors");
  writeFileSync(join(out, "..", "requests-ui-audit.json"), JSON.stringify(audit, null, 1));
  console.log("requests ok", autoId, manualId);
} catch (error) {
  try {
    writeFileSync(join(out, "..", "requests-ui-audit.json"), JSON.stringify(audit, null, 1));
  } catch { /* keep going */ }
  if (errors.length) console.error("page errors:", errors);
  try {
    console.error("at", page.url(), "shell:", await page.locator(".shell, .gate").count(),
      "body:", (await page.locator("body").innerText().catch(() => ""))?.slice(0, 500).replace(/\n/g, " | "));
  } catch { /* the page is gone */ }
  console.error(error);
  process.exitCode = 1;
} finally {
  await browser.close();
}
