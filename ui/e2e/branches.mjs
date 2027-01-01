// Drives the merge-branches dialog and cards against a real UI: node e2e/branches.mjs BASE OUTDIR
// The demo service and `pnpm dev` (FACTORY_GRAPH_DEV_SOCKET pointing at it) are already running at
// BASE; this script builds its own repository and project, so point it at a scratch service.
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { randomUUID } from "node:crypto";
import { mkdirSync, mkdtempSync, readFileSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { chromium } from "playwright-core";

const [base, out] = process.argv.slice(2);
const repo = mkdtempSync(join(tmpdir(), "branches-ui-"));
const LONG = "rama" + "x".repeat(196);

// --- one repository with everything the screens need ----------------------------------------------

const gitEnv = { ...process.env, GIT_CONFIG_GLOBAL: "/dev/null", GIT_CONFIG_SYSTEM: "/dev/null" };
const git = (...args) => execFileSync("git", ["-C", repo, ...args], { env: gitEnv, encoding: "utf8" }).trim();
const commit = (path, text, message) => {
  mkdirSync(join(repo, join(path, "..")), { recursive: true });
  writeFileSync(join(repo, path), text);
  git("add", path);
  git("-c", "user.name=U", "-c", "user.email=u@example.invalid", "commit", "-qm", message);
  return git("rev-parse", "HEAD");
};
const branch = (name, path, text) => {
  git("checkout", "-q", "-b", name, "main");
  const sha = commit(path, text, `Branch ${name}`);
  git("checkout", "-q", "main");
  return sha;
};

git("init", "-q", "-b", "main");
commit("README.md", "# Web\n", "Base");
branch("base", "base.txt", "base\n");                                   // a destination to switch to
branch("florida", "florida.txt", "de florida\n");                      // clean, for the accept
branch("peleara", "demo/merge-de-2-ramas-en-main.md", "de la rama\n"); // conflicts with main
branch("estancada", "estancada.txt", "estancada\n");                   // goes stale
branch("sucia", "sucia.txt", "sucia\n");                               // merged with uncommitted changes in another file
branch("chocada", "README.md", "# Web de la rama\n");                  // the same line as the uncommitted changes
branch("descartada", "descartada.txt", "descartada\n");                // discarded
branch("marcada", "demo/merge-de-1-rama-en-main.md", "de la rama\n<!-- demo-round -->A\n"); // unresolvable
branch("trabajada", "demo/merge-de-3-ramas-en-main.md", "de la rama\n<!-- demo-round -->A\n"); // unresolvable in a 3-branch merge
branch("viajera", "viajera.txt", "viajera\n");                         // moves while the dialog is open
branch("norte", "norte.txt", "norte\n");                               // clean, for the open project page notice
branch("sur", "sur.txt", "sur\n");
branch("este", "este.txt", "este\n");
branch(LONG, "larga.txt", "larga\n");
branch("<b>x</b>", "hostil.txt", "hostil\n");
branch('a"b', "comillas.txt", "comillas\n");
branch("$(id)", "dolar.txt", "dolar\n");
branch("revo\u202Enimda", "bidi.txt", "bidi\n");
commit("demo/merge-de-2-ramas-en-main.md", "del destino\n", "Main side of the conflict");
commit("demo/merge-de-1-rama-en-main.md", "del destino\n<!-- demo-round -->B\n", "Main side, unresolvable");
commit("demo/merge-de-3-ramas-en-main.md", "del destino\n<!-- demo-round -->B\n", "Main side, unresolvable with 3 branches");

// --- the browser -----------------------------------------------------------------------------------

const browser = await chromium.launch({ executablePath: process.env.CHROMIUM ?? "/usr/bin/chromium" });
const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
page.setDefaultTimeout(20000);
const errors = [];
const audit = {};
page.on("console", (m) => m.type() === "error" && errors.push(m.text()));
page.on("pageerror", (e) => errors.push(e.message));
// First visit only, so later theme and language changes survive a reload.
await page.addInitScript(() => {
  if (!localStorage.getItem("lang")) localStorage.setItem("lang", "es");
  if (!localStorage.getItem("theme")) localStorage.setItem("theme", "light");
});
const shot = (name) => page.screenshot({ path: `${out}/${name}.png` }).then(async () => {
  // The visual audit of the moment the screenshot was taken: what is on screen, and any text that
  // is clipped or overlapping. Reviewed by hand in the report; the PNGs are the same states.
  audit[name] = await page.evaluate(() => {
    const clipped = [];
    for (const el of document.querySelectorAll("body *")) {
      if (el.clientWidth <= 0 || el.scrollWidth - el.clientWidth <= 1) continue;
      if (el.closest("pre")) continue;                       // a long command scrolls on purpose
      const cls = typeof el.className === "string" ? el.className.split(" ").join(".") : "";
      clipped.push(`${el.tagName.toLowerCase()}.${cls} (${el.scrollWidth - el.clientWidth}px cut): ${(el.textContent || "").trim().slice(0, 50)}`);
    }
    const boxes = [];
    for (const el of document.querySelectorAll(".branch-card *, .dialog-body *, .notice *, .branch-order *")) {
      if (![...el.childNodes].some((n) => n.nodeType === 3 && n.textContent.trim())) continue;
      const r = el.getBoundingClientRect();
      if (r.width && r.height) boxes.push({ text: el.textContent.trim().slice(0, 30), x: r.x, y: r.y, w: r.width, h: r.height });
    }
    const overlaps = [];
    for (let i = 0; i < boxes.length; i += 1) {
      for (let j = i + 1; j < boxes.length; j += 1) {
        const a = boxes[i], b = boxes[j];
        const inside = (o, p) => o.x >= p.x && o.y >= p.y && o.x + o.w <= p.x + p.w + 1 && o.y + o.h <= p.y + p.h + 1;
        if (inside(a, b) || inside(b, a)) continue;
        const w = Math.min(a.x + a.w, b.x + b.w) - Math.max(a.x, b.x);
        const h = Math.min(a.y + a.h, b.y + b.h) - Math.max(a.y, b.y);
        if (w > 2 && h > 2) overlaps.push(`${JSON.stringify(a.text)} over ${JSON.stringify(b.text)}`);
      }
    }
    return { url: location.hash, text: document.body.innerText, clipped, overlaps };
  });
});
const fits = () => page.evaluate(() => {
  const wide = (el) => el != null && el.scrollWidth - el.clientWidth > 1;
  return !wide(document.documentElement) && !wide(document.scrollingElement)
    && !wide(document.querySelector("dialog[open]"));
});

const rpc = (method, params) => page.evaluate(async ({ method, params }) => {
  const token = document.querySelector('meta[name="factory-dev-token"]')?.getAttribute("content") ?? "";
  const answer = await fetch("/__factory/rpc", {
    method: "POST", headers: { "content-type": "application/json", "x-factory-token": token },
    body: JSON.stringify({ method, params }),
  });
  return answer.json();
}, { method, params });

async function until(predicate, what, timeout = 150000) {
  const end = Date.now() + timeout;
  for (;;) {
    const found = await predicate();
    if (found) return found;
    if (Date.now() > end) throw new Error(`timed out waiting for ${what}`);
    await page.waitForTimeout(250);
  }
}
const mergeOf = async (ticketId) => (await rpc("branch_merge.get", { ticket_id: ticketId })).result.merge;
const waitMerge = (ticketId, states, what) => until(
  async () => { const merge = await mergeOf(ticketId); return states.includes(merge.state) ? merge : null; }, what,
);
const waitTicket = (ticketId, state) => until(
  async () => (await rpc("ticket.get", { id: ticketId })).result.ticket.state === state, `ticket ${ticketId} ${state}`,
);

/** The same state in both themes: reload (which drops open dialogs) and let `settle` bring it back. */
async function bothThemes(name, settle) {
  await settle();
  await shot(`${name}-light`);
  await page.evaluate(() => localStorage.setItem("theme", "dark"));
  await page.reload();
  await settle();
  await shot(`${name}-dark`);
  await page.evaluate(() => localStorage.setItem("theme", "light"));
  await page.reload();
  await settle();
}

const row = (name) => page.locator(".branch-row").filter({ has: page.getByText(name, { exact: true }) }).first();
const dialog = () => page.getByRole("dialog");
let pid = "";
const openAndChoose = async (...names) => {
  await page.getByRole("button", { name: "Mergear ramas" }).click();
  await dialog().waitFor();
  for (const name of names) await row(name).locator('input[type="checkbox"]').check();
};
const createAndFollow = async (...names) => {
  await page.goto(`${base}#/p/${pid}`);
  await page.getByRole("button", { name: "Mergear ramas" }).waitFor();
  await openAndChoose(...names);
  await page.getByRole("button", { name: "Crear el ticket" }).click();
  await page.waitForFunction(() => /\/t\//.test(location.hash));
  return page.evaluate(() => location.hash.split("/").pop());
};

try {
  await page.goto(base);
  await page.waitForSelector(".shell, .gate");
  const probe = await rpc("project.probe", { path: repo });
  assert.equal(probe.error ?? null, null, "project.probe");
  const doc = { ...probe.result.suggested, mode: "auto", checks: ["test -f README.md"] };
  delete doc.id;
  const added = await rpc("project.add", { doc });
  assert.equal(added.error ?? null, null, "project.add");
  pid = added.result.doc.id;
  await page.goto(`${base}#/p/${pid}`);
  await page.reload();

  // --- the dialog: search, hostile names, order, destination ------------------------------------
  await page.getByRole("button", { name: "Mergear ramas" }).click();
  await dialog().waitFor();
  await page.getByLabel("Buscar una rama").fill("flor");
  await row("florida").waitFor();
  assert.equal(await row("peleara").count(), 0, "the search filters the list");
  await page.getByLabel("Buscar una rama").fill("");
  await row("peleara").waitFor();

  const listBox = page.locator(".branch-list");
  assert.equal(await listBox.evaluate((el) => getComputedStyle(el).maxHeight), "320px", "the branch list has its own scroll area");
  assert.equal(await listBox.evaluate((el) => el.tabIndex), 0, "the branch list is keyboard reachable");
  assert.ok(await listBox.evaluate((el) => el.scrollHeight > el.clientHeight), "the branch list scrolls inside its area");

  assert.equal(await dialog().locator("b").count(), 0, "the branch name <b>x</b> stays inert");
  assert.equal(await row("<b>x</b>").count(), 1);
  assert.equal(await row('a"b').count(), 1);
  assert.equal(await row("$(id)").count(), 1);
  assert.equal(await row(LONG).count(), 1);
  assert.equal(await row(LONG).locator("code").textContent(), LONG);
  const bidi = await row("revo\\u202enimda").locator("code").textContent();
  assert.ok(bidi.includes("\\u202e"), `the bidi name is shown escaped: ${JSON.stringify(bidi)}`);

  await row("florida").locator('input[type="checkbox"]').check();
  await row("peleara").locator('input[type="checkbox"]').check();
  const order = () => page.locator(".branch-order-row code").allTextContents();
  assert.deepEqual(await order(), ["florida", "peleara"]);
  const caps = await page.evaluate(() => {
    const list = document.querySelector(".branch-list")?.getBoundingClientRect();
    const orderBox = document.querySelector(".branch-order")?.getBoundingClientRect();
    return { listBottom: list?.bottom ?? 0, orderTop: orderBox?.top ?? 0, orderBottom: orderBox?.bottom ?? 0 };
  });
  assert.ok(caps.orderTop >= caps.listBottom - 1, `the order sits below the list: ${JSON.stringify(caps)}`);
  assert.ok(caps.orderBottom < 900, `the order is visible without scrolling: ${JSON.stringify(caps)}`);
  await page.getByRole("button", { name: "Subir peleara" }).focus();
  await page.keyboard.press("Enter");
  assert.deepEqual(await order(), ["peleara", "florida"], "the keyboard moves a branch up");
  await page.getByRole("button", { name: "Bajar peleara" }).focus();
  await page.keyboard.press("Enter");
  assert.deepEqual(await order(), ["florida", "peleara"], "and down again");

  assert.equal(await row("base").count(), 1);
  await page.getByLabel("Rama de destino").selectOption("base");
  await row("base").waitFor({ state: "detached" });          // the destination leaves the list
  await row("main").getByText("En uso:").waitFor();          // and the rows are read against it
  await page.getByLabel("Rama de destino").selectOption("main");
  await row("base").locator('input[type="checkbox"]').waitFor();

  assert.ok(await fits(), "no horizontal scroll at 1440");
  await page.setViewportSize({ width: 1100, height: 900 });
  assert.ok(await fits(), "no horizontal scroll at 1100");
  await page.setViewportSize({ width: 1440, height: 900 });
  await shot("01-dialog-light");
  await page.evaluate(() => localStorage.setItem("theme", "dark"));
  await page.reload();
  await openAndChoose("florida", "peleara");
  await shot("01-dialog-dark");
  await page.evaluate(() => localStorage.setItem("theme", "light"));
  await page.reload();

  // --- create, follow, accept ----------------------------------------------------------------------
  const acceptId = await createAndFollow("florida", "peleara");
  await page.locator(".branch-card h2").filter({ hasText: "Rama 1 de 2" }).waitFor();
  await waitMerge(acceptId, ["ready"], "the merge to be ready");
  await page.locator(".branch-card h2").getByText("Listo para tu OK").waitFor();
  await page.getByText("Resultado:").waitFor();
  await page.locator(".ticket-head h1").getByText("Merge de 2 ramas en main").waitFor();
  await page.evaluate(() => localStorage.setItem("lang", "en"));
  await page.reload();
  await page.locator(".branch-card h2").getByText("Ready for your OK").waitFor();
  await page.locator(".ticket-head h1").getByText("Merge of 2 branches into main").waitFor();
  await shot("05-ready-en");
  await page.evaluate(() => localStorage.setItem("lang", "es"));
  await page.reload();
  await bothThemes("05-ready", () => page.locator(".branch-card h2").getByText("Listo para tu OK").waitFor());
  await page.getByRole("button", { name: "Mergear a main" }).click();
  await waitMerge(acceptId, ["merged"], "the accept");
  await bothThemes("07-merged", () => page.getByText("El destino ya tiene estas ramas").waitFor());
  assert.equal(git("rev-parse", "main"), (await mergeOf(acceptId)).merge_sha, "the click moved main");

  // --- stale, and prepare again ----------------------------------------------------------------------
  const staleId = await createAndFollow("estancada");
  await waitMerge(staleId, ["ready"], "estancada to be ready");
  commit("del-usuario.txt", "el usuario sigue\n", "The user moves main");
  await waitMerge(staleId, ["stale"], "the merge to go stale");
  const staleText = () => page.getByText("Tu rama avanzó desde que se preparó este merge").waitFor();
  await page.reload();
  await staleText();
  await bothThemes("08-stale", staleText);
  await page.getByRole("button", { name: "Preparar de nuevo" }).click();
  await page.waitForFunction((old) => /\/t\//.test(location.hash) && !location.hash.endsWith(old), staleId);
  const renewedId = page.evaluate(() => location.hash.split("/").pop());
  await waitMerge(await renewedId, ["ready"], "the renewed merge");

  // --- uncommitted changes in other files: one press, and they stay ------------------------------------
  const dirtyId = await createAndFollow("sucia");
  await waitMerge(dirtyId, ["ready"], "sucia to be ready");
  writeFileSync(join(repo, "README.md"), "# Web editado\n");
  const keepsText = () => page.getByText("Tenés 1 archivo con cambios sin commitear").waitFor();
  await page.reload();
  await keepsText();
  await bothThemes("09-keeps-changes", keepsText);
  await page.getByRole("button", { name: "Mergear a main" }).click();
  await waitMerge(dirtyId, ["merged"], "the accept with uncommitted changes");
  assert.equal(readFileSync(join(repo, "README.md"), "utf8"), "# Web editado\n");
  assert.equal(execFileSync("git", ["-C", repo, "status", "--porcelain", "-uno"], { env: gitEnv, encoding: "utf8" }), " M README.md\n");

  // --- the same lines: DevOps joins them in a ticket, and nothing of the user's moves ---------------------
  const clashId = await createAndFollow("chocada");
  await waitMerge(clashId, ["ready"], "chocada to be ready");
  const clashText = () => page.getByText("Tus cambios sin commitear tocan las mismas líneas").waitFor();
  await page.reload();
  await clashText();
  await page.locator(".branch-card li").getByText("README.md").waitFor();
  assert.equal(await page.getByRole("button", { name: "Mergear a main" }).count(), 0, "no button that cannot work");
  await bothThemes("10-same-lines", clashText);
  await page.getByRole("button", { name: "Que DevOps los una" }).click();
  await page.waitForFunction((old) => /\/t\//.test(location.hash) && !location.hash.endsWith(old), clashId);
  const joinId = await page.evaluate(() => location.hash.split("/").pop());
  await page.locator(".branch-card h2").filter({ hasText: "Unir tus cambios sin commitear" }).waitFor();
  await shot("10-joining-light");
  assert.equal(readFileSync(join(repo, "README.md"), "utf8"), "# Web editado\n", "the user's files did not move");
  await page.getByRole("button", { name: "Descartar", exact: true }).click();
  await page.getByRole("button", { name: "Sí, descartar" }).click();
  await waitMerge(joinId, ["discarded"], "the discard of the join");
  await rpc("branch_merge.discard", { ticket_id: clashId });
  execFileSync("git", ["-C", repo, "checkout", "--", "README.md"], { env: gitEnv });

  // --- discarded while it runs -------------------------------------------------------------------------
  const dropId = await createAndFollow("descartada");
  await page.locator(".branch-card h2").filter({ hasText: "Rama 1 de 1" }).waitFor();
  await page.getByRole("button", { name: "Descartar", exact: true }).click();
  await page.getByRole("button", { name: "Sí, descartar" }).click();
  await waitMerge(dropId, ["discarded"], "the discard");
  await bothThemes("11-discarded", () => page.getByText("Este merge se descartó").waitFor());

  // --- a conflict the harness cannot resolve: preparing, then needs_you --------------------------------
  const stuckId = await createAndFollow("viajera", "trabajada", "descartada");
  const step = () => page.locator(".branch-card h2").filter({ hasText: "Rama 1 de 3" }).waitFor();
  await step();
  assert.equal((await page.locator(".branch-card").getAttribute("class"))?.split(/\s+/).includes("call"), false, "preparing is a neutral sheet");
  await shot("02-preparing-light");
  await page.evaluate(() => localStorage.setItem("theme", "dark"));
  await page.reload();
  await step();
  await shot("02-preparing-dark");
  await page.evaluate(() => localStorage.setItem("theme", "light"));
  await page.reload();
  await waitTicket(stuckId, "needs_you");
  const question = () => page.locator(".well.stack").getByText("Rama 2 de 3: trabajada").waitFor();
  await question();
  await page.locator(".well.stack li").getByText("demo/merge-de-3-ramas-en-main.md").waitFor();
  const card = page.locator(".sheet.branch-card");
  const sources = card.locator(".branch-sources");
  await page.locator(".ticket-head").getByText("te necesita", { exact: true }).waitFor();
  await sources.getByText("Te necesita", { exact: true }).waitFor();
  await sources.getByText("viajera", { exact: true }).waitFor();
  await sources.getByText("trabajada", { exact: true }).waitFor();
  await sources.getByText("descartada", { exact: true }).waitFor();
  assert.equal(await sources.getByText("Lista", { exact: true }).count(), 1, "one branch is done");
  assert.equal(await sources.getByText("Te necesita", { exact: true }).count(), 1, "the current branch asks for the user");
  assert.equal(await sources.getByText("En curso", { exact: true }).count(), 0, "the needs_you branch is not still in progress");
  assert.equal(await sources.getByText("En espera", { exact: true }).count(), 1, "one branch waits");
  assert.equal(await card.locator(".icon-spin").count(), 0, "the needs_you card has no spinner");
  assert.equal(await card.locator(".tag-run").count(), 0, "the needs_you card has no running tone");
  await card.getByRole("button", { name: "Descartar", exact: true }).waitFor();
  const where = await page.evaluate(() => {
    const q = [...document.querySelectorAll(".call")].find((el) => el.textContent?.includes("Rama 2 de 3"));
    const box = document.querySelector(".sheet.branch-card");
    return { questionBottom: q?.getBoundingClientRect().bottom ?? 0, cardTop: box?.getBoundingClientRect().top ?? 0 };
  });
  assert.ok(where.cardTop >= where.questionBottom - 1, `the branch card is below the question: ${JSON.stringify(where)}`);
  await bothThemes("03-needs-you", question);
  assert.ok(await fits(), "no horizontal scroll at 1440");
  await page.setViewportSize({ width: 1100, height: 900 });
  assert.ok(await fits(), "no horizontal scroll at 1100");
  await page.setViewportSize({ width: 1440, height: 900 });

  // --- a branch that moved while the dialog was open is refused at create ------------------------------
  const moveViajera = () => {
    git("checkout", "-q", "viajera");
    commit(`viajera-${Date.now()}.txt`, "se movio\n", "Viajera moves");
    git("checkout", "-q", "main");
  };
  await page.goto(`${base}#/p/${pid}`);
  await page.reload();
  const openBefore = (await rpc("branch_merge.list", { project_id: pid })).result.merges.length;
  await openAndChoose("viajera");
  moveViajera();
  await page.getByRole("button", { name: "Crear el ticket" }).click();
  const refused = () => row("viajera").getByText("Cambió desde que la elegiste").waitFor();
  await refused();
  const movedBox = row("viajera").locator('input[type="checkbox"]');
  assert.equal(await movedBox.isDisabled(), false, "the moved branch can be chosen again after reload");
  assert.equal(await movedBox.isChecked(), false, "the moved branch comes back unchecked");
  assert.deepEqual(await order(), [], "the moved branch leaves the order until chosen again");
  await page.getByText("Algunas ramas ya no se pueden elegir").waitFor();
  assert.equal(await dialog().count(), 1, "the dialog stays open after the refusal");
  assert.equal(
    (await rpc("branch_merge.list", { project_id: pid })).result.merges.length, openBefore, "no ticket was made",
  );
  await shot("04-refused-light");
  await page.evaluate(() => localStorage.setItem("theme", "dark"));
  await page.reload();
  await openAndChoose("viajera");
  moveViajera();
  await page.getByRole("button", { name: "Crear el ticket" }).click();
  await refused();
  await shot("04-refused-dark");
  await row("viajera").locator('input[type="checkbox"]').check();
  await row("viajera").getByText("Cambió desde que la elegiste").waitFor({ state: "detached" });
  await page.evaluate(() => localStorage.setItem("theme", "light"));
  await page.reload();
  await page.keyboard.press("Escape");

  // --- the destination moves while the dialog is open ---------------------------------------------------
  await page.goto(`${base}#/p/${pid}`);
  await page.reload();
  const beforeDestination = (await rpc("branch_merge.list", { project_id: pid })).result.merges.length;
  await openAndChoose("sur");
  await page.getByLabel("Rama de destino").selectOption("base");
  await row("base").waitFor({ state: "detached" });
  await row("sur").waitFor();
  await page.getByLabel("Rama de destino").waitFor();
  git("checkout", "-q", "base");
  commit("base-movida.txt", "se movio base\n", "Base moves");
  git("checkout", "-q", "main");
  await page.getByRole("button", { name: "Crear el ticket" }).click();
  await page.locator("dialog").getByText("Cambió desde que la elegiste").waitFor();
  await page.getByText("La rama de destino cambió. Se actualizó la lista: podés crear el ticket de nuevo.").waitFor();
  assert.equal(await page.getByText("Algunas ramas ya no se pueden elegir.", { exact: true }).count(), 0, "the note does not claim branches cannot be chosen when only the destination moved");
  assert.equal(await page.getByText("Revisá las marcadas").count(), 0, "the general note does not point to rows when only the destination is refused");
  assert.equal(await dialog().count(), 1, "the dialog stays open after the destination refusal");
  assert.equal(await page.getByRole("button", { name: "Crear el ticket" }).isEnabled(), true, "the refreshed list can be submitted again");
  assert.equal(
    (await rpc("branch_merge.list", { project_id: pid })).result.merges.length, beforeDestination, "no ticket was made",
  );
  await shot("04b-destination-moved-light");
  await page.reload();

  // --- the project page notices, and the dialog in English ----------------------------------------------
  await page.goto(`${base}#/p/${pid}`);
  await page.reload();
  const notice = () => page.getByText("Merge de viajera, trabajada y 1 más en main: DevOps te necesita con la rama trabajada.").waitFor();
  await notice();
  await page.getByText(/^Merge de estancada en main: /).waitFor();
  await bothThemes("12-project-notices", notice);

  // --- the project page stays open through a 3-branch merge and lands ready without a reload -----------
  await page.evaluate(() => {
    window.__noticeNoReload = true;
    window.__noticeLines = [];
    const record = () => {
      for (const notice of document.querySelectorAll(".home-main .notice")) {
        const line = (notice.textContent || "").trim();
        if (line && !window.__noticeLines.includes(line)) window.__noticeLines.push(line);
      }
    };
    new MutationObserver(record).observe(document.body, { subtree: true, childList: true, characterData: true });
    record();
  });
  const triSources = ["norte", "sur", "este"].map((name) => ({ name, sha: git("rev-parse", name) }));
  const tri = await rpc("branch_merge.create", {
    project_id: pid,
    target: { name: "main", sha: git("rev-parse", "main") },
    sources: triSources,
    client_key: randomUUID(),
  });
  assert.equal(tri.error ?? null, null, "branch_merge.create for the open project page");
  const triId = tri.result.ticket_id;
  await page.getByText(/^Merge de norte, sur y 1 más en main: Ramas mergeadas/).waitFor({ timeout: 150000 });
  assert.equal(await page.evaluate(() => window.__noticeNoReload), true, "the project page did not reload");
  const triLines = await page.evaluate(() => window.__noticeLines);
  assert.equal(triLines.some((line) => line.includes("Sumando los commits nuevos del destino")), false, "the project notice never claims a destination step");
  await until(async () => (await mergeOf(triId)).state === "ready", "the 3-branch merge ready");
  await shot("12b-project-notices-ready-light");
  await rpc("branch_merge.discard", { ticket_id: triId });
  await page.reload();
  await page.evaluate(() => localStorage.setItem("lang", "en"));
  await page.reload();
  await page.getByRole("button", { name: "Merge branches" }).click();
  await dialog().waitFor();
  await page.getByLabel("Destination branch").waitFor();
  await row(LONG).waitFor();
  assert.ok(await fits(), "no horizontal scroll at 1440, English");
  await shot("01-dialog-en");
  await page.evaluate(() => localStorage.setItem("lang", "es"));

  assert.deepEqual(errors, [], "no console errors");
  writeFileSync(join(out, "..", "qa-ui-audit.json"), JSON.stringify(audit, null, 1));
  console.log("branches ok", repo);
} catch (error) {
  try {
    writeFileSync(join(out, "..", "qa-ui-audit.json"), JSON.stringify(audit, null, 1));
  } catch { /* keep going */ }
  if (errors.length) console.error("page errors:", errors);
  try {
    console.error("at", page.url(), "shell:", await page.locator(".shell, .gate").count(),
      "body:", (await page.locator("body").innerText().catch(() => ""))?.slice(0, 400).replace(/\n/g, " | "));
  } catch { /* the page is gone */ }
  console.error(error);
  process.exitCode = 1;
} finally {
  await browser.close();
}
