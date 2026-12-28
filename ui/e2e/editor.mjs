// Drives the pipeline editor: node e2e/editor.mjs BASE OUTDIR
import assert from "node:assert/strict";
import { open } from "./browser.mjs";
const [base, out] = process.argv.slice(2);
const { page, errors, close } = await open({ width: 1440, height: 900 });
const edges = () => page.locator(".react-flow__edge").count();
const nodes = () => page.locator(".react-flow__node").count();
const piece = (name) => page.locator(".react-flow__node", { has: page.locator(".bp-name", { hasText: new RegExp(`^${name}$`) }) }).first();
const rpc = (method, params) => page.evaluate(async ({ method, params }) => {
  const token = document.querySelector('meta[name="factory-dev-token"]')?.getAttribute("content") ?? "";
  const answer = await fetch("/__factory/rpc", {
    method: "POST", headers: { "content-type": "application/json", "x-factory-token": token },
    body: JSON.stringify({ method, params }),
  });
  return answer.json();
}, { method, params });
const removeSaved = async () => {
  try { await rpc("pipeline.delete", { id: "con-prueba-manual" }); } catch {}
};
try {
  await page.goto(`${base}#/pipelines/default`);
  await piece("Checks").waitFor();
  await removeSaved();
  const [n0, e0] = [await nodes(), await edges()];
  await piece("Checks").click();
  await page.getByLabel("Agregar una pieza").selectOption("approval:");
  await piece("Tu OK").waitFor();
  assert.equal(await nodes(), n0 + 1);
  assert.equal(await edges(), e0 + 2, "the new piece is connected both ways");
  await page.screenshot({ path: `${out}/editor-approval.png` });
  await piece("Reviewer").click();
  await page.getByLabel("Agregar una pieza").selectOption({ index: 1 });
  assert.equal(await nodes(), n0 + 2, "a parallel agent joins the group");
  await page.getByRole("button", { name: "Sacar" }).click();
  await piece("Tu OK").click();
  await page.keyboard.press("Delete");
  assert.deepEqual([await nodes(), await edges()], [n0, e0]);
  await page.keyboard.press("Control+z");
  assert.equal(await nodes(), n0 + 1, "undo brings it back");
  await page.keyboard.press("Control+z"); await page.keyboard.press("Control+z"); await page.keyboard.press("Control+z");
  assert.deepEqual([await nodes(), await edges()], [n0, e0]);
  // Moving a piece changes only where it is drawn.
  const box = await piece("Builder").boundingBox();
  await page.mouse.move(box.x + 30, box.y + 30); await page.mouse.down();
  await page.mouse.move(box.x + 60, box.y + 130, { steps: 8 }); await page.mouse.up();
  const moved = await piece("Builder").boundingBox();
  assert.ok(moved.y - box.y > 60, `moved ${moved.y - box.y}`);
  assert.equal(await page.getByRole("button", { name: "Acomodar" }).isEnabled(), true);
  // Drag from an outcome of one piece to another piece.
  await piece("Checks").click();
  const from = await piece("Checks").locator(".handle-back").boundingBox();
  const to = await piece("Architect").locator(".react-flow__handle-left").boundingBox();
  await page.mouse.move(from.x + from.width / 2, from.y + from.height / 2); await page.mouse.down();
  await page.mouse.move(to.x + to.width / 2, to.y + to.height / 2, { steps: 12 }); await page.mouse.up();
  assert.equal(await page.getByLabel("Si fallan, sigue").inputValue(), "architect");
  await page.screenshot({ path: `${out}/editor-moved.png` });
  await page.getByRole("button", { name: "Guardar una copia" }).click();
  await page.getByLabel("Nombre").last().fill("Con prueba manual");
  await page.screenshot({ path: `${out}/editor-save.png` });
  await page.getByRole("dialog").getByRole("button", { name: "Guardar", exact: true }).click();
  await page.waitForFunction(() => location.hash.endsWith("/pipelines/con-prueba-manual"));
  await piece("Checks").waitFor();
  const savedButton = () => page.waitForFunction(() => {
    const button = [...document.querySelectorAll("button")].find((b) => b.textContent?.trim() === "Guardar");
    return button instanceof HTMLButtonElement && button.disabled && button.getAttribute("aria-busy") === null;
  });

  // R1 case 1: a document event from elsewhere must not remount the editor and lose edits or undo.
  const n1 = await nodes();
  await piece("Checks").click();
  await page.getByLabel("Agregar una pieza").selectOption("approval:");
  await piece("Tu OK").waitFor();
  assert.equal(await nodes(), n1 + 1);
  const noise = await rpc("pipeline.set_default", { kind: "work", id: "default" });
  assert.equal(noise.error ?? null, null);
  await page.waitForTimeout(600);
  await piece("Tu OK").waitFor();
  assert.equal(await nodes(), n1 + 1, "a document event keeps unsaved edits");
  assert.equal(await page.getByRole("button", { name: "Deshacer" }).isEnabled(), true, "undo survives a document event");

  // R1 case 2: save, save again, and the saved document stays on screen both times.
  await page.getByRole("button", { name: "Guardar", exact: true }).click();
  await savedButton();
  await page.waitForTimeout(300);
  await piece("Tu OK").waitFor();
  assert.equal(await nodes(), n1 + 1, "the saved version is not replaced by the old one");
  await piece("Checks").click();
  await page.getByLabel("Agregar una pieza").selectOption("approval:");
  await page.waitForTimeout(100);
  assert.equal(await nodes(), n1 + 2);
  await page.getByRole("button", { name: "Guardar", exact: true }).click();
  await savedButton();
  await page.waitForTimeout(300);
  assert.equal(await page.locator(".notice-bad").count(), 0, "a second save does not conflict");
  const stored = await rpc("pipeline.get", { id: "con-prueba-manual" });
  assert.equal(stored.result.doc.nodes.length, n1 + 2, "both saves persisted");
  assert.deepEqual(errors, []);
  console.log("editor ok");
} catch (e) { await page.screenshot({ path: `${out}/editor-fail.png` }); console.error(e, errors); process.exitCode = 1; } finally { await removeSaved(); await close(); }
