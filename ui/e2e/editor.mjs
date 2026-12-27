// Drives the pipeline editor: node e2e/editor.mjs BASE OUTDIR
import assert from "node:assert/strict";
import { open } from "./browser.mjs";
const [base, out] = process.argv.slice(2);
const { page, errors, close } = await open({ width: 1440, height: 900 });
const edges = () => page.locator(".react-flow__edge").count();
const nodes = () => page.locator(".react-flow__node").count();
const piece = (name) => page.locator(".react-flow__node", { has: page.locator(".bp-name", { hasText: new RegExp(`^${name}$`) }) }).first();
try {
  await page.goto(`${base}#/pipelines/default`);
  await piece("Checks").waitFor();
  const [n0, e0] = [await nodes(), await edges()];
  await piece("Checks").click();
  await page.getByLabel("Agregar una pieza").selectOption("approval:");
  await piece("Tu OK").waitFor();
  assert.equal(await nodes(), n0 + 1);
  assert.equal(await edges(), e0 + 2, "the new piece is connected both ways");
  await page.screenshot({ path: `${out}/editor-approval.png` });
  await piece("Elsa").click();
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
  const box = await piece("Tano").boundingBox();
  await page.mouse.move(box.x + 30, box.y + 30); await page.mouse.down();
  await page.mouse.move(box.x + 60, box.y + 130, { steps: 8 }); await page.mouse.up();
  const moved = await piece("Tano").boundingBox();
  assert.ok(moved.y - box.y > 60, `moved ${moved.y - box.y}`);
  assert.equal(await page.getByRole("button", { name: "Acomodar" }).isEnabled(), true);
  // Drag from an outcome of one piece to another piece.
  await piece("Checks").click();
  const from = await piece("Checks").locator(".handle-back").boundingBox();
  const to = await piece("Vera").locator(".react-flow__handle-left").boundingBox();
  await page.mouse.move(from.x + from.width / 2, from.y + from.height / 2); await page.mouse.down();
  await page.mouse.move(to.x + to.width / 2, to.y + to.height / 2, { steps: 12 }); await page.mouse.up();
  assert.equal(await page.getByLabel("Si fallan, sigue").inputValue(), "architect");
  await page.screenshot({ path: `${out}/editor-moved.png` });
  await page.getByRole("button", { name: "Guardar una copia" }).click();
  await page.getByLabel("Nombre").last().fill("Con prueba manual");
  await page.screenshot({ path: `${out}/editor-save.png` });
  assert.deepEqual(errors, []);
  console.log("editor ok");
} catch (e) { await page.screenshot({ path: `${out}/editor-fail.png` }); console.error(e, errors); process.exitCode = 1; } finally { await close(); }
