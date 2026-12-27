// Checks a decided proposal in an old chat message: node e2e/chat.mjs BASE STATE_DIR REPO
import assert from "node:assert/strict";
import { join } from "node:path";
import { DatabaseSync } from "node:sqlite";
import { open } from "./browser.mjs";

const [base, stateDir, repo] = process.argv.slice(2);
const { page, errors, close } = await open({ width: 1440, height: 900 });
page.setDefaultTimeout(20000);
const rpc = (method, params) => page.evaluate(async ({ method, params }) => {
  const token = document.querySelector('meta[name="factory-dev-token"]')?.getAttribute("content") ?? "";
  const answer = await fetch("/__factory/rpc", {
    method: "POST", headers: { "content-type": "application/json", "x-factory-token": token },
    body: JSON.stringify({ method, params }),
  });
  return answer.json();
}, { method, params });

try {
  await page.goto(base);
  const listed = await rpc("project.list", {});
  assert.equal(listed.error ?? null, null);
  let projectId = listed.result.projects[0]?.doc.id;
  if (!projectId) {
    const probe = await rpc("project.probe", { path: repo });
    assert.equal(probe.error ?? null, null);
    const doc = { ...probe.result.suggested };
    delete doc.id;
    const added = await rpc("project.add", { doc });
    assert.equal(added.error ?? null, null);
    projectId = added.result.doc.id;
  }
  const thread = await rpc("chat.create", { project_id: projectId });
  assert.equal(thread.error ?? null, null);
  const threadId = thread.result.id;

  const db = new DatabaseSync(join(stateDir, "queue.db"));
  db.exec("PRAGMA busy_timeout = 10000");
  const insertMessage = db.prepare(
    "INSERT INTO messages(thread_id, author, text, created_at) VALUES (?, ?, ?, ?)",
  );
  const insertProposal = db.prepare(
    "INSERT INTO proposals(message_id, kind, params_json) VALUES (?, 'ticket.create', ?)",
  );
  const ids = [];
  const now = new Date().toISOString().slice(0, 19) + "Z";
  for (let i = 1; i <= 240; i++) {
    const author = i % 2 ? "user" : "factory";
    ids.push(Number(insertMessage.run(threadId, author, `seed ${i}`, now).lastInsertRowid));
  }
  const proposal = (title) => JSON.stringify({
    template: "free", title, fields: { description: `hacer ${title}` },
    priority: "normal", assumptions: [], start: false,
  });
  insertProposal.run(ids[59], proposal("viejo dismiss"));
  insertProposal.run(ids[59], proposal("viejo confirm"));
  db.close();

  await page.goto(`${base}#/p/${projectId}`);
  await page.reload();
  await page.locator(".chat-lines .message").first().waitFor();
  for (let i = 0; i < 20; i++) {
    if (await page.locator('section.proposal input[value="viejo dismiss"]').count()) break;
    await page.locator(".chat-lines").evaluate((el) => { el.scrollTop = 0; });
    await page.waitForTimeout(250);
  }
  const card = (title) => page.locator("section.proposal").filter({
    has: page.locator(`input[value="${title}"]`),
  });
  const byText = (title) => page.locator("section.proposal").filter({
    has: page.getByText(title, { exact: true }),
  });
  const dismissed = card("viejo dismiss");
  await dismissed.waitFor();
  assert.equal(await page.locator(".message").count() > 100, true);
  await dismissed.getByRole("button", { name: "Descartar" }).click();
  await byText("viejo dismiss").getByText("descartado").waitFor();
  assert.equal(await byText("viejo dismiss").getByRole("button").count(), 0);

  const confirmed = card("viejo confirm");
  await confirmed.getByRole("button", { name: "Crear" }).click();
  await byText("viejo confirm").getByText("hecho").waitFor();
  assert.equal(await byText("viejo confirm").getByRole("button").count(), 0);
  assert.equal(await byText("viejo confirm").getByRole("link", { name: "Ver el ticket" }).count(), 1);
  assert.deepEqual(errors, []);
  console.log("chat ok");
} catch (error) {
  if (errors.length) console.error("page errors:", errors);
  console.error(error);
  process.exitCode = 1;
} finally {
  await close();
}
